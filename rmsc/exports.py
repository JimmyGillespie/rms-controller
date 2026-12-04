"""Files for download / saving: CSV, Excel, ZIP, the ELT checks and the Remetica mapping."""
from __future__ import annotations

import hashlib
import io
import re
import zipfile
from datetime import datetime
import pandas as pd
from openpyxl.styles import Font


def csv_bytes(df: pd.DataFrame, bom: bool = True) -> bytes:
    return df.to_csv(index=False).encode("utf-8-sig" if bom else "utf-8")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_sheet(name: str, used: set) -> str:
    base = re.sub(r"[\[\]\*\?/\\:]", "-", str(name)).strip()[:31] or "Sheet"
    n, cand = 2, base
    while cand.lower() in used:
        suffix = f" ({n})"
        cand = base[:31 - len(suffix)] + suffix
        n += 1
    used.add(cand.lower())
    return cand


def _xl_text(v):
    """A text value starting with = + - @ would run as a formula in Excel; keep it as text."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@") and len(v) > 1:
        return "'" + v
    return v


def xlsx_bytes(sheets: dict) -> bytes:
    """{sheet name: DataFrame} -> .xlsx (header bold, frozen, widths fitted). Empty frames are skipped."""
    buf = io.BytesIO()
    used: set = set()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        wrote = False
        for name, df in sheets.items():
            if df is None or not isinstance(df, pd.DataFrame):
                continue
            df = df.copy()
            for c in df.columns:
                if df[c].dtype == object:
                    df[c] = df[c].map(_xl_text)
            sn = _safe_sheet(name, used)
            df.to_excel(xw, sheet_name=sn, index=False)
            ws = xw.sheets[sn]
            ws.freeze_panes = "A2"
            for i, c in enumerate(df.columns, 1):
                width = min(max(10, len(str(c)) + 2, int(df[c].astype(str).str.len().head(500).max() or 0) + 2 if len(df) else 0), 50)
                ws.column_dimensions[ws.cell(1, i).column_letter].width = width
                ws.cell(1, i).font = Font(bold=True)
            wrote = True
        if not wrote:
            pd.DataFrame({"info": ["no data"]}).to_excel(xw, sheet_name="Empty", index=False)
    return buf.getvalue()


def zip_bytes(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data if isinstance(data, (bytes, bytearray)) else str(data))
    return buf.getvalue()


def stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def slug(s: str, n: int = 60) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(s or "")).strip("_")[:n] or "x"


# ---------------------------------------------------------------------------------------------- ELT
def elt_checks(df: pd.DataFrame) -> dict:
    """Quick facts about an ELT, including the average annual loss rebuilt from it (sum of rate x mean loss)."""
    if df is None or df.empty:
        return {"rows": 0, "events": 0, "total_rate": None, "aal_from_elt": None, "max_event_loss": None}
    rate = pd.to_numeric(df.get("rate"), errors="coerce")
    loss = pd.to_numeric(df.get("positionValue"), errors="coerce")
    aal = float((rate * loss).sum()) if rate is not None and loss is not None else None
    return {"rows": int(len(df)), "events": int(df["eventId"].nunique()) if "eventId" in df else None,
            "total_rate": float(rate.sum()) if rate is not None else None, "aal_from_elt": aal,
            "max_event_loss": float(loss.max()) if loss is not None else None}
