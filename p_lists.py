"""4 - All EDMs and analyses in a list."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from .. import analyses as an
from .. import exports
from ..config import redact
from ..riskdata import edms_frame
from . import common as C

ss = st.session_state


def render(conn: C.Conn) -> None:
    C.title("EDMs and analyses", "Everything in the tenant as a searchable list you can download.")
    kind = st.radio("Show", ["Analyses", "EDMs"], horizontal=True, key="lst_kind")
    if kind == "EDMs":
        _edms(conn)
    else:
        _analyses(conn)


def _edms(conn: C.Conn) -> None:
    c1, c2, c3 = st.columns([2, 1.4, 1.6])
    mx = c2.number_input("Max to read (0 = all)", min_value=0, value=0, step=1000, key="lst_edm_max")
    if c3.button("Refresh EDMs from RMS" if ss.get("edms_df") is not None else "Load EDMs from RMS", type="primary", key="lst_edm_load",
                 **C.STRETCH) and C.need_key(conn, "risk"):
        bar = st.progress(0.0, text="Reading EDMs...")
        items, err = conn.risk().list_edms(int(mx) or None, progress=lambda n: bar.progress(min(0.95, n / 20000), text=f"{n:,} EDMs read"))
        bar.empty()
        if err and not items:
            st.error("Could not read the EDMs. " + redact(err, conn.risk_key))
        else:
            if err:
                st.warning("Stopped early: " + redact(err, conn.risk_key))
            df = edms_frame(items)
            if "exposureName" in df.columns:
                df = df.sort_values("exposureName", key=lambda s: s.astype(str).str.lower()).reset_index(drop=True)
            ss["edms_df"], ss["edms_loaded"] = df, pd.Timestamp.now().strftime("%d/%m/%Y %H:%M")
    df = ss.get("edms_df")
    c1.caption(f"{len(df):,} EDMs loaded {ss.get('edms_loaded', '')}" if df is not None else "Not loaded yet.")   # after the load
    if df is None:
        return
    q = st.text_input("Search", key="lst_edm_q", placeholder="EDM name or ID")
    view = df if not q.strip() else df[df.astype(str).apply(lambda col: col.str.contains(q.strip(), case=False, regex=False, na=False)).any(axis=1)]
    st.caption(f"{len(view):,} of {len(df):,} shown")
    C.dataframe(view, hide_index=True, height=480, column_config=C.numeric_cfg(view), **C.STRETCH)
    stamp = exports.stamp()
    C.downloads("EDM list", f"{len(view)}_edms",
                {f"edms_{stamp}.csv": exports.csv_bytes(view), f"edms_{stamp}.xlsx": exports.xlsx_bytes({"EDMs": view}),
                 f"edm_inventory_{stamp}.csv": exports.csv_bytes(an.edms_macro_layout(view))},
                {"rows": len(view), "search": q}, key="lst_edm_dl")
    st.caption("edm_inventory_*.csv has the same columns as your Py_GetEDM script (ExposureID, ExposureName, ServerID, CreatedAt, UpdatedAt).")


def _analyses(conn: C.Conn) -> None:
    with st.expander("Read only some analyses (advanced)"):
        st.caption("A filter is passed to RMS as typed, for example:  analysisName LIKE \"%Quote%\"   or   exposureName = \"EDM-A\"   or   createDate >= 2026-11-01.  "
                   "Leave it blank to read everything.")
        flt = st.text_input("RMS filter", key="lst_flt", placeholder='analysisName LIKE "%Quote%"')
    c1, c2, c3 = st.columns([2.4, 1.4, 1.6])
    mx = c2.number_input("Max to read (0 = all)", min_value=0, value=0, step=1000, key="lst_an_max")
    df = ss.get("analyses_df")
    if c3.button("Refresh analyses from RMS" if df is not None else "Load analyses from RMS", type="primary", key="lst_an_load", **C.STRETCH) \
            and C.need_key(conn, "risk"):
        df = C.load_analyses(conn, flt, int(mx) or None)
    c1.caption(f"{len(df):,} analyses loaded {ss.get('analyses_loaded', '')}" if df is not None else "Not loaded yet.")
    if df is None or df.empty:
        return
    f1, f2, f3, f4 = st.columns([2, 2, 2, 1.3])
    q = f1.text_input("Search name, EDM, peril, user or ID", key="lst_an_q")
    edms = f2.multiselect("EDM", sorted(df["exposureName"].dropna().astype(str).unique()) if "exposureName" in df else [], key="lst_an_edm")
    perils = f3.multiselect("Peril", sorted(df["peril"].dropna().astype(str).unique()) if "peril" in df else [], key="lst_an_peril")
    groups = f4.checkbox("Include groups", value=True, key="lst_an_groups")
    view = C.filter_text(df, q)
    if edms:
        view = view[view["exposureName"].astype(str).isin(edms)]
    if perils:
        view = view[view["peril"].astype(str).isin(perils)]
    if not groups and "isGroup" in view:
        view = view[~view["isGroup"].astype(str).str.lower().eq("true")]
    st.caption(f"{len(view):,} of {len(df):,} shown, newest first")
    show = view.drop(columns=[c for c in ("created",) if c in view.columns])
    C.dataframe(show, hide_index=True, height=520, column_config=C.numeric_cfg(show), **C.STRETCH)
    if "exposureName" in view and len(view):
        with st.expander("Count by EDM"):
            C.dataframe(view.groupby("exposureName").size().sort_values(ascending=False).rename("Analyses").reset_index(), hide_index=True, **C.STRETCH)
    stamp = exports.stamp()
    C.downloads("Analysis list", f"{len(view)}_analyses",
                {f"analyses_{stamp}.csv": exports.csv_bytes(show), f"analyses_{stamp}.xlsx": exports.xlsx_bytes({"Analyses": show}),
                 f"RMS_Analyses_All_{stamp}.csv": exports.csv_bytes(an.analyses_macro_layout(view), bom=False)},
                {"rows": len(show), "search": q, "edms": edms, "perils": perils, "rms_filter": flt}, key="lst_an_dl")
    st.caption("RMS_Analyses_All_*.csv has the same columns as your GetAllAnalysis script and macro.")
