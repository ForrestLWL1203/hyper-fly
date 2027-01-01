"""A single-use, version-bound path from a complete model reply to paper commands."""

from dataclasses import dataclass
from decimal import localcontext
import re
from typing import TYPE_CHECKING

from fly.execution_plan import increases, pending_change, restore_room, retired
from fly.margin import max_leverage
from fly.model import (CURRENT_POSITION_POLICY, ORDER_WORKSPACE, check, integer, supports_policy,
                       validate_command, validate_leg)
from fly.precision import CONTEXT, ZERO, decimal
from fly.protection import exit_price
from fly.wake.scheduler import idle_account
from .entry_memory import economics, reservation
from .field_issue import ExitCorrection
from .ledger import can_cancel
from .legs import validate_stop, validate_trade
from .ranges import bind_ranges, offered
from .response import direct_exit
from .wire import ENTRY_NOTES, decode

if TYPE_CHECKING:
    from .context import Frozen

SCHEMA = "decision.2"
DEFAULT_TIMEOUT_MS = 30_000


def aligned(state, market, *, after=0):
    """Only a current in-process projection may authorize increased exposure."""
    if not isinstance(market, dict) or market.get("source") == "cached_observation":
        return False
    try:
        hl = market["venues"]["hl"]
        execution = market["execution"]
        return bool(
            market["as_of_ms"] == state.now
            and integer(market["through_cursor"]) >= after
            and execution["fresh_book_and_mark"] is True
            and execution.get("executable", True) is True
            and state.fresh("Book")
            and state.fresh("Mark")
            and hl["book"]["book_id"] == state.book.book_id
            and decimal(hl["context"]["mark"]) == state.mark
        )
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


def _can_arm(state):
    return (idle_account(state) and "Trade" not in state.gaps and state.trade_ms >= 0
            and 0 <= state.now - state.trade_ms <= state.config.stale_ms)


def _check_start(state, market, trigger):
    """Never admit an already satisfied path or infer a trade from mark/mid."""
    check(_can_arm(state), "STALE_EXECUTION")
    try:
        hl = market["venues"]["hl"]
        stamp = hl["health"]["trade"]
        check(stamp["status"] == "ok" and stamp["exchange_ms"] == state.trade_ms
              and stamp["age_ms"] == state.now - state.trade_ms, "STALE_EXECUTION")
        last = decimal(hl["flow"]["last_px"])
        check(last > ZERO, "STALE_EXECUTION")
    except (KeyError, TypeError, ValueError):
        raise ValueError("STALE_EXECUTION") from None
    if "zone" in trigger:
        # Zone membership uses the next fresh print, not an inferred crossing.
        return
    first = decimal(trigger["value"])
    check(last < first if trigger["operator"] == ">=" else last > first, "TRIGGER_ALREADY_MET")


