"""Saving each result to disk (in addition to the download buttons). Keys are never written."""
from __future__ import annotations

import io
import json
import os
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Optional

from .config import env_lookup
from .exports import slug

SHARE_DEFAULT = "/mnt/from-posit/content/rms-controller"
_SECRET_WORDS = ("key", "token", "secret", "authorization", "password")


def _writable(root: Path) -> bool:
    try:
        root.mkdir(parents=True, exist_ok=True)
        probe = root / f".probe{os.getpid()}"
        probe.write_bytes(b"x")
        probe.unlink()
        return True
    except OSError:
        return False


def scrub(obj):
    """Drop anything that looks like a credential from a dict before it is written to disk."""
    if isinstance(obj, dict):
        return {k: scrub(v) for k, v in obj.items() if not any(w in str(k).lower() for w in _SECRET_WORDS)}
    if isinstance(obj, (list, tuple)):
        return [scrub(v) for v in obj]
    return obj


class Saver:
    def __init__(self, roots: list):
        self.candidates = [Path(r) for r in roots]
        self.roots = [r for r in self.candidates if _writable(r)]

    @classmethod
    def from_env(cls) -> "Saver":
        explicit = env_lookup("RC_SAVE_DIR")[0].strip()
        roots = [explicit] if explicit else [SHARE_DEFAULT]
        roots.append(str(Path.home() / ".rms_controller" / "saved"))
        return cls(roots)

    @property
    def label(self) -> str:
        return ", ".join(str(r) for r in self.roots) or "(no writable folder - use the download buttons)"

    def save(self, feature: str, label: str, files: dict, info: Optional[dict] = None) -> dict:
        """Write files into <root>/<feature>/<timestamp>_<label>/ on every writable root. -> {'folders': [...], 'error': ''}."""
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        sub = Path(slug(feature, 30)) / f"{stamp}_{slug(label, 50)}"
        done, errors = [], []
        payload = dict(files)
        payload["run_info.json"] = json.dumps(scrub({"feature": feature, "label": label, "saved": stamp, **(info or {})}),
                                              indent=2, default=str).encode("utf-8")
        for root in self.roots:
            try:
                d = root / sub
                d.mkdir(parents=True, exist_ok=True)
                for name, data in payload.items():
                    (d / _safe_name(name)).write_bytes(
                        data if isinstance(data, (bytes, bytearray)) else str(data).encode("utf-8"))
                done.append(str(d))
            except OSError as exc:
                errors.append(f"{root}: {exc}")
        return {"folders": done, "error": "; ".join(errors) if not done else ""}

    def list_runs(self, limit: int = 300) -> list:
        """Saved runs on the first root that has any, newest first."""
        found = {}
        for root in self.roots:
            if not root.exists():
                continue
            for feat in sorted(p for p in root.iterdir() if p.is_dir()):
                for run in feat.iterdir():
                    if run.is_dir():
                        key = (feat.name, run.name)
                        if key not in found:
                            found[key] = {"feature": feat.name, "run": run.name, "path": str(run),
                                          "files": sorted(f.name for f in run.iterdir() if f.is_file())}
        return sorted(found.values(), key=lambda r: r["run"], reverse=True)[:limit]

    def latest_file(self, feature: str, name: str) -> Optional[bytes]:
        """The newest saved copy of a file (for example the Remetica template), or None."""
        for run in self.list_runs():
            if run["feature"] == slug(feature, 30) and _safe_name(name) in run["files"]:
                data = self.read(run["path"], name)
                if data is not None:
                    return data
        return None

    def read(self, run_path: str, name: str) -> Optional[bytes]:
        p = Path(run_path) / _safe_name(name)
        try:
            return p.read_bytes()
        except OSError:
            return None

    def zip_run(self, run_path: str) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(Path(run_path).iterdir()):
                if f.is_file():
                    z.write(f, f.name)
        return buf.getvalue()


def _safe_name(name: str) -> str:
    """A file name with no folders in it, keeping the extension."""
    base = Path(str(name)).name
    stem, dot, ext = base.rpartition(".")
    if not dot:
        return slug(base, 120)
    return f"{slug(stem, 110)}.{slug(ext, 8)}"
