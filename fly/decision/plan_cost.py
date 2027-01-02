"""Offline quote for a validated flat-account proposal. Never produces a command."""

from dataclasses import replace
from decimal import ROUND_DOWN, Decimal, localcontext

from .. import conditional, managed
from ..add_guard import allowance
from ..execution_plan import check_capacity
from ..ledger import Account, apply_fill
from ..margin import liquidation_price, maintenance, max_leverage
from ..matching import match_ioc
from ..model import CURRENT_POSITION_POLICY, check, integer
from ..orders import Order, Plan
from ..precision import CONTEXT, ZERO, decimal, lot, positive, quantize_perp_price, quantize_size
from ..risk import assess
from ..state import State
from ..valuation import stress_net
from ..wake.scheduler import idle_account
from .field_issue import FieldError


def _wire(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, list):
        return [_wire(item) for item in value]
    if isinstance(value, dict):
        return {key: _wire(item) for key, item in value.items()}
    return value


def _rate(cfg, execution):
    check(execution in ("ALO", "IOC", "GTC"), "INVALID_EXECUTION")
    if execution == "GTC":
        return max(cfg.maker_rate, cfg.taker_rate)
    return cfg.maker_rate if execution == "ALO" else cfg.taker_rate


def _price(cfg, leg, side):
    price = positive(leg["limit_px"])
    check(quantize_perp_price(price, cfg.sz_decimals, is_buy=side > 0) == price, "PRICE_PRECISION")
    return price


def _orders(s, legs, filled):
    """One identity per intent. Overrides are final fills, with any remainder cancelled."""
    cfg, plan = s.config, s.plan
    if filled is None:
        filled = []
    check(isinstance(filled, list) and len(filled) <= len(legs), "INVALID_FILLED_QTY")
    orders = []
    for i, leg in enumerate(legs):
        px = _price(cfg, leg, plan.side)
        check(not plan.triggered(px), "INVALID_STOP")
        qty = positive(leg["qty"])
        check(quantize_size(qty, cfg.sz_decimals) == qty, "SIZE_PRECISION")
        check(qty * px >= cfg.min_notional, "MIN_NOTIONAL")
        if i < len(filled):
            actual = decimal(filled[i])
            check(0 < actual <= qty and quantize_size(actual, cfg.sz_decimals) == actual, "INVALID_FILLED_QTY")
            qty = actual
        key = f"!quote.{i}"
        kind = ""
        if i:
            check(leg["kind"] == legs[1]["kind"] and leg["kind"] in ("ADVERSE", "TREND"), "INVALID_ADD_PLAN")
            kind = "ROLL" if leg["kind"] == "TREND" else "ADVERSE"
            move = plan.side * (px - orders[-1].limit_px)
            check(move < 0 if kind == "ADVERSE" else move > 0, "ADD_PATH_CHANGED")
        orders.append(Order(key, key, key, key, plan.plan_id, "ADD" if i else "OPEN",
                            plan.side, qty, px, leg["execution"], s.now, s.now,
                            opening=not i, add_kind=kind, leverage=plan.leverage))
    return orders


def _allocate(targets, qty, step, *, path=None):
    """Round cumulative quantities down. The final target receives the exact remainder."""
    allocated = ZERO
    bps = 0
    sizes = []
    for leg in targets:
        bps += integer(leg["share_bps"], minimum=1)
        through = (qty * bps / 10000).quantize(step, rounding=ROUND_DOWN)
        sizes.append(through - allocated)
        allocated = through
    check(bps == 10000, "INVALID_TARGET_SHARES")
    if path and not all(sizes):
        raise FieldError("TARGET_SIZE_PRECISION", "range", f"{path}.{sizes.index(ZERO)}.share_bps")
    return sizes


