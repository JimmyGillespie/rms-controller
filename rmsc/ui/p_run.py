"""10 - Running Analysis: start the perils for an EDM or portfolio in RMS (with the EDM's treaties), and group them if you want."""
from __future__ import annotations

import html
import json
import time
import uuid

import pandas as pd
import streamlit as st

from .. import exports
from .. import perils as P
from .. import running as R
from ..config import redact
from . import common as C
from .p_lists import load_edms

ss = st.session_state
QUICK = ["Quick pick...", "Auto (from the policies)", "Every peril", "Nothing"]
SCOPES = ["The whole EDM (every portfolio)", "Choose portfolios"]
TRACK_COLS = ["Portfolio", "Run", "Job ID", "Job status", "Analysis ID", "Analysis status", "Note"]


def _sid() -> str:
    return ss.setdefault("_sid", uuid.uuid4().hex[:8])


def _store() -> R.RunStore:
    return R.RunStore(C.get_saver().roots)


def _api(conn: C.Conn) -> R.RunApi:
    return R.RunApi(conn.risk(), grouping_key=conn.grouping_key, grouping_rg=conn.grouping_resource_group_id)


def _settings() -> dict:
    if "ra_settings" not in ss:
        ss["ra_settings"] = R.default_settings()
    return ss["ra_settings"]


def render(conn: C.Conn) -> None:
    C.title("Running Analysis", "Run the perils for an EDM or one portfolio in RMS, with the EDM's treaties, and group them afterwards if you want.")
    if ss.get("ra_state"):
        _run_view(conn)
        return
    _recent()
    edm = _pick_edm(conn)
    if edm is None:
        return
    ports = _ports(conn, edm)
    if not ports:
        return
    sel = _scope(ports)
    if not sel:
        st.info("Choose at least one portfolio.")
        return
    skip = st.checkbox("Leave out what has already been run (an analysis with the same model profile on the same portfolio)", value=True, key="ra_skip",
                       help="Reads the analyses list once, so a second press of the button cannot start the same analyses again. You can still tick any box in the plan.")
    _settings_panel()
    sig = (edm["id"], tuple(p["id"] for p in sel), bool(skip))
    if st.button("Work out the plan", type="primary", key="ra_plan_go") and C.need_key(conn, "risk"):
        _make_plan(conn, edm, sel, bool(skip), sig)
    plan = ss.get("ra_plan")
    if not plan:
        return
    if plan["sig"] != sig:
        st.info("You changed the choices above - press 'Work out the plan' again.")
        return
    _plan_view(conn, plan)


# ---------------------------------------------------------------------------------------------- choosing what to run
def _pick_edm(conn: C.Conn):
    df = ss.get("edms_df")
    if df is None or df.empty:
        st.info("The EDMs have not been loaded yet.")
        if st.button("Load EDMs from RMS", type="primary", key="ra_edm_load") and C.need_key(conn, "risk"):
            load_edms(conn, None)
            st.rerun()
        return None
    rows = df.drop_duplicates("exposureId")
    dup = rows["exposureName"].astype(str).duplicated(keep=False)
    labels = {(f"{n} ({i})" if d else str(n)): {"id": str(i), "name": str(n)} for n, i, d in zip(rows["exposureName"], rows["exposureId"], dup)}
    c1, c2 = st.columns([4, 1.2])
    pick = c1.selectbox("EDM", list(labels), index=None, placeholder="Choose an EDM (type to search)", key="ra_edm")
    if c2.button("Reload EDMs", key="ra_edm_reload", **C.STRETCH):
        load_edms(conn, None)
        st.rerun()
    return labels.get(pick) if pick else None


