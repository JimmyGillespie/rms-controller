
"""Write manifest.json (md5 of every deploy file) for Posit Connect:  python tools/make_manifest.py   (run in the project folder, after copying files in)"""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INCLUDE = ["streamlit_app.py", "requirements.txt"] + sorted(str(p.relative_to(ROOT)).replace("\\", "/") for p in (ROOT / "rmsc").rglob("*.py"))
manifest = {"version": 1, "locale": "English_United Kingdom.1252", "metadata": {"appmode": "python-streamlit", "entrypoint": "streamlit_app"},
            "python": {"version": "3.11.9", "package_manager": {"name": "pip", "version": "21.3.1", "package_file": "requirements.txt"}},
            "files": {f: {"checksum": hashlib.md5((ROOT / f).read_bytes()).hexdigest()} for f in INCLUDE},
            "environment": {"image": "amtprdacrk8s01.azurecr.io/content-pro-krb-r4.3.1-p3.11.9-q1.5.57-ubuntu2204:posit-connect-pkg-resources-fix.latest"}}
(ROOT / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
print(f"manifest.json written: {len(INCLUDE)} files")
