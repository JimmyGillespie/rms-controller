"""Location Intelligence (li/*): geocode, reverse geocode, and the hazard / risk score / loss cost lookups.

Two kinds of layer:
  * the original seven (EQ site hazard, MMI, flood depth, FEMA zone, flood score, CRESTA, ESDB) - request shapes ported from your working VBA;
  * the US / Canada / Caribbean risk score, loss cost and hazard layers listed on developer.rms.com (all are POST /li/{layer}/{version}).
    Their requests follow the documented shape (address [+ characteristics + coverageValues]) and EVERY field RMS returns is kept as a column
    named '<layer>.<field>', so nothing a layer returns is dropped.
Anything not in the list can be typed in as a custom layer.
"""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

import pandas as pd

from .config import COARSE_RESOLUTION_FROM, RESOLUTION_LABELS, STATE_CODE_TO_NAME, STATE_NAME_TO_CODE
from .http import Http

MMI_DESC = {1: "Not Felt", 2: "Weak", 3: "Weak", 4: "Light", 5: "Moderate", 6: "Strong", 7: "Very Strong",
            8: "Severe", 9: "Violent", 10: "Extreme", 11: "Extreme", 12: "Extreme"}
CA_PROVINCES = {"AB": "Alberta", "BC": "British Columbia", "MB": "Manitoba", "NB": "New Brunswick", "NL": "Newfoundland and Labrador",
                "NS": "Nova Scotia", "NT": "Northwest Territories", "NU": "Nunavut", "ON": "Ontario", "PE": "Prince Edward Island",
                "QC": "Quebec", "SK": "Saskatchewan", "YT": "Yukon"}
CA_NAME_TO_CODE = {v.upper(): k for k, v in CA_PROVINCES.items()} | {"QUÉBEC": "QC"}
US_TERRITORIES = {"PR", "VI", "GU", "AS", "MP"}


def to_num(v):
    try:
        if v in (None, ""):
            return None
        n = float(str(v).replace(",", ""))
        return n if n == n else None
    except (TypeError, ValueError):
        return None


def resolve_state(s):
    """-> (code, name). Accepts a 2-letter code or a full name of a US state or Canadian province."""
    s = str(s or "").strip()
    if not s:
        return "", ""
    u = s.upper()
    if u in STATE_CODE_TO_NAME:
        return u, STATE_CODE_TO_NAME[u]
    if u in STATE_NAME_TO_CODE:
        code = STATE_NAME_TO_CODE[u]
        return code, STATE_CODE_TO_NAME[code]
    if u in CA_PROVINCES:
        return u, CA_PROVINCES[u]
    if u in CA_NAME_TO_CODE:
        code = CA_NAME_TO_CODE[u]
        return code, CA_PROVINCES[code]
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


# ---------------------------------------------------------------------------------------------- the layer catalog
GROUP_ORDER = ["Earthquake", "Windstorm / hurricane", "Severe convective storm", "Winterstorm", "Wildfire", "Flood", "Location and building",
               "Canada", "Caribbean"]
KIND_LABEL = {"hazard": "Hazard", "risk_score": "Risk score", "loss_cost": "Loss cost", "exposure": "Exposure data"}
GENERIC_KINDS = ("hazard", "risk_score", "loss_cost")