def permissions(state, refs, records, actions, *, executable, timeout_ms):
    """Bind only visible, confirmed remainders. A new order never inherits them by inference."""
    cfg, pos, plan = state.config, state.account.qty, state.plan
    tier_block = bool(pos and cfg.strategy and state.fresh("Mark")
                      and state.effective_leverage > max_leverage(abs(pos) * state.mark, cfg.tiers))
    live = state.live()
    terminal = bool(plan and plan.validity == "invalid")
    locked = bool(plan and plan.mandate)
    if (terminal or locked) and "ADD" in actions:
        actions.remove("ADD")
    unsettled = cfg.strategy and pending_change(live)
    reserved = sum((o.remaining for o in live if o.reduce_only), ZERO)
    cancel = {refs[o.order_id]: o.order_id for o in state.orders.values() if can_cancel(o)}
    replacements = {}
    add_only = "ADD" not in actions
    used = {o.parent for o in state.orders.values() if o.parent}
    for row in records:
        if row["kind"] != "ORDER_END" or row["reason"] != "USER":
            continue
        oid = row["order_id"]
        o = state.orders[oid]
        if (
            oid in used
            or oid in state.receipts
            or not o.can_rest
            or o.status != "CANCELED"
            or o.reason != "USER"
            or not o.canceled
            or (cfg.strategy and retired(state, o))
        ):
            continue
        if plan and plan.plan_id == o.plan_id and pos:
            if o.reduce_only:
                routes = [a for a in ("REDUCE", "CLOSE") if a in actions]
            elif locked or terminal or (plan.single_entry and o.intent_id == plan.primary_intent):
                # Once the entry is canceled, only its already authorized,
                # program-managed completion belongs to that same intent.
                continue
            else:
                # A partial entry or a previously counted adverse intent can
                # still be completed. Never grant a new independent add here.
                if (
                    add_only
                    and state.mode == "RUNNING"
                    and (
                        o.intent_id == plan.primary_intent
                        or (cfg.strategy and (o.opening or o.intent_id in plan.adverse_intents))
                    )
                    and executable and not tier_block
                    and "CLOSE" in actions
                    and not plan.protection_hold
                    and not plan.trim_pending
                    and not unsettled
                    and state.band == "NORMAL"
                ):
                    if "ADD" not in actions:
                        actions.append("ADD")
                    routes = ["ADD"]
                else:
                    routes = [] if add_only else ["ADD"]
        elif (
            not plan
            and "OPEN" in actions
            and o.action == "OPEN"
            and not o.filled
            and not any(r["plan_id"] == o.plan_id for r in state.rounds)
        ):
            routes = ["OPEN"]
        else:
            continue
        if routes:
            old = dict(
                order_id=oid,
                plan_id=o.plan_id,
                side=o.side,
                qty=format(o.canceled, "f"),
                actions=routes,
            )
            if cfg.strategy and "OPEN" in routes:
                old.update(entry_stop=format(o.entry_stop, "f"), entry_risk=format(o.entry_risk, "f"))
                if CURRENT_POSITION_POLICY >= 6:
                    previous = o.leverage or cfg.leverage
                    if not 1 <= previous <= cfg.contract_leverage or previous != int(previous):
                        continue  # The old mandate cannot be reissued under this contract limit.
                    old["leverage"] = int(previous)
            replacements[refs[oid]] = old
    management = {}
    if cfg.strategy and pos:
        management["held_wait_timer"] = 1
        if CURRENT_POSITION_POLICY >= 11:
            management["plan_guard"] = plan.validity
    if cfg.strategy and CURRENT_POSITION_POLICY >= 8 and (not plan or plan.single_entry):
        management["slippage_pct"] = format(cfg.exit_slippage_bps / 100, "f")
        if not plan or plan.position_policy >= 8:
            management["book_stop"] = True
        if pos and "CLOSE" in actions:
            management["market_close"] = 1
    if cfg.strategy and CURRENT_POSITION_POLICY >= 5 and "OPEN" in actions:
        # The engine locks the round budget at admission. Keep archived
        # snapshots on the wire format that required a model-supplied amount.
        management["program_budget"] = 1
        if CURRENT_POSITION_POLICY >= 6:
            management["max_leverage"] = cfg.contract_leverage
    if cfg.strategy and CURRENT_POSITION_POLICY >= 5 and (not plan or plan.single_entry):
        management["position_targets"] = 1
    if executable and "OPEN" in actions and _can_arm(state):
        management["entry_trigger"] = 1
    if any(o.awaiting_trigger for o in live):
        management["awaiting_trigger"] = True
    if cfg.strategy and plan and not plan.exit_reason and not plan.adjustment:
        if "CLOSE" in actions or (not pos and len(cancel) > 1):
            actions.append("MANAGE")
            if (pos and not locked and not terminal and executable and not tier_block
                    and state.mode == "RUNNING" and state.band == "NORMAL"
                    and not plan.protection_hold and not plan.trim_pending and not unsettled):
                management["can_increase"] = True
                room = restore_room(state)
                if room:
                    management["restore_room"] = format(room, "f")
    # Preserve the initial mandate and restore protocol for existing rounds.
    policy = CURRENT_POSITION_POLICY
    if plan and not plan.dynamic_add:
        policy = min(policy, 9 if plan.single_entry else 2)
    return dict(
        **management,
        # Version the decision input, leaving archived v2 frames reproducible.
        entry_reference=True,
        **(
            {"strategy": cfg.strategy, "market_reduce": True, "order_plan": 1,
             # Default and ceiling for command authorization, independent of
             # the worker's remaining request time and any resting order TTL.
             "default_ttl_ms": integer(
                 timeout_ms + cfg.order_latency_ms + cfg.cancel_latency_ms + 1_000
             ),
             "entry_completion": 1, "execution_plan": 1,
             # Keep existing rounds on their original entry/completion semantics.
             "position_policy": policy,
             "order_workspace": ORDER_WORKSPACE,
             **({"defensive_trim": 1} if "MANAGE" in actions and pos and not plan.trim_pending else {})}
            if cfg.strategy else {}
        ),
        deadline_ms=integer(state.now + integer(timeout_ms, minimum=1)),
        position=format(pos, "f"),
        reducible=format(max(ZERO, abs(pos) - reserved), "f"),
        sz_decimals=cfg.sz_decimals,
        order_latency_ms=cfg.order_latency_ms,
        cancel_latency_ms=cfg.cancel_latency_ms,
        cancel=cancel,
        replacements=replacements,
        add_replacement_only=add_only and "ADD" in actions,
    )


