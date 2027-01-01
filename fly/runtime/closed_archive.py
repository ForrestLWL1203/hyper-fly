"""Lossless, checksummed physical pages for settled paper orders and fills.

Round net values remain live: a funding receipt can arrive long after a close.
The checkpoint, event journal, order identities and ledger semantics do not change.
"""

from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import zlib

from fly.model import check, integer
from fly.store import Store, _COMPACT_ID, _digest, _json, _pack, _projections, _unpack
from . import compact_state, totals
from .retention import confirmed_state

AGE_MS = 30 * totals.DAY
BATCH_SIZE = 8
_MAX_PAGE = 2 * 1024 * 1024
_TABLES = ("orders", "fills")
_COLUMNS = "ordinal,plan_id,closed_ms,orders,fills,raw_bytes,packed,checksum"


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS closed_archive(
        ordinal INTEGER PRIMARY KEY REFERENCES rounds(ordinal),
        plan_id TEXT NOT NULL UNIQUE, closed_ms INTEGER NOT NULL,
        orders INTEGER NOT NULL, fills INTEGER NOT NULL, raw_bytes INTEGER NOT NULL,
        packed BLOB NOT NULL, checksum TEXT NOT NULL
    )""")


def _installed(db):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='closed_archive'"
    ).fetchone()


def summary(db):
    counts = (0,) * 5
    if _installed(db):
        counts = db.execute("""SELECT COUNT(*),COALESCE(SUM(orders),0),COALESCE(SUM(fills),0),
            COALESCE(SUM(raw_bytes),0),COALESCE(SUM(length(packed)),0) FROM closed_archive""").fetchone()
    return dict(zip(("rounds", "orders", "fills", "raw_bytes", "packed_bytes"), counts, strict=True))


def _proof(meta, packed):
    return sha256(_json(meta).encode() + packed).hexdigest()


def _decode(page):
    *meta, packed, proof = page
    try:
        _, pid, _, norders, nfills, size = meta
        check(0 < size <= _MAX_PAGE and _proof(meta, packed) == proof, "CORRUPT_CLOSED_ARCHIVE")
        codec = zlib.decompressobj()
        raw = codec.decompress(packed, size + 1)
        check(codec.eof and not codec.unused_data and len(raw) == size, "CORRUPT_CLOSED_ARCHIVE")
        orders, fills = json.loads(raw)
        keys = {row[0] for row in orders}
        check(
            len(keys) == len(orders) == norders > 0
            and len(fills) == nfills > 0
            and all(len(row) == 9 and row[1] == pid for row in orders)
            and all(len(row) == 8 and row[1] in keys for row in fills),
            "CORRUPT_CLOSED_ARCHIVE",
        )
        return tuple(map(tuple, orders)), tuple(map(tuple, fills))
    except (zlib.error, TypeError, ValueError, KeyError, IndexError, RecursionError):
        raise ValueError("CORRUPT_CLOSED_ARCHIVE") from None


def pages(db):
    """Stream one verified (orders, fills) pair per archived round."""
    if not _installed(db):
        return
    for page in db.execute(f"SELECT {_COLUMNS} FROM closed_archive ORDER BY ordinal"):
        yield _decode(page)


def rows(db, table):
    """Yield only archived tuples, with the same column order as SELECT *."""
    check(table in _TABLES, "INVALID_ARCHIVE_TABLE")
    index = _TABLES.index(table)
    for page in pages(db):
        yield from page[index]


def _state(db, batch, cp):
    # Rebuild only when we have a candidate. Validate the logical snapshot
    # against its original digest, not just the mutable projection columns.
    row = db.execute(
        """SELECT c.payload,b.state_hash FROM checkpoint c
        JOIN batches b ON b.id=c.batch WHERE c.batch=?""",
        (batch,),
    ).fetchone()
    check(row, "CORRUPT_CHECKPOINT")
    state = compact_state.unpack(db, row[0])
    check(state.now == cp["now"] and _digest(_pack(state)) == row[1], "CORRUPT_CHECKPOINT")
    Store._check_ledger(state)
    current = cp["runtime"]["totals"]
    expected = totals.update(None, state)
    # Different zlib builds may compress the same period totals differently.
    check(
        current == expected
        or (
            current == dict(expected, calendar=current.get("calendar"))
            and totals.periods(current) == totals.periods(expected)
        ),
        "CORRUPT_ARCHIVE_TOTALS",
    )
    return state


def _candidates(db, cp, now_ms):
    if cp.get("in_flight") or not cp.get("runtime", {}).get("totals"):
        return {}
    previous = integer(cp["recorder"]["previous"]["batch"])
    receipt = db.execute("SELECT recv_ms FROM batches WHERE id=?", (previous,)).fetchone()
    if not receipt:
        return {}
    cutoff = min(receipt[0], min(integer(cp["now"]), now_ms) - AGE_MS)
    chosen = {}
    for ordinal, pid, raw in db.execute("""SELECT r.ordinal,r.plan_id,r.payload FROM rounds r
            LEFT JOIN closed_archive a USING(ordinal)
            WHERE r.active=0 AND a.ordinal IS NULL ORDER BY r.ordinal"""):
        info = _unpack(raw)
        check(pid == info["plan_id"], "CORRUPT_TABLE:rounds")
        if integer(info["closed_ms"]) >= cutoff:
            break
        if pid == "seed":
            continue
        chosen[pid] = (ordinal, raw)
        if len(chosen) >= BATCH_SIZE:
            break
    return chosen


def _pages(db, state, cp, chosen):
    if state.frozen:
        return
    blocked = set(state.receipts) | set(cp.get("watch", {}).get("orders", {}))
    blocked.update(t[2] for t in state.timers.values())
    blocked.update(s["order_id"] for q in state.queues.values() for s in q)
    blocked.update(o.parent for o in state.live())
    for o in state.orders.values():
        if o.active or o.order_id in blocked or (o.reason == "EXPIRY" and o.fallback_px is not None):
            chosen.pop(o.plan_id, None)
    chosen.pop(state.seed_plan, None)
    if state.plan:
        chosen.pop(state.plan.plan_id, None)
    groups = {pid: ([], []) for pid in chosen}
    for table, row in _projections(state):
        if table == "account":
            check(db.execute("SELECT * FROM account").fetchone() == row, "CORRUPT_TABLE:account")
        elif table == "orders" and row[1] in groups:
            groups[row[1]][0].append(row)
        elif table == "fills":
            pid = state.orders[row[1]].plan_id
            if pid in groups:
                groups[pid][1].append(row)

    remaining = _MAX_PAGE
    for pid, (ordinal, body) in chosen.items():
        info = state.rounds[ordinal]
        check(_pack(info) == body and info["plan_id"] == pid, "CORRUPT_TABLE:rounds")
        orders, fills = groups[pid]
        check(
            orders and fills and all(f[2] <= info["closed_ms"] for f in fills), "INVALID_ARCHIVE_ROUND"
        )
        raw = _json((orders, fills)).encode()
        if len(raw) > _MAX_PAGE:
            continue
        if len(raw) > remaining:
            break
        remaining -= len(raw)
        for (table, key), records in zip(
            (("orders", "order_id"), ("fills", "fill_id")), (orders, fills)
        ):
            for record in records:
                actual = db.execute(f"SELECT * FROM {table} WHERE {key}=?", (record[0],)).fetchone()
                check(actual == record, "CORRUPT_TABLE:" + table)
        meta = (ordinal, pid, info["closed_ms"], len(orders), len(fills), len(raw))
        packed = zlib.compress(raw)
        yield (*meta, packed, _proof(meta, packed)), (tuple(orders), tuple(fills))


def maintain(out, *, session, now_ms):
    """Archive a short batch in one WAL snapshot. A competing commit cancels the upgrade."""
    path = Path(out) / "paper.sqlite"
    if integer(now_ms) <= AGE_MS or not path.is_file():
        return 0
    check(
        not path.is_symlink() and not path.parent.is_symlink() and path.stat().st_nlink == 1,
        "UNSAFE_JOURNAL",
    )
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=0, isolation_level=None)
    ) as db:
        if (
            not _installed(db)
            or db.execute("PRAGMA application_id").fetchone() != (_COMPACT_ID,)
            or db.execute("PRAGMA user_version").fetchone() != (2,)
        ):
            return 0
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN")
        batch, cp = confirmed_state(db, session)
        chosen = _candidates(db, cp, now_ms)
        if not chosen:
            return 0
        state = _state(db, batch, cp)
        # No writer lock during expensive validation or compression.
        pages = list(_pages(db, state, cp, chosen))
        for page, expected in pages:
            written = db.execute("INSERT INTO closed_archive VALUES(?,?,?,?,?,?,?,?)", page)
            check(written.rowcount == 1, "ARCHIVE_NOT_WRITTEN")
            for sql, records in (
                ("DELETE FROM fills WHERE fill_id=?", expected[1]),
                ("DELETE FROM orders WHERE order_id=?", expected[0]),
            ):
                removed = db.executemany(sql, ((r[0],) for r in records))
                check(removed.rowcount == len(records), "ARCHIVE_ROWS_CHANGED")
            actual = db.execute(
                f"SELECT {_COLUMNS} FROM closed_archive WHERE ordinal=?", (page[0],)
            ).fetchone()
            check(actual == page and _decode(actual) == expected, "CORRUPT_CLOSED_ARCHIVE")
        db.commit()
        return len(pages)
