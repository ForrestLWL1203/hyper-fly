"""Read-only summaries for offline replay. All money and quantities remain Decimal."""

import json
from collections import Counter, defaultdict
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import asdict
from datetime import date, timedelta
from decimal import Decimal, localcontext

from .ledger import value_account
from .precision import CONTEXT, ZERO
from .risk import assess
from .state import State


def _day(key):
    # State stores UTC days since the epoch. Preserve preformatted labels too.
    if str(key).isdigit() and int(key) <= (date.max - date(1970, 1, 1)).days:
        return (date(1970, 1, 1) + timedelta(days=int(key))).isoformat()
    return str(key)


def _audit(state, records):
    commands = {
        k.removeprefix("command/"): json.loads(v)
        for k, v in state.identities.items()
        if k.startswith("command/")
    }
    reviews, skipped, gap_counts, resting = {}, {}, Counter(), {}
    unresolved = 0
    for row in records:
        kind = row["kind"]
        if kind in ("APPROVED", "REJECTED"):
            cid = row["command_id"]
            original = commands.get(cid, {})
            reviews[cid] = {
                **row,
                **{k: original[k] for k in ("decision_id", "snapshot_id", "action") if k in original},
            }
        elif kind == "GAP":
            gap_counts[row["stream"]] += 1
        elif kind == "EXPIRY_SKIPPED":
            skipped[row["order_id"]] = row["reason"]
        elif kind == "RESTING":
            resting[row["order_id"]] = row.get("note")
        elif kind in ("PLAN_PENDING", "PLAN_ABORTED", "PLAN_APPLIED"):
            # Keep the initial approval intact if a cancellation race prevents
            # the rest of the batch from being installed.
            review = reviews.setdefault(row["command_id"], dict(kind=kind, action="MANAGE"))
            review["plan_result"] = kind
            if kind == "PLAN_ABORTED":
                review["plan_reason"] = row["reason"]
        elif kind == "LIQUIDATION_UNRESOLVED":
            unresolved += 1
    gaps = dict(
        active=sorted(state.gaps),
        events=dict(gap_counts),
        uncertain_rounds=[r["plan_id"] for r in state.rounds if r["uncertain"]],
        unresolved_liquidation_events=unresolved,
    )
    # Partial ledgers may start after the resting event. A maker fill still
    # proves that the residual GTC was posted. A taker fill alone does not.
    for fill in state.fills:
        if fill["role"] == "maker" and state.orders[fill["order_id"]].execution == "GTC":
            resting.setdefault(fill["order_id"], None)
    return commands, reviews, skipped, gaps, resting


def _maker_evidence(state, gaps, resting):
    unknown = {
        slot["order_id"] for slots in state.queues.values() for slot in slots if slot["ready_ms"] is None
    }
    history = {oid for oid, note in resting.items() if note == "QUEUE_UNKNOWN"}
    result = dict(
        queue_unknown_orders=len(history | unknown),
        queue_unknown_active=len(unknown),
        queue_uncertain_orders=sum(o.reason == "QUEUE_UNCERTAIN" for o in state.orders.values()),
        gap_events=sum(gaps["events"].values()),
        trade_gap_events=gaps["events"].get("Trade", 0),
    )
    # The same public print can feed several orders and even two evidence
    # groups. Quantities are allocated once, and prints are unique per group.
    maker = [f for f in state.fills if f["role"] == "maker"]
    for kind in ("same_price", "through_trade_estimate"):
        rows = [f for f in maker if f.get("evidence") == kind]
        result[kind] = dict(
            trade_count=len({f["source"] for f in rows}),
            fill_count=len(rows),
            qty=sum((f["qty"] for f in rows), ZERO),
        )
    result["trade_count"] = len({f["source"] for f in maker if f.get("source")})
    posted = [o for o in state.orders.values() if _posted(o, resting)]
    result["fully_filled_orders"] = sum(o.filled == o.qty for o in posted)
    result["partially_filled_orders"] = sum(0 < o.filled < o.qty for o in posted)
    result["unfilled_orders"] = sum(not o.filled for o in posted)
    return result


def _posted(order, resting):
    return order.can_rest and (
        order.order_id in resting
        or (order.execution == "ALO" and order.filled > 0)
        or order.status in ("RESTING", "PARTIAL", "CANCEL_PENDING")
    )


def _execution_stats():
    return dict(
        requested=0,
        active=0,
        posted=0,
        filled_orders=0,
        filled_qty=ZERO,
        canceled_qty=ZERO,
        fee=ZERO,
        rejected=Counter(),
        first_fill_total_ms=0,
    )


def _legs(command):
    if command.get("action") == "MANAGE":
        for key in ("add", "reduce", "replace"):
            yield from command.get(key, ())
    else:
        yield from command.get("legs", [command])


