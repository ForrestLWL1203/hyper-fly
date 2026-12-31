"""Project the committed paper inventory, orders and fills without re-pricing history."""

from collections import defaultdict
from decimal import Decimal
import json

from fly.decision.ledger import _REASONS
from fly.ledger import value_account
from fly.precision import ZERO, decimal
from fly.risk import assess


TP_ORIGINS = ("TP", "TP_LADDER")
_STATUS = {
    "RESTING": "挂单中",
    "PENDING": "提交中",
    "PARTIAL": "部分成交",
    "CANCEL_PENDING": "撤单中",
    "FILLED": "已成交",
    "CANCELED": "已撤单",
    "REJECTED": "已拒绝",
}
_EXIT = {
    "MANUAL": "手动平仓",
    "STYLE_SWITCH": "切换风格清仓",
    "LIQUIDATION": "强制平仓",
    "STOP": "触发止损",
    "PROTECTION_LOST": "保护失效退出",
    "EXPOSURE_CORRECTION": "超限减仓",
    "FLAT": "仓位已结清",
    "IMMEDIATE_CLOSE": "立即平仓",
    "IMMEDIATE_REDUCE": "立即减仓",
    "REPLAN": "调仓撤单",
}


def _reason(key, fallback=""):
    return _EXIT.get(key, _REASONS.get(key, fallback))


def _source(o):
    if o.origin == "GUARD" and o.usage == "MANUAL":
        return "手动"
    return "程序" if o.origin in ("GUARD", "EXPIRY") or o.origin in TP_ORIGINS else "AI"


def _entry_decision(state, fills):
    # Requoting a wholly unfilled OPEN preserves plan_id but can change its
    # protection and targets. An expiry IOC inherits its parent's decision_id.
    if fills:
        first = state.orders[fills[0]["order_id"]]
        if first.action == "OPEN":
            return first.decision_id
    return None


def _decision(o, entry_id):
    if o.origin == "GUARD" and o.usage != "DEFENSIVE_TRIM":
        return None
    if o.origin in TP_ORIGINS:
        return entry_id
    return o.decision_id


def _order(o, entry_id):
    return dict(
        id=o.order_id,
        action="TP" if o.origin in TP_ORIGINS else o.action,
        price=o.limit_px,
        qty=o.qty,
        filled=o.filled,
        at=o.created_ms,
        status="待触发" if o.awaiting_trigger else (
            "部分撤单" if o.filled and o.canceled else _STATUS[o.status]
        ),
        active=o.active,
        execution=o.execution,
        decisionId=_decision(o, entry_id),
        source=_source(o),
        reason=_reason(o.reason),
    )


def _event(rec, action, note, *, source="程序", price=None, qty=None, decision=None, **more):
    return (
        dict(
            at=rec["time_ms"],
            action=action,
            source=source,
            price=price,
            qty=qty,
            note=note,
            decisionId=decision,
            orderId=rec.get("order_id"),
            role=None,
            fee=None,
            pnl=None,
        )
        | more
    )


def _fill(o, rec, entry_id):
    action, note = o.action, ""
    if o.origin in TP_ORIGINS:
        action, note = "TP", "预设止盈成交"
    elif o.origin == "GUARD":
        note = _reason(o.usage)
        if o.usage in ("STOP", "PROTECTION_LOST", "LIQUIDATION"):
            action = "STOP"
        elif o.usage == "EXPOSURE_CORRECTION":
            action = "REDUCE"
    elif o.origin == "EXPIRY":
        note = "到期补单成交"
    elif o.origin == "REPLACE":
        note = "撤换余量成交"
    elif o.add_kind:
        note = "逆势加仓" if o.add_kind == "ADVERSE" else "顺势加仓"
    elif o.usage == "IMMEDIATE_CLOSE":
        note = "主动全平"
    return _event(
        rec,
        action,
        note or "委托成交",
        source=_source(o),
        price=rec["px"],
        qty=rec["qty"],
        decision=_decision(o, entry_id),
        role=rec["role"].title(),
        fee=rec["fee"],
        pnl=rec["realized"] - rec["fee"],
    )


