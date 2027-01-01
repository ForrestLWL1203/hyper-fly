"""Lossless cold storage for large, acknowledged live decision records.

The chain hashes the original UTF-8 JSON. Keep both command references visible
to SQLite so a long-lived plan can still find its dispatch and result by index.
"""

from base64 import b64decode, b64encode
from contextlib import closing
from functools import lru_cache
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import zlib

from fly.model import check, integer
from fly.sqlite_tx import immediate

AGE_MS = 30 * 86_400_000
BATCH_SIZE = 16
_MAX_BYTES = 2 * 1024 * 1024
_PENDING = f"""length(CAST(payload AS BLOB)) BETWEEN 2048 AND {_MAX_BYTES}
               AND json_type(payload,'$._fly_log') IS NULL"""
_ERROR = "CORRUPT_DECISION_LOG"


def install(db):
    """Keep candidate selection bounded even after years of archived frames."""
    db.execute(
        f"CREATE INDEX IF NOT EXISTS pending_log_archive ON decision_log(batch) WHERE {_PENDING}"
    )


def _envelope(row, text, data):
    from fly.store import _digest, _json

    item = {"_fly_log": dict(v=1, body=data, digest=_digest(text))}
    if "request_id" in row:
        item["request_id"] = row["request_id"]
    if "result" in row:
        item["result"] = dict(command_id=row["result"]["command_id"])
    return _json(item)


def expand(payload):
    """Return the exact chain input. Reject damaged streams and stale index keys."""
    return expand_record(payload)[0]


def expand_record(payload):
    """Return the original text and any JSON already parsed to verify an archive.

    Leave plain text unparsed so callers can check the chain and skip records
    before a history boundary without decoding those frames.
    """
    check(isinstance(payload, str), _ERROR)
    if '"_fly_log"' not in payload:
        return payload, None
    try:
        item = json.loads(payload)
        if "_fly_log" not in item:
            return payload, item
        data = item["_fly_log"]["body"]
        check(len(data) <= 2 * _MAX_BYTES, _ERROR)
        compressed = b64decode(data, validate=True)
        check(b64encode(compressed).decode("ascii") == data, _ERROR)
        decoder = zlib.decompressobj()
        raw = decoder.decompress(compressed, _MAX_BYTES + 1)
        check(decoder.eof and not decoder.unused_data and len(raw) <= _MAX_BYTES, _ERROR)
        text = raw.decode("utf-8")
        row = json.loads(text)
        check(isinstance(row, dict) and "_fly_log" not in row, _ERROR)
        check(_envelope(row, text, data) == payload, _ERROR)
        return text, row
    except (KeyError, TypeError, ValueError, RecursionError, zlib.error) as exc:
        raise ValueError(_ERROR) from exc


def _boundary(db, session, now):
    from fly.decision import history_scope
    from .retention import confirmed_state

    _, cp = confirmed_state(db, session)
    committed = min(now, integer(cp["now"]))
    root = Path(db.execute("PRAGMA database_list").fetchone()[2]).parent
    # An explicit analysis reset can retire older frames early. It cannot
    # bypass the recorder's acknowledgement or the committed clock.
    _, retained = history_scope.boundary(db, root, session)
    cutoff = max(committed - AGE_MS, min(committed, retained))
    return cp["recorder"]["previous"]["batch"], cutoff


@lru_cache(maxsize=32)
def _scan(session, device, inode):
    # Only a performance hint. An incompressible prefix stays byte-for-byte
    # unchanged. Recheck it on restart instead of adding a durable cursor.
    return SimpleNamespace(after=0)


def _rows(db, after, confirmed, limit):
    # Seek the first pending records, NOT the first old ones. If the first
    # eligible record is young, stop there instead of scanning every hot row.
    return db.execute(
        f"""SELECT d.batch,d.payload,d.chain,b.recv_ms,
             (SELECT chain FROM decision_log WHERE batch<d.batch ORDER BY batch DESC LIMIT 1)
        FROM decision_log d INDEXED BY pending_log_archive LEFT JOIN batches b ON b.id=d.batch
        WHERE d.batch>? AND d.batch<? AND {_PENDING} ORDER BY d.batch LIMIT ?""",
        (after, confirmed, limit),
    )


def _compress(db, session, after, confirmed, cutoff):
    from fly.store import _digest, _json

    chosen = []
    size = 0
    for record in _rows(db, after, confirmed, BATCH_SIZE):
        batch, text, chain, received, prior = record
        if integer(received) >= cutoff:
            break
        raw = text.encode("utf-8")
        size += len(raw)
        if size > _MAX_BYTES:
            break
        check(_digest(_json([prior or "", batch, text])) == chain, _ERROR)
        row = json.loads(text)
        check(isinstance(row, dict) and "_fly_log" not in row, _ERROR)
        if integer(row.get("transition", {}).get("at_ms", received)) >= cutoff:
            break
        if "frame" in row:
            frame = row["frame"]
            check(frame["session"] == session and frame["cut"]["batch"] == batch, _ERROR)
        data = b64encode(zlib.compress(raw, level=6)).decode("ascii")
        body = _envelope(row, text, data)
        check(expand(body) == text, _ERROR)
        chosen.append((record, body if len(body.encode("utf-8")) < len(raw) else None))
    return chosen


def maintain(out, *, session, now_ms):
    """Compress one bounded slice off-lock and recheck under a brief writer lock."""
    from fly.store import _COMPACT_ID

    now = integer(now_ms)
    path = Path(out) / "paper.sqlite"
    if now <= AGE_MS or not path.is_file():
        return 0
    info = path.stat()
    check(
        not path.is_symlink() and not path.parent.is_symlink() and info.st_nlink == 1, "UNSAFE_JOURNAL"
    )
    uri = path.resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=0, isolation_level=None)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN")
        if (
            db.execute("PRAGMA application_id").fetchone() != (_COMPACT_ID,)
            or db.execute("PRAGMA user_version").fetchone() != (2,)
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='pending_log_archive'"
            ).fetchone()
        ):
            return 0
        confirmed, cutoff = _boundary(db, session, now)
        scan = _scan(session, info.st_dev, info.st_ino)
        after = scan.after
        chosen = _compress(db, session, after, confirmed, cutoff)
        if not chosen:
            return 0
        changes = [(record, body) for record, body in chosen if body is not None]
        if not changes:
            scan.after = chosen[-1][0][0]
            return 0
        db.rollback()
        with immediate(db, attempts=1):
            current, latest = _boundary(db, session, now)
            check(current >= confirmed and latest >= cutoff, "DECISION_BOUNDARY_REVERSED")
            if list(_rows(db, after, confirmed, len(chosen))) != [record for record, _ in chosen]:
                return 0
            for record, body in changes:
                updated = db.execute(
                    "UPDATE decision_log SET payload=? WHERE batch=? AND chain=?",
                    (body, record[0], record[2]),
                )
                check(updated.rowcount == 1, "DECISION_LOG_CHANGED")
        if len(changes) < len(chosen):
            scan.after = chosen[-1][0][0]
        return len(changes)
