"""Running Analysis: start the perils for an EDM or portfolio in RMS (with the EDM's treaties), wait for them, and group them if asked.

Ported from the quote desk:  service.py (submit_analysis, check_workflow, the grouping calls)  and  autorun.py (the AutoRunner stage machine).
What is kept:   the same RMS calls and body shape, and a runner whose advance() does ONE step of work and never sleeps, with the whole state
                saved after every step, so a page refresh, a closed tab or a restarted app never loses or repeats anything.
What changed:   * the settings come from your AnalysisSettings.xlsx (the model profile IDs below)
                * EQFF runs only on the _FF portfolios and SS only on the _SS portfolios, exactly as your workbook shows
                * the EDM's treaties are applied to every analysis
                * analyses are found by the workflow job id RMS stamped on them, then grouped per portfolio or per layer
                * a submission is never retried automatically (a retry after a timeout could start the analysis twice).
No Streamlit in here, and no API key is ever stored in a run's state.
"""
from __future__ import annotations

import copy
import json
import re
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import pandas as pd

from . import perils as P
from .config import WORKERS, clean_key, redact
from .riskdata import RiskData, as_list, fetch_pages, g, gobj, parse_dates, to_num

# ---------------------------------------------------------------------------------------------- what can be run (from AnalysisSettings.xlsx)
RUN_ORDER = ["TR", "WF", "WT", "WS", "FL", "CS", "EQFF", "SS"]
MAIN_RUNS = ["TR", "WF", "WT", "WS", "FL", "CS"]
ROLE_LABEL = {"MAIN": "Main", "FF": "Fire following", "SS": "Storm surge"}


def _rt(label, short, derive, role, peril, region, engine, version, profile_id, profile_name, framework):
    return {"label": label, "short": short, "derive": derive, "role": role, "peril_code": peril, "region_code": region, "engine": engine,
            "engine_version": version, "profile_id": profile_id, "profile_name": profile_name, "framework": framework}


# profile ids, engines and versions are the values in your workbook (the model profile each existing analysis ran with)
RUN_TYPES = {
    "TR": _rt("Terrorism", "Terrorism", "TR", "MAIN", "TR", "ZZ", "HD", "HDv1.0", 68, "AS_US_Property_HD_TR", "PLT"),
    "WF": _rt("Wildfire", "Wildfire", "WF", "MAIN", "WF", "NA", "HD", "HDv2.0", 66, "AS_US_Property_HD_FR", "PLT"),
    "WT": _rt("Winterstorm", "Winterstorm", "WT", "MAIN", "WT", "NA", "DLM", "RL24", 64, "AS_US_Property_WTW", "ELT"),
    "WS": _rt("Hurricane (wind + surge)", "Hurricane", "WS", "MAIN", "WS", "NA", "DLM", "RL24", 61, "AS_US_Property_WS", "ELT"),
    "FL": _rt("Flood", "Flood", "FL", "MAIN", "FL", "US", "HD", "HDv1.2", 67, "AS_US_Property_HD_FL", "PLT"),
    "CS": _rt("Tornado / severe convective storm", "Tornado / SCS", "CS", "MAIN", "CS", "NA", "DLM", "RL24", 88, "AS_US_Property_TO", "ELT"),
    "EQFF": _rt("Earthquake - fire following only", "EQ fire following", "EQ", "FF", "EQ", "NA", "DLM", "RL24", 59, "AS_US_Property_EQFF", "ELT"),
    "SS": _rt("Hurricane - storm surge only", "Storm surge only", "WS", "SS", "WS", "NA", "DLM", "RL24", 75, "AS_US_Property_WS_SurgeOnly", "ELT"),
}
GLOBAL_DEFAULTS = {"franchiseDeductible": False, "minLossThreshold": 1.0, "treatConstructionOccupancyAsUnknown": True, "numMaxLossEvent": 1}


def default_settings() -> dict:
    """The settings every run starts from. The Excel gives the model profile, the output profile (1044 on every analysis), the currency and the event
    rate scheme (0 on every DLM analysis, none on the HD ones). The four global settings are the documented defaults - they are not in the Excel."""
    return {"runs": {c: {"profile_id": t["profile_id"], "scheme_id": 0 if t["engine"] == "DLM" else None} for c, t in RUN_TYPES.items()},
            "output_profile_id": 1044,
            "currency": {"code": "USD", "scheme": "RMS", "asOfDate": "2024-04-03T00:00:00Z", "vintage": "RL24"},
            "global": dict(GLOBAL_DEFAULTS),
            "group": {"num_simulations": 50000, "grouping_set_id": ""}}


# ---------------------------------------------------------------------------------------------- portfolios and the plan
def portfolio_role(name: str) -> str:
    """'Property_FF' -> FF (fire-following portfolio), 'Property_SS' -> SS (storm-surge portfolio), anything else MAIN."""
    parts = [p for p in re.split(r"[\s_\-]+", (name or "").strip()) if p]
    return parts[-1].upper() if len(parts) > 1 and parts[-1].upper() in ("FF", "SS") else "MAIN"


