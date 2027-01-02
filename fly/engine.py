"""Offline event reducer. No wall clock, RNG, persistence, broker or network.

A group contains inputs visible in one receive millisecond. Process facts before
same-ms cancels/expiry/arrivals. Derived actions and their receipts are atomic.
"""

import json
from copy import deepcopy
from dataclasses import asdict
from decimal import localcontext

from . import add_guard as pace, conditional, execution_plan, managed, matching
from . import mandate, plan_adds, plan_targets
from .ledger import Account, apply_fill, apply_funding
from .model import (
    MANUAL_ACTIONS, ORDER_WORKSPACE, STRATEGY_FIELDS, Config, Event, check, keys, supports_policy,
    validate_command,
)
from .orders import ENTRY_WAIT_MS, Order, Plan, build_orders
from .precision import CONTEXT, ZERO, decimal, positive, quantize_perp_price, quantize_size
from .protection import protection_request, trim_ready
from .risk import assess, closes_at_loss, exposure_band
from .state import State

PRIORITY = {"CANCEL": 0, "STALE": 1, "EXPIRY": 2, "GUARD": 3, "ARRIVE": 4, "REPLAN": 5,
            "MANDATE_ADD": 6, "MANDATE_BAR": 2, "MANDATE_EXIT": 2, "MANDATE_HORIZON": 6,
            "MANDATE_GAP": 1}
MARK_GAP_MIN_BOOKS = 3
MARK_GAP_CONFIRM_MS = 2000


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def identity_payload(payload):
    # Rolling evidence belongs to a single receive cut, not the venue's trade ID.
    if "flow5" in payload and "tid" in payload:
        payload = {k: v for k, v in payload.items() if k != "flow5"}
    return _canonical(payload)


def _identity(event):
    p = event.payload
    if event.kind == "Trade":
        return f"trade/{p['coin']}/{p['block_time']}/{p['tid']}"
    if event.kind == "Command":
        return "command/" + p["command_id"]
    if event.kind == "Book":
        return "book/" + p["book_id"]
    if event.kind == "FundingSettled":
        return "funding/" + str(p["settlement_ms"])
    if event.kind == "Expense":
        return "cost/" + p["source"] + "/" + p["item_id"]
    return None


def _init(event):
    check(event.kind == "Init", "INIT_REQUIRED")
    cfg, execution_version = Config.initial(event.payload)
    s = State(
        cfg,
        Account(cfg.initial_cash),
        event.recv_ms,
        high_water=cfg.initial_cash,
        day_start=cfg.initial_cash,
        day=event.recv_ms // 86400000,
        execution_version=execution_version,
    )
    if "position" in event.payload:
        pos = event.payload["position"]
        q, px = decimal(pos["qty"]), positive(pos["entry_px"])
        check(quantize_size(abs(q), cfg.sz_decimals) == abs(q), "INVALID_INITIAL_SIZE")
        side = 1 if q > 0 else -1
        stop = px - side * cfg.stop_distance_usd
        check(stop > 0, "INVALID_INITIAL_STOP")
        s.account.qty = s.seed_qty = q
        s.account.cost = abs(q) * px
        s.mark = px  # valuation only until Mark arrives
        s.seed_plan = "seed"
        s.plan = Plan(
            "seed",
            side,
            stop,
            cfg.stop_distance_usd,
            False,
            ZERO,
            cfg.initial_cash,
            *cfg.budget(cfg.initial_cash),
            started_ms=s.now,
            first_fill_px=px,
        )
    return s


def _round_net(s, plan):
    delta = s.account.cash - plan.start_equity
    if not any(f["amount"] and f["plan_id"] != plan.plan_id for f in s.funding):
        return delta
    # A prior round's settlement can arrive after OPEN, even before our first
    # fill. Attribute cash flows by plan without changing the risk baseline.
    realized = fees = ZERO
    for fill in s.fills:
        if fill["plan_id"] == plan.plan_id:
            realized += fill["realized"]
            fees += fill["fee"]
    funding = sum((f["amount"] for f in s.funding if f["plan_id"] == plan.plan_id), ZERO)
    net = realized - fees + funding
    # Preserve the serialized Decimal scale of unaffected historical rounds.
    return delta if delta == net else net


def manual_matches(state, request):
    """Match a specific Dashboard confirmation, never 'whatever is open now'."""
    if (
        not state
        or state.execution_version != 2
        or state.mode not in ("RUNNING", "PAUSED")
        or state.version != request["account_version"]
        or not state.plan
        or state.plan.exit_reason
        or state.plan.plan_id != request["plan_id"]
    ):
        return False
    if request["action"] == "MANUAL_CLOSE":
        return bool(state.account.qty)
    order = state.orders.get(request["order_id"])
    return bool(
        order
        and order.plan_id == state.plan.plan_id
        and order.active
        and order.status != "CANCEL_PENDING"
        and order.origin != "GUARD"
        and (order.can_rest or (order.trigger and order.status == "PENDING")
             or conditional.immediate_entry(state, order))
    )


