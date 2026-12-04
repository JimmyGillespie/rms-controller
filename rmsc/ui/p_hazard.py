"""2 - Hazards: look hazard data up for a list of locations (Location Intelligence) - from a file, the Geocoder, or an EDM's locations -
or add hazard data to the locations inside an RMS EDM (RMS's own hazard job)."""
from __future__ import annotations

import html
import json
import re
import time

import pandas as pd
import streamlit as st

from .. import exports
from .. import geohaz as H
from .. import li
from ..config import redact
from . import common as C
from .p_lists import load_edms

ss = st.session_state
MODE_LI = "Look up hazard data for a list of locations"
MODE_EDM = "Add hazard data to the locations in an EDM (in RMS)"
DEFAULT_SEL = {"eq", "mmi"}
XLSX_MAX_ROWS = 50_000
PREVIEW_ROWS = 500
QUICK0 = "Quick pick..."
HZ_QUICK = [QUICK0] + list(H.QUICK_PICKS) + ["Nothing"]


def render(conn: C.Conn) -> None:
    C.title("Hazards", "Add hazard data to the locations in an RMS EDM, or look it up for a list of locations.")
    mode = st.radio("What do you want to do?", [MODE_LI, MODE_EDM], horizontal=True, key="haz_mode")
    if mode == MODE_EDM:
        _edm_hazard(conn)
    else:
        _li_lookup(conn)


def _pick(label: str, columns: list, guess: str, key: str, required: bool = False) -> str:
    opts = ["(none)"] + list(columns)
    v = st.selectbox(label + (" *" if required else ""), opts, index=opts.index(guess) if guess in opts else 0, key=f"{key}_{C.colsig(columns)}")
    return "" if v == "(none)" else v


def _edm_picker(conn: C.Conn, key: str):
    """Choose an EDM from the loaded list (loads it first if needed). -> {'id', 'name'} or None."""
    df = ss.get("edms_df")
    if df is None or df.empty:
        st.info("The EDMs have not been loaded yet.")
        if st.button("Load EDMs from RMS", type="primary", key=f"{key}_load") and C.need_key(conn, "risk"):
            load_edms(conn, None)
            st.rerun()
        return None
    rows = df.drop_duplicates("exposureId")
    dup = rows["exposureName"].astype(str).duplicated(keep=False)
    labels = {(f"{n} ({i})" if d else str(n)): {"id": str(i), "name": str(n)} for n, i, d in zip(rows["exposureName"], rows["exposureId"], dup)}
    c1, c2 = st.columns([4, 1.2])
    pick = c1.selectbox("EDM", list(labels), index=None, placeholder="Choose an EDM (type to search)", key=key)
    if c2.button("Reload EDMs", key=f"{key}_reload", **C.STRETCH):
        load_edms(conn, None)
        st.rerun()
    return labels.get(pick) if pick else None


# ================================================================================================ add hazard data to an EDM (RMS geohaz job)
def _hz_quick() -> None:
    name = ss.get("hz_quick")
    if name in H.QUICK_PICKS:
        ss["hz_pick"] = list(H.QUICK_PICKS[name])
    elif name == "Nothing":
        ss["hz_pick"] = []
    ss["hz_quick"] = QUICK0


def _hz_ports(conn: C.Conn, edm: dict) -> list:
    cache = ss.setdefault("hz_ports", {})
    if edm["id"] not in cache:
        with st.spinner("Reading the portfolios..."):
            ports, err = H.GeohazApi(conn.risk()).portfolios(edm["id"])
        if err and not ports:
            st.error("Could not read the portfolios. " + redact(err, conn.risk_key))
            return []
        cache[edm["id"]] = ports
    if not cache[edm["id"]]:
        st.warning("This EDM has no portfolios.")
    return cache[edm["id"]]