def layer_of(name: str) -> str:
    """The portfolio's layer: its name without a trailing _FF / _SS ('Property_Niche_FF' -> 'Property_Niche')."""
    n = (name or "").strip()
    return re.sub(r"[\s_\-]+(FF|SS)$", "", n, flags=re.I) if portfolio_role(n) != "MAIN" else n


def make_ports(items: list) -> list:
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        pid, name = g(it, "portfolioId") or g(it, "id"), g(it, "portfolioName") or g(it, "name")
        if pid:
            out.append({"id": pid, "name": name, "role": portfolio_role(name), "layer": layer_of(name)})
    return sorted(out, key=lambda p: (p["layer"].lower(), p["role"] != "MAIN", p["name"].lower()))


def _id(v) -> str:
    try:
        return str(int(float(v)))
    except (TypeError, ValueError):
        return str(v or "")


def existing_pairs(df: Optional[pd.DataFrame], edm_name: str) -> set:
    """(portfolio id, model profile id) pairs that already have an analysis in this EDM, from the analyses list. Failed analyses do not count."""
    need = {"exposureName", "exposureResourceId", "modelProfile.id"}
    if df is None or df.empty or not need <= set(df.columns):
        return set()
    d = df[df["exposureName"].astype(str).eq(edm_name)]
    if "isGroup" in d:
        d = d[~d["isGroup"].astype(str).str.lower().eq("true")]
    if "analysisStatus" in d:
        d = d[~d["analysisStatus"].astype(str).str.lower().str.contains("fail|error")]
    return {(_id(a), _id(b)) for a, b in zip(d["exposureResourceId"], d["modelProfile.id"])}


def earlier_codes(df: Optional[pd.DataFrame], edm_name: str) -> list:
    """Peril codes of the analyses already run in this EDM (a fallback when the policies say nothing)."""
    if df is None or df.empty or not {"exposureName", "perilCode"} <= set(df.columns):
        return []
    d = df[df["exposureName"].astype(str).eq(edm_name)]
    if "isGroup" in d:
        d = d[~d["isGroup"].astype(str).str.lower().eq("true")]
    return sorted({str(c).strip() for c in d["perilCode"] if str(c).strip() and str(c).strip().lower() != "nan"})


def derive(counts: dict, earlier=()) -> dict:
    """What the EDM covers, from {policy peril text: number of policies} (and the perils of earlier analyses as a fallback)."""
    res = P.derive_perils([{"peril": t} for t in counts], "", earlier)
    res["n_policies"] = sum(counts.values())
    return res


def auto_plan(ports: list, derived, existing: Optional[set] = None, settings: Optional[dict] = None) -> dict:
    """{portfolio id: [run codes]}. Main portfolios get the main perils that apply; _FF portfolios get EQFF (if the EDM has earthquake cover);
    _SS portfolios get SS (if it has windstorm cover). A combination that already has an analysis is left out when `existing` is given."""
    settings = settings or default_settings()
    derived = set(derived or ())
    out = {}
    for p in ports:
        runs = []
        for code in RUN_ORDER:
            rt = RUN_TYPES[code]
            if rt["role"] != p["role"] or rt["derive"] not in derived:
                continue
            if existing and (_id(p["id"]), _id(settings["runs"][code]["profile_id"])) in existing:
                continue
            runs.append(code)
        out[p["id"]] = runs
    return out


def plan_items(ports: list, picks: dict) -> list:
    """[{'portfolio_id', 'portfolio_name', 'run'}] in portfolio order, then run order."""
    return [{"portfolio_id": p["id"], "portfolio_name": p["name"], "run": c} for p in ports for c in RUN_ORDER if c in set(picks.get(p["id"], []))]


# ---------------------------------------------------------------------------------------------- the request RMS wants
def build_body(run: str, portfolio_id, edm_name: str, settings: dict, treaty_ids=()) -> dict:
    """POST /riskmodeler/v2/portfolios/{id}/process. The shape is the quote desk's, checked against the Risk Modeler documentation: id is an
    integer, the treaties are a list of treaty ids, and globalAnalysisSettings (all four attributes) is sent for DLM analyses only."""
    rt, rs = RUN_TYPES[run], settings["runs"][run]
    body = {"currency": dict(settings["currency"]), "edm": edm_name, "exposureType": "PORTFOLIO", "modelProfileId": int(rs["profile_id"]),
            "id": int(portfolio_id), "outputProfileId": int(settings["output_profile_id"])}
    if rs.get("scheme_id") not in (None, ""):
        body["eventRateSchemeId"] = int(rs["scheme_id"])
    if treaty_ids:
        body["treaties"] = [int(t) for t in treaty_ids]
    if rt["engine"] == "DLM":
        gs = settings["global"]
        body["globalAnalysisSettings"] = {"franchiseDeductible": bool(gs["franchiseDeductible"]), "minLossThreshold": float(gs["minLossThreshold"]),
                                          "treatConstructionOccupancyAsUnknown": bool(gs["treatConstructionOccupancyAsUnknown"]),
                                          "numMaxLossEvent": int(gs["numMaxLossEvent"])}
    return body


