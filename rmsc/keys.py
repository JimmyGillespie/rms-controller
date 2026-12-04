"""Saved API keys: encrypted on the server, one file per user, only when the user asks for it.

Where a key comes from, in order:  1) an environment variable (Posit Connect: the Vars tab)  2) the saved copy  3) typed into the box.

How a saved key is protected
  * It is encrypted (Fernet: AES-128-CBC + HMAC) before it is written, so the file is unreadable without the encryption key.
  * The encryption key comes from RC_KEYS_SECRET if that is set (best: it lives in the Vars tab, not next to the file). If it is not set,
    a random key file is created next to the saved keys; that stops casual reading of the file but NOT someone who can read the whole
    folder, and the screen says so.
  * One file per user (Posit Connect user name), so people do not see each other's keys.
Keys are never written anywhere else: not to logs, exports or saved results.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
from typing import Optional

try:
    from cryptography.fernet import Fernet, InvalidToken
except Exception:                                                              # noqa: BLE001
    Fernet = None
    InvalidToken = Exception

from .config import clean_key

NAMES = ("LI_API_KEY", "RISKDATA_API_KEY")


def user_from_headers(headers) -> str:
    """The Posit Connect user name from the request headers (RStudio-Connect-Credentials), or '' when not running there."""
    try:
        raw = ""
        for k in (headers or {}):
            if str(k).lower() == "rstudio-connect-credentials":
                raw = headers[k]
        user = json.loads(raw).get("user", "") if raw else ""
        return str(user).strip()
    except Exception:                                                          # noqa: BLE001
        return ""


class KeyStore:
    def __init__(self, folder: Optional[Path], secret: str = ""):
        self.dir = Path(folder) / "_keys" if folder else None
        self.secret = (secret or "").strip()

    @property
    def available(self) -> bool:
        return Fernet is not None and self.dir is not None

    @property
    def protection(self) -> str:
        return "encrypted with the RC_KEYS_SECRET you set" if self.secret else \
            "encrypted with a key file kept next to it (set RC_KEYS_SECRET in the Vars tab for stronger protection)"

    # ------------------------------------------------------------------------------------------ internals
    def _fernet(self):
        if self.secret:
            raw = hashlib.pbkdf2_hmac("sha256", self.secret.encode("utf-8"), b"rms-controller-keys", 200_000, 32)
            return Fernet(base64.urlsafe_b64encode(raw))
        self.dir.mkdir(parents=True, exist_ok=True)
        master = self.dir / ".master"
        if not master.exists():
            master.write_bytes(base64.urlsafe_b64encode(os.urandom(32)))
            try:
                master.chmod(0o600)
            except OSError:
                pass
        return Fernet(master.read_bytes().strip())

    def _file(self, user: str) -> Path:
        return self.dir / (hashlib.sha256((user or "shared").encode("utf-8")).hexdigest()[:24] + ".enc")

    # ------------------------------------------------------------------------------------------ public
    def load(self, user: str) -> dict:
        """-> {name: key}. Empty if nothing is saved or it cannot be decrypted (for example RC_KEYS_SECRET was changed)."""
        if not self.available:
            return {}
        f = self._file(user)
        try:
            data = json.loads(self._fernet().decrypt(f.read_bytes()).decode("utf-8"))
        except (OSError, InvalidToken, ValueError):
            return {}
        return {k: clean_key(v) for k, v in data.items() if k in NAMES and clean_key(v)}

    def save(self, user: str, keys: dict) -> tuple:
        """Merge keys into the user's saved set. -> (ok, message)."""
        if not self.available:
            return False, "Saving keys needs the 'cryptography' package and a writable save folder."
        merged = self.load(user)
        merged.update({k: clean_key(v) for k, v in keys.items() if k in NAMES and clean_key(v)})
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            f = self._file(user)
            f.write_bytes(self._fernet().encrypt(json.dumps(merged).encode("utf-8")))
            try:
                f.chmod(0o600)
            except OSError:
                pass
            return True, ""
        except OSError as exc:
            return False, f"Could not write the saved keys: {exc}"

    def forget(self, user: str, name: Optional[str] = None) -> None:
        """Delete one saved key, or all of them."""
        if not self.available:
            return
        if name:
            left = {k: v for k, v in self.load(user).items() if k != name}
            if left:
                self.save_replace(user, left)
                return
        try:
            self._file(user).unlink()
        except OSError:
            pass

    def save_replace(self, user: str, keys: dict) -> None:
        try:
            self._file(user).write_bytes(self._fernet().encrypt(json.dumps(keys).encode("utf-8")))
        except OSError:
            pass
