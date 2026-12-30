"""Bounded paper account totals, independent of the model budget and order admission.

The input is one committed branch of the ledger. Rebuild with update(None, state)
when migrating a session with complete history. A close belongs to its closing
day and may be rerated. Daily equity changes use the ledger's UTC posting day.
"""

from base64 import b64decode, b64encode
from decimal import Context, Decimal, localcontext
import json
from time import gmtime
import zlib

from fly.model import check

DAY = 86_400_000
DAYS, MONTHS = 365, 36
_MONEY = Context(prec=80)


def _text(number):
    text = format(number, "f") if number else "0"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _add(row, key, number):
    row[key] = _text(Decimal(row.get(key, "0")) + number)


def _quality():
    return dict(
        rounds=0,
        wins=0,
        losses=0,
        flats=0,
        uncertain_rounds=0,
        gains_usd="0",
        lost_usd="0",
        max_win_usd=None,
        max_loss_usd=None,
        held_ms=0,
        win_held_ms=0,
        loss_held_ms=0,
    )


def _close(row, item):
    net = item["net"]
    held = item["closed_ms"] - item["opened_ms"]
    row["rounds"] += 1
    row["uncertain_rounds"] += int(item["uncertain"])
    row["held_ms"] += held
    if not net:
        row["flats"] += 1
        return
    side = "win" if net > 0 else "loss"
    row["wins" if net > 0 else "losses"] += 1
    row[side + "_held_ms"] += held
    _add(row, "gains_usd" if net > 0 else "lost_usd", abs(net))
    key = "max_" + side + "_usd"
    row[key] = _text(max(Decimal(row[key] or 0), abs(net)))


def _metrics(row):
    n, wins, losses = row["rounds"], row["wins"], row["losses"]
    gains, lost = Decimal(row["gains_usd"]), Decimal(row["lost_usd"])
    best, worst = Decimal(row["max_win_usd"] or 0), Decimal(row["max_loss_usd"] or 0)

    def ratio(amount, count):
        return _text(Decimal(amount) / count) if count else None

    return dict(
        row,
        net_usd=_text(gains - lost),
        win_rate_pct=ratio(100 * wins, n),
        avg_net_usd=ratio(gains - lost, n),
        avg_win_usd=ratio(gains, wins),
        avg_loss_usd=ratio(lost, losses),
        profit_factor=ratio(gains, lost),
        payoff_ratio=ratio(gains * losses, lost * wins),
        max_loss_to_avg_win=ratio(worst * wins, gains) if losses else None,
        net_without_best_win_usd=_text(gains - lost - best) if n else None,
        avg_hold_ms=ratio(row["held_ms"], n),
        avg_win_hold_ms=ratio(row["win_held_ms"], wins),
        avg_loss_hold_ms=ratio(row["loss_held_ms"], losses),
    )


def _account(state):
    a = state.account
    floating = a.unrealized(state.mark) if not a.qty or state.fresh("Mark") else None
    booked = a.cash - a.initial_cash
    return dict(
        seeded=bool(state.seed_plan),
        initial_usd=_text(a.initial_cash),
        cash_usd=_text(a.cash),
        qty_btc=_text(a.qty),
        gross_realized_usd=_text(a.realized),
        fees_usd=_text(a.fees),
        funding_usd=_text(a.funding),
        expenses_usd=_text(a.expenses),
        booked_net_usd=_text(booked),
        unrealized_usd=_text(floating) if floating is not None else None,
        equity_usd=_text(a.cash + floating) if floating is not None else None,
        trading_net_usd=_text(booked + floating) if floating is not None else None,
        high_water_usd=_text(state.high_water),
        observed_max_drawdown_pct=_text(state.max_drawdown * 100),
    )


def _month(day):
    date = gmtime(day * 86400)
    return date.tm_year * 12 + date.tm_mon - 1


def _bucket():
    return dict(_quality(), fills=0, volume_usd="0", fees_usd="0", ledger_change_usd=None)


def _encode(buckets):
    # A scalar avoids walking hundreds of dictionaries in every decision checkpoint.
    raw = json.dumps(buckets, separators=(",", ":"), sort_keys=True).encode("ascii")
    return b64encode(zlib.compress(raw, 1)).decode("ascii")


def _decode(data):
    return json.loads(zlib.decompress(b64decode(data["calendar"])))


