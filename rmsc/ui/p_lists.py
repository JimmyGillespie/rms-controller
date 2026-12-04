"""4 - All EDMs and analyses in a list (analyses newest created first by default)."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from .. import analyses as an
from .. import exports
from .. import search as S
from ..config import redact
from ..riskdata import edms_frame
from . import common as C

ss = st.session_state


def render(conn: C.Conn) -> None:
    C.title("EDMs and analyses", "Everything in the tenant as a searchable, filterable list you can download. Analyses are newest created first.")
    if st.radio("Show", ["Analyses", "EDMs"], horizontal=True, key="lst_kind") == "EDMs":
        _edms(conn)
    else:
        _analyses(conn)


def load_edms(conn: C.Conn, max_rows) -> None:
    bar = st.progress(0.0, text="Reading EDMs...")
    items, err = conn.risk().list_edms(max_rows, progress=lambda n: bar.progress(min(0.95, n / 20000), text=f"{n:,} EDMs read"))
    bar.empty()
    if err and not items:
        st.error("Could not read the EDMs. " + redact(err, conn.risk_key))
        return
    if err:
        st.warning("Stopped early: " + redact(err, conn.risk_key))
    df = edms_frame(items)
    if "exposureName" in df.columns:
        df = df.sort_values("exposureName", key=lambda s: s.astype(str).str.lower()).reset_index(drop=True)
    ss["edms_df"], ss["edms_loaded"] = df, pd.Timestamp.now().strftime("%d/%m/%Y %H:%M")


def _edms(conn: C.Conn) -> None:
    c1, c2, c3 = st.columns([2, 1.4, 1.6])
    mx = c2.number_input("Max to read (0 = all)", min_value=0, value=0, step=1000, key="lst_edm_max")
    if c3.button("Refresh EDMs from RMS" if ss.get("edms_df") is not None else "Load EDMs from RMS", type="primary", key="lst_edm_load", **C.STRETCH) and C.need_key(conn, "risk"):
        load_edms(conn, int(mx) or None)
    df = ss.get("edms_df")
    c1.caption(f"{len(df):,} EDMs loaded {ss.get('edms_loaded', '')}" if df is not None else "Not loaded yet.")
    if df is None:
        return
    s1, s2 = st.columns([5, 1.4])
    q = s1.text_input("Search EDM name or ID", key="lst_edm_q", placeholder="Amtrust*    -old    name:*Q3*    id:155874",
                      help="Every word must match. * ? and % are wildcards, -word leaves it out, a|b means either, id:155874 is that ID exactly.")
    mode = s2.selectbox("Match", S.MODES, key="lst_edm_mode")
    view, query = S.search_edms(df, q, mode)
    if query.error:
        st.warning(query.error)
    elif q.strip():
        st.caption("Searching for: " + query.describe())
    st.caption(f"{len(view):,} of {len(df):,} shown")
    C.dataframe(view, hide_index=True, height=480, column_config=C.numeric_cfg(view), **C.STRETCH)
    stamp = exports.stamp()
    C.downloads("EDM list", f"{len(view)}_edms", {f"edms_{stamp}.csv": exports.csv_bytes(view), f"edm_inventory_{stamp}.csv": exports.csv_bytes(an.edms_macro_layout(view))},
                {"rows": len(view), "search": q}, key="lst_edm_dl")
    st.caption("edm_inventory_*.csv has the same columns as your Py_GetEDM script.")


def _analyses(conn: C.Conn) -> None:
    df = C.analyses_loader(conn, "lst")
    if df is None or df.empty:
        return
    view, query = C.search_controls(df, "lst_an")
    st.caption(f"{len(view):,} of {len(df):,} shown")
    shown = view.head(C.DISPLAY_ROWS).drop(columns=["_search", "created"], errors="ignore")
    shown.insert(0, "Created", C.created_text(view.head(C.DISPLAY_ROWS)))
    C.dataframe(shown, hide_index=True, height=520, column_config=C.numeric_cfg(shown), **C.STRETCH)
    if "exposureName" in view and len(view):
        with st.expander("Count by EDM"):
            C.dataframe(view.groupby("exposureName").size().sort_values(ascending=False).rename("Analyses").reset_index(), hide_index=True, **C.STRETCH)
    stamp = exports.stamp()
    full = view.drop(columns=["_search", "created"], errors="ignore")
    C.downloads("Analysis list", f"{len(view)}_analyses", {f"analyses_{stamp}.csv": exports.csv_bytes(full),
                                                           f"RMS_Analyses_All_{stamp}.csv": exports.csv_bytes(an.analyses_macro_layout(view), bom=False)},
                {"rows": len(view), "search": ss.get("lst_an_q", "")}, key="lst_an_dl")
    st.caption("RMS_Analyses_All_*.csv has the same columns as your GetAllAnalysis script and macro.")