def _ports(conn: C.Conn, edm: dict) -> list:
    cache = ss.setdefault("ra_ports", {})
    if edm["id"] not in cache:
        with st.spinner("Reading the portfolios..."):
            ports, err = _api(conn).portfolios(edm["id"])
        if err and not ports:
            st.error("Could not read the portfolios. " + redact(err, conn.risk_key))
            return []
        cache[edm["id"]] = ports
    ports = cache[edm["id"]]
    if not ports:
        st.warning("This EDM has no portfolios.")
    return ports


def _scope(ports: list) -> list:
    kinds = {k: sum(1 for p in ports if p["role"] == k) for k in R.ROLE_LABEL}
    st.caption(f"{len(ports)} portfolio(s): {kinds['MAIN']} main, {kinds['FF']} fire-following (_FF), {kinds['SS']} storm-surge (_SS).")
    whole = st.radio("What to run", SCOPES, horizontal=True, key="ra_scope") == SCOPES[0]
    if whole:
        return ports
    by_id = {p["id"]: p for p in ports}
    chosen = st.multiselect("Portfolios", list(by_id), format_func=lambda i: f"{by_id[i]['name']}  -  {R.ROLE_LABEL[by_id[i]['role']]}", key="ra_ports_sel")
    return [by_id[i] for i in chosen]


# ---------------------------------------------------------------------------------------------- settings (kept small)
def _settings_panel() -> None:
    s, ver = _settings(), ss.get("ra_set_ver", 0)
    with st.expander("Settings (taken from your AnalysisSettings.xlsx)"):
        st.caption("The model profile each analysis in your workbook ran with. Change a number only if you want a different profile.")
        tbl = pd.DataFrame([{"Run": R.RUN_TYPES[c]["label"], "Model profile": R.RUN_TYPES[c]["profile_name"], "Model profile ID": s["runs"][c]["profile_id"],
                             "Event rate scheme ID": s["runs"][c]["scheme_id"]} for c in R.RUN_ORDER])
        edited = st.data_editor(tbl, hide_index=True, disabled=["Run", "Model profile"], key=f"ra_set_{ver}",
                                column_config={"Model profile ID": st.column_config.NumberColumn(min_value=1, step=1, format="%d", required=True),
                                               "Event rate scheme ID": st.column_config.NumberColumn(min_value=0, step=1, format="%d",
                                                                                                    help="0 = the model profile's own scheme (as in your workbook). Blank = send none (the HD models have none).")},
                                **C.STRETCH)
        for i, c in enumerate(R.RUN_ORDER):
            s["runs"][c]["profile_id"] = int(edited.iloc[i]["Model profile ID"])
            sid = edited.iloc[i]["Event rate scheme ID"]
            s["runs"][c]["scheme_id"] = None if pd.isna(sid) else int(sid)
        a, b, c3, d = st.columns(4)
        s["output_profile_id"] = int(a.number_input("Output profile ID", min_value=1, value=int(s["output_profile_id"]), step=1, key=f"ra_out_{ver}"))
        cur = s["currency"]
        cur["code"] = b.text_input("Currency", value=cur["code"], max_chars=3, key=f"ra_ccy_{ver}").strip().upper() or "USD"
        cur["asOfDate"] = c3.text_input("Currency as-of date", value=cur["asOfDate"], key=f"ra_asof_{ver}")
        cur["vintage"] = d.text_input("Currency vintage", value=cur["vintage"], key=f"ra_vint_{ver}")
        st.markdown("**Global analysis settings** (sent with the earthquake, hurricane, winterstorm and tornado analyses; not in your workbook - these are RMS's documented defaults)")
        g1, g2, g3, g4 = st.columns(4)
        gl = s["global"]
        gl["franchiseDeductible"] = g1.checkbox("Franchise deductible", value=gl["franchiseDeductible"], key=f"ra_fd_{ver}")
        gl["minLossThreshold"] = float(g2.number_input("Min loss threshold", min_value=0.0, value=float(gl["minLossThreshold"]), key=f"ra_mlt_{ver}"))
        gl["treatConstructionOccupancyAsUnknown"] = g3.checkbox("Unknown construction / occupancy as unknown", value=gl["treatConstructionOccupancyAsUnknown"], key=f"ra_tcu_{ver}")
        gl["numMaxLossEvent"] = int(g4.number_input("Max loss events", min_value=1, max_value=5000, value=int(gl["numMaxLossEvent"]), step=1, key=f"ra_nml_{ver}"))
        st.markdown("**Grouping**")
        h1, h2 = st.columns(2)
        s["group"]["num_simulations"] = int(h1.number_input("Number of simulations", min_value=1000, value=int(s["group"]["num_simulations"]), step=1000, key=f"ra_sims_{ver}"))
        s["group"]["grouping_set_id"] = h2.text_input("Grouping set ID (optional)", value=str(s["group"]["grouping_set_id"]), key=f"ra_gset_{ver}",
                                                        help="If your tenant has a grouping set, give its ID and RMS uses it. Otherwise the region / peril set is built from the analyses being grouped.").strip()
        if st.button("Reset to the workbook values", key=f"ra_reset_{ver}"):
            ss.pop("ra_settings", None)
            ss["ra_set_ver"] = ver + 1
            st.rerun()