def _timeline(s, records, entries):
    """Keep each fill separately and preserve the journal order for equal timestamps."""
    cancels = defaultdict(list)
    for key, raw in s.identities.items():
        if key.startswith("command/"):
            command = json.loads(raw)
            if command["action"] == "CANCEL":
                cancels[command["order_id"]].append(command["command_id"])
            elif command["action"] == "MANAGE":
                for oid in command.get("cancel", ()):
                    cancels[oid].append(command["command_id"])
                for leg in command.get("replace", ()):
                    cancels[leg["order_id"]].append(command["command_id"])
    result = defaultdict(list)
    previous = None
    rejected = set()
    for rec in records:
        kind = rec["kind"]
        if kind == "REJECTED":
            rejected.add(rec.get("command_id"))
        elif kind == "FILL":
            pid = rec["plan_id"]
            result[pid].append(_fill(s.orders[rec["order_id"]], rec, entries.get(pid)))
        elif kind == "ORDER_END" and rec["canceled"]:
            o = s.orders[rec["order_id"]]
            manual = rec["reason"] in ("MANUAL", "MANUAL_CANCEL")
            asked = rec["reason"] in ("USER", "REPLAN")
            by = next((cid for cid in cancels[o.order_id] if cid not in rejected), None)
            result[o.plan_id].append(
                _event(
                    rec,
                    "CANCEL",
                    _reason(rec["reason"], "撤销余量"),
                    source="AI" if asked else "手动" if manual else "程序",
                    qty=rec["canceled"],
                    price=o.limit_px,
                    decision=by if asked else None if manual else _decision(o, entries.get(o.plan_id)),
                )
            )
        elif kind == "FUNDING" and rec["amount"] and rec.get("plan_id"):
            result[rec["plan_id"]].append(
                _event(
                    rec,
                    "FUNDING",
                    "补记资金费" if rec["late"] else "结算资金费",
                    qty=abs(rec["qty"]),
                    pnl=rec["amount"],
                    settledAt=rec["settlement_ms"],
                )
            )
        elif kind == "PROTECTION_TIGHTENED":
            approved = (
                previous and previous["kind"] == "APPROVED" and previous["time_ms"] == rec["time_ms"]
            )
            result[rec["plan_id"]].append(
                _event(
                    rec,
                    "PROTECT",
                    "收紧止损",
                    source="AI",
                    price=rec["stop"],
                    priorPrice=rec["prior_stop"],
                    decision=previous["command_id"] if approved else None,
                )
            )
        elif kind == "STOP_LOCKED":
            result[rec["plan_id"]].append(
                _event(
                    rec,
                    "PROTECT",
                    "首笔成交，保护生效",
                    price=rec["stop"],
                    decision=entries.get(rec["plan_id"]),
                )
            )
        elif kind in ("STOP_TRIGGERED", "LIQUIDATION_TRIGGERED"):
            result[rec["plan_id"]].append(
                _event(
                    rec,
                    "PROTECT",
                    "止损触发，等待成交" if kind == "STOP_TRIGGERED" else "强平触发，等待成交",
                    price=rec["mark"],
                    qty=abs(rec["qty"]),
                )
            )
        previous = rec
    return result


def _average(rows):
    total = sum((px * q for px, q in rows), ZERO)
    qty = sum((q for _, q in rows), ZERO)
    return total / qty if qty else None, total, qty