# The original seven: hand-written request / response handling (ported from your VBA).
HAZARDS = {
    "eq": {"label": "Earthquake site hazard", "detail": "Soil, liquefaction and landslide", "path": "na_eq_hazard/latest", "needs": ("lat", "lon", "state"),
           "cols": ["soilDescription", "liquefactionDescription", "landslideDescription"], "group": "Earthquake", "kind": "hazard", "region": "North America"},
    "mmi": {"label": "Earthquake shaking (MMI)", "detail": "100-year Modified Mercalli intensity", "path": "us_mmi/latest", "needs": ("lat", "lon", "state"),
            "cols": ["mmi100yr", "MMI_Description"], "group": "Earthquake", "kind": "hazard", "region": "US"},
    "flood_depth": {"label": "Flood depth", "detail": "Inland flood depth, 100 and 500 year", "path": "us_fl_depth/latest", "needs": ("lat", "lon", "state"),
                    "cols": ["floodDepthUndef100yr", "floodDepthDef100yr", "floodDepthUndef500yr", "floodDepthDef500yr"], "group": "Flood", "kind": "hazard",
                    "region": "US"},
    "fema": {"label": "FEMA flood zone", "detail": "FIRM flood zone and annual probability", "path": "us_fema_firm/latest", "needs": ("lat", "lon", "state"),
             "cols": ["floodZone", "annualProbability"], "group": "Flood", "kind": "hazard", "region": "US"},
    "flood_score": {"label": "Flood risk score", "detail": "Overall and 100 / 250 / 500 year flood scores", "path": "us_fl_risk_score/latest",
                    "needs": ("lat", "lon", "state"), "cols": ["floodScoreOverall", "floodScore100yr", "floodScore250yr", "floodScore500yr"], "group": "Flood",
                    "kind": "risk_score", "region": "US", "full_key": True},
    "cresta": {"label": "CRESTA / sub-CRESTA zone", "detail": "Zone taken from the address geocode", "path": "geocode/latest", "needs": ("state", "address"),
               "cols": ["SubCresta"], "group": "Location and building", "kind": "exposure", "region": "US"},
    "esdb": {"label": "Building attributes (ESDB)", "detail": "ExposureSource building data: stories, year built, construction, roof, value ...",
             "path": "us_esdb_building_attributes/10.0", "needs": ("state", "address_or_coords"), "full_key": True, "group": "Location and building", "kind": "exposure",
             "region": "US", "cols": ["esdb_BldgID", "esdb_MultiBldg", "esdb_Primary", "esdb_IsHD", "esdb_Stories", "esdb_FloorArea", "esdb_YearBuilt", "esdb_Height",
                                      "esdb_Const", "esdb_Occ", "esdb_RoofCover", "esdb_RoofGeom", "esdb_Foundation", "esdb_Units", "esdb_ValUpper", "esdb_Currency",
                                      "esdb_Warnings"]},
}
_ESDB_KEYS = [("id", "esdb_BldgID"), ("multipleBuildingFlag", "esdb_MultiBldg"), ("isPrimaryBuildingFlag", "esdb_Primary"),
              ("isHD", "esdb_IsHD"), ("numOfStories", "esdb_Stories"), ("floorArea", "esdb_FloorArea"),
              ("yearBuilt", "esdb_YearBuilt"), ("buildingHeight", "esdb_Height"), ("construction", "esdb_Const"),
              ("occupancy", "esdb_Occ"), ("roofCoverDescription", "esdb_RoofCover"),
              ("roofGeometryDescription", "esdb_RoofGeom"), ("foundationSystemDescription", "esdb_Foundation"),
              ("numberOfUnits", "esdb_Units"), ("buildingValuationUpperRange", "esdb_ValUpper"),
              ("currencyCode", "esdb_Currency")]

_RISK_DETAIL = "RMS risk scores by return period, with an overall score and a percentile"
_LOSS_DETAIL = "Loss cost: loss rates by coverage (and loss amounts when values are given)"


def _add(group, kind, region, label, detail, path, country="US", needs=("lat", "lon", "state"), **extra):
    hid = path.split("/")[0]
    HAZARDS[hid] = {"label": label, "detail": detail, "path": path, "group": group, "kind": kind, "region": region, "country": country, "needs": needs,
                    "generic": True, **extra}


# US - confirmed on developer.rms.com (Location Intelligence reference)
for _code, _name, _grp in (("eq", "Earthquake", "Earthquake"), ("ws", "Windstorm", "Windstorm / hurricane"), ("cs", "Severe convective storm", "Severe convective storm"),
                           ("wt", "Winterstorm", "Winterstorm"), ("wf", "Wildfire", "Wildfire")):
    _add(_grp, "risk_score", "US", f"US {_name} risk score", _RISK_DETAIL, f"us_{_code}_risk_score/latest")
    _add(_grp, "loss_cost", "US", f"US {_name} loss cost", _LOSS_DETAIL, f"us_{_code}_loss_cost/latest")
_add("Wildfire", "hazard", "US", "US Wildfire supplemental hazard", "Supplemental wildfire hazard values", "us_wf_supplemental_hazard/1.0")
# Canada
_add("Canada", "hazard", "Canada", "Canada Earthquake MMI", "Modified Mercalli intensity", "ca_mmi/latest", country="CA", alt_path="ca_mmi/Latest")
_add("Canada", "hazard", "Canada", "Canada Wildfire hazard", "Distance to vegetation, fuel and slope", "ca_wf_model_hazard/latest", country="CA")
for _code, _name in (("eq", "Earthquake"), ("cs", "Severe convective storm"), ("wt", "Winterstorm")):
    _add("Canada", "risk_score", "Canada", f"Canada {_name} risk score", _RISK_DETAIL, f"ca_{_code}_risk_score/latest", country="CA")
    _add("Canada", "loss_cost", "Canada", f"Canada {_name} loss cost", _LOSS_DETAIL, f"ca_{_code}_loss_cost/latest", country="CA")
