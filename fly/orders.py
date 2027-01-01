"""Order identity, outstanding quantity and immutable-at-entry plan limits.

Remaining quantity follows Hyper-Echo f0fb9c37 mirror/limit_exits.py:28-40,
110-117. Never auto-clip a new discretionary request.
"""

from dataclasses import dataclass, field
from decimal import Decimal

from .model import Config, check, entry_leverage, supports_policy
from .precision import ZERO, decimal, positive, quantize_perp_price, quantize_size


@dataclass
class Plan:
    plan_id: str
    side: int
    stop: Decimal
    stop_distance_usd: Decimal
    adverse: bool
    # None belongs only to newly opened dynamic rounds. An old zero is a
    # binding prohibition, even after a later management command upgrades policy.
    max_added: Decimal | None
    start_equity: Decimal
    target: Decimal
    buffer: Decimal
    tp: dict | None = None
    started_ms: int | None = None
    added: Decimal = ZERO
    losses: Decimal = ZERO
    paid: Decimal = ZERO
    funding_paid: Decimal = ZERO
    exit_reason: str = ""
    primary_intent: str = ""
    first_fill_px: Decimal | None = None
    entry_fees_left: Decimal = ZERO
    uncertain: bool = False
    tp_generation: int = 0
    tp_refresh: bool = False
    tp_until: int = 0
    protection_version: int = 0
    initial_stop: Decimal = ZERO
    profit_floor: Decimal | None = None
    adverse_intents: set = field(default_factory=set)
    opening_notional: Decimal = ZERO
    risk_lots: dict = field(default_factory=dict)
    protection_hold: str = ""
    settled_net: Decimal | None = None
    # Original mark observation for a latched protective exit. Later marks,
    # including a rebound before the simulated IOC arrives, must not replace it.
    trigger_mark: tuple[int, Decimal] | None = None
    adjustment: dict | None = None
    ladder: list | None = None
    restored: Decimal = ZERO
    # One explicit, round-scoped defensive reduction. qty is the unfilled
    # authorization, never a percentage of a potentially larger future position.
    trim: dict | None = None
    # Persist the admission and exit policy so delayed fills replay identically.
    position_policy: int = 0
    # Pre-exit intents must not regain their original privileges via repricing.
    increase_cut_ms: int | None = None
    # A delayed pre-gap book cannot establish new queue depth for an exit.
    exit_book_after_ms: int | None = None
    # None for historical rounds, which used their fixed configuration.
    leverage: int | None = None
    # Only while Mark is missing. A bounded run of independent HL quotes.
    mark_gap_evidence: dict | None = None
    # Independent of order progress. Only an accepted new increase can
    # reauthorize an unknown round. An invalid round is exit-only for life.
    validity: str = "valid"
    validity_command_id: str | None = None
    # Only an admitted proposal.1 owns future, explicitly scoped orders.
    mandate: dict | None = None

    def margin_leverage(self, config):
        return config.leverage if self.leverage is None else Decimal(self.leverage)

    @property
    def dynamic_add(self):
        return self.max_added is None

    @property
    def single_entry(self):
        # v1 paces increases, v2 reconciles immediate reductions, v3 keeps
        # one entry intent, v4 preserves submission order on tied arrivals.
        return self.position_policy >= 3

    @property
    def trim_pending(self):
        return bool(self.trim and self.trim["triggered"])

    @classmethod
    def open(cls, command, config: Config, equity):
        p = command["plan"]
        side = 1 if command["direction"] == "LONG" else -1
        target, buffer = config.budget(equity)
        leverage = None
        if supports_policy(command, 6):
            check(config.strategy, "INVALID_ENTRY_POLICY")
            leverage = entry_leverage(command.get("leverage"), config.contract_leverage)
        else:
            check("leverage" not in command, "INVALID_LEVERAGE")
        if config.strategy:
            stop = stop_price(p.get("stop_mark_px"), config)
            if supports_policy(command, 5):
                # Lock the configured ceiling once, before the first fill.
                # The same pool covers the entry, additions, and their costs.
                check("risk_usd" not in p, "UNEXPECTED_RISK")
                risk = positive(target, "RISK_CAP")
            else:
                risk = positive(p.get("risk_usd"), "MISSING_RISK")
                check(risk <= target, "RISK_CAP")
            dynamic = supports_policy(command, 10)
            if dynamic:
                check("allow_adverse_add" not in p and "max_added_qty" not in p, "INVALID_ADD_PLAN")
            return cls(
                command.get("plan_id", command["command_id"]),
                side,
                stop,
                ZERO,
                True if dynamic else p["allow_adverse_add"],
                None if dynamic else decimal(p["max_added_qty"]),
                equity,
                risk,
                ZERO,
                p.get("take_profit"),
                protection_version=1,
                initial_stop=stop,
                leverage=leverage,
                ladder=[dict(t) for t in p.get("take_profits", [])] or None,
            )
        check("stop_mark_px" not in p and "risk_usd" not in p, "LEGACY_PROTECTION")
        # Until the first fill this is a risk projection, never a trigger
        # supplied by a decision. Include every possible first opening leg.
        prices = [
            quantize_perp_price(leg["limit_px"], config.sz_decimals, is_buy=side > 0)
            for leg in command.get("legs", [command])
        ]
        stop = (min(prices) if side > 0 else max(prices)) - side * config.stop_distance_usd
        check(stop > 0, "INVALID_STOP_DISTANCE")
        return cls(
            command.get("plan_id", command["command_id"]),
            side,
            stop,
            config.stop_distance_usd,
            p["allow_adverse_add"],
            decimal(p["max_added_qty"]),
            equity,
            target,
            buffer,
            p.get("take_profit"),
        )

    def triggered(self, mark):
        return self.side * (mark - self.stop) <= 0

    def counts_as_add(self, order):
        if order.action == "ADD":
            return order.intent_id != self.primary_intent
        return bool(
            order.action == "OPEN" and self.primary_intent and order.intent_id != self.primary_intent
        )