def _target_groups(state, orders, shared, adds):
    """One group per add. None joins the original position's allocation."""
    check(isinstance(shared, list) and shared, "TARGETS_REQUIRED")
    groups = [shared]
    combined = list(shared)
    for leg in adds:
        group = leg.get("targets", "SHARED")
        if group == "SHARED":
            groups.append(None)
            # New real quantity gets its own children even at shared prices.
            combined.extend(shared)
        else:
            check(isinstance(group, list) and group, "TARGETS_REQUIRED")
            groups.append(group)
            combined.extend(group)
    # A partially filled add can still be live when its exits first appear.
    check_capacity(state, dict(action="OPEN", plan=dict(take_profits=shared)))
    check_capacity(state, dict(action="MANAGE", add=adds, reduce=combined))
    nearest = None
    for order, group in zip(orders, groups, strict=True):
        prior = order.side * order.limit_px
        if order.add_kind == "ROLL":
            check(prior < nearest, "TREND_AFTER_TARGET")
        for target in group or ():
            level = order.side * _price(state.config, target, -order.side)
            check(level > prior, "INVALID_TAKE_PROFIT")
            nearest = level if nearest is None else min(nearest, level)
            prior = level
    return groups


def _fill(s, order):
    """Only the entry and earlier contingent trend legs are booked on this private state."""
    px, qty = order.limit_px, order.qty
    fee = px * qty * _rate(s.config, order.execution)
    managed.track_fill(s, order, qty, px)
    apply_fill(s.account, order.side * qty, px, fee)
    s.plan.settled_net -= fee
    s.plan.paid += max(ZERO, fee)
    s.mark = px


def _trial(s, active, order, previous_stop, best):
    """All resting adverse orders coexist. A trend order requires confirmed tighter protection."""
    p, cfg, a = s.plan, s.config, s.account
    risk = assess(a, cfg, p, s.mark, [*active, order], ioc_best=best)
    if not risk.approved:
        return risk, risk.reason
    if order.add_kind == "ADVERSE" and order.qty > allowance(s, active).remaining:
        return risk, "ADVERSE_PACE"
    if order.add_kind == "ROLL":
        # Future depth is unknown. Preview at the activation price, with a taker exit.
        net = p.settled_net + a.unrealized(s.mark) - abs(a.qty) * s.mark * cfg.taker_rate
        try:
            managed.validate_profit(s, replace(p), active, [order], prior_stop=previous_stop,
                                    quote=dict(round_net=net, remaining_net=net))
        except ValueError as exc:
            return risk, str(exc)
    return risk, "OK"


def _risk_cap(s, active, order, previous_stop, best):
    if order.opening and best is None:
        return managed.feasible_open(s, s.plan, order)
    step = lot(s.config.sz_decimals)
    lo, hi = 0, int(order.qty / step)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        trial = replace(order, qty=mid * step)
        if _trial(s, active, trial, previous_stop, best)[1] == "OK":
            lo = mid
        else:
            hi = mid - 1
    return lo * step if lo * step * order.limit_px >= s.config.min_notional else ZERO


def _max_qty(s, active, order, previous_stop, targets, prior, best):
    """Check the risk cap against exit precision without amending the proposal."""
    cap = _risk_cap(s, active, order, previous_stop, best)
    step = lot(s.config.sz_decimals)
    # A tiny middle share can round to zero on one lot but not the next.
    # Above 10,000 lots even a one-bp slice always receives at least a lot.
    while cap * order.limit_px >= s.config.min_notional:
        if (prior + cap) * targets[0]["share_bps"] < 10000 * step:
            break
        if all(_allocate(targets, prior + cap, step)):
            return cap
        cap -= step
    return ZERO


def _scenario(s, pending, risk, targets, sizes, minutes, rate):
    cfg, plan, side = s.config, s.plan, s.plan.side
    qty = risk.qty
    cost = s.account.cost + sum(o.qty * o.limit_px for o in pending)
    entry_fees = -plan.settled_net + sum(o.qty * o.limit_px * _rate(cfg, o.execution) for o in pending)
    check(sum(sizes) == qty, "TARGET_SIZE_PRECISION")
    proceeds = exit_fees = ZERO
    for size, leg in zip(sizes, targets, strict=True):
        nominal = size * _price(cfg, leg, -side)
        proceeds += nominal
        exit_fees += nominal * _rate(cfg, leg["execution"])
    fees = entry_fees + exit_fees
    funding = None if rate is None else -side * cost * rate * minutes / 60
    projected = Account(plan.start_equity, cash=plan.start_equity - entry_fees,
                        qty=side * qty, cost=cost, fees=entry_fees)
    return dict(
        qty=qty, average_px=cost / qty, entry_notional_usd=cost, target_qty=sizes,
        stop_mark_px=plan.stop, gross_to_stop_usd=side * (cost - qty * plan.stop),
        risk_usd=risk.used, risk_limit_usd=risk.target, stress_net_usd=stress_net(
            s, plan.stop, pending, all_filled=True),
        fees_usd=fees, funding_usd=funding, net_usd=side * (proceeds - cost) - fees + (funding or ZERO),
        margin_usd=risk.margin, margin_mark_px=risk.scenario_mark,
        max_leverage=max_leverage(risk.notional, cfg.tiers),
        maintenance_usd=maintenance(risk.notional, cfg.tiers),
        liquidation_px=liquidation_price(projected, s.mark, cfg.tiers),
    ), projected


