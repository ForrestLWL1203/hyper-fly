"""Read-only, executable-depth examples for a single fresh increase."""

from dataclasses import replace
from decimal import ROUND_CEILING, Decimal, localcontext

from ..add_guard import allowance
from ..execution_plan import check_capacity, pending_change
from ..managed import classify, validate_profit
from ..matching import match_ioc
from ..orders import build_orders
from ..precision import CONTEXT, ZERO, lot
from ..risk import assess
from ..valuation import exit_estimate, stress_net
from .ledger import _REASONS, _n


def _capacity(state, active):
    """Maximum new IOC at one observed price and unchanged stop. Never an authorization."""
    cfg, plan, a = state.config, state.plan, state.account
    side, step = plan.side, lot(cfg.sz_decimals)
    levels = state.book.asks if side > 0 else state.book.bids
    top = next(((px, size) for px, size in levels if size > 0), None)
    if not top:
        return "可加量未知，盘口无剩余深度"
    price, depth = top
    prefix = f"原止损按可成交首档{_n(price)}"

    def blocked(reason):
        return prefix + "可加0BTC(" + _REASONS.get(reason, "风控未通过") + ")"

    if any(o.side != side and side * (price - o.limit_px) >= 0 for o in active):
        return blocked("SELF_CROSS")
    # Start with a legal notional. At this fixed price, depth, pace, risk,
    # margin and the protected profit floor can only tighten as size increases.
    lo = max(1, int((cfg.min_notional / price / step).to_integral_value(rounding=ROUND_CEILING)))
    hi = int(depth / step)
    if hi < lo:
        return blocked("MIN_NOTIONAL")
    command = dict(action="ADD", command_id="!preview", decision_id="!preview",
                   execution="IOC", qty=lo * step, limit_px=price,
                   valid_until_ms=state.now + cfg.order_latency_ms + 1)
    try:
        check_capacity(state, command)
        order, = build_orders(command, cfg, plan, state.now)
    except ValueError as exc:
        return blocked(str(exc))
    if order.limit_px != price:
        return "可加量未知，首档不符合价格精度"
    classify(state, plan, [order])
    adverse = order.add_kind == "ADVERSE"
    prefix += "逆势" if adverse else "顺势"
    if adverse:
        hi = min(hi, int(allowance(state, active).remaining / step))
        if hi < lo:
            return blocked("ADVERSE_PACE")
    quote = exit_estimate(state) if not adverse or any(o.add_kind == "ROLL" for o in active) else None

    def rejection(units):
        probe = replace(order, qty=units * step)
        risk = assess(a, cfg, plan, state.mark, [*active, probe])
        if not risk.approved:
            return risk.reason
        try:
            validate_profit(state, replace(plan), active, [probe], quote=quote)
        except ValueError as exc:
            return str(exc)
        return ""

    if reason := rejection(lo):
        return blocked(reason)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if rejection(mid):
            hi = mid - 1
        else:
            lo = mid
    qty = lo * step
    trial = replace(order, qty=qty)
    delta = stress_net(state, plan.stop, [trial], all_filled=True) - stress_net(state, plan.stop)
    improvement = side * (a.entry_px - price) * qty / (abs(a.qty) + qty) * 10000 / a.entry_px
    return (prefix + f"可加≤{_n(qty)}BTC(非建议量)，仅此增量成交均价改善{_n(improvement, 2)}bp"
            f" 压力退出净变{_n(delta, 4)}USD")


def preview(state) -> str:
    """For an ADD-enabled frame only. Never extrapolate available depth."""
    cfg, plan, account = state.config, state.plan, state.account
    if (
        not cfg.strategy or not plan or not account.qty or not plan.adverse
        or state.mode != "RUNNING" or state.frozen or state.band != "NORMAL"
        or state.receipts or plan.adjustment or plan.protection_hold or plan.exit_reason
        or plan.trim_pending or plan.validity == "invalid"
        or not state.fresh("Mark") or not state.fresh("Book")
    ):
        return ""
    with localcontext(CONTEXT):
        side, entry, held = plan.side, account.entry_px, abs(account.qty)
        active = state.live()
        if pending_change(active) or any(o.usage in ("IMMEDIATE_CLOSE", "IMMEDIATE_REDUCE") for o in active):
            return ""
        if plan.dynamic_add:
            return _capacity(state, active)
        if side * (state.mark - entry) >= 0:
            return ""
        pending = sum((o.remaining for o in active if plan.counts_as_add(o)), ZERO)
        # A fixed unit, capped for small positions and remaining authorization.
        remaining = plan.max_added - plan.added - pending
        qty = min(Decimal("0.001"), held, remaining, allowance(state, active).remaining)
        levels = state.book.asks if side > 0 else state.book.bids
        if qty <= 0 or not levels:
            return ""
        fills = match_ioc(state.book, side, qty, levels[-1][0], consume=False)
        if sum((size for _, size in fills), ZERO) != qty:
            return ""
        best, limit = fills[0][0], fills[-1][0]
        if side * (limit - entry) >= 0 or any(
            o.side != side and side * (limit - o.limit_px) >= 0 for o in active
        ):
            return ""
        # Use an ID impossible for a real intent. Reserve at the worst touched
        # price, including outstanding orders, but value the sample at actual VWAP.
        command = dict(
            action="ADD", command_id="!preview", decision_id="!preview",
            execution="IOC", qty=qty, limit_px=limit,
            valid_until_ms=state.now + cfg.order_latency_ms + 1,
        )
        try:
            (order,) = build_orders(command, cfg, plan, state.now)
            if order.qty != qty or order.limit_px != limit:
                return ""
            order.add_kind = "ADVERSE"
            risk = assess(
                account, cfg, plan, state.mark, [*active, order], ioc_best=(order.order_id, best)
            )
            if not risk.approved:
                return ""
            validate_profit(state, replace(plan), active, [order])
        except ValueError:
            return ""
        cost = sum((px * size for px, size in fills), ZERO)
        new_entry = (account.cost + cost) / (held + qty)
        improvement = side * (entry - new_entry) * 10000 / entry
        sample = replace(order, limit_px=cost / qty)
        delta = stress_net(state, plan.stop, [sample], all_filled=True) - stress_net(state, plan.stop)
        # Don't display a vanishing change as zero improvement or a free add.
        if not round(improvement, 2) or not round(delta, 2):
            return ""
        return (
            f"逆势假设非指令 仅现仓按盘口吃单{qty.normalize():f}BTC"
            f"(量+{qty * 100 / held:.2f}%) 均价改善{improvement:.2f}bp"
            f" 原止损压力退出净变{delta:+.2f}USD(含双边费)"
        )
