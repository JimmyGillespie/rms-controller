"""Location Intelligence (li/*): geocode, reverse geocode and the hazard lookups.

Request shapes are ported from the working VBA / existing quote-desk app:
  li/geocode/latest, li/na_eq_hazard/latest, li/us_mmi/latest, li/us_fl_depth/latest, li/us_fema_firm/latest,
  li/us_fl_risk_score/latest and li/us_esdb_building_attributes/10.0.
"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

import pandas as pd

from .config import (COARSE_RESOLUTION_FROM, RESOLUTION_LABELS, STATE_CODE_TO_NAME, STATE_NAME_TO_CODE)
from .http import Http

MMI_DESC = {1: "Not Felt", 2: "Weak", 3: "Weak", 4: "Light", 5: "Moderate", 6: "Strong", 7: "Very Strong",
            8: "Severe", 9: "Violent", 10: "Extreme", 11: "Extreme", 12: "Extreme"}


def to_num(v):
    try:
        if v in (None, ""):
            return None
        n = float(str(v).replace(",", ""))
        return n if n == n else None
    except (TypeError, ValueError):
        return None


def resolve_state(s):
    """-> (code, name). Accepts a 2-letter code or a full state name."""
    s = str(s or "").strip()
    if not s:
        return "", ""
    u = s.upper()
    if u in STATE_CODE_TO_NAME:
        return u, STATE_CODE_TO_NAME[u]
    if u in STATE_NAME_TO_CODE:
        code = STATE_NAME_TO_CODE[u]
        return code, STATE_CODE_TO_NAME[code]
    if len(s) == 2:
        return u, ""
    return "", s


def _err(resp) -> str:
    j = resp.json()
    msg = ""
    if isinstance(j, dict):
        errs = j.get("errors")
        if isinstance(errs, list) and errs and isinstance(errs[0], dict):
            msg = "; ".join(f"{e.get('code', '')} {e.get('message', '')}".strip() for e in errs[:2])
        msg = msg or str(j.get("message") or "")
    return f"HTTP {resp.status}: {(msg or resp.text or '')[:200]}".strip()


def _li_url(host: str, path: str) -> str:
    return f"https://{host}/li/{path}"


# ---------------------------------------------------------------------------------------------- geocode
GEO_EMPTY = {"geo_status": "", "latitude": None, "longitude": None, "resolution_code": None, "resolution_type": "",
             "match_street": "", "match_city": "", "match_state": "", "match_county": "", "match_postal": "",
             "match_country": "", "cresta_zone1": ""}


def geocode_one(http: Http, host: str, key: str, *, street="", city="", county="", state="", postal="",
                country="US", lat=None, lon=None, reverse=False, version="latest") -> dict:
    """One geocode (or reverse geocode) call -> flat dict. Never raises."""
    country = (str(country or "US").strip().upper() or "US")
    body = {"countryScheme": "ISO2A", "countryCode": country}
    if reverse:
        body["latitude"], body["longitude"] = lat, lon
    else:
        if street:
            body["streetAddress"] = str(street)
        if city:
            body["cityName"] = str(city)
        if county:
            body["admin2Name"] = str(county)
        if country == "US":
            code, name = resolve_state(state)
            if code:
                body["admin1Code"] = code
            if name:
                body["admin1Name"] = name
        elif state:
            body["admin1Name"] = str(state)
        if postal:
            body["postalCode"] = str(postal)
    resp = http.post(_li_url(host, f"geocode/{version}"), key, body)
    out = dict(GEO_EMPTY)
    if resp.status != 200:
        out["geo_status"] = "ERROR " + _err(resp)
        return out
    j = resp.json()
    if not isinstance(j, dict):
        out["geo_status"] = "ERROR invalid JSON response"
        return out
    lat_v, lon_v = j.get("latitude"), j.get("longitude")
    code = j.get("rmsGeoModelResolutionCode")
    out.update({
        "latitude": lat_v, "longitude": lon_v, "resolution_code": code,
        "resolution_type": RESOLUTION_LABELS.get(code, "Unrecognized code") if code is not None else "",
        "match_street": j.get("streetAddress", ""), "match_city": j.get("cityName", ""),
        "match_state": j.get("admin1Code") or j.get("admin1Name", ""), "match_county": j.get("admin2Name", ""),
        "match_postal": j.get("postalCode", ""), "match_country": j.get("countryName") or j.get("countryCode", ""),
        "cresta_zone1": j.get("zone1Code", "") or "",
    })
    if reverse:                                        # the answer is the address; the point is the one that was asked about
        out["latitude"], out["longitude"] = (lat_v if lat_v is not None else lat), (lon_v if lon_v is not None else lon)
        found = any(j.get(k) for k in ("streetAddress", "cityName", "admin1Name", "admin1Code", "postalCode", "admin2Name"))
        out["geo_status"] = "OK" if found else "NO ADDRESS FOUND"
    else:
        out["geo_status"] = "OK" if (lat_v is not None and lon_v is not None) else "NO COORDINATES"
    return out


def geocode_frame(http: Http, host: str, key: str, df: pd.DataFrame, cols: dict, *, reverse=False, country="US",
                  workers: int = 6, progress: Optional[Callable[[int, int], None]] = None) -> pd.DataFrame:
    """Geocode every row of df. cols maps street/city/county/state/postal/country/lat/lon -> column name ('' = absent)."""
    def val(row, k):
        c = cols.get(k) or ""
        return "" if not c or c not in row else ("" if pd.isna(row[c]) else str(row[c]).strip())

    rows = [r for _, r in df.iterrows()]
    total = len(rows)

    def work(row):
        ctry = val(row, "country") or country
        if reverse:
            lat, lon = to_num(val(row, "lat")), to_num(val(row, "lon"))
            if lat is None or lon is None:
                return {**GEO_EMPTY, "geo_status": "SKIPPED missing latitude / longitude"}
            return geocode_one(http, host, key, country=ctry, lat=lat, lon=lon, reverse=True)
        if not (val(row, "street") or val(row, "city") or val(row, "postal")):
            return {**GEO_EMPTY, "geo_status": "SKIPPED needs a street, city or postcode"}
        return geocode_one(http, host, key, street=val(row, "street"), city=val(row, "city"), county=val(row, "county"),
                           state=val(row, "state"), postal=val(row, "postal"), country=ctry)

    results = [None] * total
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, min(workers, 12))) as pool:
        for i, res in enumerate(pool.map(work, rows)):
            results[i] = res
            done += 1
            if progress and (done % 5 == 0 or done == total):
                progress(done, total)
    res_df = pd.DataFrame(results, index=df.index)
    for c in ("geo_status", "latitude", "longitude", "resolution_code", "resolution_type"):
        if c not in res_df.columns:
            res_df[c] = None
    return pd.concat([df.reset_index(drop=True), res_df.reset_index(drop=True)], axis=1)


def geocode_quality(df: pd.DataFrame) -> dict:
    """Counts for the KPI strip: total, ok, failed, coarse."""
    if df is None or df.empty or "geo_status" not in df:
        return {"total": 0, "ok": 0, "failed": 0, "coarse": 0, "skipped": 0}
    ok = df["geo_status"].eq("OK")
    code = pd.to_numeric(df.get("resolution_code"), errors="coerce")
    return {"total": int(len(df)), "ok": int(ok.sum()), "skipped": int(df["geo_status"].astype(str).str.startswith("SKIPPED").sum()),
            "failed": int((~ok & ~df["geo_status"].astype(str).str.startswith("SKIPPED")).sum()),
            "coarse": int((ok & (code >= COARSE_RESOLUTION_FROM)).sum())}


# ---------------------------------------------------------------------------------------------- hazards
HAZARDS = {
    "eq": {"label": "Earthquake site hazard", "detail": "Soil, liquefaction and landslide (li/na_eq_hazard)",
           "path": "na_eq_hazard/latest", "needs": ("lat", "lon", "state"),
           "cols": ["soilDescription", "liquefactionDescription", "landslideDescription"]},
    "mmi": {"label": "Earthquake shaking (MMI)", "detail": "100-year Modified Mercalli intensity (li/us_mmi)",
            "path": "us_mmi/latest", "needs": ("lat", "lon", "state"), "cols": ["mmi100yr", "MMI_Description"]},
    "flood_depth": {"label": "Flood depth", "detail": "Inland depth, 100 and 500 year (li/us_fl_depth)",
                    "path": "us_fl_depth/latest", "needs": ("lat", "lon", "state"),
                    "cols": ["floodDepthUndef100yr", "floodDepthDef100yr", "floodDepthUndef500yr", "floodDepthDef500yr"]},
    "fema": {"label": "FEMA flood zone", "detail": "FIRM zone and annual probability (li/us_fema_firm)",
             "path": "us_fema_firm/latest", "needs": ("lat", "lon", "state"), "cols": ["floodZone", "annualProbability"]},
    "flood_score": {"label": "Flood risk score", "detail": "Overall and 100/250/500 year scores (li/us_fl_risk_score)",
                    "path": "us_fl_risk_score/latest", "needs": ("lat", "lon", "state"),
                    "cols": ["floodScoreOverall", "floodScore100yr", "floodScore250yr", "floodScore500yr"]},
    "cresta": {"label": "CRESTA / sub-CRESTA", "detail": "Zone from the address geocode (li/geocode zone1Code)",
               "path": "geocode/latest", "needs": ("state", "address"), "cols": ["SubCresta"]},
    "esdb": {"label": "Building attributes (ESDB)", "detail": "ExposureSource building data (li/us_esdb_building_attributes/10.0)",
             "path": "us_esdb_building_attributes/10.0", "needs": ("state", "address_or_coords"),
             "cols": ["esdb_BldgID", "esdb_MultiBldg", "esdb_Primary", "esdb_IsHD", "esdb_Stories", "esdb_FloorArea",
                      "esdb_YearBuilt", "esdb_Height", "esdb_Const", "esdb_Occ", "esdb_RoofCover", "esdb_RoofGeom",
                      "esdb_Foundation", "esdb_Units", "esdb_ValUpper", "esdb_Currency", "esdb_Warnings"]},
}
_ESDB_KEYS = [("id", "esdb_BldgID"), ("multipleBuildingFlag", "esdb_MultiBldg"), ("isPrimaryBuildingFlag", "esdb_Primary"),
              ("isHD", "esdb_IsHD"), ("numOfStories", "esdb_Stories"), ("floorArea", "esdb_FloorArea"),
              ("yearBuilt", "esdb_YearBuilt"), ("buildingHeight", "esdb_Height"), ("construction", "esdb_Const"),
              ("occupancy", "esdb_Occ"), ("roofCoverDescription", "esdb_RoofCover"),
              ("roofGeometryDescription", "esdb_RoofGeom"), ("foundationSystemDescription", "esdb_Foundation"),
              ("numberOfUnits", "esdb_Units"), ("buildingValuationUpperRange", "esdb_ValUpper"),
              ("currencyCode", "esdb_Currency")]
LOC_FIELDS = ["lat", "lon", "state", "street", "city", "postal", "construction", "occupancy", "year_built", "stories",
              "bldg", "contents", "bi"]


def _atc(v) -> str:
    s = str(v or "").strip().upper()
    if not s:
        return "ATC0"
    if s.startswith("ATC"):
        return s
    n = to_num(s)
    return f"ATC{int(n)}" if n is not None and float(n).is_integer() else "ATC0"


def _num0(v) -> float:
    n = to_num(v)
    return n if n is not None else 0.0


def _address(loc: dict, with_coords=True) -> dict:
    a = {"countryScheme": "ISO2A", "countryCode": "US", "countryRmsCode": "US", "admin1Code": loc["state"],
         "rmsGeoModelResolutionCode": 1}
    if with_coords:
        a["latitude"], a["longitude"] = loc["lat"], loc["lon"]
    return a


def _missing(hid: str, loc: dict) -> str:
    for need in HAZARDS[hid]["needs"]:
        if need in ("lat", "lon") and to_num(loc.get(need)) is None:
            return "missing latitude / longitude"
        if need == "state" and not loc.get("state"):
            return "missing or unrecognised state"
        if need == "address" and not (loc.get("street") or loc.get("city") or loc.get("postal")):
            return "needs a street, city or postcode"
        if need == "address_or_coords" and not ((loc.get("street") or loc.get("city") or loc.get("postal"))
                                                or (to_num(loc.get("lat")) is not None and to_num(loc.get("lon")) is not None)):
            return "needs an address or coordinates"
    return ""


def _na(cols, value="N/A"):
    return {c: value for c in cols}


def lookup_hazard(http: Http, host: str, key: str, hid: str, loc: dict) -> dict:
    """One hazard lookup for one location -> {column: value, '<hid>_status': 'OK' | message}."""
    spec = HAZARDS[hid]
    status_col = f"{hid}_status"
    why = _missing(hid, loc)
    if why:
        return {**_na(spec["cols"], ""), status_col: "SKIPPED " + why}
    url = _li_url(host, spec["path"])
    lat, lon = to_num(loc.get("lat")), to_num(loc.get("lon"))
    loc = dict(loc, lat=lat, lon=lon)

    if hid in ("eq", "mmi"):
        body = {"location": {"address": _address(loc)}}
    elif hid == "flood_depth":
        body = {"location": {"address": _address(loc), "characteristics": {}, "coverageValues": {}},
                "layerOptions": {"lookup": "floodDepth"}}
    elif hid == "fema":
        body = {"location": {"address": _address(loc),
                             "characteristics": {"construction": "ATC0", "occupancy": "ATC0", "yearBuilt": 0, "numOfStories": 0,
                                                 "foundationType": 0, "firstFloorHeightAboveGround": 0, "basement": "DEFAULT",
                                                 "floorArea": 0},
                             "coverageValues": {"buildingValue": 0, "contentsValue": 0, "businessInterruptionValue": 0}},
                "layerOptions": {"distanceUnit": "feet", "proximityDistance": 100}}
    elif hid == "flood_score":
        body = {"location": {"address": _address(loc),
                             "characteristics": {"construction": _atc(loc.get("construction")), "occupancy": _atc(loc.get("occupancy")),
                                                 "yearBuilt": _num0(loc.get("year_built")), "numOfStories": _num0(loc.get("stories"))},
                             "coverageValues": {"buildingValue": _num0(loc.get("bldg")), "contentsValue": _num0(loc.get("contents")),
                                                "businessInterruptionValue": _num0(loc.get("bi"))}}}
    elif hid == "cresta":
        body = {"countryScheme": "ISO2A", "countryCode": "US", "admin1Code": loc["state"],
                "cityName": str(loc.get("city") or ""), "postalCode": str(loc.get("postal") or ""),
                "streetAddress": str(loc.get("street") or "")}
    else:                                                                      # esdb
        addr = {"countryScheme": "ISO2A", "countryCode": "US", "countryRmsCode": "US", "admin1Code": loc["state"]}
        if loc.get("street"):
            addr["streetAddress"] = str(loc["street"])
        if loc.get("city"):
            addr["cityName"] = str(loc["city"])
        if loc.get("postal"):
            addr["postalCode"] = str(loc["postal"])
        if lat is not None and lon is not None and lat != 0 and lon != 0:
            addr["latitude"], addr["longitude"] = lat, lon
        addr["rmsGeoModelResolutionCode"] = 1
        body = {"location": {"address": addr,
                             "characteristics": {"construction": "ATC0", "occupancy": "ATC0", "yearBuilt": 0, "numOfStories": 0,
                                                 "foundationType": 0, "firstFloorHeightAboveGround": 0, "basement": "DEFAULT",
                                                 "floorArea": 0}},
                "layerOptions": {"useOutputForOtherLayers": False, "overwriteFlag": False}}

    resp = http.post(url, key, body)
    j = resp.json()
    if resp.status != 200 or not isinstance(j, dict):
        return {**_na(spec["cols"], "Error"), status_col: "ERROR " + _err(resp)}
    src = j
    if "results" in j and isinstance(j["results"], (list, dict)) and hid in ("flood_score", "fema"):
        res = j["results"]
        src = res[0] if isinstance(res, list) and res and isinstance(res[0], dict) else (res if isinstance(res, dict) else j)

    out = {}
    if hid == "eq":
        out = {c: (j.get(c) if j.get(c) not in (None, "") else "N/A") for c in spec["cols"]}
    elif hid == "mmi":
        if "mmi100yr" in j:
            n = to_num(j["mmi100yr"])
            out = {"mmi100yr": j["mmi100yr"], "MMI_Description": MMI_DESC.get(int(round(n)), "Unknown") if n is not None else "Unknown"}
        else:
            out = _na(spec["cols"])
    elif hid == "flood_depth":
        m = {"floodDepthUndef100yr": "depthInlandUndef100yr", "floodDepthDef100yr": "depthInlandDef100yr",
             "floodDepthUndef500yr": "depthInlandUndef500yr", "floodDepthDef500yr": "depthInlandDef500yr"}
        out = {c: (j.get(k) if j.get(k) not in (None, "") else "N/A") for c, k in m.items()}
    elif hid == "fema":
        z = src.get("floodZone")
        out = {"floodZone": "Unmapped" if "floodZone" in src and (z is None or str(z).strip() == "") else
               (str(z).strip() if z is not None else "Error"),
               "annualProbability": src.get("annualProbability", "N/A")}
    elif hid == "flood_score":
        m = {"floodScoreOverall": "scoreOverall", "floodScore100yr": "score100yr", "floodScore250yr": "score250yr",
             "floodScore500yr": "score500yr"}
        out = {c: ("N/A" if src.get(k) is None else src.get(k)) for c, k in m.items()}
    elif hid == "cresta":
        z = j.get("zone1Code")
        out = {"SubCresta": "N/A" if z in (None, "", 0) else str(z)}
    else:
        bldg = j.get("building") if isinstance(j.get("building"), dict) else j
        for src_key, col in _ESDB_KEYS:
            v = bldg.get(src_key, "")
            out[col] = "" if v is None else v
        warns = j.get("warnings") if isinstance(j.get("warnings"), list) else bldg.get("warnings")
        out["esdb_Warnings"] = "; ".join((f"{w.get('code', '')}: {w.get('message', '')}" if isinstance(w, dict) else str(w))
                                         for w in (warns or []))
    out[status_col] = "OK"
    return out


def _loc_from_row(row, cols: dict) -> dict:
    loc = {}
    for f in LOC_FIELDS:
        c = cols.get(f) or ""
        v = "" if (not c or c not in row or pd.isna(row[c])) else str(row[c]).strip()
        loc[f] = v
    loc["state"] = resolve_state(loc["state"])[0]
    return loc


def _task_key(hid: str, loc: dict) -> tuple:
    """Identical requests share a key, so each one is sent once."""
    need = HAZARDS[hid]["needs"]
    if hid in ("flood_score", "esdb"):
        relevant = tuple(loc.get(f, "") for f in sorted(LOC_FIELDS))
    elif "lat" in need:
        relevant = tuple(loc.get(f, "") for f in ("lat", "lon", "state"))
    else:
        relevant = tuple(loc.get(f, "") for f in ("state", "street", "city", "postal"))
    return (hid, relevant)


def count_requests(df: pd.DataFrame, cols: dict, hazard_ids: list) -> tuple:
    """(requests before de-duplication, requests that will really be sent)."""
    seen = set()
    for _, r in df.iterrows():
        loc = _loc_from_row(r, cols)
        for hid in hazard_ids:
            seen.add(_task_key(hid, loc))
    return len(df) * len(hazard_ids), len(seen)


def run_hazards(http: Http, host: str, key: str, df: pd.DataFrame, cols: dict, hazard_ids: list, *,
                workers: int = 6, progress: Optional[Callable[[int, int], None]] = None) -> tuple:
    """Run the chosen hazard lookups for every row. Identical requests are sent once.
    -> (result DataFrame, stats dict {requests, unique_requests, errors})."""
    rows = [_loc_from_row(r, cols) for _, r in df.iterrows()]
    tasks, index = [], {}
    for loc in rows:
        for hid in hazard_ids:
            k = _task_key(hid, loc)
            if k not in index:
                index[k] = len(tasks)
                tasks.append((hid, loc))
    total, done = len(tasks), 0

    def work(t):
        return lookup_hazard(http, host, key, t[0], t[1])

    results = [None] * total
    with ThreadPoolExecutor(max_workers=max(1, min(workers, 12))) as pool:
        for i, res in enumerate(pool.map(work, tasks)):
            results[i] = res
            done += 1
            if progress and (done % 5 == 0 or done == total):
                progress(done, total)
    out_rows = []
    for loc in rows:
        merged = {}
        for hid in hazard_ids:
            merged.update(results[index[_task_key(hid, loc)]])
        out_rows.append(merged)
    out = pd.concat([df.reset_index(drop=True), pd.DataFrame(out_rows)], axis=1)
    errors = sum(1 for r in results for k, v in r.items() if k.endswith("_status") and str(v).startswith("ERROR"))
    return out, {"requests": len(df) * len(hazard_ids), "unique_requests": total, "errors": errors}


def guess_column(columns, *aliases) -> str:
    """Best-effort column match by normalised name (street / address, zip / postal ...)."""
    norm = {re.sub(r"[^a-z0-9]", "", str(c).lower()): c for c in columns}
    for a in aliases:
        a = re.sub(r"[^a-z0-9]", "", a.lower())
        if a in norm:
            return norm[a]
    for a in aliases:
        a = re.sub(r"[^a-z0-9]", "", a.lower())
        for n, c in norm.items():
            if a and a in n:
                return c
    return ""
