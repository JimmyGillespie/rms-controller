"""Selecting analyses (by name / ID / EDM / peril / date) and deleting them safely."""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

import pandas as pd

from .config import DEFAULT_PROTECTED_IDS, DEFAULT_PROTECTED_NAMES
from .riskdata import RiskData, sort_newest


def parse_ids(text: str) -> list:
    """Numbers pasted in any layout (commas, spaces, new lines, semicolons) -> unique IDs in order."""
    seen, out = set(), []
    for tok in re.split(r"[\s,;]+", text or ""):
        tok = tok.strip()
        if tok.isdigit() and tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def parse_lines(text: str) -> list:
    return [ln.strip() for ln in (text or "").splitlines() if ln.strip()]


def _col(df, name):
    return df[name].astype(str) if name in df.columns else pd.Series("", index=df.index)


def name_mask(df: pd.DataFrame, terms: list, mode: str = "contains") -> pd.Series:
    names = _col(df, "analysisName")
    if not terms:
        return pd.Series(False, index=df.index)
    mask = pd.Series(False, index=df.index)
    for t in terms:
        if mode == "exact":
            mask |= names.str.lower().eq(t.lower())
        elif mode == "starts with":
            mask |= names.str.lower().str.startswith(t.lower())
        elif mode == "regex":
            mask |= names.str.contains(t, regex=True, case=False, na=False)
        else:
            mask |= names.str.contains(t, regex=False, case=False, na=False)
    return mask


def select_analyses(df: pd.DataFrame, *, terms=None, mode="contains", ids=None, edms=None, perils=None, users=None,
                    created_from=None, created_to=None, include_groups=True) -> pd.DataFrame:
    """Selection = (name matches OR ID listed) when either is given, narrowed by the other filters (AND)."""
    if df is None or df.empty:
        return pd.DataFrame() if df is None else df
    terms, ids = terms or [], ids or []
    if terms or ids:
        mask = name_mask(df, terms, mode)
        if ids:
            idset = {str(i) for i in ids}
            mask |= _col(df, "analysisId").isin(idset) | _col(df, "appAnalysisId").isin(idset)
    else:
        mask = pd.Series(True, index=df.index)
    if edms:
        mask &= _col(df, "exposureName").isin(list(edms))
    if perils:
        mask &= _col(df, "peril").isin(list(perils))
    if users:
        mask &= _col(df, "username").isin(list(users))
    if "created" in df.columns:
        if created_from is not None:
            mask &= df["created"] >= pd.Timestamp(created_from)
        if created_to is not None:
            mask &= df["created"] < (pd.Timestamp(created_to) + pd.Timedelta(days=1))
    if not include_groups and "isGroup" in df.columns:
        mask &= ~df["isGroup"].astype(str).str.lower().eq("true")
    return df[mask].copy()


def protected_mask(df: pd.DataFrame, protected_ids=None, protected_names=None) -> pd.Series:
    pid = {str(i) for i in (DEFAULT_PROTECTED_IDS if protected_ids is None else protected_ids)}
    pn = {str(n).lower() for n in (DEFAULT_PROTECTED_NAMES if protected_names is None else protected_names)}
    return (_col(df, "analysisId").isin(pid) | _col(df, "appAnalysisId").isin(pid)
            | _col(df, "analysisName").str.lower().isin(pn))


VERIFY_RETRIES = 2


def _verdict(status: int) -> str:
    """As Delete_analysis.txt: 404 / 410 = gone; 200 = still there; anything else = cannot tell."""
    if status in (404, 410):
        return "gone"
    if status == 200:
        return "present"
    return f"unknown({status})"


def _delete_one(rd: RiskData, kind: str, rid: str, verify: bool) -> dict:
    """One delete (analysis or EDM) and, optionally, a read-back. kind = 'analysis' | 'edm'."""
    getter = (lambda: rd.http.get(f"{rd.base}/analyses/{rid}", rd.key)) if kind == "analysis" else (lambda: rd.get_exposure(rid))
    try:
        r = rd.delete_analysis(rid) if kind == "analysis" else rd.delete_exposure(rid)
    except Exception as exc:                                                  # noqa: BLE001
        return {"id": rid, "http": 0, "result": "FAILED", "message": f"delete error: {type(exc).__name__}: {exc}"[:200]}
    if r.status not in (200, 202, 204):
        return {"id": rid, "http": r.status, "result": "FAILED", "message": (r.text or f"HTTP {r.status}")[:200]}
    row = {"id": rid, "http": r.status, "result": "accepted", "message": "delete accepted" + (" (queued in RMS)" if r.status == 202 else "")}
    if not verify:
        return row
    if r.status == 202:
        rd.http.pause(2)
    v = _verdict(getter().status)
    tries = 0
    while v.startswith("unknown") and tries < VERIFY_RETRIES:
        rd.http.pause(1)
        v = _verdict(getter().status)
        tries += 1
    if v == "gone":
        row.update(result="deleted", message="confirmed gone")
    elif v == "present":
        row["message"] = "accepted, but still readable - RMS may still be working through the delete; check again shortly"
    else:
        row["message"] = f"accepted, could not confirm ({v})"
    return row