def _round(s, orders, fills, funding, events, closed, leverages, mark, equity):
    pid = orders[0].plan_id
    entry_id = _entry_decision(s, fills)
    plan = s.plan if s.plan and s.plan.plan_id == pid else None
    # A cancelled and repriced OPEN can share its plan ID with the actual
    # entry. Only pre-selection orders inherit the then-fixed config value.
    if plan:
        leverage = s.effective_leverage
    else:
        entry_order = s.orders[fills[0]["order_id"]] if fills else orders[-1]
        leverage = (
            Decimal(entry_order.leverage) if entry_order.leverage is not None
            else leverages[entry_order.config_version]
        )
    active = [o for o in orders if o.active]
    entries = [(f["px"], f["qty"]) for f in fills if not s.orders[f["order_id"]].reduce_only]
    exits = [(f["px"], f["qty"]) for f in fills if s.orders[f["order_id"]].reduce_only]
    fees = sum((f["fee"] for f in fills), ZERO)
    booked = sum((f["realized"] for f in fills), ZERO) + funding - fees
    entry, notional, qty = _average(entries)
    price = pnl = exposure = None
    ended = None
    reason = ""
    stop, tp = None, None
    if closed:
        status, price, pnl = "closed", _average(exits)[0], closed["net"]
        ended = closed["closed_ms"]
        stop = closed.get("stop")
        reason = _reason(closed["reason"])
        if closed["reason"] == "FLAT":
            last = s.orders[fills[-1]["order_id"]]
            reason = "止盈成交" if last.origin in TP_ORIGINS else "AI 平仓"
    elif plan and fills:
        exiting = plan.exit_reason or any(o.usage == "IMMEDIATE_CLOSE" for o in active)
        status, stop = "exiting" if exiting else "held", plan.stop
        reason = _reason(plan.exit_reason)
        qty = abs(s.account.qty)
        entry = s.account.entry_px if qty else entry
        price = mark
        notional = qty * mark if mark is not None else None
        if notional is not None and equity is not None and equity > 0:
            exposure = notional / equity
        pnl = s.account.unrealized(mark) if mark is not None else None
        # Show the next active TP in price order. Expanded rows retain the whole ladder.
        tp = (min if plan.side > 0 else max)(
            (o.limit_px for o in active if o.origin in TP_ORIGINS), default=None
        )
    else:
        # Several reprices or an IOC fallback can share one intent. For a
        # wholly cancelled entry display the original requested size once.
        originals = [o for o in orders if not o.parent and not o.reduce_only]
        status = "pending" if plan else "cancelled"
        pending = [(o.limit_px, o.remaining) for o in active if not o.reduce_only]
        entry, notional, qty = _average(pending or [(o.limit_px, o.qty) for o in originals])
        if plan:
            stop = plan.stop
            if plan.tp:
                tp = decimal(plan.tp["limit_px"])
            reason = "待成交" if pending else "待核验"
            if any(o.awaiting_trigger for o in active):
                reason = "待触发"
        else:
            reason = _reason(orders[-1].reason, "未成交")
            ended = next((e["at"] for e in reversed(events) if e["action"] == "CANCEL"), None)
    return dict(
        id=pid,
        symbol="BTC",
        side="LONG" if orders[0].side > 0 else "SHORT",
        status=status,
        leverage=leverage,
        qty=qty,
        entry=entry,
        price=price,
        notional=notional,
        exposure=exposure,
        pnl=pnl,
        realized=booked,
        fees=fees,
        funding=funding,
        stop=stop,
        tp=tp,
        opened=fills[0]["time_ms"] if fills else orders[0].created_ms,
        closed=ended,
        reason=reason,
        orders=[_order(o, entry_id) for o in reversed(orders)],
        events=list(reversed(events)),
    )


def valuation(s, active, mark_valid):
    account, cfg = s.account, s.config
    mark = s.mark if mark_valid and s.fresh("Mark") else None
    equity = available = unrealized = None
    if mark is not None or not account.qty:
        unrealized = account.unrealized(mark) if account.qty else ZERO
        equity = account.cash + unrealized
        if mark is not None:
            reserved = assess(account, cfg, s.plan, mark, active).reserved if s.plan else ZERO
            available = value_account(account, mark, s.effective_leverage, cfg.tiers, reserved)["available"]
        elif not any(not o.reduce_only for o in active):
            available = account.cash
    return mark, equity, available, unrealized


def project(s, records, leverages, *, mark_valid=True):
    active = s.live()
    account = s.account
    mark, equity, available, unrealized = valuation(s, active, mark_valid)
    orders, fills = defaultdict(list), defaultdict(list)
    funding = defaultdict(lambda: ZERO)
    for o in s.orders.values():
        orders[o.plan_id].append(o)
    for f in s.fills:
        fills[f["plan_id"]].append(f)
    entries = {pid: _entry_decision(s, rows) for pid, rows in fills.items()}
    by_plan = _timeline(s, records, entries)
    for payment in s.funding:
        funding[payment["plan_id"]] += payment["amount"]
    closed = {r["plan_id"]: r for r in s.rounds}
    positions = [
        _round(
            s,
            group,
            fills[pid],
            funding[pid],
            by_plan[pid],
            closed.get(pid),
            leverages,
            mark,
            equity,
        )
        for pid, group in orders.items()
    ]
    positions.sort(key=lambda p: p["opened"], reverse=True)
    longs = sum(orders[pid][0].side > 0 for pid, rows in fills.items() if rows)
    opens = sum(bool(rows) for rows in fills.values())
    summary = dict(
        initial=account.initial_cash,
        equity=equity,
        available=available,
        realized=account.cash - account.initial_cash,
        unrealized=unrealized,
        fees=account.fees,
        funding=account.funding,
        drawdown=s.max_drawdown * 100,
        opens=opens,
        longs=longs,
        shorts=opens - longs,
        closed=len(closed),
        wins=sum(r["net"] > 0 for r in s.rounds),
        holding=int(bool(account.qty)),
        pending=len(active),
    )
    return summary, positions
