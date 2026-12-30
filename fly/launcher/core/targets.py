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
        if cfg.mode == "vps":
            pin = (old or {}).get("host_fingerprint") or cfg.host_fingerprint
            if pin:
                row["host_fingerprint"] = pin
        if prepared and old:
            for k in ("app_dir", "port", "domain", "dash_user"):
                row[k] = old[k]
        _write([t for t in load() if t["id"] != cfg.id] + [row])


def remove(tid):
    with _lock:
        _write([t for t in load() if t["id"] != tid])


def host_file(cfg):
    """Launcher-specific known_hosts, also used by the generated SSH tunnel."""
    return DATA / "hosts" / cfg.id


HOST_CHANGED = "VPS 主机密钥已变更，请确认服务器是否重装或更换"


def check_host(cfg, key, *, remember=False):
    """Check before authentication and persist only after a successful login."""
    host = cfg.host if cfg.ssh_port == 22 else f"[{cfg.host}]:{cfg.ssh_port}"
    record = f"{host} {key.get_name()} {key.get_base64()}\n"
    path = host_file(cfg)
    with _lock:
        if remember and not os.path.lexists(path):
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(fd, "w", encoding="ascii") as f:
                    f.write(record)
            except FileExistsError:
                pass
        if os.path.lexists(path) and (
            path.is_symlink() or not path.is_file() or path.read_text(encoding="ascii") != record
        ):
            raise ValueError(HOST_CHANGED)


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
