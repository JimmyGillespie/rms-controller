"""8 - PLT, ELT and the Remetica input file, with the AAL and the analysis settings (the logic of Get PLT.py)."""
from __future__ import annotations

import json
from datetime import datetime

import pandas as pd
import streamlit as st

from .. import APP_VERSION, exports, plt
from ..config import (PERSPECTIVE_CODES, PLT_BUILTIN_NAMES, PLT_DEFAULT_PERSPECTIVE, PLT_FILE_PREFIX, PLT_FILE_SUFFIX,
                      REMETICA_EVENT_MULTIPLIER, REMETICA_MIN_LOSS)
from ..riskdata import flatten, g
from . import common as C

ss = st.session_state
NAMING_FEATURE, NAMING_FILE = "PLT naming", "plt_naming.json"


def _saved_naming() -> dict:
    if "plt_naming_loaded" not in ss:
        raw = C.get_saver().latest_file(NAMING_FEATURE, NAMING_FILE)
        try:
            ss["plt_naming_loaded"] = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            ss["plt_naming_loaded"] = {}
    return ss["plt_naming_loaded"]


def _name_table(ids: list, saved_names: dict) -> pd.DataFrame:
    """One row per selected analysis (when the analyses are loaded): the resource name used in the file names."""
    df = ss.get("analyses_df")
    rows = []
    if df is not None and ids:
        by_id = df.drop_duplicates("analysisId").set_index(df.drop_duplicates("analysisId")["analysisId"].astype(str))
        for i in ids:
            if i in by_id.index:
                r = by_id.loc[i]
                app = str(r.get("appAnalysisId", ""))
                name = saved_names.get(app) or PLT_BUILTIN_NAMES.get(app) or str(r.get("analysisName", ""))
                rows.append({"Analysis ID": i, "App ID": app, "Analysis name": str(r.get("analysisName", "")), "Resource name": name})
    return pd.DataFrame(rows, columns=["Analysis ID", "App ID", "Analysis name", "Resource name"])


def render(conn: C.Conn) -> None:
    C.title("PLT, ELT and Remetica", "Pull the PLT (and ELT) for chosen analyses, build the Remetica input file, and keep the AAL and settings.")
    ids = C.pick_analyses(conn, "plt", multi=True, height=240)
    saved = _saved_naming()

    o1, o2 = st.columns([1.3, 2.7])
    persps = o1.multiselect("Perspective(s)", PERSPECTIVE_CODES, default=[PLT_DEFAULT_PERSPECTIVE], key="plt_persp",
                            help="Your script used RL. The perspective must have been saved by the analysis's output profile.")
    with o2:
        k1, k2, k3 = st.columns(3)
        want_plt = k1.checkbox("PLT (original)", value=True, key="plt_want_plt")
        want_rem = k2.checkbox("Remetica input (from the PLT)", value=True, key="plt_want_rem")
        want_elt = k3.checkbox("ELT (original)", value=False, key="plt_want_elt")

    with st.expander("File names, Remetica rules and limits"):
        n1, n2, n3, n4 = st.columns(4)
        prefix = n1.text_input("File name start", value=saved.get("prefix", PLT_FILE_PREFIX), key="plt_prefix",
                               help="Files are named  <start>_<resource name>_<end>.csv, e.g. 2512_22_AT_ABR_Portfolio_WS.csv")
        suffix = n2.text_input("File name end", value=saved.get("suffix", PLT_FILE_SUFFIX), key="plt_suffix")
        min_loss = n3.number_input("Remetica: keep losses above", value=float(REMETICA_MIN_LOSS), min_value=0.0, step=0.01, format="%.2f", key="plt_minloss")
        mult = n4.number_input("Remetica: eventID = period x", value=int(REMETICA_EVENT_MULTIPLIER), min_value=1, step=10_000, key="plt_mult",
                               help="Your script uses 10,000. If any RMS event id is 10,000 or more, two different events can get the same eventID and "
                                    "one is dropped - the result tells you if that happened. A bigger number avoids it.")
        l1, l2 = st.columns(2)
        exp_override = l1.text_input("Exposure ID for the PLT call (optional)", key="plt_expid",
                                     help="Your script used 2. Leave blank to read it from RMS for each analysis.")
        max_rows = l2.number_input("Max PLT rows per analysis", min_value=100_000, value=5_000_000, step=500_000, key="plt_maxrows",
                                   help="Safety limit for memory. A bigger PLT is cut here and the result says so.")
        names = _name_table(ids, saved.get("names", {}))
        if not names.empty:
            st.markdown("**Resource name used in each file name** (change it if you want a different name)")
            names = st.data_editor(names, hide_index=True, key=f"plt_names_{C.colsig(names['Analysis ID'])}", disabled=["Analysis ID", "App ID", "Analysis name"],
                                   **C.STRETCH)
            if st.button("Save these names on the server", key="plt_names_save"):
                merged = dict(saved.get("names", {}))
                merged.update({str(r["App ID"]): str(r["Resource name"]) for _, r in names.iterrows() if r["App ID"]})
                payload = {"prefix": prefix, "suffix": suffix, "names": merged}
                res = C.get_saver().save(NAMING_FEATURE, "default", {NAMING_FILE: json.dumps(payload, indent=2).encode("utf-8")})
                ss.pop("plt_naming_loaded", None)
                st.success("Saved. They are used again next time." if res["folders"] else "Could not save: " + res["error"])
        else:
            st.caption("Load the analyses above to name each file; otherwise the analysis name is used.")
    if not ids:
        st.info("Select one or more analyses above.")
        _show(conn)
        return
    if not persps:
        st.info("Choose at least one perspective.")
        return
    if not (want_plt or want_rem or want_elt):
        st.info("Tick at least one thing to get.")
        return
    name_map = {str(r["Analysis ID"]): str(r["Resource name"]) for _, r in names.iterrows()} if not names.empty else {}
    if st.button(f"Get files for {len(ids)} analysis(es) x {len(persps)} perspective(s)", type="primary", key="plt_go") and C.need_key(conn, "risk"):
        _run(conn, ids, persps, want_plt, want_rem, want_elt, prefix, suffix, float(min_loss), int(mult), exp_override.strip(), int(max_rows), name_map)
    _show(conn)


