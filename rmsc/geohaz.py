"""Add hazard data to the locations of an EDM in RMS (RMS's own hazard job), and read an EDM's locations as a table.

What RMS offers (developer.rms.com, Geohaz API): a *geohaz job* runs on a portfolio and writes geocode and hazard values onto the locations of that
portfolio inside the EDM. A job is a list of layers; every layer is named by (name, engineType, version) and has two required options:
    hazard   {"name": "earthquake", "type": "hazard",  "engineType": "RL", "version": "24.0", "layerOptions": {"skipPrevHazard": false, "overrideUserDef": false}}
    geocode  {"name": "geocode",    "type": "geocode", "engineType": "RL", "version": "25.0", "layerOptions": {"skipPrevGeocoded": true, ...}}
The call is  POST riskmodeler/v2/portfolios/{id}/geohaz?datasource={EDM name}  (the v1 path your import code uses is tried if v2 answers 404 / 405 / 410).
It answers 202 with a job; the job is polled until it finishes.

This module:  the layer catalog, the request bodies, a run (one job per portfolio, one at a time, saved after every step so a page refresh never
repeats or loses anything), and edm_locations_frame() which turns an EDM's locations into a table for the Location Intelligence lookups.
No Streamlit in here, and no API key is ever stored in a run's state.
"""
from __future__ import annotations

import copy
import json
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

import pandas as pd

from .config import redact
from .riskdata import g

# ---------------------------------------------------------------------------------------------- the layers
GEOCODE_VERSIONS = ["18.0", "18.1", "21.0", "22.0", "23.0", "24.0", "25.0"]
_RL = ["18.0", "18.1", "21.0", "22.0", "23.0", "24.0", "25.0"]


def _layer(key, label, group, name, engine, versions, default, note):
    return {"key": key, "label": label, "group": group, "name": name, "engine": engine, "versions": versions, "default_version": default, "note": note}


# Standard hazard layers, from the "Hazard Layers" page of the RMS developer portal. The default version is the one that goes with the model versions
# in your AnalysisSettings.xlsx (RL24 detailed loss models, HDv1.2 flood, HDv2.0 wildfire).
LAYERS = {l["key"]: l for l in [
    _layer("earthquake", "Earthquake (detailed loss model)", "Earthquake", "earthquake", "RL", _RL, "24.0", "Needed before earthquake analyses on the detailed (RL) model."),
    _layer("windstorm", "Windstorm / hurricane (detailed loss model)", "Windstorm", "windstorm", "RL", _RL, "24.0", "Needed before hurricane analyses on the detailed (RL) model."),
    _layer("hd_earthquake", "Earthquake (HD model)", "Earthquake", "hd_earthquake", "HD", ["2.0", "3.0"], "3.0", "For earthquake analyses on the HD model."),
    _layer("fl_hazard", "Flood (HD model)", "Flood", "fl_hazard", "HD", ["1.0", "1.1", "1.2", "1.3"], "1.2", "The default flood hazard layer. Version = the HD flood model version."),
    _layer("surge", "Surge / flood elevation (HD model)", "Flood", "surge", "HD", ["18.1", "21.0"], "21.0", "Surge and flood elevation for the HD flood model."),
    _layer("wf_model_hazard", "Wildfire (HD model)", "Wildfire", "wf_model_hazard", "HD", ["1.0", "2.0"], "2.0", "Wildfire hazard for the HD wildfire model."),
]}
QUICK_PICKS = {"The layers your analyses use": ["earthquake", "windstorm", "fl_hazard", "surge", "wf_model_hazard"],
               "Detailed loss models (earthquake + windstorm)": ["earthquake", "windstorm"],
               "HD models (flood, surge, wildfire)": ["fl_hazard", "surge", "wf_model_hazard"]}
_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_VERSION = re.compile(r"^\d+(\.\d+)?$")