# Caribbean (needs a country on each row)
for _code, _name in (("eq", "Earthquake"), ("ws", "Windstorm")):
    _add("Caribbean", "risk_score", "Caribbean", f"Caribbean {_name} risk score", _RISK_DETAIL, f"cb_{_code}_risk_score/latest", country="", needs=("lat", "lon", "country"))
    _add("Caribbean", "loss_cost", "Caribbean", f"Caribbean {_name} loss cost", _LOSS_DETAIL, f"cb_{_code}_loss_cost/latest", country="", needs=("lat", "lon", "country"))

QUICK_PICKS = ["Quick pick...", "All layers", "None", "All US layers", "All Canada layers", "All hazards (site data)", "All risk scores", "All loss costs",
               "Earthquake layers", "Windstorm layers", "Severe convective storm layers", "Winterstorm layers", "Wildfire layers", "Flood layers"]


def guess_kind(path: str) -> str:
    """The type of a layer from its name: ..._loss_cost, ..._risk_score, otherwise a hazard."""
    p = path.lower()
    return "loss_cost" if "loss_cost" in p else ("risk_score" if "risk_score" in p else "hazard")


def custom_spec(path: str, kind: str = "hazard") -> dict:
    """A layer that is not in the catalog: 'us_xx_yyy/latest' (the part after /li/)."""
    path = path.strip().strip("/")
    col = re.sub(r"[^a-z0-9]+", "_", path.lower()).strip("_")
    return {"label": f"Custom: {path}", "detail": "typed in", "path": path, "group": "Custom", "kind": kind, "region": "any", "country": "", "needs": ("lat", "lon"),
            "generic": True, "col": col}


def spec_for(hid: str) -> dict:
    """Catalog entry for a layer id; 'custom:<kind>:<path>' builds one on the fly."""
    if hid in HAZARDS:
        return HAZARDS[hid]
    if hid.startswith("custom:"):
        _, kind, path = hid.split(":", 2)
        return custom_spec(path, kind if kind in GENERIC_KINDS else "hazard")
    raise KeyError(hid)


def status_col(hid: str) -> str:
    return f"{spec_for(hid).get('col', hid)}_status"


def layer_table() -> pd.DataFrame:
    """The catalog as a table for the picker: Id, Group, Layer, Type, Region, What you get, Layer code."""
    rows = []
    for hid, sp in HAZARDS.items():
        rows.append({"Id": hid, "Group": sp["group"], "Layer": sp["label"], "Type": KIND_LABEL.get(sp["kind"], sp["kind"]), "Region": sp["region"],
                     "What you get": sp["detail"], "Layer code": sp["path"]})
    df = pd.DataFrame(rows)
    df["_g"] = df["Group"].map({g: i for i, g in enumerate(GROUP_ORDER)}).fillna(99)
    return df.sort_values(["_g", "Region", "Type", "Layer"], kind="stable").drop(columns="_g").reset_index(drop=True)


def quick_pick(name: str) -> set:
    """Layer ids for a 'Quick pick' choice."""
    if name == "All layers":
        return set(HAZARDS)
    if name == "All US layers":
        return {h for h, s in HAZARDS.items() if s["region"] in ("US", "North America")}
    if name == "All Canada layers":
        return {h for h, s in HAZARDS.items() if s["region"] in ("Canada", "North America")}
    if name.startswith("All hazards"):
        return {h for h, s in HAZARDS.items() if s["kind"] == "hazard"}
    if name == "All risk scores":
        return {h for h, s in HAZARDS.items() if s["kind"] == "risk_score"}
    if name == "All loss costs":
        return {h for h, s in HAZARDS.items() if s["kind"] == "loss_cost"}
    if name.endswith(" layers"):
        word = name[:-len(" layers")]
        return {h for h, s in HAZARDS.items() if s["group"] == word}
    return set()


