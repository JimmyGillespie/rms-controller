"""Import LOC + ACC CSV files into a new EDM (MRI import), optionally geocode / hazard, and build the import report.

The flow and request shapes are ported from the confirmed-working VBA / existing quote-desk app:
  create EDM -> portfolio -> import folder -> signed upload to storage -> MRI import job -> poll -> verify -> (geocode, hazard)

The whole run is a small state machine. advance() does ONE step per call and never sleeps for long, so the page can call it on a
timer, a refresh never repeats work, and the logic can be tested with a fake RMS.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import re
import time
from datetime import datetime, timezone
from typing import Callable, Optional
from urllib.parse import quote, urlsplit

import pandas as pd

from .config import GEOHAZ_DEFAULTS, redact
from .http import Http
from .riskdata import RiskData, as_list, flatten, g, location_map, to_num

RMS_DELIMITER, RMS_DELIM_CHAR, RMS_HAS_HEADERS = "COMMA", ",", True
DEFAULT_REGION = "eu-west-1"
IMPORT_OK = ("COMPLETED", "COMPLETE", "SUCCESS", "SUCCEEDED", "FINISHED", "DONE")
IMPORT_BAD = ("FAILED", "ERROR", "CANCELLED", "CANCELED")
JOB_TERMINAL = {"FINISHED", "SUCCEEDED", "COMPLETED", "FAILED", "CANCELLED", "ERROR"}
JOB_SUCCESS = {"FINISHED", "SUCCEEDED", "COMPLETED"}
EDM_WAIT_MAX = 600
PORTFOLIO_WAIT_MAX = 90
IMPORT_WAIT_MAX = 3600
JOB_WAIT_MAX = 4 * 3600


# ---------------------------------------------------------------------------------------------- SigV4 (S3 PUT)
def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac(key: bytes, msg: bytes) -> bytes:
    return hmac.new(key, msg, hashlib.sha256).digest()


def build_s3_put_headers(upload_url: str, region: str, access_key: str, secret_key: str, session_token: str,
                         file_bytes: bytes, amz_date: Optional[str] = None) -> dict:
    """Same canonical request / signing chain as modAWSSigV4.bas (host + x-amz-content-sha256 + x-amz-date + x-amz-security-token)."""
    parsed = urlsplit(upload_url)
    host, path = parsed.netloc, parsed.path or "/"
    amz_date = amz_date or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    payload_hash = _sha256_hex(file_bytes)
    canonical_headers = (f"host:{host}\nx-amz-content-sha256:{payload_hash}\nx-amz-date:{amz_date}\n"
                         f"x-amz-security-token:{session_token}\n")
    signed = "host;x-amz-content-sha256;x-amz-date;x-amz-security-token"
    canonical_request = f"PUT\n{path}\n\n{canonical_headers}\n{signed}\n{payload_hash}"
    date_stamp = amz_date[:8]
    scope = f"{date_stamp}/{region}/s3/aws4_request"
    to_sign = f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n{_sha256_hex(canonical_request.encode('utf-8'))}"
    k = _hmac(("AWS4" + secret_key).encode("utf-8"), date_stamp.encode("utf-8"))
    k = _hmac(_hmac(_hmac(k, region.encode("utf-8")), b"s3"), b"aws4_request")
    signature = _hmac(k, to_sign.encode("utf-8")).hex()
    return {"x-amz-date": amz_date, "x-amz-content-sha256": payload_hash, "x-amz-security-token": session_token,
            "Authorization": f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={signed}, Signature={signature}"}


# ---------------------------------------------------------------------------------------------- the files
def strip_bom(b: bytes) -> bytes:
    return b[3:] if b[:3] == b"\xef\xbb\xbf" else b


def read_csv_bytes(b: bytes) -> pd.DataFrame:
    for enc in ("utf-8-sig", "latin-1"):
        try:
            return pd.read_csv(io.BytesIO(b), dtype=str, keep_default_na=False, encoding=enc)
        except UnicodeDecodeError:
            continue
    return pd.read_csv(io.BytesIO(b), dtype=str, keep_default_na=False, encoding="latin-1", on_bad_lines="skip")


def _find_col(df: pd.DataFrame, name: str) -> str:
    for c in df.columns:
        if str(c).strip().upper() == name.upper():
            return c
    return ""


def _num(series: pd.Series) -> pd.Series:
    return pd.to_numeric(series.astype(str).str.replace(",", "", regex=False), errors="coerce").fillna(0.0)


def analyse_files(acc_bytes: bytes, loc_bytes: bytes) -> dict:
    """Read both CSVs and work out what the import should produce (counts, TIV, problems)."""
    out = {"errors": [], "warnings": [], "acc_rows": 0, "loc_rows": 0, "expected": [], "tiv_by_peril": [], "tiv_prefix": "",
           "premium": None, "acc_columns": [], "loc_columns": []}
    try:
        acc, loc = read_csv_bytes(acc_bytes), read_csv_bytes(loc_bytes)
    except Exception as exc:                                                  # noqa: BLE001
        out["errors"].append(f"A file could not be read as CSV: {exc}")
        return out
    out.update(acc_rows=len(acc), loc_rows=len(loc), acc_columns=list(acc.columns), loc_columns=list(loc.columns))
    a_col, l_col = _find_col(acc, "ACCNTNUM"), _find_col(loc, "ACCNTNUM")
    if not a_col:
        out["errors"].append("The ACC file has no ACCNTNUM column.")
    if not l_col:
        out["errors"].append("The LOC file has no ACCNTNUM column.")
    if not len(acc):
        out["errors"].append("The ACC file has no rows.")
    if not len(loc):
        out["errors"].append("The LOC file has no rows.")
    if out["errors"]:
        return out
    acc_nums = acc[a_col].astype(str).str.strip()
    loc_nums = loc[l_col].astype(str).str.strip()
    if (acc_nums == "").any():
        out["errors"].append(f"{int((acc_nums == '').sum())} ACC row(s) have a blank ACCNTNUM.")
    if (loc_nums == "").any():
        out["errors"].append(f"{int((loc_nums == '').sum())} LOC row(s) have a blank ACCNTNUM.")
    dup_acc = acc_nums[acc_nums.duplicated() & (acc_nums != "")].unique()
    if len(dup_acc):
        out["warnings"].append(f"{len(dup_acc)} account number(s) appear more than once in the ACC file, e.g. {', '.join(dup_acc[:5])}.")
    not_in_acc = sorted(set(loc_nums[loc_nums != ""]) - set(acc_nums))
    if not_in_acc:
        out["errors"].append(f"{len(not_in_acc)} account(s) in the LOC file are not in the ACC file (those locations would not import), "
                             f"e.g. {', '.join(not_in_acc[:5])}.")
    no_locs = sorted(set(acc_nums[acc_nums != ""]) - set(loc_nums))
    if no_locs:
        out["warnings"].append(f"{len(no_locs)} account(s) in the ACC file have no locations, e.g. {', '.join(no_locs[:5])}.")
    ln_col = _find_col(loc, "LOCNUM")
    if ln_col:
        dups = loc.assign(_a=loc_nums, _l=loc[ln_col].astype(str).str.strip()).duplicated(["_a", "_l"]).sum()
        if dups:
            out["warnings"].append(f"{int(dups)} LOC row(s) repeat an account + LOCNUM already seen.")
    # TIV by peril prefix (EQCV1VAL / EQCV2VAL / EQCV3VAL ...)
    prefixes = sorted({m.group(1).upper() for c in loc.columns for m in [re.match(r"^(.+?)CV[123]VAL$", str(c).strip(), re.I)] if m})
    totals = {}
    for p in prefixes:
        parts = []
        for k in (1, 2, 3):
            c = _find_col(loc, f"{p}CV{k}VAL")
            parts.append(_num(loc[c]) if c else pd.Series(0.0, index=loc.index))
        totals[p] = parts
        out["tiv_by_peril"].append({"Peril prefix": p, "Building": float(parts[0].sum()), "Contents": float(parts[1].sum()),
                                    "BI": float(parts[2].sum()), "Total": float(sum(x.sum() for x in parts))})
    if totals:
        best = max(out["tiv_by_peril"], key=lambda r: r["Total"])
        out["tiv_prefix"] = best["Peril prefix"]
        per_loc = sum(totals[out["tiv_prefix"]])
    else:
        per_loc = None
    prem_col = _find_col(acc, "BLANPREAMT")
    if prem_col:
        out["premium"] = float(_num(acc[prem_col]).sum())
    counts = loc_nums.value_counts()
    tiv_by_acc = per_loc.groupby(loc_nums).sum() if per_loc is not None else None
    for num in acc_nums[acc_nums != ""].drop_duplicates():
        out["expected"].append({"ACCNTNUM": num, "Locations in file": int(counts.get(num, 0)),
                                "TIV in file": float(tiv_by_acc.get(num, 0.0)) if tiv_by_acc is not None else None})
    return out


# ---------------------------------------------------------------------------------------------- RMS calls
class ImportApi:
    def __init__(self, http: Http, host: str, key: str):
        self.http, self.host, self.key = http, host.strip(), key
        self.rd = RiskData(http, host, key)

    # ---- EDM / portfolio
    def resolve_exposure_id(self, name: str) -> str:
        target = (name or "").strip().lower()
        if not target:
            return ""
        base = f"{self.rd.base}/exposures"
        for field in ("exposureName", "databaseName"):
            r = self.http.get(f"{base}?filter={field}={quote(name.strip())}&limit=100", self.key)
            if r.status == 200:
                for it in as_list(r.json()):
                    nm = g(it, "exposureName") or g(it, "databaseName")
                    if nm.strip().lower() == target:
                        return g(it, "exposureId") or g(it, "id")
        items, _err = self.rd.paged(base, 100, max_rows=20000)
        for it in items:
            nm = g(it, "exposureName") or g(it, "databaseName")
            if nm.strip().lower() == target:
                return g(it, "exposureId") or g(it, "id")
        return ""

    def create_edm_request(self, name: str):
        return self.http.post(f"https://{self.host}/riskmodeler/v1/datasources?datasourcename={quote(name)}&operation=CREATE",
                              self.key, "")

    def create_portfolio_request(self, exposure_id: str, name: str, number: str):
        return self.http.post(f"{self.rd.base}/exposures/{exposure_id}/portfolios", self.key,
                              {"portfolioName": name, "portfolioNumber": number[:20]})

    # ---- import folder + upload
    def create_import_folder(self) -> tuple:
        url = f"https://{self.host}/platform/import/v1/folders"
        body = {"folderType": "MRI", "properties": {"fileExtension": "csv", "delimiter": RMS_DELIMITER,
                                                    "delimiterCharacter": RMS_DELIM_CHAR, "hasColumnHeaders": RMS_HAS_HEADERS,
                                                    "containsHeader": RMS_HAS_HEADERS, "hasHeader": RMS_HAS_HEADERS}}
        r = self.http.post(url, self.key, body)
        if r.status not in (200, 201):
            r = self.http.post(url, self.key, {"folderType": "MRI", "properties": {"fileExtension": "csv"}})
            if r.status not in (200, 201):
                return False, "", {}, {}, f"HTTP {r.status}: {r.text[:300]}"
        j = r.json()
        det = j.get("uploadDetails") if isinstance(j, dict) else None
        if not isinstance(det, dict) or not isinstance(det.get("accountsFile"), dict) or not isinstance(det.get("locationsFile"), dict):
            return False, "", {}, {}, "The import folder response had no upload details."
        return True, str(j.get("folderId", "")), det["accountsFile"], det["locationsFile"], ""

    def upload_file(self, detail: dict, data: bytes) -> tuple:
        try:
            p = detail.get("presignParams")
            if not isinstance(p, dict):
                return False, "presignParams missing from the upload detail"
            access = base64.b64decode(p["accessKeyId"]).decode("utf-8")
            secret = base64.b64decode(p["secretAccessKey"]).decode("utf-8")
            token = base64.b64decode(p["sessionToken"]).decode("utf-8")
            region = (base64.b64decode(p["region"]).decode("utf-8") if p.get("region") else "") or DEFAULT_REGION
            url = detail["uploadUrl"]
            headers = build_s3_put_headers(url, region, access, secret, token, data)
            r = self.http.put_raw(url, data, headers)
            if 200 <= r.status < 300:
                return True, ""
            return False, f"storage upload HTTP {r.status}: {redact(r.text[:300], access, secret, token)}"
        except Exception as exc:                                              # noqa: BLE001
            return False, f"storage upload error: {type(exc).__name__}: {exc}"

    def submit_import_job(self, folder_id: str, exposure_id: str, portfolio_id: str, currency: str) -> tuple:
        uri = f"/platform/riskdata/v1/exposures/{exposure_id}" + (f"/portfolios/{portfolio_id}" if portfolio_id else "")
        body = {"importType": "MRI", "resourceUri": uri,
                "settings": {"folderId": folder_id, "delimiter": RMS_DELIMITER, "delimiterCharacter": RMS_DELIM_CHAR,
                             "hasColumnHeaders": RMS_HAS_HEADERS, "containsHeader": RMS_HAS_HEADERS, "hasHeader": RMS_HAS_HEADERS,
                             "currency": currency}}
        raw = ""
        for attempt in range(4):
            r = self.http.post(f"https://{self.host}/platform/import/v1/jobs", self.key, body, headers=self.rd.rg_headers())
            raw = r.text
            if r.ok:
                j = r.json()
                jid = g(j, "id") or g(j, "jobId") or g(j, "workflowId") if isinstance(j, dict) else ""
                if not jid:
                    loc = r.header("Location")
                    jid = loc.rstrip("/").split("/")[-1] if loc else ""
                return jid, raw
            code = g(r.json(), "code") if isinstance(r.json(), dict) else ""
            if ("resource id is not specified" in r.text.lower() or code == "INT-999") and attempt < 3:
                self.http.pause(5)
                continue
            return "", raw
        return "", raw

    def check_job_status(self, job_id: str, cached_url: str = "") -> tuple:
        url = cached_url
        if not url:
            for cand in (f"https://{self.host}/platform/import/v1/jobs/{job_id}", f"https://{self.host}/platform/v1/workflows/{job_id}",
                         f"https://{self.host}/riskmodeler/v1/workflows/{job_id}"):
                if self.http.get(cand, self.key).status == 200:
                    url = cand
                    break
            if not url:
                return "UNKNOWN", "", ""
        r = self.http.get(url, self.key)
        j = r.json()
        st = ""
        if isinstance(j, dict):
            for k in ("status", "jobStatus", "state", "workflowStatus"):
                if j.get(k):
                    st = str(j[k]).strip().upper()
                    break
            if not st and isinstance(j.get("job"), dict):
                st = str(j["job"].get("status") or "").strip().upper()
        return (st or "UNKNOWN"), url, r.text

    # ---- geocode / hazard jobs (platform geohaz)
    def _geohaz_job(self, edm_name: str, portfolio_id: str, body: list) -> tuple:
        url = f"https://{self.host}/riskmodeler/v1/portfolios/{portfolio_id}/geohaz?datasource={edm_name}"
        r = self.http.post(url, self.key, body, headers=self.rd.rg_headers())
        jid = ""
        if r.ok:
            j = r.json()
            jid = (g(j, "id") or g(j, "jobId") or g(j, "workflowId")) if isinstance(j, dict) else ""
            if not jid and r.header("Location"):
                jid = r.header("Location").rstrip("/").split("/")[-1]
        return jid, r.text

    def submit_geocode_job(self, edm_name, portfolio_id, engine_type, version, skip_prev) -> tuple:
        return self._geohaz_job(edm_name, portfolio_id, [{
            "name": "geocode", "type": "geocode", "engineType": engine_type, "version": version,
            "layerOptions": {"skipPrevGeocoded": bool(skip_prev), "aggregateTriggerEnabled": False, "geoLicenseType": "0"}}])

    def submit_hazard_job(self, edm_name, portfolio_id, layer, engine_type, version) -> tuple:
        return self._geohaz_job(edm_name, portfolio_id, [{
            "name": layer, "type": "hazard", "engineType": engine_type, "version": version,
            "layerOptions": {"skipPrevHazard": False, "overrideUserDef": False}}])

    def check_geohaz_status(self, job_id: str, cached_url: str = "") -> tuple:
        url = cached_url
        if not url:
            for cand in (f"https://{self.host}/platform/geohaz/v1/jobs/{job_id}", f"https://{self.host}/riskmodeler/v1/workflows/{job_id}",
                         f"https://{self.host}/platform/v1/workflows/{job_id}"):
                if self.http.get(cand, self.key).status == 200:
                    url = cand
                    break
            if not url:
                return "UNKNOWN", "", ""
        r = self.http.get(url, self.key)
        j = r.json()
        st = str((j.get("status") or j.get("jobStatus") or "") if isinstance(j, dict) else "").upper()
        return (st or "UNKNOWN"), url, r.text


# ---------------------------------------------------------------------------------------------- reconcile
def reconcile(expected: list, accounts: list) -> dict:
    """Compare the file with what RMS reports per account number. -> {'rows': [...], 'summary': {...}}."""
    by_num = {}
    for a in accounts:
        by_num.setdefault(g(a, "accountNumber").strip().lower(), []).append(a)
    rows = []
    for e in expected:
        hits = by_num.get(e["ACCNTNUM"].lower(), [])
        hit = max(hits, key=lambda h: to_num(h.get("accountId")) or 0) if hits else None
        rms_locs = int(to_num(hit.get("locationsCount")) or 0) if hit else 0
        rms_tiv = to_num(hit.get("totalTIV")) if hit else None
        if not hit:
            status = "ACCOUNT NOT IN RMS"
        elif rms_locs == e["Locations in file"]:
            status = "OK"
        elif rms_locs < e["Locations in file"]:
            status = f"MISSING {e['Locations in file'] - rms_locs} LOCATION(S)"
        else:
            status = f"RMS HAS {rms_locs - e['Locations in file']} MORE (EDM may already hold earlier imports)"
        rows.append({"ACCNTNUM": e["ACCNTNUM"], "RMS account ID": g(hit, "accountId") if hit else "",
                     "Locations in file": e["Locations in file"], "Locations in RMS": rms_locs if hit else None,
                     "TIV in file": e["TIV in file"], "TIV in RMS": rms_tiv, "Status": status,
                     "Duplicate account number in EDM": len(hits) > 1})
    ok = sum(1 for r in rows if r["Status"] == "OK")
    return {"rows": rows, "summary": {
        "accounts_expected": len(rows), "accounts_ok": ok, "accounts_missing": sum(1 for r in rows if r["Status"] == "ACCOUNT NOT IN RMS"),
        "locations_expected": sum(r["Locations in file"] for r in rows),
        "locations_in_rms": sum(r["Locations in RMS"] or 0 for r in rows), "all_ok": bool(rows) and ok == len(rows)}}


# ---------------------------------------------------------------------------------------------- the state machine
def new_state(*, edm_name: str, portfolio_name: str, portfolio_number: str, currency: str = "USD", allow_existing: bool = False,
              analysis: Optional[dict] = None, geocode: bool = False, hazard_layers: Optional[list] = None,
              skip_prev_geocoded: bool = True, engine_type: str = GEOHAZ_DEFAULTS["engine_type"],
              engine_version: str = GEOHAZ_DEFAULTS["engine_version"], file_names: Optional[dict] = None) -> dict:
    return {
        "id": datetime.now().strftime("%Y%m%d_%H%M%S"), "started": datetime.now().isoformat(timespec="seconds"), "finished": "",
        "stage": "edm", "edm_name": edm_name.strip(), "portfolio_name": portfolio_name.strip(),
        "portfolio_number": portfolio_number.strip()[:20], "currency": currency, "allow_existing": allow_existing,
        "analysis": analysis or {}, "file_names": file_names or {}, "geocode": bool(geocode), "hazard_layers": list(hazard_layers or []),
        "skip_prev_geocoded": skip_prev_geocoded, "engine_type": engine_type, "engine_version": engine_version,
        "exposure_id": "", "edm_submitted": False, "edm_t0": 0.0, "portfolio_id": "", "portfolio_requested": False,
        "portfolio_t0": 0.0, "not_before": 0.0, "folder_id": "", "job_id": "", "job_status": "", "job_status_url": "",
        "job_raw": "", "unknown_ticks": 0, "import_t0": 0.0, "recon": {}, "geo": {}, "haz": [], "haz_idx": 0, "geo_summary": [],
        "waiting": "", "error": "", "failed_stage": "", "log": []}


def _log(s: dict, msg: str) -> None:
    s["log"].append(f"{datetime.now():%H:%M:%S}  {msg}")
    del s["log"][:-300]


def _fail(s: dict, msg: str, clock: Callable) -> None:
    if s["stage"] != "failed":
        s["failed_stage"] = s["stage"]
    s["stage"], s["error"], s["finished"] = "failed", msg, datetime.now().isoformat(timespec="seconds")
    _log(s, "FAILED: " + msg)


def _next(s: dict, stage: str) -> None:
    s["stage"], s["waiting"] = stage, ""


def _st_edm(api: ImportApi, s: dict, files: dict, clock: Callable) -> None:
    eid = api.resolve_exposure_id(s["edm_name"])
    if not s["edm_submitted"]:
        if eid:
            if not s["allow_existing"]:
                return _fail(s, f"An EDM called '{s['edm_name']}' already exists. Choose another name, or tick 'import into an existing EDM'.", clock)
            s["exposure_id"] = eid
            _log(s, f"Using the existing EDM (exposureId {eid}) - the files will be added to it")
            return _next(s, "portfolio")
        r = api.create_edm_request(s["edm_name"])
        if r.status != 409 and not r.ok:
            return _fail(s, f"RMS refused the EDM create request (HTTP {r.status}): {r.text[:400]}", clock)
        s["edm_submitted"], s["edm_t0"] = True, clock()
        _log(s, f"EDM '{s['edm_name']}' requested (HTTP {r.status}); waiting for RMS to build it")
        return None
    if eid:
        s["exposure_id"] = eid
        _log(s, f"EDM ready (exposureId {eid})")
        return _next(s, "portfolio")
    waited = clock() - s["edm_t0"]
    s["waiting"] = f"Building the EDM in RMS - {int(waited) // 60}:{int(waited) % 60:02d} elapsed"
    if waited > EDM_WAIT_MAX:
        return _fail(s, f"RMS accepted the EDM request but it never became findable (waited {EDM_WAIT_MAX // 60} minutes).", clock)
    return None


def _st_portfolio(api: ImportApi, s: dict, files: dict, clock: Callable) -> None:
    wanted_name, wanted_num = s["portfolio_name"].lower(), s["portfolio_number"].lower()
    hit = next((p for p in api.rd.list_portfolios(s["exposure_id"])
                if g(p, "portfolioName").lower() == wanted_name or (wanted_num and g(p, "portfolioNumber").lower() == wanted_num)), None)
    if hit:
        s["portfolio_id"] = g(hit, "portfolioId") or g(hit, "id")
        s["not_before"] = clock() + 3
        _log(s, f"Portfolio ready (portfolioId {s['portfolio_id']})")
        return _next(s, "upload")
    if not s["portfolio_requested"]:
        r = api.create_portfolio_request(s["exposure_id"], s["portfolio_name"], s["portfolio_number"])
        if not r.ok:
            return _fail(s, f"RMS refused the portfolio create request (HTTP {r.status}): {r.text[:400]}", clock)
        j = r.json()
        pid = (g(j, "portfolioId") or g(j, "id")) if isinstance(j, dict) else ""
        s["portfolio_requested"], s["portfolio_t0"] = True, clock()
        if pid:
            s["portfolio_id"], s["not_before"] = pid, clock() + 3
            _log(s, f"Portfolio created (portfolioId {pid})")
            return _next(s, "upload")
        _log(s, "Portfolio requested; waiting for it to appear")
        return None
    if clock() - s["portfolio_t0"] > PORTFOLIO_WAIT_MAX:
        return _fail(s, "The portfolio was requested but did not appear.", clock)
    return None


def _st_upload(api: ImportApi, s: dict, files: dict, clock: Callable) -> None:
    if clock() < s.get("not_before", 0):
        return None
    ok, folder_id, acc_up, loc_up, err = api.create_import_folder()
    if not ok:
        return _fail(s, "Could not create the import folder. " + err, clock)
    for label, detail, key in (("ACC", acc_up, "acc"), ("LOC", loc_up, "loc")):
        up_ok, up_err = api.upload_file(detail, files[key])
        _log(s, f"{label} upload: {'OK' if up_ok else up_err}")
        if not up_ok:
            return _fail(s, f"The {label} file could not be uploaded. {up_err}", clock)
    job_id, raw = api.submit_import_job(folder_id, s["exposure_id"], s["portfolio_id"], s["currency"])
    if not job_id:
        return _fail(s, f"The import job was not accepted: {raw[:500]}", clock)
    s.update(folder_id=folder_id, job_id=job_id, import_t0=clock())
    _log(s, f"Import job submitted (jobId {job_id})")
    return _next(s, "import")


def _st_import(api: ImportApi, s: dict, files: dict, clock: Callable) -> None:
    status, url, raw = api.check_job_status(s["job_id"], s["job_status_url"])
    s["job_status"], s["job_status_url"], s["job_raw"] = status, url, (raw or "")[:20000]
    s["waiting"] = f"Import job {s['job_id']}: {status}"
    if status in IMPORT_OK:
        _log(s, f"Import finished ({status})")
        return _next(s, "verify")
    if status in IMPORT_BAD:
        return _fail(s, f"The import job ended as {status}. {s['job_raw'][:600]}", clock)
    s["unknown_ticks"] = s["unknown_ticks"] + 1 if status == "UNKNOWN" else 0
    if s["unknown_ticks"] >= 3:                                              # no readable status: trust what is in RMS
        accounts, _err = api.rd.list_accounts(s["exposure_id"])
        if accounts and reconcile(files["expected"], accounts)["summary"]["all_ok"]:
            _log(s, "RMS reports no status for the job, but every account and location is present - treating it as finished")
            return _next(s, "verify")
    if clock() - s["import_t0"] > IMPORT_WAIT_MAX:
        return _fail(s, f"The import job did not finish within {IMPORT_WAIT_MAX // 60} minutes (last status {status}).", clock)
    return None


def _st_verify(api: ImportApi, s: dict, files: dict, clock: Callable) -> None:
    accounts, err = api.rd.list_accounts(s["exposure_id"])
    if err:
        _log(s, f"Could not read the accounts back from RMS: {err}")
    s["recon"] = reconcile(files["expected"], accounts)
    sm = s["recon"]["summary"]
    _log(s, f"Verified: {sm['accounts_ok']} of {sm['accounts_expected']} account(s) match; "
            f"{sm['locations_in_rms']:,} of {sm['locations_expected']:,} location(s) in RMS")
    if s["geocode"]:
        return _next(s, "geocode")
    if s["hazard_layers"]:
        return _next(s, "hazard")
    return _finish(s)


def _finish(s: dict) -> None:
    s["stage"], s["waiting"], s["finished"] = "done", "", datetime.now().isoformat(timespec="seconds")
    _log(s, "Done")


def _poll_job(api: ImportApi, s: dict, job: dict, clock: Callable, what: str):
    status, url, raw = api.check_geohaz_status(job["job_id"], job.get("status_url", ""))
    job["status"], job["status_url"] = status, url
    s["waiting"] = f"{what}: {status}"
    if status in JOB_TERMINAL:
        _log(s, f"{what} ended: {status}")
        return status in JOB_SUCCESS
    if clock() - job.get("t0", clock()) > JOB_WAIT_MAX:
        _fail(s, f"{what} did not finish within 4 hours.", clock)
        return False
    return None


def _st_geocode(api: ImportApi, s: dict, files: dict, clock: Callable) -> None:
    geo = s["geo"]
    if not geo.get("job_id"):
        jid, raw = api.submit_geocode_job(s["edm_name"], s["portfolio_id"], s["engine_type"], s["engine_version"],
                                          s["skip_prev_geocoded"])
        if not jid:
            return _fail(s, f"The geocode job was not accepted: {raw[:500]}", clock)
        geo.update(job_id=jid, t0=clock(), status="SUBMITTED")
        _log(s, f"Geocode job submitted (jobId {jid})")
        return None
    res = _poll_job(api, s, geo, clock, "Geocode")
    if res is True:
        _next(s, "hazard" if s["hazard_layers"] else "summary")
    elif res is False and s["stage"] != "failed":
        _fail(s, f"The geocode job ended as {geo['status']}.", clock)
    return None


def _st_hazard(api: ImportApi, s: dict, files: dict, clock: Callable) -> None:
    if s["haz_idx"] >= len(s["hazard_layers"]):
        return _next(s, "summary") if s["geocode"] else _finish(s)
    layer = s["hazard_layers"][s["haz_idx"]]
    if len(s["haz"]) <= s["haz_idx"]:
        jid, raw = api.submit_hazard_job(s["edm_name"], s["portfolio_id"], layer, s["engine_type"], s["engine_version"])
        if not jid:
            return _fail(s, f"The '{layer}' hazard job was not accepted: {raw[:500]}", clock)
        s["haz"].append({"layer": layer, "job_id": jid, "t0": clock(), "status": "SUBMITTED"})
        _log(s, f"Hazard job '{layer}' submitted (jobId {jid})")
        return None
    job = s["haz"][s["haz_idx"]]
    res = _poll_job(api, s, job, clock, f"Hazard '{layer}'")
    if res is True:
        s["haz_idx"] += 1
    elif res is False and s["stage"] != "failed":
        _fail(s, f"The '{layer}' hazard job ended as {job['status']}.", clock)
    return None


def _st_summary(api: ImportApi, s: dict, files: dict, clock: Callable) -> None:
    items, err = api.rd.list_locations(s["exposure_id"], max_rows=250_000)
    lm = location_map(items)
    counts = {}
    for d in lm.values():
        code = d.get("Geo Resolution Code") or "unknown"
        counts[code] = counts.get(code, 0) + 1
    s["geo_summary"] = [{"Geo resolution code": k, "Locations": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])]
    _log(s, f"Geocode summary read for {len(lm):,} location(s)" + (f" ({err})" if err else ""))
    return _finish(s)


_HANDLERS = {"edm": _st_edm, "portfolio": _st_portfolio, "upload": _st_upload, "import": _st_import, "verify": _st_verify,
             "geocode": _st_geocode, "hazard": _st_hazard, "summary": _st_summary}
STAGE_LABELS = [("edm", "Create the EDM"), ("portfolio", "Create the portfolio"), ("upload", "Upload ACC + LOC"),
                ("import", "RMS import job"), ("verify", "Verify accounts and locations"), ("geocode", "Geocode (optional)"),
                ("hazard", "Hazard (optional)"), ("summary", "Geocode summary"), ("done", "Report")]


def advance(api: ImportApi, state: dict, files: dict, clock: Callable = time.time) -> dict:
    """One step of work. files = {'acc': bytes, 'loc': bytes, 'expected': [...]}."""
    if state["stage"] in ("done", "failed"):
        return state
    try:
        _HANDLERS[state["stage"]](api, state, files, clock)
    except Exception as exc:                                                  # noqa: BLE001
        _fail(state, f"Unexpected error in step '{state['stage']}': {type(exc).__name__}: {redact(exc, api.key)}", clock)
    return state


# ---------------------------------------------------------------------------------------------- the report
def build_report(state: dict, analysis: dict) -> dict:
    """The import report as {sheet name: DataFrame}."""
    sm = (state.get("recon") or {}).get("summary") or {}
    summary = [
        ("Run id", state["id"]), ("Started", state["started"]), ("Finished", state.get("finished", "")),
        ("Outcome", "FAILED - " + state["error"] if state["stage"] == "failed" else
         ("Complete" if state["stage"] == "done" else f"In progress ({state['stage']})")),
        ("EDM name", state["edm_name"]), ("EDM exposureId", state.get("exposure_id", "")),
        ("Portfolio", f"{state['portfolio_name']} (id {state.get('portfolio_id', '')})"),
        ("Import job id", state.get("job_id", "")), ("Import job status", state.get("job_status", "")),
        ("ACC file", state["file_names"].get("acc", "")), ("LOC file", state["file_names"].get("loc", "")),
        ("ACC rows", analysis.get("acc_rows")), ("LOC rows", analysis.get("loc_rows")),
        ("Accounts expected / OK in RMS", f"{sm.get('accounts_expected', '')} / {sm.get('accounts_ok', '')}"),
        ("Locations expected / in RMS", f"{sm.get('locations_expected', '')} / {sm.get('locations_in_rms', '')}"),
        ("Geocode run", "yes" if state["geocode"] else "no"),
        ("Hazard layers", ", ".join(state["hazard_layers"]) or "none")]
    jobs = [{"Job": "Import", "Job id": state.get("job_id", ""), "Status": state.get("job_status", "")}]
    if state["geocode"]:
        jobs.append({"Job": "Geocode", "Job id": state["geo"].get("job_id", ""), "Status": state["geo"].get("status", "")})
    for h in state["haz"]:
        jobs.append({"Job": f"Hazard: {h['layer']}", "Job id": h["job_id"], "Status": h["status"]})
    raw_tbl = pd.DataFrame()
    if state.get("job_raw"):
        try:
            raw_tbl = flatten([json.loads(state["job_raw"])], [])
            raw_tbl = raw_tbl.T.reset_index()
            raw_tbl.columns = ["Field", "Value"]
        except (ValueError, TypeError):
            raw_tbl = pd.DataFrame({"Field": ["raw response"], "Value": [state["job_raw"][:3000]]})
    control = pd.DataFrame(analysis.get("tiv_by_peril") or [])
    if analysis.get("premium") is not None:
        control = pd.concat([control, pd.DataFrame([{"Peril prefix": "BLANPREAMT (premium)", "Total": analysis["premium"]}])],
                            ignore_index=True)
    issues = [{"Level": "ERROR", "Message": m} for m in analysis.get("errors", [])] + \
             [{"Level": "WARNING", "Message": m} for m in analysis.get("warnings", [])]
    return {"Summary": pd.DataFrame(summary, columns=["Item", "Value"]),
            "Per account": pd.DataFrame((state.get("recon") or {}).get("rows") or []),
            "Control totals": control, "File checks": pd.DataFrame(issues, columns=["Level", "Message"]),
            "Jobs": pd.DataFrame(jobs), "Import job response": raw_tbl, "Geocode summary": pd.DataFrame(state.get("geo_summary") or []),
            "Log": pd.DataFrame({"Log": state["log"]})}