def _orders(state, commands, reviews, skipped, resting):
    stats = defaultdict(_execution_stats, {key: _execution_stats() for key in ("IOC", "ALO")})
    applied, rejected, filled_adds = set(), set(), set()
    followups = {o.command_id for o in state.orders.values() if o.parent or o.origin != "AI"}
    for cid, review in reviews.items():
        command = commands.get(cid, review)
        if (command.get("action") == "MANAGE" and command.get("add")) or (
            command.get("action") == "ADD"
            and "replaces_order_id" not in command
            and cid not in followups
        ):
            applied.add(cid)
            if review["kind"] == "REJECTED":
                rejected.add(cid)
        if review["kind"] == "REJECTED":
            for leg in _legs(command):
                if leg.get("execution") in ("IOC", "ALO", "GTC"):
                    stat = stats[leg["execution"]]
                    stat["requested"] += 1
                    stat["rejected"][review["reason"]] += 1

    by_order = defaultdict(list)
    for fill in state.fills:
        by_order[fill["order_id"]].append(fill)
    queue = {slot["order_id"]: slot for slots in state.queues.values() for slot in slots}
    placed, filled, details = set(), set(), {}
    by_usage = Counter()
    for o in state.orders.values():
        # An expiry or replacement creates a new order but belongs to the same
        # trading decision. Automatic protection and TP have no new AI decision.
        root = o
        while root.parent:
            root = state.orders[root.parent]
        if root.origin == "AI" or root.usage == "DEFENSIVE_TRIM":
            placed.add(root.decision_id)
            if root.action == "ADD":
                applied.add(root.command_id)
            if o.filled:
                filled.add(root.decision_id)
                if root.action == "ADD":
                    filled_adds.add(root.decision_id)
        command = commands.get(o.command_id, commands.get(root.command_id, {}))
        leg = next((leg for leg in _legs(command) if leg.get("intent_id") == o.intent_id), command)
        rows = by_order[o.order_id]
        fee = sum((f["fee"] for f in rows), ZERO)
        avg = sum((f["px"] * f["qty"] for f in rows), ZERO) / o.filled if o.filled else None
        first = rows[0]["time_ms"] - o.created_ms if rows else None
        last = rows[-1]["time_ms"] - o.created_ms if rows else None
        delta = (avg - o.reference_px) * o.side if avg and o.reference_px else None
        usage = "TAKE_PROFIT" if o.origin in ("TP", "TP_LADDER") else o.usage or o.action
        by_usage[usage] += 1
        stat = stats[o.execution]
        stat["requested"] += 1
        stat["active"] += int(o.active)
        stat["filled_qty"] += o.filled
        stat["canceled_qty"] += o.canceled
        stat["fee"] += fee
        if rows:
            stat["filled_orders"] += 1
            stat["first_fill_total_ms"] += first
        if _posted(o, resting):
            stat["posted"] += 1
        if o.status == "REJECTED" or o.reason in (
            "POST_ONLY_WOULD_TAKE",
            "BOOK_UNAVAILABLE",
            "SELF_CROSS",
        ):
            stat["rejected"][o.reason] += 1
        expiry = leg.get("on_expiry", {"action": "CANCEL_WAIT"}) if o.can_rest else None
        maker_qty = Counter()
        for f in rows:
            if f["role"] == "maker":
                maker_qty[f.get("evidence", "unknown")] += f["qty"]
        details[o.order_id] = dict(
            command_id=o.command_id,
            decision_id=o.decision_id,
            intent_id=o.intent_id,
            root_decision_id=root.decision_id if root.origin == "AI" or root.usage == "DEFENSIVE_TRIM" else None,
            plan_id=o.plan_id,
            batch_id=o.batch_id,
            config_version=o.config_version,
            snapshot_id=command.get("snapshot_id"),
            origin=o.origin,
            parent=o.parent,
            side=o.side,
            action=o.action,
            usage=usage,
            status=o.status,
            reason=o.reason,
            created_ms=o.created_ms,
            accepted_ms=o.accepted_ms if o.accepted_seq else None,
            execution=o.execution,
            qty=o.qty,
            filled=o.filled,
            canceled=o.canceled,
            remaining=o.remaining,
            limit_px=o.limit_px,
            entry_px=o.entry_px,
            reference_px=o.reference_px,
            avg_px=avg,
            adverse_px=delta,
            fill_count=len(rows),
            fee=fee,
            maker_qty=dict(maker_qty),
            initial_queue_note=resting.get(o.order_id),
            first_fill_ms=first,
            last_fill_ms=last,
            queue=queue.get(o.order_id),
            on_expiry=expiry,
            expiry_authorized=bool(
                o.fallback_px is not None
                and state.now < o.fallback_until
                and (o.active or (o.reason == "EXPIRY" and o.order_id in state.receipts))
            ),
            expiry_skipped=skipped.get(o.order_id),
        )
        if o.trigger:
            details[o.order_id].update(
                trigger=deepcopy(o.trigger),
                trigger_step=o.trigger_step, triggered_ms=o.triggered_ms, expires_ms=o.valid_until_ms,
            )
        if o.execution == "GTC":
            details[o.order_id]["by_role"] = {
                role: dict(
                    qty=sum((f["qty"] for f in rows if f["role"] == role), ZERO),
                    fee=sum((f["fee"] for f in rows if f["role"] == role), ZERO),
                )
                for role in ("maker", "taker")
            }
    for stat in stats.values():
        total = stat.pop("first_fill_total_ms")
        stat["mean_first_fill_ms"] = (
            Decimal(total) / stat["filled_orders"] if stat["filled_orders"] else None
        )
        stat["rejected"] = dict(stat["rejected"])
    orders = dict(
        count=len(details),
        active=len(state.live()),
        by_execution=dict(stats),
        by_status=dict(Counter(o.status for o in state.orders.values())),
        by_usage=dict(by_usage),
    )
    decisions = dict(
        placed=len(placed),
        filled=len(filled),
        add_requested=len(applied),
        add_rejected=len(rejected),
        add_filled=len(filled_adds),
    )
    return orders, decisions, details


