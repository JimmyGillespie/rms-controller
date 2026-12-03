"""PLT files and the Remetica input file - the rules from Get PLT.py, as pure functions.

  * the PLT is saved exactly as RMS returns it (plus an analysis_id column, as the script did);
  * AAL = sum of perspvalue over EVERY PLT row / simulationPeriods (the row count only if RMS gave no simulationPeriods);
  * the Remetica file keeps rows with perspvalue > 0.01, sorted by eventid, with eventID = periodid * 10,000 + eventid, duplicates of that
    eventID removed (first kept), columns PeriodId, eventID, Loss (2 dp), Peril, OriginalEventId, sorted by PeriodId.

The one risk in that encoding: when an RMS event id is 10,000 or more, different (period, event) pairs can produce the same eventID and the
duplicate removal then drops real events. The default stays as in the script, but the result says how many rows and how much loss were
dropped, and the multiplier is a setting.
"""
from __future__ import annotations

import re
from typing import Optional

import pandas as pd

from .config import PLT_FILE_PREFIX, PLT_FILE_SUFFIX, REMETICA_EVENT_MULTIPLIER, REMETICA_MIN_LOSS

REQUIRED = {"periodid", "eventid", "perspvalue"}


def base_name(resource: str, prefix: str = PLT_FILE_PREFIX, suffix: str = PLT_FILE_SUFFIX) -> str:
    """'2512_22_AT_[Resource_Name]_WS' (parts that are blank are left out)."""
    clean = re.sub(r"[^A-Za-z0-9._-]+", "_", str(resource or "")).strip("_") or "analysis"
    return "_".join(p for p in (prefix.strip("_ "), clean, suffix.strip("_ ")) if p)


def peril_code(plt: pd.DataFrame) -> str:
    return str(plt["peril.code"].iloc[0]) if "peril.code" in plt.columns and len(plt) else "Unknown"


def summarise(plt: pd.DataFrame, simulation_periods: Optional[int]) -> dict:
    """Row count, loss sum, simulation periods and AAL for a PLT."""
    loss = pd.to_numeric(plt["perspvalue"], errors="coerce") if "perspvalue" in plt.columns else pd.Series(dtype=float)
    total = float(loss.sum())
    sp = int(simulation_periods) if simulation_periods else None
    used = sp if sp else len(plt)
    return {"num_rows": int(len(plt)), "loss_sum": total, "simulation_periods": sp, "AAL": (total / used) if used > 0 else 0.0,
            "aal_note": "" if sp else "RMS returned no simulationPeriods, so the row count was used - the AAL is not reliable"}


def to_remetica(plt: pd.DataFrame, min_loss: float = REMETICA_MIN_LOSS, multiplier: int = REMETICA_EVENT_MULTIPLIER) -> tuple:
    """-> (Remetica DataFrame or None, info dict). info has rows_kept, duplicates_removed, loss_dropped, max_event_id, collision_risk, error."""
    info = {"rows_kept": 0, "duplicates_removed": 0, "loss_dropped": 0.0, "max_event_id": None, "collision_risk": False, "error": ""}
    if not REQUIRED.issubset(plt.columns):
        info["error"] = "The PLT has no " + ", ".join(sorted(REQUIRED - set(plt.columns))) + " column, so no Remetica file was made."
        return None, info
    d = plt.copy()
    d["perspvalue"] = pd.to_numeric(d["perspvalue"], errors="coerce")
    d["periodid"] = pd.to_numeric(d["periodid"], errors="coerce")
    d["eventid"] = pd.to_numeric(d["eventid"], errors="coerce")
    d = d[d["perspvalue"] > min_loss].dropna(subset=["periodid", "eventid"])
    d = d.sort_values(by="eventid", kind="stable").reset_index(drop=True)
    info["max_event_id"] = int(d["eventid"].max()) if len(d) else None
    d["eventID"] = (d["periodid"] * multiplier + d["eventid"]).astype("int64")
    before = len(d)
    dup = d.duplicated(subset=["eventID"], keep="first")
    info["duplicates_removed"] = int(dup.sum())
    info["loss_dropped"] = float(d.loc[dup, "perspvalue"].sum())
    d = d[~dup]
    info["rows_kept"] = int(len(d))
    info["collision_risk"] = bool(info["max_event_id"] is not None and info["max_event_id"] >= multiplier)
    out = pd.DataFrame({"PeriodId": d["periodid"].astype("int64"), "eventID": d["eventID"], "Loss": d["perspvalue"].round(2),
                        "Peril": peril_code(plt), "OriginalEventId": d["eventid"].astype("int64")})
    out = out.sort_values(by="PeriodId", kind="stable").reset_index(drop=True)
    info["before_dedupe"] = before
    return out, info