def group_name(edm: str, label: str, limit: int = 64) -> str:
    """'<EDM>: PORTFOLIO: <portfolio>' cut to RMS's 64 characters - the name your existing groups carry."""
    return f"{edm}: PORTFOLIO: {label}"[:limit]


# ---------------------------------------------------------------------------------------------- RMS calls
class RunApi:
    """Every RMS call the tab makes. Takes a RiskData (host, key, http, resource group)."""

    def __init__(self, rd: RiskData, grouping_key: str = "", grouping_rg: str = ""):
        self.rd, self.http, self.host, self.key = rd, rd.http, rd.host, rd.key
        self.grouping_key = clean_key(grouping_key) or rd.key
        self.grouping_rg = (grouping_rg or "").strip()
        self._gauth = ""

    # -- reading the EDM
    def portfolios(self, exposure_id) -> tuple:
        items, err = self.rd.paged(f"{self.rd.base}/exposures/{exposure_id}/portfolios", 100)
        return make_ports(items), err

    def policy_perils(self, exposure_id, max_rows: int = 100_000, progress=None) -> dict:
        """The peril text of every policy in the EDM, counted. Each page is reduced to that as it arrives, so a big EDM is not held in memory.
        -> {'counts': {text: policies}, 'n_policies', 'error', 'truncated'}"""
        base = f"{self.rd.base}/exposures/{exposure_id}/policies"

        def page(offset, size):
            r = self.http.get(f"{base}?limit={size}&offset={offset}", self.key)
            if r.status != 200:
                return r.status, [], r.text
            return 200, [tuple(P.policy_peril_texts(it)) for it in as_list(r.json())], ""

        rows, err, cut = fetch_pages(page, 1000, max_rows, WORKERS, progress)
        if not rows and err.startswith("HTTP 400"):
            rows, err, cut = fetch_pages(page, 100, max_rows, WORKERS, progress)
        counts = Counter(t for row in rows for t in row)
        return {"counts": dict(counts), "n_policies": len(rows), "error": err, "truncated": cut}

    def treaties(self, exposure_id) -> tuple:
        """-> ([{'id', 'name', 'number', 'type', 'valid'}], error). Treaties RMS marks invalid are listed but not applied."""
        items, err = self.rd.paged(f"{self.rd.base}/exposures/{exposure_id}/treaties", 100)
        out = []
        for it in items:
            if isinstance(it, dict) and re.fullmatch(r"\d+", g(it, "treatyId") or g(it, "id") or ""):
                out.append({"id": int(g(it, "treatyId") or g(it, "id")), "name": g(it, "treatyName"), "number": g(it, "treatyNumber"),
                            "type": g(it, "treatyType"), "valid": g(it, "isValid").lower() != "false"})
        return out, err

    # -- analyses
    def submit(self, portfolio_id, body: dict) -> dict:
        """Start one analysis. Never retried automatically: a retry after a timeout could start it twice."""
        url = f"https://{self.host}/riskmodeler/v2/portfolios/{portfolio_id}/process"
        r = self.http.post(url, self.key, body, headers=self.rd.rg_headers(), retries=1)
        job = ""
        if 200 <= r.status < 300:
            p = r.json()
            if isinstance(p, dict):
                job = str(p.get("id") or p.get("jobId") or p.get("workflowId") or "")
            if not job:
                loc = r.header("Location")
                job = loc.rstrip("/").split("/")[-1] if loc else ""
        return {"ok": 200 <= r.status < 300 and bool(job), "http": r.status, "job_id": job, "text": redact((r.text or "")[:500], self.key, self.grouping_key)}

    def workflow_status(self, job_id: str, cached_url: str = "") -> tuple:
        urls = [cached_url] if cached_url else [f"https://{self.host}/riskmodeler/v1/workflows/{job_id}", f"https://{self.host}/platform/v1/workflows/{job_id}",
                                                f"https://{self.host}/riskmodeler/v2/workflows/{job_id}"]
        for u in urls:
            r = self.http.get(u, self.key)
            if r.status == 200:
                p = r.json()
                st = str((p or {}).get("status") or (p or {}).get("jobStatus") or "").upper() if isinstance(p, dict) else ""
                return (st or "UNKNOWN"), u, r.text
        return "UNKNOWN", "", ""

    # -- grouping
    def _group_headers(self) -> dict:
        rg = self.grouping_rg or self.rd.resource_group_id()
        return {"x-rms-resource-group-id": rg} if rg else {}

    def submit_group(self, body: dict) -> dict:
        """POST grouping/v1/jobs. Tries the key as entered, then with 'Bearer ' (what worked for the quote desk)."""
        url = f"https://{self.host}/platform/grouping/v1/jobs"
        raw = clean_key(self.grouping_key)
        if not raw:
            return {"ok": False, "http": 0, "job_url": "", "diag": "No Grouping API key (GROUPING_API_KEY) and no Risk Data key."}
        auths = [self._gauth] if self._gauth else [raw, "Bearer " + raw]
        attempts, r, r403 = [], None, None
        for auth in auths:
            r = self.http.post(url, auth, json.dumps(body, separators=(",", ":")), headers=self._group_headers(), retries=1)
            if r.status == 403:
                r403 = r
            attempts.append(f"{'key as entered' if auth == raw else 'with Bearer prefix'}: HTTP {r.status} {redact((r.text or '')[:300], raw, self.key)!r}")
            if r.status not in (401, 403):
                self._gauth = auth
                break
        if r403 is not None and r is not None and r.status == 401:
            r = r403
        status = r.status if r is not None else 0
        loc = r.header("Location") if r is not None else ""
        job_url = _job_url(self.host, loc) if 200 <= status < 300 else ""
        diag = "\n".join(attempts)
        if status in (401, 403):
            diag += "\nRMS rejected the Grouping API key or resource group (set GROUPING_API_KEY and, if needed, GROUPING_RESOURCE_GROUP_ID)."
        return {"ok": bool(job_url), "http": status, "job_url": job_url, "diag": diag}

    def poll_group(self, job_url: str) -> dict:
        r = self.http.get(job_url, self._gauth or self.grouping_key, headers=self._group_headers())
        out = {"http": r.status, "status": "UNKNOWN", "raw": redact((r.text or "")[:1000], self.key, self.grouping_key)}
        if 200 <= r.status < 300:
            p = r.json()
            if isinstance(p, dict):
                out["status"] = str(p.get("status") or "UNKNOWN").upper()
        return out