class Reducer:
    # The historical reducer is selected only by verified journal replay.
    legacy_guard = False

    def __init__(self, state):
        self.s = state
        self.log = []
        self.recheck_protection = False
        self.recheck_targets = None
        self.dirty = False
        self.trigger_dirty = False
        self.mark_gap_book = False

    def record(self, kind, **data):
        self.log.append(dict(kind=kind, time_ms=self.s.now, **data))

    def schedule(self, kind, owner, time):
        self.s.timers[kind + "/" + owner] = (time, PRIORITY[kind], owner, kind)

    def handle(self, event):
        s, p, kind = self.s, event.payload, event.kind
        previous_seq, s.seq = s.seq, event.seq
        key = _identity(event)
        if key and key in s.identities:
            if s.identities[key] != identity_payload(p):
                self.conflict(key)
            else:
                self.record("DUPLICATE", key=key)
            return
        if key:
            s.identities[key] = identity_payload(p)
        if kind == "Init":
            check(len(s.identities) == 1, "ALREADY_INITIALIZED")
            self.record("INITIALIZED", cash=s.account.cash)
        elif kind == "Command":
            # Legacy rounds recorded interruption but no gap timestamp. PaperFeed
            # reopens Trade only with a new print. On first v5 admission require
            # a book newer than that evidence, including MANAGE's cancel preview.
            # A successful IOC can upgrade the policy before a resting order.
            transitioning = (supports_policy(p, 5) and s.plan is not None
                             and s.plan.position_policy < 5 and s.plan.uncertain
                             and (s.book_ms <= s.trade_ms or "Trade" in s.gaps))
            if transitioning:
                s.plan.exit_book_after_ms = s.now if "Trade" in s.gaps else s.trade_ms
            self.command(p, previous_seq)
            if transitioning and s.plan and s.plan.position_policy < 5:
                # Rejection cannot change the legacy checkpoint or its policy.
                s.plan.exit_book_after_ms = None
        elif kind in ("Mark", "Book", "Trade", "Gap"):
            self.market(event)
        elif kind == "FundingSettled":
            self.fund(p)
        elif kind == "Expense":
            amount = positive(p["amount"])
            s.account.expenses += amount
            s.costs.append(p)
            self.record("EXPENSE", **p)
        elif kind == "ConfigChanged":
            self.configure(p)
        elif kind == "StrategyChanged":
            self.change_strategy(p)
        elif kind == "Control" and p["action"] in MANUAL_ACTIONS.values():
            self.manual(p)
        elif kind == "Control" and p["action"] == "REVIEW_EXPIRED":
            plan = s.plan
            if (plan and plan.plan_id == p["plan_id"] and plan.mandate and s.account.qty
                    and plan.mandate.get("horizon_due") and not plan.exit_reason
                    and plan.validity == "valid"):
                self.record("MANDATE_REVIEW_EXPIRED", plan_id=plan.plan_id)
                self.freeze_plan(dict(plan_state="unknown", command_id=plan.mandate["proposal"]["id"]))
        elif kind == "Control":
            self.control(p["action"])
        elif kind == "Receipt":
            self.receipt(p)
        self.guard()

    def conflict(self, key):
        self.s.frozen = self.dirty = True
        self.record("CONFLICT", key=key)
        self.invalidate_authorizations()
        self.cancel_increases("IDENTITY_CONFLICT")

    def market(self, event):
        s, p, kind = self.s, event.payload, event.kind
        at = event.exchange_ms if event.exchange_ms is not None else event.recv_ms
        if kind == "Gap":
            if p["active"]:
                if p.get("conflict"):
                    self.conflict(f"market/{p['stream']}/{event.seq}")
                if p["stream"] != "FundingSettled":
                    self.gap(p["stream"], transport=p.get("transport"))
            elif p["stream"] == "Trade":
                s.gaps.discard("Trade")
            return
        if kind == "Trade":
            self.trade(p)
            return
        floor = max(s.book_ms, s.trade_ms) if kind == "Book" else s.mark_ms
        # A late packet tied with an invalidation has no ordering evidence.
        # A later snapshot in the same receive group has an explicit sequence.
        recovering = kind in s.gaps or (kind == "Book" and s.book is None)
        if at > s.now or at < floor or (recovering and at == floor and at < s.now):
            self.record("OUT_OF_ORDER", stream=kind)
            return
        if s.now - at > s.config.stale_ms:
            self.gap(kind)
            return
        if kind == "Mark":
            s.mark, s.mark_ms = positive(p["mark"]), at
            if s.plan:
                s.plan.mark_gap_evidence = None
        else:
            try:
                book = matching.make_book(**p)
                for _, qty in book.bids + book.asks:
                    check(quantize_size(qty, s.config.sz_decimals) == qty, "INVALID_DEPTH")
            except ValueError as exc:
                self.record("BAD_BOOK", reason=str(exc))
                self.gap(kind)
                return
            s.book, s.book_ms = book, at
            self.mark_gap_book = "Mark" in s.gaps
            conditional.on_book(self)
            if s.queues:
                matching.refresh_queues(s.queues, book, observed_ms=s.now)
            self.resume_limits()
        s.gaps.discard(kind)
        self.schedule("STALE", kind, at + s.config.stale_ms + 1)

    def gap(self, stream, *, transport=None):
        s = self.s
        if s.plan and s.plan.position_policy >= 8:
            if stream == "Mark" and stream not in s.gaps and s.account.qty and not s.plan.exit_reason:
                self.record("MARK_GAP_PROTECTION", plan_id=s.plan.plan_id, qty=s.account.qty,
                            stop=s.plan.stop, mark_ms=s.mark_ms)
            if stream == "Book" or (stream == "Mark" and stream not in s.gaps):
                s.plan.mark_gap_evidence = None
        s.gaps.add(stream)
        # A gap blocks freshness until data at or beyond this boundary arrives.
        # Keep the last mark for valuation, never for risk triggers in the gap.
        s.timers.pop("STALE/" + stream, None)
        if stream == "Book":
            s.book, s.book_ms = None, s.now
        elif stream == "Mark":
            s.mark_ms = s.now
        elif stream == "Trade":
            for slots in s.queues.values():
                for slot in slots:
                    slot["uncertain"] = True
        if transport and conditional.pause_close(self, transport):
            self.record("GAP", stream=stream)
            return
        if s.plan and s.plan.mandate:
            self.freeze_plan(dict(plan_state="unknown", command_id=s.plan.mandate["proposal"]["id"]))
        self.invalidate_authorizations(preserve_targets=True)
        self.record("GAP", stream=stream)
        if s.plan:
            s.plan.uncertain = True
            if stream == "Trade" and s.plan.position_policy >= 5:
                # A quick reconnect must not let a deferred GTC take against
                # the pre-gap book, even if the first exit is requested later.
                s.plan.exit_book_after_ms = s.now
        for o in s.live():
            o.fallback_px = None
            if stream == "Trade" and o.can_rest:
                if o.position_bound:
                    if o.status in ("RESTING", "PARTIAL"):
                        # The order remains authorized, but its old FIFO evidence
                        # cannot survive a print gap. Keep reserving its remainder.
                        if o.reason != "QUEUE_PAUSED":
                            matching.remove_order(s.queues, o)
                            o.reason = "QUEUE_PAUSED"
                            self.record("QUEUE_PAUSED", order_id=o.order_id)
                            self.dirty = True
                        continue
                    if o.status == "CANCEL_PENDING":
                        # Never undo the operator's cancellation or a reprice.
                        continue
                    if o.origin in ("TP", "TP_LADDER"):
                        execution_plan.defer_target(self, o, "TRADE_GAP")
                        continue
                self.cancel(o, "QUEUE_UNCERTAIN")
                if o.reason != "QUEUE_UNCERTAIN":
                    # A prior cancel keeps its original deadline.
                    self.record("QUEUE_UNCERTAIN", order_id=o.order_id, prior_reason=o.reason)
                    o.reason = "QUEUE_UNCERTAIN"
                    self.dirty = True
            elif not o.reduce_only:
                self.cancel(o, "DATA_GAP")

    def resume_limits(self):
        """Rebuild from a post-gap book. Only subsequent prints can fill."""
        s = self.s
        if (not s.plan or s.plan.exit_book_after_ms is None or s.book_ms <= s.plan.exit_book_after_ms
                or not s.account.qty or s.plan.exit_reason or "Trade" in s.gaps
                or s.receipts or s.frozen or not s.fresh("Mark")):
            return
        s.plan.exit_book_after_ms = None
        paused = (o for o in s.live() if o.position_bound and o.status in ("RESTING", "PARTIAL")
                  and o.reason == "QUEUE_PAUSED")
        for o in sorted(paused, key=lambda item: item.accepted_seq):
            o.reason = ""
            o.accepted_ms, o.accepted_seq = s.now, s.next_serial()
            note = matching.post_resting(s.queues, s.book, o)
            self.record("QUEUE_RESUMED", order_id=o.order_id, note=note)
            self.dirty = True

    def fund(self, p):
        s = self.s
        at = p["settlement_ms"]
        qty, plan_id = s.seed_qty, s.seed_plan
        for fill in s.fills:
            if fill["time_ms"] > at:
                break
            # A punctual settlement sees earlier maker prints in input order,
            # but never same-ms takers generated later by drain(). A delayed
            # v2 settlement must use the same boundary, even after restart.
            if s.execution_version == 2 and fill["time_ms"] == at and fill["role"] == "taker":
                continue
            qty += fill["side"] * fill["qty"]
            plan_id = fill["plan_id"]
        amount = apply_funding(s.account, qty, positive(p["oracle_px"]), decimal(p["rate"]))
        if s.plan and s.plan.plan_id == plan_id:
            s.plan.funding_paid += max(ZERO, -amount)
            if s.config.strategy:
                s.plan.settled_net = (s.plan.settled_net or ZERO) + amount
                self.recheck_protection = True
        for item in s.rounds:
            if item["plan_id"] == plan_id:
                item["net"] += amount
        entry = dict(p, qty=qty, amount=amount, plan_id=plan_id, late=at < s.now)
        s.funding.append(entry)
        self.record("FUNDING", **entry)
        self.dirty = True

    def config_change(self, current, patch):
        return current.changed(patch)

    def configure(self, p):
        s = self.s
        previous = s.config
        if "contract_tiers" in p:
            # Venue rules apply to the existing position too. Keep the chosen
            # leverage, protection, maker queue and all live exits. guard() and
            # arrive() re-assess outstanding risk against the new schedule.
            keys(p, "contract_tiers")
            check(previous.strategy, "INVALID_STRATEGY")
            patch = dict(tiers=p["contract_tiers"])
            s.config = Config.parse(vars(previous) | patch)
            if s.next_config:
                s.next_config = Config.parse(vars(s.next_config) | patch)
            for order in s.live():
                if order.execution_revision == s.config_version:
                    order.venue_revision = s.config_version + 1
            s.config_version += 1
            self.recheck_protection = True
            self.record("CONFIG", version=s.config_version)
            self.dirty = True
            return
        if "risk_profile" in p:
            keys(p, "risk_profile")
            check(
                not (s.plan or s.account.qty or s.live() or s.receipts or s.frozen or s.next_config),
                "RISK_REQUIRES_SETTLED_ACCOUNT",
            )
            cfg = previous.with_risk_profile(p["risk_profile"])
        else:
            cfg = self.config_change(s.next_config or previous, p)
        if previous.strategy and s.plan:
            s.next_config = cfg
            self.record("CONFIG_QUEUED", version=s.config_version + 1)
            self.dirty = True
            return
        s.config_version += 1
        self.invalidate_authorizations()
        s.config = cfg
        if s.plan:
            from dataclasses import replace

            target, buffer = cfg.budget(s.plan.start_equity)
            ceiling = min(s.plan.target + s.plan.buffer, target + buffer)
            s.plan.target = min(target, s.plan.target, ceiling)
            s.plan.buffer = ceiling - s.plan.target
            # Loosening a ceiling must not expand the existing round.
            s.config = replace(
                cfg,
                exposure_target=min(previous.exposure_target, cfg.exposure_target),
                exposure_hard=min(previous.exposure_hard, cfg.exposure_hard),
            )
            s.next_config = cfg
        for o in s.live():
            o.fallback_px = None
            if o.status == "PENDING":
                self.cancel(o, "STALE_CONFIG")
        for stream, ts in (("Book", s.book_ms), ("Mark", s.mark_ms)):
            if ts >= 0:
                if s.now - ts > cfg.stale_ms:
                    self.gap(stream)
                else:
                    self.schedule("STALE", stream, ts + cfg.stale_ms + 1)
        self.record("CONFIG", version=s.config_version)
        self.dirty = True

    def change_strategy(self, p):
        s = self.s
        check(s.mode == "STOPPED", "STRATEGY_REQUIRES_STOPPED")
        check(
            not (s.account.qty or s.live() or s.plan or s.frozen or s.receipts or s.next_config),
            "STRATEGY_REQUIRES_SETTLED_ACCOUNT",
        )
        check(
            s.execution_version == 2 and s.config.strategy and s.config.strategy == p["previous"],
            "STRATEGY_MISMATCH",
        )
        # Replay the recorded policy, never the current version of a preset.
        keys(p["preset"], " ".join(STRATEGY_FIELDS))
        cfg = Config.parse(vars(s.config) | p["preset"])
        check(cfg.strategy and cfg.strategy != s.config.strategy, "INVALID_STRATEGY_CHANGE")
        s.config, s.mode = cfg, "PAUSED" if p["paused"] else "STOPPED"
        s.config_version += 1
        self.record(
            "STRATEGY_CHANGED",
            previous=p["previous"],
            strategy=cfg.strategy,
            version=s.config_version,
            mode=s.mode,
            flattened=p["flattened"],
        )
        self.dirty = True

    def manual(self, request):
        # Account versions advance in drain(). An uncommitted fill or risk
        # change earlier in the same millisecond must also invalidate the click.
        s = self.s
        if self.dirty or not manual_matches(s, request):
            self.record("MANUAL_REJECTED", reason="STALE_DECISION", **request)
            return
        self.record("CONTROL", mode=s.mode, **request)
        execution_plan.abort(self, request["action"])
        if request["action"] == "MANUAL_CLOSE":
            # Existing guard revokes all mandates and retries reduce-only
            # exits on fresh books, without changing the trading mode.
            s.plan.exit_reason = "MANUAL"
            self.dirty = True
        else:
            order = s.orders[request["order_id"]]
            if order.origin == "TP":
                s.plan.tp = None
                s.plan.tp_refresh = False
            self.cancel(order, "MANUAL_CANCEL")

    def control(self, action):
        s = self.s
        if action == "RESUME":
            if (
                not s.fresh("Mark")
                or not s.fresh("Book")
                or s.frozen
                or s.receipts
                or s.mode == "STOPPING"
                or any(o.status == "CANCEL_PENDING" for o in s.live())
            ):
                self.record("RESUME_BLOCKED")
                return
            s.mode = "RUNNING"
        elif action in ("PAUSE", "MODEL_OFFLINE"):
            execution_plan.abort(self, action, increases_only=True)
            # Loss of the model revokes exposure-increasing authorizations only.
            # Keep the operator's mode, the position stop and reduce-only exits.
            if action == "PAUSE" and s.mode not in ("STOPPING", "STOPPED"):
                s.mode = "PAUSED"
            self.revoke_mandate(action)
            if action == "MODEL_OFFLINE" and not any(
                not o.reduce_only and (o.active or (o.reason == "EXPIRY" and o.fallback_px))
                for o in s.orders.values()
            ):
                # A change in model availability alone is not a change of
                # inventory. Keep valid operator confirmations usable.
                self.record("CONTROL", mode=s.mode, action=action)
                return
            self.cancel_increases(action)
            self.invalidate_authorizations(increases_only=s.execution_version == 2)
        elif action in ("FLATTEN_STOP", "FLATTEN_SWITCH"):
            s.mode = "STOPPING"
            if s.plan:
                s.plan.exit_reason = "STYLE_SWITCH" if action == "FLATTEN_SWITCH" else "MANUAL"
        self.dirty = True
        self.record("CONTROL", mode=s.mode)

    def receipt(self, p):
        s = self.s
        o = s.orders.get(p["order_id"])
        check(o is not None, "UNKNOWN_RECEIPT_ORDER")
        if "fill_id" in p:
            match = next((f for f in s.fills if f["fill_id"] == p["fill_id"]), None)
            if (
                not match
                or match["order_id"] != o.order_id
                or any(decimal(p[k]) != match[k] for k in ("qty", "px", "fee"))
            ):
                self.conflict(p["fill_id"])
                return
        if decimal(p["cumulative_qty"]) != o.filled:
            s.receipts[o.order_id] = p
            self.record("RECONCILING", order_id=o.order_id)
            self.revoke_mandate("RECONCILING")
            for item in s.live():
                if (not item.reduce_only or item.origin == "EXPIRY") and item.status != "CANCEL_PENDING":
                    self.cancel(item, "RECONCILING")
        else:
            s.receipts.pop(o.order_id, None)
            self.record("RECONCILED", order_id=o.order_id)
            if not s.receipts:
                for pending in list(s.orders.values()):
                    if (
                        pending.status == "CANCELED"
                        and pending.reason == "EXPIRY"
                        and pending.fallback_px
                    ):
                        self.replace_expired(pending)
        self.dirty = True

    def invalidate_authorizations(self, *, increases_only=False, preserve_targets=False):
        execution_plan.abort(self, "AUTH_REVOKED", increases_only=increases_only)
        if self.s.plan and not increases_only:
            ladder = self.s.plan.ladder
            if preserve_targets and ladder and any("rest_ttl_ms" not in t for t in ladder):
                # Keep allocation indices for the unaccepted children of a
                # confirmed entry. Never restore canceled or time-limited lots.
                for target in ladder:
                    if "rest_ttl_ms" in target:
                        target.pop("due", None)
            else:
                self.s.plan.ladder = None
        for order in self.s.orders.values():
            if increases_only and order.reduce_only:
                continue
            if order.origin == "EXPIRY" and order.status == "PENDING":
                self.cancel(order, "AUTH_REVOKED")
            if order.active or order.reason == "EXPIRY":
                order.fallback_px = None

    def revoke_mandate(self, reason):
        plan = self.s.plan
        if not plan or not plan.mandate or plan.mandate["revoked"]:
            return
        plan.mandate["revoked"] = reason
        self.s.timers.pop("MANDATE_ADD/" + plan.plan_id, None)
        self.record("MANDATE_REVOKED", plan_id=plan.plan_id, reason=reason,
                    decision_id=plan.mandate["proposal"]["id"], **mandate.revision(self, plan))
        self.dirty = True
        for o in self.s.live():
            if not o.reduce_only and o.status != "CANCEL_PENDING":
                self.cancel(o, reason)

    def cancel_increases(self, reason):
        self.revoke_mandate(reason)
        for o in self.s.live():
            if not o.reduce_only:
                self.cancel(o, reason)

    def freeze_plan(self, p):
        """Retire unfilled risk even when the accompanying order was vetoed."""
        plan = self.s.plan
        prior = plan.validity
        if prior != "invalid":
            plan.validity = p["plan_state"]
        reason = "PLAN_" + plan.validity.upper()
        if prior != plan.validity:
            plan.validity_command_id = p["command_id"]
            self.record("PLAN_VALIDITY", command_id=p["command_id"], plan_id=plan.plan_id,
                        previous=prior, validity=plan.validity, **mandate.revision(self, plan))
            plan.increase_cut_ms = self.s.now
            self.dirty = True
        execution_plan.abort(self, reason, increases_only=True)
        self.invalidate_authorizations(increases_only=True)
        self.cancel_increases(reason)

    def begin_reduction(self, reason="IMMEDIATE_REDUCE"):
        """Revoke every increase, including delayed ones, before reducing risk.

        Never stall an exit awaiting a cancel ACK. A racing maker fill is real
        inventory and remains covered by the position-level stop.
        """
        self.s.plan.increase_cut_ms = self.s.now
        execution_plan.abort(self, reason, increases_only=True)
        self.invalidate_authorizations(increases_only=True)
        self.cancel_increases("IMMEDIATE_REDUCE")

    def cancel(self, o, reason):
        if not o.active:
            return
        if self.s.plan and self.s.plan.mandate and o.status != "CANCEL_PENDING":
            plan_targets.on_cancel(self, o, reason)
            if (not o.reduce_only and not self.s.plan.mandate["revoked"]
                    and reason in ("USER", "MANUAL_CANCEL")):
                self.revoke_mandate(reason)
                return
        if reason not in ("EXPIRY", "ENTRY_TIMEOUT"):
            o.fallback_px = None
        if o.status == "CANCEL_PENDING":
            # A safety or operator cancellation supersedes a completion
            # already in flight, without moving the actual cancel deadline.
            if o.reason == "ENTRY_TIMEOUT" and reason != "EXPIRY":
                o.reason = reason
                self.dirty = True
            return
        if (
            self.s.execution_version == 2
            and o.origin == "TP"
            and reason in ("STALE_CONFIG", "EXPOSURE_CORRECTION", "IMMEDIATE_REDUCE", "DEFENSIVE_TRIM")
            and self.s.plan.tp
            and not self.s.plan.exit_reason
        ):
            # An attached target follows the remaining inventory. Retire its
            # obsolete quantity/version, then recheck the original mandate
            # only after reconciliation, without extending its absolute TTL.
            self.s.plan.tp_refresh = True
        self.dirty = True
        if o.status == "PENDING":
            self.finish(o, reason)
            return
        o.status, o.reason = "CANCEL_PENDING", reason
        self.schedule("CANCEL", o.order_id, self.s.now + self.s.config.cancel_latency_ms)
        self.record("CANCEL_REQUEST", order_id=o.order_id, reason=reason)

    def finish(self, o, reason):
        if self.s.plan and self.s.plan.mandate:
            if o.opening and self.s.plan.started_ms is None:
                self.s.plan.mandate["entry_reason"] = reason
            plan_targets.on_finish(self, o, reason)
        if o.active:
            o.cancel(reason)
        if self.s.queues:
            matching.remove_order(self.s.queues, o)
        for kind in ("CANCEL", "EXPIRY", "ARRIVE"):
            self.s.timers.pop(kind + "/" + o.order_id, None)
        self.record(
            "ORDER_END",
            order_id=o.order_id,
            status=o.status,
            filled=o.filled,
            canceled=o.canceled,
            reason=reason,
        )
        self.dirty = True

    def immediate_trim(self, p):
        return (
            self.s.config.strategy is not None
            and p["action"] == "REDUCE"
            and "replaces_order_id" not in p
            and (
                (p.get("execution") == "IOC" and "legs" not in p)
                or (supports_policy(p, 2) and "legs" in p
                    and all(leg["execution"] == "IOC" for leg in p["legs"]))
            )
        )

    def command(self, p, previous_seq):
        s, cid, action = self.s, p["command_id"], p["action"]
        revoke = False
        # A pre-upgrade checkpoint may still hold an expired mandate even
        # though the cancellation has settled. Reconcile before price checks.
        self.retire_expired_tp()
        try:
            check(
                p["account_version"] == s.version and p["config_version"] == s.config_version,
                "STALE_DECISION",
            )
            check(p["valid_until_ms"] > s.now, "EXPIRED")
            if ("trigger" in p or "plan_state" in p or "revoke_only" in p
                    or (action == "OPEN" and "mandate" in p["plan"])):
                validate_command(p)
            if self.dirty and (p.get("position_policy") or (s.plan and s.plan.position_policy)):
                # The version increments at group commit. A preceding fill in
                # this millisecond has already invalidated the old snapshot.
                check(not execution_plan.increases(p, s), "STALE_DECISION")
            if "plan_state" in p:
                check(s.config.strategy and s.account.qty and s.plan and p["plan_id"] == s.plan.plan_id,
                      "PLAN_MISMATCH")
                check(not self.dirty, "STALE_DECISION")
                revoke = p["plan_state"] != "valid"
            if s.plan and (p.get("revoke_only") or execution_plan.increases(p, s)):
                if revoke:
                    self.freeze_plan(p)
                    revoke = False
                execution_plan.check_increase(s, p)
                check(not s.plan.mandate, "MANDATE_LOCKED")
            if action == "WAIT":
                self.record("WAIT", command_id=cid)
                return
            if supports_policy(p, 4) or (s.plan and s.plan.position_policy >= 4):
                execution_plan.check_capacity(s, p)
            if action == "MANAGE":
                execution_plan.manage(self, p)
                return
            if action == "CANCEL":
                o = s.orders.get(p["order_id"])
                if (
                    o
                    and o.reason == "EXPIRY"
                    and o.fallback_px is not None
                    and (
                        o.status == "CANCELED"
                        or (s.execution_version == 2 and o.status == "CANCEL_PENDING")
                    )
                ):
                    # The venue cancellation may still be in flight, or it
                    # may be waiting for reconciliation. Revoke the separate
                    # IOC authority without moving the cancel deadline.
                    o.fallback_px = None
                    self.dirty = True
                    self.record("AUTH_REVOKED", order_id=o.order_id, command_id=cid)
                    return
                check(o and o.active, "NOT_ACTIVE")
                execution_plan.abort(self, "USER")
                if o.origin == "TP":
                    s.plan.tp = None
                self.cancel(o, "USER")
                return
            check(
                s.mode == "RUNNING" or (s.manage_paused and action in ("PROTECT", "REDUCE", "CLOSE")),
                "NOT_RUNNING",
            )
            check(not s.receipts and not s.frozen, "RECONCILING")
            if s.plan and s.plan.adjustment:
                check(action == "PROTECT" or self.immediate_trim(p)
                      or (action == "CLOSE" and p.get("execution") == "IOC"
                          and "replaces_order_id" not in p), "PLAN_PENDING")
            if action == "PROTECT":
                check(s.plan and s.account.qty, "FLAT")
                check(not s.plan.exit_reason, "EXIT_PENDING")
                updated = managed.tightened(s, s.plan, p["stop_mark_px"])
                execution_plan.abort(self, "PROTECT")
                updated.adjustment = None
                self.record("APPROVED", command_id=cid, reason="OK", risk={})
                self.commit_plan(updated)
                self.dirty = True
                return
            check(s.fresh("Book"), "STALE_BOOK")
            if action == "OPEN":
                check(s.fresh("Mark"), "STALE_MARK")
                check(s.plan is None and not s.account.qty, "ROUND_ACTIVE")
                plan = Plan.open(p, s.config, s.account.cash)
                if "mandate" in p["plan"]:
                    from .decision.authorization import admit
                    plan.mandate = admit(s, p, previous_seq)
                if supports_policy(p, 9):
                    # Different order/intent IDs may represent the same entry
                    # after an empty IOC. Never reprice its margin mandate.
                    for old in s.orders.values():
                        if old.plan_id == plan.plan_id and old.opening:
                            check(old.side == plan.side, "PLAN_MISMATCH")
                            check((old.leverage or s.config.leverage) == plan.leverage,
                                  "LEVERAGE_MISMATCH")
                # Repricing a previously cancelled opening intent cannot
                # enlarge its authorization, including across an upgrade.
                if s.config.strategy and supports_policy(p, 5) and "replaces_order_id" in p:
                    prior = s.orders.get(p["replaces_order_id"])
                    if prior and prior.opening:
                        plan.target = min(plan.target, prior.entry_risk)
                if plan.tp and "rest_ttl_ms" not in plan.tp:
                    check(s.config.strategy, "INVALID_TP_WINDOW")
                check(not any(r["plan_id"] == plan.plan_id for r in s.rounds), "REUSED_PLAN")
            else:
                plan = s.plan
                check(plan and s.account.qty, "FLAT")
                check(not plan.exit_reason, "EXIT_PENDING")
                check(p.get("plan_id", plan.plan_id) == plan.plan_id, "PLAN_MISMATCH")
            if action == "ADD":
                if not s.config.strategy:
                    check("stop_mark_px" not in p and "min_profit_usd" not in p, "LEGACY_PROTECTION")
                else:
                    plan = deepcopy(plan)
                    plan.validity = "valid"  # Commit only on successful admission.
                    if "stop_mark_px" in p:
                        plan = managed.tightened(s, plan, p["stop_mark_px"])
            orders = build_orders(p, s.config, plan, s.now)
            if "trigger" in p:
                entry = plan.mandate["conditions"]["entry"] if plan.mandate else {}
                conditional.prepare(s, p, orders[0], plan, at_admission="at_admission" in entry)
            if action == "OPEN" and plan.ladder:
                execution_plan.validate_targets(s, plan, orders)
            trim_now = self.immediate_trim(p)
            check(not p.get("release_reductions") or trim_now, "INVALID_MARKET_REDUCTION")
            if trim_now and "legs" not in p:
                trim = orders[0]
                check(trim.qty == decimal(p["qty"]) < abs(s.account.qty), "REDUCE_LIMIT")
                check(s.now + s.config.order_latency_ms < p["valid_until_ms"], "EXPIRED")
                trim.usage = "IMMEDIATE_REDUCE"
                trim.reduce_floor = abs(s.account.qty) - trim.qty
            if "replaces_order_id" in p:
                self.replacement(orders[0], p["replaces_order_id"], policy=p.get("position_policy"))
            else:
                prior = {o.intent_id for o in s.orders.values() if o.plan_id == plan.plan_id}
                check(not any(o.intent_id in prior for o in orders), "DUPLICATE_INTENT")
            if s.execution_version == 2 and orders[0].reduce_only:
                # Do not grant a full-exit override by rounding an oversized request down.
                requested = sum(decimal(leg["qty"]) for leg in p.get("legs", [p]))
                check(requested <= abs(s.account.qty), "REDUCE_LIMIT")
                if trim_now and "legs" in p:
                    check(requested == sum(o.qty for o in orders), "SIZE_PRECISION")
                if (
                    action == "CLOSE"
                    and p.get("execution") == "IOC"
                    and "legs" not in p
                    and "replaces_order_id" not in p
                    and requested == abs(s.account.qty)
                ):
                    check(s.now + s.config.order_latency_ms < p["valid_until_ms"], "EXPIRED")
                    orders[0].usage = "IMMEDIATE_CLOSE"
            self.review(orders, plan, minimum=p.get("min_profit_usd"), policy=p.get("position_policy", 0))
        except ValueError as exc:
            self.record("REJECTED", command_id=cid, reason=str(exc))
            return
        finally:
            # Explicit cancels and exits must see their original targets.
            # Finish the cut before timers or another command can run.
            if revoke:
                self.freeze_plan(p)

    def commit_plan(self, plan, *, command_id=None):
        prior = self.s.plan
        if prior and prior.validity != plan.validity:
            check(command_id and prior.validity == "unknown" and plan.validity == "valid",
                  "BAD_PLAN_STATE")
            plan.validity_command_id = command_id
            self.record("PLAN_VALIDITY", command_id=command_id, plan_id=plan.plan_id,
                        previous=prior.validity, validity=plan.validity)
        if prior and self.s.config.strategy and prior.stop != plan.stop:
            self.recheck_protection = True
            self.record(
                "PROTECTION_TIGHTENED",
                plan_id=plan.plan_id,
                prior_stop=prior.stop,
                stop=plan.stop,
                protection_version=plan.protection_version,
                **mandate.revision(self, plan),
            )
        if plan.trim and plan.triggered(decimal(plan.trim["mark_px"])):
            plan.trim = None
        if prior and prior.trim != plan.trim:
            if prior.trim:
                reason = "TRIM_REPLACED" if plan.trim else "TRIM_CANCELED"
                if not plan.trim and plan.triggered(decimal(prior.trim["mark_px"])):
                    reason = "STOP_TIGHTENED"
                self.trim_cleared(prior.trim, reason)
            if plan.trim:
                self.record("TRIM_ARMED", plan_id=plan.plan_id, **plan.trim)
        self.s.plan = plan

    def trim_cleared(self, trim, reason):
        self.s.timers.pop("GUARD/trim", None)
        self.record("TRIM_CLEARED", plan_id=self.s.plan.plan_id, reason=reason,
                    **({"original_qty": None} | trim))
        self.dirty = True

    def review_inventory(self, orders):
        active = self.s.live()
        if orders[0].reduce_only and orders[0].origin == "EXPIRY":
            # The original target already reserved this size. An in-flight trim
            # only changes that inventory if it fills, then reconciles excess.
            return [o for o in active if o.usage != "IMMEDIATE_REDUCE"]
        return active

    def review(self, orders, plan, *, minimum=None, prior_stop=None, policy=0, staged=False):
        s = self.s
        cid = orders[0].command_id
        reducing = orders[0].reduce_only
        active = self.review_inventory(orders)
        if plan.position_policy >= 4 and orders[0].origin in ("TP", "TP_LADDER"):
            # A fragmented entry can allocate several children at one level.
            check(len(active) + len(orders) <= ORDER_WORKSPACE, "ORDER_CAPACITY")
        immediate = orders[0].usage == "IMMEDIATE_CLOSE"
        if (s.config.strategy and max(policy, plan.position_policy) >= 2
                and all(o.action == "REDUCE" and o.origin == "AI" and o.execution == "IOC"
                        for o in orders)):
            # All legs share one minimum residual position. Competing fills
            # consume the same exit request. Mixed/resting groups still reserve
            # their whole size, regardless of the order in which legs arrive.
            floor = abs(s.account.qty) - sum(o.qty for o in orders)
            check(floor > ZERO, "REDUCE_LIMIT")
            check(s.now + s.config.order_latency_ms < orders[0].valid_until_ms, "EXPIRED")
            for leg in orders:
                leg.usage = "IMMEDIATE_REDUCE"
                leg.reduce_floor = floor
        trim = orders[0].usage == "IMMEDIATE_REDUCE"
        check(
            not any(x.usage in ("IMMEDIATE_CLOSE", "IMMEDIATE_REDUCE") for x in active),
            "EXIT_PENDING",
        )
        for o in orders:
            check(o.order_id not in s.orders, "DUPLICATE_ORDER")
            if o.can_rest:
                check("Trade" not in s.gaps, "TRADE_GAP")
                # Preflight the entire replacement before canceling a parked
                # target. IOC and the independent guard remain available.
                check(plan.exit_book_after_ms is None, "STALE_BOOK")
                if not o.ttl:
                    check(s.config.strategy and o.position_bound and not o.fallback_px, "INVALID_EXPIRY")
            active_exit = (policy or plan.position_policy) and execution_plan.exits_now(s, o)
            if not (immediate or trim):
                check(
                    not any(
                        x.side != o.side and o.side * (o.limit_px - x.limit_px) >= 0
                        and not (active_exit and x.command_id != cid and not x.reduce_only)
                        for x in active
                    ),
                    "SELF_CROSS",
                )
        details = {}
        reason = "OK"
        if reducing:
            available = abs(s.account.qty)
            if not (immediate or trim):
                available -= sum((x.remaining for x in active if x.reduce_only), ZERO)
            if sum(o.qty for o in orders) > available:
                self.record("REJECTED", command_id=cid, reason="REDUCE_LIMIT", available=available)
                return False
            if s.execution_version == 1:
                resting = [
                    (o.limit_px, o.remaining)
                    for o in active + orders
                    if o.reduce_only and o.execution == "ALO"
                ]
                if closes_at_loss(s.account, plan, resting, s.config.maker_rate):
                    self.record("REJECTED", command_id=cid, reason="LOSS_EXIT_BLOCKED")
                    return False
        else:
            check(plan.validity == "valid", "PLAN_" + plan.validity.upper())
            check(s.fresh("Mark"), "STALE_MARK")
            check(s.band == "NORMAL", "EXPOSURE_LIMIT")
            if len(orders) > 1 and orders[0].action == "OPEN":
                check(
                    not plan.dynamic_add and plan.adverse
                    and sum(o.qty for o in orders) - min(o.qty for o in orders) <= plan.max_added,
                    "ADD_NOT_ALLOWED",
                )
            if s.config.strategy:
                check(not plan.trim_pending, "TRIM_PENDING")
                if (policy or plan.position_policy) and orders[0].action == "ADD":
                    check(not execution_plan.pending_change(active), "INVENTORY_PENDING")
                check(not plan.protection_hold, "PROTECTION_LOST")
                check(not plan.triggered(s.mark), "STOP_CROSSED")
                if orders[0].action == "OPEN":
                    check(len(orders) - 1 <= s.config.adverse_limit, "ADVERSE_LIMIT")
                managed.classify(s, plan, orders)
            result = assess(s.account, s.config, plan, s.mark, active + orders)
            details, reason = result.detail(), result.reason
            if not result.approved:
                if s.config.strategy and not active and len(orders) == 1 and orders[0].action == "OPEN":
                    details["max_qty"] = managed.feasible_open(s, plan, orders[0])
                self.record("REJECTED", command_id=cid, reason=reason, risk=details)
                return False
            if s.config.strategy:
                # A whole batch competes for a single rolling allowance. Only new
                # authorizations opt in, so historical commands replay unchanged.
                if (policy or plan.position_policy) and orders[0].action == "ADD":
                    requested = sum((o.qty for o in orders if pace.adverse(s, o)), ZERO)
                    if requested:
                        room = pace.allowance(s, active)
                        if requested > room.remaining:
                            self.record("REJECTED", command_id=cid, reason="ADVERSE_PACE",
                                        requested=requested, available=room.remaining)
                            return False
                managed.validate_profit(s, plan, active, orders, minimum, prior_stop=prior_stop)
        if policy and s.config.strategy:
            plan.position_policy = max(plan.position_policy, policy)
        self.record("APPROVED", command_id=cid, reason=reason, risk=details)
        first_authorization = s.plan is None and plan.mandate is not None
        self.commit_plan(plan, command_id=cid)
        if first_authorization:
            mandate.accepted(self, cid)
        if immediate:
            self.revoke_mandate("IMMEDIATE_CLOSE")
            # Since v8 a full IOC supersedes increases, not existing resting
            # exits. Their fills count before arrival. Only actual execution
            # can shrink the remaining targets, without losing queue priority.
            keep_exits = plan.position_policy >= 8
            if not keep_exits:
                plan.tp, plan.tp_refresh = None, False
            if plan.position_policy:
                plan.increase_cut_ms = s.now
            self.invalidate_authorizations(preserve_targets=keep_exits)
            for other in active:
                if keep_exits and other.reduce_only and other.can_rest:
                    continue
                self.cancel(other, "IMMEDIATE_CLOSE")
        elif not staged and plan.position_policy and reducing and any(
            execution_plan.exits_now(s, o) for o in orders
        ):
            if trim:
                execution_plan.abort(self, "IMMEDIATE_REDUCE")
            self.begin_reduction()
        elif trim and not staged:
            execution_plan.abort(self, "IMMEDIATE_REDUCE")
            # Do not allow a simulated market exit to cross our own resting add.
            for other in active:
                if not other.reduce_only and other.side * (orders[0].limit_px - other.limit_px) <= 0:
                    self.cancel(other, "IMMEDIATE_REDUCE")
        for o in orders:
            o.reference_px, o.entry_px = s.mark, s.account.entry_px
            o.config_version = s.config_version
            o.usage = o.usage or o.action
            if o.action == "ADD":
                adverse = (
                    o.add_kind == "ADVERSE" if o.add_kind else plan.side * (s.mark - o.entry_px) < 0
                )
                o.usage = "ADVERSE_ADD" if adverse else "TREND_ADD"
            s.orders[o.order_id] = o
            if o.awaiting_trigger:
                self.schedule("EXPIRY", o.order_id, o.valid_until_ms)
                self.record("ENTRY_ARMED", order_id=o.order_id, expires_ms=o.valid_until_ms)
                conditional.on_admission(self, o)
            else:
                self.schedule("ARRIVE", o.order_id, s.now + s.config.order_latency_ms)
        self.dirty = True
        return True

    def replacement(self, o, old_id, *, policy=None):
        s = self.s
        prior = s.orders.get(old_id)
        check(
            prior
            and prior.status == "CANCELED"
            and prior.plan_id == o.plan_id
            and prior.side == o.side
            and prior.reduce_only == o.reduce_only,
            "INVALID_REPLACEMENT",
        )
        check(not any(x.parent == old_id for x in s.orders.values()), "ALREADY_REPLACED")
        if policy or (s.plan and (s.plan.position_policy or s.plan.validity_command_id)):
            check(not execution_plan.retired(s, prior), "ENTRY_REDUCED")
        if o.action == "ADD" and s.plan and s.plan.single_entry:
            check(prior.intent_id != s.plan.primary_intent, "INVALID_REPLACEMENT")
        check(o.qty <= prior.canceled, "REPLACEMENT_TOO_LARGE")
        o.intent_id, o.parent = prior.intent_id, old_id
        o.origin = "REPLACE"
        if s.config.strategy:
            if o.action == "OPEN":
                check(prior.opening and o.entry_risk <= prior.entry_risk, "RISK_CAP")
                if o.leverage is not None or prior.leverage is not None:
                    check(o.leverage == (prior.leverage or s.config.leverage), "LEVERAGE_MISMATCH")
                check(o.side * (o.entry_stop - prior.entry_stop) >= 0, "STOP_NOT_TIGHTER")
            else:
                o.entry_risk, o.entry_stop = prior.entry_risk, prior.entry_stop
            o.opening, o.add_kind = prior.opening, prior.add_kind
            if o.opening and s.plan and s.plan.ladder:
                for t in s.plan.ladder:
                    if t.get("allocated", ZERO) < decimal(t["qty"]):
                        check(all(o.side * (decimal(t["limit_px"]) - px) > 0
                                  for px, _ in o.routes(s.config)), "INVALID_TAKE_PROFIT")

    def trade(self, p):
        s = self.s
        if p["block_time"] > s.now or p["block_time"] < s.trade_ms:
            self.gap("Trade")
            return
        s.trade_ms = p["block_time"]
        side = 1 if p["aggressor"] == "BUY" else -1
        px = positive(p["px"])
        quote = None
        if s.config.strategy and any(o.add_kind == "ROLL" for o in s.live()):
            # A taker print can itself invalidate the last book. Use only the
            # executable quote known immediately before this print.
            quote = managed.exit_estimate(s)
        # A reliable fill cannot be inferred while disconnected. A known print
        # can still invalidate a quote, independently of maker eligibility.
        if s.book and s.book_ms <= s.trade_ms:
            levels = s.book.asks if side > 0 else s.book.bids
            if any(q and side * (px - price) >= 0 for price, q in levels):
                s.book = None
        if "Trade" in s.gaps:
            return
        qty = positive(p["qty"])
        check(quantize_size(qty, s.config.sz_decimals) == qty, "INVALID_TRADE_SIZE")
        if s.plan and s.plan.mandate:
            mandate.trade(self, px)
        conditional.on_trade(self, px, p.get("flow5"))
        executions = matching.match_trade(s.queues, s.orders, side, px, qty, s.trade_ms)
        # A single sweep may fill several legs after an intervening add
        # changed their cost basis. Test that sweep as one possible exit.
        block_exit = False
        if s.execution_version == 1:
            reductions = [
                (s.orders[oid].limit_px, size)
                for oid, size, _ in executions
                if s.orders[oid].reduce_only
            ]
            block_exit = closes_at_loss(s.account, s.plan, reductions, s.config.maker_rate)
        for oid, qty, evidence in executions:
            o = s.orders[oid]
            if not o.active:
                continue
            if o.reduce_only and block_exit:
                self.finish(o, "LOSS_EXIT_BLOCKED")
                continue
            if s.config.strategy and not o.reduce_only and o.status != "CANCEL_PENDING":
                try:
                    check(s.fresh("Mark"), "STALE_MARK")
                    pace.check_execution(s, o, o.limit_px)
                    risk = assess(s.account, s.config, s.plan, s.mark, s.live())
                    check(risk.approved, risk.reason)
                    managed.validate_profit(s, s.plan, s.live(), quote=quote)
                except ValueError as exc:
                    self.finish(o, str(exc))
                    continue
            self.settle(o, qty, o.limit_px, "maker", _identity_from_trade(p), evidence)
            quote = None  # a second matched leg must value the updated inventory
            if not o.active:
                self.finish(o, "FILLED")
            elif o.primary_entry(s.plan) and o.enough:
                self.cancel(o, "ENTRY_ENOUGH")

    def settle(self, o, qty, px, role, source, evidence):
        s, a, plan = self.s, self.s.account, self.s.plan
        if o.reduce_only:
            if o.side * a.qty >= 0:
                return
            qty = min(qty, abs(a.qty))
        if not qty:
            return
        check(plan and plan.plan_id == o.plan_id, "ORPHAN_ORDER")
        if o.reduce_only and plan.position_policy and not plan.exit_reason:
            # A later partial TP can race a fresh, post-reduction authorization.
            self.begin_reduction("FILL_DURING_CANCEL")
            if plan.position_policy >= 2:
                # Reconcile after a whole maker print or immediate batch, even
                # when a late fill came from a target already being canceled.
                if plan.position_policy >= 8 and "IMMEDIATE_CLOSE" in (o.usage, o.reason):
                    self.recheck_targets = "IMMEDIATE_CLOSE"
                elif self.recheck_targets != "IMMEDIATE_CLOSE":
                    # A later fill on the same maker print must not undo
                    # the need to resize once for the whole sweep.
                    self.recheck_targets = ("DEFENSIVE_TRIM" if o.usage == "DEFENSIVE_TRIM"
                                            else "IMMEDIATE_REDUCE")
        fee = qty * px * (s.config.maker_rate if role == "maker" else s.config.taker_rate)
        if o.reduce_only:
            plan.entry_fees_left *= (abs(a.qty) - qty) / abs(a.qty)
        else:
            plan.entry_fees_left += fee
        if s.config.strategy:
            managed.track_fill(s, o, qty, px)
        realized = apply_fill(a, qty * o.side, px, fee)
        if s.config.strategy:
            plan.settled_net = (plan.settled_net or ZERO) + realized - fee
            self.recheck_protection = True
        o.fill(qty)
        # A late opening fill can recreate the exact size just liquidated.
        # Only suppress retries when there has been no intervening progress.
        if o.origin != "GUARD":
            s.last_guard = ""
        if plan.started_ms is None:
            plan.started_ms = s.now
            if plan.mandate:
                mandate.first_fill(self)
            plan.first_fill_px = px
            plan.primary_intent = o.intent_id
            if not s.config.strategy:
                plan.stop = px - plan.side * plan.stop_distance_usd
            self.record("STOP_LOCKED", plan_id=plan.plan_id, first_fill_px=px, stop=plan.stop)
            # Shorten only this leg, exactly once. Never move a deadline
            # forward on subsequent prints or extend the AI's original TTL.
            if o.complete_entry and o.can_rest and o.status == "PARTIAL":
                o.ttl = min(o.ttl, s.now + ENTRY_WAIT_MS - o.accepted_ms)
                self.schedule("EXPIRY", o.order_id, o.accepted_ms + o.ttl)
        if plan.counts_as_add(o):
            plan.added += qty
        if o.opening and plan.ladder:
            execution_plan.allocate(plan, qty)
        plan.losses += max(ZERO, -realized)
        plan.paid += max(ZERO, fee)
        if not o.reduce_only and plan.tp:
            plan.tp_refresh = True
        row = dict(
            fill_id=f"{o.order_id}#{len(s.fills) + 1}",
            order_id=o.order_id,
            plan_id=plan.plan_id,
            side=o.side,
            qty=qty,
            px=px,
            role=role,
            fee=fee,
            realized=realized,
            time_ms=s.now,
            source=source,
            evidence=evidence,
        )
        s.fills.append(row)
        self.log.append(dict(kind="FILL", **row))
        if plan.mandate:
            plan_targets.on_fill(self, o, qty)
        self.dirty = True
        if o.reduce_only and plan.trim:
            # One common reduction target. Maker fills, manual reductions and
            # forced corrections consume it too. Subsequent adds never refill it.
            left = max(ZERO, decimal(plan.trim["qty"]) - qty)
            plan.trim["qty"] = format(left, "f")
            if o.usage == "DEFENSIVE_TRIM":
                filled = decimal(plan.trim["filled_qty"]) + qty
                plan.trim["filled_qty"] = format(filled, "f")
            if not left:
                self.trim_cleared(plan.trim, "TRIM_SATISFIED")
                plan.trim = None
        if o.reduce_only and a.qty:
            # Once the trader has started exiting, do not rebuild the trim
            # with leftover entry inventory. Other ladder levels are separate.
            for other in s.live():
                if other.primary_entry(plan):
                    self.cancel(other, "ENTRY_REDUCED")
        if not a.qty:
            plan.exit_reason = plan.exit_reason or "FLAT"
            plan.tp_refresh = False

    def arrive(self, o):
        s = self.s
        if not o.active or o.status != "PENDING":
            return
        try:
            check(s.now < o.valid_until_ms, "EXPIRED")
            if not o.reduce_only:
                check(s.plan.validity == "valid", "AUTH_REVOKED")
            if o.trigger and not conditional.ready(self, o):
                return
            if conditional.wait_for_consumed_book(self, o):
                return
            if o.position_bound and o.origin in ("TP", "TP_LADDER"):
                if reason := execution_plan.target_block(s):
                    execution_plan.defer_target(self, o, reason)
                    return
            if o.origin == "TP_LADDER" and (s.receipts or s.frozen):
                execution_plan.defer_target(self, o)
                return
            if s.execution_version == 2 and o.origin == "TP" and s.receipts:
                # A mismatch may have appeared while the replacement was in flight.
                s.plan.tp_refresh = True
                self.finish(o, "RECONCILING")
                return
            check(s.fresh("Book"), "STALE_BOOK")
            check(o.execution_revision == s.config_version, "STALE_CONFIG")
            check(not s.plan.exit_reason, "EXIT_PENDING")
            if o.origin == "EXPIRY":
                check(
                    (s.mode == "RUNNING" or (s.manage_paused and o.reduce_only))
                    and not s.receipts
                    and not s.frozen
                    and s.fresh("Mark")
                    and "Trade" not in s.gaps,
                    "AUTH_REVOKED",
                )
                if o.primary_entry(s.plan):
                    self.check_entry_remainder(o)
            if o.reduce_only:
                check(o.side * s.account.qty < 0, "FLAT")
                if o.usage == "IMMEDIATE_CLOSE":
                    # Fills racing an in-flight cancellation still belong to this
                    # round. Size the single IOC at arrival, keeping its limit.
                    if o.qty != abs(s.account.qty):
                        self.record(
                            "CLOSE_RESIZED",
                            order_id=o.order_id,
                            requested=o.qty,
                            qty=abs(s.account.qty),
                        )
                        o.qty = abs(s.account.qty)
                elif o.usage == "IMMEDIATE_REDUCE":
                    # A resting exit may have filled in transit. Never increase
                    # the requested trim or turn it into an accidental full exit.
                    check(o.reduce_floor and abs(s.account.qty) > o.reduce_floor, "TRIM_SATISFIED")
                else:
                    # A v8 close resizes to the actual residual on arrival and
                    # must not displace an already submitted resting target.
                    reserved = sum(
                        x.remaining
                        for x in s.live()
                        if x.reduce_only and x.usage != "IMMEDIATE_REDUCE"
                        and not (s.plan.position_policy >= 8 and x.usage == "IMMEDIATE_CLOSE")
                    )
                    check(reserved <= abs(s.account.qty), "REDUCE_LIMIT")
            else:
                check(
                    s.fresh("Mark") and s.mode == "RUNNING" and not s.frozen and not s.receipts,
                    "INCREASE_BLOCKED",
                )
                risk = assess(s.account, s.config, s.plan, s.mark, s.live())
                check(risk.approved, risk.reason)
                if s.config.strategy:
                    managed.validate_profit(s, s.plan, s.live())
                if conditional.wait_for_quote(self, o):
                    return
                if s.plan.mandate:
                    check(not s.plan.mandate["revoked"], "AUTH_REVOKED")
                    if o.opening and s.plan.started_ms is None:
                        from .decision.authorization import recheck
                        recheck(s)
            o.accepted_ms, o.accepted_seq = s.now, s.next_serial()
            if o.can_rest:
                check("Trade" not in s.gaps, "TRADE_GAP")
            if o.execution == "ALO":
                self.rest(o)
                return
        except ValueError as exc:
            self.finish(o, str(exc))
            return
        self.sweep(o)

    def rest(self, o):
        s = self.s
        queue = matching.post_alo if o.execution == "ALO" else matching.post_resting
        note = queue(s.queues, s.book, o)
        # A GTC sweep may already have settled part of this same order.
        if not o.filled:
            o.status = "RESTING"
        if not o.position_bound:
            self.schedule("EXPIRY", o.order_id, o.accepted_ms + o.ttl)
        self.record("RESTING", order_id=o.order_id, note=note)
        self.dirty = True
        if o.primary_entry(s.plan) and o.enough:
            self.cancel(o, "ENTRY_ENOUGH")

    def sweep(self, o):
        """Take eligible depth once. Only GTC keeps an unfilled remainder."""
        s = self.s
        size = min(o.remaining, abs(s.account.qty)) if o.reduce_only else o.remaining
        if o.usage == "IMMEDIATE_REDUCE":
            size = min(size, abs(s.account.qty) - o.reduce_floor)
        if size:
            if (
                s.execution_version == 1
                and o.origin != "GUARD"
                and o.reduce_only
                and size == abs(s.account.qty)
            ):
                preview = matching.match_ioc(s.book, o.side, size, o.limit_px, consume=False)
                if closes_at_loss(s.account, s.plan, preview, s.config.taker_rate):
                    self.finish(o, "LOSS_EXIT_BLOCKED")
                    return
            first_open = o.action == "OPEN" and s.plan.started_ms is None
            if first_open or (s.execution_version == 2 and not o.reduce_only):
                preview = matching.match_ioc(s.book, o.side, size, o.limit_px, consume=False)
                if preview:
                    best = preview[0][0]
                    try:
                        pace.check_execution(s, o, best)
                    except ValueError as exc:
                        self.finish(o, str(exc))
                        return
                    projected = s.plan
                    if first_open and not s.config.strategy:
                        # A better first price shifts the stop too.
                        from dataclasses import replace

                        projected = replace(s.plan, stop=best - o.side * s.plan.stop_distance_usd)
                        if projected.stop <= 0:
                            self.finish(o, "INVALID_STOP_DISTANCE")
                            return
                    risk = assess(
                        s.account,
                        s.config,
                        projected,
                        s.mark,
                        s.live(),
                        ioc_best=(o.order_id, best) if s.execution_version == 2 else None,
                    )
                    if not risk.approved:
                        self.finish(o, risk.reason)
                        return
            fills = matching.match_ioc(s.book, o.side, size, o.limit_px)
            for px, qty in fills:
                self.settle(o, qty, px, "taker", s.book.book_id, "book")
        if o.execution == "GTC" and o.remaining:
            self.rest(o)
            return
        self.finish(o, "FILLED" if not o.remaining else "IOC_REMAINDER")
        if (o.usage in ("IMMEDIATE_REDUCE", "DEFENSIVE_TRIM") and o.filled
                and s.plan.position_policy < 2):
            # Paper reconciliation policy, not a claim about venue cancellation
            # priority. No fill means the original targets remain intact.
            self.release_reductions(abs(s.account.qty), o.usage)

    def release_reductions(self, available, reason):
        s = self.s
        for other in sorted(
            (o for o in s.live() if o.reduce_only), key=lambda x: abs(x.limit_px - s.mark)
        ):
            # A market close resizes on arrival. A market trim can only shrink.
            # Neither owns a resting quantity. A triggered stop preempts both.
            if other.usage in ("IMMEDIATE_CLOSE", "IMMEDIATE_REDUCE"):
                continue
            if s.plan.position_policy >= 2 and other.status == "CANCEL_PENDING":
                # Count until ACK for admission, but don't evict another target
                # to make room for an order that is already on its way out.
                continue
            if other.remaining <= available:
                available -= other.remaining
            elif available and other.can_rest and (
                reason == "IMMEDIATE_CLOSE" or (
                    reason == "IMMEDIATE_REDUCE" and s.plan.mandate and other.origin == "TP_LADDER"
                )
            ):
                # Simulated reduce-only amendment. Keep filled quantity, FIFO,
                # deadline and identity. Never offer the clipped part as a
                # canceled quantity that can later be replaced.
                prior = other.qty
                if other.original_target_qty is None:
                    other.original_target_qty = prior
                other.qty = other.filled + available
                self.record("TARGET_RESIZED", order_id=other.order_id, requested=prior,
                            qty=other.qty, remaining=available, reason=reason)
                available = ZERO
                self.dirty = True
            else:
                self.cancel(other, reason)

    def check_entry_remainder(self, o):
        s = self.s
        check(s.account.qty * o.side > 0, "FLAT")
        # Do not undo a discretionary trim or a target hit during the wait.
        check(not any(
            other.plan_id == o.plan_id and other.reduce_only
            and (
                other.filled or (other.active and other.execution == "IOC")
                # A passive attached target in transit is not a decision to exit.
                # Keep the original veto when replaying older entry policies.
                or (other.execution == "GTC" and other.status == "PENDING" and (
                    not s.plan.single_entry or execution_plan.pending_reduction(other)
                    or execution_plan.exits_now(s, other)
                ))
            )
            for other in s.orders.values()
        ), "ENTRY_REDUCED")

    def entry_price(self, o, prior):
        """Price a one-shot paper market order only after cancel confirmation."""
        s = self.s
        check(s.fresh("Book") and s.fresh("Mark") and "Trade" not in s.gaps, "STALE_BOOK")
        # Reuse the paper market order slippage tolerance, anchored to the
        # original entry (never to an already displaced best quote).
        cap = quantize_perp_price(
            o.limit_px * (1 + o.side * s.config.exit_slippage_bps / 10000),
            s.config.sz_decimals, is_buy=o.side > 0,
        )
        if prior is not None and (cap - prior) * o.side > 0:
            cap = prior
        depth = matching.match_ioc(s.book, o.side, o.canceled, cap, consume=False)
        check(depth, "ENTRY_PRICE_MOVED")
        return depth[-1][0]

    def replace_expired(self, o):
        s = self.s
        complete = o.reason == "ENTRY_TIMEOUT" and o.primary_entry(s.plan)
        if o.primary_entry(s.plan) and o.enough:
            o.fallback_px = None
            return
        if s.receipts and o.fallback_px and o.reason == "EXPIRY":
            self.record("EXPIRY_WAIT", order_id=o.order_id)
            return
        price, o.fallback_px = o.fallback_px, None
        if not o.canceled or (not complete and (not price or o.reason != "EXPIRY")):
            return
        try:
            check(s.plan and s.plan.plan_id == o.plan_id and not s.plan.exit_reason, "EXIT_PENDING")
            check(
                (s.mode == "RUNNING" or (s.manage_paused and o.reduce_only))
                and not s.receipts
                and not s.frozen,
                "NOT_RUNNING",
            )
            until = o.fallback_until
            if complete:
                check(not s.plan.uncertain, "RECONCILING")
                if s.plan.mandate:
                    check(not s.plan.mandate["revoked"], "AUTH_REVOKED")
                    price = o.limit_px  # proposal.1 never pays beyond the authorized entry
                price = self.entry_price(o, price)
                until = s.now + s.config.order_latency_ms + 1
                if o.fallback_until:
                    until = min(until, o.fallback_until)
            check(s.now < until, "AUTH_EXPIRED")
            check(s.fresh("Mark") and s.fresh("Book"), "STALE_BOOK")
            check(o.execution_revision == s.config_version, "STALE_CONFIG")
            qty = o.canceled
            if o.reduce_only:
                qty = min(qty, abs(s.account.qty))
            else:
                check(qty * price >= s.config.min_notional, "MIN_NOTIONAL")
            if o.primary_entry(s.plan):
                self.check_entry_remainder(o)
                check(not s.plan.triggered(price), "INVALID_STOP")
                if s.plan.ladder:
                    check(all(o.side * (decimal(t["limit_px"]) - price) > 0
                              for t in s.plan.ladder), "INVALID_TAKE_PROFIT")
                if s.plan.tp:
                    check(o.side * (positive(s.plan.tp["limit_px"]) - price) > 0, "INVALID_TAKE_PROFIT")
            check(qty > 0, "NO_REMAINDER")
            oid = o.order_id + "~ioc"
            child = Order(
                oid,
                o.intent_id,
                oid,
                o.decision_id,
                o.plan_id,
                o.action,
                o.side,
                qty,
                price,
                "IOC",
                until,
                s.now,
                parent=o.order_id,
                origin="EXPIRY",
                opening=o.opening,
                entry_stop=o.entry_stop,
                entry_risk=o.entry_risk,
                leverage=o.leverage,
                add_kind=o.add_kind,
                batch_id=o.batch_id,
                complete_entry=o.complete_entry,
            )
            self.review([child], s.plan)
        except ValueError as exc:
            self.record("EXPIRY_SKIPPED", order_id=o.order_id, reason=str(exc))

    def retire_expired_tp(self):
        s, plan = self.s, self.s.plan
        if (
            self.legacy_guard or not s.config.strategy or not plan or not plan.tp
            or not plan.tp_until or s.now < plan.tp_until
            or any(o.origin == "TP" for o in s.live())
        ):
            return
        # Keep the actual orders and original deadline as historical evidence.
        # An in-flight cancellation still reserves inventory until its ACK.
        plan.tp, plan.tp_refresh = None, False
        self.record("TP_UNAVAILABLE", reason="EXPIRED", plan_id=plan.plan_id)
        self.dirty = True

    def refresh_tp(self):
        s, plan = self.s, self.s.plan
        self.retire_expired_tp()
        if plan and plan.mandate:
            plan_targets.refresh(self)
            return
        if plan and plan.ladder:
            execution_plan.attach(self)
            return
        if not plan or not plan.tp or not plan.tp_refresh or plan.exit_reason:
            return
        if any(o.usage == "IMMEDIATE_REDUCE"
               or (plan.position_policy >= 8 and o.usage == "IMMEDIATE_CLOSE") for o in s.live()):
            return
        prior = [x for x in s.live() if x.origin == "TP"]
        if prior:
            for old in prior:
                self.cancel(old, "RESIZE_TP")
            return
        if not s.account.qty:
            return
        persistent = "rest_ttl_ms" not in plan.tp
        if persistent and execution_plan.target_block(s):
            return
        if plan.tp_until:
            until = plan.tp_until
            ttl = until - s.now - s.config.order_latency_ms
        else:
            until, ttl = execution_plan.target_window(s, plan.tp, s.now)
            if not persistent:
                plan.tp_until = until
        if s.execution_version == 2 and s.receipts and (persistent or ttl > 0):
            # Keep the refresh request and original expiry until all terminal
            # quantities agree. Hard protection never waits for receipts.
            return
        plan.tp_generation += 1
        oid = f"~tp/{plan.plan_id}/{plan.tp_generation}"
        if not s.fresh("Book") and (persistent or ttl > 0):
            self.record("TP_PENDING", reason="STALE_BOOK")
            return
        plan.tp_refresh = False
        if not persistent and ttl <= 0:
            if s.config.strategy and not self.legacy_guard:
                # Even a new replacement cannot arrive by the original TTL.
                plan.tp = None
                self.record("TP_UNAVAILABLE", reason="EXPIRED", plan_id=plan.plan_id)
                self.dirty = True
            else:
                self.record("TP_UNAVAILABLE", reason="EXPIRED")
            return
        p = dict(
            command_id=oid,
            decision_id=oid,
            action="CLOSE",
            qty=abs(s.account.qty),
            limit_px=plan.tp["limit_px"],
            rest_ttl_ms=ttl,
            execution="GTC" if persistent else "ALO",
            valid_until_ms=until,
        )
        try:
            (order,) = build_orders(p, s.config, plan, s.now)
            order.origin = "TP"
            if not self.review([order], plan):
                self.record("TP_UNAVAILABLE", reason=self.log[-1]["reason"])
        except ValueError as exc:
            self.record("TP_UNAVAILABLE", reason=str(exc))

    def trigger_evidence(self):
        s, plan = self.s, self.s.plan
        if self.legacy_guard or not s.config.strategy:
            return {}
        # The first triggering mark is the relevant one even if a stop
        # subsequently escalates to liquidation.
        if plan.trigger_mark is None:
            plan.trigger_mark = (s.mark_ms, s.mark)
        return dict(mark_ms=s.mark_ms)

    def check_mark_gap_stop(self):
        """Only a newly received executable HL quote can advance the fallback.

        Run after all same-cut facts so Mark recovery, explicit exits and depth
        invalidation win. A burst of delayed packets cannot satisfy both clocks.
        """
        s, plan = self.s, self.s.plan
        if (not plan or plan.position_policy < 8 or not s.account.qty or plan.exit_reason
                or "Mark" not in s.gaps or not s.fresh("Book") or s.book_ms <= s.mark_ms):
            return
        levels = s.book.bids if plan.side > 0 else s.book.asks
        best = next((px for px, qty in levels if qty), None)
        if best is None or not plan.triggered(best):
            plan.mark_gap_evidence = None
            return
        run = plan.mark_gap_evidence
        if run and s.book_ms <= run["last_book_ms"]:
            return
        if run is None or s.book_ms - run["last_book_ms"] > s.config.stale_ms:
            run = plan.mark_gap_evidence = dict(first_ms=s.now, first_book_ms=s.book_ms, count=0)
        run["last_book_ms"] = s.book_ms
        run["count"] += 1
        span = min(s.now - run["first_ms"], s.book_ms - run["first_book_ms"])
        if run["count"] < MARK_GAP_MIN_BOOKS or span < MARK_GAP_CONFIRM_MS:
            return
        # This is a stop with distinct book evidence, never a synthetic mark
        # or liquidation. The normal guard still checks depth at IOC arrival.
        self.record("MARK_GAP_STOP", plan_id=plan.plan_id, qty=s.account.qty, stop=plan.stop,
                    book_ms=s.book_ms, book_age_ms=s.now - s.book_ms, best_px=best,
                    breach_count=run["count"], breach_ms=span)
        plan.mark_gap_evidence = None
        plan.exit_reason = "STOP"
        self.dirty = True
        self.guard()

    def guard(self):
        s, plan = self.s, self.s.plan
        if self.recheck_targets:
            if not plan or plan.exit_reason:
                self.recheck_targets = None
            elif not any(o.usage == "IMMEDIATE_REDUCE" and o.status == "PENDING"
                         and s.timers["ARRIVE/" + o.order_id][0] == s.now for o in s.live()):
                self.release_reductions(abs(s.account.qty), self.recheck_targets)
                self.recheck_targets = None
        if not plan:
            if s.mode == "STOPPING" and not (s.receipts or s.account.qty or s.live()):
                s.mode = "STOPPED"
            s.band = "NORMAL"
            return
        if s.fresh("Mark"):
            s.band = exposure_band(s.account, s.config, s.mark)
            if s.band == "LIQUIDATION":
                if plan.exit_reason != "LIQUIDATION":
                    self.record(
                        "LIQUIDATION_TRIGGERED",
                        plan_id=plan.plan_id,
                        mark=s.mark,
                        stop=plan.stop,
                        stop_crossed=plan.triggered(s.mark),
                        qty=s.account.qty,
                        **self.trigger_evidence(),
                    )
                    self.dirty = True
                plan.exit_reason = "LIQUIDATION"
            elif plan.triggered(s.mark) and not plan.exit_reason:
                plan.exit_reason = "STOP"
                self.record(
                    "STOP_TRIGGERED" if s.account.qty else "ENTRY_INVALIDATED",
                    plan_id=plan.plan_id,
                    mark=s.mark,
                    stop=plan.stop,
                    qty=s.account.qty,
                    **self.trigger_evidence(),
                )
                self.dirty = True
        if plan.mandate:
            mandate.guard(self)
        if self.recheck_protection and s.config.strategy and s.account.qty and not plan.exit_reason:
            # Only booked changes and a new protection price can impair this
            # admission test. Floating losses alone never create a second stop.
            self.recheck_protection = False
            reason = managed.protection_gap(s)
            if reason != plan.protection_hold:
                self.record(
                    "PROTECTION_LOST" if reason else "PROTECTION_RESTORED",
                    reason=reason or "OK",
                    stop=plan.stop,
                    plan_id=plan.plan_id,
                    protection_version=plan.protection_version,
                )
                plan.protection_hold = reason
                self.dirty = True
            if reason == "STOP_MARGIN":
                # The selected mark trigger no longer precedes maintenance.
                plan.exit_reason = "PROTECTION_LOST"
        if plan.exit_reason:
            self.revoke_mandate(plan.exit_reason)
            plan.tp_refresh = False
            if plan.trim:
                self.trim_cleared(plan.trim, plan.exit_reason)
                plan.trim = None
            self.invalidate_authorizations()
            for order in s.live():
                invalid = order.trigger and plan.exit_reason == "STOP"
                self.cancel(order, "TRIGGER_INVALIDATED" if invalid else plan.exit_reason)
        else:
            if (plan.trim and not plan.trim_pending and s.fresh("Mark")
                    and plan.side * (s.mark - decimal(plan.trim["mark_px"])) <= 0):
                # Latch once on an observed mark, independently of book latency.
                # Repricing and expiry children must not rebuild a cut position.
                plan.trim.update(triggered=True, original_qty=plan.trim["qty"], filled_qty="0",
                                 trigger_mark_ms=s.mark_ms, trigger_mark=format(s.mark, "f"))
                self.record("TRIM_TRIGGERED", plan_id=plan.plan_id, mark=s.mark,
                            mark_ms=s.mark_ms, **plan.trim)
                plan.increase_cut_ms = s.now
                self.dirty = True
                execution_plan.abort(self, "TRIM_TRIGGERED")
                self.invalidate_authorizations(increases_only=True)
                self.cancel_increases("TRIM_TRIGGERED")
            if plan.protection_hold:
                self.cancel_increases("PROTECTION_LOST")
            if s.band != "NORMAL":
                self.cancel_increases("EXPOSURE_LIMIT")
            if s.execution_version == 1 and s.account.qty:
                exits = sorted(
                    (o for o in s.live() if o.reduce_only and o.execution == "ALO"),
                    key=lambda o: plan.side * o.limit_px,
                )
                if closes_at_loss(
                    s.account, plan, [(o.limit_px, o.remaining) for o in exits], s.config.maker_rate
                ):
                    for o in exits:
                        if closes_at_loss(
                            s.account, plan, [(o.limit_px, abs(s.account.qty))], s.config.maker_rate
                        ):
                            self.cancel(o, "LOSS_EXIT_BLOCKED")
            if s.fresh("Mark") and any(not o.reduce_only for o in s.live()):
                risk = assess(s.account, s.config, plan, s.mark, s.live())
                if not risk.approved:
                    self.cancel_increases(risk.reason)
                elif s.config.strategy:
                    try:
                        # A trade can invalidate the last depth without a
                        # feed gap. Leave existing orders queued until the
                        # next valid book or the original stale timer. Keep
                        # testing the stress floor. Admission, arrival and
                        # actual maker fills still demand an executable quote.
                        waiting = (
                            not self.legacy_guard and s.book is None
                            and "Book" not in s.gaps and "STALE/Book" in s.timers
                        )
                        managed.validate_profit(s, plan, s.live(), defer_quote=waiting)
                    except ValueError as exc:
                        self.cancel_increases(str(exc))
        correction = s.band == "HARD" and (s.execution_version == 1 or s.fresh("Mark"))
        # Distinct timers prevent a later stop or forced correction from
        # inheriting a discretionary trim's earlier simulated arrival time.
        if trim_ready(s):
            tag = self.trim_tag()
            if s.last_guard != tag and "GUARD/trim" not in s.timers:
                self.schedule("GUARD", "trim", s.now + s.config.order_latency_ms)
        elif plan.trim_pending and correction:
            # A print may invalidate the book many times during transit.
            # Keep the due time in that case and recheck depth at arrival.
            s.timers.pop("GUARD/trim", None)
        if s.execution_version == 2 and not plan.exit_reason and not correction:
            # A stale mark cannot authorize a correction. Drop the timer before
            # protect() could mark this unchanged quote as already attempted.
            s.timers.pop("GUARD/exit", None)
        if s.account.qty and (plan.exit_reason or correction):
            if s.fresh("Book"):
                tag = f"{s.book.book_id}/{s.account.qty}/{s.mark}/{plan.exit_reason}"
                if s.last_guard != tag and "GUARD/exit" not in s.timers:
                    self.schedule("GUARD", "exit", s.now + s.config.order_latency_ms)
            elif plan.exit_reason:
                reason = (
                    "LIQUIDATION_UNRESOLVED" if plan.exit_reason == "LIQUIDATION" else "EXIT_PENDING"
                )
                self.record(reason, reason=plan.exit_reason)
        elif not s.account.qty and not s.live() and not s.receipts:
            s.timers.pop("GUARD/exit", None)
            if plan.started_ms is not None:
                closed = dict(
                    plan_id=plan.plan_id,
                    opened_ms=plan.started_ms,
                    closed_ms=s.now,
                    reason=plan.exit_reason,
                    uncertain=plan.uncertain,
                    net=_round_net(s, plan),
                )
                if s.config.strategy:
                    closed.update(
                        risk_usd=plan.target,
                        protected_profit_usd=plan.profit_floor,
                        stop=plan.stop,
                        protection_version=plan.protection_version,
                        adverse_adds=len(plan.adverse_intents),
                    )
                s.rounds.append(closed)
                self.record("ROUND_CLOSED", **closed)
            if plan.mandate:
                mandate.ended(self)
            s.plan = None
            s.last_guard = ""
            s.band = "NORMAL"
            if s.next_config:
                s.config, s.next_config = s.next_config, None
                if s.config.strategy:
                    s.config_version += 1
                    self.record("CONFIG", version=s.config_version)
                    for stream, ts in (("Book", s.book_ms), ("Mark", s.mark_ms)):
                        if ts >= 0:
                            if s.now - ts > s.config.stale_ms:
                                self.gap(stream)
                            else:
                                self.schedule("STALE", stream, ts + s.config.stale_ms + 1)
            if s.mode == "STOPPING":
                s.mode = "STOPPED"
            self.dirty = True
        elif not plan.trim_pending:
            self.refresh_tp()
            if plan.mandate and not plan.exit_reason:
                plan_adds.advance(self)

    def trim_tag(self):
        # A partial IOC must await a distinct depth snapshot. Mark updates
        # alone cannot supply more liquidity or change the slippage baseline.
        return f"trim/{self.s.plan.trim['command_id']}/{self.s.book.book_id}"

    def protect(self, *, trim=False):
        s = self.s
        if not s.plan or not s.account.qty or not s.fresh("Book"):
            return
        if trim and not trim_ready(s):
            return
        tag = self.trim_tag() if trim else f"{s.book.book_id}/{s.account.qty}/{s.mark}/{s.plan.exit_reason}"
        if s.last_guard == tag:
            return
        s.last_guard = tag
        request = protection_request(s, trim=trim)
        if not request:
            return
        qty, px = request
        if not (s.plan.exit_reason or trim):
            # Free enough discretionary reservations for this forced reduction.
            self.release_reductions(abs(s.account.qty) - qty, "EXPOSURE_CORRECTION")
        oid = f"~guard/{s.next_serial()}"
        o = Order(
            oid,
            oid,
            s.plan.trim["command_id"] if trim else oid,
            s.plan.trim["decision_id"] if trim else oid,
            s.plan.plan_id,
            "REDUCE" if trim else "CLOSE",
            -s.plan.side,
            qty,
            px,
            "IOC",
            s.now + 1,
            s.now,
            origin="GUARD",
            accepted_ms=s.now,
            config_version=s.config_version,
            usage="DEFENSIVE_TRIM" if trim else s.plan.exit_reason or "EXPOSURE_CORRECTION",
            # A missing mark cannot serve as the fill slippage benchmark.
            reference_px=s.mark if s.plan.position_policy < 8 or s.fresh("Mark") else ZERO,
            entry_px=s.account.entry_px,
        )
        s.orders[oid] = o
        evidence = {}
        observed = s.plan.trigger_mark
        if trim:
            observed = s.plan.trim["trigger_mark_ms"], decimal(s.plan.trim["trigger_mark"])
        if observed and not self.legacy_guard:
            trigger_ms, trigger = observed
            levels = s.book.bids if o.side < 0 else s.book.asks
            best = next(price for price, available in levels if available)
            deviation = (best - trigger) * 10000 / trigger
            # This is a quality flag, not a fill-price substitution or a
            # delay. An observed basis on a post-trigger book is legitimate.
            uncertain = s.book_ms < trigger_ms and abs(deviation) > s.config.exit_slippage_bps
            if uncertain:
                s.plan.uncertain = True
            evidence = dict(
                trigger_mark_ms=trigger_ms,
                trigger_mark=trigger,
                book_ms=s.book_ms,
                book_age_ms=s.now - s.book_ms,
                best_px=best,
                deviation_bps=deviation,
                uncertain_quote=uncertain,
            )
        self.record("PROTECTION", reason=o.usage, order_id=oid, **evidence)
        self.sweep(o)

    def drain(self):
        s = self.s
        if self.mark_gap_book:
            self.mark_gap_book = False
            self.check_mark_gap_stop()
        while s.timers:
            time, _, owner, kind = min(s.timers.values())
            if time > s.now:
                break
            if kind == "ARRIVE" and s.plan and s.plan.position_policy >= 4:
                # Timers persist in submission order. Keep the historical time
                # and event priorities, but do not sort order IDs as strings.
                owner = next(t[2] for t in s.timers.values() if t[0] == time and t[3] == kind)
            del s.timers[kind + "/" + owner]
            if kind == "GUARD":
                self.protect(trim=owner == "trim")
            elif kind in mandate.TIMERS:
                mandate.timer(self, kind, owner)
            elif kind == "REPLAN":
                execution_plan.activate(self, owner)
            elif kind == "STALE":
                if not s.fresh(owner):
                    self.gap(owner)
            else:
                o = s.orders[owner]
                if kind == "ARRIVE":
                    self.arrive(o)
                elif kind == "EXPIRY":
                    timeout = (
                        o.status == "PARTIAL" and o.primary_entry(s.plan)
                        and time == s.plan.started_ms + ENTRY_WAIT_MS
                    )
                    reason = "ENTRY_TIMEOUT" if timeout else "EXPIRY"
                    self.cancel(o, "TRIGGER_EXPIRED" if o.trigger else reason)
                elif kind == "CANCEL" and o.active:
                    self.finish(o, o.reason)
                    self.replace_expired(o)
            self.guard()
        # A path step changes the visible order but must not invalidate a
        # same-cut manual cancel of that exact order before it can arrive.
        if self.dirty or self.trigger_dirty:
            s.version += 1
            self.dirty = self.trigger_dirty = False
        self.metrics()

    def metrics(self):
        s = self.s
        equity = s.account.equity(s.mark)
        s.high_water = max(s.high_water, equity)
        s.max_drawdown = max(s.max_drawdown, (s.high_water - equity) / s.high_water)
        day = s.now // 86400000
        if day != s.day:
            if s.day >= 0:
                s.day_start += s.daily.get(str(s.day), ZERO)
            s.day = day
        s.daily[str(day)] = equity - s.day_start