def summary(state: State, records: Iterable[dict]) -> dict:
    """Group the ledger and its derived events without changing either."""
    with localcontext(CONTEXT):
        cfg, a = state.config, state.account
        commands, reviews, skipped, gaps, resting = _audit(state, records)
        orders, decisions, details = _orders(state, commands, reviews, skipped, resting)
        risk = assess(a, cfg, state.plan, state.mark, state.live()) if state.plan else None
        reserved = risk.reserved if risk else ZERO
        # Before the first mark a flat account has zero notional at any price.
        valuation = state.mark if a.qty or state.mark else Decimal(1)
        account = {
            **asdict(a),
            **value_account(a, valuation, state.effective_leverage, cfg.tiers, reserved),
            "entry_px": a.entry_px,
            "reserved": reserved,
            "mark": state.mark or None,
        }
        fills = dict(
            count=len(state.fills),
            by_role=dict(Counter(f["role"] for f in state.fills)),
            by_evidence=dict(Counter(f.get("evidence", "unknown") for f in state.fills)),
        )
        fees = {
            role: sum((f["fee"] for f in state.fills if f["role"] == role), ZERO)
            for role in ("maker", "taker")
        }
        fees["total"] = a.fees
        controls = dict(
            mark_fresh=state.fresh("Mark"),
            book_fresh=state.fresh("Book"),
            stop_distance_usd=cfg.stop_distance_usd,
            pending_receipts=sorted(state.receipts),
            exposure_target=cfg.exposure_target,
            exposure_hard=cfg.exposure_hard,
            risk_target=cfg.risk_target,
            risk_buffer=cfg.risk_buffer,
        )
        plan = asdict(state.plan) if state.plan else None
        if plan:
            plan.pop("risk_lots")
            if not plan["trim"]:
                plan.pop("trim")
            plan.pop("position_policy")
            plan.pop("increase_cut_ms")
            plan.pop("mark_gap_evidence")
            if plan["validity"] == "valid":
                plan.pop("validity")
            if plan["validity_command_id"] is None:
                plan.pop("validity_command_id")
            if cfg.strategy:
                plan.pop("stop_distance_usd")
                plan["adverse_intents"] = sorted(plan["adverse_intents"])
            else:
                for key in (
                    "protection_version",
                    "initial_stop",
                    "profit_floor",
                    "adverse_intents",
                    "opening_notional",
                    "protection_hold",
                    "settled_net",
                ):
                    plan.pop(key)
        if cfg.strategy:
            controls.pop("stop_distance_usd")
            controls.update(
                strategy=cfg.strategy,
                first_multiple=cfg.first_multiple,
                adverse_limit=cfg.adverse_limit,
                margin_mode="cross",
            )
        return dict(
            now_ms=state.now,
            mode=state.mode,
            frozen=state.frozen,
            account_version=state.version,
            config_version=state.config_version,
            controls=controls,
            band=state.band,
            plan=plan,
            risk=risk.detail() if risk else None,
            account=account,
            orders=orders,
            fills=fills,
            fees=fees,
            gaps=gaps,
            decisions=decisions,
            rounds=len(state.rounds),
            exit_reasons=dict(Counter(r["reason"] for r in state.rounds)),
            high_water=state.high_water,
            max_drawdown=state.max_drawdown,
            daily={_day(k): v for k, v in state.daily.items()},
            reviews=reviews,
            order_details=details,
            maker_evidence=_maker_evidence(state, gaps, resting),
        )
