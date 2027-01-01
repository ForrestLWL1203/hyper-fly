"""Version-bound management of a single paper position. No second command consumer."""

from copy import copy, deepcopy
from dataclasses import replace

from . import managed, mandate, matching
from .model import ORDER_WORKSPACE, check, integer, supports_policy
from .orders import build_orders
from .precision import ZERO, decimal, quantize_perp_price, quantize_size


def restore_room(s):
    """A reduction can fund one explicit reauthorization, never a refund of risk."""
    if not s.plan or s.plan.dynamic_add or not s.account.qty:
        return ZERO
    realized = sum((o.filled for o in s.orders.values()
                    if o.plan_id == s.plan.plan_id and o.reduce_only
                    and (o.origin != "GUARD" or o.usage == "DEFENSIVE_TRIM")), ZERO)
    return max(ZERO, realized - s.plan.restored)


def _targets(p):
    return [*p.get("cancel", []), *(leg["order_id"] for leg in p.get("replace", []))]


def check_capacity(s, p, *, refs=None):
    """Bound the whole working set before expansion and before committing a command."""
    def width(group):
        return group["count"] if isinstance(group, dict) else len(group)

    action = p["action"]
    if action == "MANAGE":
        count = sum(width(p.get(key, ())) for key in ("add", "reduce", "replace"))
        if count == 1 and p.get("reduce") and p["reduce"][0]["execution"] == "IOC":
            return
    elif action in ("OPEN", "ADD", "REDUCE", "CLOSE"):
        legs = p.get("legs", (p,))
        count = width(legs)
        if action in ("REDUCE", "CLOSE") and count == 1 and legs[0].get("execution") == "IOC":
            return  # A single immediate exit must work even at capacity.
        if action == "OPEN":
            plan = p["plan"]
            count += width(plan.get("take_profits", ())) + int("take_profit" in plan)
    else:
        return
    if not count:
        return  # Cancel, tighten protection or adjust a defensive trigger.
    check(count <= ORDER_WORKSPACE, "ORDER_CAPACITY")
    # MANAGE installs new orders only after its explicit cancels are confirmed.
    targets = {refs.get(k) if refs is not None else k for k in _targets(p)}
    live = s.live()
    count += sum(o.order_id not in targets for o in live)
    if s.plan:
        entering = any(o.primary_entry(s.plan) for o in live)
        for t in s.plan.ladder or ():
            if t.get("due") or (entering and t.get("allocated", ZERO) < decimal(t["qty"])):
                count += 1
        if s.plan.tp and not any(o.origin == "TP" for o in live):
            count += 1
    check(count <= ORDER_WORKSPACE, "ORDER_CAPACITY")


def increases(p, state):
    if p.get("revoke_only"):
        return False  # No order payload. Do not gate the revocation on a fresh quote.
    if p.get("action") != "MANAGE":
        return p.get("action") in ("OPEN", "ADD")
    return bool(p.get("add")) or any(
        leg["order_id"] not in state.orders or not state.orders[leg["order_id"]].reduce_only
        for leg in p.get("replace", [])
    )


def check_increase(s, p):
    """A new positive judgment may authorize new risk, never resurrect an old intent."""
    plan = s.plan
    check(plan.validity != "invalid", "PLAN_INVALID")
    if plan.validity == "unknown":
        check(p.get("plan_state") == "valid", "PLAN_UNKNOWN")
        check(not pending_change(s.live()), "INVENTORY_PENDING")
    elif plan.position_policy >= 11 or supports_policy(p, 11):
        check(p.get("plan_state") == "valid", "MISSING_PLAN_STATE")


def exits_now(s, o):
    """An IOC is an exit request even if its visible depth later disappears."""
    if not o.reduce_only:
        return False
    return o.execution == "IOC" or (
        o.execution == "GTC" and s.fresh("Book")
        and bool(matching.match_ioc(s.book, o.side, o.remaining, o.limit_px, consume=False))
    )


def pending_reduction(o):
    # An attached take-profit is part of entry, not an active exit decision.
    # A fill will cancel increases even if the target crosses on arrival.
    return (o.reduce_only and o.status == "PENDING" and o.execution in ("IOC", "GTC")
            and o.origin not in ("TP", "TP_LADDER"))


def pending_change(live):
    """Do not authorize another increase on unsettled exit/cancellation inventory."""
    return any(o.status == "CANCEL_PENDING" or pending_reduction(o) for o in live)


def retired(s, prior):
    """Never reuse an entry or add intent that predates a reduction."""
    if prior.reduce_only or not s.plan or prior.plan_id != s.plan.plan_id:
        return False
    if s.plan.increase_cut_ms is not None:
        return prior.created_ms <= s.plan.increase_cut_ms
    # An existing position may have been reduced before the upgrade.
    for row in reversed(s.fills):
        if row["time_ms"] < prior.created_ms:
            break
        if row["plan_id"] == prior.plan_id and row["side"] != prior.side:
            return True
    return False


