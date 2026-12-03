"""3 - Import LOC + ACC CSV into a new EDM, optional geocode / hazard, and the import report."""
from __future__ import annotations

import hashlib
import html
import io
import json
import re
from datetime import datetime

import pandas as pd
import streamlit as st

from .. import exports, importer
from ..config import GEOHAZ_DEFAULTS, redact
from . import common as C

ss = st.session_state


def _classify(uploaded: list) -> tuple:
    """Work out which upload is the ACC file and which is the LOC file from the column headers. -> (acc, loc, notes)."""
    acc = loc = None
    notes = []
    for f in uploaded:
        try:
            cols = {str(c).strip().upper() for c in pd.read_csv(io.BytesIO(f.getvalue()), nrows=0, encoding="utf-8-sig").columns}
        except Exception as exc:                                              # noqa: BLE001
            try:
                cols = {str(c).strip().upper() for c in pd.read_csv(io.BytesIO(f.getvalue()), nrows=0, encoding="latin-1").columns}
            except Exception:                                                 # noqa: BLE001
                notes.append(f"{f.name}: not readable as CSV ({exc})")
                continue
        kind = "loc" if "LOCNUM" in cols else ("acc" if "ACCNTNUM" in cols else "")
        if kind == "loc":
            if loc is not None:
                notes.append(f"Two LOC files were dropped ({loc.name} and {f.name}). Upload one LOC and one ACC.")
            loc = f
        elif kind == "acc":
            if acc is not None:
                notes.append(f"Two ACC files were dropped ({acc.name} and {f.name}). Upload one LOC and one ACC.")
            acc = f
        else:
            notes.append(f"{f.name}: has neither LOCNUM nor ACCNTNUM, so it cannot be told apart.")
    return acc, loc, notes


def _safe_name(s: str, n: int = 60) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", s).strip("_")[:n]


