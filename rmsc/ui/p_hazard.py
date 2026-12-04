"""2 - Location Intelligence layers: pick from the full US / Canada / Caribbean catalog (or type another) and run them for a list of locations."""
from __future__ import annotations

import json
import re

import pandas as pd
import streamlit as st

from .. import exports, li
from . import common as C

ss = st.session_state
DEFAULT_SEL = {"eq", "mmi"}
XLSX_MAX_ROWS = 50_000
PREVIEW_ROWS = 500


def _pick(label: str, columns: list, guess: str, key: str, required: bool = False) -> str:
    opts = ["(none)"] + list(columns)
    v = st.selectbox(label + (" *" if required else ""), opts, index=opts.index(guess) if guess in opts else 0, key=f"{key}_{C.colsig(columns)}")
    return "" if v == "(none)" else v


def _apply_quick() -> None:
    name = ss.get("haz_quick")
    if name and name != li.QUICK_PICKS[0]:
        ss["haz_sel"] = li.quick_pick(name)
        ss["haz_ver"] = ss.get("haz_ver", 0) + 1                      # a new editor key, so the ticks change on screen
    ss["haz_quick"] = li.QUICK_PICKS[0]


def _layer_picker() -> list:
    """The catalog as a table with a Use tick per layer, quick picks, and a box for a layer that is not listed. -> layer ids."""
    sel = ss.setdefault("haz_sel", set(DEFAULT_SEL))
    c1, c2 = st.columns([1.4, 3])
    c1.selectbox("Quick pick", li.QUICK_PICKS, key="haz_quick", on_change=_apply_quick, help="Tick whole groups at once. You can still change single layers below.")
    c2.caption("Every layer on the US / Canada / Caribbean list of the RMS Location Intelligence API. Risk score and loss cost layers use the construction, "
               "occupancy, year built, stories and value columns if you map them (otherwise RMS applies its defaults).")
    table = li.layer_table()
    table.insert(0, "Use", table["Id"].isin(sel))
    shown = table.drop(columns=["Id"])
    edited = st.data_editor(shown, hide_index=True, height=440, key=f"haz_tbl_{ss.get('haz_ver', 0)}", disabled=[c for c in shown.columns if c != "Use"],
                            column_config={"Use": st.column_config.CheckboxColumn("Use", width="small"), "Group": st.column_config.TextColumn(width="medium"),
                                           "Layer": st.column_config.TextColumn(width="medium"), "Type": st.column_config.TextColumn(width="small"),
                                           "Region": st.column_config.TextColumn(width="medium"), "What you get": st.column_config.TextColumn(width="large"),
                                           "Layer code": st.column_config.TextColumn(width="medium")},
                            **C.STRETCH)
    ss["haz_sel"] = set(table.loc[edited["Use"].values, "Id"])
    ids = [h for h in table["Id"] if h in ss["haz_sel"]]
    with st.expander("Another layer (one that is not in the list)"):
        a, b = st.columns([3, 1.5])
        path = a.text_input("Layer code - the part after /li/", key="haz_custom_path", placeholder="us_xx_yyy/latest",
                            help="Any Location Intelligence layer is called the same way, POST /li/<layer>/<version>. Use this for a layer or version not listed above.")
        kind = b.selectbox("Type of layer", ["auto", "hazard", "risk_score", "loss_cost"], format_func=lambda k: "Detect from the name" if k == "auto" else li.KIND_LABEL[k],
                           key="haz_custom_kind", help="Hazard sends the location only; risk score and loss cost also send the construction, occupancy and values. "
                                                       "'Detect' reads it from the name (..._loss_cost, ..._risk_score, otherwise hazard).")
        if path.strip():
            if re.fullmatch(r"[A-Za-z0-9_]+/[A-Za-z0-9._]+", path.strip()):
                ids.append(f"custom:{li.guess_kind(path) if kind == 'auto' else kind}:{path.strip()}")
            else:
                st.warning("Use the form  layer_name/version, for example  us_ws_loss_cost/25.0")
    return ids


