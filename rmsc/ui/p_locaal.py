"""6 - AAL and location information (one row per location, one AAL column per peril and perspective)."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from .. import exports
from ..config import PERSPECTIVE_CODES
from ..riskdata import location_aal_by_peril
from . import common as C

ss = st.session_state


def render(conn: C.Conn) -> None:
    C.title("AAL and location information", "Pick analyses; get every location with its address, TIV and the AAL for each peril side by side.")
    ids = C.pick_analyses(conn, "la", multi=True)
    persps = st.multiselect("Perspectives", PERSPECTIVE_CODES, default=["GR"], key="la_persp",
                            help="Each perspective must have been saved by the analysis's output profile. One column per peril and perspective.")
    if not ids:
        st.info("Select one or more analyses above.")
        _show_results()
        return
    if not persps:
        st.info("Choose at least one perspective.")
        return
    st.caption(f"{len(ids)} analysis(es) x {len(persps)} perspective(s). Grouped (All Perils) analyses have no location-level results and are skipped.")
    if st.button("Get AAL and location info", type="primary", key="la_go") and C.need_key(conn, "risk"):
        bar = st.progress(0.0, text="Starting...")
        df, log = location_aal_by_peril(conn.risk(), [{"analysis_id": i, "perspectives": persps} for i in ids],
                                        progress=lambda f, t: bar.progress(min(max(f, 0.0), 1.0), text=t))
        bar.empty()
        ss["la_result"] = {"df": df, "log": log, "ids": ids, "persps": persps}
    _show_results()


def _show_results() -> None:
    res = ss.get("la_result")
    if not res:
        return
    df, log = res["df"], res["log"]
    C.section("Result")
    aal_cols = [c for c in df.columns if " AAL (" in c]
    bad = log[~log["Status"].astype(str).str.startswith("OK")] if not log.empty else log
    C.kpis([("Locations", f"{len(df):,}", "rows", "#14304D"), ("AAL columns", f"{len(aal_cols):,}", "peril x perspective", "#1F4A75"),
            ("Skipped / problems", f"{len(bad):,}", "see the log below", "#B23A48" if len(bad) else "#2E7D5B")])
    if len(bad):
        st.warning("Some analyses were skipped or returned no location AAL. Details are in the log.")
    with st.expander("Log (one row per analysis and perspective)", expanded=bool(len(bad))):
        C.dataframe(log, hide_index=True, **C.STRETCH)
    if df.empty:
        return
    if aal_cols:
        colour = st.selectbox("Size the map by", aal_cols, key="la_map_col")
        m = df.copy()
        vals = pd.to_numeric(m[colour], errors="coerce").fillna(0)
        top = float(vals.max() or 1)
        m["fill_color"] = [[200, 67, 75, 210] if v / top >= 0.5 else [224, 161, 0, 210] if v / top >= 0.15 else [47, 109, 181, 210] for v in vals]
        m["tip_name"] = m["Location Name"].astype(str) + " " + m["Street Address"].astype(str)
        C.show_map(m, "Latitude", "Longitude", radius_col=colour, tooltip="<b>{tip_name}</b><br/>" + colour + ": {" + colour + "}",
                   tooltip_cols=["tip_name", colour], height=380)
    C.dataframe(df, hide_index=True, height=360, **C.STRETCH)
    stamp = exports.stamp()
    C.downloads("Location AAL", f"{len(df)}_locations", {f"location_aal_{stamp}.csv": exports.csv_bytes(df),
                                                       f"location_aal_{stamp}.xlsx": exports.xlsx_bytes({"Location AAL by Peril": df, "Log": log})},
                {"analyses": res["ids"], "perspectives": res["persps"], "locations": len(df)}, key="la_dl")
