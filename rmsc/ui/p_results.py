"""7 - Results: EP curves, statistics and RDS events by perspective, and the top 10 locations."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from .. import charts, exports
from ..config import BUILTIN_EVENTS, PERSPECTIVES, RP_PROBABILITY
from ..riskdata import g, gobj, location_map
from . import common as C

ss = st.session_state
EP_LABEL = {"AEP": "Annual total (AEP)", "OEP": "Largest single event (OEP)"}


def _parse_events(text: str) -> dict:
    ev = dict(BUILTIN_EVENTS)
    for ln in (text or "").splitlines():
        parts = [p.strip() for p in ln.replace("\t", ",").split(",", 1)]
        if parts and parts[0].isdigit():
            ev[parts[0]] = parts[1] if len(parts) > 1 and parts[1] else f"Event {parts[0]}"
    return ev


def _fetch(conn: C.Conn, aid: str, persps: list, want_rds: bool, events: dict, want_loc_detail: bool, bar) -> dict:
    rd = conn.risk()
    meta = rd.get_meta(aid)
    if not meta:
        return {"error": "Could not read the analysis (not found, or no access)."}
    out = {"aid": aid, "meta": meta, "errors": [], "ep": {}, "stats": {}, "rds": {}, "top": {}, "rds_events": events}
    bar.progress(0.15, text=f"{aid}: EP curves and statistics")
    r = rd.ep_and_stats(aid, meta, persps)
    out["ep"], out["stats"] = r["ep"], r["stats"]
    out["errors"] += r["errors"]
    is_group = g(meta, "isGroup").lower() == "true" or "group" in g(meta, "engineType").lower()
    lmap = {}
    if want_loc_detail and not is_group:
        bar.progress(0.35, text=f"{aid}: reading the EDM locations")
        edm_id = rd.resolve_edm_id(meta)
        if edm_id:
            items, _err = rd.list_locations(edm_id)
            lmap = location_map(items)
    for i, p in enumerate(persps):
        bar.progress(0.45 + 0.5 * i / max(len(persps), 1), text=f"{aid}: {p} top locations and RDS")
        if is_group:
            out["errors"].append(f"Top locations {p}: grouped analyses have no location-level results.")
        else:
            items, err = rd.location_aal(aid, p, max_rows=10)
            if err:
                out["errors"].append(f"Top locations {p}: {err}")
            rows = []
            for k, it in enumerate(items, 1):
                lid = g(it, "locationId")
                det = lmap.get(lid, {})
                rows.append({"Rank": k, "Location ID": lid, "Location Name": det.get("Location Name") or g(it, "locationName"),
                             "Location Number": det.get("Location Number") or g(it, "locationNumber"),
                             "Street Address": det.get("Street Address", ""), "City": det.get("City", ""), "State": det.get("State", ""),
                             "TIV": det.get("TIV"), "AAL": it.get("aal"), "Std Dev": it.get("stdDev"), "CV": it.get("cv"),
                             "Latitude": det.get("Latitude"), "Longitude": det.get("Longitude")})
            out["top"][p] = pd.DataFrame(rows)
        if want_rds:
            losses, notes = rd.rds_losses(aid, g(meta, "appAnalysisId"), list(events), p)
            out["rds"][p] = losses
            out["errors"] += [f"{p}: {n}" for n in notes]
    return out


def render(conn: C.Conn) -> None:
    C.title("View results", "EP curves, statistics, RDS events and the top 10 locations for any analysis, by perspective.")
    ids = C.pick_analyses(conn, "rs", multi=True, height=240)
    c1, c2 = st.columns([1.4, 2])
    persps = c1.multiselect("Perspectives", [p[0] for p in PERSPECTIVES], default=["GU", "GR", "RL"], key="rs_persp",
                            format_func=lambda c: f"{c} - {dict((p[0], p[1]) for p in PERSPECTIVES)[c]}")
    with c2:
        o1, o2 = st.columns(2)
        want_rds = o1.checkbox("Include RDS events", value=True, key="rs_rds")
        want_detail = o2.checkbox("Add address and TIV to the top locations (reads the EDM locations - slower)", value=False, key="rs_detail")
    with st.expander("RDS events"):
        st.caption("The built-in events are always included. Add more, one per line:  eventId, name")
        extra = st.text_area("More RDS events", key="rs_events", height=80, placeholder="15669240, Quebec EQ 100yr")
    if not ids:
        st.info("Select one or more analyses above.")
        _show()
        return
    if not persps:
        st.info("Choose at least one perspective.")
        return
    if st.button(f"Get results for {len(ids)} analysis(es)", type="primary", key="rs_go") and C.need_key(conn, "risk"):
        events = _parse_events(extra)
        bar = st.progress(0.0, text="Starting...")
        res = {}
        for n, aid in enumerate(ids):
            res[aid] = _fetch(conn, aid, persps, want_rds, events, want_detail, bar)
            bar.progress((n + 1) / len(ids), text=f"{n + 1} of {len(ids)} done")
        bar.empty()
        ss["rs_res"] = {"data": res, "persps": persps}
        ss.pop("rs_pick", None)
    _show()


def _ep_frame(data: dict, persp: str) -> pd.DataFrame:
    rows = []
    for ep_type, pts in (data["ep"].get(persp) or {}).items():
        rows += [{"Return period": rp, "Curve": ep_type, "Loss": v} for rp, v in pts.items() if v is not None]
    return pd.DataFrame(rows, columns=["Return period", "Curve", "Loss"])


def _show() -> None:
    store = ss.get("rs_res")
    if not store:
        return
    ok = {a: d for a, d in store["data"].items() if "error" not in d}
    for a, d in store["data"].items():
        if "error" in d:
            st.error(f"Analysis {a}: {d['error']}")
    if not ok:
        return
    C.section("Results")
    pick = st.selectbox("Analysis", list(ok), format_func=lambda a: f"{a} - {g(ok[a]['meta'], 'analysisName')}", key="rs_pick")
    d = ok[pick]
    meta = d["meta"]
    ccy = g(gobj(meta, "currency"), "currencyCode")
    persps = [p for p in store["persps"] if p in d["ep"] or p in d["stats"]]
    if not persps:
        st.warning("RMS returned no EP or statistics for the chosen perspectives. The output profile may not have saved them.")
        for e in d["errors"]:
            st.caption(e)
        return
    st.caption(" · ".join(x for x in (g(meta, "peril"), g(meta, "exposureName"), g(meta, "engineType"), g(meta, "engineVersion"), ccy,
                                      "Grouped analysis" if g(meta, "isGroup").lower() == "true" else "") if x))
    persp = st.radio("Perspective", persps, horizontal=True, key="rs_view_persp", format_func=lambda c: f"{c} - {dict((p[0], p[1]) for p in PERSPECTIVES)[c]}")
    st_ = d["stats"].get(persp) or {}
    ep = d["ep"].get(persp) or {}
    aep = ep.get("AEP") or {}
    oep = ep.get("OEP") or {}
    C.kpis([("Average annual loss", charts.fmt_money(st_.get("purePremium")), f"{persp} {ccy}".strip(), "#14304D"),
            ("Std deviation", charts.fmt_money(st_.get("stdDev")), "", "#1F4A75"), ("CV", f"{st_['cv']:.2f}" if st_.get("cv") is not None else "-", "coefficient of variation", "#8A94A6"),
            ("1 in 100 (AEP)", charts.fmt_money(aep.get(100)), "annual total", "#B5651D"), ("1 in 250 (OEP)", charts.fmt_money(oep.get(250)), "largest single event", "#B7791F")])
    t1, t2, t3, t4 = st.tabs(["EP curve", "Statistics", "RDS events", "Top 10 locations"])
    with t1:
        frame = _ep_frame(d, persp)
        if frame.empty:
            st.info("No EP curve for this perspective.")
        else:
            st.altair_chart(charts.ep_chart(frame, currency=ccy, y_log=st.checkbox("Log loss axis", key="rs_ylog")), **C.STRETCH)
            wide = frame.pivot_table(index="Return period", columns="Curve", values="Loss").sort_index()
            wide.insert(0, "Chance each year (%)", [RP_PROBABILITY.get(int(rp), 0) * 100 for rp in wide.index])
            wide.index = [f"1 in {int(r):,}" for r in wide.index]
            cfg = {"Chance each year (%)": st.column_config.NumberColumn(format="%.2f")}
            cfg.update({c: st.column_config.NumberColumn(c, format="%.0f") for c in wide.columns if c != "Chance each year (%)"})
            C.dataframe(wide.reset_index().rename(columns={"index": "Return period"}), hide_index=True, column_config=cfg, **C.STRETCH)
    with t2:
        rows = [{"Perspective": p, **{k: v for k, v in (d["stats"].get(p) or {}).items()}} for p in persps]
        C.dataframe(pd.DataFrame(rows), hide_index=True, **C.STRETCH)
        if d["errors"]:
            with st.expander("Messages from RMS"):
                for e in d["errors"]:
                    st.caption(e)
    with t3:
        rds = d["rds"].get(persp)
        if rds is None:
            st.info("RDS events were not requested.")
        elif not rds:
            st.info("None of the RDS events produced a loss for this analysis and perspective.")
        else:
            frame = pd.DataFrame([{"Event ID": k, "Event": d["rds_events"].get(k, k), "Loss": v} for k, v in rds.items()])
            st.altair_chart(charts.rds_chart(frame, currency=ccy), **C.STRETCH)
            C.dataframe(frame.sort_values("Loss", ascending=False), hide_index=True, **C.STRETCH)
    with t4:
        top = d["top"].get(persp)
        if top is None or top.empty:
            st.info("No location-level results for this perspective (grouped analyses have none).")
        else:
            st.altair_chart(charts.top_bar(top.assign(Label=top["Location Name"].astype(str) + " " + top["Location Number"].astype(str)), "Label", "AAL"), **C.STRETCH)
            C.dataframe(top, hide_index=True, **C.STRETCH)
            if top["Latitude"].notna().any():
                m = top.copy()
                m["fill_color"] = [[200, 67, 75, 210]] * len(m)
                m["tip"] = m["Location Name"].astype(str) + " " + m["Street Address"].astype(str)
                C.show_map(m, "Latitude", "Longitude", radius_col="AAL", tooltip="<b>{tip}</b>", tooltip_cols=["tip"], height=300)
    _downloads(ok)


def _downloads(ok: dict) -> None:
    """One workbook with every fetched analysis: summary, EP, statistics, RDS and top locations."""
    summary, ep_rows, stat_rows, rds_rows, top_rows = [], [], [], [], []
    for aid, d in ok.items():
        m = d["meta"]
        summary.append({"Analysis ID": aid, "Name": g(m, "analysisName"), "Peril": g(m, "peril"), "EDM": g(m, "exposureName"),
                        "Engine": g(m, "engineType"), "Version": g(m, "engineVersion"), "Currency": g(gobj(m, "currency"), "currencyCode"),
                        "Model profile": g(gobj(m, "modelProfile"), "name"), "Output profile": g(gobj(m, "outputProfile"), "name")})
        for p, curves in d["ep"].items():
            for t, pts in curves.items():
                for rp, v in pts.items():
                    ep_rows.append({"Analysis ID": aid, "Perspective": p, "Curve": t, "Return period": rp,
                                    "Probability": RP_PROBABILITY.get(int(rp)), "Loss": v})
        for p, s in d["stats"].items():
            stat_rows.append({"Analysis ID": aid, "Perspective": p, **s})
        for p, losses in d["rds"].items():
            for k, v in losses.items():
                rds_rows.append({"Analysis ID": aid, "Perspective": p, "Event ID": k, "Event": d["rds_events"].get(k, k), "Loss": v})
        for p, top in d["top"].items():
            if top is not None and not top.empty:
                top_rows.append(top.assign(**{"Analysis ID": aid, "Perspective": p}))
    sheets = {"Analyses": pd.DataFrame(summary), "EP": pd.DataFrame(ep_rows), "Statistics": pd.DataFrame(stat_rows),
              "RDS events": pd.DataFrame(rds_rows), "Top 10 locations": pd.concat(top_rows, ignore_index=True) if top_rows else pd.DataFrame()}
    stamp = exports.stamp()
    csvs = {f"{name.lower().replace(' ', '_')}.csv": exports.csv_bytes(df) for name, df in sheets.items() if not df.empty}
    files = {f"results_{stamp}.xlsx": exports.xlsx_bytes(sheets), f"results_csv_{stamp}.zip": exports.zip_bytes(csvs)}
    C.section("Download")
    C.downloads("Results", "_".join(list(ok)[:3]), files, {"analyses": list(ok), "perspectives": list(ss["rs_res"]["persps"])}, key="rs_dl")