def render(conn: C.Conn) -> None:
    C.title("Import LOC and ACC", "Drop the two RMS CSV files, create the EDM, optionally geocode and hazard, and get an import report.")
    state = ss.get("imp")
    if state:
        _progress_and_report(conn)
        return

    up = st.file_uploader("Drag and drop the LOC and ACC CSV files here (both at once)", type=["csv"], accept_multiple_files=True, key="imp_up")
    if not up:
        st.info("The files are matched by their columns: a file with LOCNUM is the LOC file; one with ACCNTNUM and no LOCNUM is the ACC file.")
        return
    acc_f, loc_f, notes = _classify(up)
    for n in notes:
        st.warning(n)
    if not (acc_f and loc_f):
        st.error("Both an ACC and a LOC file are needed.")
        return
    acc_b, loc_b = importer.strip_bom(acc_f.getvalue()), importer.strip_bom(loc_f.getvalue())
    sig = hashlib.md5(acc_b + loc_b).hexdigest()[:10]
    if ss.get("imp_an_sig") != sig:
        with st.spinner("Checking the files..."):
            ss["imp_an"], ss["imp_an_sig"] = importer.analyse_files(acc_b, loc_b), sig
    an = ss["imp_an"]

    C.section("1. File check")
    best = next((r for r in an["tiv_by_peril"] if r["Peril prefix"] == an["tiv_prefix"]), None)
    C.kpis([("ACC rows", f"{an['acc_rows']:,}", acc_f.name, "#14304D"), ("LOC rows", f"{an['loc_rows']:,}", loc_f.name, "#1F4A75"),
            ("Accounts", f"{len(an['expected']):,}", "in the ACC file", "#2E7D5B"),
            ("TIV in file", (f"{best['Total']:,.0f}" if best else "-"),
             (an["tiv_prefix"] + " cover values") if an["tiv_prefix"] else "no *CV1VAL columns found", "#B7791F")])
    for e in an["errors"]:
        st.error(e)
    for w in an["warnings"]:
        st.warning(w)
    if an["tiv_by_peril"]:
        with st.expander("Control totals by peril"):
            C.dataframe(pd.DataFrame(an["tiv_by_peril"]), hide_index=True, **C.STRETCH)
    if an["errors"]:
        st.info("Fix the problems above in the files, then upload them again.")
        return

    C.section("2. Where should it go?")
    first_acct = an["expected"][0]["ACCNTNUM"]
    single = len(an["expected"]) == 1
    default_edm = _safe_name(f"EDM_{first_acct}_Y{datetime.now():%y}" if single else f"EDM_{loc_f.name.rsplit('.', 1)[0]}_{datetime.now():%Y%m%d}")
    c1, c2, c3, c4 = st.columns([2.2, 1.6, 1.4, 1])
    edm = c1.text_input("EDM name", value=default_edm, key=f"imp_edm_{sig}", help="Letters, numbers, - and _ only.")
    pname = c2.text_input("Portfolio name", value=first_acct if single else _safe_name(default_edm, 40), key=f"imp_pf_{sig}")
    pnum = c3.text_input("Portfolio number (max 20)", value=_safe_name(first_acct if single else "PF1", 20), max_chars=20, key=f"imp_pn_{sig}")
    ccy = c4.text_input("Currency", value=GEOHAZ_DEFAULTS["currency"], max_chars=3, key=f"imp_ccy_{sig}")
    allow_existing = st.checkbox("If an EDM with this name already exists, import into it (the files are added to what is there)", key=f"imp_exist_{sig}")

    C.section("3. Optional: geocode and hazard in RMS after the import")
    g1, g2 = st.columns(2)
    do_geo = g1.checkbox("Geocode the locations in RMS", key=f"imp_geo_{sig}")
    skip_prev = g1.checkbox("Skip locations that already have coordinates", value=True, key=f"imp_skip_{sig}", disabled=not do_geo)
    do_haz = g2.checkbox("Run hazard layer(s) in RMS", key=f"imp_haz_{sig}")
    layers_txt = g2.text_input("Hazard layer name(s), comma separated", value=GEOHAZ_DEFAULTS["hazard_layer"], key=f"imp_layers_{sig}", disabled=not do_haz)
    with st.expander("Geohaz engine settings"):
        e1, e2 = st.columns(2)
        eng = e1.text_input("Engine type", value=GEOHAZ_DEFAULTS["engine_type"], key=f"imp_eng_{sig}")
        ver = e2.text_input("Engine version", value=GEOHAZ_DEFAULTS["engine_version"], key=f"imp_ver_{sig}", help="RMS wants one decimal place, e.g. 25.0")
    layers = [x.strip() for x in layers_txt.split(",") if x.strip()] if do_haz else []

    problems = []
    if not re.fullmatch(r"[A-Za-z0-9_-]+", edm or ""):
        problems.append("The EDM name may only contain letters, numbers, - and _.")
    if not pname.strip() or not pnum.strip():
        problems.append("Enter a portfolio name and number.")
    if do_haz and not layers:
        problems.append("Enter at least one hazard layer name, or untick the hazard option.")
    for p in problems:
        st.warning(p)
    if st.button("Create the EDM and import", type="primary", key="imp_go", disabled=bool(problems)) and C.need_key(conn, "risk"):
        ss["imp"] = importer.new_state(edm_name=edm, portfolio_name=pname, portfolio_number=pnum, currency=(ccy or "USD").upper(),
                                       allow_existing=allow_existing, geocode=do_geo, hazard_layers=layers, skip_prev_geocoded=skip_prev,
                                       engine_type=eng, engine_version=ver, file_names={"acc": acc_f.name, "loc": loc_f.name})
        ss["imp_files"] = {"acc": acc_b, "loc": loc_b, "expected": an["expected"]}
        ss["imp_refreshed"], ss["imp_autosaved"] = False, False
        st.rerun()


# ---------------------------------------------------------------------------------------------- progress + report
def _tracker(state: dict) -> str:
    wanted = ["edm", "portfolio", "upload", "import", "verify"] + (["geocode"] if state["geocode"] else []) + \
             (["hazard"] if state["hazard_layers"] else []) + (["summary"] if state["geocode"] else [])
    labels = dict(importer.STAGE_LABELS)
    cur = state["failed_stage"] if state["stage"] == "failed" else state["stage"]
    rows = []
    for s in wanted:
        if state["stage"] == "done" or (cur in wanted and wanted.index(s) < wanted.index(cur)):
            cls, det = "done", ""
        elif s == cur:
            cls, det = ("fail", "") if state["stage"] == "failed" else ("act", state.get("waiting", ""))
        else:
            cls, det = "pend", ""
        rows.append(f'<div class="trk-row {cls}"><span class="dot"></span><span class="lbl">{labels[s].replace(" (optional)", "")}</span><span class="det">{html.escape(str(det))}</span></div>')
    return f'<div class="trk">{"".join(rows)}</div>'


