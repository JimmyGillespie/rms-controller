"""6 - AAL and location information (one row per location, one AAL column per peril and perspective)."""
from __future__ import annotations

import time

import pandas as pd
import streamlit as st

from .. import exports, jobs
from ..config import PERSPECTIVE_CODES
from ..riskdata import diagnose_location_aal, location_aal_by_peril
from . import common as C

ss = st.session_state
FEATURE = "location_aal"


def _work(job, rd, ids, persps, max_rows, details, refresh) -> dict:
    """Runs on the server in the background: nothing in here touches the page."""
    t0 = time.time()
    df, log = location_aal_by_peril(rd, [{"analysis_id": i, "perspectives": persps} for i in ids], progress=job.progress, max_rows=max_rows,
                                    with_details=details, refresh_locations=refresh)
    return {"df": df, "log": log, "ids": ids, "persps": persps, "seconds": time.time() - t0, "max_rows": max_rows, "details": details}


def render(conn: C.Conn) -> None:
    C.title("AAL and location information", "Pick analyses; get every location with its address, TIV and the AAL for each peril side by side.")
    job = jobs.latest(conn.owner, FEATURE)
    running = job is not None and job.running
    ids = C.pick_analyses(conn, "la", multi=True)

    a, b, c, d = st.columns([1.2, 1.4, 2.4, 1.8])
    persps = a.multiselect("Perspectives", PERSPECTIVE_CODES, default=["GR"], key="la_persp",
                           help="Each perspective must have been saved by the analysis's output profile. One column per peril and perspective.")
    max_rows = b.number_input("Locations per analysis (0 = all)", min_value=0, value=0, step=1000, key="la_toprows",
                              help="Reads only the top N locations by AAL. Much quicker for a big portfolio.")
    details = c.checkbox("Add address, TIV and coordinates from the EDM", value=True, key="la_details",
                         help="Reads every location in the EDM, which is the slow part for a big EDM. Untick it for a quick AAL-only list.")
    refresh = d.checkbox("Re-read the EDM locations", value=False, key="la_refresh", disabled=not details,
                         help="The EDM's locations are kept for 10 minutes so a second run is quick. Tick this after the EDM has been changed (for example geocoded).")

    if not ids:
        st.info("Select one or more analyses above.")
    elif not persps:
        st.info("Choose at least one perspective.")
    else:
        st.caption(f"{len(ids)} analysis(es) x {len(persps)} perspective(s). Grouped (All Perils) analyses have no location-level results and are skipped.")
        g1, g2 = st.columns([1.3, 1.3])
        go = g1.button("Get AAL and location info", type="primary", key="la_go", disabled=running)
        test = g2.button("Test the first analysis (quick)", key="la_test", disabled=running,
                         help="Runs each step on a small sample and says exactly which one fails and why.")
        if go and C.need_key(conn, "risk"):
            jobs.start(FEATURE, conn.owner, _work, conn.risk(), list(ids), list(persps), int(max_rows) or None, bool(details), bool(refresh), title="Location AAL")
            st.rerun()
        if test and C.need_key(conn, "risk"):
            with st.spinner("Checking each step..."):
                ss["la_diag"] = {"id": ids[0], "steps": diagnose_location_aal(conn.risk(), ids[0], persps[0]), "persp": persps[0]}
    d = ss.get("la_diag")
    if d:
        C.section(f"Test of analysis {d['id']} ({d['persp']})")
        for s in d["steps"]:
            st.markdown(f"{':green[OK]' if s['OK'] else ':red[PROBLEM]'}  **{s['Step']}**  -  {s['Detail']}")

    if job is None:
        return
    if job.running:
        C.section("Running")
        C.job_progress(job)
    elif job.state == "failed":
        st.error(f"The run stopped: {job.error}")
        with st.expander("Technical detail"):
            st.code(job.trace, language=None)
    else:
        _show_results(job.result, job)


def _show_results(res: dict, job) -> None:
    df, log = res["df"], res["log"]
    C.section("Result")
    aal_cols = [c for c in df.columns if " AAL (" in c]
    bad = log[~log["Status"].astype(str).str.startswith("OK")] if not log.empty else log
    C.kpis([("Locations", f"{len(df):,}", "rows", "#14304D"), ("AAL columns", f"{len(aal_cols):,}", "peril x perspective", "#1F4A75"),
            ("Problems", f"{len(bad):,}", "see the log below", "#B23A48" if len(bad) else "#2E7D5B"),
            ("Time", f"{res['seconds']:.0f} s", "server time", "#8A94A6")])
    if len(bad):
        st.warning("Some analyses were skipped or returned no location AAL. The reason for each is in the log.")
    elif "AAL only" in " ".join(log["Status"].astype(str)):
        st.warning("Some rows came back without address details - see the log.")
    with st.expander("Log - one row per analysis and perspective", expanded=bool(len(bad))):
        C.dataframe(log, hide_index=True, **C.STRETCH)
    if df.empty:
        return
    if aal_cols:
        colour = st.selectbox("Size the map by", aal_cols, key="la_map_col")
        m = df[df["Latitude"].notna()] if "Latitude" in df.columns else df
        if len(m):
            vals = pd.to_numeric(m[colour], errors="coerce").fillna(0)
            top = float(vals.max() or 1)
            m = m.assign(fill_color=[[200, 67, 75, 210] if v / top >= 0.5 else [224, 161, 0, 210] if v / top >= 0.15 else [47, 109, 181, 210] for v in vals],
                         tip_name=m["Location Name"].astype(str) + " " + m["Street Address"].astype(str))
            C.show_map(m, "Latitude", "Longitude", radius_col=colour, tooltip="<b>{tip_name}</b><br/>" + colour + ": {" + colour + "}",
                       tooltip_cols=["tip_name", colour], height=380)
        else:
            st.caption("No coordinates to plot (location details were not read, or the EDM has none).")
    C.dataframe(df, hide_index=True, height=360, **C.STRETCH)
    stamp = exports.stamp()
    C.downloads("Location AAL", f"{len(df)}_locations",
                {f"location_aal_{stamp}.csv": lambda: exports.csv_bytes(df),
                 f"location_aal_{stamp}.xlsx": lambda: exports.xlsx_bytes({"Location AAL by Peril": df, "Log": log})},
                {"analyses": res["ids"], "perspectives": res["persps"], "locations": len(df), "max_rows": res["max_rows"]}, key="la_dl", sig=(id(job), len(df)))
    if st.button("Clear this result", key="la_clear"):
        jobs.clear(job.owner, FEATURE)
        ss.pop("la_dl_prep", None)
        st.rerun()
