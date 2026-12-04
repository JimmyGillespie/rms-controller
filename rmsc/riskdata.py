"""Platform Risk Data API (platform/riskdata/v1) + the Risk Modeler v2 ELT used for RDS events.

Everything takes an Http object, so the same code runs against the real RMS host or a test double.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional
from urllib.parse import quote

import pandas as pd

from .config import (ANALYSIS_PAGE, DEFAULT_RESOURCE_GROUP_ID, EXPOSURE_TYPE_PORTFOLIO, LOCATION_CACHE_MAX_ROWS, LOCATION_CACHE_MINUTES,
                     LOCATION_PAGE, PLT_PAGE_SIZE, SORT_CANDIDATES, WORKERS)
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


def parse_dates(s: pd.Series) -> pd.Series:
    """RMS dates -> naive timestamps. Handles a MIX of '...:57.000Z', '...:57Z' and '...:57.123456Z' in one column: without format='ISO8601'
    pandas reads the first value's format and turns every row that differs into a blank, which then sorts to the bottom."""
    try:
        return pd.to_datetime(s, format="ISO8601", errors="coerce", utc=True).dt.tz_localize(None)
    except (ValueError, TypeError):
        return pd.to_datetime(s, errors="coerce", utc=True).dt.tz_localize(None)


def sort_newest(df: pd.DataFrame) -> pd.DataFrame:
    """Most recently CREATED first (createDate), ties by the higher analysisId. Adds / refreshes a parsed 'created' column."""
    if df is None or df.empty or "createDate" not in df.columns:
        return df
    created = parse_dates(df["createDate"])
    num = pd.to_numeric(df["analysisId"], errors="coerce") if "analysisId" in df.columns else pd.Series(0, index=df.index)
    out = df.assign(created=created, _n=num).sort_values(["created", "_n"], ascending=[False, False], na_position="last", kind="mergesort")
    return out.drop(columns="_n").reset_index(drop=True)


def analyses_frame(items: list) -> pd.DataFrame:
    return sort_newest(flatten(items, ANALYSIS_PRIORITY))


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


def fetch_pages(page_fn: Callable, page_size: int, max_rows: Optional[int] = None, workers: int = WORKERS,
                progress: Optional[Callable[[int], None]] = None, stop_fn: Optional[Callable] = None) -> tuple:
    """Read a paged list quickly. page_fn(offset, size) -> (status, rows, text).

    The first page is read alone (it shows whether the call works and how big a page the server really gives). After that, `workers`
    pages are read at once. A server that silently caps the page size is detected and followed (offsets advance by the size it really
    returns), so nothing is skipped. stop_fn(page_rows) -> True ends the read early (used to fetch only what is new).
    -> (rows, error text, cut at max_rows)."""
    s0, first, t0 = page_fn(0, page_size)
    if s0 != 200:
        return [], f"HTTP {s0}: {t0[:300]}", False
    rows, n = list(first), len(first)
    if progress:
        progress(len(rows))
    if n == 0:
        return rows, "", False
    if max_rows and len(rows) >= max_rows:
        return rows[:max_rows], "", n >= page_size
    if stop_fn and stop_fn(first):
        return rows, "", False
    step = page_size
    if n < page_size:                                      # the end of the list, or a server that caps the page size?
        s1, nxt, t1 = page_fn(n, page_size)
        if s1 != 200:
            return rows, f"stopped at {len(rows):,} rows: HTTP {s1}: {t1[:200]}", False
        if not nxt:
            return rows, "", False
        step = n
        rows.extend(nxt)
        if progress:
            progress(len(rows))
        if len(nxt) < step or (stop_fn and stop_fn(nxt)):
            return (rows[:max_rows] if max_rows else rows), "", False
    offset, done, width = len(rows), False, min(2, max(1, workers))      # ramp up: 2 pages, then 4, then `workers` at a time
    pool = ThreadPoolExecutor(max_workers=max(1, workers))
    try:
        while not done and not (max_rows and len(rows) >= max_rows):
            offs = [offset + k * step for k in range(width)]
            if max_rows:
                offs = [o for o in offs if o < max_rows]
                if not offs:
                    break
            for (st_, pg, tx) in list(pool.map(lambda o: page_fn(o, step), offs)):
                if st_ != 200:
                    return (rows[:max_rows] if max_rows else rows), f"stopped at {len(rows):,} rows: HTTP {st_}: {tx[:200]}", False
                rows.extend(pg)
                if len(pg) < step or (stop_fn and stop_fn(pg)):
                    done = True
                    break
            offset += len(offs) * step
            width = min(max(1, workers), width * 2)
            if progress:
                progress(len(rows))
    finally:
        pool.shutdown(wait=False)
    cut_ = bool(max_rows) and len(rows) >= max_rows and not done
    return (rows[:max_rows] if max_rows else rows), "", cut_


