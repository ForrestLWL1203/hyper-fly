"""Verified review starting points. Never used to restore trading authority."""

from hashlib import sha256
import json
import zlib

from fly.model import check

HOUR = 3_600_000
_LIMIT = 64 * 1024 * 1024
DDL = """CREATE TABLE IF NOT EXISTS review_cuts (
    batch INTEGER PRIMARY KEY REFERENCES batches,
    visible_ms INTEGER NOT NULL, packed BLOB NOT NULL, checksum TEXT NOT NULL
)"""


def install(db):
    from fly.runtime import closed_archive, log_archive

    db.execute(DDL)
    closed_archive.install(db)
    log_archive.install(db)
    db.execute("CREATE INDEX IF NOT EXISTS review_times ON review_cuts(visible_ms,batch)")
    db.execute(
        "CREATE INDEX IF NOT EXISTS review_requests ON decision_log(json_extract(payload,'$.request_id'),batch)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS review_responses ON decision_log(json_extract(payload,'$.result.command_id'),batch)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS dispatched ON decision_log(batch) WHERE json_extract(payload,'$.request_id') IS NOT NULL"
    )
    legacy = not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_pins'"
    ).fetchone()
    db.execute("""CREATE TABLE IF NOT EXISTS journal_seal(
        id INTEGER PRIMARY KEY CHECK(id=1), batch INTEGER REFERENCES review_cuts(batch),
        cursor INTEGER, removed INTEGER, inputs INTEGER, checksum TEXT
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS market_key_batches ON market_keys(batch,ordinal)")
    # Do not remove the original payload of a key referenced again in another batch.
    db.execute(
        "CREATE TABLE IF NOT EXISTS market_pins(batch INTEGER PRIMARY KEY REFERENCES batches, legacy INTEGER)"
    )
    # Older writers did not track duplicate keys. Protect the whole legacy prefix.
    if legacy and db.execute("SELECT MAX(id) FROM batches").fetchone()[0] > 1:
        db.execute("INSERT INTO market_pins SELECT MAX(id),1 FROM batches")


def _proof(db, batch, visible, packed):
    (state_hash,) = db.execute("SELECT state_hash FROM batches WHERE id=?", (batch,)).fetchone()
    return sha256(f"{batch}/{visible}/{state_hash}/".encode() + packed).hexdigest()


def _facts(db, batch, state, cp):
    from fly.runtime.log_archive import expand

    # Store just the dispatch and response that explain the surviving plan.
    # A delayed execution may refer to a replaced or expired resting order.
    ids = set()
    if state.plan:
        ids = {
            o.command_id
            for o in state.orders.values()
            if o.plan_id == state.plan.plan_id and o.origin in ("AI", "REPLACE") and o.action == "OPEN"
        }
    if cp.get("in_flight"):
        ids.add(cp["in_flight"]["command_id"])
    latest = db.execute(
        "SELECT batch,payload FROM decision_log WHERE batch<=? AND json_extract(payload,'$.request_id') IS NOT NULL ORDER BY batch DESC LIMIT 1",
        (batch,),
    ).fetchone()
    if latest:
        ids.add(json.loads(expand(latest[1]))["request_id"])
    rows = {}
    for cid in ids:
        for field in ("request_id", "result.command_id"):
            row = db.execute(
                f"SELECT batch,payload FROM decision_log WHERE json_extract(payload,'$.{field}')=? AND batch<=? ORDER BY batch DESC LIMIT 1",
                (cid, batch),
            ).fetchone()
            if row:
                at, raw = row
                item = json.loads(expand(raw))
                target = rows.setdefault(at, {})
                if field == "request_id":
                    target.update({k: item[k] for k in ("model", "frame", "request_id")})
                else:
                    target["result"] = item["result"]
    return [
        (k, db.execute("SELECT recv_ms FROM batches WHERE id=?", (k,)).fetchone()[0], rows[k])
        for k in sorted(rows)
    ]


def capture(db, batch, state, cp, log, chain):
    """Called in the same writer transaction as the decision checkpoint."""
    visible = max(state.now, log.get("transition", {}).get("at_ms", state.now))
    previous = db.execute("SELECT visible_ms FROM review_cuts ORDER BY batch DESC LIMIT 1").fetchone()
    if previous and previous[0] // 60000 >= visible // 60000:
        return
    from fly.store import _pack

    pid = state.plan.plan_id if state.plan else None
    raw = _pack(
        dict(
            session=cp["recorder"]["session"],
            state=state,
            chain=chain,
            facts=_facts(db, batch, state, cp),
            excursion=cp["rounds"].get(pid),
        )
    ).encode()
    check(len(raw) <= _LIMIT, "REVIEW_CUT_TOO_LARGE")
    packed = zlib.compress(raw, 1)
    db.execute(
        "INSERT INTO review_cuts VALUES(?,?,?,?)",
        (batch, visible, packed, _proof(db, batch, visible, packed)),
    )
    # Minute cuts for recent activity, hourly cuts for older windows. Never
    # release the verified replay boundary still referenced by the journal.
    db.execute(
        """DELETE FROM review_cuts WHERE visible_ms < ?
        AND batch NOT IN (SELECT batch FROM journal_seal)
        AND (visible_ms < ? OR batch NOT IN
            (SELECT MIN(batch) FROM review_cuts GROUP BY visible_ms / 3600000))
        AND batch != COALESCE((SELECT MAX(batch) FROM review_cuts WHERE visible_ms<=?),0)""",
        (visible - 30 * 60000, visible - 96 * HOUR, visible - 72 * HOUR),
    )


def before(db, start, session):
    from fly.store import _unpack

    row = db.execute(
        "SELECT batch,visible_ms,packed,checksum FROM review_cuts WHERE visible_ms<? ORDER BY visible_ms DESC,batch DESC LIMIT 1",
        (start,),
    ).fetchone()
    if not row:
        return None
    batch, visible, packed, checksum = row
    check(checksum == _proof(db, batch, visible, packed), "CORRUPT_REVIEW_CUT")
    try:
        codec = zlib.decompressobj()
        raw = codec.decompress(packed, _LIMIT + 1)
        check(codec.eof and not codec.unused_data and len(raw) <= _LIMIT, "CORRUPT_REVIEW_CUT")
        data = _unpack(raw.decode())
    except (zlib.error, ValueError) as exc:
        raise ValueError("CORRUPT_REVIEW_CUT") from exc
    check(data["session"] == session and data["state"].now <= visible < start, "WRONG_REVIEW_CUT")
    return batch, data