def custom_layer(name: str, engine: str, version: str) -> dict:
    """A layer that is not in the catalog (for example one your licence adds). Raises ValueError with a plain message."""
    name, engine, version = (name or "").strip().lower(), (engine or "").strip().upper(), (version or "").strip()
    if not _NAME.match(name):
        raise ValueError("The layer name must be lower-case letters, numbers and underscores, for example cs_risk_score.")
    if engine not in ("RL", "HD"):
        raise ValueError("The engine type must be RL (detailed loss model) or HD.")
    if not _VERSION.match(version):
        raise ValueError("The version must be a number such as 24.0 or 1.2.")
    return {"name": name, "engine": engine, "version": version}


def selection_from_keys(keys: list, versions: Optional[dict] = None) -> list:
    """Catalog keys (and optionally a version for each) -> [{'name', 'engine', 'version'}] in the order given."""
    out = []
    for k in keys:
        if k not in LAYERS:
            raise ValueError(f"'{k}' is not a layer in the list.")
        l = LAYERS[k]
        v = (versions or {}).get(k) or l["default_version"]
        if v not in l["versions"]:
            raise ValueError(f"{l['label']} has no version {v}. Choose one of: {', '.join(l['versions'])}.")
        out.append({"name": l["name"], "engine": l["engine"], "version": v})
    return out


# ---------------------------------------------------------------------------------------------- request bodies
def hazard_body(name: str, engine: str, version: str, skip_prev: bool = False, override_user_def: bool = False) -> dict:
    return {"name": name, "type": "hazard", "engineType": engine, "version": version,
            "layerOptions": {"skipPrevHazard": bool(skip_prev), "overrideUserDef": bool(override_user_def)}}


def geocode_body(engine: str = "RL", version: str = "25.0", skip_prev: bool = True) -> dict:
    return {"name": "geocode", "type": "geocode", "engineType": engine, "version": version,
            "layerOptions": {"skipPrevGeocoded": bool(skip_prev), "aggregateTriggerEnabled": False, "geoLicenseType": "0"}}


def build_layers(selection: list, *, geocode: bool = False, geocode_version: str = "25.0", skip_prev_geocoded: bool = True,
                 skip_prev_hazard: bool = False, override_user_def: bool = False) -> list:
    """The body of one geohaz job: geocode first (one per engine type among the layers, RL before HD, only when asked for), then the hazard layers in
    the order given. Raises ValueError with a plain message if the choice cannot be sent."""
    if not selection:
        raise ValueError("Choose at least one hazard layer.")
    seen = set()
    for s in selection:
        key = (s["name"], s["engine"])
        if s["engine"] not in ("RL", "HD") or not _VERSION.match(str(s["version"])) or not _NAME.match(s["name"]):
            raise ValueError(f"The layer {s['name']} {s['engine']} {s['version']} is not valid.")
        if key in seen:
            raise ValueError(f"The layer {s['name']} ({s['engine']}) is in the list twice.")
        seen.add(key)
    if geocode and not _VERSION.match(str(geocode_version)):
        raise ValueError("The geocode version must be a number such as 25.0.")
    engines = [e for e in ("RL", "HD") if any(s["engine"] == e for s in selection)]
    out = [geocode_body(e, geocode_version, skip_prev_geocoded) for e in engines] if geocode else []
    return out + [hazard_body(s["name"], s["engine"], s["version"], skip_prev_hazard, override_user_def) for s in selection]


def describe_layers(layers: list) -> str:
    """'geocode RL 25.0, earthquake RL 24.0, fl_hazard HD 1.2'"""
    return ", ".join(f"{l['name']} {l['engineType']} {l['version']}" for l in layers)


# ---------------------------------------------------------------------------------------------- RMS calls
def make_ports(items: list) -> list:
    out = []
    for it in items or []:
        if isinstance(it, dict):
            pid, name = g(it, "portfolioId") or g(it, "id"), g(it, "portfolioName") or g(it, "name")
            if pid:
                out.append({"id": pid, "name": name})
    return sorted(out, key=lambda p: p["name"].lower())


