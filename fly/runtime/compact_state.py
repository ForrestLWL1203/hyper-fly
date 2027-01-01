"""Small physical checkpoint for the latest live paper ledger only.

The logical checkpoint and its batch hash remain fly.store._pack(State). An
older cut must retain its own evidence: today's projections may already have
changed. Unpack under the caller's pinned database snapshot, then check its hash.
"""

from base64 import b64decode, b64encode
from dataclasses import replace
from operator import attrgetter, itemgetter
import zlib

from fly.model import check
from fly.orders import Order
from fly.state import State


_PREFIX = "fly.projections.1:"
_MAX_BYTES = 64 * 1024 * 1024


def is_compact(payload):
    return isinstance(payload, str) and payload.startswith(_PREFIX)


def pack(state):
    """Persist ordered references instead of a second copy of five growing tables."""
    from fly.store import _pack

    # Replacements can change order rowids, settlement hours need not arrive in
    # order, and costs/fills have no durable SQL ordinal. Keep exact key order.
    core = replace(state, orders={}, fills=[], rounds=[], funding=[], costs=[])
    refs = (
        core,
        tuple(state.orders),
        tuple(f["fill_id"] for f in state.fills),
        len(state.rounds),
        tuple(f["settlement_ms"] for f in state.funding),
        tuple((c["source"], c["item_id"]) for c in state.costs),
    )
    raw = _pack(refs).encode()
    if len(raw) > _MAX_BYTES:
        # A decompression safety limit must never prevent a legitimate checkpoint.
        return _pack(state)
    return _PREFIX + b64encode(zlib.compress(raw, level=1)).decode("ascii")


def _collect(rows, records, key):
    from fly.store import _unpack

    for *fields, payload in records:
        identity = fields[0] if len(fields) == 1 else tuple(fields)
        item = _unpack(payload)
        check(key(item) == identity and identity not in rows, "CORRUPT_CHECKPOINT")
        rows[identity] = item


def _restore(db, query, ids, key, archived=None):
    rows = {} if archived is None else archived
    _collect(rows, db.execute(query), key)
    # pop rejects a duplicate reference and a missing row alike.
    ordered = [rows.pop(identity) for identity in ids]
    check(not rows, "CORRUPT_CHECKPOINT")
    return ordered


def _trades(db, order_ids, fill_ids):
    from .closed_archive import pages

    order_key, fill_key = attrgetter("order_id"), itemgetter("fill_id")
    orders, fills = {}, {}
    # A page holds both projections. Consume both before reading the next page,
    # keeping only the decoded ledger objects, in the same maps as live rows.
    for order_page, fill_page in pages(db):
        _collect(orders, ((r[0], r[-1]) for r in order_page), order_key)
        _collect(fills, ((r[0], r[-1]) for r in fill_page), fill_key)
    ordered = _restore(db, "SELECT order_id,payload FROM orders", order_ids, order_key, orders)
    check(all(isinstance(o, Order) for o in ordered), "CORRUPT_CHECKPOINT")
    return dict(zip(order_ids, ordered, strict=True)), _restore(
        db, "SELECT fill_id,payload FROM fills", fill_ids, fill_key, fills
    )


def references(payload):
    """Decode the ordered keys only. The caller must still restore and verify the logical state."""
    from fly.store import _unpack

    check(is_compact(payload), "INVALID_CHECKPOINT")
    try:
        zipped = b64decode(payload[len(_PREFIX) :], validate=True)
        codec = zlib.decompressobj()
        raw = codec.decompress(zipped, _MAX_BYTES + 1)
        check(codec.eof and not codec.unused_data and len(raw) <= _MAX_BYTES, "CORRUPT_CHECKPOINT")
        state, orders, fills, closed, funding, costs = _unpack(raw.decode("utf-8"))
        check(
            isinstance(state, State)
            and state.orders == {}
            and state.fills == state.rounds == state.funding == state.costs == []
            and all(type(v) is tuple for v in (orders, fills, funding, costs))
            and type(closed) is int
            and closed >= 0,
            "CORRUPT_CHECKPOINT",
        )
        return state, orders, fills, closed, funding, costs
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, zlib.error) as exc:
        raise ValueError("CORRUPT_CHECKPOINT") from exc


def unpack(db, payload):
    """Read the old self-contained form or rebuild a live checkpoint without mutating SQLite."""
    from fly.store import _unpack

    if not is_compact(payload):
        state = _unpack(payload)
        check(isinstance(state, State), "INVALID_CHECKPOINT")
        return state

    try:
        state, orders, fills, closed, funding, costs = references(payload)
        state.orders, state.fills = _trades(db, orders, fills)
        state.funding = _restore(
            db, "SELECT settlement_ms,payload FROM funding", funding, lambda f: f["settlement_ms"]
        )
        for ordinal, pid, body in db.execute(
            "SELECT ordinal,plan_id,payload FROM rounds WHERE active=0 ORDER BY ordinal"
        ):
            row = _unpack(body)
            check(ordinal == len(state.rounds) and row["plan_id"] == pid, "CORRUPT_CHECKPOINT")
            state.rounds.append(row)
        check(len(state.rounds) == closed, "CORRUPT_CHECKPOINT")
        state.costs = _restore(
            db, "SELECT source,item_id,payload FROM costs", costs, lambda c: (c["source"], c["item_id"])
        )
        return state
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, zlib.error) as exc:
        raise ValueError("CORRUPT_CHECKPOINT") from exc