# ---------------------------------------------------------------------------------------------- the plan
def _make_plan(conn: C.Conn, edm: dict, sel: list, skip: bool, sig: tuple) -> None:
    api = _api(conn)
    with st.spinner("Reading the policies and treaties..."):
        pol = api.policy_perils(edm["id"])
        treaties, terr = api.treaties(edm["id"])
    held = C.cached_analyses(conn)
    if skip and held is None:
        with st.spinner("Reading the analyses, to leave out what has already been run..."):
            C.load_analyses(conn, None)
        held = C.cached_analyses(conn)
    df = held["df"] if held else None
    derived = R.derive(pol["counts"], R.earlier_codes(df, edm["name"]))
    existing = R.existing_pairs(df, edm["name"]) if skip and df is not None else None
    full = R.auto_plan(sel, set(derived["codes"]), None, _settings())
    auto = R.auto_plan(sel, set(derived["codes"]), existing, _settings())
    ss["ra_plan"] = {"sig": sig, "edm": edm, "ports": sel, "derived": derived, "pol": pol, "treaties": treaties, "treaty_error": terr, "existing": existing,
                     "skip": skip, "ver": ss.get("ra_plan", {}).get("ver", 0) + 1, "auto": auto, "skipped": sum(len(full[k]) - len(auto[k]) for k in full)}


def _quick() -> None:
    plan, name = ss.get("ra_plan"), ss.get("ra_quick")
    if plan and name in QUICK[1:]:
        derived = set(plan["derived"]["codes"]) if name == QUICK[1] else (set(P.PERIL_ORDER) if name == QUICK[2] else set())
        plan["auto"] = R.auto_plan(plan["ports"], derived, plan["existing"] if plan["skip"] else None, _settings())
        plan["ver"] += 1
    ss["ra_quick"] = QUICK[0]


def _matrix(plan: dict) -> pd.DataFrame:
    rows = []
    for p in plan["ports"]:
        picks = set(plan["auto"].get(p["id"], []))
        rows.append({"Portfolio": p["name"], "Kind": R.ROLE_LABEL[p["role"]], **{R.RUN_TYPES[c]["short"]: c in picks for c in R.RUN_ORDER}})
    return pd.DataFrame(rows)