def _job_url(host: str, loc: str) -> str:
    loc = (loc or "").strip()
    if not loc:
        return ""
    if loc.lower().startswith("http"):
        return loc
    return f"https://{host}{loc}" if loc.startswith("/") else f"https://{host}/{loc}"


def group_body(analysis_ids: list, name: str, metas: list, settings: dict) -> dict:
    """The grouping job. Currency and the region / peril set come from the analyses being grouped (their own regionCode, perilCode, engineVersion,
    event rate scheme and simulation set). If you give a grouping set ID, RMS is told to use that instead of a region / peril set."""
    cur = gobj(metas[0], "currency") if metas else {}
    c = settings["currency"]
    n = int(settings["group"]["num_simulations"])
    st = {"analysisName": name, "description": "", "simulateToPLT": True, "propagateDetailedLosses": False, "numOfSimulations": n,
          "currency": {"code": g(cur, "currencyCode") or c["code"], "scheme": g(cur, "currencyScheme") or c["scheme"],
                       "vintage": g(cur, "currencyVintage") or c["vintage"], "asOfDate": g(cur, "currencyAsOfDate") or g(cur, "asOfDate") or c["asOfDate"]}}
    gs = str(settings["group"].get("grouping_set_id") or "").strip()
    if gs.isdigit():
        st["groupingSetId"] = int(gs)
    else:
        seen, rps = set(), []
        for m in metas:
            key = (g(m, "regionCode"), g(m, "perilCode"), g(m, "engineVersion"))
            if not (key[0] and key[1]) or key in seen:
                continue
            seen.add(key)
            e = {"regionCode": key[0], "perilCode": key[1], "simulationSetId": int(to_num(g(m, "simulationSetId")) or 0), "simulationPeriods": n}
            if key[2]:
                e["engineVersion"] = key[2]
            sch = m.get("eventRateSchemeNames")
            if isinstance(sch, list) and sch and isinstance(sch[0], dict) and to_num(sch[0].get("id")) is not None:
                e["eventRateSchemeId"] = int(to_num(sch[0]["id"]))
            rps.append(e)
        st["regionPerilSimulationSet"] = rps
    return {"resourceType": "analyses", "resourceUris": [f"/platform/riskdata/v1/analyses/{i}" for i in analysis_ids], "settings": st}


# ---------------------------------------------------------------------------------------------- the run (state machine)
OK = {"FINISHED", "SUCCEEDED", "COMPLETED"}
BAD = {"FAILED", "SUBMIT_FAILED", "CANCELED", "CANCELLED", "ERROR"}
FINAL = OK | BAD | {"UNREADABLE"}
STAGES = [("submit", "Start the analyses in RMS"), ("wait_analyses", "RMS runs them"), ("find", "Find the finished analyses"),
          ("group", "Group the perils (All Perils)"), ("wait_groups", "RMS builds the groups"), ("find2", "Find the grouped analyses"), ("done", "Done")]
STAGE_KEYS = [k for k, _ in STAGES]
SUBMIT_BATCH, UNKNOWN_LIMIT, FIND_TRIES, FIND_WAIT, MAX_WAIT_SECONDS = 4, 5, 4, 10, 4 * 3600
FIND_SLACK_SECONDS = 24 * 3600                   # createDate has no time zone: look a day back rather than trust it


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_state(edm: dict, items: list, options: dict, settings: dict, treaties: list, clock: Callable = time.time) -> dict:
    """edm = {'id', 'name'}; items = plan_items(); treaties = [{'id', 'name'}] to apply. Everything in here is plain JSON."""
    opts = {"group": False, "group_by_layer": True, "poll_seconds": 8}
    opts.update(options or {})
    return {"id": uuid.uuid4().hex[:10], "created": now_iso(), "updated": now_iso(), "started_ts": clock(), "updated_ts": clock(), "status": "RUNNING",
            "stage": "submit", "edm": dict(edm), "plan": list(items), "cursor": 0, "options": opts, "settings": copy.deepcopy(settings),
            "treaties": [{"id": int(t["id"]), "name": t.get("name", "")} for t in treaties or []], "jobs": [], "groups": [], "issues": [], "notes": [],
            "waiting": "", "error": "", "log": [], "started_wait": None, "find_tries": 0, "next_find": 0.0, "driver": ""}