def _hz_layers():
    """The layer choice -> [{'name', 'engine', 'version'}] (empty list when nothing is chosen) or None when a choice is invalid."""
    c1, c2 = st.columns([1.8, 3])
    c1.selectbox("Quick pick", HZ_QUICK, key="hz_quick", on_change=_hz_quick, help="Tick a set of layers at once. You can still change single layers below.")
    c2.caption("Hazard layers are the lookups RMS runs on each location before a detailed-model (RL) or HD analysis. Earthquake and windstorm are for the "
               "detailed loss models; flood, surge and wildfire are for the HD models.")
    pick = st.multiselect("Hazard layers", list(H.LAYERS), key="hz_pick", format_func=lambda k: H.LAYERS[k]["label"])
    versions = {}
    if pick:
        with st.expander("Versions (the defaults match the model versions in your AnalysisSettings.xlsx)"):
            cols = st.columns(min(len(pick), 3))
            for i, k in enumerate(pick):
                lay = H.LAYERS[k]
                versions[k] = cols[i % len(cols)].selectbox(lay["label"], lay["versions"], index=lay["versions"].index(lay["default_version"]), key=f"hz_ver_{k}",
                                                             help=lay["note"])
    custom = []
    with st.expander("Another layer (one that is not in the list)"):
        a, b, c = st.columns([2, 1, 1])
        name = a.text_input("Layer name", key="hz_c_name", placeholder="cs_risk_score", help="The layer's name in the Geohaz API (lower case).")
        eng = b.selectbox("Engine", ["RL", "HD"], key="hz_c_eng")
        ver = c.text_input("Version", key="hz_c_ver", placeholder="24.0")
        if name.strip():
            try:
                custom.append(H.custom_layer(name, eng, ver))
            except ValueError as exc:
                st.warning(str(exc))
    try:
        return H.selection_from_keys(pick, versions) + custom
    except ValueError as exc:
        st.warning(str(exc))
        return None


def _edm_hazard(conn: C.Conn) -> None:
    if ss.get("hz_state"):
        _hz_run_view(conn)
        return
    _hz_recent()
    edm = _edm_picker(conn, "hz_edm")
    if edm is None:
        return
    ports = _hz_ports(conn, edm)
    if not ports:
        return
    st.caption(f"{len(ports)} portfolio(s) in {edm['name']}. RMS adds the hazard data to the locations of one portfolio at a time.")
    if st.radio("What to run on", ["Every portfolio in the EDM", "Choose portfolios"], horizontal=True, key="hz_scope") == "Every portfolio in the EDM":
        sel_ports = ports
    else:
        by_id = {p["id"]: p for p in ports}
        sel_ports = [by_id[i] for i in st.multiselect("Portfolios", list(by_id), format_func=lambda i: by_id[i]["name"], key="hz_ports_sel")]

    # Every control is drawn on every run (no early returns): Streamlit forgets the state of a widget that is not drawn, so returning early
    # would throw away choices already made. What is missing only disables the Run button.
    C.section("1. Which layers?")
    selection = _hz_layers()

    C.section("2. Options")
    o1, o2, o3 = st.columns(3)
    geo = o1.checkbox("Geocode the locations first", key="hz_geo", help="Adds coordinates to locations that have none. Hazard lookups need coordinates, so tick this if the EDM was not geocoded.")
    gver = o1.selectbox("Geocode version", H.GEOCODE_VERSIONS, index=len(H.GEOCODE_VERSIONS) - 1, key="hz_gver", disabled=not geo)
    skip_geo = o2.checkbox("Skip locations that already have coordinates", value=True, key="hz_skipgeo", disabled=not geo)
    skip_haz = o3.checkbox("Skip locations that already have this hazard data", value=False, key="hz_skiphaz",
                           help="Off: every location is looked up again. On: only locations without the data (faster on a second run).")
    over = o3.checkbox("Replace values that were entered by hand", value=False, key="hz_override",
                       help="Off: hazard values a user typed into a location are kept. On: they are replaced by the looked-up values.")

    problems, layers = [], None
    if not sel_ports:
        problems.append("Choose at least one portfolio.")
    if selection is None:
        problems.append("Fix the layer choice above.")
    elif not selection:
        problems.append("Choose at least one layer, or use a quick pick.")
    else:
        try:
            layers = H.build_layers(selection, geocode=bool(geo), geocode_version=gver, skip_prev_geocoded=bool(skip_geo), skip_prev_hazard=bool(skip_haz),
                                    override_user_def=bool(over))
        except ValueError as exc:
            problems.append(str(exc))
    for msg in problems:
        st.info(msg)
    if layers:
        C.kpis([("Portfolios", f"{len(sel_ports):,}", "one RMS job each", "#14304D"), ("Layers", f"{len(selection):,}", "in every job" + (" + geocode" if geo else ""), "#1F4A75"),
                ("Changes in RMS", "yes", "writes hazard values to the locations", "#B7791F")])
        with st.expander("What will be sent to RMS"):
            st.caption(f"One request per portfolio: POST riskmodeler/v2/portfolios/{{id}}/geohaz?datasource={edm['name']} - the same list of layers each time. "
                       "If RMS says that path does not exist, the v1 path is tried.")
            st.code(json.dumps(layers, indent=2), language="json")

    C.section("3. Run")
    ok = st.checkbox(f"I understand this adds hazard data to the locations of {len(sel_ports)} portfolio(s) in {edm['name']}, in RMS. It can take a while and uses RMS quota.",
                     key="hz_confirm")
    if st.button(f"Add hazard data to {len(sel_ports):,} portfolio(s)", type="primary", key="hz_go", disabled=not ok or bool(problems)) and C.need_key(conn, "risk"):
        state = H.new_state(edm, sel_ports, layers)
        H.HazStore(C.get_saver().roots).put(state)
        ss["hz_state"], ss["hz_refreshed"] = state, False
        st.rerun()


