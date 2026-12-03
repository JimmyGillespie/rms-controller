"""5 - Bulk delete analysis results, or EDMs, by name and / or ID."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from .. import analyses as an
from .. import exports
from ..config import DEFAULT_PROTECTED_IDS, DEFAULT_PROTECTED_NAMES
from ..riskdata import edms_frame
from . import common as C

ss = st.session_state


def render(conn: C.Conn) -> None:
    C.title("Bulk delete", "Select by name and / or ID, check the list, then delete. Deleting in RMS cannot be undone.")
    what = st.radio("What do you want to delete?", ["Analysis results", "EDMs"], horizontal=True, key="del_what")
    if what == "EDMs":
        _edms(conn)
    else:
        _analyses(conn)


# ---------------------------------------------------------------------------------------------- analyses
def _analyses(conn: C.Conn) -> None:
    df = C.analyses_loader(conn, "del")
    if df is None or df.empty:
        st.info("Load the analyses first - the delete list is built from them so you can see exactly what will go.")
        _show_last_log("analysis")
        return

    C.section("1. Choose what to delete")
    c1, c2 = st.columns(2)
    names_txt = c1.text_area("Names (one per line)", key="del_names", height=110, placeholder="Test_\nQuote_1: PORTFOLIO",
                             help="Matches the analysis name. Several lines = any of them.")
    ids_txt = c2.text_area("Analysis IDs (any layout)", key="del_ids", height=110, placeholder="2889629, 2888000\n74262",
                           help="Matches the long analysisId or the short appAnalysisId.")
    m1, m2 = st.columns([1.3, 3])
    mode = m1.selectbox("Name match", ["contains", "starts with", "exact", "regex"], key="del_mode")
    m2.caption("A row is selected when its name matches OR its ID is listed. The filters below then narrow it down (AND).")
    f1, f2, f3, f4 = st.columns(4)
    edms = f1.multiselect("Only in EDM", sorted(df["exposureName"].dropna().astype(str).unique()) if "exposureName" in df else [], key="del_edm")
    perils = f2.multiselect("Only peril", sorted(df["peril"].dropna().astype(str).unique()) if "peril" in df else [], key="del_peril")
    users = f3.multiselect("Only created by", sorted(df["username"].dropna().astype(str).unique()) if "username" in df else [], key="del_user")
    use_dates = f4.checkbox("Limit by created date", key="del_use_dates")
    d_from = d_to = None
    if use_dates:
        dc = st.columns(2)
        d_from = dc[0].date_input("From", key="del_from")
        d_to = dc[1].date_input("To", key="del_to")
    terms, ids = an.parse_lines(names_txt), an.parse_ids(ids_txt)
    with st.expander("Protected analyses (never deleted from here)"):
        prot_ids = an.parse_ids(st.text_area("Protected IDs", value="\n".join(sorted(DEFAULT_PROTECTED_IDS)), key="del_prot_ids", height=70))
        prot_names = an.parse_lines(st.text_area("Protected names", value="\n".join(sorted(DEFAULT_PROTECTED_NAMES)), key="del_prot_names", height=70))
        st.caption("The default is the in-force portfolio analysis used for marginal impact.")

    if not (terms or ids or edms or perils or users or use_dates):
        st.info("Enter a name or ID (or choose a filter) to build the list. Nothing is selected by default.")
        _show_last_log("analysis")
        return
    sel = an.select_analyses(df, terms=terms, mode=mode, ids=ids, edms=edms, perils=perils, users=users, created_from=d_from, created_to=d_to)
    if sel.empty:
        st.warning("Nothing matches.")
        _show_last_log("analysis")
        return
    sel = sel.assign(**{"Protected": an.protected_mask(sel, prot_ids, prot_names).values})
    have = set(sel["analysisId"].astype(str)) | set(sel["appAnalysisId"].astype(str) if "appAnalysisId" in sel else [])
    not_found = [i for i in ids if i not in have]
    if not_found:
        st.warning(f"{len(not_found)} listed ID(s) are not in the loaded analyses: {', '.join(not_found[:10])}" + (" ..." if len(not_found) > 10 else ""))

    C.section("2. Check the list")
    sel.insert(0, "Delete", ~sel["Protected"])
    show_cols = ["Delete", "Protected"] + [c for c in C.PICK_COLS if c in sel.columns]
    edited = st.data_editor(sel[show_cols], hide_index=True, height=min(420, 36 + 35 * len(sel)), key="del_editor",
                            disabled=[c for c in show_cols if c != "Delete"], column_config={**C.numeric_cfg(sel)}, **C.STRETCH)
    chosen = edited[edited["Delete"] & ~edited["Protected"]]
    chosen_ids = [str(i) for i in chosen["analysisId"]]
    n_prot = int(sel["Protected"].sum())
    C.kpis([("Matched", f"{len(sel):,}", "by your name / ID / filters", "#14304D"),
            ("Protected", f"{n_prot:,}", "will not be deleted", "#B7791F" if n_prot else "#8A94A6"),
            ("To delete", f"{len(chosen_ids):,}", "ticked in the list", "#B23A48" if chosen_ids else "#8A94A6")])
    if not chosen_ids:
        _show_last_log("analysis")
        return
    groups = chosen[chosen["isGroup"].astype(str).str.lower().eq("true")] if "isGroup" in chosen else chosen.iloc[0:0]
    if len(groups):
        st.warning(f"{len(groups)} of these are grouped (All Perils) analyses.")

    C.section("3. Delete")
    stamp = exports.stamp()
    backup = exports.csv_bytes(sel[sel["analysisId"].astype(str).isin(chosen_ids)].drop(columns=["Delete"], errors="ignore"))
    st.download_button("Download the list that will be deleted (CSV)", data=backup, file_name=f"to_delete_{stamp}.csv", mime="text/csv", key="del_backup_dl")
    phrase = f"DELETE {len(chosen_ids)}"
    typed = st.text_input(f"Type  {phrase}  to confirm", key="del_confirm", placeholder=phrase)
    verify = st.checkbox("Check afterwards that each analysis is really gone", value=True, key="del_verify")
    if st.button(f"Delete {len(chosen_ids):,} analysis result(s)", type="primary", key="del_go", disabled=typed.strip() != phrase) \
            and C.need_key(conn, "risk"):
        saved = C.get_saver().save("Bulk delete", f"{len(chosen_ids)}_analyses_before", {f"to_delete_{stamp}.csv": backup}, {"count": len(chosen_ids)})
        bar = st.progress(0.0, text="Deleting...")
        log = an.run_deletes(conn.risk(), chosen_ids, "analysis", progress=lambda f, t: bar.progress(min(f, 1.0), text=t), verify=verify)
        bar.empty()
        ss["del_log"] = {"log": log, "when": stamp, "kind": "analysis", "list_saved": saved["folders"][:1]}
        gone = set(log.loc[log["result"].isin(["deleted", "accepted"]), "analysisId"])
        if "analyses_df" in ss and gone:                                       # keep the cached list honest
            ss["analyses_df"] = ss["analyses_df"][~ss["analyses_df"]["analysisId"].astype(str).isin(gone)].reset_index(drop=True)
        st.rerun()
    _show_last_log("analysis")


# ---------------------------------------------------------------------------------------------- EDMs
def _edms(conn: C.Conn) -> None:
    st.warning("Deleting an EDM removes its accounts, locations, portfolios and the analyses that were run on it.")
    c1, c2, c3 = st.columns([2.4, 1.4, 1.6])
    mx = c2.number_input("Max to read (0 = all)", min_value=0, value=0, step=1000, key="del_edm_max")
    df = ss.get("edms_df")
    if c3.button("Refresh EDMs from RMS" if df is not None else "Load EDMs from RMS", type="primary" if df is None else "secondary",
                 key="del_edm_load", **C.STRETCH) and C.need_key(conn, "risk"):
        bar = st.progress(0.0, text="Reading EDMs...")
        items, err = conn.risk().list_edms(int(mx) or None, progress=lambda n: bar.progress(min(0.95, n / 20000), text=f"{n:,} EDMs read"))
        bar.empty()
        if err and not items:
            st.error("Could not read the EDMs. " + err[:300])
        else:
            df = edms_frame(items)
            if "exposureName" in df.columns:
                df = df.sort_values("exposureName", key=lambda s: s.astype(str).str.lower()).reset_index(drop=True)
            ss["edms_df"], ss["edms_loaded"] = df, pd.Timestamp.now().strftime("%d/%m/%Y %H:%M")
    c1.caption(f"{len(df):,} EDMs loaded {ss.get('edms_loaded', '')}" if df is not None else "Not loaded yet.")
    if df is None or df.empty:
        st.info("Load the EDMs first - the delete list is built from them so you can see exactly what will go.")
        _show_last_log("edm")
        return

    C.section("1. Choose what to delete")
    a, b = st.columns(2)
    names_txt = a.text_area("EDM names (one per line)", key="del_edm_names", height=110, placeholder="EDM_Test_\nOld_EDM_Y25")
    ids_txt = b.text_area("EDM IDs (exposureId, any layout)", key="del_edm_ids", height=110, placeholder="155874\n78116, 81244")
    mode = st.selectbox("Name match", ["contains", "starts with", "exact", "regex"], key="del_edm_mode")
    with st.expander("Protected EDMs (never deleted from here)"):
        prot_names = an.parse_lines(st.text_area("Protected names", key="del_edm_pnames", height=70))
        prot_ids = an.parse_ids(st.text_area("Protected IDs", key="del_edm_pids", height=70))
    terms, ids = an.parse_lines(names_txt), an.parse_ids(ids_txt)
    if not (terms or ids):
        st.info("Enter a name or an ID to build the list. Nothing is selected by default.")
        _show_last_log("edm")
        return
    sel = an.select_edms(df, terms, mode, ids)
    if sel.empty:
        st.warning("Nothing matches.")
        _show_last_log("edm")
        return
    prot = sel["exposureName"].astype(str).str.lower().isin({n.lower() for n in prot_names}) | sel["exposureId"].astype(str).isin(set(prot_ids))
    sel = sel.assign(Protected=prot.values)
    not_found = [i for i in ids if i not in set(sel["exposureId"].astype(str))]
    if not_found:
        st.warning(f"{len(not_found)} listed ID(s) are not in the loaded EDMs: {', '.join(not_found[:10])}" + (" ..." if len(not_found) > 10 else ""))
    an_df = ss.get("analyses_df")
    if an_df is not None and "exposureName" in an_df:
        counts = an_df.groupby(an_df["exposureName"].astype(str)).size()
        sel["Analyses (from the loaded list)"] = sel["exposureName"].astype(str).map(counts).fillna(0).astype(int)

    C.section("2. Check the list")
    sel.insert(0, "Delete", ~sel["Protected"])
    cols = ["Delete", "Protected"] + [c for c in ("exposureId", "exposureName", "serverId", "createdAt", "updatedAt", "Analyses (from the loaded list)")
                                      if c in sel.columns]
    edited = st.data_editor(sel[cols], hide_index=True, height=min(420, 36 + 35 * len(sel)), key="del_edm_editor",
                            disabled=[c for c in cols if c != "Delete"], column_config=C.numeric_cfg(sel), **C.STRETCH)
    chosen = edited[edited["Delete"] & ~edited["Protected"]]
    chosen_ids = [str(i) for i in chosen["exposureId"]]
    C.kpis([("Matched", f"{len(sel):,}", "by your name / ID", "#14304D"), ("Protected", f"{int(sel['Protected'].sum()):,}", "will not be deleted", "#B7791F"),
            ("To delete", f"{len(chosen_ids):,}", "ticked in the list", "#B23A48" if chosen_ids else "#8A94A6")])
    if an_df is not None and "Analyses (from the loaded list)" in chosen and chosen["Analyses (from the loaded list)"].sum():
        st.warning(f"{int(chosen['Analyses (from the loaded list)'].sum()):,} analyses in the loaded list belong to these EDMs and go with them.")
    if not chosen_ids:
        _show_last_log("edm")
        return

    C.section("3. Delete")
    stamp = exports.stamp()
    backup = exports.csv_bytes(sel[sel["exposureId"].astype(str).isin(chosen_ids)].drop(columns=["Delete"], errors="ignore"))
    st.download_button("Download the list that will be deleted (CSV)", data=backup, file_name=f"edms_to_delete_{stamp}.csv", mime="text/csv", key="del_edm_backup")
    phrase = f"DELETE {len(chosen_ids)} EDM" + ("" if len(chosen_ids) == 1 else "S")
    typed = st.text_input(f"Type  {phrase}  to confirm", key="del_edm_confirm", placeholder=phrase)
    if st.button(f"Delete {len(chosen_ids):,} EDM(s)", type="primary", key="del_edm_go", disabled=typed.strip() != phrase) and C.need_key(conn, "risk"):
        saved = C.get_saver().save("Bulk delete", f"{len(chosen_ids)}_edms_before", {f"edms_to_delete_{stamp}.csv": backup}, {"count": len(chosen_ids)})
        bar = st.progress(0.0, text="Deleting...")
        log = an.run_deletes(conn.risk(), chosen_ids, "edm", progress=lambda f, t: bar.progress(min(f, 1.0), text=t), verify=True, workers=2)
        bar.empty()
        ss["del_log"] = {"log": log, "when": stamp, "kind": "edm", "list_saved": saved["folders"][:1]}
        gone = set(log.loc[log["result"].isin(["deleted", "accepted"]), "exposureId"])
        if "edms_df" in ss and gone:
            ss["edms_df"] = ss["edms_df"][~ss["edms_df"]["exposureId"].astype(str).isin(gone)].reset_index(drop=True)
        ss.pop("analyses_df", None)                                            # analyses on those EDMs are stale now
        st.rerun()
    _show_last_log("edm")


# ---------------------------------------------------------------------------------------------- result of the last run
def _show_last_log(kind: str) -> None:
    last = ss.get("del_log")
    if not last or last.get("kind") != kind:
        return
    log: pd.DataFrame = last["log"]
    C.section("Last delete run")
    deleted, accepted, failed = (int(log["result"].eq(x).sum()) for x in ("deleted", "accepted", "FAILED"))
    C.kpis([("Confirmed gone", f"{deleted:,}", "read back as not found", "#2E7D5B"),
            ("Accepted", f"{accepted:,}", "RMS accepted it; not confirmed gone yet", "#B7791F" if accepted else "#8A94A6"),
            ("Failed", f"{failed:,}", "see the message column", "#B23A48" if failed else "#8A94A6")])
    if accepted:
        st.info("'Accepted' means RMS took the delete request. Deletes are often queued, so the item can stay readable for a short while. "
                "Check again shortly (reload the list).")
    C.dataframe(log, hide_index=True, height=260, **C.STRETCH)
    if last.get("list_saved"):
        st.caption("The list was saved before deleting: " + last["list_saved"][0])
    C.downloads("Bulk delete", f"log_{last['when']}", {f"delete_log_{kind}_{last['when']}.csv": exports.csv_bytes(log)},
                {"confirmed": deleted, "accepted": accepted, "failed": failed}, key=f"del_dl_{kind}")
