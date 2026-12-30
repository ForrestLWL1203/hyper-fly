"""Only save allowlisted connection metadata. SSH key setup is an explicit operation."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading

DATA = Path(__file__).resolve().parents[1] / "data"
_lock = threading.RLock()


def load():
    with _lock:
        try:
            return json.loads((DATA / "targets.json").read_text())
        except FileNotFoundError:
            return []


def get(tid):
    return next((row for row in load() if row["id"] == tid), None)


def _write(rows):
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=DATA, delete=False) as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    os.replace(f.name, DATA / "targets.json")


def save(cfg, *, prepared=False):
    with _lock:
        old = get(cfg.id)
        row = cfg.public()
        if prepared and old:
            for k in ("app_dir", "port", "domain", "dash_user"):
                row[k] = old[k]
        _write([t for t in load() if t["id"] != cfg.id] + [row])


def remove(tid):
    with _lock:
        _write([t for t in load() if t["id"] != tid])


def ensure_key(cfg):
    folder = DATA / "keys"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = folder / cfg.id
    if not key.exists():
        subprocess.run(
            [
                "ssh-keygen",
                "-q",
                "-t",
                "ed25519",
                "-f",
                str(key),
                "-C",
                "hyper-fly-" + cfg.id,
                "-N",
                "",
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
    pub = subprocess.run(
        ["ssh-keygen", "-y", "-P", "", "-f", str(key)],
        capture_output=True,
        check=True,
        text=True,
        timeout=10,
    ).stdout.strip()
    return str(key), pub