def _check(s, p):
    check(s.execution_version == 2 and s.config.strategy, "LEGACY_PROTECTION")
    check(s.plan and s.plan.plan_id == p["plan_id"], "PLAN_MISMATCH")
    if increases(p, s):
        check_increase(s, p)
    check(not s.plan.exit_reason, "EXIT_PENDING")
    check(not s.frozen and not s.receipts, "RECONCILING")
    check(s.config_version == p["config_version"], "STALE_DECISION")
    check(s.mode == "RUNNING" or (s.manage_paused and not increases(p, s)), "NOT_RUNNING")
    if any(k in p for k in ("stop_mark_px", "add", "reduce", "replace", "trim")):
        check(s.account.qty, "FLAT")
    if s.plan.trim_pending:
        check("trim" not in p and not increases(p, s), "TRIM_PENDING")
    if (s.plan.position_policy or p.get("position_policy")) and increases(p, s):
        check(not pending_change(s.live()), "INVENTORY_PENDING")
    if any(k in p for k in ("add", "reduce", "replace")):
        check(s.fresh("Book"), "STALE_BOOK")
        check(s.now + s.config.order_latency_ms < p["valid_until_ms"], "EXPIRED")


def _trim(s, plan, p):
    if p["trim"] is None:
        return None
    check(s.fresh("Mark"), "STALE_MARK")
    px, qty = decimal(p["trim"]["mark_px"]), decimal(p["trim"]["qty"])
    check(plan.side * (s.mark - px) > 0 and plan.side * (px - plan.stop) > 0, "INVALID_TRIM")
    check(ZERO < qty < abs(s.account.qty), "INVALID_TRIM")
    check(qty == quantize_size(qty, s.config.sz_decimals), "SIZE_PRECISION")
    check(px == quantize_perp_price(px, s.config.sz_decimals, is_buy=True), "PRICE_PRECISION")
    return dict(p["trim"], command_id=p["command_id"], decision_id=p["decision_id"], triggered=False)


def _candidate(r, p, *, preview):
    # Isolate reservations and repricings without copying market/fill history.
    s = copy(r.s)
    s.orders, s.timers = s.orders.copy(), s.timers.copy()
    if preview:
        for oid in _targets(p):
            old = s.orders[oid] = copy(s.orders[oid])
            old.cancel("REPLAN")
    trial = type(r)(s)
    plan = deepcopy(s.plan)
    if increases(p, s):
        # Only the staged copy is eligible. Abort or failed checks leave the
        # live round frozen until the whole command is installed.
        plan.validity = "valid"
    if p.get("position_policy"):
        plan.position_policy = max(plan.position_policy, p["position_policy"])
    if preview and any(s.orders[oid].origin == "TP" for oid in _targets(p)):
        plan.tp, plan.tp_refresh = None, False
    if preview and "stop_mark_px" in p:
        plan = managed.tightened(s, plan, p["stop_mark_px"])
    if preview and "trim" in p:
        plan.trim = _trim(s, plan, p)
    if "restore_qty" in p:
        check(not plan.dynamic_add, "RESTORE_LIMIT")
        qty = decimal(p["restore_qty"])
        check(qty == quantize_size(qty, s.config.sz_decimals), "SIZE_PRECISION")
        check(qty <= restore_room(s) and qty <= sum(decimal(x["qty"]) for x in p["add"]),
              "RESTORE_LIMIT")
        plan.max_added += qty
        plan.restored += qty

    groups = {"ADD": [], "REDUCE": []}
    for leg in p.get("replace", []):
        prior = s.orders[leg["order_id"]]
        check(not prior.primary_entry(s.plan), "ENTRY_COMPLETION_ACTIVE")
        if prior.status == "FILLED":
            continue
        check(prior.status == "CANCELED" and prior.reason == "REPLAN", "CANCEL_UNCONFIRMED")
        action = "REDUCE" if prior.reduce_only else "ADD"
        groups[action].append(dict(leg, qty=prior.canceled))
    for action, specs in groups.items():
        specs.extend(p.get(action.lower(), []))
        if not specs:
            continue
        cid = p["command_id"]
        orders = []
        for i, spec in enumerate(specs, 1):
            tid = f"{cid}.{action[0]}{i}"
            order, = build_orders(dict(p, action=action, legs=[dict(spec, intent_id=tid)]),
                                  s.config, plan, s.now)
            check(order.qty == decimal(spec["qty"]), "SIZE_PRECISION")
            check(order.limit_px == decimal(spec["limit_px"]), "PRICE_PRECISION")
            integer(s.now + s.config.order_latency_ms + order.ttl + s.config.cancel_latency_ms)
            if "order_id" in spec:
                trial.replacement(order, spec["order_id"], policy=plan.position_policy)
            orders.append(order)
        minimum = p.get("min_profit_usd") if action == "ADD" else None
        # At ACK the tighter stop is already live. Compare the rolling profit
        # against the same pre-change stop as at preview, never move it back.
        prior_stop = s.plan.stop if preview else s.plan.adjustment["prior_stop"]
        if not trial.review(orders, plan, minimum=minimum, prior_stop=prior_stop,
                            staged=True):
            raise ValueError(trial.log[-1]["reason"])
    if plan.position_policy:
        exiting = any(o.command_id == p["command_id"] and exits_now(s, o) for o in s.live())
        check(not (exiting and increases(p, s)), "MIXED_EXIT_INCREASE")
    return s, plan


