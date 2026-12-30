"""Evaluate realized exit quantities at separate observation times, never as extra trades."""

from collections import Counter, defaultdict
from decimal import Decimal

from fly.model import check
from fly.precision import ZERO


class ExitHorizons:
    """Consume confirmed live results without a replay fork or a new market feed."""

    def __init__(self, start_ms):
        self.start_ms = start_ms
        self.rows = {}

    def observe(self, log, now):
        # The caller stops before the end of its half-open review window. Late
        # confirmations belong to the window in which they first became visible.
        for row in log.get("exit_observations", ()):
            resolved = row["resolved_ms"]
            if not self.start_ms <= resolved <= now:
                continue
            if row["reason"] is None and resolved < row["due_ms"]:
                continue
            key = row["fill_id"], row["horizon"]
            check(row["horizon"] in ("15m", "1h", "plan"), "INVALID_EXIT_HORIZON")
            check(self.rows.setdefault(key, row) == row, "CONFLICTING_EXIT_OBSERVATION")

    def finish(self, style_hash, *, uncertain=()):
        if not self.rows:
            return None, []

        # One fill can appear at all three horizons, including a plan horizon
        # identical to a fixed one. There is intentionally no overall dollar sum.
        foreign = set()
        fills = set()
        by_horizon = defaultdict(list)
        missing = Counter()
        matched = defaultdict(dict)
        for (fill_id, horizon), row in self.rows.items():
            if not style_hash or row["style_hash"] != style_hash:
                foreign.add(fill_id)
                continue
            if row["plan_id"] in uncertain and row["reason"] is None:
                row = dict(row, reason="UNCERTAIN")
            fills.add(fill_id)
            by_horizon[horizon].append(row)
            if row["reason"] is not None:
                missing[row["reason"]] += 1
                continue
            matched[fill_id][horizon] = row

        summary = dict(
            fills=len(fills),
            other_style_fills=len(foreign),
            matched_fills=len(matched),
            matched_orders=len({r["order_id"] for rows in matched.values() for r in rows.values()}),
            matched_plans=len({r["plan_id"] for rows in matched.values() for r in rows.values()}),
            by_horizon={key: _summary(rows) for key, rows in by_horizon.items()},
            unavailable_reasons=dict(missing.most_common(3)),
        )
        return summary, _examples(matched)


def _summary(rows):
    valid = [r for r in rows if r["reason"] is None]
    deltas = [Decimal(r["delta_usd"]) for r in valid]
    benefits = [d for d in deltas if d > 0]
    costs = [-d for d in deltas if d < 0]
    return dict(
        plans=len({r["plan_id"] for r in valid}),
        orders=len({r["order_id"] for r in valid}),
        matched=len(valid),
        unavailable=len(rows) - len(valid),
        better=len(benefits),
        worse=len(costs),
        equal=len(deltas) - len(benefits) - len(costs),
        better_usd=sum(benefits, ZERO) if deltas else None,
        worse_usd=sum(costs, ZERO) if deltas else None,
        delta_usd=sum(deltas, ZERO) if deltas else None,
    )


def _examples(matched):
    """Show a counterexample of each sign. Keep each fill's times together."""
    if not matched:
        return []
    rows = [r for horizons in matched.values() for r in horizons.values()]
    # Preserve short observations on the chosen fills, but use them for
    # selection only while the whole window lacks an hour or plan comparison.
    primary = [r for r in rows if r["horizon"] in ("1h", "plan")] or rows
    low = min(primary, key=lambda r: Decimal(r["delta_usd"]))
    high = max(primary, key=lambda r: Decimal(r["delta_usd"]))
    selected = {}
    if Decimal(low["delta_usd"]) < 0:
        selected[low["fill_id"]] = low
    if Decimal(high["delta_usd"]) > 0:
        selected[high["fill_id"]] = high
    if not selected:
        selected[low["fill_id"]] = low
    return [
        dict(
            plan_id=row["plan_id"],
            command_id=row["command_id"],
            fill_id=fill_id,
            action=row["action"],
            basis_tf=row.get("basis_tf"),
            horizon_min=row.get("horizon_min"),
            opened_ms=row["opened_ms"],
            exit_ms=row["exit_ms"],
            qty_btc=row["qty_btc"],
            opening_why=row.get("opening_why"),
            why=row.get("why"),
            actual_usd=row["actual_usd"],
            after={
                h: {
                    k: point[k]
                    for k in ("hold_usd", "delta_usd", "adverse_usd", "hold_result")
                    if k in point
                }
                for h, point in matched[fill_id].items()
            },
        )
        for fill_id, row in selected.items()
    ]