def progress(state: dict) -> float:
    """0..1 for a progress bar."""
    if state["status"] == "DONE":
        return 1.0
    jobs = [j for j in state["jobs"] if j["ok"]]
    stage = STAGE_KEYS.index(state["stage"]) if state["stage"] in STAGE_KEYS else 0
    if state["stage"] == "submit":
        return 0.15 * state["cursor"] / max(len(state["plan"]), 1)
    if state["stage"] == "wait_analyses":
        return 0.15 + 0.6 * sum(1 for j in jobs if j["status"] in FINAL) / max(len(jobs), 1)
    return min(0.75 + 0.25 * (stage - 2) / (len(STAGE_KEYS) - 3), 0.99)


def treaty_ids(state: dict) -> list:
    return [t["id"] for t in state["treaties"]]


class AnalysisRunner:
    def __init__(self, api: RunApi, save: Optional[Callable] = None, clock: Callable = time.time):
        self.api, self.clock = api, clock
        self.save = save or (lambda s: None)

    # ------------------------------------------------------------ driver
    def advance(self, state: dict) -> dict:
        if state["status"] != "RUNNING" or state["stage"] == "done":
            return state
        stage = state["stage"]
        try:
            getattr(self, f"_{stage}")(state)
        except Exception as exc:                                               # noqa: BLE001
            state["status"] = "FAILED"
            state["error"] = f"{dict(STAGES)[stage]}: {type(exc).__name__}: {redact(str(exc), self.api.key, self.api.grouping_key)}"
            self._log(state, f"FAILED at {stage}: {state['error']}")
        state["updated"], state["updated_ts"] = now_iso(), self.clock()
        if state["stage"] == "done" and state["status"] == "RUNNING":
            state["status"] = "DONE"
            self._log(state, "done")
        self.save(state)
        return state

    def resume(self, state: dict) -> dict:
        if state["status"] == "FAILED":
            state["status"], state["error"] = "RUNNING", ""
            self.save(state)
        return state

    def cancel(self, state: dict) -> dict:
        if state["status"] == "RUNNING":
            state["status"], state["waiting"] = "CANCELLED", ""
            self._log(state, "stopped by the user (anything already started keeps running in RMS)")
            self.save(state)
        return state

    def retry_failed(self, state: dict) -> dict:
        """Start again only the analyses RMS did not accept. Safe: an analysis RMS accepted is never started a second time."""
        bad = [j for j in state["jobs"] if not j["ok"]]
        if not bad:
            return state
        state["jobs"] = [j for j in state["jobs"] if j["ok"]]
        state["issues"] = [i for i in state["issues"] if "did not accept" not in i]
        state.update(cursor=0, stage="submit", status="RUNNING", error="", waiting="", started_wait=None)
        self._log(state, f"retrying {len(bad)} analysis(es) RMS did not accept")
        self.save(state)
        return state

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _log(state, msg):
        state["log"].append(f"{now_iso()[11:19]}  {msg}")
        del state["log"][:-120]

    @staticmethod
    def _next(state, stage):
        state["stage"], state["waiting"], state["started_wait"], state["find_tries"], state["next_find"] = stage, "", None, 0, 0.0

    def _check_timeout(self, state):
        t0 = state.get("started_wait")
        if t0 is None:
            state["started_wait"] = self.clock()
        elif self.clock() - t0 > MAX_WAIT_SECONDS:
            raise TimeoutError("RMS has not finished after 4 hours - check the jobs in RMS, then Resume")

    def _label(self, run: str) -> str:
        return RUN_TYPES[run]["short"]

    def _recent(self, state) -> list:
        """Analyses created recently, newest first (stops reading once a page is older than the run by a day)."""
        rd = self.api.rd
        thr = pd.Timestamp(state["started_ts"] - FIND_SLACK_SECONDS, unit="s")
        stop = None
        if RiskData.SORT_OK.get(rd.host):                    # only when RMS really sorts newest-first, otherwise read everything
            stop = lambda pg: bool((parse_dates(pd.Series([g(i, "createDate") for i in pg])) < thr).any())      # noqa: E731
        items, err = rd.list_analyses(max_rows=30000, stop_fn=stop)
        if err and not items:
            raise RuntimeError(f"could not read the analyses: {err[:200]}")
        return items

    # ------------------------------------------------------------ stages
    def _submit(self, state):
        have = {j["key"] for j in state["jobs"]}
        done = 0
        while state["cursor"] < len(state["plan"]) and done < SUBMIT_BATCH:
            item = state["plan"][state["cursor"]]
            state["cursor"] += 1
            key = f"{item['portfolio_id']}:{item['run']}"
            if key in have:
                continue
            body = build_body(item["run"], item["portfolio_id"], state["edm"]["name"], state["settings"], treaty_ids(state))
            res = self.api.submit(item["portfolio_id"], body)
            job = {"key": key, "portfolio_id": item["portfolio_id"], "portfolio_name": item["portfolio_name"], "run": item["run"],
                   "profile_id": body["modelProfileId"], "ok": res["ok"], "http": res["http"], "job_id": res["job_id"],
                   "error": "" if res["ok"] else res["text"][:300], "status": "STARTED" if res["ok"] else "NOT ACCEPTED", "status_url": "",
                   "checked": 0.0, "unknown": 0, "analysis_id": "", "app_id": "", "analysis_name": "", "analysis_status": "", "note": ""}
            state["jobs"].append(job)
            have.add(key)
            done += 1
            if not res["ok"]:
                state["issues"].append(f"{self._label(item['run'])} on {item['portfolio_name']}: RMS did not accept it - HTTP {res['http']}: {res['text'][:200]}")
        n_ok = sum(1 for j in state["jobs"] if j["ok"])
        state["waiting"] = f"{state['cursor']} of {len(state['plan'])} sent to RMS"
        self._log(state, f"sent {state['cursor']} of {len(state['plan'])} ({n_ok} accepted)")
        if state["cursor"] >= len(state["plan"]):
            if not n_ok:
                raise RuntimeError("RMS accepted none of the analyses. " + (state["issues"][-1] if state["issues"] else ""))
            if state["options"].get("treaties_note") is None:
                state["notes"].append(f"{len(state['treaties'])} treaty(ies) applied to every analysis" if state["treaties"] else "No treaties were applied")
                state["options"]["treaties_note"] = True
            self._next(state, "wait_analyses")

    def _wait_analyses(self, state):
        jobs = [j for j in state["jobs"] if j["ok"]]
        now, poll = self.clock(), state["options"].get("poll_seconds", 8)
        due = [j for j in jobs if j["status"] not in FINAL and now - j["checked"] >= poll]
        if due:
            with ThreadPoolExecutor(max_workers=min(6, len(due))) as pool:
                results = list(pool.map(lambda j: self.api.workflow_status(j["job_id"], j["status_url"]), due))
            for j, (st, url, _txt) in zip(due, results):
                j["checked"], j["status_url"] = now, url or j["status_url"]
                if st == "UNKNOWN":
                    j["unknown"] += 1
                    j["status"] = "UNKNOWN" if j["unknown"] < UNKNOWN_LIMIT else "UNREADABLE"
                else:
                    j["unknown"], j["status"] = 0, st
        running = [j for j in jobs if j["status"] not in FINAL]
        state["waiting"] = f"{len(jobs) - len(running)} of {len(jobs)} analyses finished" if running else ""
        if running:
            self._check_timeout(state)
            return
        for j in jobs:
            lab = f"{self._label(j['run'])} on {j['portfolio_name']}"
            if j["status"] in BAD:
                state["issues"].append(f"{lab}: the analysis ended as {j['status']}")
            elif j["status"] == "UNREADABLE":
                state["notes"].append(f"{lab}: RMS gave no readable job status, so the analysis is looked for anyway")
        self._log(state, f"{sum(1 for j in jobs if j['status'] in OK)} finished, {sum(1 for j in jobs if j['status'] in BAD)} failed")
        self._next(state, "find")

    def _find(self, state):
        if self.clock() < state.get("next_find", 0):
            return
        need = [j for j in state["jobs"] if j["ok"] and not j["analysis_id"] and j["status"] in OK | {"UNREADABLE"}]
        if need:
            items = self._recent(state)
            by_job = {}
            for it in items:
                if g(it, "jobId") and g(it, "isGroup").lower() != "true":
                    by_job.setdefault(g(it, "jobId"), []).append(it)
            used = {j["analysis_id"] for j in state["jobs"] if j["analysis_id"]}
            thr = pd.Timestamp(state["started_ts"] - 15 * 60, unit="s")
            for j in need:
                hit = sorted(by_job.get(j["job_id"], []), key=lambda i: int(to_num(g(i, "analysisId")) or 0))
                note = ""
                if not hit:                                                       # fall back to portfolio + model profile, created after the run began
                    hit = [i for i in items if g(i, "isGroup").lower() != "true" and _id(g(i, "exposureResourceId")) == _id(j["portfolio_id"])
                           and _id(gobj(i, "modelProfile").get("id")) == _id(j["profile_id"]) and g(i, "analysisId") not in used
                           and not (parse_dates(pd.Series([g(i, "createDate")])) < thr).any()]
                    hit = sorted(hit, key=lambda i: int(to_num(g(i, "analysisId")) or 0))
                    note = "matched by portfolio and model profile (the job id was not on the analysis)" if hit else ""
                if hit:
                    a = hit[-1]
                    j.update(analysis_id=g(a, "analysisId"), app_id=g(a, "appAnalysisId"), analysis_name=g(a, "analysisName"),
                             analysis_status=g(a, "analysisStatus"), note=note)
                    used.add(j["analysis_id"])
            missing = [j for j in need if not j["analysis_id"]]
            if missing and state["find_tries"] < FIND_TRIES:
                state["find_tries"] += 1
                state["next_find"] = self.clock() + FIND_WAIT
                state["waiting"] = f"{len(need) - len(missing)} of {len(need)} analyses found - looking again"
                return
            for j in missing:
                state["issues"].append(f"{self._label(j['run'])} on {j['portfolio_name']}: the job finished but no analysis with job id {j['job_id']} was found. "
                                       f"Look in the analyses list (screen 4).")
        for j in state["jobs"]:
            if j["analysis_id"] and j["analysis_status"] and j["analysis_status"].lower() != "analyzed":
                state["issues"].append(f"{self._label(j['run'])} on {j['portfolio_name']}: analysis {j['analysis_id']} has status '{j['analysis_status']}'")
        found = sum(1 for j in state["jobs"] if j["analysis_id"])
        self._log(state, f"found {found} analyses")
        self._next(state, "group" if state["options"]["group"] else "done")

    def _sets(self, state) -> dict:
        """key -> {'label', 'members': [job]} : the analyses that go into one group (per portfolio, or per layer when the options say so)."""
        by_layer = state["options"].get("group_by_layer", True)
        out = {}
        for j in state["jobs"]:
            if not (j["ok"] and j["analysis_id"]):
                continue
            label = layer_of(j["portfolio_name"]) if by_layer else j["portfolio_name"]
            key = label.lower() if by_layer else str(j["portfolio_id"])
            out.setdefault(key, {"label": label, "members": []})["members"].append(j)
        return {k: v for k, v in out.items() if len(v["members"]) >= 2}

    def _group(self, state):
        sets = self._sets(state)
        done_keys = {gr["key"] for gr in state["groups"] if gr["ok"]}
        todo = {k: v for k, v in sets.items() if k not in done_keys}
        if not sets:
            self._log(state, "nothing to group (no portfolio or layer has two or more analyses)")
            state["notes"].append("Nothing to group: no portfolio or layer has two or more analyses")
            self._next(state, "done")
            return
        for key, s in todo.items():
            ids = [m["analysis_id"] for m in s["members"]]
            with ThreadPoolExecutor(max_workers=min(6, len(ids))) as pool:
                metas = [m for m in pool.map(self.api.rd.get_meta, ids) if m]
            name = group_name(state["edm"]["name"], s["label"])
            res = self.api.submit_group(group_body(ids, name, metas, state["settings"]))
            state["groups"] = [gr for gr in state["groups"] if gr["key"] != key]
            state["groups"].append({"key": key, "label": s["label"], "name": name, "analysis_ids": ids, "ok": res["ok"], "http": res["http"], "job_url": res["job_url"],
                                    "status": "STARTED" if res["ok"] else "NOT ACCEPTED", "checked": 0.0, "group_analysis_id": "", "error": "" if res["ok"] else res["diag"][-600:]})
            if not res["ok"]:
                state["issues"].append(f"Grouping {s['label']}: RMS did not accept it - HTTP {res['http']}. {res['diag'][-300:]}")
        self._log(state, f"grouping started for {sum(1 for gr in state['groups'] if gr['ok'])} of {len(sets)} group(s)")
        self._next(state, "wait_groups" if any(gr["ok"] for gr in state["groups"]) else "done")

    def _wait_groups(self, state):
        groups = [gr for gr in state["groups"] if gr["ok"]]
        now, poll = self.clock(), state["options"].get("poll_seconds", 8)
        for gr in [x for x in groups if x["status"] not in FINAL and now - x["checked"] >= poll]:
            res = self.api.poll_group(gr["job_url"])
            gr["checked"], gr["status"] = now, res["status"]
        running = [gr for gr in groups if gr["status"] not in FINAL and gr["status"] != "UNKNOWN"] or [gr for gr in groups if gr["status"] == "UNKNOWN"]
        state["waiting"] = f"{len(groups) - len(running)} of {len(groups)} groups finished" if running else ""
        if running:
            self._check_timeout(state)
            return
        for gr in groups:
            if gr["status"] in BAD:
                state["issues"].append(f"Grouping {gr['label']} ended as {gr['status']}")
        self._next(state, "find2")

    def _find2(self, state):
        if self.clock() < state.get("next_find", 0):
            return
        need = [gr for gr in state["groups"] if gr["ok"] and not gr["group_analysis_id"] and gr["status"] in OK]
        if need:
            items = self._recent(state)
            for gr in need:
                hit = [i for i in items if g(i, "isGroup").lower() == "true" and g(i, "analysisName") == gr["name"]]
                if hit:
                    gr["group_analysis_id"] = g(max(hit, key=lambda i: int(to_num(g(i, "analysisId")) or 0)), "analysisId")
            if any(not gr["group_analysis_id"] for gr in need) and state["find_tries"] < FIND_TRIES:
                state["find_tries"] += 1
                state["next_find"] = self.clock() + FIND_WAIT
                state["waiting"] = "looking for the grouped analyses"
                return
            for gr in need:
                if not gr["group_analysis_id"]:
                    state["notes"].append(f"The group '{gr['name']}' finished but was not found in the analyses list yet - check screen 4")
        self._next(state, "done")