def _install(r, staged, plan, cid):
    r.commit_plan(plan, command_id=cid)
    r.s.orders, r.s.timers = staged.orders, staged.timers
    if plan.position_policy and any(o.command_id == cid and exits_now(r.s, o) for o in r.s.live()):
        r.begin_reduction()
    r.record("PLAN_APPLIED", command_id=cid, plan_id=plan.plan_id, **mandate.revision(r, plan))
    r.dirty = True


def manage(r, p):
    s, cid = r.s, p["command_id"]
    _check(s, p)
    check(not s.plan.adjustment, "PLAN_PENDING")
    ids = _targets(p)
    for oid in ids:
        o = s.orders.get(oid)
        check(o and o.plan_id == s.plan.plan_id and o.active and o.can_rest
              and o.status != "CANCEL_PENDING" and o.origin != "GUARD", "NOT_CANCELABLE")
    staged, plan = _candidate(r, p, preview=True)
    follow = any(k in p for k in ("replace", "add", "reduce"))
    if ids and follow:
        at = integer(s.now + s.config.cancel_latency_ms)
        check(at + s.config.order_latency_ms < p["valid_until_ms"], "EXPIRED")
        for leg in [*p.get("add", []), *p.get("reduce", []), *p.get("replace", [])]:
            integer(at + s.config.order_latency_ms + leg.get("rest_ttl_ms", 0) + s.config.cancel_latency_ms)
    r.record("APPROVED", command_id=cid, reason="OK", risk={})
    if not ids:
        _install(r, staged, plan, cid)
        return
    # Tighten immediately. No replacement or recovered size before cancellation ACKs.
    prior_stop = s.plan.stop
    s.plan.position_policy = plan.position_policy
    if "stop_mark_px" in p or "trim" in p:
        # Only the protective portion takes effect now. Never restore a spent
        # authorization (including a trim) when the cancel ACK arrives.
        r.commit_plan(replace(s.plan, stop=plan.stop, protection_version=plan.protection_version,
                              trim=plan.trim))
    for oid in ids:
        o = s.orders[oid]
        if o.origin == "TP":
            s.plan.tp, s.plan.tp_refresh = None, False
        r.cancel(o, "REPLAN")
    if plan.position_policy and any(o.command_id == cid and exits_now(staged, o) for o in staged.live()):
        r.begin_reduction()
    if follow:
        s.plan.adjustment = dict(command=deepcopy(p), filled=len(s.fills), prior_stop=prior_stop)
        r.schedule("REPLAN", cid, at)
        r.record("PLAN_PENDING", plan_id=s.plan.plan_id, command_id=cid)
    else:
        r.record("PLAN_APPLIED", plan_id=s.plan.plan_id, command_id=cid, **mandate.revision(r, s.plan))


def abort(r, reason, *, increases_only=False):
    plan = r.s.plan
    if plan and plan.adjustment:
        if increases_only and not increases(plan.adjustment["command"], r.s):
            return
        cid = plan.adjustment["command"]["command_id"]
        plan.adjustment = None
        r.s.timers.pop("REPLAN/" + cid, None)
        r.record("PLAN_ABORTED", command_id=cid, plan_id=plan.plan_id, reason=reason)
        r.dirty = True


def activate(r, cid):
    s = r.s
    pending = s.plan and s.plan.adjustment
    if not pending or pending["command"]["command_id"] != cid:
        return
    p = pending["command"]
    try:
        _check(s, p)
        for oid in _targets(p):
            o = s.orders[oid]
            check(o.status == "FILLED" or (o.status == "CANCELED" and o.reason == "REPLAN"),
                  "CANCEL_UNCONFIRMED")
        # Repricing inherits only that order's confirmed remainder. Independent
        # new orders require the original inventory, including its cost basis.
        if p.get("add") or p.get("reduce"):
            check(len(s.fills) == pending["filled"], "FILL_DURING_CANCEL")
        if s.plan.position_policy >= 4:
            check_capacity(s, p)
        staged, plan = _candidate(r, p, preview=False)
        plan.adjustment = None
        _install(r, staged, plan, cid)
    except ValueError as exc:
        abort(r, str(exc))


