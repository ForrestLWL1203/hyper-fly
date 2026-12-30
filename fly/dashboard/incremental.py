"""Reuse the previous verified cut. The new cut must pass the original full digest check."""

from fly.runtime.compact_state import references
from fly.store import _unpack


class Rebuild(Exception):
    """Different lineage, a large gap, or rows already moved to archived pages."""


def restore(db, raw, prior):
    state, orders, fills, closed, funding, costs = references(raw)

    def fetch(sql, *key):
        row = db.execute(sql, key).fetchone()
        if row is None:
            raise Rebuild
        return _unpack(row[0])

    def additions(keys, previous):
        if len(keys) < len(previous) or len(keys) - len(previous) > 256:
            raise Rebuild
        return keys[len(previous) :]

    # Store._projections appends immutable sequences. Order status may change
    # on an earlier active intent. Completed orders and fills never reprice.
    new_orders = additions(orders, prior.orders)
    state.orders = prior.orders.copy()
    for key in [o.order_id for o in prior.live()] + list(new_orders):
        state.orders[key] = fetch("SELECT payload FROM orders WHERE order_id=?", key)
    state.fills = prior.fills + [
        fetch("SELECT payload FROM fills WHERE fill_id=?", key) for key in additions(fills, prior.fills)
    ]
    new_funding = [
        fetch("SELECT payload FROM funding WHERE settlement_ms=?", hour)
        for hour in additions(funding, prior.funding)
    ]
    state.funding = prior.funding + new_funding
    state.costs = prior.costs + [
        fetch("SELECT payload FROM costs WHERE source=? AND item_id=?", *key)
        for key in additions(costs, prior.costs)
    ]
    before = len(prior.rounds)
    if closed < before or closed - before > 256:
        raise Rebuild
    state.rounds = prior.rounds.copy()
    # Late settlement can amend the net (and even the decimal scale) of an
    # already closed round. Fetch by ordinal instead of scanning by plan ID.
    if new_funding:
        changed = {f["plan_id"] for f in new_funding}
        for ordinal, row in enumerate(prior.rounds):
            if row["plan_id"] in changed:
                state.rounds[ordinal] = fetch(
                    "SELECT payload FROM rounds WHERE ordinal=? AND active=0", ordinal
                )
    if closed > before:
        state.rounds.extend(
            _unpack(row[0])
            for row in db.execute(
                "SELECT payload FROM rounds WHERE ordinal>=? AND ordinal<? ORDER BY ordinal",
                (before, closed),
            )
        )
    return state