# ---------------------------------------------------------------------------------------------- saving a run so it survives a refresh
class RunStore:
    """One small JSON file per run in <save folder>/_runs/. Holds the plan, settings, job ids and log - never an API key."""

    def __init__(self, roots: list):
        self.dirs = [Path(r) / "_runs" for r in roots]

    def put(self, state: dict) -> None:
        data = json.dumps(state, default=str)
        for d in self.dirs:
            try:
                d.mkdir(parents=True, exist_ok=True)
                tmp = d / f".{state['id']}.tmp"
                tmp.write_text(data, encoding="utf-8")
                tmp.replace(d / f"{state['id']}.json")
            except OSError:
                continue

    def get(self, run_id: str) -> Optional[dict]:
        best = None
        for d in self.dirs:
            try:
                s = json.loads((d / f"{run_id}.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if best is None or s.get("updated_ts", 0) > best.get("updated_ts", 0):
                best = s
        return best

    def recent(self, limit: int = 15) -> list:
        found = {}
        for d in self.dirs:
            if not d.exists():
                continue
            for f in d.glob("*.json"):
                try:
                    s = json.loads(f.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if s.get("id") and s["id"] not in found:
                    found[s["id"]] = {"id": s["id"], "edm": s.get("edm", {}).get("name", ""), "status": s.get("status", ""), "stage": s.get("stage", ""),
                                      "created": s.get("created", ""), "updated": s.get("updated", ""), "updated_ts": s.get("updated_ts", 0),
                                      "analyses": len(s.get("plan", [])), "found": sum(1 for j in s.get("jobs", []) if j.get("analysis_id"))}
        return sorted(found.values(), key=lambda r: r["created"], reverse=True)[:limit]


# ---------------------------------------------------------------------------------------------- what happened, as tables
def jobs_frame(state: dict) -> pd.DataFrame:
    cols = ["Portfolio", "Run", "Model profile", "Job ID", "Job status", "Analysis ID", "App ID", "Analysis name", "Analysis status", "Note"]
    rows = [{"Portfolio": j["portfolio_name"], "Run": RUN_TYPES[j["run"]]["short"], "Model profile": j["profile_id"], "Job ID": j["job_id"], "Job status": j["status"],
             "Analysis ID": j["analysis_id"], "App ID": j["app_id"], "Analysis name": j["analysis_name"], "Analysis status": j["analysis_status"],
             "Note": j["error"] or j["note"]} for j in state["jobs"]]
    return pd.DataFrame(rows, columns=cols)


def groups_frame(state: dict) -> pd.DataFrame:
    cols = ["Layer / portfolio", "Group name", "Analyses grouped", "Status", "Group analysis ID", "Note"]
    return pd.DataFrame([{"Layer / portfolio": gr["label"], "Group name": gr["name"], "Analyses grouped": ", ".join(gr["analysis_ids"]), "Status": gr["status"],
                          "Group analysis ID": gr["group_analysis_id"], "Note": gr["error"]} for gr in state["groups"]], columns=cols)


def analysis_ids(state: dict) -> list:
    """The long analysis ids this run created (analyses first, then groups) - ready to paste into screens 6, 7 and 8."""
    return [j["analysis_id"] for j in state["jobs"] if j["analysis_id"]] + [gr["group_analysis_id"] for gr in state["groups"] if gr["group_analysis_id"]]


def report(state: dict) -> dict:
    s = state["settings"]
    summary = [("Run id", state["id"]), ("EDM", state["edm"]["name"]), ("EDM id", state["edm"]["id"]), ("Started", state["created"]), ("Last update", state["updated"]),
               ("Outcome", state["status"] + (f" - {state['error']}" if state["error"] else "")), ("Analyses planned", len(state["plan"])),
               ("Accepted by RMS", sum(1 for j in state["jobs"] if j["ok"])), ("Analyses found", sum(1 for j in state["jobs"] if j["analysis_id"])),
               ("Treaties applied", ", ".join(f"{t['id']} {t['name']}".strip() for t in state["treaties"]) or "none"),
               ("Grouping", "per layer (with its _FF and _SS portfolios)" if state["options"]["group"] and state["options"]["group_by_layer"] else
                ("per portfolio" if state["options"]["group"] else "off")), ("Output profile", s["output_profile_id"]),
               ("Currency", " ".join(str(s["currency"][k]) for k in ("code", "scheme", "asOfDate", "vintage")))]
    used = {j["run"] for j in state["jobs"]}
    settings = pd.DataFrame([{"Run": RUN_TYPES[c]["label"], "Model profile": RUN_TYPES[c]["profile_name"], "Model profile ID": s["runs"][c]["profile_id"],
                              "Event rate scheme ID": s["runs"][c]["scheme_id"], "Engine": RUN_TYPES[c]["engine"]} for c in RUN_ORDER if c in used])
    return {"Summary": pd.DataFrame(summary, columns=["Item", "Value"]), "Analyses": jobs_frame(state), "Groups": groups_frame(state),
            "Issues": pd.DataFrame({"Issue": state["issues"] + state["notes"]}), "Settings used": settings, "Log": pd.DataFrame({"Log": state["log"]})}
