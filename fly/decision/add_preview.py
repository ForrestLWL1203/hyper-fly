"""Read-only marginal cost of averaging down/up at the visible BTC book."""

from dataclasses import replace
from decimal import Decimal, localcontext

from ..add_guard import allowance
from ..execution_plan import pending_change
from ..managed import validate_profit
from ..matching import match_ioc
from ..orders import build_orders
from ..precision import CONTEXT, ZERO
from ..risk import assess
from ..valuation import stress_net


def preview(state) -> str:
    """For an ADD-enabled frame only. Never extrapolate depth or size to the risk cap."""
    cfg, plan, account = state.config, state.plan, state.account
    if (
        not cfg.strategy or not plan or not account.qty or not plan.adverse
        or state.mode != "RUNNING" or state.frozen or state.band != "NORMAL"
        or state.receipts or plan.adjustment or plan.protection_hold or plan.exit_reason
        or plan.trim_pending
        or not state.fresh("Mark") or not state.fresh("Book")
    ):
        return ""
    with localcontext(CONTEXT):
        side, entry, held = plan.side, account.entry_px, abs(account.qty)
        if side * (state.mark - entry) >= 0:
            return ""
        active = state.live()
        if pending_change(active):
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
            o.usage in ("IMMEDIATE_CLOSE", "IMMEDIATE_REDUCE")
            or (o.side != side and side * (limit - o.limit_px) >= 0) for o in active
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