def run_deletes(rd: RiskData, ids: list, kind: str = "analysis", progress: Optional[Callable[[float, str], None]] = None,
                verify: bool = True, workers: int = 4) -> pd.DataFrame:
    """Delete analyses (kind='analysis') or EDMs (kind='edm'), one DELETE each - the method in your working scripts - a few at a time.
    result: 'deleted' (confirmed gone), 'accepted' (RMS accepted it but it is not confirmed gone yet), 'FAILED'. -> log DataFrame."""
    ids = list(dict.fromkeys(str(i) for i in ids))
    rd.rg_headers()                                   # look the resource group up once, before the threads start
    rows, done = [], 0
    with ThreadPoolExecutor(max_workers=max(1, min(workers, 8))) as pool:
        for row in pool.map(lambda i: _delete_one(rd, kind, i, verify), ids):
            rows.append(row)
            done += 1
            if progress and (done % 3 == 0 or done == len(ids)):
                progress(done / max(len(ids), 1), f"{done:,} of {len(ids):,} done")
    log = pd.DataFrame(rows).rename(columns={"id": "analysisId" if kind == "analysis" else "exposureId"})
    log["verified_gone"] = log["result"].eq("deleted")
    return log


# ---------------------------------------------------------------------------------------------- EDMs
def select_edms(df: pd.DataFrame, terms=None, mode="contains", ids=None) -> pd.DataFrame:
    """EDMs whose name matches OR whose exposureId is listed."""
    if df is None or df.empty:
        return pd.DataFrame() if df is None else df
    names = _col(df, "exposureName")
    mask = pd.Series(False, index=df.index)
    for t in terms or []:
        if mode == "exact":
            mask |= names.str.lower().eq(t.lower())
        elif mode == "starts with":
            mask |= names.str.lower().str.startswith(t.lower())
        elif mode == "regex":
            mask |= names.str.contains(t, regex=True, case=False, na=False)
        else:
            mask |= names.str.contains(t, regex=False, case=False, na=False)
    if ids:
        mask |= _col(df, "exposureId").isin({str(i) for i in ids})
    return df[mask].copy()


# ---------------------------------------------------------------------------------------------- the layouts your macros / scripts wrote
ANALYSIS_MACRO_COLUMNS = [
    "analysisId", "appAnalysisId", "analysisName", "createDate (Date)", "createDate (Time)", "description", "sourceRdmName",
    "analysisRegroupType", "exposureResourceName", "exposureResourceType", "engineVersion", "groupType", "cedantName", "lobName",
    "exposureResourceId", "exposureName", "jobId", "jobGuid", "isGroup", "modelProfile.id", "modelProfile.code", "modelProfile.name",
    "outputProfile.id", "outputProfile.code", "outputProfile.name", "engineType", "peril", "subPeril", "region", "mode", "username"]
EDM_MACRO_COLUMNS = [("ExposureID", ("exposureId", "id")), ("ExposureName", ("exposureName", "name")), ("ServerID", ("serverId",)),
                     ("CreatedAt", ("createdAt", "createDate")), ("UpdatedAt", ("updatedAt",))]


def analyses_macro_layout(df: pd.DataFrame) -> pd.DataFrame:
    """The column layout of GetAllAnalysis.py / the VBA 'Data' sheet: createDate split into date and time, fixed column order."""
    out = pd.DataFrame(index=df.index)
    cd = df["createDate"].astype(str) if "createDate" in df.columns else pd.Series("", index=df.index)
    parts = cd.str.split("T", n=1, expand=True)
    date = parts[0] if 0 in parts.columns else pd.Series("", index=df.index)
    time_ = parts[1].str[:8] if 1 in parts.columns else pd.Series("", index=df.index)
    for c in ANALYSIS_MACRO_COLUMNS:
        if c == "createDate (Date)":
            out[c] = date.where(cd.str.len() > 0, "")
        elif c == "createDate (Time)":
            out[c] = time_.fillna("")
        else:
            out[c] = df[c] if c in df.columns else ""
    return out.fillna("").reset_index(drop=True)


def edms_macro_layout(df: pd.DataFrame) -> pd.DataFrame:
    """The column layout of Py_GetEDM.txt (edm_inventory_*.csv)."""
    out = pd.DataFrame(index=df.index)
    for label, keys in EDM_MACRO_COLUMNS:
        src = next((k for k in keys if k in df.columns), None)
        out[label] = df[src] if src else ""
    return out.fillna("").reset_index(drop=True)


# ---------------------------------------------------------------------------------------------- the shared analyses list
SEARCH_COLS = ("analysisId", "appAnalysisId", "analysisName", "exposureName", "peril", "username")


def with_search_column(df: pd.DataFrame) -> pd.DataFrame:
    """Adds one lower-case text column ('_search') so a search box is a single fast string match instead of six per keystroke."""
    if df is None or df.empty:
        return df
    hay = pd.Series("", index=df.index)
    for c in SEARCH_COLS:
        if c in df.columns:
            hay = hay + " " + df[c].astype(str).str.lower()
    return df.assign(_search=hay)


def search(df: pd.DataFrame, text: str) -> pd.DataFrame:
    text = (text or "").strip().lower()
    if not text or df is None or df.empty or "_search" not in df.columns:
        return df
    return df[df["_search"].str.contains(re.escape(text), na=False)]


def merge_new(base: pd.DataFrame, new_items_df: pd.DataFrame) -> pd.DataFrame:
    """Newly read analyses on top of the held list: no duplicates (the new row wins), newest first."""
    both = pd.concat([new_items_df, base], ignore_index=True)
    both = both.drop_duplicates("analysisId", keep="first")
    return with_search_column(sort_newest(both.drop(columns=["_search"], errors="ignore")))
