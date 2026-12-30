"""Project Launcher storage, operation results and job events onto web/app.jsx."""

from .core.model import UNITS
from .core import source_access


def _fields(row, *names):
    # A legacy target file or future service must not smuggle nested metadata
    # through an otherwise valid scalar display field.
    return {k: row[k] for k in names if type(row.get(k)) in (str, int, bool)}


def target(row):
    result = _fields(row, "id", "mode", "name", "app_dir", "port")
    if row.get("mode") == "vps":
        # These values populate the remote setup form, including the key
        # path generated during SSH preparation. Never return credentials.
        result.update(
            _fields(
                row,
                "host",
                "user",
                "ssh_port",
                "host_fingerprint",
                "key_path",
                "domain",
                "dash_user",
            )
        )
    return result


def status(row):
    result = _fields(row, "ok", "runtimeMode", "dashboardHttp")
    for group in ("services", "versions"):
        if group in row:
            result[group] = _fields(row[group], *UNITS)
    if result.get("services", {}).get("dashboard") == "active":
        result.update(_fields(row, "url"))
    if row.get("tunnel"):
        result.update(_fields(row, "tunnel"))
    return result


def audit(row):
    result = _fields(row, "ok", "installed", "runtimeActive", "ready")
    result["checks"] = [
        _fields(check, "title", "status", "detail") for check in row.get("checks", ())
    ]
    key = row.get("deployKey")
    if (
        result.get("ready") is False
        and isinstance(key, dict)
        and source_access.is_public_key(key.get("publicKey"))
    ):
        # This link is opened by the operator. Never forward a remote URL.
        result["deployKey"] = dict(publicKey=key["publicKey"], url=source_access.KEY_URL)
    return result


def detail(row):
    return _fields(row, "ok", "detail")


def event(row):
    """Keep the queue's complete internal history independent of SSE replay."""
    if not row:
        return None
    kind = row.get("type")
    if kind == "begin":
        return dict(type=kind, steps=[_fields(s, "id", "title") for s in row["steps"]])
    if kind == "step":
        return _fields(row, "type", "id", "status", "error")
    if kind == "log":
        return _fields(row, "type", "line")
    if kind == "end":
        result = _fields(row, "type", "ok", "phase")
        if row["ok"]:
            result["artifacts"] = _fields(row["artifacts"], "targetId")
        else:
            result.update(_fields(row, "error"))
        return result
    return None