ENTRY_WAIT_MS = 30_000


@dataclass
class Order:
    order_id: str
    intent_id: str
    command_id: str
    decision_id: str
    plan_id: str
    action: str
    side: int
    qty: Decimal
    limit_px: Decimal
    execution: str
    valid_until_ms: int
    created_ms: int
    ttl: int = 0
    fallback_px: Decimal | None = None
    fallback_until: int = 0
    parent: str = ""
    origin: str = "AI"
    status: str = "PENDING"
    filled: Decimal = ZERO
    canceled: Decimal = ZERO
    accepted_ms: int = 0
    accepted_seq: int = 0
    reason: str = ""
    reference_px: Decimal = ZERO
    entry_px: Decimal = ZERO
    usage: str = ""
    batch_id: str = ""
    config_version: int = 1
    add_kind: str = ""
    opening: bool = False
    entry_risk: Decimal = ZERO
    entry_stop: Decimal = ZERO
    # At most the requested trim, less any other exits before IOC arrival.
    reduce_floor: Decimal | None = None
    # Bound by the server on new protected OPEN commands only. Historical
    # journals must never gain an automatic taker order during replay.
    complete_entry: bool = False
    # A local conditional OPEN has no exchange arrival until the last print
    # in the authorized price sequence. Keep its original terms for audit.
    trigger: dict | None = None
    trigger_step: int = 0
    triggered_ms: int | None = None
    # Retain the iteration's authorization even after a cancelled or closed entry.
    leverage: int | None = None

    # The original config_version remains immutable evidence for review.
    venue_revision: int | None = None
    # A resting reduce-only exit may shrink after another order closes some
    # inventory. Its initial submitted quantity is still evidence for review.
    original_target_qty: Decimal | None = None

    @property
    def execution_revision(self):
        return self.venue_revision if self.venue_revision is not None else self.config_version

    @property
    def awaiting_trigger(self):
        return self.trigger is not None and self.status == "PENDING" and self.triggered_ms is None

    @property
    def enough(self):
        return self.filled * 10 >= self.qty * 9

    def primary_entry(self, plan):
        return bool(
            self.complete_entry and plan and self.plan_id == plan.plan_id
            and self.intent_id == plan.primary_intent
        )

    @property
    def reduce_only(self):
        return self.action in ("REDUCE", "CLOSE")

    @property
    def can_rest(self):
        return self.execution in ("ALO", "GTC")

    @property
    def position_bound(self):
        # Only a resting exit may omit its timer. IOC also stores zero TTL.
        return self.reduce_only and self.can_rest and self.ttl == 0

    @property
    def remaining(self):
        return self.qty - self.filled - self.canceled

    @property
    def active(self):
        return self.status not in ("FILLED", "CANCELED", "REJECTED")

    def fill(self, qty):
        check(self.active and 0 < qty <= self.remaining, "INVALID_FILL")
        self.filled += qty
        if not self.remaining:
            self.status = "FILLED"
        elif self.status != "CANCEL_PENDING":
            self.status = "PARTIAL"

    def cancel(self, reason):
        if self.active:
            self.canceled += self.remaining
            self.reason = reason
            self.status = "CANCELED"

    def routes(self, cfg):
        # A GTC remainder joins the maker queue only after crossing the book.
        # Reserve the more expensive path on arrival, never both fees.
        rate = cfg.maker_rate if self.can_rest else cfg.taker_rate
        if self.execution == "GTC" and self.status == "PENDING":
            rate = max(rate, cfg.taker_rate)
        yield self.limit_px, rate
        if self.fallback_px is not None:
            yield self.fallback_px, cfg.taker_rate