def _job_message(text: str) -> str:
    """The reason in a failed job's reply, if it has one."""
    try:
        p = json.loads(text)
    except (ValueError, TypeError):
        return (text or "")[:200]
    if isinstance(p, dict):
        for k in ("errorMessage", "message", "error", "detail"):
            if isinstance(p.get(k), str) and p[k].strip():
                return p[k].strip()[:300]
        errs = p.get("errors")
        if isinstance(errs, list) and errs:
            return "; ".join(str(e.get("message", e)) if isinstance(e, dict) else str(e) for e in errs[:3])[:300]
        for t in p.get("tasks") or []:
            if isinstance(t, dict) and isinstance(t.get("errorMessage"), str) and t["errorMessage"].strip():
                return t["errorMessage"].strip()[:300]
    return ""


def _status_of(p) -> str:
    """The job status in a reply: status, jobStatus, or job.status. '' if there is none."""
    if not isinstance(p, dict):
        return ""
    for k in ("status", "jobStatus"):
        if p.get(k):
            return str(p[k]).strip().upper()
    job = p.get("job")
    return str(job["status"]).strip().upper() if isinstance(job, dict) and job.get("status") else ""


class GeohazApi:
    """Every RMS call the hazard run makes. Takes a RiskData (host, key, http, resource group)."""
    PATHS = ["riskmodeler/v2", "riskmodeler/v1"]

    def __init__(self, rd):
        self.rd, self.http, self.host, self.key = rd, rd.http, rd.host, rd.key
        self.path = ""                                   # the path that worked first time, kept for the rest of the run

    def portfolios(self, exposure_id) -> tuple:
        items, err = self.rd.paged(f"{self.rd.base}/exposures/{exposure_id}/portfolios", 100)
        return make_ports(items), err

    def submit(self, edm_name: str, portfolio_id, layers: list) -> dict:
        """Start one geohaz job. Never retried automatically (a retry after a timeout could start it twice); the next path is tried only when the
        first one does not exist (404 / 405 / 410). -> {ok, http, job_id, text, path}"""
        res = {"ok": False, "http": 0, "job_id": "", "text": "", "path": ""}
        for p in ([self.path] if self.path else self.PATHS):
            url = f"https://{self.host}/{p}/portfolios/{portfolio_id}/geohaz?datasource={quote(edm_name, safe='')}"
            r = self.http.post(url, self.key, layers, headers=self.rd.rg_headers(), retries=1)
            res.update(http=r.status, text=redact((r.text or "")[:500], self.key), path=p)
            if r.status in (404, 405, 410) and not self.path:
                continue
            if 200 <= r.status < 300:
                j = r.json()
                job = (str(j.get("id") or j.get("jobId") or j.get("workflowId") or "") if isinstance(j, dict) else "")
                if not job and r.header("Location"):
                    job = r.header("Location").rstrip("/").split("/")[-1]
                res.update(ok=bool(job), job_id=job)
                if job:
                    self.path = p
            break
        return res

    def status(self, job_id: str, cached_url: str = "") -> tuple:
        """-> (status, url that answered, reply text). 'UNKNOWN' when no status could be read."""
        urls = [cached_url] if cached_url else [f"https://{self.host}/platform/geohaz/v1/jobs/{job_id}", f"https://{self.host}/riskmodeler/v1/workflows/{job_id}",
                                                f"https://{self.host}/platform/v1/workflows/{job_id}", f"https://{self.host}/riskmodeler/v2/workflows/{job_id}"]
        for u in urls:
            r = self.http.get(u, self.key)
            if r.status == 200:
                return (_status_of(r.json()) or "UNKNOWN"), u, redact(r.text, self.key)
        return "UNKNOWN", "", ""