def validate_targets(s, plan, entries):
    """Fixed-size TP levels. Never reserve against an unfilled entry."""
    cfg = s.config
    check("Trade" not in s.gaps, "TRADE_GAP")
    total = ZERO
    worst = max(plan.side * px for o in entries for px, _ in o.routes(cfg))
    latest = max(max(o.valid_until_ms + o.ttl + cfg.cancel_latency_ms, o.fallback_until)
                 for o in entries)
    for level in plan.ladder:
        px, qty = decimal(level["limit_px"]), decimal(level["qty"])
        check(quantize_perp_price(px, cfg.sz_decimals, is_buy=plan.side < 0) == px, "PRICE_PRECISION")
        check(quantize_size(qty, cfg.sz_decimals) == qty, "SIZE_PRECISION")
        check(plan.side * px > worst, "INVALID_TAKE_PROFIT")
        if "rest_ttl_ms" in level:
            check(level["rest_ttl_ms"] > cfg.order_latency_ms, "INVALID_TP_WINDOW")
            integer(level["rest_ttl_ms"] + latest + cfg.cancel_latency_ms)
        else:
            check(cfg.strategy, "INVALID_TP_WINDOW")
        total += qty
    check(total <= sum(o.qty for o in entries), "REDUCE_LIMIT")


def allocate(plan, qty):
    # Use OPEN fills in declared priority order, at most once. A reduction
    # or ordinary ADD must never resurrect a sold/canceled slice.
    for target in plan.ladder:
        left = decimal(target["qty"]) - target.get("allocated", ZERO)
        part = min(left, qty)
        if part:
            target["allocated"] = target.get("allocated", ZERO) + part
            target["due"] = target.get("due", ZERO) + part
            qty -= part
        if not qty:
            break


def attach(r):
    s, plan = r.s, r.s.plan
    if plan.started_ms is None or plan.exit_reason or not s.account.qty:
        return
    if not any(t.get("due") for t in plan.ladder):
        return
    if s.receipts or s.frozen or not s.fresh("Book") or plan.adjustment:
        return
    live = s.live()
    if any(o.usage in ("IMMEDIATE_REDUCE", "IMMEDIATE_CLOSE") for o in live):
        return
    free = abs(s.account.qty) - sum((o.remaining for o in live if o.reduce_only), ZERO)
    for i, t in enumerate(plan.ladder):
        if not t.get("due"):
            continue
        persistent = "rest_ttl_ms" not in t
        if persistent and target_block(s):
            continue
        until, ttl = target_window(s, t, plan.started_ms)
        qty = min(t.pop("due"), free)
        r.dirty = True
        try:
            check(persistent or ttl > 0, "EXPIRED")
            check(qty > 0, "REDUCE_LIMIT")
            plan.tp_generation += 1
            oid = f"~tp/{plan.plan_id}/{plan.tp_generation}"
            spec = dict(command_id=oid, decision_id=plan.plan_id, action="REDUCE",
                        qty=qty, limit_px=t["limit_px"], rest_ttl_ms=ttl,
                        execution="GTC", valid_until_ms=until)
            order, = build_orders(spec, s.config, plan, s.now)
            order.origin = "TP_LADDER"
            order.batch_id = f"{plan.plan_id}.tp.{i}"
            if not r.review([order], plan):
                raise ValueError(r.log[-1]["reason"])
            free -= qty
        except ValueError as exc:
            r.record("TP_UNAVAILABLE", plan_id=plan.plan_id, reason=str(exc))


def target_window(s, target, start_ms):
    """Arrival authorization and resting lifetime are independent."""
    arrival = s.now + s.config.order_latency_ms
    if "rest_ttl_ms" not in target:
        return arrival + 1, 0
    until = start_ms + target["rest_ttl_ms"]
    return until, until - arrival


def target_block(s):
    """Do not reactivate an unaccepted target before checking its stop."""
    if s.receipts or s.frozen:
        return "RECONCILING"
    if "Trade" in s.gaps:
        return "TRADE_GAP"
    if not s.fresh("Mark"):
        return "STALE_MARK"
    if not s.fresh("Book") or s.plan.exit_book_after_ms is not None:
        return "STALE_BOOK"


def defer_target(r, order, reason="RECONCILING"):
    """Restore only the unaccepted quantity, never a filled or canceled slice."""
    plan = r.s.plan
    if plan.ladder:
        level = plan.ladder[int(order.batch_id.rsplit(".", 1)[1])]
        level["due"] = level.get("due", ZERO) + order.remaining
    elif plan.tp and not plan.exit_reason:
        plan.tp_refresh = True
    r.finish(order, reason)