DETAIL_FIELDS = ["Location Name", "Location Number", "Account ID", "Street Address", "City", "State", "County", "Postal Code", "Country",
                 "Latitude", "Longitude", "Geo Resolution Code", "Occupancy", "Building Class", "Year Built", "Stories", "TIV"]
NUMBER_AT = DETAIL_FIELDS.index("Location Number")


def _strip_prefix(txt: str) -> str:
    parts = txt.split(" - ")
    return parts[1] if len(parts) >= 2 else txt


def parse_location(lw) -> Optional[tuple]:
    """One /exposures/{id}/locations item -> (locationId, tuple in DETAIL_FIELDS order), or None."""
    if not isinstance(lw, dict):
        return None
    loc = lw.get("location") if isinstance(lw.get("location"), dict) else lw
    prop, addr = gobj(loc, "property"), gobj(loc, "address")
    lid = g(prop, "locationId")
    if not lid:
        return None
    tiv = to_num(lw.get("tiv"))
    if tiv is None:
        tiv = to_num(loc.get("tiv"))
    return lid, (g(prop, "locationName"), g(prop, "locationNumber"), g(prop, "accountId"), g(addr, "streetAddress"), g(addr, "cityName"),
                 g(addr, "admin1Code"), g(addr, "admin2Name"), g(addr, "postalCode"), g(gobj(addr, "country"), "name"),
                 to_num(addr.get("latitude")), to_num(addr.get("longitude")), g(addr, "geoResolutionCode"),
                 _strip_prefix(g(gobj(prop, "occupancyType"), "name")), _strip_prefix(g(gobj(prop, "buildingClass"), "name")),
                 g(prop, "yearBuilt"), g(prop, "stories"), tiv or 0.0)


def location_map(items: list) -> dict:
    """Raw location items -> {locationId: {field: value}} (used for small lists)."""
    out = {}
    for lw in items:
        p = parse_location(lw)
        if p and p[0] not in out:
            out[p[0]] = dict(zip(DETAIL_FIELDS, p[1]))
    return out