def _hz_tracker(state: dict) -> str:
    jobs = {j["index"]: j for j in state["jobs"]}
    rows = []
    for i, p in enumerate(state["plan"][:25]):
        j = jobs.get(i)
        if j is None:
            cls, det = "pend", ""
        elif not j["ok"]:
            cls, det = "fail", "not accepted"
        elif j["status"] in H.OK:
            cls, det = "done", "finished"
        elif j["status"] in H.BAD:
            cls, det = "fail", j["status"].lower()
        elif j["status"] == "UNREADABLE":
            cls, det = "done", "finished? (status unreadable)"
        else:
            cls, det = "act", j["status"].lower()
        rows.append(f'<div class="trk-row {cls}"><span class="dot"></span><span class="lbl">{html.escape(p["portfolio_name"])}</span><span class="det">{html.escape(det)}</span></div>')
    if len(state["plan"]) > 25:
        rows.append(f'<div class="trk-row pend"><span class="dot"></span><span class="lbl">... and {len(state["plan"]) - 25} more</span><span class="det"></span></div>')
    return f'<div class="trk">{"".join(rows)}</div>'


def _hz_run_view(conn: C.Conn) -> None:
    state = ss["hz_state"]
    store = H.HazStore(C.get_saver().roots)
    runner = H.GeohazRunner(H.GeohazApi(conn.risk()), save=store.put)
    st.markdown(f"**{state['edm']['name']}**  ·  started {state['created'].replace('T', ' ').replace('Z', '')}  ·  {len(state['plan'])} portfolio(s)  ·  "
                f"{H.describe_layers(state['layers'])}")

    @st.fragment(run_every="4s" if state["status"] == "RUNNING" else None)
    def _live():
        s = ss["hz_state"]
        if s["status"] == "RUNNING":
            runner.advance(s)
        st.progress(H.progress(s), text=s["waiting"] or s["status"].title())
        st.markdown(_hz_tracker(s), unsafe_allow_html=True)
        C.dataframe(H.jobs_frame(s), hide_index=True, height=min(300, 40 + 35 * max(len(s["jobs"]), 1)), **C.STRETCH)
        with st.expander("Run log", expanded=s["status"] == "FAILED"):
            st.code("\n".join(s["log"][-60:]) or "(nothing yet)", language=None)
        if s["status"] != "RUNNING" and not ss.get("hz_refreshed"):
            ss["hz_refreshed"] = True
            st.rerun()

    _live()
    if state["status"] == "FAILED":
        st.error(redact(state["error"], conn.risk_key))
        if st.button("Resume", key="hz_resume"):
            runner.resume(state)
            ss["hz_refreshed"] = False
            st.rerun()
    elif state["status"] == "CANCELLED":
        st.warning("Stopped. A job RMS had already started keeps running there.")
    elif state["status"] == "DONE":
        st.success("The run has finished.")
    b1, b2, b3, _ = st.columns([1.2, 2.2, 1.6, 4])
    if state["status"] == "RUNNING" and b1.button("Stop", key="hz_stop", help="Stops this page tracking the run. A job RMS has already started keeps running there."):
        runner.cancel(state)
        st.rerun()
    if state["status"] != "RUNNING" and any((not j["ok"]) or j["status"] in H.BAD for j in state["jobs"]) \
            and b2.button("Run the failed ones again", key="hz_retry", help="Only portfolios whose job RMS refused or that failed are run again; a finished job is never started twice."):
        runner.retry_failed(state)
        ss["hz_refreshed"] = False
        st.rerun()
    if state["status"] != "RUNNING" and b3.button("Start another run", key="hz_new"):
        for k in ("hz_state", "hz_refreshed"):
            ss.pop(k, None)
        st.rerun()
    if state["status"] in ("DONE", "CANCELLED", "FAILED"):
        _hz_results(state)