def _identity_from_trade(p):
    return f"trade/{p['coin']}/{p['block_time']}/{p['tid']}"


def check_state(s):
    check(
        type(s.execution_version) is int and s.execution_version in (1, 2), "INVALID_EXECUTION_VERSION"
    )
    if s.plan and s.plan.mandate is not None:
        mandate.check_owner(s)
    a = s.account
    check(a.cash == a.initial_cash + a.realized - a.fees + a.funding, "CASH_MISMATCH")
    check(bool(a.qty) == bool(a.cost) and a.cost >= 0, "COST_MISMATCH")
    check(not a.qty or (s.plan and a.qty * s.plan.side > 0 and s.plan.stop > 0), "UNPROTECTED_POSITION")
    if a.qty:
        if s.plan.trim:
            check(ZERO < decimal(s.plan.trim["qty"]) < abs(a.qty)
                  and not s.plan.triggered(decimal(s.plan.trim["mark_px"])), "INVALID_TRIM")
        check(
            s.plan.first_fill_px is not None
            and (
                s.plan.protection_version >= 1
                and s.plan.initial_stop > 0
                and s.plan.side * (s.plan.stop - s.plan.initial_stop) >= 0
                if s.config.strategy
                else s.plan.stop == s.plan.first_fill_px - s.plan.side * s.plan.stop_distance_usd
            ),
            "STOP_ANCHOR_CHANGED",
        )
    check(not s.live() or s.plan, "ORPHAN_ORDER")
    if s.plan and s.plan.validity != "valid":
        check(s.plan.validity in ("invalid", "unknown") and s.plan.validity_command_id
              and s.plan.increase_cut_ms is not None,
              "BAD_PLAN_STATE")
        check(all(o.reduce_only or o.status == "CANCEL_PENDING" for o in s.live()),
              "FROZEN_INCREASE")
    for order in s.orders.values():
        if order.trigger and order.active:
            check(order.status == "PENDING" and order.action == "OPEN" and order.execution == "IOC"
                  and not a.qty and order.plan_id == s.plan.plan_id
                  and ("EXPIRY/" + order.order_id) in s.timers
                  and (("ARRIVE/" + order.order_id) in s.timers) == (order.triggered_ms is not None)
                  and (order.trigger_step == 1 + len(order.trigger.get("then", [])))
                  == (order.triggered_ms is not None), "BAD_TRIGGER_STATE")
        check(
            order.remaining >= 0
            and order.filled >= 0
            and order.canceled >= 0
            and order.active == bool(order.remaining),
            "BAD_REMAINDER",
        )