def _plan_view(conn: C.Conn, plan: dict) -> None:
    edm, d, pol = plan["edm"], plan["derived"], plan["pol"]
    C.section("1. The plan")
    st.markdown(f"**Perils worked out for {edm['name']}:** {P.describe(d)}")
    st.caption(f"Read {pol['n_policies']:,} policies.")
    if pol["error"]:
        st.warning("Not every policy could be read: " + redact(pol["error"], conn.risk_key))
    if pol["truncated"]:
        st.warning("Only the first 100,000 policies were read, so the perils may be incomplete.")
    if d["unmapped"]:
        st.warning("These policy peril values could not be read as a peril: " + ", ".join(d["unmapped"][:10]) + ". Tick the perils yourself below.")
    if d["suggested"]:
        st.caption("Also suggested by earlier analyses: " + P.labels(d["suggested"]) + " (not ticked).")
    if plan["skip"]:
        if plan["existing"] is None:
            st.caption("The analyses could not be read, so nothing was left out.")
        elif plan["skipped"]:
            st.caption(f"{plan['skipped']} analysis(es) in this plan already exist in the EDM, so those boxes start unticked (tick one to run it again).")
        else:
            st.caption("None of these analyses has been run in this EDM yet.")
    st.selectbox("Quick pick", QUICK, key="ra_quick", on_change=_quick, help="Auto = the perils the policies cover. Every peril = all of them for every portfolio. You can still change single boxes.")
    edited = st.data_editor(_matrix(plan), hide_index=True, key=f"ra_matrix_{plan['ver']}", disabled=["Portfolio", "Kind"],
                            column_config={R.RUN_TYPES[c]["short"]: st.column_config.CheckboxColumn(R.RUN_TYPES[c]["short"]) for c in R.RUN_ORDER}, **C.STRETCH)
    picks = {p["id"]: [c for c in R.RUN_ORDER if bool(edited.iloc[i][R.RUN_TYPES[c]["short"]])] for i, p in enumerate(plan["ports"])}
    items = R.plan_items(plan["ports"], picks)
    ss["ra_items"] = items
    st.caption("Earthquake runs as fire-following only (EQFF) on the _FF portfolios, and storm surge only (SS) on the _SS portfolios, as in your workbook.")

    valid = [t for t in plan["treaties"] if t["valid"]]
    C.section("2. Options")
    o1, o2, o3 = st.columns(3)
    use_tr = o1.checkbox(f"Apply the EDM's treaties ({len(valid)})", value=bool(valid), disabled=not valid, key="ra_treaties",
                         help="Every treaty in the EDM is applied to every analysis, so retained (RL) results can be read afterwards.")
    group = o2.checkbox("Group the perils afterwards (All Perils)", value=False, key="ra_group",
                        help="Once the analyses are done, group them into an All Perils analysis. Off by default: a group is a further analysis in RMS.")
    by_layer = o3.checkbox("Include each layer's _FF and _SS portfolios in its group", value=True, disabled=not group, key="ra_bylayer",
                           help="Property, Property_FF and Property_SS become one group called after the layer. Untick for one group per portfolio.")
    if not valid:
        st.caption("This EDM has no treaties." if not plan["treaty_error"] else "The treaties could not be read: " + redact(plan["treaty_error"], conn.risk_key))
    else:
        st.caption("Treaties: " + ", ".join(f"{t['name'] or t['id']}" for t in valid[:6]) + (" ..." if len(valid) > 6 else "") +
                   (f"  ({len(plan['treaties']) - len(valid)} invalid, not applied)" if len(valid) != len(plan["treaties"]) else ""))

    n_groups = len({(R.layer_of(i["portfolio_name"]).lower() if by_layer else i["portfolio_id"]) for i in items}) if group else 0
    C.kpis([("Portfolios", f"{len({i['portfolio_id'] for i in items}):,}", "with something to run", "#14304D"), ("Analyses to start", f"{len(items):,}", "one per tick", "#1F4A75"),
            ("Treaties applied", f"{len(valid) if use_tr else 0:,}", "to each analysis", "#B7791F"), ("Groups", f"{n_groups:,}" if group else "off", "at most", "#8A94A6")])
    if not items:
        st.info("Nothing is ticked. Use the quick pick or tick the boxes above.")
        return
    with st.expander("What will be sent to RMS"):
        first = items[0]
        st.caption(f"One request like this per analysis: POST riskmodeler/v2/portfolios/{first['portfolio_id']}/process (shown for {first['portfolio_name']}, {R.RUN_TYPES[first['run']]['label']}).")
        st.code(json.dumps(R.build_body(first["run"], first["portfolio_id"], edm["name"], _settings(), [t["id"] for t in valid] if use_tr else []), indent=2), language="json")
    C.section("3. Run")
    ok = st.checkbox(f"I understand this starts {len(items):,} analysis(es) in RMS, which uses your RMS quota.", key="ra_confirm")
    if st.button(f"Run {len(items):,} analysis(es)", type="primary", key="ra_go", disabled=not ok) and C.need_key(conn, "risk"):
        state = R.new_state(edm, items, {"group": bool(group), "group_by_layer": bool(by_layer)}, _settings(), valid if use_tr else [])
        state["driver"] = _sid()
        _store().put(state)
        ss["ra_state"], ss["ra_refreshed"] = state, False
        st.rerun()


