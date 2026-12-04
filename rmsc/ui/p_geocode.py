"""1 - Geocoder + map."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from .. import exports, li
from ..config import resolution_color
from . import common as C

ss = st.session_state
SAMPLE = pd.DataFrame({"Street": ["100 Chopin Plaza", "", ""], "City": ["Miami", "", ""], "County": ["", "", ""], "State": ["FL", "", ""],
                       "Zip": ["33131", "", ""], "Country": ["US", "", ""]})


def _pick(label: str, columns: list, guess: str, key: str) -> str:
    opts = ["(none)"] + list(columns)
    v = st.selectbox(label, opts, index=opts.index(guess) if guess in opts else 0, key=f"{key}_{C.colsig(columns)}")
    return "" if v == "(none)" else v


def render(conn: C.Conn) -> None:
    C.title("Geocoder", "Turn addresses into coordinates (or coordinates into addresses) and see them on a map.")
    reverse = st.radio("What do you want to do?", ["Addresses to coordinates", "Coordinates to addresses"], horizontal=True, key="geo_mode").startswith("Coordinates")
    if st.radio("Input", ["Upload a file", "Type or paste rows"], horizontal=True, key="geo_src") == "Upload a file":
        df = C.read_table(st.file_uploader("Drag and drop a CSV or Excel file here", type=["csv", "xlsx"], key="geo_up"))
    else:
        st.caption("One row per location. You can paste straight from Excel.")
        base = pd.DataFrame({"Latitude": ["37.5412", ""], "Longitude": ["-122.0606", ""], "Country": ["US", ""]}) if reverse else SAMPLE
        df = st.data_editor(base, num_rows="dynamic", hide_index=True, key="geo_editor_" + ("r" if reverse else "f"), **C.STRETCH)
        df = df[df.apply(lambda r: any(str(v).strip() for v in r), axis=1)].reset_index(drop=True)
    if df is None or df.empty:
        st.info("Add some rows to geocode.")
        _show_results()
        return
    cl = list(df.columns)
    st.markdown("**Which columns hold what?**")
    c = st.columns(6)
    if reverse:
        cols = {"lat": _pick("Latitude", cl, li.guess_column(cl, "latitude", "lat"), "geo_c_lat"),
                "lon": _pick("Longitude", cl, li.guess_column(cl, "longitude", "lon", "lng", "long"), "geo_c_lon"),
                "country": _pick("Country (optional)", cl, li.guess_column(cl, "country", "countrycode"), "geo_c_cty")}
    else:
        with c[0]:
            street = _pick("Street", cl, li.guess_column(cl, "street", "streetaddress", "address", "streetname"), "geo_c_street")
        with c[1]:
            city = _pick("City", cl, li.guess_column(cl, "city", "cityname"), "geo_c_city")
        with c[2]:
            county = _pick("County", cl, li.guess_column(cl, "county", "admin2"), "geo_c_county")
        with c[3]:
            state = _pick("State", cl, li.guess_column(cl, "state", "st", "stcd", "admin1", "statecode"), "geo_c_state")
        with c[4]:
            postal = _pick("Zip / postcode", cl, li.guess_column(cl, "zip", "zipcode", "postal", "postalcode", "pc"), "geo_c_zip")
        with c[5]:
            country = _pick("Country (optional)", cl, li.guess_column(cl, "country", "countrycode"), "geo_c_cty")
        cols = {"street": street, "city": city, "county": county, "state": state, "postal": postal, "country": country}
    c1, c2, c3 = st.columns([1.2, 1.2, 2])
    default_country = c1.text_input("Country if not in the file", value="US", max_chars=2, key="geo_country").strip().upper() or "US"
    workers = c2.slider("Parallel requests", 1, 12, 6, key="geo_workers", help="Lower this if RMS returns 'too many requests' (429).")
    if c3.button(f"Geocode {len(df):,} row(s)", type="primary", key="geo_go") and C.need_key(conn, "li"):
        bar = st.progress(0.0, text="Geocoding...")
        out = li.geocode_frame(conn.http(), conn.host, conn.li_key, df, cols, reverse=reverse, country=default_country, workers=workers,
                               progress=lambda d, t: bar.progress(d / max(t, 1), text=f"{d:,} of {t:,} done"))
        bar.empty()
        stamp = exports.stamp()
        ss["geo_result"] = {"df": out, "reverse": reverse, "files": {f"geocoded_{stamp}.csv": exports.csv_bytes(out), f"geocoded_{stamp}.xlsx": exports.xlsx_bytes({"Geocoded": out})}}
    _show_results()


def _show_results() -> None:
    res = ss.get("geo_result")
    if not res:
        return
    df: pd.DataFrame = res["df"]
    q = li.geocode_quality(df)
    C.section("Result")
    C.kpis([("Rows", f"{q['total']:,}", "sent", "#14304D"), ("Geocoded", f"{q['ok']:,}", "coordinates found", "#2E7D5B" if q["ok"] == q["total"] else "#B7791F"),
            ("Coarse match", f"{q['coarse']:,}", "postcode level or worse", "#B7791F" if q["coarse"] else "#2E7D5B"),
            ("Failed / skipped", f"{q['failed'] + q['skipped']:,}", f"{q['failed']} failed, {q['skipped']} skipped", "#B23A48" if q["failed"] else "#8A94A6")])
    bad = df[~df["geo_status"].eq("OK")]
    if len(bad):
        with st.expander(f"{len(bad):,} row(s) did not geocode"):
            C.dataframe(bad, hide_index=True, **C.STRETCH)
    m = df.copy()
    ok = m["geo_status"].eq("OK")
    m["fill_color"] = [resolution_color(r, o) for r, o in zip(m["resolution_code"], ok)]
    m["label"] = (m["match_street"].astype(str) + ", " + m["match_city"].astype(str)).str.strip(", ")
    C.section("Map")
    C.show_map(m[ok | m["latitude"].notna()], "latitude", "longitude", tooltip="<b>{label}</b><br/>{resolution_type}<br/>{geo_status}",
               tooltip_cols=["label", "resolution_type", "geo_status"])
    st.markdown('<div class="legend">Marker colour = precision: <span style="background:#228B22"></span>street level or better '
                '<span style="background:#FFC107"></span>postcode / city <span style="background:#DC3545"></span>county or coarser '
                '<span style="background:#D62728"></span>failed</div>', unsafe_allow_html=True)
    C.dataframe(df, hide_index=True, height=300, **C.STRETCH)
    C.downloads("Geocoder", f"{q['ok']}_of_{q['total']}", res["files"], {"rows": q["total"], "geocoded": q["ok"], "coarse": q["coarse"]}, key="geo_dl")