def _exit(s, projected, row, targets, amounts, expiry):
    """Book only the stated target fills, then branch at the exact remaining cost."""
    cfg, plan = s.config, s.plan
    if amounts is None:
        amounts = []
    check(isinstance(amounts, list) and len(amounts) <= len(targets), "INVALID_TARGET_FILL")
    taken = [decimal(q, "INVALID_TARGET_FILL") for q in amounts] + [ZERO] * (len(targets) - len(amounts))
    for leg, qty, available in zip(targets, taken, row["target_qty"]):
        check(0 <= qty <= available and qty % lot(cfg.sz_decimals) == 0, "INVALID_TARGET_FILL")
        if qty:
            px = decimal(leg["limit_px"])
            fee = qty * px * _rate(cfg, leg["execution"])
            apply_fill(projected, -plan.side * qty, px, fee)
    booked = projected.realized - projected.fees
    remaining = abs(projected.qty)
    position = replace(s, account=projected, plan=replace(plan, settled_net=booked))
    expiry_net = expiry_fee = None
    if expiry is not None:
        expiry = _price(cfg, dict(limit_px=expiry), -plan.side)
        expiry_fee = remaining * expiry * cfg.taker_rate
        expiry_net = booked + projected.unrealized(expiry) - expiry_fee + (row["funding_usd"] or ZERO)
    return dict(target_filled=taken, booked_usd=booked, paid_fees_usd=projected.fees,
                remaining_qty=remaining, stress_net_usd=stress_net(position, plan.stop),
                expiry_px=expiry, expiry_fee_usd=expiry_fee, expiry_funding_usd=row["funding_usd"],
                expiry_net_usd=expiry_net)


def _fresh_state(state, proposal):
    check(idle_account(state) and not state.frozen and state.band == "NORMAL", "ENTRY_UNAVAILABLE")
    check(state.fresh("Mark"), "STALE_MARK")
    check(state.fresh("Book"), "STALE_BOOK")
    cfg = state.config
    check(proposal["direction"] in ("LONG", "SHORT"), "INVALID_DIRECTION")
    command = dict(command_id="!quote", position_policy=CURRENT_POSITION_POLICY,
                   direction=proposal["direction"], leverage=proposal["leverage"],
                   plan=dict(stop_mark_px=proposal["stop_mark_px"]))
    plan = Plan.open(command, cfg, state.account.cash)
    check(not plan.triggered(state.mark), "STOP_CROSSED")
    plan.settled_net = ZERO
    plan.primary_intent = "!quote.0"
    return State(cfg, Account(state.account.cash), state.now, mark=state.mark, mark_ms=state.mark_ms, plan=plan)