def render(conn: C.Conn) -> None:
    C.title("Location Intelligence layers", "Pick the layers you want, run them for a list of locations, and download the result.")
    geo = ss.get("geo_result")
    has_geo = bool(geo and "latitude" in geo["df"].columns and geo["df"]["geo_status"].eq("OK").any())
    if st.radio("Locations", (["Use the Geocoder results"] if has_geo else []) + ["Upload a file"], horizontal=True, key="haz_src") == "Use the Geocoder results":
        df = geo["df"][geo["df"]["geo_status"].eq("OK")].reset_index(drop=True)
        st.caption(f"{len(df):,} geocoded location(s) from the Geocoder screen.")
        defaults = {"lat": "latitude", "lon": "longitude", "state": "match_state", "street": "match_street", "city": "match_city", "postal": "match_postal",
                    "country": "match_country"}
    else:
        df = C.read_table(st.file_uploader("Drag and drop a CSV or Excel file (needs latitude, longitude and state / province)", type=["csv", "xlsx"], key="haz_up"))
        defaults = {}
    if df is None or df.empty:
        st.info("Choose locations to continue.")
        _show_results()
        return
    cl = list(df.columns)

    def guess(field, *aliases):
        d = defaults.get(field, "")
        return d if d in cl else li.guess_column(cl, *aliases)

    st.markdown("**Which columns hold what?**")
    a = st.columns(7)
    with a[0]:
        lat = _pick("Latitude", cl, guess("lat", "latitude", "lat"), "haz_c_lat", True)
    with a[1]:
        lon = _pick("Longitude", cl, guess("lon", "longitude", "lon", "lng"), "haz_c_lon", True)
    with a[2]:
        state = _pick("State / province", cl, guess("state", "state", "stcd", "admin1", "statecode", "province", "match_state"), "haz_c_state")
    with a[3]:
        country = _pick("Country (optional)", cl, guess("country", "country", "countrycode"), "haz_c_country")
    with a[4]:
        street = _pick("Street", cl, guess("street", "street", "streetaddress", "address"), "haz_c_street")
    with a[5]:
        city = _pick("City", cl, guess("city", "city"), "haz_c_city")
    with a[6]:
        postal = _pick("Zip / postcode", cl, guess("postal", "zip", "postal", "postalcode"), "haz_c_zip")
    cols = {"lat": lat, "lon": lon, "state": state, "country": country, "street": street, "city": city, "postal": postal}
    with st.expander("Optional columns used by the risk score and loss cost layers (construction, occupancy, values)"):
        b = st.columns(7)
        for i, (f, lab, al) in enumerate([("construction", "Construction (ATC code)", ("construction", "bldgclass")), ("occupancy", "Occupancy (ATC code)", ("occupancy", "occtype")),
                                          ("year_built", "Year built", ("yearbuilt",)), ("stories", "Stories", ("stories", "numstories")),
                                          ("bldg", "Building value", ("building", "buildingvalue", "eqcv1val")), ("contents", "Contents value", ("contents", "eqcv2val")),
                                          ("bi", "BI value", ("bi", "eqcv3val"))]):
            with b[i]:
                cols[f] = _pick(lab, cl, li.guess_column(cl, *al), f"haz_c_{f}")

    C.section("Which layers?")
    picked = _layer_picker()
    if not picked:
        st.info("Tick at least one layer.")
        _show_results()
        return
    missing = [n for n, v in (("latitude", lat), ("longitude", lon)) if not v]
    if missing:
        st.warning("Choose the " + " and ".join(missing) + " column" + ("s" if len(missing) > 1 else "") + " above.")
        _show_results()
        return

    o1, o2 = st.columns([1.2, 2.8])
    first_n = o1.number_input("Try the first N rows (0 = all)", min_value=0, value=0, step=100, key="haz_first",
                              help="Quick way to test a choice of layers before paying for the whole list.")
    with o2.expander("Layer options (advanced)"):
        opt_txt = st.text_area("Extra layer options as JSON", key="haz_opts", height=70, placeholder='{"someOption": "value"}',
                               help="Sent as layerOptions to the risk score and loss cost layers you picked. Leave blank to use RMS's defaults.")
    options = None
    if opt_txt.strip():
        try:
            options = json.loads(opt_txt)
            if not isinstance(options, dict):
                raise ValueError("not an object")
        except ValueError:
            st.warning("The layer options are not valid JSON (it must look like {\"name\": \"value\"}). They will be ignored until fixed.")
            options = None
    sub = df.head(int(first_n)) if first_n else df
    mapped = [c for c in cols.values() if c]
    sig = (len(sub), tuple(sorted(cols.items())), tuple(sorted(picked)), int(pd.util.hash_pandas_object(sub[mapped].astype(str), index=False).sum() % (2 ** 62)) if mapped else 0)
    if ss.get("_haz_count", (None, None))[0] != sig:
        ss["_haz_count"] = (sig, li.count_requests(sub, cols, picked))
    total, sendable = ss["_haz_count"][1]
    C.kpis([("Locations", f"{len(sub):,}", "to look up", "#14304D"), ("Layers", str(len(picked)), "selected", "#1F4A75"),
            ("Requests", f"{sendable:,}", f"{total - sendable:,} not sent (duplicates or not applicable)" if total != sendable else "none skipped", "#B7791F")])
    ok = st.checkbox(f"I understand these lookups may be chargeable. Send {sendable:,} request(s).", key="haz_confirm")
    workers = st.slider("Parallel requests", 1, 12, 6, key="haz_workers", help="Lower this if RMS returns 'too many requests' (429).")
    if st.button("Run layers", type="primary", key="haz_go", disabled=not ok or sendable == 0) and C.need_key(conn, "li"):
        bar = st.progress(0.0, text="Looking up layers...")
        out, stats = li.run_hazards(conn.http(), conn.host, conn.li_key, sub, cols, picked, workers=workers, options=options,
                                    progress=lambda d, t: bar.progress(d / max(t, 1), text=f"{d:,} of {t:,} requests done"))
        bar.empty()
        summary = li.layer_summary(out, picked)
        stamp = exports.stamp()
        files = {f"layers_{stamp}.csv": exports.csv_bytes(out), f"layer_summary_{stamp}.csv": exports.csv_bytes(summary)}
        if len(out) <= XLSX_MAX_ROWS:
            files[f"layers_{stamp}.xlsx"] = exports.xlsx_bytes({"Layers": out, "Summary": summary})
        ss["haz_result"] = {"df": out, "stats": stats, "hazards": picked, "lat": lat, "lon": lon, "summary": summary, "files": files}
    _show_results()


