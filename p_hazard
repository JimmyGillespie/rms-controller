"""2 - Location Intelligence hazards (choose which)."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from .. import exports, li
from . import common as C

ss = st.session_state


def _pick(label: str, columns: list, guess: str, key: str, required: bool = False) -> str:
    opts = ["(none)"] + list(columns)
    v = st.selectbox(label + (" *" if required else ""), opts, index=opts.index(guess) if guess in opts else 0,
                     key=f"{key}_{C.colsig(columns)}")
    return "" if v == "(none)" else v


def render(conn: C.Conn) -> None:
    C.title("Location Intelligence hazards", "Pick the hazard lookups you want, run them for a list of locations, and download the result.")
    geo = ss.get("geo_result")
    has_geo = bool(geo and "latitude" in geo["df"].columns and geo["df"]["geo_status"].eq("OK").any())
    options = (["Use the Geocoder results"] if has_geo else []) + ["Upload a file"]
    src = st.radio("Locations", options, horizontal=True, key="haz_src")
    if src == "Use the Geocoder results":
        df = geo["df"][geo["df"]["geo_status"].eq("OK")].reset_index(drop=True)
        st.caption(f"{len(df):,} geocoded location(s) from the Geocoder screen.")
        defaults = {"lat": "latitude", "lon": "longitude", "state": "match_state", "street": "match_street", "city": "match_city",
                    "postal": "match_postal"}
    else:
        df = C.read_table(st.file_uploader("Drag and drop a CSV or Excel file (needs latitude, longitude and state)", type=["csv", "xlsx"], key="haz_up"))
        defaults = {}
    if df is None or df.empty:
        st.info("Choose locations to continue.")
        _show_results()
        return
    columns = list(df.columns)

    def guess(field, *aliases):
        d = defaults.get(field, "")
        return d if d in columns else li.guess_column(columns, *aliases)

    st.markdown("**Which columns hold what?**")
    a = st.columns(6)
    with a[0]:
        lat = _pick("Latitude", columns, guess("lat", "latitude", "lat"), "haz_c_lat", True)
    with a[1]:
        lon = _pick("Longitude", columns, guess("lon", "longitude", "lon", "lng"), "haz_c_lon", True)
    with a[2]:
        state = _pick("State", columns, guess("state", "state", "stcd", "admin1", "statecode", "match_state"), "haz_c_state", True)
    with a[3]:
        street = _pick("Street", columns, guess("street", "street", "streetaddress", "address"), "haz_c_street")
    with a[4]:
        city = _pick("City", columns, guess("city", "city"), "haz_c_city")
    with a[5]:
        postal = _pick("Zip", columns, guess("postal", "zip", "postal", "postalcode"), "haz_c_zip")
    cols = {"lat": lat, "lon": lon, "state": state, "street": street, "city": city, "postal": postal}
    with st.expander("Optional columns used by the flood risk score (construction, occupancy, values)"):
        b = st.columns(7)
        for i, (f, lab, al) in enumerate([("construction", "Construction (ATC code)", ("construction", "bldgclass")),
                                          ("occupancy", "Occupancy (ATC code)", ("occupancy", "occtype")),
                                          ("year_built", "Year built", ("yearbuilt",)), ("stories", "Stories", ("stories", "numstories")),
                                          ("bldg", "Building value", ("building", "buildingvalue", "eqcv1val")),
                                          ("contents", "Contents value", ("contents", "eqcv2val")), ("bi", "BI value", ("bi", "eqcv3val"))]):
            with b[i]:
                cols[f] = _pick(lab, columns, li.guess_column(columns, *al), f"haz_c_{f}")

    st.markdown("**Which hazards?**")
    picked = st.multiselect("Hazards to run", list(li.HAZARDS), default=["eq", "mmi"], format_func=lambda h: f"{li.HAZARDS[h]['label']} - {li.HAZARDS[h]['detail']}",
                            key="haz_pick")
    if not picked:
        st.info("Pick at least one hazard.")
        _show_results()
        return
    missing = [n for n, v in (("latitude", lat), ("longitude", lon), ("state", state)) if not v]
    if missing:
        st.warning("Choose the " + ", ".join(missing) + " column" + ("s" if len(missing) > 1 else "") + " above.")
        _show_results()
        return
    total, unique = li.count_requests(df, cols, picked)
    C.kpis([("Locations", f"{len(df):,}", "to look up", "#14304D"), ("Hazards", str(len(picked)), "selected", "#1F4A75"),
            ("Requests", f"{unique:,}", f"{total - unique:,} duplicates not sent" if total != unique else "no duplicates", "#B7791F")])
    ok = st.checkbox(f"I understand these lookups may be chargeable. Send {unique:,} request(s).", key="haz_confirm")
    workers = st.slider("Parallel requests", 1, 12, 6, key="haz_workers")
    if st.button("Run hazards", type="primary", key="haz_go", disabled=not ok) and C.need_key(conn, "li"):
        bar = st.progress(0.0, text="Looking up hazards...")
        out, stats = li.run_hazards(conn.http(), conn.host, conn.li_key, df, cols, picked, workers=workers,
                                    progress=lambda d, t: bar.progress(d / max(t, 1), text=f"{d:,} of {t:,} requests done"))
        bar.empty()
        ss["haz_result"] = {"df": out, "stats": stats, "hazards": picked, "lat": lat, "lon": lon}
    _show_results()


def _show_results() -> None:
    res = ss.get("haz_result")
    if not res:
        return
    df, stats = res["df"], res["stats"]
    C.section("Result")
    status_cols = [f"{h}_status" for h in res["hazards"] if f"{h}_status" in df.columns]
    summary = []
    for sc in status_cols:
        s = df[sc].astype(str)
        summary.append({"Hazard": sc[:-7], "OK": int(s.eq("OK").sum()), "Skipped": int(s.str.startswith("SKIPPED").sum()),
                        "Errors": int(s.str.startswith("ERROR").sum())})
    C.kpis([("Rows", f"{len(df):,}", "looked up", "#14304D"), ("Requests sent", f"{stats['unique_requests']:,}", "after removing duplicates", "#1F4A75"),
            ("Errors", f"{stats['errors']:,}", "see the status columns", "#B23A48" if stats["errors"] else "#2E7D5B")])
    C.dataframe(pd.DataFrame(summary), hide_index=True, **C.STRETCH)
    new_cols = [c for h in res["hazards"] for c in li.HAZARDS[h]["cols"] + [f"{h}_status"] if c in df.columns]
    colour_by = st.selectbox("Colour the map by", ["(none)"] + [c for c in new_cols if not c.endswith("_status")], key="haz_colour")
    m = df.copy()
    cats = C.category_colors(m[colour_by]) if colour_by != "(none)" else {}
    m["fill_color"] = [cats.get(str(v), [47, 109, 181, 210]) for v in m[colour_by]] if cats else [[47, 109, 181, 210]] * len(m)
    tip_cols = ([colour_by] if colour_by != "(none)" else [])
    C.show_map(m, res["lat"], res["lon"], tooltip=("<b>" + colour_by + "</b>: {" + colour_by + "}") if tip_cols else "", tooltip_cols=tip_cols, height=380)
    C.dataframe(df, hide_index=True, height=300, **C.STRETCH)
    stamp = exports.stamp()
    C.downloads("Hazards", "_".join(res["hazards"]), {f"hazards_{stamp}.csv": exports.csv_bytes(df),
                                                       f"hazards_{stamp}.xlsx": exports.xlsx_bytes({"Hazards": df, "Summary": pd.DataFrame(summary)})},
                {"hazards": res["hazards"], "rows": len(df), "requests_sent": stats["unique_requests"], "errors": stats["errors"]}, key="haz_dl")