# ---------------------------------------------------------------------------------------------- watching a run
def _tracker(state: dict) -> str:
    keys = ["submit", "wait_analyses", "find"] + (["group", "wait_groups", "find2"] if state["options"]["group"] else []) + ["done"]
    labels = dict(R.STAGES)
    cur = state["stage"]
    rows = []
    for k in keys:
        if state["status"] == "DONE" or keys.index(k) < (keys.index(cur) if cur in keys else 0):
            cls, det = "done", ""
        elif k == cur:
            cls, det = ("fail" if state["status"] == "FAILED" else ("pend" if state["status"] == "CANCELLED" else "act")), state.get("waiting", "")
        else:
            cls, det = "pend", ""
        rows.append(f'<div class="trk-row {cls}"><span class="dot"></span><span class="lbl">{html.escape(labels[k])}</span><span class="det">{html.escape(str(det))}</span></div>')
    return f'<div class="trk">{"".join(rows)}</div>'


def _run_view(conn: C.Conn) -> None:
    state = ss["ra_state"]
    runner = R.AnalysisRunner(_api(conn), save=_store().put)
    st.markdown(f"**{state['edm']['name']}**  ·  started {state['created'].replace('T', ' ').replace('Z', '')}  ·  {len(state['plan'])} analysis(es)")

    @st.fragment(run_every="4s" if state["status"] == "RUNNING" else None)
    def _live():
        s = ss["ra_state"]
        if s["status"] == "RUNNING":
            s["driver"] = _sid()
            runner.advance(s)
        st.progress(R.progress(s), text=s["waiting"] or s["status"].title())
        st.markdown(_tracker(s), unsafe_allow_html=True)
        C.dataframe(R.jobs_frame(s)[TRACK_COLS], hide_index=True, height=min(380, 40 + 35 * max(len(s["jobs"]), 1)), **C.STRETCH)
        with st.expander("Run log", expanded=s["status"] == "FAILED"):
            st.code("\n".join(s["log"][-60:]) or "(nothing yet)", language=None)
        if s["status"] != "RUNNING" and not ss.get("ra_refreshed"):
            ss["ra_refreshed"] = True
            st.rerun()

    _live()
    if state["status"] == "FAILED":
        st.error(redact(state["error"], conn.risk_key))
        if st.button("Resume", key="ra_resume"):
            runner.resume(state)
            ss["ra_refreshed"] = False
            st.rerun()
    elif state["status"] == "CANCELLED":
        st.warning("Stopped. Anything RMS had already started keeps running there.")
    elif state["status"] == "DONE":
        st.success("The run has finished.")
    b1, b2, b3, _ = st.columns([1.2, 2.2, 1.6, 4])
    if state["status"] == "RUNNING" and b1.button("Stop", key="ra_stop", help="Stops this page tracking the run. What RMS has already started keeps running."):
        runner.cancel(state)
        st.rerun()
    if state["status"] in ("DONE", "CANCELLED", "FAILED") and any(not j["ok"] for j in state["jobs"]) and b2.button("Retry the ones RMS did not accept", key="ra_retry",
                                                                                                                    help="Only analyses RMS refused are sent again; one RMS accepted is never started twice."):
        runner.retry_failed(state)
        ss["ra_refreshed"] = False
        st.rerun()
    if state["status"] != "RUNNING" and b3.button("Start another run", key="ra_new"):
        for k in ("ra_state", "ra_refreshed", "ra_plan", "ra_items"):
            ss.pop(k, None)
        st.rerun()
    if state["status"] in ("DONE", "CANCELLED", "FAILED"):
        _results(state)