# ---------------------------------------------------------------------------------------------- the run
OK = {"FINISHED", "SUCCEEDED", "COMPLETED"}
BAD = {"FAILED", "SUBMIT_FAILED", "CANCELED", "CANCELLED", "ERROR"}
FINAL = OK | BAD | {"UNREADABLE"}
UNKNOWN_LIMIT, MAX_WAIT_SECONDS = 5, 4 * 3600


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_state(edm: dict, ports: list, layers: list, options: Optional[dict] = None, clock: Callable = time.time) -> dict:
    """edm = {'id', 'name'}; ports = [{'id', 'name'}]; layers = build_layers(...). Everything in here is plain JSON."""
    opts = {"poll_seconds": 8}
    opts.update(options or {})
    plan = [{"portfolio_id": str(p["id"]), "portfolio_name": p["name"]} for p in ports]
    return {"id": uuid.uuid4().hex[:10], "kind": "geohaz", "created": now_iso(), "updated": now_iso(), "updated_ts": clock(), "status": "RUNNING", "stage": "run",
            "edm": dict(edm), "plan": plan, "queue": list(range(len(plan))), "layers": copy.deepcopy(layers), "options": opts, "jobs": [], "issues": [], "notes": [],
            "waiting": "", "error": "", "log": [], "started_wait": None}


def progress(state: dict) -> float:
    if state["status"] == "DONE":
        return 1.0
    done = sum(1 for j in state["jobs"] if (j["ok"] and j["status"] in FINAL) or not j["ok"])
    return min(done / max(len(state["plan"]), 1), 0.99)