# ---------------------------------------------------------------------------------------------- one lookup
LOC_FIELDS = ["lat", "lon", "state", "country", "street", "city", "postal", "construction", "occupancy", "year_built", "stories", "bldg", "contents", "bi"]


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
    a = {"countryScheme": "ISO2A", "countryCode": "US", "countryRmsCode": "US", "admin1Code": loc["state"], "rmsGeoModelResolutionCode": 1}
    if with_coords:
        a["latitude"], a["longitude"] = loc["lat"], loc["lon"]
    return a


def _state_ok(region: str, state: str) -> str:
    """'' if the state / province fits the layer's region, otherwise the reason."""
    if region == "US" and state and state not in STATE_CODE_TO_NAME and state not in US_TERRITORIES:
        return "state is not a US state (this layer is US only)"
    if region == "Canada" and state not in CA_PROVINCES:
        return "province is not a Canadian province code (this layer is Canada only)"
    return ""


def _missing(spec: dict, loc: dict) -> str:
    """Why a lookup cannot be sent for this row ('' = it can)."""
    for need in spec["needs"]:
        if need in ("lat", "lon") and to_num(loc.get(need)) is None:
            return "missing latitude / longitude"
        if need == "state" and not loc.get("state"):
            return "missing or unrecognised state / province"
        if need == "country" and not loc.get("country"):
            return "needs a country (map the Country column)"
        if need == "address" and not (loc.get("street") or loc.get("city") or loc.get("postal")):
            return "needs a street, city or postcode"
        if need == "address_or_coords" and not ((loc.get("street") or loc.get("city") or loc.get("postal"))
                                                or (to_num(loc.get("lat")) is not None and to_num(loc.get("lon")) is not None)):
            return "needs an address or coordinates"
    return _state_ok(spec.get("region", ""), loc.get("state", ""))


def _na(cols, value="N/A"):
    return {c: value for c in cols}


def flatten_response(j, prefix: str) -> tuple:
    """A lookup response -> ({'<prefix>.<field>': value}, warnings text). Every field is kept; nested objects become 'a.b', lists become JSON text.
    A 'results' wrapper is looked through, and 'warnings' are returned as text instead of columns."""
    if not isinstance(j, dict):
        return {}, ""
    warns = ""
    w = j.get("warnings")
    if isinstance(w, list):
        warns = "; ".join((f"{x.get('code', '')}: {x.get('message', '')}".strip(": ") if isinstance(x, dict) else str(x)) for x in w)
    src = {k: v for k, v in j.items() if k != "warnings"}
    for wrap in ("results", "result", "data"):
        inner = src.get(wrap)
        if isinstance(inner, list) and len(inner) == 1 and isinstance(inner[0], dict):
            inner = inner[0]
        if isinstance(inner, dict):
            src = {**{k: v for k, v in src.items() if k != wrap}, **inner}
    flat = {}

    def walk(obj, path):
        if isinstance(obj, dict):
            for k, v in obj.items():
                walk(v, f"{path}.{k}" if path else str(k))
        elif isinstance(obj, list):
            flat[path] = json.dumps(obj, default=str)
        else:
            flat[path] = "" if obj is None else obj

    walk(src, "")
    return {f"{prefix}.{k}": v for k, v in flat.items() if k}, warns


def _generic_body(spec: dict, loc: dict, options: Optional[dict]) -> dict:
    country = spec.get("country") or (loc.get("country") or "US").upper()
    addr = {"countryScheme": "ISO2A", "countryCode": country, "countryRmsCode": country, "latitude": loc["lat"], "longitude": loc["lon"],
            "rmsGeoModelResolutionCode": 1}
    if loc.get("state"):
        addr["admin1Code"] = loc["state"]
    location = {"address": addr}
    if spec["kind"] in ("risk_score", "loss_cost"):
        location["characteristics"] = {"construction": _atc(loc.get("construction")), "occupancy": _atc(loc.get("occupancy")),
                                       "yearBuilt": _num0(loc.get("year_built")), "numOfStories": _num0(loc.get("stories"))}
        location["coverageValues"] = ({"buildingValue": _num0(loc.get("bldg")), "contentsValue": _num0(loc.get("contents")),
                                       "businessInterruptionValue": _num0(loc.get("bi"))} if spec["kind"] == "loss_cost" else {})
    body = {"location": location}
    if options and spec["kind"] in ("risk_score", "loss_cost"):
        body["layerOptions"] = options
    return body


