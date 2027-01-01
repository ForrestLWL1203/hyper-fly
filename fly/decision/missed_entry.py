"""One historical comparison for a missed paper entry, never an order template."""

from itertools import chain

from fly.precision import decimal
from fly.replay import load_json
from fly.wake.scheduler import IDLE_WAIT, MINUTE
from .ledger import _n, trigger_path
from .prompt import _note


def _targets(plan):
    if plan.get("take_profit"):
        return _n(plan["take_profit"]["limit_px"])
    levels = plan.get("take_profits")
    if not levels:
        return "未预挂"
    if len(levels) <= 3:
        return "、".join(f"{_n(t['qty'])}@{_n(t['limit_px'])}" for t in levels)
    prices = [decimal(t["limit_px"]) for t in levels]
    total = sum(decimal(t["qty"]) for t in levels)
    return f"{len(levels)}档共{_n(total)}BTC@{_n(min(prices))}–{_n(max(prices))}"


def missed_order(state, opening, request):
    # A rejected reply leaves the miss unacknowledged until the next valid
    # decision. Never infer a miss from prior=OPEN or a flat account alone.
    for event in chain(request["observations"], request.get("unconfirmed", ())):
        if event["reason"] != "ENTRY_MISSED":
            continue
        order = state.orders.get(event["order_id"])
        if (not order or order.plan_id != opening["plan_id"]
                or order.execution_revision != state.config_version
                or order.action != "OPEN" or order.execution != "IOC"
                or order.status != "CANCELED" or order.filled or decimal(event["filled"])
                or not order.created_ms <= event["at_ms"] <= state.now
                or state.now - event["at_ms"] >= IDLE_WAIT.min_minutes * MINUTE):
            continue
        return order


def missed_entry_line(state, opening, request):
    order = missed_order(state, opening, request)
    if order:
        return describe_miss(state, opening, order)


def describe_miss(state, opening, order):
    # A child IOC has its own command id. Only its initiating decision
    # carries the original protection and targets. Project no handles.
    raw = state.identities.get("command/" + order.decision_id)
    target = _targets(load_json(raw)["plan"]) if raw else "未知"
    price = "买入上限" if order.side > 0 else "卖出下限"
    side = "多" if order.side > 0 else "空"
    leverage = f"{order.leverage}×" if order.leverage else ""
    path = f" 已触发{trigger_path(order.trigger)}" if order.trigger else ""
    return (
        f"未成交原案（仅供对照，授权已结束）{side}{leverage} {_n(order.qty)}BTC"
        f" {price}{_n(order.limit_px)}{path} 原标记止损{_n(order.entry_stop)}"
        f" 原止盈{target} {_note(opening['notes'])}。"
        "原依据仍成立且现价扣费后空间充足可重新OPEN，改判说明变化，勿仅因漏单追价。"
    )
