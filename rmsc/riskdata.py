"""Platform Risk Data API (platform/riskdata/v1) + the Risk Modeler v2 ELT used for RDS events.

Everything takes an Http object, so the same code runs against the real RMS host or a test double.
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional
from urllib.parse import quote

import pandas as pd

from .config import DEFAULT_RESOURCE_GROUP_ID, EXPOSURE_TYPE_PORTFOLIO, PLT_PAGE_SIZE
from .http import Http, Resp

ANALYSIS_PRIORITY = ["analysisId", "appAnalysisId", "analysisName", "createDate", "peril", "perilCode", "region",
                     "exposureName", "exposureResourceName", "exposureResourceId", "exposureResourceType", "engineType",
                     "engineVersion", "analysisType", "analysisStatus", "isGroup", "groupType", "analysisRegroupType",
                     "modelProfile.name", "outputProfile.name", "username", "description", "sourceRdmName"]
EDM_PRIORITY = ["exposureId", "exposureName", "serverId", "createdAt", "updatedAt", "createDate", "databaseName", "exposureSetId", "creator", "stampDate"]


# ---------------------------------------------------------------------------------------------- small helpers
def g(obj, key: str, default=""):
    """Safe dictionary read that always returns text (numbers are not reformatted)."""
    if not isinstance(obj, dict):
        return default
    v = obj.get(key)
    if v is None or isinstance(v, (dict, list)):
        return default
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def gobj(obj, key: str) -> dict:
    v = obj.get(key) if isinstance(obj, dict) else None
    return v if isinstance(v, dict) else {}


def to_num(v):
    try:
        if v in (None, ""):
            return None
        n = float(v)
        return n if n == n else None
    except (TypeError, ValueError):
        return None


def as_list(parsed) -> list:
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        for k in ("analyses", "exposures", "accounts", "items", "data", "results"):
            if isinstance(parsed.get(k), list):
                return parsed[k]
    return []


def flatten(items: list, priority: list) -> pd.DataFrame:
    """List of JSON objects -> flat table, priority columns first. Lists / objects inside cells become JSON text."""
    rows = [i for i in (items or []) if isinstance(i, dict)]
    if not rows:
        return pd.DataFrame(columns=priority[:6])
    df = pd.json_normalize(rows, sep=".")
    for c in df.columns:
        if df[c].map(lambda v: isinstance(v, (list, dict))).any():
            df[c] = df[c].map(lambda v: json.dumps(v, default=str) if isinstance(v, (list, dict)) else v)
    first = [c for c in priority if c in df.columns]
    return df[first + [c for c in df.columns if c not in first]]


def analyses_frame(items: list) -> pd.DataFrame:
    df = flatten(items, ANALYSIS_PRIORITY)
    if "createDate" in df.columns:
        df["created"] = pd.to_datetime(df["createDate"], errors="coerce", utc=True).dt.tz_localize(None)
    return df


def edms_frame(items: list) -> pd.DataFrame:
    return flatten(items, EDM_PRIORITY)


def parse_ep(text: str) -> dict:
    """/ep response -> {epType: {returnPeriod: value}}."""
    out = {}
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return out
    if not isinstance(data, list):
        return out
    for curve in data:
        if not isinstance(curve, dict):
            continue
        ep_type = g(curve, "epType")
        val = curve.get("value")
        rets = val.get("returnPeriods") if isinstance(val, dict) else None
        vals = val.get("positionValues") if isinstance(val, dict) else None
        if ep_type and isinstance(rets, list) and isinstance(vals, list):
            out[ep_type] = {int(float(rp)): vals[j] for j, rp in enumerate(rets)
                            if j < len(vals) and to_num(rp) is not None}
    return out


def parse_stats(text: str) -> dict:
    try:
        p = json.loads(text)
    except (ValueError, TypeError):
        return {}
    s = p[0] if isinstance(p, list) and p else (p if isinstance(p, dict) else None)
    if not isinstance(s, dict):
        return {}

    def first(*keys):
        for k in keys:
            n = to_num(s.get(k))
            if n is not None:
                return n
        return None

    return {"purePremium": first("purePremium", "purePremiumAmount"),
            "stdDev": first("totalStdDev", "standardDeviation"), "cv": first("cv", "coefficientOfVariation"),
            "stdDevI": first("stdDevI"), "stdDevC": first("stdDevC")}


class RiskData:
    def __init__(self, http: Http, host: str, key: str, resource_group_id: str = ""):
        self.http, self.host, self.key = http, host.strip(), key
        self.base = f"https://{self.host}/platform/riskdata/v1"
        self._rg: Optional[str] = (resource_group_id or "").strip() or None
        self.rg_source = "set explicitly" if self._rg else ""

    # ------------------------------------------------------------------------------------------ plumbing
    def resource_group_id(self) -> str:
        if self._rg is not None:
            return self._rg
        self._rg = ""
        r = self.http.get(f"https://{self.host}/platform/tenantdata/v1/entitlements/RI-RISKMODELER/resourcegroups", self.key)
        if r.status == 200:
            j = r.json()
            items = j if isinstance(j, list) else []
            if isinstance(j, dict):
                items = next((j[k] for k in ("resourceGroups", "items", "data") if isinstance(j.get(k), list)), [])
            if items and isinstance(items[0], dict):
                f = items[0]
                self._rg = str(f.get("resourceGroupId") or f.get("id") or f.get("resourcegroupId") or "")
                self.rg_source = "listed by RMS for this key"
        if not self._rg:
            self._rg, self.rg_source = DEFAULT_RESOURCE_GROUP_ID, "built-in default (RMS did not list one)"
        return self._rg

    def rg_headers(self) -> dict:
        rg = self.resource_group_id()
        return {"x-rms-resource-group-id": rg} if rg else {}

    def paged(self, url: str, page_size: int = 100, max_rows: Optional[int] = None,
              progress: Optional[Callable[[int], None]] = None) -> tuple:
        """Read every page. Offsets advance by the number of rows actually returned, so a server that caps the page
        size still works, and a repeated page (offset ignored) stops the loop. -> (items, error text)."""
        sep = "&" if "?" in url else "?"
        items, offset, size, prev_first, fell_back = [], 0, page_size, None, False
        for _ in range(5000):
            resp = self.http.get(f"{url}{sep}limit={size}&offset={offset}", self.key)
            if resp.status != 200:
                if resp.status == 400 and offset == 0 and size > 100 and not fell_back:
                    size, fell_back = 100, True
                    continue
                return items, f"HTTP {resp.status}: {resp.text[:300]}"
            page = as_list(resp.json())
            if not page:
                break
            first = json.dumps(page[0], sort_keys=True, default=str)[:400]
            if first == prev_first:
                break
            prev_first = first
            items.extend(page)
            offset += len(page)
            if progress:
                progress(len(items))
            if max_rows and len(items) >= max_rows:
                return items[:max_rows], ""
            if len(page) < min(size, 100):
                break
        return items, ""

    # ------------------------------------------------------------------------------------------ lists
    def list_edms(self, max_rows=None, progress=None) -> tuple:
        return self.paged(f"{self.base}/exposures", 100, max_rows, progress)

    def list_analyses(self, filter_text: str = "", max_rows=None, progress=None, page_size: int = 100) -> tuple:
        url = f"{self.base}/analyses"
        if filter_text.strip():
            url += "?filter=" + quote(filter_text.strip(), safe="=")
        return self.paged(url, page_size, max_rows, progress)

    def list_accounts(self, exposure_id: str, max_rows=None) -> tuple:
        return self.paged(f"{self.base}/exposures/{exposure_id}/accounts", 100, max_rows)

    def list_portfolios(self, exposure_id: str) -> list:
        r = self.http.get(f"{self.base}/exposures/{exposure_id}/portfolios", self.key)
        return as_list(r.json()) if r.status == 200 else []

    def list_locations(self, exposure_id: str, max_rows=None, progress=None) -> tuple:
        return self.paged(f"{self.base}/exposures/{exposure_id}/locations", 1000, max_rows, progress)

    # ------------------------------------------------------------------------------------------ one analysis
    def get_meta(self, analysis_id) -> Optional[dict]:
        r = self.http.get(f"{self.base}/analyses/{analysis_id}", self.key)
        if r.status != 200:
            return None
        p = r.json()
        if isinstance(p, list):
            return p[0] if p and isinstance(p[0], dict) else None
        return p if isinstance(p, dict) else None

    @staticmethod
    def exposure_resource(meta: dict) -> tuple:
        return g(meta, "exposureResourceType") or "PORTFOLIO", g(meta, "exposureResourceId")

    def ep(self, analysis_id, meta: dict, perspective: str) -> tuple:
        rtype, rid = self.exposure_resource(meta)
        r = self.http.get(f"{self.base}/analyses/{analysis_id}/ep?exposureResourceType={rtype}"
                          f"&exposureResourceId={rid}&perspectiveCode={perspective}", self.key)
        return (parse_ep(r.text), "") if r.status == 200 and r.text else ({}, f"HTTP {r.status}: {r.text[:200]}")

    def stats(self, analysis_id, meta: dict, perspective: str) -> tuple:
        rtype, rid = self.exposure_resource(meta)
        r = self.http.get(f"{self.base}/analyses/{analysis_id}/stats?perspectiveCode={perspective}"
                          f"&exposureResourceId={rid}&exposureResourceType={rtype}", self.key)
        return (parse_stats(r.text), "") if r.status == 200 and r.text else ({}, f"HTTP {r.status}: {r.text[:200]}")

    def ep_and_stats(self, analysis_id, meta: dict, perspectives: list) -> dict:
        """-> {'ep': {persp: {epType: {rp: v}}}, 'stats': {persp: {...}}, 'errors': [...]}"""
        jobs = [(p, k) for p in perspectives for k in ("ep", "stats")]

        def work(j):
            p, k = j
            return self.ep(analysis_id, meta, p) if k == "ep" else self.stats(analysis_id, meta, p)

        with ThreadPoolExecutor(max_workers=6) as pool:
            res = list(pool.map(work, jobs))
        out = {"ep": {}, "stats": {}, "errors": []}
        for (p, k), (val, err) in zip(jobs, res):
            out[k][p] = val
            if err:
                out["errors"].append(f"{k.upper()} {p}: {err}")
        return out

    def location_aal(self, analysis_id, perspective: str, limit: int = 1000, max_rows: Optional[int] = None,
                     progress=None) -> tuple:
        """Location-level AAL, largest first. -> (items, error)."""
        url = f"{self.base}/analyses/{analysis_id}/location-aal?perspectiveCode={perspective}&sort=aal%20DESC"
        if max_rows and max_rows <= limit:
            r = self.http.get(f"{url}&limit={max_rows}&offset=0", self.key)
            if r.status != 200:
                return [], f"HTTP {r.status}: {r.text[:200]}"
            return as_list(r.json())[:max_rows], ""
        return self.paged(url, limit, max_rows, progress)

    # ------------------------------------------------------------------------------------------ EDM resolve
    def resolve_edm_id(self, meta: dict, cache: Optional[dict] = None) -> str:
        """The EDM exposureId behind an analysis (NOT exposureResourceId, which is the portfolio / account inside it)."""
        name = g(meta, "exposureName")
        sec = g(meta, "securableUri")
        set_id = sec.split("/exposureSet/")[-1] if "/exposureSet/" in sec else ""
        ck = f"{set_id}|{name}"
        if cache is not None and ck in cache:
            return cache[ck]
        found = ""
        filters = ([f"exposureSetId={set_id}"] if set_id.isdigit() else []) + ([f'exposureName="{name}"'] if name else [])
        for flt in filters:
            r = self.http.get(f"{self.base}/exposures?filter={quote(flt, safe='=')}&limit=100", self.key)
            if r.status == 200:
                items = [i for i in as_list(r.json()) if isinstance(i, dict)]
                hit = next((i for i in items if g(i, "exposureName").lower() == name.lower()), None)
                if hit is None and len(items) == 1:
                    hit = items[0]
                if hit:
                    found = g(hit, "exposureId") or g(hit, "id")
                    break
        if cache is not None:
            cache[ck] = found
        return found

    # ------------------------------------------------------------------------------------------ delete
    def delete_analysis(self, analysis_id) -> Resp:
        return self.http.delete(f"{self.base}/analyses/{analysis_id}", self.key, headers=self.rg_headers())

    def get_exposure(self, exposure_id) -> Resp:
        return self.http.get(f"{self.base}/exposures/{exposure_id}", self.key)

    def delete_exposure(self, exposure_id) -> Resp:
        """Delete an EDM (as Py_DelEDM.txt). 200 / 204 = gone, 202 = delete queued."""
        return self.http.delete(f"{self.base}/exposures/{exposure_id}", self.key, headers=self.rg_headers())

    # ------------------------------------------------------------------------------------------ big result tables
    def _fetch_pages(self, page_fn, page_size: int, max_rows: int, progress=None, workers: int = 4) -> tuple:
        """Read a large paged result. page_fn(offset, size) -> (status, rows, text).
        Normally pages are read in parallel. If the first page is short, one more request checks whether the server simply caps the
        page size; if it does, pages are read one after another, advancing by the rows actually returned (so nothing is skipped).
        -> (rows, error text, truncated)."""
        status, first, text = page_fn(0, page_size)
        if status != 200:
            return [], f"HTTP {status}: {text[:300]}", False
        items = list(first)
        if progress:
            progress(len(items))
        if not first:
            return items, "", False
        n = len(first)
        offset = n
        if n < page_size:
            st2, nxt, tx2 = page_fn(offset, page_size)
            if st2 != 200 or not nxt:
                return items[:max_rows], "", len(items) > max_rows
            while True:                                        # capped server: follow it, one page at a time
                items.extend(nxt)
                offset += len(nxt)
                if progress:
                    progress(len(items))
                if len(items) >= max_rows:
                    return items[:max_rows], "", True
                st2, nxt, tx2 = page_fn(offset, page_size)
                if st2 != 200:
                    return items, f"stopped at {len(items):,} rows: HTTP {st2}: {tx2[:200]}", False
                if not nxt:
                    return items, "", False
        done = False
        while not done and len(items) < max_rows:
            offs = [offset + k * page_size for k in range(workers)]
            with ThreadPoolExecutor(max_workers=workers) as pool:
                pages = list(pool.map(lambda o: page_fn(o, page_size), offs))
            for st2, pg, tx2 in pages:
                if st2 != 200:
                    return items, f"stopped at {len(items):,} rows: HTTP {st2}: {tx2[:200]}", False
                items.extend(pg)
                if len(pg) < page_size:
                    done = True
                    break
            offset += workers * page_size
            if progress:
                progress(len(items))
        return items[:max_rows], "", len(items) > max_rows

    # ------------------------------------------------------------------------------------------ ELT
    def elt(self, analysis_id, meta: dict, perspective: str, max_rows: int = 500_000, progress=None,
            workers: int = 4, page_size: int = 1000) -> tuple:
        """Platform ELT, original column names. -> (DataFrame, note). Falls back to the Risk Modeler v2 ELT if the Platform one is refused."""
        rtype, rid = self.exposure_resource(meta)
        if not rid:
            return pd.DataFrame(), "The analysis has no exposureResourceId (is it a group?)."
        base = (f"{self.base}/analyses/{analysis_id}/elt?perspectiveCode={perspective}"
                f"&exposureResourceId={rid}&exposureResourceType={rtype}")

        def page(offset, size):
            r = self.http.get(f"{base}&limit={size}&offset={offset}", self.key)
            return r.status, (as_list(r.json()) if r.status == 200 else []), r.text

        rows, err, trunc = self._fetch_pages(page, page_size, max_rows, progress, workers)
        if not rows and err.startswith("HTTP 400") and page_size > 100:        # some tenants refuse big pages
            rows, err, trunc = self._fetch_pages(page, 100, max_rows, progress, workers)
        if not rows:
            df2, err2 = self.elt_v2(analysis_id, meta, perspective, max_rows, progress)
            if not df2.empty:
                return df2, f"read through the Risk Modeler v2 ELT because the Platform ELT failed ({err or 'no rows'})"
            return pd.DataFrame(), f"Platform ELT: {err or 'no rows returned'}" + (f"; v2 ELT: {err2}" if err2 else "")
        return pd.DataFrame(rows), err + (" (cut at the row limit)" if trunc else "")

    V2_NAMES = {"anlsid": "analysisId", "sourceid": "sourceId", "eventid": "eventId", "perspvalue": "positionValue",
                "perspcode": "perspectiveCode", "stddevi": "stdDevI", "stddevc": "stdDevC", "expvalue": "expValue"}

    def elt_v2(self, analysis_id, meta: dict, perspective: str, max_rows: int = 500_000, progress=None) -> tuple:
        """Fallback: the Risk Modeler v2 ELT (the call the RDS pull already uses). Column names are mapped to the Platform names."""
        app_id = g(meta, "appAnalysisId") or str(analysis_id)
        r = self.http.get(f"https://{self.host}/riskmodeler/v2/analyses/{app_id}", self.key)
        m = r.json() if r.status == 200 else None
        m = (m[0] if isinstance(m, list) and m else m) if m else {}
        m = m if isinstance(m, dict) else {}
        exp_id = g(m, "exposureId") or g(gobj(m, "exposure"), "id")
        if not exp_id and isinstance(m.get("exposures"), list):
            exp_id = next((g(i, "id") for i in m["exposures"] if g(i, "id")), "")
        if not exp_id:
            return pd.DataFrame(), f"no exposureId from riskmodeler/v2/analyses/{app_id} (HTTP {r.status})"
        items, offset, size = [], 0, 1000
        while len(items) < max_rows:
            url = (f"https://{self.host}/riskmodeler/v2/analyses/{app_id}/elt?limit={size}&offset={offset}"
                   f"&exposureId={exp_id}&exposureType={EXPOSURE_TYPE_PORTFOLIO}&perspective={perspective}")
            r2 = self.http.get(url, self.key)
            if r2.status != 200:
                return pd.DataFrame(items), f"HTTP {r2.status}: {r2.text[:150]}"
            payload = r2.json()
            if isinstance(payload, dict) and isinstance(payload.get("items"), list):
                payload = payload["items"]
            if not isinstance(payload, list) or not payload:
                break
            items.extend(payload)
            offset += len(payload)
            if progress:
                progress(len(items))
            if len(payload) < min(size, 100):
                break
        df = pd.DataFrame(items[:max_rows])
        return df.rename(columns=self.V2_NAMES), ""

    # ------------------------------------------------------------------------------------------ PLT (riskmodeler v2)
    def v2_exposure_id(self, app_id: str) -> tuple:
        """The exposureId the Risk Modeler v2 PLT call needs, read from the v2 analysis. -> (id, note)."""
        r = self.http.get(f"https://{self.host}/riskmodeler/v2/analyses/{app_id}", self.key)
        if r.status != 200:
            return "", f"riskmodeler/v2/analyses/{app_id} answered HTTP {r.status}"
        m = r.json()
        m = (m[0] if isinstance(m, list) and m else m)
        m = m if isinstance(m, dict) else {}
        eid = g(m, "exposureId") or g(gobj(m, "exposure"), "id")
        if not eid and isinstance(m.get("exposures"), list):
            eid = next((g(i, "id") for i in m["exposures"] if g(i, "id")), "")
        return eid, ("" if eid else "the v2 analysis has no exposureId")

    def plt(self, app_id, perspective: str = "RL", exposure_id: str = "", max_rows: int = 5_000_000, progress=None,
            workers: int = 4, page_size: int = PLT_PAGE_SIZE) -> dict:
        """The PLT for one analysis (the call in Get PLT.py: riskmodeler/v2/analyses/{id}/plt). app_id is the SHORT appAnalysisId.
        -> {'df', 'error', 'truncated', 'exposure_id', 'simulation_periods'}"""
        out = {"df": pd.DataFrame(), "error": "", "truncated": False, "exposure_id": str(exposure_id or ""), "simulation_periods": None}
        if not out["exposure_id"]:
            out["exposure_id"], note = self.v2_exposure_id(str(app_id))
            if not out["exposure_id"]:
                out["error"] = note + ". Type the exposure ID in the box (your script used 2)."
                return out
        base = (f"https://{self.host}/riskmodeler/v2/analyses/{app_id}/plt?perspective={perspective}"
                f"&exposureId={out['exposure_id']}&exposureType={EXPOSURE_TYPE_PORTFOLIO}")

        def page(offset, size):
            r = self.http.get(f"{base}&limit={size}&offset={offset}", self.key)
            if r.status != 200:
                return r.status, [], r.text
            j = r.json()
            if isinstance(j, dict) and isinstance(j.get("items"), list):
                j = j["items"]
            return 200, (j if isinstance(j, list) else []), ""

        rows, err, trunc = self._fetch_pages(page, page_size, max_rows, progress, workers)
        out["error"], out["truncated"] = err, trunc
        if rows:
            df = pd.json_normalize(rows)
            if "simulationPeriods" in df.columns:
                sp = pd.to_numeric(df["simulationPeriods"], errors="coerce").dropna()
                out["simulation_periods"] = int(sp.iloc[0]) if len(sp) else None
            out["df"] = df
        return out

    # ------------------------------------------------------------------------------------------ RDS (riskmodeler v2)
    def rds_losses(self, analysis_id, app_id: str, event_ids: list, perspective: str = "GR", limit: int = 1000) -> tuple:
        """Loss by RDS event id for one analysis. -> ({eventId: loss}, [notes])."""
        notes = []
        rds_id = app_id or analysis_id
        r = self.http.get(f"https://{self.host}/riskmodeler/v2/analyses/{rds_id}", self.key)
        meta = r.json() if r.status == 200 else None
        if isinstance(meta, list):
            meta = meta[0] if meta else None
        meta = meta if isinstance(meta, dict) else {}
        exp_id = g(meta, "exposureId") or g(gobj(meta, "exposure"), "id")
        if not exp_id and isinstance(meta.get("exposures"), list):
            exp_id = next((g(i, "id") for i in meta["exposures"] if g(i, "id")), "")
        if not exp_id:
            return {}, [f"RDS: no exposureId from riskmodeler/v2/analyses/{rds_id} (HTTP {r.status})"]
        sums = {}
        ids = [str(i) for i in event_ids]
        for k in range(0, len(ids), 25):                                  # the API takes at most 25 event IDs
            q = "&".join(f"eventIds={i}" for i in ids[k:k + 25])
            offset = 0
            while True:
                url = (f"https://{self.host}/riskmodeler/v2/analyses/{rds_id}/elt?limit={limit}&offset={offset}"
                       f"&exposureId={exp_id}&exposureType={EXPOSURE_TYPE_PORTFOLIO}&perspective={perspective}&{q}")
                r2 = self.http.get(url, self.key)
                if r2.status != 200:
                    notes.append(f"RDS ELT HTTP {r2.status}: {r2.text[:150]}")
                    break
                payload = r2.json()
                if isinstance(payload, dict) and isinstance(payload.get("items"), list):
                    payload = payload["items"]
                if not isinstance(payload, list) or not payload:
                    break
                for v in payload:
                    if isinstance(v, dict) and g(v, "eventid"):
                        sums[g(v, "eventid")] = sums.get(g(v, "eventid"), 0.0) + (to_num(v.get("perspvalue")) or 0.0)
                if len(payload) < limit:
                    break
                offset += len(payload)
        return {k: float(round(v)) for k, v in sums.items() if v > 0}, notes


# ---------------------------------------------------------------------------------------------- location join
def _strip_prefix(txt: str) -> str:
    parts = txt.split(" - ")
    return parts[1] if len(parts) >= 2 else txt


def location_map(items: list) -> dict:
    """/exposures/{id}/locations -> {locationId: detail dict}."""
    out = {}
    for lw in items:
        if not isinstance(lw, dict):
            continue
        loc = lw.get("location") if isinstance(lw.get("location"), dict) else lw
        prop, addr = gobj(loc, "property"), gobj(loc, "address")
        lid = g(prop, "locationId")
        if not lid or lid in out:
            continue
        tiv = to_num(lw.get("tiv"))
        if tiv is None:
            tiv = to_num(loc.get("tiv"))
        out[lid] = {
            "Location Name": g(prop, "locationName"), "Location Number": g(prop, "locationNumber"),
            "Account ID": g(prop, "accountId"), "Street Address": g(addr, "streetAddress"), "City": g(addr, "cityName"),
            "State": g(addr, "admin1Code"), "County": g(addr, "admin2Name"), "Postal Code": g(addr, "postalCode"),
            "Country": g(gobj(addr, "country"), "name"), "Latitude": to_num(addr.get("latitude")),
            "Longitude": to_num(addr.get("longitude")), "Geo Resolution Code": g(addr, "geoResolutionCode"),
            "Occupancy": _strip_prefix(g(gobj(prop, "occupancyType"), "name")),
            "Building Class": _strip_prefix(g(gobj(prop, "buildingClass"), "name")), "Year Built": g(prop, "yearBuilt"),
            "Stories": g(prop, "stories"), "TIV": tiv or 0.0,
        }
    return out


LOCATION_FIXED = ["EDM Name", "Portfolio ID", "Location ID", "Location Name", "Location Number", "Account ID",
                  "Street Address", "City", "State", "County", "Postal Code", "Country", "Latitude", "Longitude",
                  "Geo Resolution Code", "Occupancy", "Building Class", "Year Built", "Stories", "TIV", "Currency"]


def location_aal_by_peril(rd: RiskData, requests_: list,
                          progress: Optional[Callable[[float, str], None]] = None) -> tuple:
    """Port of modLocationAAL: one row per location, one AAL column per peril and perspective.
    requests_ = [{'analysis_id': '123', 'perspectives': ['GR', 'GU']}]. -> (output DataFrame, log DataFrame)."""
    out_rows, order, log = {}, [], []
    edm_cache, loc_cache = {}, {}
    n = len(requests_)
    for idx, rq in enumerate(requests_):
        aid, persps = str(rq["analysis_id"]).strip(), rq.get("perspectives") or ["GR"]
        if progress:
            progress(idx / max(n, 1), f"Analysis {aid} ({idx + 1} of {n})")

        def note(persp, status, rows=0, matched=0, **extra):
            log.append({"Analysis ID": aid, "Perspective": persp, "Status": status, "AAL rows": rows,
                        "Matched to location": matched, **extra})

        meta = rd.get_meta(aid)
        if not meta:
            for p in persps:
                note(p, "NOT FOUND - could not read the analysis")
            continue
        name, engine, peril = g(meta, "analysisName"), g(meta, "engineType"), g(meta, "peril") or f"Peril {aid}"
        status = g(meta, "analysisStatus")
        base = {"Analysis Name": name, "Peril": peril, "EDM Name": g(meta, "exposureName")}
        if g(meta, "isGroup").lower() == "true" or "group" in engine.lower():
            for p in persps:
                note(p, "SKIPPED - grouped analysis has no location-level results; use the underlying analyses", **base)
            continue
        if status and status.lower() != "analyzed":
            for p in persps:
                note(p, f"SKIPPED - analysisStatus = {status}", **base)
            continue
        edm_id = rd.resolve_edm_id(meta, edm_cache)
        lmap = None
        if edm_id:
            if edm_id not in loc_cache:
                items, _err = rd.list_locations(edm_id)
                loc_cache[edm_id] = location_map(items)
            lmap = loc_cache[edm_id]
        currency = g(gobj(meta, "currency"), "currencyCode")
        for p in persps:
            col = f"{peril} AAL ({p})"
            if col not in order:
                order.append(col)
            items, err = rd.location_aal(aid, p)
            matched = 0
            for it in items:
                lid = g(it, "locationId")
                key = f"{edm_id}|{lid}"
                row = out_rows.get(key)
                if row is None:
                    row = {c: "" for c in LOCATION_FIXED}
                    row.update({"EDM Name": g(meta, "exposureName"), "Portfolio ID": g(meta, "exposureResourceId"),
                                "Location ID": lid, "Location Name": g(it, "locationName"),
                                "Location Number": g(it, "locationNumber"), "Currency": currency})
                    out_rows[key] = row
                det = lmap.get(lid) if lmap else None
                if det and not row.get("_matched"):
                    for k, v in det.items():
                        if v not in ("", None):
                            row[k] = v
                    row["_matched"] = True
                if det:
                    matched += 1
                row[col] = it.get("aal")
            if not items:
                msg = "NO LOCATION AAL - " + (err or "0 rows") + \
                    ". Check the output profile saved location-level stats for this perspective."
            elif not edm_id:
                msg = f"OK (AAL only) - could not resolve the EDM '{base['EDM Name']}', location details blank"
            elif matched < len(items):
                msg = f"OK - {len(items) - matched} AAL row(s) not found in the EDM location list"
            else:
                msg = "OK"
            note(p, msg, len(items), matched, **base, EDM_ID=edm_id)
    df = pd.DataFrame(list(out_rows.values()))
    if not df.empty:
        df = df.drop(columns=["_matched"], errors="ignore")
        df = df[LOCATION_FIXED + [c for c in order if c in df.columns]]
    else:
        df = pd.DataFrame(columns=LOCATION_FIXED + order)
    if progress:
        progress(1.0, "Done")
    return df, pd.DataFrame(log)