class GeohazRunner:
    """advance() does ONE step (start the next portfolio, or look at the running job) and returns at once; it never sleeps. Jobs run one after
    another - never two at the same time on one EDM."""

    def __init__(self, api: GeohazApi, save: Optional[Callable] = None, clock: Callable = time.time):
        self.api, self.clock = api, clock
        self.save = save or (lambda s: None)

    def advance(self, s: dict) -> dict:
        if s["status"] != "RUNNING":
            return s
        try:
            self._step(s)
        except Exception as exc:                                               # noqa: BLE001
            s["status"], s["error"] = "FAILED", redact(f"{type(exc).__name__}: {exc}", self.api.key)
            self._log(s, "FAILED: " + s["error"])
        s["updated"], s["updated_ts"] = now_iso(), self.clock()
        if s["stage"] == "done" and s["status"] == "RUNNING":
            s["status"], s["waiting"] = "DONE", ""
            self._log(s, "done")
        self.save(s)
        return s

    def resume(self, s: dict) -> dict:
        if s["status"] == "FAILED":
            s["status"], s["error"] = "RUNNING", ""
            self.save(s)
        return s

    def cancel(self, s: dict) -> dict:
        if s["status"] == "RUNNING":
            s["status"], s["waiting"] = "CANCELLED", ""
            self._log(s, "stopped by the user (a job RMS had already started keeps running there)")
            self.save(s)
        return s

    def retry_failed(self, s: dict) -> dict:
        """Run again only the portfolios whose job RMS refused or that failed. A job RMS accepted and finished is never started twice."""
        bad = [j for j in s["jobs"] if not j["ok"] or j["status"] in BAD]
        if not bad:
            return s
        names = {j["portfolio_name"] for j in bad}
        s["jobs"] = [j for j in s["jobs"] if j not in bad]
        s["issues"] = [i for i in s["issues"] if not any(i.startswith(n + ":") for n in names)]
        s["queue"] = sorted(set(s["queue"]) | {j["index"] for j in bad})
        s.update(status="RUNNING", stage="run", error="", waiting="", started_wait=None)
        self._log(s, f"running {len(bad)} portfolio(s) again")
        self.save(s)
        return s

    @staticmethod
    def _log(s, msg):
        s["log"].append(f"{now_iso()[11:19]}  {msg}")
        del s["log"][:-120]

    def _step(self, s):
        active = next((j for j in s["jobs"] if j["ok"] and j["status"] not in FINAL), None)
        if active:
            return self._poll(s, active)
        if s["queue"]:
            return self._submit(s)
        if not any(j["ok"] for j in s["jobs"]):
            raise RuntimeError("RMS accepted none of the hazard jobs. " + (s["issues"][-1] if s["issues"] else ""))
        s["stage"] = "done"

    def _submit(self, s):
        idx = s["queue"].pop(0)
        item = s["plan"][idx]
        res = self.api.submit(s["edm"]["name"], item["portfolio_id"], s["layers"])
        job = {"index": idx, "portfolio_id": item["portfolio_id"], "portfolio_name": item["portfolio_name"], "ok": res["ok"], "http": res["http"], "job_id": res["job_id"],
               "status": "STARTED" if res["ok"] else "NOT ACCEPTED", "status_url": "", "checked": 0.0, "unknown": 0, "note": "" if res["ok"] else res["text"][:300]}
        s["jobs"].append(job)
        s["started_wait"] = None
        if res["ok"]:
            s["waiting"] = f"{item['portfolio_name']}: job {res['job_id']} started"
            self._log(s, f"started {item['portfolio_name']} (job {res['job_id']})")
        else:
            s["issues"].append(f"{item['portfolio_name']}: RMS did not accept it - HTTP {res['http']}: {res['text'][:200]}")
            self._log(s, f"{item['portfolio_name']} was not accepted (HTTP {res['http']})")

    def _poll(self, s, job):
        now = self.clock()
        if job["checked"] and now - job["checked"] < s["options"].get("poll_seconds", 8):
            return
        st, url, text = self.api.status(job["job_id"], job["status_url"])
        job["checked"], job["status_url"] = now, url or job["status_url"]
        if st == "UNKNOWN":
            job["unknown"] += 1
            job["status"] = "UNKNOWN" if job["unknown"] < UNKNOWN_LIMIT else "UNREADABLE"
        else:
            job["unknown"], job["status"] = 0, st
        done = sum(1 for j in s["jobs"] if j["ok"] and j["status"] in FINAL)
        s["waiting"] = f"{job['portfolio_name']}: {job['status'].lower()} ({done} of {len(s['plan'])} portfolios done)"
        if job["status"] not in FINAL:
            if s["started_wait"] is None:
                s["started_wait"] = now
            elif now - s["started_wait"] > MAX_WAIT_SECONDS:
                raise TimeoutError("RMS has not finished after 4 hours - check the job in RMS, then Resume")
            return
        s["started_wait"] = None
        if job["status"] in BAD:
            job["note"] = _job_message(text)
            s["issues"].append(f"{job['portfolio_name']}: the hazard job ended as {job['status']}" + (f" - {job['note']}" if job["note"] else ""))
        elif job["status"] == "UNREADABLE":
            s["notes"].append(f"{job['portfolio_name']}: RMS gave no readable job status, so it could not be confirmed finished - check the job in RMS")
        self._log(s, f"{job['portfolio_name']}: {job['status']}")


# ---------------------------------------------------------------------------------------------- keeping a run so it survives a refresh
class HazStore:
    """One small JSON file per hazard run in <save folder>/_hazard_runs/. Holds the plan, layers, job ids and log - never an API key."""

    def __init__(self, roots: list):
        self.dirs = [Path(r) / "_hazard_runs" for r in roots]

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
                    found[s["id"]] = {"id": s["id"], "edm": s.get("edm", {}).get("name", ""), "status": s.get("status", ""), "created": s.get("created", ""),
                                      "updated_ts": s.get("updated_ts", 0), "portfolios": len(s.get("plan", [])),
                                      "done": sum(1 for j in s.get("jobs", []) if j.get("ok") and j.get("status") in FINAL)}
        return sorted(found.values(), key=lambda r: r["created"], reverse=True)[:limit]


