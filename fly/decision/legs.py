"""Reject inexact v2 order legs before the paper engine can round or reserve them."""

from decimal import localcontext

from fly.managed import tightened
from fly.model import check, integer, supports_policy
from fly.orders import stop_price
from fly.precision import CONTEXT, ZERO, decimal, quantize_perp_price, quantize_size


def _size(raw, digits, *, allow_zero=False):
    check(isinstance(raw, str) and not raw.startswith("-"), "INVALID_SIZE")
    qty = decimal(raw, "INVALID_SIZE")
    if allow_zero and qty == ZERO:
        return ZERO
    check(qty == quantize_size(qty, digits), "SIZE_PRECISION")
    return qty


def _price(raw, digits, *, is_buy):
    check(isinstance(raw, str), "INVALID_PRICE")
    px = decimal(raw, "INVALID_PRICE")
    check(px == quantize_perp_price(px, digits, is_buy=is_buy), "PRICE_PRECISION")
    return px


def validate_stop(command, state):
    """Never round a model stop or derive one from the budget or the current quote."""
    if command["action"] == "ADD" and "stop_mark_px" not in command:
        return
    check(state.fresh("Mark"), "STALE_EXECUTION")
    if command["action"] == "OPEN":
        stop = stop_price(command["plan"]["stop_mark_px"], state.config)
        check(
            stop < state.mark if command["direction"] == "LONG" else stop > state.mark,
            "STOP_CROSSED",
        )
        return
    check(state.plan and state.account.qty and not state.plan.exit_reason, "PLAN_INVALID")
    # The engine owns this comparison and installs the result only on approval.
    tightened(state, state.plan, command["stop_mark_px"])


def validate_trade(
    command: dict,
    *,
    sz_decimals: int,
    position: str,
    reducible: str,
    allow_alo: bool,
    now: int,
    order_latency_ms: int,
    cancel_latency_ms: int,
) -> None:
    """Check a bound OPEN/ADD/REDUCE/CLOSE after fly.model.validate_command."""
    with localcontext(CONTEXT):
        action = command["action"]
        pos = decimal(position)
        if action == "OPEN":
            check(not pos, "ROUND_ACTIVE")
            buy = command["direction"] == "LONG"
        else:
            check(action in ("ADD", "REDUCE", "CLOSE"), "INVALID_ACTION")
            check(pos, "FLAT")
            buy = pos > 0 if action == "ADD" else pos < 0
        arrival = integer(integer(now) + integer(order_latency_ms))
        integer(cancel_latency_ms)
        check(arrival < integer(command["valid_until_ms"]), "EXPIRED")

        tp = None
        stop = command.get("stop_mark_px")
        if action == "OPEN":
            plan = command["plan"]
            stop = plan.get("stop_mark_px")
            if not supports_policy(command, 10):
                _size(plan["max_added_qty"], sz_decimals, allow_zero=True)
            if "take_profit" in plan:
                check(allow_alo is True, "TRADE_GAP")
                target = plan["take_profit"]
                tp = _price(target["limit_px"], sz_decimals, is_buy=not buy)
                # TP starts at the first fill and must survive its own submission.
                tp_ttl = target.get("rest_ttl_ms")
                if tp_ttl is not None:
                    check(integer(tp_ttl, minimum=1) > order_latency_ms, "INVALID_TP_WINDOW")

        total = ZERO
        last_fill = arrival
        entry_bound = None
        for leg in command.get("legs", (command,)):
            total += _size(leg["qty"], sz_decimals)
            prices = [leg["limit_px"]]
            if leg["execution"] in ("ALO", "GTC"):
                check(allow_alo is True, "TRADE_GAP")
                ttl = (0 if action in ("REDUCE", "CLOSE") and "rest_ttl_ms" not in leg
                       else integer(leg["rest_ttl_ms"], minimum=1))
                canceled = integer(arrival + ttl + cancel_latency_ms)
                last_fill = max(last_fill, canceled)
                expiry = leg.get("on_expiry", {})
                if expiry.get("action") == "IOC_REMAINDER":
                    until = integer(expiry["until_ms"], minimum=1)
                    check(integer(canceled + order_latency_ms) < until, "INVALID_AUTH_WINDOW")
                    prices.append(expiry["limit_px"])
                    # Reconciliation can delay the child up to the exclusive cutoff.
                    last_fill = max(last_fill, until - 1)
            for raw in prices:
                px = _price(raw, sz_decimals, is_buy=buy)
                if action == "OPEN":
                    if entry_bound is None:
                        entry_bound = px
                    else:
                        entry_bound = max(px, entry_bound) if buy else min(px, entry_bound)
                if stop is not None:
                    check(decimal(stop) < px if buy else decimal(stop) > px, "INVALID_STOP")
                if tp is not None:
                    check(tp > px if buy else tp < px, "INVALID_TAKE_PROFIT")

        if tp is not None and tp_ttl is not None:
            integer(last_fill + tp_ttl + cancel_latency_ms)
        if action == "OPEN" and "take_profits" in plan:
            check(allow_alo is True, "TRADE_GAP")
            planned = ZERO
            for target in plan["take_profits"]:
                planned += _size(target["qty"], sz_decimals)
                price = _price(target["limit_px"], sz_decimals, is_buy=not buy)
                if "rest_ttl_ms" in target:
                    check(target["rest_ttl_ms"] > order_latency_ms, "INVALID_TP_WINDOW")
                    integer(last_fill + target["rest_ttl_ms"] + cancel_latency_ms)
                check(price > entry_bound if buy else price < entry_bound, "INVALID_TAKE_PROFIT")
            check(planned <= total, "REDUCE_LIMIT")
        if action == "REDUCE":
            check(total < abs(pos), "REDUCE_LIMIT")
            batch_ioc = (supports_policy(command, 2) and "legs" in command
                         and all(leg["execution"] == "IOC" for leg in command["legs"]))
            if not (command.get("release_reductions") or batch_ioc):
                check(total <= decimal(reducible), "REDUCE_LIMIT")
        elif action == "CLOSE":
            check(total == abs(pos), "CLOSE_SIZE")
            # A full exit may displace targets only as a single non-replacement IOC.
            if "legs" in command or "replaces_order_id" in command or command["execution"] != "IOC":
                check(total <= decimal(reducible), "REDUCE_LIMIT")