def _hz_results(state: dict) -> None:
    rep = H.report(state)
    done = sum(1 for j in state["jobs"] if j["ok"] and j["status"] in H.OK)
    C.section("Result")
    C.kpis([("Portfolios done", f"{done:,} / {len(state['plan']):,}", "hazard job finished", "#2E7D5B" if done == len(state["plan"]) else "#B7791F"),
            ("Problems", f"{len(state['issues']):,}", "see below", "#B23A48" if state["issues"] else "#2E7D5B"),
            ("Layers", f"{len(state['layers']):,}", "per job", "#1F4A75")])
    for msg in state["issues"]:
        st.warning(msg)
    for msg in state["notes"]:
        st.caption(msg)
    if done:
        st.caption("The hazard data is now on those locations in RMS. To look at the locations, choose 'Look up hazard data for a list of locations' and 'An EDM's locations'.")
    stamp = exports.stamp()
    files = {f"edm_hazard_{stamp}.xlsx": exports.xlsx_bytes(rep), f"edm_hazard_jobs_{stamp}.csv": exports.csv_bytes(rep["Jobs"]),
             f"edm_hazard_{stamp}.json": json.dumps(state, indent=2, default=str).encode("utf-8")}
    C.downloads("EDM hazard", state["edm"]["name"], files, {"run": state["id"], "edm": state["edm"]["name"], "status": state["status"], "portfolios_done": done}, key="hz_dl")


def _hz_open(run_id: str) -> None:
    state = H.HazStore(C.get_saver().roots).get(run_id)
    if state:
        ss["hz_state"], ss["hz_refreshed"] = state, state["status"] != "RUNNING"


def _hz_recent() -> None:
    runs = H.HazStore(C.get_saver().roots).recent()
    if not runs:
        return
    with st.expander(f"Earlier hazard runs ({len(runs)})", expanded=any(r["status"] == "RUNNING" for r in runs)):
        st.caption("A run is saved after every step, so you can close the page and come back to it here.")
        for r in runs:
            c1, c2 = st.columns([6, 1.2])
            c1.markdown(f"**{r['edm']}**  ·  {r['created'][:16].replace('T', ' ')}  ·  {r['status'].title()}  ·  {r['done']} of {r['portfolios']} portfolios done")
            if c2.button("Open", key=f"hz_open_{r['id']}"):
                _hz_open(r["id"])
                st.rerun()
        if any(r["status"] == "RUNNING" and time.time() - float(r["updated_ts"] or 0) < 30 for r in runs):
            st.warning("A run was updated in the last 30 seconds, so it may still be open in another window. Opening it in two places at once could start a job twice.")


# ================================================================================================ look hazard data up for a list of locations (Location Intelligence)
def _apply_quick() -> None:
    name = ss.get("haz_quick")
    if name and name != li.QUICK_PICKS[0]:
        ss["haz_sel"] = li.quick_pick(name)
        ss["haz_ver"] = ss.get("haz_ver", 0) + 1                      # a new editor key, so the ticks change on screen
    ss["haz_quick"] = li.QUICK_PICKS[0]