def step_group(state, events, *, _reducer=Reducer, _clone=deepcopy):
    """All events must be validated, ordered and from a single receive time."""
    check(events and len({e.recv_ms for e in events}) == 1, "NOT_A_TIME_GROUP")
    with localcontext(CONTEXT):
        s = _init(events[0]) if state is None else _clone(state)
        engine = _reducer(s)
        at = events[0].recv_ms
        pending = []
        seen = set()
        for e in events:
            key = "event/" + e.event_id
            content = _canonical(asdict(e))
            if content in seen or s.identities.get(key) == content:
                continue
            seen.add(content)
            check(state is None or at != s.now, "TIME_GROUP_CLOSED")
            check(at >= s.now and e.seq > (pending[-1].seq if pending else s.seq), "OUT_OF_ORDER_INPUT")
            pending.append(e)
        if not pending:
            return s, engine.log
        while s.timers and min(s.timers.values())[0] < at:
            s.now = min(s.timers.values())[0]
            engine.drain()
        s.now = at
        for e in pending:
            key = "event/" + e.event_id
            value = _canonical(asdict(e))
            if key in s.identities:
                s.seq = e.seq
                engine.conflict(key)
                engine.guard()
                continue
            s.identities[key] = value
            start = len(engine.log)
            engine.handle(e)
            if e.kind == "Command":
                for rec in engine.log[start:]:
                    if rec["kind"] in ("APPROVED", "REJECTED"):
                        rec.setdefault("decision_id", e.payload["decision_id"])
                        rec.setdefault("action", e.payload["action"])
        engine.drain()
        check_state(s)
        return s, engine.log


def step(state, event: Event):
    return step_group(state, [event])
