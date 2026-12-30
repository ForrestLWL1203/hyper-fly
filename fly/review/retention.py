"""Roll up expired model review *proposals*, preserving claims and active prompts.

Live calls reach reviews_v1 only after model.call has settled, then history.commit
validates both the claim and the answer. Keep the two latest committed windows for
the current proposal and its adjacent baseline, even in a long idle session.
"""

from contextlib import closing
import sqlite3

from fly.market.model import canonical, digest
from fly.model import check, integer
from fly.replay import load_json
from fly.sqlite_tx import configure_connection, immediate
from . import history
from .protocol import parse_reply

RETENTION_MS = 30 * 86_400_000
BATCH_SIZE = 16
_DDL = """CREATE TABLE IF NOT EXISTS review_totals_v1(
    session TEXT PRIMARY KEY, payload TEXT NOT NULL, checksum TEXT NOT NULL
)"""
_ROWS = """
    SELECT r.end_ms,r.recorded_ms,r.request_id,r.brief,r.request,r.reply
    FROM reviews_v1 r
    WHERE r.session=?1 AND r.end_ms<?2 AND r.recorded_ms<?2
    AND r.end_ms < (
        SELECT end_ms FROM reviews_v1 WHERE session=?1 ORDER BY end_ms DESC LIMIT 1 OFFSET 1
    )
    AND EXISTS (
        SELECT 1 FROM attempts_v1 a
        WHERE a.session=r.session AND a.end_ms=r.end_ms AND a.request_id='review-' || r.request_id
    )
    ORDER BY r.end_ms LIMIT ?3
"""


def _empty():
    return dict(
        archived=0,
        payload_bytes=0,
        last_end_ms=0,
        actions=dict(KEEP=0, TRY=0, REVERT=0),
        assessments=dict(UNVERIFIED=0, IMPROVED=0, MIXED=0, WORSE=0),
    )


def _read(db, session):
    if "review_totals_v1" not in history._tables(db):
        return _empty()
    row = db.execute(
        "SELECT payload, checksum FROM review_totals_v1 WHERE session=?", (session,)
    ).fetchone()
    if not row:
        return _empty()
    raw, checksum = row
    check(digest([session, raw]) == checksum, "CORRUPT_REVIEW_TOTALS")
    return load_json(raw)


def totals(out, *, session):
    """Only the archived subset. Never count proposals as actual prompt activations."""
    path = history._path(out)
    if not path.is_file():
        return _empty()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
        return _read(db, session)


def _validate(session, now_ms, row):
    end, recorded, rid, body, request, raw = row
    try:
        brief = load_json(body)
        call = load_json(request)
        answer = parse_reply(raw, review_id=rid)
        check(
            brief["session"] == session
            and brief["preview"] is False
            and integer(brief["start_ms"]) < integer(end) == integer(brief["end_ms"])
            and integer(recorded) >= end
            and call["id"] == rid
            and call["binding"]["brief"] == digest(brief)
            and call["message_hash"] == digest(call["messages"]),
            "CORRUPT_REVIEW_DETAIL",
        )
        expires = history.expires(brief)
        check(recorded < expires, "CORRUPT_REVIEW_DETAIL")
    except (KeyError, ValueError, TypeError, RecursionError, ArithmeticError):
        raise ValueError("CORRUPT_REVIEW_DETAIL") from None
    return answer if expires <= now_ms else None


def maintain(out, *, session, now_ms):
    """Retire at most one batch. No creation of absent journals, no expense writes."""
    cutoff = integer(now_ms) - RETENTION_MS
    path = history._path(out)
    if cutoff <= 0 or not path.is_file():
        return 0
    check(
        not path.is_symlink() and not path.parent.is_symlink() and path.stat().st_nlink == 1,
        "UNSAFE_REVIEW_HISTORY",
    )
    uri = path.resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=0.2)) as db:
        if not {"reviews_v1", "attempts_v1"} <= history._tables(db):
            return 0
        # Hashing large prompts holds no writer lock. Re-select the exact rows
        # under the lock before modifying either details or the running totals.
        params = (session, cutoff, BATCH_SIZE)
        rows = db.execute(_ROWS, params).fetchall()
        if not rows:
            return 0
        validated = []
        for row in rows:
            answer = _validate(session, now_ms, row)
            if answer:
                size = sum(len(text.encode("utf-8")) for text in row[3:])
                validated.append((row[0], row[2], answer, size))
        if not validated:
            return 0
        configure_connection(db, busy_timeout_ms=200)
        with immediate(db, attempts=1):
            if db.execute(_ROWS, params).fetchall() != rows:
                return 0
            running = _read(db, session)
            for end, rid, answer, size in validated:
                removed = db.execute(
                    "DELETE FROM reviews_v1 WHERE session=? AND end_ms=? AND request_id=?",
                    (session, end, rid),
                )
                check(removed.rowcount == 1, "REVIEW_DETAIL_CHANGED")
                running["actions"][answer["action"]] += 1
                running["assessments"][answer["assessment"]] += 1
                running["archived"] += 1
                running["last_end_ms"] = max(running["last_end_ms"], end)
                running["payload_bytes"] += size
            db.execute(_DDL)
            raw = canonical(running)
            written = db.execute(
                """INSERT INTO review_totals_v1(session,payload,checksum) VALUES(?,?,?)
                   ON CONFLICT(session) DO UPDATE
                   SET payload=excluded.payload, checksum=excluded.checksum""",
                (session, raw, digest([session, raw])),
            )
            check(written.rowcount == 1, "REVIEW_TOTALS_NOT_WRITTEN")
            return len(validated)