def _layer_picker() -> list:
    """The catalog as a table with a Use tick per layer, quick picks, and a box for a layer that is not listed. -> layer ids."""
    sel = ss.setdefault("haz_sel", set(DEFAULT_SEL))
    c1, c2 = st.columns([1.4, 3])
    c1.selectbox("Quick pick", li.QUICK_PICKS, key="haz_quick", on_change=_apply_quick, help="Tick whole groups at once. You can still change single layers below.")
    c2.caption("Every layer on the US / Canada / Caribbean list of the RMS Location Intelligence API. Risk score and loss cost layers use the construction, "
               "occupancy, year built, stories and value columns if you map them (otherwise RMS applies its defaults).")
    table = li.layer_table()
    table.insert(0, "Use", table["Id"].isin(sel))
    shown = table.drop(columns=["Id"])
    edited = st.data_editor(shown, hide_index=True, height=440, key=f"haz_tbl_{ss.get('haz_ver', 0)}", disabled=[c for c in shown.columns if c != "Use"],
                            column_config={"Use": st.column_config.CheckboxColumn("Use", width="small"), "Group": st.column_config.TextColumn(width="medium"),
                                           "Layer": st.column_config.TextColumn(width="medium"), "Type": st.column_config.TextColumn(width="small"),
                                           "Region": st.column_config.TextColumn(width="medium"), "What you get": st.column_config.TextColumn(width="large"),
                                           "Layer code": st.column_config.TextColumn(width="medium")},
                            **C.STRETCH)
    ss["haz_sel"] = set(table.loc[edited["Use"].values, "Id"])
    ids = [h for h in table["Id"] if h in ss["haz_sel"]]
    with st.expander("Another layer (one that is not in the list)"):
        a, b = st.columns([3, 1.5])
        path = a.text_input("Layer code - the part after /li/", key="haz_custom_path", placeholder="us_xx_yyy/latest",
                            help="Any Location Intelligence layer is called the same way, POST /li/<layer>/<version>. Use this for a layer or version not listed above.")
        kind = b.selectbox("Type of layer", ["auto", "hazard", "risk_score", "loss_cost"], format_func=lambda k: "Detect from the name" if k == "auto" else li.KIND_LABEL[k],
                           key="haz_custom_kind", help="Hazard sends the location only; risk score and loss cost also send the construction, occupancy and values. "
                                                       "'Detect' reads it from the name (..._loss_cost, ..._risk_score, otherwise hazard).")
        if path.strip():
            if re.fullmatch(r"[A-Za-z0-9_]+/[A-Za-z0-9._]+", path.strip()):
                ids.append(f"custom:{li.guess_kind(path) if kind == 'auto' else kind}:{path.strip()}")
            else:
                st.warning("Use the form  layer_name/version, for example  us_ws_loss_cost/25.0")
    return ids


def _edm_locations(conn: C.Conn):
    """Read an EDM's locations as a table. -> (DataFrame, column defaults) or (None, {})."""
    edm = _edm_picker(conn, "haz_li_edm")
    if edm is None:
        return None, {}
    c1, c2 = st.columns([1.8, 4])
    if c1.button("Read the EDM's locations", type="primary", key="haz_read_locs") and C.need_key(conn, "risk"):
        bar = st.progress(0.0, text="Reading the EDM's locations...")
        details, err = conn.risk().location_details(edm["id"], progress=lambda n: bar.progress(min(0.95, n / 100000), text=f"{n:,} locations read"), fresh=True)
        bar.empty()
        ss["haz_edm_locs"] = {"edm": edm, "df": H.edm_locations_frame(details), "err": err}
    got = ss.get("haz_edm_locs")
    if not got or got["edm"]["id"] != edm["id"]:
        c2.caption("Press the button to read this EDM's locations from RMS (the lookups then run on them).")
        return None, {}
    df = got["df"]
    if got["err"]:
        st.warning("Not every location could be read: " + redact(got["err"], conn.risk_key))
    if df.empty:
        st.warning("No locations were found in this EDM.")
        return None, {}
    s = H.locations_summary(df)
    C.kpis([("Locations", f"{s['locations']:,}", "in the EDM", "#14304D"), ("With coordinates", f"{s['with_coordinates']:,}", "can be looked up", "#2E7D5B" if not s["without_coordinates"] else "#B7791F"),
            ("States", f"{s['states']:,}", "", "#8A94A6")])
    if s["without_coordinates"]:
        st.warning(f"{s['without_coordinates']:,} location(s) have no coordinates, so the lookups skip them. Add coordinates first with 'Add hazard data to the locations in an EDM' "
                   "(tick 'Geocode the locations first'), then read the locations again.")
    st.caption("The result is a file with one row per location, keyed by Location ID. The EDM table has the total value (TIV) but not the building / contents / BI split, "
               "so risk score and loss cost layers use RMS's default values.")
    none = {k: "" for k in ("construction", "occupancy", "bldg", "contents", "bi")}
    return df, {"lat": "Latitude", "lon": "Longitude", "state": "State", "street": "Street Address", "city": "City", "postal": "Postal Code", "year_built": "Year Built",
                "stories": "Stories", **none}