@dataclass(frozen=True)
class Ticket:
    """Private request handle. Only the short snapshot reference is echoed on the wire."""

    frame: "Frozen"
    blocked: bool
    snapshot_id: str

    @property
    def command_id(self):
        return "d-" + self.snapshot_id


@dataclass(frozen=True)
class Decision:
    command: dict
    notes: dict
    watch: list
    next_min: int
    review_after_cancel: bool


def _trade(cmd, source, f, now):
    p, action = f["protocol"], cmd["action"]
    check("complete_entry" not in source, "INVALID_FIELDS")
    if action == "OPEN" and p.get("entry_completion"):
        cmd["complete_entry"] = True
    if supports_policy(p):
        cmd["position_policy"] = p["position_policy"]
    cmd["plan_id"] = cmd["command_id"] if action == "OPEN" else f["plan_id"]
    retry = (f.get("idle_wait") or {}).get("retry")
    if action == "OPEN" and retry and retry["direction"] == source["direction"]:
        cmd["plan_id"] = p["retry_plan_id"]
        source["leverage"] = retry["leverage"]
    if action == "ADD" and p["add_replacement_only"]:
        check("replaces_order_id" in source, "REPLACEMENT_REQUIRED")
    if "replaces_order_id" in source:
        check("legs" not in source, "INVALID_REPLACEMENT")
        old = p["replacements"].get(source.pop("replaces_order_id"))
        check(old and action in old["actions"], "INVALID_REPLACEMENT")
        if action == "OPEN":
            check(
                source["direction"] == ("LONG" if old["side"] > 0 else "SHORT"),
                "INVALID_REPLACEMENT",
            )
            if supports_policy(p, 6):
                check(source.get("leverage") == old["leverage"], "LEVERAGE_MISMATCH")
            cmd["plan_id"] = old["plan_id"]
        check(decimal(source.get("qty")) <= decimal(old["qty"]), "REPLACEMENT_TOO_LARGE")
        cmd["replaces_order_id"] = old["order_id"]
    if "legs" in source:
        cmd["batch_id"] = cmd["command_id"]
        for i, leg in enumerate(source["legs"], 1):
            leg["intent_id"] = f"{cmd['command_id']}.{i}"
    elif (
        action == "REDUCE"
        and p.get("market_reduce")
        and source.get("execution") == "IOC"
        and "replaces_order_id" not in cmd
    ):
        # Generated by the server, never an extra field accepted from the AI.
        cmd["release_reductions"] = True
    cmd.update(source)
    validate_command(cmd)
    validate_trade(
        cmd,
        now=now,
        allow_alo=f["alo"],
        **{
            k: p[k]
            for k in (
                "sz_decimals",
                "position",
                "reducible",
                "order_latency_ms",
                "cancel_latency_ms",
            )
        },
    )