def _lookup_generic(http: Http, host: str, key: str, hid: str, spec: dict, loc: dict, options: Optional[dict]) -> dict:
    col, status_c = spec.get("col", hid), status_col(hid)
    why = _missing(spec, loc)
    if why:
        return {status_c: "SKIPPED " + why}
    loc = dict(loc, lat=to_num(loc.get("lat")), lon=to_num(loc.get("lon")))
    body = _generic_body(spec, loc, options)
    resp = http.post(_li_url(host, spec["path"]), key, body)
    if resp.status == 404 and spec.get("alt_path"):                         # a path the docs spell two ways
        resp = http.post(_li_url(host, spec["alt_path"]), key, body)
    j = resp.json()
    if resp.status != 200 or not isinstance(j, dict):
        return {status_c: "ERROR " + _err(resp)}
    flat, warns = flatten_response(j, col)
    out = dict(flat)
    if warns:
        out[f"{col}_warnings"] = warns
    out[status_c] = "OK"
    return out


def lookup_hazard(http: Http, host: str, key: str, hid: str, loc: dict, options: Optional[dict] = None) -> dict:
    """One layer lookup for one location -> {column: value, '<layer>_status': 'OK' | message}."""
    spec = spec_for(hid)
    if spec.get("generic"):
        return _lookup_generic(http, host, key, hid, spec, loc, options)
    status_c = f"{hid}_status"
    why = _missing(spec, loc)
    if why:
        return {**_na(spec["cols"], ""), status_c: "SKIPPED " + why}
    url = _li_url(host, spec["path"])
    lat, lon = to_num(loc.get("lat")), to_num(loc.get("lon"))
    loc = dict(loc, lat=lat, lon=lon)

    if hid in ("eq", "mmi"):
        body = {"location": {"address": _address(loc)}}
    elif hid == "flood_depth":
        body = {"location": {"address": _address(loc), "characteristics": {}, "coverageValues": {}}, "layerOptions": {"lookup": "floodDepth"}}
    elif hid == "fema":
        body = {"location": {"address": _address(loc),
                             "characteristics": {"construction": "ATC0", "occupancy": "ATC0", "yearBuilt": 0, "numOfStories": 0,
                                                 "foundationType": 0, "firstFloorHeightAboveGround": 0, "basement": "DEFAULT", "floorArea": 0},
                             "coverageValues": {"buildingValue": 0, "contentsValue": 0, "businessInterruptionValue": 0}},
                "layerOptions": {"distanceUnit": "feet", "proximityDistance": 100}}
    elif hid == "flood_score":
        body = {"location": {"address": _address(loc),
                             "characteristics": {"construction": _atc(loc.get("construction")), "occupancy": _atc(loc.get("occupancy")),
                                                 "yearBuilt": _num0(loc.get("year_built")), "numOfStories": _num0(loc.get("stories"))},
                             "coverageValues": {"buildingValue": _num0(loc.get("bldg")), "contentsValue": _num0(loc.get("contents")),
                                                "businessInterruptionValue": _num0(loc.get("bi"))}}}
    elif hid == "cresta":
        body = {"countryScheme": "ISO2A", "countryCode": "US", "admin1Code": loc["state"], "cityName": str(loc.get("city") or ""),
                "postalCode": str(loc.get("postal") or ""), "streetAddress": str(loc.get("street") or "")}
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
                             "characteristics": {"construction": "ATC0", "occupancy": "ATC0", "yearBuilt": 0, "numOfStories": 0, "foundationType": 0,
                                                 "firstFloorHeightAboveGround": 0, "basement": "DEFAULT", "floorArea": 0}},
                "layerOptions": {"useOutputForOtherLayers": False, "overwriteFlag": False}}

    resp = http.post(url, key, body)
    j = resp.json()
    if resp.status != 200 or not isinstance(j, dict):
        return {**_na(spec["cols"], "Error"), status_c: "ERROR " + _err(resp)}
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
        out = {"floodZone": "Unmapped" if "floodZone" in src and (z is None or str(z).strip() == "") else (str(z).strip() if z is not None else "Error"),
               "annualProbability": src.get("annualProbability", "N/A")}
    elif hid == "flood_score":
        m = {"floodScoreOverall": "scoreOverall", "floodScore100yr": "score100yr", "floodScore250yr": "score250yr", "floodScore500yr": "score500yr"}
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
        out["esdb_Warnings"] = "; ".join((f"{w.get('code', '')}: {w.get('message', '')}" if isinstance(w, dict) else str(w)) for w in (warns or []))
    out[status_c] = "OK"
    return out


