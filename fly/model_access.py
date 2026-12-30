"""Shared loader and private files for one independently deployed paper engine."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import re
import stat
from tempfile import NamedTemporaryFile

from fly.credentials import KEYS
from fly.model import check, keys
from fly.replay import load_json
from fly.strategies import STRATEGIES


def read(path, *, secret=False):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or info.st_mode & (0o077 if secret else 0o022)
            or not 0 < info.st_size <= 16_384
        ):
            raise ValueError
        return os.read(fd, info.st_size).decode("utf-8")
    finally:
        os.close(fd)


def runtime_config(root):
    try:
        settings = load_json(read(root.parent / "runtime.json"))
    except FileNotFoundError:
        if (root / "costs.sqlite").exists():
            raise ValueError("MISSING_RUNTIME_CONFIG")
        settings = {"mode": "mock"}
    keys(settings, "mode", "provider config strategy")
    initial = settings.get("strategy", "conservative")
    check(initial in STRATEGIES, "STRATEGY_MISMATCH")
    if settings["mode"] == "mock":
        keys(settings, "mode", "strategy")
    else:
        provider = settings.get("provider")
        check(
            settings["mode"] == "api" and isinstance(provider, str) and provider in KEYS,
            "INVALID_PROVIDER",
        )
    if "config" in settings:
        name = settings["config"]
        check(isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9_-]+\.toml", name), "INVALID_CATALOG")
        path = root.parent / name
        check(path.is_file() and not path.is_symlink(), "INVALID_CATALOG")
    return settings


@contextmanager
def locked(root, *, shared=False):
    """Never hold this lock over a network call or while running a trading session."""
    check(not root.is_symlink() and not root.parent.is_symlink(), "INVALID_SESSION_DIRECTORY")
    path = root.parent / ".connections.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+b") as handle:
        info = os.fstat(fd)
        check(
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid(),
            "INVALID_LOCK",
        )
        fcntl.flock(handle, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield


def write(path, value):
    if not isinstance(value, str):
        value = json.dumps(value, separators=(",", ":"))
    # Validate any existing private file before replacing it, including broken links.
    try:
        read(path, secret=path.name != "runtime.json")
    except FileNotFoundError:
        pass
    with NamedTemporaryFile(dir=path.parent, mode="wb", delete=False) as tmp:
        try:
            os.fchmod(tmp.fileno(), 0o600)
            tmp.write(value.encode("utf-8"))
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            try:
                os.unlink(tmp.name)
            except FileNotFoundError:
                pass


def provider_key(root, provider):
    value = read(root.parent / f"{provider}.key", secret=True).rstrip("\r\n")
    check(value and value.isascii() and value.isprintable() and " " not in value, "INVALID_KEY")
    return value


def identity(profile, secret):
    binding = "\0".join((profile.provider, profile.model, secret)).encode()
    return profile.provider + ":" + hashlib.sha256(binding).hexdigest()


def proof_path(root, provider):
    # The directory marks a managed provider, even if its receipt goes missing.
    folder = root.parent / f".{provider}.verification"
    check(not folder.is_symlink(), "INVALID_VERIFICATION")
    if folder.exists():
        info = folder.stat()
        check(
            stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            "INVALID_VERIFICATION",
        )
    return folder / "receipt.json"


def verification(root, provider, ref):
    path = proof_path(root, provider)
    try:
        records = load_json(read(path, secret=True))
    except FileNotFoundError:
        return None
    check(isinstance(records, list) and 1 <= len(records) <= 2, "INVALID_VERIFICATION")
    for record in records:
        keys(record, "ref at verified")
        check(
            type(record["at"]) is int
            and 0 < record["at"] < 2**53
            and type(record["verified"]) is bool
            and isinstance(record["ref"], str),
            "INVALID_VERIFICATION",
        )
        if record["ref"] == ref:
            return record
    return None


def loaded_ref(root, profile, secret):
    ref = identity(profile, secret)
    # Operator-provisioned legacy credentials keep their existing boot path.
    if proof_path(root, profile.provider).parent.exists():
        record = verification(root, profile.provider, ref)
        check(record and record["verified"], "MODEL_VERIFICATION_REQUIRED")
    return ref