def _first_ceiling(state, direction, limit, stop):
    # A better sell fill can increase the notional. assess() excludes
    # every price at or beyond the stop, including at a delayed trigger.
    bound = limit if direction == "LONG" else max(limit, stop)
    cap = state.account.cash * state.config.first_multiple
    step = lot(state.config.sz_decimals)
    return cap, bound, (cap // (bound * step)) * step


def fit_first(state, proposal, *, size_cap=None, reason=None):
    """Fit a validated draft once, before quoting or sealing any mandate."""
    cfg = state.config
    if not cfg.strategy:
        return proposal, None
    with localcontext(CONTEXT):
        requested = positive(proposal["qty"])
        limit = positive(proposal["limit_px"])
        cap, bound, qty = _first_ceiling(state, proposal["direction"], limit, positive(proposal["stop_mark_px"]))
        if size_cap is not None:
            qty = min(qty, size_cap)
        if requested <= qty:
            return proposal, None
        step = lot(cfg.sz_decimals)
        if qty * limit < cfg.min_notional:
            raise FieldError("MIN_NOTIONAL", "range", "qty")
        adds = []
        for i, leg in enumerate(proposal["adds"]):
            size = (positive(leg["qty"]) * qty // (requested * step)) * step
            if size * positive(leg["limit_px"]) < cfg.min_notional:
                raise FieldError("MIN_NOTIONAL", "range", f"adds.{i}.qty")
            adds.append(leg | dict(qty=format(size, "f")))
        effective = proposal | dict(qty=format(qty, "f"), adds=adds)
        sizing = dict(reason=reason or ("FIRST_LIMIT" if requested * limit > cap else "SHORT_PRICE_RESERVE"),
                      requested_qty=proposal["qty"], qty=effective["qty"], price_bound=bound,
                      notional_cap_usd=cap, requested_add_qty=[leg["qty"] for leg in proposal["adds"]])
        return effective, _wire(sizing)


def fit_and_quote(state, proposal, funding_rate, *, auto_limit=False):
    """An AUTO size is a ceiling. Shrink the entire ladder, keeping every leg."""
    effective, sizing = fit_first(state, proposal)
    trial = quote(state, effective, funding_rate=funding_rate)
    best = effective, sizing, trial
    if not auto_limit or trial["reason"] not in (
        "FIRST_LIMIT", "RISK_BUDGET", "EXPOSURE_LIMIT", "MARGIN_SHORTFALL", "STOP_MARGIN", "LEVERAGE_LIMIT"
    ) or "failed_leg" not in trial:
        return best
    with localcontext(CONTEXT):
        step = lot(state.config.sz_decimals)
        low, high = 1, int(positive(effective["qty"]) / step) - 1
        if trial["failed_leg"] == 0:
            high = min(high, int(decimal(trial["max_qty"]) / step))
        # Bound CPU for pathological sizes. Keep only a fully approved quote,
        # never discard a small add or move a stop to make a proposal fit.
        for _ in range(24):
            if low > high:
                break
            mid = (low + high) // 2
            try:
                scaled, audit = fit_first(state, proposal, size_cap=step * mid, reason=trial["reason"])
            except FieldError as exc:
                if str(exc) != "MIN_NOTIONAL":
                    raise
                low = mid + 1
                continue
            priced = quote(state, scaled, funding_rate=funding_rate)
            if priced["approved"]:
                best = scaled, audit, priced
                low = mid + 1
            elif priced["reason"] in ("MIN_NOTIONAL", "TARGET_SIZE_PRECISION"):
                low = mid + 1
            else:
                high = mid - 1
    return best


def entry_capacity(state, *, direction, price, size, stop, leverage):
    """Cap an indicative single IOC at the visible best price with no assumed profit."""
    with localcontext(CONTEXT):
        try:
            s = _fresh_state(state, dict(direction=direction, leverage=leverage, stop_mark_px=stop))
            if s.config.strategy:
                _, _, ceiling = _first_ceiling(state, direction, positive(price), positive(stop))
                size = min(size, ceiling)
            order, = _orders(s, [dict(limit_px=price, qty=size, execution="IOC")], None)
            if assess(s.account, s.config, s.plan, s.mark, [order]).approved:
                return order.qty
            return min(order.qty, managed.feasible_open(s, s.plan, order))
        except ValueError:
            return ZERO


def _quote(state, proposal, rate, filled, target_filled, expiry_px):
    s = _fresh_state(state, proposal)
    cfg, plan = s.config, s.plan
    minutes = integer(proposal["horizon_min"], minimum=1)
    adds, shared = proposal.get("adds", []), proposal["targets"]
    legs = [proposal, *adds]
    orders = _orders(s, legs, filled)
    groups = _target_groups(state, orders, shared, adds)
    if "trigger" in proposal:
        # Validate the submitted size before applying a simulated partial fill.
        check(proposal["execution"] == "IOC", "INVALID_ENTRY_TRIGGER")
        initial = replace(orders[0], qty=positive(proposal["qty"]))
        expires = integer(state.now + integer(proposal["ttl_ms"], minimum=1))
        conditional.prepare(state, proposal | dict(valid_until_ms=expires), initial, plan, at_admission=True)
    preview = []
    visible = None
    if "trigger" not in proposal and orders[0].execution in ("IOC", "GTC"):
        preview = match_ioc(state.book, plan.side, orders[0].qty, orders[0].limit_px, consume=False)
        visible = sum((q for _, q in preview), ZERO)
    report = dict(
        approved=True, reason="OK", scenarios=[], visible_ioc_qty=visible,
        assumptions=dict(
            entry_and_exit="LIMIT", target_rounding="CUMULATIVE_FLOOR", trend_mark="AT_PX",
            target_order="SHARED_THEN_DEDICATED_IN_ADD_ORDER",
            ioc_best_px=preview[0][0] if preview else None,
            rates={kind: _rate(cfg, kind) for kind in ("IOC", "ALO", "GTC")},
            stress_bps=cfg.stress_bps, funding_reserve_usd=cfg.funding_reserve,
            funding_rate_hourly=rate, funding_basis="ENTRY_NOTIONAL_PRORATED" if rate is not None else "UNKNOWN_EXCLUDED",
            horizon_min=minutes, leverage=plan.leverage, sz_decimals=cfg.sz_decimals,
        ),
    )
    active, dedicated = [], []
    targets = list(shared)
    step, shared_qty = lot(cfg.sz_decimals), ZERO
    for index, order in enumerate(orders):
        previous = s.plan.stop
        if order.add_kind == "ROLL":
            s.mark = positive(legs[index].get("at_px"), "INVALID_ADD_TRIGGER")
            check(order.side * (order.limit_px - s.mark) >= 0, "TRIGGER_LIMIT")
            s.plan = managed.tightened(s, s.plan, legs[index].get("stop_mark_px"))
        # A better short sale price can increase first notional beyond the cap.
        best = (order.order_id, preview[0][0]) if order.opening and preview else None
        risk, reason = _trial(s, active, order, previous, best)
        group = groups[index]
        if order.opening or group is None:
            prior = shared_qty
            shared_qty += order.qty
        else:
            prior = ZERO
            targets.extend(group)
            dedicated.extend(_allocate(group, order.qty, step, path=f"adds.{index-1}.targets"))
        sizes = _allocate(shared, shared_qty, step, path="targets") + dedicated
        row, projected = _scenario(s, [*active, order], risk, targets, sizes, minutes, rate)
        if reason != "OK" and report["approved"]:
            cap = _max_qty(s, active, order, previous, group or shared, prior, best)
            report.update(approved=False, reason=reason, failed_leg=index, max_qty=cap,
                          feasible=[o.qty for o in orders[:index]] + ([cap] if cap else []))
        row.update(approved=report["approved"], reason=report["reason"])
        report["scenarios"].append(row)
        if order.add_kind == "ADVERSE":
            active.append(order)
        else:
            _fill(s, order)
            if order.opening:
                report["adverse_cap_qty"] = allowance(s, ()).remaining
            else:
                s.plan.profit_floor = row["stress_net_usd"]
    if target_filled is not None or expiry_px is not None:
        report["exit"] = _exit(s, projected, row, targets, target_filled, expiry_px)
        report["assumptions"].update(
            exit_basis="LAST_PREFIX_DECLARED_TARGET_FILLS_ONLY",
            expiry_execution="TAKER_AT_SUPPLIED_PRICE", expiry_funding="FULL_ENTRY_TO_HORIZON",
            stress_exit="REMAINDER_ONLY_WITH_RESERVE",
        )
    return report


def quote(state, plan, *, funding_rate=None, filled=None, target_filled=None, expiry_px=None) -> dict:
    """Price every prefix at its stated limits. Unspecified fills use the requested size.

    Funding is a signed hourly estimate at entry notional, separate from the
    configured stress reserve. Depth covers immediate IOC and crossing GTC only.
    Optional target_filled gives cumulative BTC per target on the last prefix,
    shared targets first, then each add's dedicated targets in plan order.
    Missing amounts are zero. Both exit branches deduct all paid entry fees.
    The stress branch charges the reserve only with inventory. At expiry,
    assume fills at the horizon and a taker exit at the supplied price.
    Approval concerns this hypothetical path and grants no order authority.
    """
    with localcontext(CONTEXT):
        try:
            rate = None if funding_rate is None else decimal(funding_rate, "INVALID_FUNDING_RATE")
            return _wire(_quote(state, plan, rate, filled, target_filled, expiry_px))
        except FieldError as exc:
            return dict(approved=False, reason=str(exc), path=exc.path, scenarios=[])
        except ValueError as exc:
            return dict(approved=False, reason=str(exc), scenarios=[])