def _conflicting_increase(data, p, state):
    """Classify a decoded reply before expansion, capacity and trade preflight.

    A negative judgment must survive a veto of the accompanying increase.
    No executable leg is ever carried in the resulting journal command.
    """
    if data["action"] == "ADD":
        legs = data.get("legs", [data])
        if not isinstance(legs, dict):  # Compact ranges were validated by decode.
            check(legs, "INVALID_LEGS")
            for leg in legs:
                validate_leg(leg)
        return True
    if data["action"] == "MANAGE":
        for leg in data.get("replace", []):
            order = state.orders.get(p["cancel"].get(leg["order_id"]))
            check(order, "NOT_CANCELABLE")
            if not order.reduce_only:
                return True
        return bool(data.get("add"))
    return False


def _bind(ticket, choice, state, market, *, exit_only=False, idle_wait_only=False):
    f = ticket.frame.facts
    p = f["protocol"]
    now = state.now
    check(not ticket.blocked, "INPUT_LIMIT")
    check("command/" + ticket.command_id not in state.identities, "ALREADY_PROCESSED")
    check(f["now"] <= now < p["deadline_ms"], "REPLY_TIMEOUT")
    recheck = exit_only or idle_wait_only
    original = decimal(p["position"])
    check(
        state.execution_version == 2
        and (state.version >= f["account_version"] if recheck else state.version == f["account_version"])
        and state.config_version == f["config_version"]
        and state.config.strategy == p.get("strategy")
        and (state.plan.plan_id if state.plan else None) == f["plan_id"]
        and (state.account.qty * original > ZERO if exit_only else state.account.qty == original),
        "STALE_DECISION",
    )
    if recheck:
        # Only the session can attest to the *intervening* events. The gate
        # independently verifies everything visible at these two endpoints.
        check(supports_policy(p, 8) and not (exit_only and idle_wait_only)
              and not (state.frozen or state.receipts or state.gaps)
              and aligned(state, market, after=f["cut"]["market"]), "STALE_REQUEST")
        if exit_only:
            plan = state.plan
            check(plan and not (plan.exit_reason or plan.adjustment or plan.trim_pending)
                  and (state.mode == "RUNNING" or state.manage_paused)
                  and not any(o.usage in ("IMMEDIATE_CLOSE", "IMMEDIATE_REDUCE")
                              for o in state.live()), "STALE_REQUEST")
        else:
            check(idle_account(state), "STALE_REQUEST")
    item = dict(
        id=ticket.snapshot_id[:12],
        actions=f["ledger"]["actions"],
        held=f["held"],
        min_minutes=f["policy"]["min_minutes"],
        default_minutes=f["policy"]["default_minutes"],
        max_minutes=f["policy"]["max_minutes"],
        idle_wait=f.get("idle_wait"),
        default_ttl_ms=p.get("default_ttl_ms"),
        review_gate=f.get("review_gate", {}).get("id"),
        strategy=p.get("strategy"),
        execution_plan=p.get("execution_plan"),
        position_targets=p.get("position_targets"),
        market_close=p.get("market_close"),
        management=p.get("management"),
        held_wait_timer=p.get("held_wait_timer"),
        program_budget=p.get("program_budget"),
        dynamic_add=supports_policy(p, 10),
        max_leverage=p.get("max_leverage") if supports_policy(p, 6) else None,
        single_entry=supports_policy(p, 3),
        entry_trigger=p.get("entry_trigger"),
        defensive_trim=p.get("defensive_trim"),
        range_plan=offered(p),
    )
    data = decode(choice, item)
    action = data["action"]
    immediate = direct_exit(item, data)
    if exit_only:
        check(immediate, "STALE_REQUEST")
    if idle_wait_only:
        check(action == "WAIT", "STALE_REQUEST")
    expiry = (
        p["deadline_ms"]
        if action == "WAIT"
        else integer(f["now"] + integer(data.pop("ttl_ms"), minimum=1))
    )
    check(now < expiry, "EXPIRED")
    guarded = ("plan_guard" in p and not exit_only
               and "plan_state" not in data.get("exit_defaults", ()))
    veto = (guarded and data["plan_state"] != "valid" and _conflicting_increase(data, p, state))
    ranges = [] if veto else bind_ranges(data, f, state)
    data.pop("id")
    data.pop("action")
    minutes = data.pop("next_min")
    requested = minutes
    if action == "WAIT":
        minutes = reservation(item["idle_wait"], data.get("watch", []), minutes)
        if data.get("plan_state") == "valid":
            minutes = max(minutes, p.get("repeat_hold_min", 0))
    if (action == "OPEN" and data.get("trigger")) or (action == "WAIT" and p.get("awaiting_trigger")):
        minutes = max(minutes, p.get("trigger_review_min", 0))
    integer(now + minutes * 60_000)
    notes = {k: data.pop(k) for k in (*ENTRY_NOTES, "plan_state", "review", "style_use",
                                       "continuation", "continuation_issue", "wave", "wave_issue") if k in data}
    if requested != minutes:
        notes["requested_minutes"] = requested
    if "wait_timer" in data:
        notes["wait_timer"] = data.pop("wait_timer")
    if "exit_defaults" in data:
        notes["exit_defaults"] = data.pop("exit_defaults")
    if "watch_skipped" in data:
        notes["watch_skipped"] = data.pop("watch_skipped")
    if ranges:
        notes["ranges"] = ranges
    if item["review_gate"]:
        notes["review_window"] = item["review_gate"]
        if "review_vote" in data:
            notes["review_vote"] = data.pop("review_vote")
    watch = data.pop("watch", [])
    for key in ("cancel_other", "change"):
        if key in data:
            notes[key] = data.pop(key)
    if any("setup" in c for c in watch):
        notes["setup_estimates"] = {c["id"]: economics(c, state.config) for c in watch if "setup" in c}
    review = data.pop("review_after_cancel", False)
    cmd = dict(
        command_id=ticket.command_id,
        decision_id=ticket.command_id,
        snapshot_id=ticket.snapshot_id,
        account_version=state.version,
        config_version=f["config_version"],
        action=action,
        valid_until_ms=expiry,
    )
    if guarded:
        cmd.update(plan_id=f["plan_id"], plan_state=notes["plan_state"])
    if veto:
        cmd["revoke_only"] = True
        validate_command(cmd)
        return Decision(cmd, notes, [], minutes, False)
    if action == "MANAGE":
        def resolve(ref):
            oid = p["cancel"].get(ref)
            o = state.orders.get(oid)
            check(o and o.active and o.can_rest and o.status != "CANCEL_PENDING", "NOT_CANCELABLE")
            return oid

        if "cancel" in data:
            data["cancel"] = [resolve(ref) for ref in data["cancel"]]
        for leg in data.get("replace", []):
            leg["order_id"] = resolve(leg["order_id"])
            check(state.orders[leg["order_id"]].reduce_only or "rest_ttl_ms" in leg,
                  "MISSING_LEG")
        cmd.update(data, plan_id=f["plan_id"])
        if supports_policy(p):
            cmd["position_policy"] = p["position_policy"]
        validate_command(cmd)
        if not item["held"]:
            check(set(data) == {"cancel"}, "FLAT")
        if "stop_mark_px" in data:
            check("PROTECT" in item["actions"], "NOT_ALLOWED")
            validate_stop(cmd, state)
        if data.get("trim") is not None:
            check("PROTECT" in item["actions"], "STALE_MARK")
        if increases(cmd, state):
            check(p.get("can_increase"), "INCREASE_BLOCKED")
            check(aligned(state, market, after=f["cut"]["market"]), "STALE_EXECUTION")
        if "restore_qty" in data:
            check(decimal(data["restore_qty"]) <= decimal(p.get("restore_room", "0")), "RESTORE_LIMIT")
        if "add" in data and ("ADD" not in item["actions"] or p["add_replacement_only"]):
            check("restore_qty" in data or any(not state.orders[o].reduce_only
                                               for o in data.get("cancel", [])), "ADD_LIMIT")
        for group in ("add", "reduce", "replace"):
            for leg in data.get(group, []):
                check(leg["execution"] == "IOC" or f["alo"], "TRADE_GAP")
    elif action == "PROTECT":
        # No trade leg, quantity, client-supplied plan identity or order latency.
        # The active ticket already binds the position, round and ledger version.
        cmd["stop_mark_px"] = data.pop("stop_mark_px")
        check(not data, "INVALID_FIELDS")
        validate_command(cmd)
        validate_stop(cmd, state)
    elif action in ("WAIT", "CANCEL"):
        if action == "CANCEL":
            oid = p["cancel"].get(data.pop("order_id"))
            check(oid and oid in state.orders and can_cancel(state.orders[oid]), "NOT_CANCELABLE")
            order = state.orders[oid]
            if review:
                check(
                    order.can_rest and order.active and order.status != "CANCEL_PENDING",
                    "INVALID_CANCEL_WATCH",
                )
            cmd["order_id"] = oid
        check(not data, "INVALID_FIELDS")
        validate_command(cmd)
    else:
        if action in ("OPEN", "ADD"):
            check(aligned(state, market, after=f["cut"]["market"]), "STALE_EXECUTION")
        if "trigger" in data:
            _check_start(state, market, data["trigger"])
            integer(now + data["trigger"]["ttl_ms"] + p["order_latency_ms"])
        if immediate:
            qty = format(abs(state.account.qty), "f")
            if data["execution"] == "MARKET":
                # An explicit instruction to take existing depth once. Never
                # infer market authorization from a missing or outdated limit.
                check(aligned(state, market, after=f["cut"]["market"]), "STALE_EXECUTION")
                price = exit_price(state)
                check(price is not None, "STALE_EXECUTION")
                data.update(execution="IOC", qty=qty, limit_px=format(price, "f"))
                notes["market_close"] = True
            elif exit_only:
                # Only an exact full size from the original snapshot can
                # follow intervening fills. Otherwise preserve the literal
                # size and require an exact match at admission, never round.
                if decimal(data["qty"]) == abs(original):
                    data["qty"] = qty
            if exit_only:
                f = dict(f, protocol=dict(p, position=format(state.account.qty, "f")))
        try:
            proposed = data.get("leverage")
            _trade(cmd, data, f, now)
            if action == "OPEN" and proposed != cmd.get("leverage"):
                notes["retry_leverage"] = dict(proposed=proposed, locked=cmd["leverage"])
        except ValueError as exc:
            if immediate and str(exc) in ("CLOSE_SIZE", "PRICE_PRECISION", "SIZE_PRECISION"):
                raise ExitCorrection(str(exc)) from None
            raise
        if p.get("strategy") and action in ("OPEN", "ADD"):
            validate_stop(cmd, state)
    return Decision(cmd, notes, watch, minutes, review)