def _run(conn, ids, persps, want_plt, want_rem, want_elt, prefix, suffix, min_loss, mult, exp_override, max_rows, name_map) -> None:
    rd = conn.risk()
    files, rows, notes, settings = {}, [], [], []
    bar = st.progress(0.0, text="Starting...")
    total, n = len(ids) * len(persps), 0
    for aid in ids:
        meta = rd.get_meta(aid)
        if not meta:
            notes.append(f"{aid}: could not read the analysis (not found, or no access).")
            n += len(persps)
            continue
        app_id = g(meta, "appAnalysisId") or aid
        resource = name_map.get(aid) or g(meta, "analysisName") or aid
        settings.append(flatten([meta], []).T.reset_index().assign(**{"Analysis ID": aid}))
        for p in persps:
            base = plt.base_name(resource, prefix, suffix) + (f"_{p}" if len(persps) > 1 else "")
            row = {"analysis_id": app_id, "long_analysis_id": aid, "resource_name": resource, "file_base_name": base, "perspective": p,
                   "analysis_name": g(meta, "analysisName"), "peril": g(meta, "peril"), "exposure_id_used": "", "peril_code": "", "num_rows": None,
                   "simulation_periods": None, "loss_sum": None, "AAL": None, "unique_events": None, "duplicates_removed": 0,
                   "loss_dropped_by_duplicates": 0.0, "note": ""}
            msgs = []
            if want_plt or want_rem:
                bar.progress(n / total, text=f"{base}: reading the PLT")
                out = rd.plt(app_id, p, exp_override, max_rows, progress=lambda k, b=base: bar.progress(min(0.99, n / total), text=f"{b}: {k:,} PLT rows read"))
                row["exposure_id_used"] = out["exposure_id"]
                if out["df"].empty:
                    msgs.append("PLT: " + (out["error"] or "no rows returned"))
                else:
                    if out["error"]:
                        msgs.append("PLT: " + out["error"])
                    if out["truncated"]:
                        msgs.append(f"PLT cut at {max_rows:,} rows - the AAL is NOT complete")
                    df = out["df"]
                    s = plt.summarise(df, out["simulation_periods"])
                    row.update(peril_code=plt.peril_code(df), num_rows=s["num_rows"], simulation_periods=s["simulation_periods"], loss_sum=s["loss_sum"], AAL=s["AAL"])
                    if s["aal_note"]:
                        msgs.append(s["aal_note"])
                    if want_plt:
                        files[f"{base}.csv"] = exports.csv_bytes(df.assign(analysis_id=app_id), bom=False)
                    if want_rem:
                        rem, info = plt.to_remetica(df, min_loss, mult)
                        if rem is None:
                            msgs.append(info["error"])
                        else:
                            files[f"{base}_Remetica.csv"] = exports.csv_bytes(rem, bom=False)
                            row.update(unique_events=info["rows_kept"], duplicates_removed=info["duplicates_removed"],
                                       loss_dropped_by_duplicates=info["loss_dropped"])
                            if info["duplicates_removed"]:
                                msgs.append(f"Remetica: {info['duplicates_removed']:,} event(s) with the same eventID were dropped "
                                            f"(loss {info['loss_dropped']:,.0f}); the largest RMS event id is {info['max_event_id']:,}. Raise 'eventID = period x'.")
                            elif info["collision_risk"]:
                                msgs.append(f"Remetica: event ids reach {info['max_event_id']:,}, so eventIDs could collide with the multiplier {mult:,} (none did here).")
                    del df, out
            if want_elt:
                bar.progress(n / total, text=f"{base}: reading the ELT")
                edf, note = rd.elt(aid, meta, p, progress=lambda k, b=base: bar.progress(min(0.99, n / total), text=f"{b}: {k:,} ELT rows read"))
                if edf.empty:
                    msgs.append("ELT: " + (note or "no rows returned"))
                else:
                    chk = exports.elt_checks(edf)
                    files[f"{base}_ELT_original.csv"] = exports.csv_bytes(edf, bom=False)
                    row.update(elt_rows=chk["rows"], elt_aal=chk["aal_from_elt"])
                    if note:
                        msgs.append("ELT: " + note)
            row["note"] = " | ".join(msgs)
            rows.append(row)
            n += 1
            bar.progress(min(n / total, 1.0), text=f"{n} of {total} done")
    bar.empty()
    meta_df = pd.DataFrame(rows)
    stamp = exports.stamp()
    when = datetime.now().isoformat(timespec="seconds")
    if not meta_df.empty:
        files["PLT_Meta.csv"] = exports.csv_bytes(meta_df, bom=False)
        run = pd.DataFrame([("Retrieved", when), ("RMS host", conn.host), ("RMS Controller version", APP_VERSION), ("Perspectives", ", ".join(persps)),
                            ("Remetica: keep losses above", min_loss), ("Remetica: eventID = period x", mult)], columns=["Item", "Value"])
        sets = pd.concat(settings, ignore_index=True)[["Analysis ID", "index", 0]].rename(columns={"index": "Setting", 0: "Value"}) if settings else pd.DataFrame()
        files[f"AAL_and_settings_{stamp}.xlsx"] = exports.xlsx_bytes({"AAL": meta_df, "Settings": sets, "Run": run})
        files[f"AAL_and_settings_{stamp}.json"] = json.dumps(
            {"retrieved": when, "host": conn.host, "app_version": APP_VERSION, "perspectives": persps,
             "remetica": {"min_loss": min_loss, "event_multiplier": mult}, "analyses": json.loads(meta_df.to_json(orient="records"))}, indent=2).encode("utf-8")
    ss["plt_res"] = {"rows": meta_df, "files": files, "notes": notes, "when": when, "stamp": stamp, "ids": ids, "persps": persps}


