"""Input boundary. Keep local facts and fingerprints, never archive a wire story body."""

import hashlib
import json
import re
from urllib.parse import urlsplit, urlunsplit

from . import rules

VERSION = "news.1"
MAX_MS = 253402300799999
HOUR = 3_600_000
DAY = 24 * HOUR
KINDS = {"schedule", "release", "story", "health", "clock"}
SOURCES = {"fed", "bls", "fred", "reuters", "manual", "official", "ap", "sec", "bea", "system"}


def require(check, reason):
    if not check:
        raise ValueError(reason)


def number(value, name="timestamp", maximum=MAX_MS):
    require(type(value) is int and 0 <= value <= maximum, name)
    return value


def string(value, name, limit=256, empty=False):
    require(
        isinstance(value, str)
        and len(value) <= limit
        and (empty or value.strip())
        and not any(ord(ch) < 32 for ch in value),
        name,
    )
    return value


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def decode(line):
    def pairs(items):
        out = dict(items)
        require(len(out) == len(items), "duplicate JSON key")
        return out

    def invalid(_):
        raise ValueError("use strings for decimal values")

    require(len(line) <= 65536, "oversized record")
    return json.loads(line, object_pairs_hook=pairs, parse_float=invalid, parse_constant=invalid)


def link(url):
    string(url, "url", 2048)
    u = urlsplit(url)
    require(
        u.scheme == "https" and u.hostname and not u.username and not u.password,
        "expected public HTTPS URL",
    )
    return urlunsplit(("https", u.netloc.lower(), u.path.rstrip("/"), "", ""))


def prepare(raw):
    require(
        isinstance(raw, dict)
        and set(raw)
        <= {"receipt_id", "recv_ms", "source", "kind", "payload", "checkpoint", "available_ms"},
        "envelope",
    )
    item = decode(encode(raw))
    string(item.get("receipt_id"), "receipt_id")
    now = number(item.get("recv_ms"))
    require(number(item.setdefault("available_ms", now)) >= now, "availability before receipt")
    kind = item.get("kind")
    source = item.get("source")
    require(
        isinstance(kind, str) and kind in KINDS and isinstance(source, str) and source in SOURCES,
        "kind/source",
    )
    p = item.get("payload")
    require(isinstance(p, dict), "payload")
    if "checkpoint" in item:
        cp = item["checkpoint"]
        require(
            isinstance(cp, dict) and source == "reuters" and kind in {"story", "health"}, "checkpoint"
        )
        require(cp.get("node") in ("east", "west"), "node")
        for key in ("seq", "stream_us") if cp.get("seq") is not None else ("stream_us",):
            number(cp.get(key), key, 2**63 - 1)
    if "published_ms" in p:
        number(p["published_ms"])
    if "url" in p:
        link(p["url"])
    if "uid" in p:
        string(p["uid"], "uid", 1024)
    if kind == "story":
        require(source not in {"system", "fred"}, "story source")
        require(
            set(p)
            <= {
                "uid",
                "text",
                "url",
                "published_ms",
                "operation",
                "cid",
                "rev",
                "stream_us",
                "backfill",
                "origin_id",
                "language",
                "occurred_ms",
                "period",
            },
            "story fields",
        )
        string(p.get("uid"), "uid", 1024)
        number(p.get("published_ms"))
        op = p.setdefault("operation", "CREATE")
        require(op in ("CREATE", "UPDATE", "DELETE"), "operation")
        text = p.pop("text", None)
        require(
            isinstance(text, str) and len(text) <= 4096 and (op == "DELETE" or text.strip()),
            "story text",
        )
        for key in ("rev", "cid", "origin_id", "language", "period"):
            if key in p:
                string(p[key], key, 512, empty=key in ("cid", "rev"))
        if "occurred_ms" in p:
            number(p["occurred_ms"])
        if "stream_us" in p:
            number(p["stream_us"], "stream_us", 2**63 - 1)
        require(type(p.get("backfill", False)) is bool, "backfill")
        p["text_hash"] = digest(text)
        p["language"] = p.get("language") or (
            "zh" if re.search("[一-鿿]", text) else "en" if text.isascii() else "und"
        )
        p["classification"] = rules.classify(text, source) if op != "DELETE" else None
    elif kind == "health":
        require(
            set(p)
            <= {
                "status",
                "feed",
                "reason",
                "ttl_ms",
                "retry_ms",
                "validators",
                "url",
                "count",
                "node",
                "coverage_until",
            },
            "health fields",
        )
        require(p.get("status") in ("ok", "down", "gap", "recovering", "partial"), "health status")
        string(p.setdefault("feed", source), "feed")
        require(p["feed"].split(".")[0] == source, "health source mismatch")
        for key in ("ttl_ms", "retry_ms", "count"):
            if key in p:
                number(p[key], key)
        for key in ("node", "coverage_until"):
            if key in p:
                string(p[key], key, 64)
        if "validators" in p:
            require(isinstance(p["validators"], dict), "validators")
            for key, value in p["validators"].items():
                require(key in {"If-None-Match", "If-Modified-Since"}, "validator key")
                string(value, "validator", 512)
        if "reason" in p:
            string(p["reason"], "reason", 512, empty=True)
    elif kind == "clock":
        require(source == "system" and set(p) == {"horizon_ms"}, "clock")
        number(p["horizon_ms"], "horizon_ms", DAY)
    if kind in {"schedule", "release"}:
        # Persist the ordering policy so historical audits keep the original decisions.
        item["calendar_order"] = 2
    item["schema"] = VERSION
    item["rules"] = rules.RULE_VERSION
    return item


def decision(outcome, reason, *, event=None, fact=None, disposition="LOCAL"):
    return {
        "outcome": outcome,
        "reason": reason,
        "event_id": event,
        "fact": fact,
        "disposition": disposition,
    }