class LocationCache:
    """EDM location details kept between runs - reading a big EDM's locations is the slowest step of a location AAL run.
    Keyed by host + a hash of the API key + the EDM, so one key is never served another key's data. Entries expire after
    LOCATION_CACHE_MINUTES (addresses change when an EDM is geocoded); the least recently used go first once more than
    LOCATION_CACHE_MAX_ROWS locations are held."""

    def __init__(self):
        self._d: dict = {}
        self._lock = threading.Lock()

    @staticmethod
    def key(host: str, api_key: str, edm_id) -> tuple:
        return (host, hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16], str(edm_id))

    def get(self, key: tuple, now: Optional[float] = None) -> Optional[tuple]:
        """-> (details dict, age in seconds) or None."""
        now = time.time() if now is None else now
        ttl = LOCATION_CACHE_MINUTES * 60
        with self._lock:
            hit = self._d.get(key)
            if hit is None or ttl <= 0 or now - hit[0] > ttl:
                self._d.pop(key, None)
                return None
            self._d[key] = (hit[0], hit[1], now)
            return hit[1], now - hit[0]

    def put(self, key: tuple, details: dict, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        if LOCATION_CACHE_MINUTES <= 0 or len(details) > LOCATION_CACHE_MAX_ROWS:
            return
        with self._lock:
            self._d[key] = (now, details, now)
            while sum(len(v[1]) for v in self._d.values()) > LOCATION_CACHE_MAX_ROWS and len(self._d) > 1:
                oldest = min((k for k in self._d if k != key), key=lambda k: self._d[k][2])
                self._d.pop(oldest, None)

    def forget(self) -> None:
        with self._lock:
            self._d.clear()

    def size(self) -> tuple:
        with self._lock:
            return len(self._d), sum(len(v[1]) for v in self._d.values())


LOCATIONS = LocationCache()
_EDM_LISTS: dict = {}                 # (host, key hash) -> (time read, EDM items): the full EDM list, for the lookup fallback
_EDM_LISTS_LOCK = threading.Lock()


def _norm(name: str) -> str:
    return " ".join(str(name or "").replace('"', "").split()).casefold()


class RiskData:
    SORT_OK: dict = {}                       # host -> the sort RMS accepted ("" = none worked), remembered while the server runs

    def __init__(self, http: Http, host: str, key: str, resource_group_id: str = ""):
        self.http, self.host, self.key = http, host.strip(), key
        self.base = f"https://{self.host}/platform/riskdata/v1"
        self._rg: Optional[str] = (resource_group_id or "").strip() or None
        self.rg_source = "set explicitly" if self._rg else ""
        self.detail_sources: dict = {}
        self.last_sort = ""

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

    def paged(self, url: str, page_size: int = ANALYSIS_PAGE, max_rows: Optional[int] = None, progress=None, stop_fn=None,
              workers: int = WORKERS) -> tuple:
        """Every page of a list, read in parallel. A 400 on a big page size falls back to 100. -> (items, error text)."""
        sep = "&" if "?" in url else "?"

        def page(offset, size):
            r = self.http.get(f"{url}{sep}limit={size}&offset={offset}", self.key)
            return r.status, (as_list(r.json()) if r.status == 200 else []), r.text

        size = min(page_size, max_rows) if max_rows else page_size
        rows, err, _ = fetch_pages(page, size, max_rows, workers, progress, stop_fn)
        if not rows and err.startswith("HTTP 400") and size > 100:
            rows, err, _ = fetch_pages(page, 100, max_rows, workers, progress, stop_fn)
        return rows, err

    # ------------------------------------------------------------------------------------------ lists
    def list_edms(self, max_rows=None, progress=None) -> tuple:
        return self.paged(f"{self.base}/exposures", ANALYSIS_PAGE, max_rows, progress)

    def list_analyses(self, filter_text: str = "", max_rows=None, progress=None, newest_first: bool = True, stop_fn=None) -> tuple:
        """Analyses, newest first. The sort is asked of RMS (so a partial read gets the NEWEST ones); if RMS rejects every sort the list
        is read unsorted and sorted here (sort_newest). self.last_sort says which one was used. -> (items, error text)."""
        known = RiskData.SORT_OK.get(self.host)
        if not newest_first:
            cands = [None]
        elif known is None:
            cands = list(SORT_CANDIDATES) + [None]
        elif known == "":
            cands = [None]
        else:
            cands = [known, None]
        items, err = [], ""
        for srt in cands:
            parts = (["filter=" + quote(filter_text.strip(), safe="=")] if filter_text.strip() else []) + \
                    ([f"sort={quote(srt, safe='=')}"] if srt else [])
            items, err = self.paged(f"{self.base}/analyses" + ("?" + "&".join(parts) if parts else ""), ANALYSIS_PAGE, max_rows, progress, stop_fn)
            if err.startswith("HTTP 4") and not items and srt:        # RMS did not accept this sort: try the next
                continue
            if not err or items:
                RiskData.SORT_OK[self.host] = srt or ""
                self.last_sort = srt or ""
            return items, err
        return items, err

    def list_accounts(self, exposure_id: str, max_rows=None) -> tuple:
        return self.paged(f"{self.base}/exposures/{exposure_id}/accounts", 100, max_rows)

    def list_portfolios(self, exposure_id: str) -> list:
        r = self.http.get(f"{self.base}/exposures/{exposure_id}/portfolios", self.key)
        return as_list(r.json()) if r.status == 200 else []

    def list_locations(self, exposure_id: str, max_rows=None, progress=None) -> tuple:
        return self.paged(f"{self.base}/exposures/{exposure_id}/locations", LOCATION_PAGE, max_rows, progress)

    def location_details(self, exposure_id, max_rows=None, progress=None, workers: int = WORKERS, fresh: bool = False) -> tuple:
        """Every location of an EDM as {locationId: tuple in DETAIL_FIELDS order}. Each page is reduced to that compact form as it arrives.
        A COMPLETE read is kept for a few minutes (LocationCache) and reused; fresh=True ignores and replaces it.
        self.detail_sources[edm id] says where the answer came from. -> (dict, error text)."""
        ck = LocationCache.key(self.host, self.key, exposure_id)
        if not max_rows and not fresh:
            hit = LOCATIONS.get(ck)
            if hit:
                self.detail_sources[str(exposure_id)] = f"saved copy, {max(1, round(hit[1] / 60))} min old"
                return hit[0], ""
        self.detail_sources[str(exposure_id)] = "read from RMS"
        base = f"{self.base}/exposures/{exposure_id}/locations"

        def page(offset, size):
            r = self.http.get(f"{base}?limit={size}&offset={offset}", self.key)
            if r.status != 200:
                return r.status, [], r.text
            return 200, [parse_location(lw) or ("", None) for lw in as_list(r.json())], ""

        size = min(LOCATION_PAGE, max_rows) if max_rows else LOCATION_PAGE
        rows, err, _ = fetch_pages(page, size, max_rows, workers, progress)
        out = {}
        for lid, det in rows:
            if lid and lid not in out:
                out[lid] = det
        if not max_rows and not err and out:
            LOCATIONS.put(ck, out)
        return out, err

    # ------------------------------------------------------------------------------------------ one analysis
    def get_meta_ex(self, analysis_id) -> tuple:
        """-> (meta dict or None, reason). A short appAnalysisId that is not a platform id is looked up and followed."""
        aid = str(analysis_id).strip()
        r = self.http.get(f"{self.base}/analyses/{aid}", self.key)
        if r.status == 200:
            p = r.json()
            p = p[0] if isinstance(p, list) and p else p
            if isinstance(p, dict):
                return p, ""
        if r.status in (400, 404) and aid.isdigit():
            r2 = self.http.get(f"{self.base}/analyses?filter=appAnalysisId={aid}&limit=5", self.key)
            hits = [i for i in as_list(r2.json())] if r2.status == 200 else []
            hits = [i for i in hits if isinstance(i, dict) and g(i, "appAnalysisId") == aid]
            if len(hits) == 1:
                return hits[0], ""
        return None, f"HTTP {r.status}: {(r.text or 'no answer')[:120]}"

    def get_meta(self, analysis_id) -> Optional[dict]:
        return self.get_meta_ex(analysis_id)[0]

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

    def location_aal(self, analysis_id, perspective: str, limit: int = LOCATION_PAGE, max_rows: Optional[int] = None,
                     progress=None, workers: int = WORKERS) -> tuple:
        """Location-level AAL, largest first. -> (items, error)."""
        url = f"{self.base}/analyses/{analysis_id}/location-aal?perspectiveCode={perspective}&sort=aal%20DESC"

        def page(offset, size):
            r = self.http.get(f"{url}&limit={size}&offset={offset}", self.key)
            return r.status, (as_list(r.json()) if r.status == 200 else []), r.text

        rows, err, _ = fetch_pages(page, min(limit, max_rows) if max_rows else limit, max_rows, workers, progress)
        return rows, err

    def probe_perspectives(self, analysis_id, perspectives=("GU", "GR", "RL")) -> dict:
        """Which perspectives have location AAL at all (one row each). -> {perspective: rows found}."""
        out = {}
        for p in perspectives:
            r = self.http.get(f"{self.base}/analyses/{analysis_id}/location-aal?perspectiveCode={p}&limit=1&offset=0", self.key)
            out[p] = len(as_list(r.json())) if r.status == 200 else 0
        return out

    # ------------------------------------------------------------------------------------------ EDM resolve
    def edm_directory(self, fresh: bool = False) -> tuple:
        """The full EDM list, kept for a few minutes. -> (items, error)."""
        ck = (self.host, hashlib.sha256(self.key.encode("utf-8")).hexdigest()[:16])
        now = time.time()
        with _EDM_LISTS_LOCK:
            hit = _EDM_LISTS.get(ck)
        if hit and not fresh and now - hit[0] < LOCATION_CACHE_MINUTES * 60:
            return hit[1], ""
        items, err = self.list_edms()
        if items and not err:
            with _EDM_LISTS_LOCK:
                _EDM_LISTS[ck] = (now, items)
        return items, err

    def _edm_from_full_list(self, name: str, set_id: str, how: str) -> tuple:
        """Last resort: the exposure set id first (unique), then the name ignoring case and spacing; if still nothing, say which EDM names are
        closest so a naming difference is visible. -> (exposureId or '', explanation)."""
        items, err = self.edm_directory()
        if err and not items:
            return "", f"{how}; the full EDM list could not be read either ({err[:120]})"
        items = [i for i in items if isinstance(i, dict)]
        if set_id:
            hits = [i for i in items if g(i, "exposureSetId") == set_id]
            if len(hits) == 1:
                return g(hits[0], "exposureId") or g(hits[0], "id"), "found in the full EDM list by exposureSetId"
        hits = [i for i in items if _norm(g(i, "exposureName")) == _norm(name)] if name else []
        ids = {g(i, "exposureId") or g(i, "id") for i in hits}
        if len(ids) == 1:
            return ids.pop(), "found in the full EDM list by name"
        if len(ids) > 1:
            return "", f"{len(ids)} EDMs are called '{name}' (exposureIds {', '.join(sorted(ids)[:5])}); cannot tell which one this analysis used"
        close = difflib.get_close_matches(name, [g(i, "exposureName") for i in items], n=3, cutoff=0.6) if name else []
        return "", how + (f"; closest EDM names: {', '.join(close)}" if close else f"; none of the {len(items):,} EDMs is similar")

    def resolve_edm(self, meta: dict, cache: Optional[dict] = None) -> tuple:
        """The EDM exposureId behind an analysis (NOT exposureResourceId, which is the portfolio / account inside it). -> (id or '', explanation)."""
        name = g(meta, "exposureName")
        sec = g(meta, "securableUri")
        set_id = sec.split("/exposureSet/")[-1] if "/exposureSet/" in sec else ""
        ck = f"{set_id}|{name}"
        if cache is not None and ck in cache:
            return cache[ck]
        found, how = "", "no exposureName / exposureSet on the analysis"
        tries = ([(f"exposureSetId={set_id}", "exposure set")] if set_id.isdigit() else []) + ([(f'exposureName="{name}"', "name")] if name else [])
        for flt, label in tries:
            r = self.http.get(f"{self.base}/exposures?filter={quote(flt, safe='=')}&limit=100", self.key)
            if r.status == 200:
                items = [i for i in as_list(r.json()) if isinstance(i, dict)]
                hit = next((i for i in items if g(i, "exposureName").lower() == name.lower()), None)
                if hit is None and len(items) == 1:
                    hit = items[0]
                if hit:
                    found, how = g(hit, "exposureId") or g(hit, "id"), f"found by {label}"
                    break
                how = f"no EDM called '{name}' came back from the lookup by {label}"
            else:
                how = f"EDM lookup by {label} answered HTTP {r.status}"
        if not found and (set_id or name):
            found, how = self._edm_from_full_list(name, set_id, how)
        if cache is not None:
            cache[ck] = (found, how)
        return found, how

    def resolve_edm_id(self, meta: dict, cache: Optional[dict] = None) -> str:
        return self.resolve_edm(meta, cache)[0]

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
        """Large result tables (PLT / ELT): parallel pages, capped-server safe. -> (rows, error text, truncated)."""
        return fetch_pages(page_fn, page_size, max_rows, workers, progress)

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


# ---------------------------------------------------------------------------------------------- location AAL
LOCATION_FIXED = ["EDM Name", "Portfolio ID", "Location ID", "Location Name", "Location Number", "Account ID", "Street Address", "City",
                  "State", "County", "Postal Code", "Country", "Latitude", "Longitude", "Geo Resolution Code", "Occupancy", "Building Class",
                  "Year Built", "Stories", "TIV", "Currency"]
JOIN_CHOICES = {"id": "Location ID", "number": "Location Number"}


def location_aal_by_peril(rd: RiskData, requests_: list, progress: Optional[Callable[[float, str], None]] = None, max_rows: Optional[int] = None,
                          with_details: bool = True, refresh_locations: bool = False, join_on: str = "id") -> tuple:
    """One row per location, one AAL column per peril and perspective, with address / TIV from the EDM.
    requests_ = [{'analysis_id': '123', 'perspectives': ['GR', 'GU']}]. The AAL pages of every perspective and the EDM's locations are read
    AT THE SAME TIME; an EDM is read once however many analyses use it.

    join_on = 'id'     the AAL row is matched to the EDM location (and to the same location in other analyses) by RMS's Location ID;
              'number' ... by the Location Number instead. Use it when the analyses were run on a COPY of the EDM, so the Location IDs differ
                       but the numbers are the same. A Location Number is only unique inside one account, so a number that appears more than
                       once is never guessed at: those rows are kept apart (by Location ID) and counted in the log.
    -> (DataFrame, log DataFrame - one row per analysis and perspective)."""
    by_number = join_on == "number"
    join_label = JOIN_CHOICES["number" if by_number else "id"]
    out_rows, order, log, edm_cache, detail_futs, num_index = {}, [], [], {}, {}, {}
    n = len(requests_)
    pool = ThreadPoolExecutor(max_workers=4)
    live = {"i": 0, "text": "", "inner": 0.0}

    def push():                                    # MAIN thread only: the screen's progress bar must never be touched from a worker thread
        if progress:
            progress(min(0.99, (live["i"] + live["inner"]) / max(n, 1)), live["text"])

    def say(i, text, inner=0.0):
        live.update(i=i, text=text, inner=inner)
        push()

    def tick(text, inner):                         # worker threads: just record, the main thread draws it
        live.update(text=text, inner=inner)

    def wait(fut):
        while not fut.done():
            push()
            time.sleep(0.1)
        return fut.result()

    def numbers_of(edm_id, lmap):
        """{Location Number: [location ids]} for one EDM (built once)."""
        idx = num_index.get(edm_id)
        if idx is None:
            idx = {}
            for lid, det in lmap.items():
                num = det[NUMBER_AT]
                if num != "":
                    idx.setdefault(num, []).append(lid)
            num_index[edm_id] = idx
        return idx

    try:
        for idx_, rq in enumerate(requests_):
            aid_in, persps = str(rq["analysis_id"]).strip(), rq.get("perspectives") or ["GR"]
            t0 = time.time()

            def note(persp, status, rows=0, matched=0, **extra):
                log.append({"Analysis ID": aid_in, "Perspective": persp, "Status": status, "AAL rows": rows, "Matched to location": matched,
                            "Join": join_label, **extra, "Seconds": round(time.time() - t0, 1)})

            say(idx_, f"Analysis {aid_in}: reading it")
            meta, why = rd.get_meta_ex(aid_in)
            if not meta:
                for p in persps:
                    note(p, "NOT FOUND - " + why)
                continue
            aid = g(meta, "analysisId") or aid_in
            peril, engine, status = g(meta, "peril") or f"Peril {aid}", g(meta, "engineType"), g(meta, "analysisStatus")
            base = {"Analysis Name": g(meta, "analysisName"), "Peril": peril, "EDM Name": g(meta, "exposureName")}
            if g(meta, "isGroup").lower() == "true" or "group" in engine.lower():
                for p in persps:
                    note(p, "SKIPPED - grouped analysis has no location-level results; use the underlying analyses", **base)
                continue
            if status and status.lower() != "analyzed":
                for p in persps:
                    note(p, f"SKIPPED - analysisStatus = {status}", **base)
                continue
            edm_id, edm_how = rd.resolve_edm(meta, edm_cache)
            if with_details and edm_id and edm_id not in detail_futs:
                detail_futs[edm_id] = pool.submit(rd.location_details, edm_id, None, lambda k, a=aid: tick(f"Analysis {a}: {k:,} EDM locations read", 0.5),
                                                  WORKERS, refresh_locations)
            futs = {p: pool.submit(rd.location_aal, aid, p, LOCATION_PAGE, max_rows,
                                   lambda k, a=aid, q=p: tick(f"Analysis {a} {q}: {k:,} AAL rows read", 0.3)) for p in persps}
            lmap, lerr = (None, "")
            if edm_id in detail_futs:
                lmap, lerr = wait(detail_futs[edm_id])
            currency = g(gobj(meta, "currency"), "currencyCode")
            for p in persps:
                items, err = wait(futs[p])
                col = f"{peril} AAL ({p})"
                if col not in order:
                    order.append(col)
                counts = Counter(g(it, "locationNumber") for it in items) if by_number else None
                nidx = numbers_of(edm_id, lmap) if (by_number and lmap) else None
                matched = ambiguous = blank = 0
                for it in items:
                    lid, num = g(it, "locationId"), g(it, "locationNumber")
                    shared = by_number and num != "" and counts[num] == 1          # a number used once in this AAL result can identify a location
                    key = ("n", num) if shared else ("i", edm_id, lid)
                    row = out_rows.get(key)
                    if row is None:
                        row = dict.fromkeys(LOCATION_FIXED, "")
                        row.update({"EDM Name": g(meta, "exposureName"), "Portfolio ID": g(meta, "exposureResourceId"), "Location ID": lid,
                                    "Location Name": g(it, "locationName"), "Location Number": num, "Currency": currency})
                        out_rows[key] = row
                    det = None
                    if lmap:
                        if not by_number:
                            det = lmap.get(lid)
                        elif num == "":
                            blank += 1
                        elif counts[num] > 1 or len(nidx.get(num, ())) > 1:
                            ambiguous += 1
                        elif nidx.get(num):
                            det = lmap.get(nidx[num][0])
                    if det:
                        matched += 1
                        if not row.get("_matched"):
                            for k, v in zip(DETAIL_FIELDS, det):
                                if v not in ("", None):
                                    row[k] = v
                            row["_matched"] = True
                    row[col] = it.get("aal")
                if not items:
                    found = rd.probe_perspectives(aid)
                    has = [f"{k} ({v} sample row)" for k, v in found.items() if v and k != p]
                    msg = ("NO LOCATION AAL - " + (err or "0 rows") + (f". This analysis does have location AAL for: {', '.join(has)}" if has else
                                                                      ". No perspective has location AAL - the output profile did not save location-level results"))
                elif not edm_id:
                    msg = f"OK (AAL only) - EDM not found ({edm_how}); location details blank"
                elif not with_details:
                    msg = "OK (location details not requested)"
                elif lerr and not lmap:
                    msg = f"OK (AAL only) - the EDM's locations could not be read ({lerr[:120]}); location details blank"
                elif matched < len(items):
                    parts = []
                    if len(items) - matched - ambiguous - blank:
                        parts.append(f"{len(items) - matched - ambiguous - blank} AAL row(s) not found in the EDM location list")
                    if ambiguous:
                        parts.append(f"{ambiguous} row(s) have a Location Number used more than once, so they were not joined")
                    if blank:
                        parts.append(f"{blank} row(s) have no Location Number")
                    msg = "OK - " + "; ".join(parts)
                else:
                    msg = "OK"
                note(p, msg, len(items), matched, **base, EDM_ID=edm_id, **{"Ambiguous (not joined)": ambiguous,
                     "EDM locations": rd.detail_sources.get(str(edm_id), "") if with_details else "not requested"})
    finally:
        pool.shutdown(wait=False)
    df = pd.DataFrame(list(out_rows.values()))
    if not df.empty:
        df = df.drop(columns=["_matched"], errors="ignore")
        df = df[LOCATION_FIXED + [c for c in order if c in df.columns]]
    else:
        df = pd.DataFrame(columns=LOCATION_FIXED + order)
    if progress:
        progress(1.0, "Done")
    return df, pd.DataFrame(log)


def diagnose_location_aal(rd: RiskData, analysis_id: str, perspective: str = "GR", join_on: str = "id") -> list:
    """Run each step of a location AAL on a tiny sample and say which one fails. -> [{'Step', 'OK', 'Detail'}]."""
    steps = []

    def add(step, ok, detail):
        steps.append({"Step": step, "OK": bool(ok), "Detail": detail})
        return ok

    meta, why = rd.get_meta_ex(analysis_id)
    if not add("1. Read the analysis", meta, f"{g(meta, 'analysisName')} (id {g(meta, 'analysisId')}, EDM '{g(meta, 'exposureName')}')" if meta else why):
        return steps
    grouped = g(meta, "isGroup").lower() == "true" or "group" in g(meta, "engineType").lower()
    status = g(meta, "analysisStatus")
    if not add("2. Is it a finished, single analysis?", not grouped and (not status or status.lower() == "analyzed"),
               "yes" if not grouped and (not status or status.lower() == "analyzed") else
               ("grouped analyses have no location-level results" if grouped else f"analysisStatus is '{status}'")):
        return steps
    aid = g(meta, "analysisId") or str(analysis_id)
    items, err = rd.location_aal(aid, perspective, max_rows=5)
    if not add(f"3. Location AAL, perspective {perspective}", items, f"{len(items)} sample row(s); first: location {g(items[0], 'locationId')}, AAL {items[0].get('aal')}"
               if items else (err or "no rows") + f". Perspectives with data: {rd.probe_perspectives(aid)}"):
        return steps
    edm_id, how = rd.resolve_edm(meta)
    add("4. Find the EDM", edm_id, f"exposureId {edm_id} ({how})" if edm_id else how)
    if edm_id:
        det, derr = rd.location_details(edm_id, max_rows=5)
        add("5. Read the EDM's locations", det, f"{len(det)} sample location(s)" if det else (derr or "no locations returned"))
        if det:
            if join_on == "number":
                a_set, b_set, what = {g(i, "locationNumber") for i in items} - {""}, {d[NUMBER_AT] for d in det.values()} - {""}, "Location Numbers"
            else:
                a_set, b_set, what = {g(i, "locationId") for i in items}, set(det), "Location IDs"
            add(f"6. AAL rows match EDM locations (on {what})", bool(a_set & b_set), "some match" if a_set & b_set else
                f"none of the sample AAL {what} is in the first EDM locations (normal for a big EDM - run the full job to see the match rate)")
    return steps