# ---------------------------------------------------------------------------------------------- many rows, many layers
def _loc_from_row(row, cols: dict) -> dict:
    loc = {}
    for f in LOC_FIELDS:
        c = cols.get(f) or ""
        loc[f] = "" if (not c or c not in row or pd.isna(row[c])) else str(row[c]).strip()
    loc["state"] = resolve_state(loc["state"])[0]
    loc["country"] = loc["country"].upper()
    return loc


def _task_key(hid: str, loc: dict) -> tuple:
    """Identical requests share a key, so each one is sent once."""
    spec = spec_for(hid)
    if spec.get("full_key") or spec["kind"] in ("risk_score", "loss_cost"):
        relevant = tuple(loc.get(f, "") for f in sorted(LOC_FIELDS))
    elif "lat" in spec["needs"]:
        relevant = tuple(loc.get(f, "") for f in ("lat", "lon", "state", "country"))
    else:
        relevant = tuple(loc.get(f, "") for f in ("state", "street", "city", "postal"))
    return (hid, relevant)


def count_requests(df: pd.DataFrame, cols: dict, hazard_ids: list) -> tuple:
    """(row x layer pairs, requests that will really be sent). Rows a layer cannot be run for, and identical requests, are not counted."""
    seen = set()
    specs = {h: spec_for(h) for h in hazard_ids}
    for _, r in df.iterrows():
        loc = _loc_from_row(r, cols)
        for hid in hazard_ids:
            if not _missing(specs[hid], dict(loc, lat=to_num(loc.get("lat")), lon=to_num(loc.get("lon")))):
                seen.add(_task_key(hid, loc))
    return len(df) * len(hazard_ids), len(seen)


def run_hazards(http: Http, host: str, key: str, df: pd.DataFrame, cols: dict, hazard_ids: list, *, workers: int = 6,
                options: Optional[dict] = None, progress: Optional[Callable[[int, int], None]] = None) -> tuple:
    """Run the chosen layers for every row. Identical requests are sent once; a row a layer does not apply to (a Canadian layer for a Texas
    address, a missing coordinate ...) is marked SKIPPED without calling RMS.
    -> (result DataFrame, stats {requests, unique_requests (really sent), skipped, errors})."""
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
        return lookup_hazard(http, host, key, t[0], t[1], options)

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
    statuses = [(hid, str(r.get(status_col(hid), ""))) for (hid, _), r in zip(tasks, results)]
    stats = {"requests": len(df) * len(hazard_ids), "unique_requests": sum(1 for _, s in statuses if not s.startswith("SKIPPED")),
             "skipped": sum(1 for _, s in statuses if s.startswith("SKIPPED")), "errors": sum(1 for _, s in statuses if s.startswith("ERROR"))}
    return out, stats


def hazard_columns(df: pd.DataFrame, hazard_ids: list, include_status: bool = True) -> list:
    """The result columns the chosen layers added, in layer order."""
    cols = []
    for hid in hazard_ids:
        sp = spec_for(hid)
        col = sp.get("col", hid)
        if sp.get("generic"):
            cols += [c for c in df.columns if c.startswith(col + ".")] + ([f"{col}_warnings"] if f"{col}_warnings" in df.columns else [])
        else:
            cols += [c for c in sp["cols"] if c in df.columns]
        if include_status and status_col(hid) in df.columns:
            cols.append(status_col(hid))
    return list(dict.fromkeys(cols))


def layer_summary(df: pd.DataFrame, hazard_ids: list) -> pd.DataFrame:
    """One row per layer: OK / skipped / error counts and the most common error."""
    rows = []
    for hid in hazard_ids:
        sc = status_col(hid)
        if sc not in df.columns:
            continue
        s = df[sc].astype(str)
        errs = s[s.str.startswith("ERROR")].str[6:]
        skips = s[s.str.startswith("SKIPPED")].str[8:]
        rows.append({"Layer": spec_for(hid)["label"], "Layer code": spec_for(hid)["path"], "OK": int(s.eq("OK").sum()), "Skipped": int(len(skips)),
                     "Errors": int(len(errs)), "Most common error": errs.value_counts().index[0] if len(errs) else "",
                     "Most common skip reason": skips.value_counts().index[0] if len(skips) else ""})
    return pd.DataFrame(rows)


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