def stop_price(raw, cfg):
    stop = positive(raw, "MISSING_STOP")
    check(quantize_perp_price(stop, cfg.sz_decimals, is_buy=True) == stop, "STOP_PRECISION")
    return stop


def build_orders(command, cfg, plan, now):
    result = []
    action, cid = command["action"], command["command_id"]
    check(not command.get("complete_entry") or (cfg.strategy and action == "OPEN"), "INVALID_ENTRY_POLICY")
    side = plan.side if action in ("OPEN", "ADD") else -plan.side
    for leg in command.get("legs", [command]):
        check(leg["execution"] != "GTC" or cfg.strategy, "INVALID_EXECUTION")
        if leg["execution"] != "IOC" and "rest_ttl_ms" not in leg:
            # In particular, a MANAGE.replace cannot turn an add into a
            # permanent order. Its side is only known after ID resolution.
            check(cfg.strategy and action in ("REDUCE", "CLOSE"), "MISSING_FIELD:rest_ttl_ms")
        tid = leg.get("intent_id", cid)
        order_id = cid + "/" + tid if "legs" in command else cid
        qty = quantize_size(leg["qty"], cfg.sz_decimals)
        px = quantize_perp_price(leg["limit_px"], cfg.sz_decimals, is_buy=side > 0)
        order = Order(
            order_id,
            tid,
            cid,
            command["decision_id"],
            plan.plan_id,
            action,
            side,
            qty,
            px,
            leg["execution"],
            command["valid_until_ms"],
            now,
            ttl=leg.get("rest_ttl_ms", 0),
            batch_id=command.get("batch_id", cid),
            complete_entry=command.get("complete_entry", False),
        )
        expiry = leg.get("on_expiry", {})
        if expiry.get("action") == "IOC_REMAINDER":
            order.fallback_px = quantize_perp_price(expiry["limit_px"], cfg.sz_decimals, is_buy=side > 0)
            order.fallback_until = expiry["until_ms"]
            check(order.fallback_until > now + cfg.order_latency_ms + order.ttl, "INVALID_AUTH_WINDOW")
        if not order.reduce_only:
            if cfg.strategy and action == "OPEN":
                order.opening = True
                order.leverage = plan.leverage
                order.entry_risk, order.entry_stop = plan.target, plan.stop
            for price, _ in order.routes(cfg):
                check(qty * price >= cfg.min_notional, "MIN_NOTIONAL")
                check(not plan.triggered(price), "INVALID_STOP")
                if plan.tp:
                    check(side * (positive(plan.tp["limit_px"]) - price) > 0, "INVALID_TAKE_PROFIT")
        result.append(order)
    return result