# ---------------------------------------------------------------------------------------------- what happened, as tables
def jobs_frame(s: dict) -> pd.DataFrame:
    cols = ["Portfolio", "Job ID", "Status", "Note"]
    return pd.DataFrame([{"Portfolio": j["portfolio_name"], "Job ID": j["job_id"], "Status": j["status"], "Note": j["note"]} for j in s["jobs"]], columns=cols)


def report(s: dict) -> dict:
    ok = [j for j in s["jobs"] if j["ok"] and j["status"] in OK]
    layers = pd.DataFrame([{"Layer": l["name"], "Type": l["type"], "Engine": l["engineType"], "Version": l["version"],
                            "Options": ", ".join(f"{k}={v}" for k, v in l["layerOptions"].items())} for l in s["layers"]])
    summary = [("Run id", s["id"]), ("EDM", s["edm"]["name"]), ("EDM id", s["edm"]["id"]), ("Started", s["created"]), ("Last update", s["updated"]),
               ("Outcome", s["status"] + (f" - {s['error']}" if s["error"] else "")), ("Portfolios planned", len(s["plan"])), ("Hazard jobs finished", len(ok)),
               ("Layers", describe_layers(s["layers"]))]
    return {"Summary": pd.DataFrame(summary, columns=["Item", "Value"]), "Jobs": jobs_frame(s), "Layers": layers,
            "Issues": pd.DataFrame({"Issue": s["issues"] + s["notes"]}), "Log": pd.DataFrame({"Log": s["log"]})}


# ---------------------------------------------------------------------------------------------- an EDM's locations as a table
DETAIL_FIELDS = ["Location Name", "Location Number", "Account ID", "Street Address", "City", "State", "County", "Postal Code", "Country",      # must match
                 "Latitude", "Longitude", "Geo Resolution Code", "Occupancy", "Building Class", "Year Built", "Stories", "TIV"]                  # riskdata.DETAIL_FIELDS


def edm_locations_frame(details: dict) -> pd.DataFrame:
    """RiskData.location_details() -> {locationId: tuple in DETAIL_FIELDS order}  ->  one row per location, Location ID first, in id order."""
    rows = [(lid, *det) for lid, det in details.items() if det is not None and len(det) == len(DETAIL_FIELDS)]
    df = pd.DataFrame(rows, columns=["Location ID"] + DETAIL_FIELDS)
    if df.empty:
        return df
    key = pd.to_numeric(df["Location ID"], errors="coerce")
    return df.assign(_k=key).sort_values("_k", kind="mergesort", na_position="last").drop(columns="_k").reset_index(drop=True)


LI_COLUMNS = {"lat": "Latitude", "lon": "Longitude", "state": "State", "street": "Street Address", "city": "City", "postal": "Postal Code",
              "year_built": "Year Built", "stories": "Stories"}


def li_columns(df: pd.DataFrame) -> dict:
    """The column mapping for li.run_hazards() on an EDM locations table (only columns that exist). Country is not mapped: the EDM holds the country
    NAME, and the US layers default to US."""
    return {k: v for k, v in LI_COLUMNS.items() if v in df.columns}


def locations_summary(df: pd.DataFrame) -> dict:
    """Counts for the screen: how many locations, how many have coordinates (the Location Intelligence lookups need them), and the states."""
    if df is None or df.empty:
        return {"locations": 0, "with_coordinates": 0, "without_coordinates": 0, "states": 0}
    lat, lon = pd.to_numeric(df["Latitude"], errors="coerce"), pd.to_numeric(df["Longitude"], errors="coerce")
    has = lat.notna() & lon.notna() & ((lat != 0) | (lon != 0))
    states = df["State"].astype(str).str.strip()
    return {"locations": int(len(df)), "with_coordinates": int(has.sum()), "without_coordinates": int((~has).sum()), "states": int(states[states != ""].nunique())}
