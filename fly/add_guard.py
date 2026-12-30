"""Pace new adverse exposure without timers or additional persisted counters."""

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

from .model import check
from .precision import ZERO, lot


WINDOW_MS = 5 * 60_000
FRACTION = Decimal("0.50")


@dataclass(frozen=True)
class Allowance:
    filled: Decimal
    pending: Decimal
    cap: Decimal

    @property
    def remaining(self):
        return max(ZERO, self.cap - self.filled - self.pending)


def adverse(s, o):
    """A fallback and its primary compete for the same unfilled quantity."""
    p, a = s.plan, s.account
    return p.counts_as_add(o) and (
        o.add_kind == "ADVERSE"
        or o.intent_id in p.adverse_intents
        or p.side * (s.mark - a.entry_px) < 0
        or any(p.side * (px - a.entry_px) < 0 for px, _ in o.routes(s.config))
    )


def allowance(s, active=None):
    """Account for actual fills in (now-window, now] and all still-live commitments.

    Reconstruct from the current round's ledger, never from request timestamps.
    Reductions shrink the base. New adverse fills cannot compound it. The
    original entry (including automatic completion) is a single primary intent.
    """
    p = s.plan
    if not p or not p.adverse or not s.account.qty:
        return Allowance(ZERO, ZERO, ZERO)
    filled = ZERO
    for row in reversed(s.fills):
        if row["time_ms"] <= s.now - WINDOW_MS:
            break
        if not p.primary_intent or row["plan_id"] != p.plan_id or row["side"] != p.side:
            continue
        o = s.orders[row["order_id"]]
        if p.counts_as_add(o) and (o.add_kind == "ADVERSE" or o.intent_id in p.adverse_intents):
            filled += row["qty"]
    active = s.live() if active is None else active
    pending = sum((o.remaining for o in active if adverse(s, o)), ZERO)
    base = max(ZERO, abs(s.account.qty) - filled)
    cap = (base * FRACTION).quantize(lot(s.config.sz_decimals), rounding=ROUND_DOWN)
    return Allowance(filled, pending, cap)


def check_execution(s, order, best):
    """Check before consuming liquidity, including a second leg of a flat OPEN.

    An earlier fill/reduction may have changed the average and the cap. Test
    one remaining order at a time in matching order. Still unfilled legs will
    be checked against this fill, never charged twice or counted as inventory.
    """
    if not s.plan.position_policy or not s.plan.counts_as_add(order):
        return
    if adverse(s, order) or s.plan.side * (best - s.account.entry_px) < 0:
        check(order.remaining <= allowance(s, ()).remaining, "ADVERSE_PACE")