def _calendar(previous, state, day, fills, closes):
    if previous and previous["day"] == day and not fills and not closes:
        return previous["calendar"]
    daily, monthly = _decode(previous) if previous else ({}, {})
    first_day, first_month = day - DAYS + 1, _month(day) - MONTHS + 1
    daily = {k: v for k, v in daily.items() if int(k) >= first_day}
    monthly = {k: v for k, v in monthly.items() if int(k) >= first_month}

    def targets(index):
        if index >= first_day:
            yield daily.setdefault(str(index), _bucket())
        month = _month(index)
        if month >= first_month:
            yield monthly.setdefault(str(month), _bucket())

    # Keep today's changing mark outside the packed history. A gap can cross
    # several days. Missing days are omitted rather than fabricated as zero.
    start_day = previous["day"] if previous else 0
    for index in range(max(start_day, day - 31 * MONTHS), day):
        value = state.daily.get(str(index))
        if value is not None:
            for bucket in targets(index):
                bucket["ledger_change_usd"] = _text(Decimal(bucket["ledger_change_usd"] or 0) + value)
    for fill in fills:
        for bucket in targets(fill["time_ms"] // DAY):
            bucket["fills"] += 1
            _add(bucket, "fees_usd", fill["fee"])
            _add(bucket, "volume_usd", fill["qty"] * fill["px"])
    for item in closes:
        for bucket in targets(item["closed_ms"] // DAY):
            _close(bucket, item)
    return _encode([daily, monthly])


def periods(data):
    """Return separate UTC day and calendar-month views. Never add them together."""
    if not data:
        return dict(daily={}, monthly={})
    with localcontext(_MONEY):
        daily, monthly = _decode(data)
        day = data["day"]
        for series, key in ((daily, day), (monthly, _month(day))):
            if data["today_usd"] is not None:
                row = series.setdefault(str(key), _bucket())
                row["ledger_change_usd"] = _text(
                    Decimal(row["ledger_change_usd"] or 0) + Decimal(data["today_usd"])
                )

        def date_label(index):
            value = gmtime(int(index) * 86400)
            return f"{value.tm_year:04d}-{value.tm_mon:02d}-{value.tm_mday:02d}"

        def month_label(index):
            year, month = divmod(int(index), 12)
            return f"{year:04d}-{month + 1:02d}"

        return dict(
            daily={date_label(k): _metrics(v) for k, v in daily.items()},
            monthly={month_label(k): _metrics(v) for k, v in monthly.items()},
        )


def _execution(previous, state, fills):
    row = (
        dict(previous["execution"])
        if previous
        else {
            role + "_" + name: value
            for role in ("maker", "taker")
            for name, value in (("fills", 0), ("volume_usd", "0"), ("fees_usd", "0"))
        }
    )
    for f in fills:
        role = f["role"]
        row[role + "_fills"] += 1
        _add(row, role + "_volume_usd", f["qty"] * f["px"])
        _add(row, role + "_fees_usd", f["fee"])
    row.update(
        orders=len(state.orders),
        fills=len(state.fills),
        settlements=len(state.funding),
        expenses=len(state.costs),
    )
    return row


def update(previous, state):
    """Append new evidence once. Call with the preceding checkpoint from this session."""
    if state is None:
        return None
    with localcontext(_MONEY):
        day = state.now // DAY
        if previous:
            counts = previous["execution"]
            check(
                previous["version"] == 1
                and previous["seq"] <= state.seq
                and previous["day"] <= day
                and counts["fills"] <= len(state.fills)
                and counts["orders"] <= len(state.orders)
                and counts["settlements"] <= len(state.funding)
                and counts["expenses"] <= len(state.costs)
                and previous["through_round"] <= len(state.rounds),
                "INVALID_TOTALS_CUT",
            )
            # A late payment can flip a past win, move the previous maximum,
            # or change several daily/monthly ratios. Rebuild from corrected rows.
            active = state.plan.plan_id if state.plan else None
            if any(
                f["amount"] and f["plan_id"] != active for f in state.funding[counts["settlements"] :]
            ):
                previous = None
        first_fill = previous["execution"]["fills"] if previous else 0
        first_close = previous["through_round"] if previous else 0
        fills = state.fills[first_fill:]
        closes = [r for r in state.rounds[first_close:] if r["plan_id"] != state.seed_plan]
        closed = dict(previous["closed"]) if previous else _quality()
        for item in closes:
            _close(closed, item)
        today = state.daily.get(str(day))
        return dict(
            version=1,
            seq=state.seq,
            through_round=len(state.rounds),
            day=day,
            today_usd=_text(today) if today is not None else None,
            account=_account(state),
            closed=closed,
            execution=_execution(previous, state, fills),
            calendar=_calendar(previous, state, day, fills, closes),
        )


def summary(data):
    """A small JSON-ready operator view. No model payments are deducted from cash."""
    if not data:
        return None
    with localcontext(_MONEY):
        return dict(
            closed=_metrics(data["closed"]),
            execution=dict(data["execution"]),
            account=dict(data["account"]),
        )