def _li_lookup(conn: C.Conn) -> None:
    geo = ss.get("geo_result")
    has_geo = bool(geo and "latitude" in geo["df"].columns and geo["df"]["geo_status"].eq("OK").any())
    src = st.radio("Locations", (["Use the Geocoder results"] if has_geo else []) + ["Upload a file", "An EDM's locations"], horizontal=True, key="haz_src")
    if src == "Use the Geocoder results":
        df = geo["df"][geo["df"]["geo_status"].eq("OK")].reset_index(drop=True)
        st.caption(f"{len(df):,} geocoded location(s) from the Geocoder screen.")
        defaults = {"lat": "latitude", "lon": "longitude", "state": "match_state", "street": "match_street", "city": "match_city", "postal": "match_postal",
                    "country": "match_country"}
    elif src == "Upload a file":
        df = C.read_table(st.file_uploader("Drag and drop a CSV or Excel file (needs latitude, longitude and state / province)", type=["csv", "xlsx"], key="haz_up"))
        defaults = {}
    else:
        df, defaults = _edm_locations(conn)
    if df is None or df.empty:
        if src != "An EDM's locations":
            st.info("Choose locations to continue.")
        _show_results()
        return
    cl = list(df.columns)

    def guess(field, *aliases):
        if field in defaults:
            d = defaults[field]
            return d if (d in cl or d == "") else li.guess_column(cl, *aliases)
        return li.guess_column(cl, *aliases)

    st.markdown("**Which columns hold what?**")
    a = st.columns(7)
    with a[0]:
        lat = _pick("Latitude", cl, guess("lat", "latitude", "lat"), "haz_c_lat", True)
    with a[1]:
        lon = _pick("Longitude", cl, guess("lon", "longitude", "lon", "lng"), "haz_c_lon", True)
    with a[2]:
        state = _pick("State / province", cl, guess("state", "state", "stcd", "admin1", "statecode", "province", "match_state"), "haz_c_state")
    with a[3]:
        country = _pick("Country (optional)", cl, guess("country", "country", "countrycode"), "haz_c_country")
    with a[4]:
        street = _pick("Street", cl, guess("street", "street", "streetaddress", "address"), "haz_c_street")
    with a[5]:
        city = _pick("City", cl, guess("city", "city"), "haz_c_city")
    with a[6]:
        postal = _pick("Zip / postcode", cl, guess("postal", "zip", "postal", "postalcode"), "haz_c_zip")
    cols = {"lat": lat, "lon": lon, "state": state, "country": country, "street": street, "city": city, "postal": postal}
    with st.expander("Optional columns used by the risk score and loss cost layers (construction, occupancy, values)"):
        b = st.columns(7)
        for i, (f, lab, al) in enumerate([("construction", "Construction (ATC code)", ("construction", "bldgclass")), ("occupancy", "Occupancy (ATC code)", ("occupancy", "occtype")),
                                          ("year_built", "Year built", ("yearbuilt",)), ("stories", "Stories", ("stories", "numstories")),
                                          ("bldg", "Building value", ("building", "buildingvalue", "eqcv1val")), ("contents", "Contents value", ("contents", "eqcv2val")),
                                          ("bi", "BI value", ("bi", "eqcv3val"))]):
            with b[i]:
                cols[f] = _pick(lab, cl, guess(f, *al), f"haz_c_{f}")

    C.section("Which layers?")
    picked = _layer_picker()
    if not picked:
        st.info("Tick at least one layer.")
        _show_results()
        return
    missing = [n for n, v in (("latitude", lat), ("longitude", lon)) if not v]
    if missing:
        st.warning("Choose the " + " and ".join(missing) + " column" + ("s" if len(missing) > 1 else "") + " above.")
        _show_results()
        return

    o1, o2 = st.columns([1.2, 2.8])
    first_n = o1.number_input("Try the first N rows (0 = all)", min_value=0, value=0, step=100, key="haz_first",
                              help="Quick way to test a choice of layers before paying for the whole list.")
    with o2.expander("Layer options (advanced)"):
        opt_txt = st.text_area("Extra layer options as JSON", key="haz_opts", height=70, placeholder='{"someOption": "value"}',
                               help="Sent as layerOptions to the risk score and loss cost layers you picked. Leave blank to use RMS's defaults.")
    options = None
    if opt_txt.strip():
        try:
            options = json.loads(opt_txt)
            if not isinstance(options, dict):
                raise ValueError("not an object")
        except ValueError:
            st.warning("The layer options are not valid JSON (it must look like {\"name\": \"value\"}). They will be ignored until fixed.")
            options = None
    sub = df.head(int(first_n)) if first_n else df
    mapped = [c for c in cols.values() if c]
    sig = (len(sub), tuple(sorted(cols.items())), tuple(sorted(picked)), int(pd.util.hash_pandas_object(sub[mapped].astype(str), index=False).sum() % (2 ** 62)) if mapped else 0)
    if ss.get("_haz_count", (None, None))[0] != sig:
        ss["_haz_count"] = (sig, li.count_requests(sub, cols, picked))
    total, sendable = ss["_haz_count"][1]
    C.kpis([("Locations", f"{len(sub):,}", "to look up", "#14304D"), ("Layers", str(len(picked)), "selected", "#1F4A75"),
            ("Requests", f"{sendable:,}", f"{total - sendable:,} not sent (duplicates or not applicable)" if total != sendable else "none skipped", "#B7791F")])
    ok = st.checkbox(f"I understand these lookups may be chargeable. Send {sendable:,} request(s).", key="haz_confirm")
    workers = st.slider("Parallel requests", 1, 12, 6, key="haz_workers", help="Lower this if RMS returns 'too many requests' (429).")
    if st.button("Run layers", type="primary", key="haz_go", disabled=not ok or sendable == 0) and C.need_key(conn, "li"):
        bar = st.progress(0.0, text="Looking up layers...")
        out, stats = li.run_hazards(conn.http(), conn.host, conn.li_key, sub, cols, picked, workers=workers, options=options,
                                    progress=lambda d, t: bar.progress(d / max(t, 1), text=f"{d:,} of {t:,} requests done"))
        bar.empty()
        summary = li.layer_summary(out, picked)
        stamp = exports.stamp()
        files = {f"layers_{stamp}.csv": exports.csv_bytes(out), f"layer_summary_{stamp}.csv": exports.csv_bytes(summary)}
        if len(out) <= XLSX_MAX_ROWS:
            files[f"layers_{stamp}.xlsx"] = exports.xlsx_bytes({"Layers": out, "Summary": summary})
        ss["haz_result"] = {"df": out, "stats": stats, "hazards": picked, "lat": lat, "lon": lon, "summary": summary, "files": files}
    _show_results()