def _show_results() -> None:
    res = ss.get("haz_result")
    if not res:
        return
    df, stats = res["df"], res["stats"]
    C.section("Result")
    C.kpis([("Rows", f"{len(df):,}", "looked up", "#14304D"), ("Requests sent", f"{stats['unique_requests']:,}", "after removing duplicates", "#1F4A75"),
            ("Skipped", f"{stats['skipped']:,}", "layer does not apply to the row", "#8A94A6"),
            ("Errors", f"{stats['errors']:,}", "see the table below", "#B23A48" if stats["errors"] else "#2E7D5B")])
    C.dataframe(res["summary"], hide_index=True, **C.STRETCH)
    if stats["errors"]:
        st.warning("Some requests were refused by RMS. 'Most common error' shows why, for example a layer your licence does not include or a bad version.")
    new_cols = li.hazard_columns(df, res["hazards"])
    if st.checkbox("Show a map", value=False, key="haz_show_map"):
        pick = [c for c in new_cols if not c.endswith("_status") and not c.endswith("_warnings")]
        colour_by = st.selectbox("Colour the map by", ["(none)"] + pick, key="haz_colour")
        m = df.copy()
        cats = C.category_colors(m[colour_by]) if colour_by != "(none)" else {}
        m["fill_color"] = [cats.get(str(v), [47, 109, 181, 210]) for v in m[colour_by]] if cats else [[47, 109, 181, 210]] * len(m)
        tip = [colour_by] if colour_by != "(none)" else []
        C.show_map(m, res["lat"], res["lon"], tooltip=("<b>" + colour_by + "</b>: {" + colour_by + "}") if tip else "", tooltip_cols=tip, height=380)
    st.caption(f"Preview of the first {min(len(df), PREVIEW_ROWS):,} rows - the downloads have every row and every column.")
    C.dataframe(df, max_rows=PREVIEW_ROWS, hide_index=True, height=320, **C.STRETCH)
    C.downloads("Layers", "_".join(h.split(":")[-1].split("/")[0] for h in res["hazards"])[:60], res["files"],
                {"layers": res["hazards"], "rows": len(df), "errors": stats["errors"]}, key="haz_dl")