class Gate:
    """Called serially by the ledger writer. No model call or engine mutation here."""

    def __init__(self):
        self._active = None

    def issue(self, frame, *, blocked=False):
        check(frame.facts["schema"] == SCHEMA, "PROTOCOL_VERSION")
        self._active = Ticket(frame, blocked, frame.fingerprint)
        return self._active

    def expire(self, ticket, *, now):
        if ticket is None or ticket is not self._active:
            return "STALE_REQUEST"
        check(now >= ticket.frame.facts["protocol"]["deadline_ms"], "EARLY_TIMEOUT")
        self._active = None
        return "INPUT_LIMIT" if ticket.blocked else "REPLY_TIMEOUT"

    def discard(self, ticket):
        """Retire a failed or superseded call without decoding a late reply."""
        if ticket is self._active:
            self._active = None

    def receive(self, ticket, choice, *, state, market, superseded=False,
                exit_only=False, idle_wait_only=False):
        check(ticket is not None and ticket is self._active, "STALE_REQUEST")
        self._active = None
        check(not superseded, "STALE_REQUEST")
        try:
            with localcontext(CONTEXT):
                return _bind(ticket, choice, state, market, exit_only=exit_only, idle_wait_only=idle_wait_only)
        except ExitCorrection:
            raise
        except ValueError as exc:
            # Schema validators can append untrusted field names. Never reflect them.
            code = str(exc).partition(":")[0]
            raise ValueError(
                code if re.fullmatch("[A-Z][A-Z0-9_]*", code) else "INVALID_REPLY"
            ) from None