def _show_results() -> None:
    res = ss.get("haz_result")
    if not res:
        return
    df, stats = res["df"], res["stats"]
    C.section("Result")
    C.kpis([("Rows", f"{len(df):,}", "looked up", "#14304D"), ("Requests sent", f"{stats['unique_requests']:,}", "after removing duplicates", "#1F4A75"),
            ("Skipped", f"{stats['skipped']:,}", "layer does not apply to the row", "#8A94A6"),
            ("Errors", f"{stats['errors']:,}", "see the table below", "#B23A48" if stats["errors"] else "#2E7D5B")])
    C.dataframe(res["summary"], hide_index=True, **C.STRETCH)
    if stats["errors"]:
        st.warning("Some requests were refused by RMS. 'Most common error' shows why, for example a layer your licence does not include or a bad version.")
    new_cols = li.hazard_columns(df, res["hazards"])
    if st.checkbox("Show a map", value=False, key="haz_show_map"):
        pick = [c for c in new_cols if not c.endswith("_status") and not c.endswith("_warnings")]
        colour_by = st.selectbox("Colour the map by", ["(none)"] + pick, key="haz_colour")
        m = df.copy()
        cats = C.category_colors(m[colour_by]) if colour_by != "(none)" else {}
        m["fill_color"] = [cats.get(str(v), [47, 109, 181, 210]) for v in m[colour_by]] if cats else [[47, 109, 181, 210]] * len(m)
        tip = [colour_by] if colour_by != "(none)" else []
        C.show_map(m, res["lat"], res["lon"], tooltip=("<b>" + colour_by + "</b>: {" + colour_by + "}") if tip else "", tooltip_cols=tip, height=380)
    st.caption(f"Preview of the first {min(len(df), PREVIEW_ROWS):,} rows - the downloads have every row and every column.")
    C.dataframe(df, max_rows=PREVIEW_ROWS, hide_index=True, height=320, **C.STRETCH)
    C.downloads("Layers", "_".join(h.split(":")[-1].split("/")[0] for h in res["hazards"])[:60], res["files"],
                {"layers": res["hazards"], "rows": len(df), "errors": stats["errors"]}, key="haz_dl")