def _progress_and_report(conn: C.Conn) -> None:
    state = ss["imp"]
    files = ss["imp_files"]
    api = importer.ImportApi(conn.http(), conn.host, conn.risk_key)
    active = state["stage"] not in ("done", "failed")

    @st.fragment(run_every="3s" if active else None)
    def _live():
        s = ss["imp"]
        if s["stage"] not in ("done", "failed"):
            importer.advance(api, s, files)
        st.markdown(_tracker(s), unsafe_allow_html=True)
        with st.expander("Run log", expanded=s["stage"] == "failed"):
            st.code("\n".join(s["log"][-60:]) or "(nothing yet)", language=None)
        if s["stage"] in ("done", "failed") and not ss.get("imp_refreshed"):
            ss["imp_refreshed"] = True
            st.rerun()

    st.markdown(f"**{state['edm_name']}**  ·  started {state['started'].replace('T', ' ')}")
    _live()
    if state["stage"] == "failed":
        st.error(redact(state["error"], conn.risk_key))
    elif state["stage"] == "done":
        st.success("The import has finished.")
    if state["stage"] in ("done", "failed"):
        _report(state)
    if st.button("Start a new import" if state["stage"] in ("done", "failed") else "Abandon this run (the EDM stays in RMS)", key="imp_reset"):
        for k in ("imp", "imp_files", "imp_refreshed", "imp_autosaved"):
            ss.pop(k, None)
        st.rerun()


def _report(state: dict) -> None:
    an = ss.get("imp_an") or {}
    rep = importer.build_report(state, an)
    C.section("Import report")
    sm = (state.get("recon") or {}).get("summary") or {}
    if sm:
        ok = sm["all_ok"]
        C.kpis([("Accounts OK", f"{sm['accounts_ok']:,} / {sm['accounts_expected']:,}", "match the file", "#2E7D5B" if ok else "#B7791F"),
                ("Locations in RMS", f"{sm['locations_in_rms']:,}", f"{sm['locations_expected']:,} in the file", "#2E7D5B" if ok else "#B23A48"),
                ("Import job", state.get("job_status") or "-", f"id {state.get('job_id', '')}", "#14304D")])
        if not ok:
            st.warning("Not everything arrived. See 'Per account' below, and the import job response, for what RMS reported.")
    C.dataframe(rep["Summary"], hide_index=True, **C.STRETCH)
    for name in ("Per account", "File checks", "Control totals", "Jobs", "Geocode summary", "Import job response"):
        if not rep[name].empty:
            with st.expander(name, expanded=name == "Per account"):
                C.dataframe(rep[name], hide_index=True, **C.STRETCH)
    stamp = exports.stamp()
    as_json = json.dumps({k: v.to_dict(orient="records") for k, v in rep.items()}, indent=2, default=str).encode("utf-8")
    files = {f"import_report_{state['edm_name']}_{stamp}.xlsx": exports.xlsx_bytes(rep),
             f"import_report_{state['edm_name']}_{stamp}.json": as_json}
    if not rep["Per account"].empty:
        files[f"per_account_{state['edm_name']}_{stamp}.csv"] = exports.csv_bytes(rep["Per account"])
    info = {"edm": state["edm_name"], "outcome": state["stage"], "job_id": state.get("job_id", ""),
            "acc_sha256": exports.sha256(ss["imp_files"]["acc"]), "loc_sha256": exports.sha256(ss["imp_files"]["loc"])}
    if not ss.get("imp_autosaved"):
        res = C.get_saver().save("Import report", state["edm_name"], files, info)
        ss["imp_autosaved"] = res["folders"][0] if res["folders"] else "failed"
    if ss.get("imp_autosaved") and ss["imp_autosaved"] != "failed":
        st.caption("Report saved automatically to " + ss["imp_autosaved"])
    cols = st.columns(len(files))
    for col, (name, data) in zip(cols, files.items()):
        col.download_button(f"Download {name.rsplit('.', 1)[-1].upper()}", data=data, file_name=name,
                            mime=C.MIME.get(name.rsplit(".", 1)[-1], "application/octet-stream"), key=f"imp_dl_{name}", **C.STRETCH)