def _show(conn: C.Conn) -> None:
    res = ss.get("plt_res")
    if not res:
        return
    meta_df, files = res["rows"], res["files"]
    C.section("Result")
    warn = [] if meta_df.empty else [(r["file_base_name"], r["note"]) for _, r in meta_df.iterrows() if r["note"]]
    C.kpis([("Analyses", f"{meta_df['long_analysis_id'].nunique() if not meta_df.empty else 0:,}", "read", "#14304D"),
            ("Files", f"{len(files):,}", "made", "#1F4A75"), ("Messages", f"{len(warn) + len(res['notes']):,}", "see below", "#B7791F" if warn or res["notes"] else "#2E7D5B")])
    for note in res["notes"]:
        st.error(note)
    for name, note in warn:
        st.warning(f"{name}: {note}")
    if not meta_df.empty:
        show = [c for c in ("analysis_id", "resource_name", "file_base_name", "perspective", "peril_code", "num_rows", "simulation_periods", "loss_sum", "AAL",
                            "unique_events", "duplicates_removed", "elt_rows", "elt_aal") if c in meta_df.columns]
        C.dataframe(meta_df[show], hide_index=True, column_config={c: st.column_config.NumberColumn(c, format="%.2f" if c in ("AAL", "elt_aal") else "%.0f")
                                                                   for c in ("loss_sum", "AAL", "elt_aal") if c in show}, **C.STRETCH)
        st.caption("AAL = sum of the PLT losses / simulation periods (the same sum as your script, over every PLT row). "
                   "unique_events is the number of rows in the Remetica file.")
    if not files:
        return
    C.section("Download")
    st.caption(f"{len(files)} file(s). The ZIP holds them all; 'Save a copy on the server' writes them as separate files.")
    zipped = {f"plt_files_{res['stamp']}.zip": exports.zip_bytes(files)}
    C.downloads("PLT", "_".join(res["ids"])[:60], zipped, {"analyses": res["ids"], "perspectives": res["persps"]}, key="plt_dl", save_files=files)
    with st.expander("Individual files"):
        for name, data in files.items():
            st.download_button(f"Download {name}", data=data, file_name=name, mime=C.MIME.get(name.rsplit(".", 1)[-1], "application/octet-stream"),
                               key=f"plt_one_{name}")
