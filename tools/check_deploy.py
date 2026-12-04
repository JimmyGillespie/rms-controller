"""Run in the folder you are about to deploy:  python tools/check_deploy.py [folder]
Fails if anything manifest.json lists is missing or changed. 'No such file or directory: requirements.txt' on Posit Connect means the deployed
folder did not have requirements.txt at its TOP level (usually the ZIP was unpacked, or pushed, one folder too high)."""
import hashlib
import json
import sys
from pathlib import Path

root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent
mf = root / "manifest.json"
if not mf.exists():
    nested = [p.parent for p in root.glob("*/manifest.json")]
    sys.exit(f"No manifest.json in {root}." + (f" It is one level down, in {nested[0]}: deploy THAT folder, not this one." if nested else ""))
m = json.loads(mf.read_text(encoding="utf-8"))
missing = [f for f in m["files"] if not (root / f).exists()]
changed = [f for f, v in m["files"].items() if (root / f).exists() and hashlib.md5((root / f).read_bytes()).hexdigest() != v["checksum"]]
entry = m["metadata"]["entrypoint"] + ".py"
if missing or changed or not (root / entry).exists():
    print("MISSING:", missing or "none")
    print("CHANGED since the manifest was made (run tools/make_manifest.py):", changed or "none")
    sys.exit(1)
print(f"OK - {len(m['files'])} files present and matching; entrypoint {entry}; requirements.txt at the top level: {(root / 'requirements.txt').exists()}")