def _results(state: dict) -> None:
    rep = R.report(state)
    ids = R.analysis_ids(state)
    found = sum(1 for j in state["jobs"] if j["analysis_id"])
    C.section("Result")
    C.kpis([("Analyses found", f"{found:,} / {len(state['plan']):,}", "planned", "#2E7D5B" if found == len(state["plan"]) else "#B7791F"),
            ("Groups", f"{sum(1 for gr in state['groups'] if gr['group_analysis_id']):,} / {len(state['groups']):,}", "found / started", "#1F4A75"),
            ("Problems", f"{len(state['issues']):,}", "see below", "#B23A48" if state["issues"] else "#2E7D5B"),
            ("Treaties", f"{len(state['treaties']):,}", "applied", "#8A94A6")])
    for msg in state["issues"]:
        st.warning(msg)
    for msg in state["notes"]:
        st.caption(msg)
    C.dataframe(rep["Analyses"], hide_index=True, **C.STRETCH)
    if state["groups"]:
        st.markdown("**Groups**")
        C.dataframe(rep["Groups"], hide_index=True, **C.STRETCH)
    if ids:
        st.markdown("**Analysis IDs from this run** - paste them into the analysis box on screens 6, 7 and 8:")
        st.code(", ".join(ids), language=None)
    stamp = exports.stamp()
    files = {f"running_analysis_{stamp}.xlsx": exports.xlsx_bytes(rep), f"running_analysis_{stamp}.csv": exports.csv_bytes(rep["Analyses"]),
             f"running_analysis_{stamp}.json": json.dumps(state, indent=2, default=str).encode("utf-8")}
    C.downloads("Running analysis", state["edm"]["name"], files, {"run": state["id"], "edm": state["edm"]["name"], "status": state["status"], "analyses": found}, key="ra_dl")


# ---------------------------------------------------------------------------------------------- earlier runs
def _open(run_id: str) -> None:
    state = _store().get(run_id)
    if state:
        ss["ra_state"], ss["ra_refreshed"] = state, state["status"] != "RUNNING"


def _recent() -> None:
    runs = _store().recent()
    if not runs:
        return
    with st.expander(f"Earlier runs ({len(runs)})", expanded=any(r["status"] == "RUNNING" for r in runs)):
        st.caption("A run is saved after every step, so you can close the page and come back to it here.")
        for r in runs:
            c1, c2 = st.columns([6, 1.2])
            c1.markdown(f"**{r['edm']}**  ·  {r['created'][:16].replace('T', ' ')}  ·  {r['status'].title()}  ·  {r['found']} of {r['analyses']} analyses found")
            busy = r["status"] == "RUNNING" and time.time() - float(r["updated_ts"] or 0) < 30
            if c2.button("Open", key=f"ra_open_{r['id']}", help="This run was updated moments ago - it may still be open in another window." if busy else None):
                _open(r["id"])
                st.rerun()
        if any(r["status"] == "RUNNING" and time.time() - float(r["updated_ts"] or 0) < 30 for r in runs):
            st.warning("A run was updated in the last 30 seconds, so it may still be open in another window. Opening it in two places at once could start analyses twice.")
