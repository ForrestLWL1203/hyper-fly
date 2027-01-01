"""One reservation per decision, market edges and committed order observations."""

from copy import deepcopy
from dataclasses import asdict, dataclass, field
from decimal import localcontext

from fly.conditional import in_transit_until
from fly.market.model import canonical, digest
from fly.market.reviews import MARKET_SHOCKS, PRICE_METRICS, WATCH_CHECKS, idle_price, priority
from fly.model import check, identifier, integer, keys
from fly.precision import CONTEXT, decimal, positive
from fly.replay import load_json
from .orders import OrderWatch, working_target
from .preview import chase_preview

MINUTE = 60_000
_DEFAULT = object()
_IOC_RESULTS = ("EXIT_INCOMPLETE", "ENTRY_MISSED")
# First feedback is immediate. Only repeated misses in the same round back
# off. There is less urgency when the account is flat and no entry filled.
_EXIT_GAPS = (5_000, 30_000, 3 * MINUTE)
_ENTRY_GAPS = (30_000, 3 * MINUTE, 3 * MINUTE)
_TARGET_ACK_MS = 1_000
_TP_NEAR_BPS = 5


def target_reminder(state, item):
    """Filter by the requested level, even if a print jumps over the target."""
    qty = state.account.qty
    if (not qty or not state.config.strategy or item.get("metric") not in PRICE_METRICS
            or item.get("operator") != (">=" if qty > 0 else "<=")
            or item.get("path") or item.get("check")):
        return False
    level = item.get("threshold", item.get("value"))
    if level is None:
        return False
    with localcontext(CONTEXT):
        px = decimal(level)
        return any(
            abs(px - order.limit_px) * 10_000 <= order.limit_px * _TP_NEAR_BPS
            for order in state.live() if working_target(state, order)
        )


def idle_account(state):
    """An unfilled entry and even a pending cancellation still need fast management."""
    return bool(
        state.config.strategy and state.mode == "RUNNING" and not state.account.qty
        and not state.plan and not state.receipts and not state.live()
    )


def _await_targets(state, notice):
    """Only an ordinary first-entry review may wait for its attached TP receipts."""
    plan = state.plan
    if (notice["reason"] not in ("ENTRY_RESULT", "ALO_FILLED")
            or not plan or plan.position_policy < 4 or plan.exit_reason
            or state.now >= notice["at_ms"] + _TARGET_ACK_MS):
        return False
    order = state.orders.get(notice["order_id"])
    return order and order.primary_entry(plan) and any(
        o.plan_id == plan.plan_id and o.origin in ("TP", "TP_LADDER")
        and o.status in ("PENDING", "CANCEL_PENDING") for o in state.live()
    )


@dataclass
class _IocWindow:
    plan: str | None
    last_ms: int
    level: int
    close: bool
    pending: list = field(default_factory=list)

    @property
    def due(self):
        gaps = _EXIT_GAPS if self.plan else _ENTRY_GAPS
        return self.last_ms + gaps[self.level]

    @classmethod
    def parse(cls, row, now):
        keys(row, "plan last_ms level close pending")
        if row["plan"] is not None:
            identifier(row["plan"])
        check(integer(row["last_ms"]) <= now and integer(row["level"]) < len(_EXIT_GAPS),
              "INVALID_IOC_WINDOW")
        check(type(row["close"]) is bool and isinstance(row["pending"], list), "INVALID_IOC_WINDOW")
        for item in row["pending"]:
            keys(item, "reason at_ms order_id action requested filled position causes")
            check(item["reason"] in _IOC_RESULTS and integer(item["at_ms"]) <= now,
                  "INVALID_IOC_WINDOW")
        return cls(**deepcopy(row))


@dataclass(frozen=True)
class WakePolicy:
    min_minutes: int = 3
    default_minutes: int = 5
    max_minutes: int = 15
    stall_ms: int = 30_000
    near_bps: str = "3"
    away_bps: str = "10"
    near_window_ms: int = 60_000
    jump_merge_ms: int = 5_000

    def __post_init__(self):
        for value in (self.min_minutes, self.default_minutes, self.max_minutes):
            integer(value, minimum=1)
        self.minutes(self.default_minutes)
        integer(self.stall_ms, minimum=1)
        integer(self.near_window_ms, minimum=1)
        integer(self.jump_merge_ms)
        check(isinstance(self.near_bps, str) and isinstance(self.away_bps, str), "INVALID_WAKE_BPS")
        check(positive(self.near_bps) < positive(self.away_bps), "INVALID_ORDER_WATCH_BANDS")

    def minutes(self, value):
        check(self.min_minutes <= integer(value) <= self.max_minutes, "INVALID_NEXT_MIN")
        return value

    @classmethod
    def parse(cls, options):
        keys(options, "", " ".join(cls.__annotations__))
        return cls(**options)


# Separate from the persisted active-account policy. Only WAIT on a verified
# idle account can use these longer timers, never an OPEN on the same snapshot.
IDLE_WAIT = WakePolicy(min_minutes=15, default_minutes=30, max_minutes=60)


_PRICE_STREAM = {"price": "trade", "mid": "book", "mark": "context"}


def _idle_status(hit, market, now, stale_ms, until):
    """Keep a crossed path only while its final price remains valid.

    No trading signal is inferred here. The only question is whether a
    fresh, executable snapshot can actually answer the registered check.
    """
    if market is None:
        return "expired"
    hl = market.venues["hl"]
    stream = _PRICE_STREAM[hit["metric"]]
    if stream in hl.gaps or hl.floor.get(stream, -1) > hit["recv_ms"]:
        return "expired"
    if stream == "trade" and (not hl.flow_connected(now) or hl.flow.started > hit["recv_ms"]):
        return "expired"
    value = hl.metric(hit["metric"], now)
    if value is None:
        return "pending"
    level = decimal(hit["threshold"])
    if not (value >= level if hit["operator"] == ">=" else value <= level):
        return "expired"
    if now < until:
        return "pending"
    if not (hl.can_quote(now) and hl.fresh("mark", now)
            and all(0 <= now - hl.stamps[name].at <= stale_ms for name in ("book", "mark"))):
        return "pending"
    question = hit.get("check")
    if question == "flow" and not hl.flow_ready(now):
        return "pending"
    if question == "oi" and not hl.fresh("oi", now):
        return "pending"
    # A fresh unused book supplies depth. Historical paper scripts may also
    # contain simple price-only alerts with no additional question.
    return "ready"


class WakeScheduler:
    """Feed once per committed batch, after all fills/protection at the same time.

    The caller owns the decision loop. A request consumes its reservation.
    Only accepting another decision creates the next one. No model retries or
    trading actions are implied by a timer or a missed quote.
    """

    def __init__(self, policy=None):
        self.policy = p = policy or WakePolicy()
        self.orders = OrderWatch(p.stall_ms, p.near_bps, p.away_bps, p.near_window_ms)
        self._now = self._cursor = 0
        self._scheduled = None
        self.idle_wait = False
        self._price_review = False
        self._price_until = 0
        self._conditions = {}
        self._earliest = 0
        self._jump = None
        self._reference_only = False
        self._after_cancel = set()
        self._external_seen = set()
        self._ioc = None
        self._entry = None

    def to_dict(self):
        # Keep insertion order and both namespaces for transient watch hits.
        conditions = [[scope, hit] for (scope, _), hit in self._conditions.items()]
        return dict(
            version=1,
            policy=asdict(self.policy),
            orders=self.orders.to_dict(),
            now=self._now,
            cursor=self._cursor,
            scheduled=self._scheduled,
            **({"idle_wait": True} if self.idle_wait else {}),
            **({"price_review": True} if self._price_review else {}),
            **({"price_until": self._price_until} if self._price_until else {}),
            earliest=self._earliest,
            conditions=load_json(canonical(conditions)),
            jump=list(self._jump) if self._jump else None,
            reference_only=self._reference_only,
            after_cancel=sorted(self._after_cancel),
            external_seen=sorted(self._external_seen),
            **({"ioc": asdict(self._ioc)} if self._ioc else {}),
            **({"entry": self._entry.copy()} if self._entry else {}),
        )

    @classmethod
    def from_dict(cls, data, *, allowed_metrics=None):
        keys(
            data,
            "version policy orders now cursor scheduled earliest conditions jump after_cancel external_seen",
            # Accept and discard the retired strategy alert windows on restore.
            "reference_only ioc entry shock position_window idle_wait recent_levels price_review price_until target_due",
        )
        check(integer(data["version"]) == 1, "INVALID_WAKE_VERSION")
        result = cls(WakePolicy.parse(data["policy"]))
        orders = OrderWatch.from_dict(data["orders"])
        check(result.orders.to_dict()["config"] == data["orders"]["config"], "WAKE_POLICY_MISMATCH")
        result.orders = orders
        result._now = integer(data["now"])
        if orders.reduction_due_ms is not None:
            integer(orders.reduction_due_ms, minimum=result._now + 1)
        if "ioc" in data:
            result._ioc = _IocWindow.parse(data["ioc"], result._now)
        if "entry" in data:
            row = data["entry"]
            check(isinstance(row, dict), "INVALID_ENTRY_WAKE")
            fields = "reason at_ms order_id filled"
            if row.get("reason") == "ENTRY_RESULT":
                keys(row, fields + " requested taker")
            else:
                keys(row, fields + " intent_id plan_id origin action side limit_px remaining")
                check(row["reason"] == "ALO_FILLED", "INVALID_ENTRY_WAKE")
            check(integer(row["at_ms"]) <= result._now < row["at_ms"] + _TARGET_ACK_MS
                  and isinstance(row["order_id"], str) and row["order_id"], "INVALID_ENTRY_WAKE")
            result._entry = row.copy()
        result._cursor = integer(data["cursor"])
        result._earliest = integer(data["earliest"])
        if data["scheduled"] is not None:
            result._scheduled = integer(data["scheduled"], minimum=result._now + 1)
        result.idle_wait = data.get("idle_wait", False)
        check(type(result.idle_wait) is bool and (not result.idle_wait or result._scheduled),
              "INVALID_WAKE_STATE")
        result._price_review = data.get("price_review", False)
        result._price_until = integer(data.get("price_until", 0))
        check(type(result._price_review) is bool and not (result._price_review and result.idle_wait)
              and result._price_until <= result._now + IDLE_WAIT.min_minutes * MINUTE,
              "INVALID_WAKE_STATE")
        # Older checkpoints keyed the short debounce by exact price. Migrate
        # an armed WAIT from the original response time, not the restart time.
        for venue, metric, op, value, at in data.get("recent_levels", []):
            check(venue in ("hl", "binance") and metric in PRICE_METRICS and op in (">=", "<=")
                  and integer(at) <= result._now, "INVALID_WAKE_CONDITION")
            decimal(value)
            if venue != "hl":
                continue
            if result.idle_wait:
                origin = result._earliest - result.policy.min_minutes * MINUTE
                result._price_until = max(result._price_until, origin + IDLE_WAIT.min_minutes * MINUTE)
            elif result._scheduled is None:
                result._price_review = True
        jump = data["jump"]
        if jump is not None:
            check(isinstance(jump, list) and len(jump) == 2 and type(jump[0]) is bool, "INVALID_JUMP")
            check(integer(jump[1]) <= result._now, "INVALID_JUMP")
            result._jump = tuple(jump)
        result._reference_only = data.get("reference_only", False)
        check(
            type(result._reference_only) is bool and (not result._reference_only or jump is not None),
            "INVALID_JUMP",
        )
        for key in ("conditions", "after_cancel", "external_seen"):
            check(isinstance(data[key], list), "INVALID_WAKE_STATE")
        for row in data["conditions"]:
            check(isinstance(row, list) and len(row) == 2, "INVALID_WAKE_CONDITION")
            scope, hit = row
            if scope != "decision":
                integer(scope)
            check(isinstance(hit, dict) and hit.get("reason") == "watch", "INVALID_WAKE_CONDITION")
            identifier(hit.get("watch_id"))
            key = (scope, hit["watch_id"])
            check(key not in result._conditions, "INVALID_WAKE_CONDITION")
            result._conditions[key] = deepcopy(hit)
        for value in data["after_cancel"]:
            check(isinstance(value, str) and value, "INVALID_ORDER")
            result._after_cancel.add(value)
        for value in data["external_seen"]:
            check(isinstance(value, str) and len(value) == 64, "INVALID_EXTERNAL_DIGEST")
            result._external_seen.add(value)
        if allowed_metrics is not None:
            # Historical jump/quiet windows must never carry into a managed account.
            result._jump, result._reference_only = None, False
            # A pre-upgrade crossing may already be queued until the next slot.
            result._conditions = {
                key: hit for key, hit in result._conditions.items()
                if hit.get("metric") in allowed_metrics
            }
        if result.idle_wait:
            result._conditions = {
                key: hit for key, hit in result._conditions.items()
                if key[0] == "decision" and hit.get("metric") and idle_price(hit)
            }
            for hit in result._conditions.values():
                check(hit.get("operator") in ("<=", ">=")
                      and integer(hit.get("recv_ms")) <= result._now
                      and ("check" not in hit or (isinstance(hit["check"], str)
                                                 and hit["check"] in WATCH_CHECKS)),
                      "INVALID_WAKE_CONDITION")
                positive(hit.get("threshold"))
        if "target_due" in data:
            # The former TP grace timer only held target reminders. Retire
            # those hits without touching the ordinary review reservation.
            result._conditions.clear()
        return result

    def _advance(self, now):
        if now != self._now:
            self._external_seen.clear()
            self._now = now

    @property
    def fill_review_pending(self):
        return self._entry is not None or self.orders.reduction_due_ms is not None

    @property
    def next_review_ms(self):
        # A local price recheck can be discarded. Only the actual reservation
        # can replace an upcoming calendar reminder while flat.
        return self._scheduled if self.idle_wait else self.next_due_ms

    @property
    def next_due_ms(self):
        times = [self._scheduled, self.orders.next_due_ms]
        if self._entry:
            times.append(self._entry["at_ms"] + _TARGET_ACK_MS)
        if self._ioc and self._ioc.pending:
            times.append(self._ioc.due)
        # After cooldown, only new market observations can qualify a missing
        # piece of evidence. Never queue the elapsed deadline as another timer.
        if self._conditions and (not self.idle_wait or self._price_until > self._now):
            times.append(self._price_until if self.idle_wait else self._earliest)
        return min((t for t in times if t is not None), default=None)

    def idle_watch_changed(self, market, now, stale_ms):
        """Flat live actors can skip journaling an unchanged waiting condition."""
        return self.idle_wait and any(
            _idle_status(hit, market, now, stale_ms, self._price_until) != "pending"
            for hit in self._conditions.values()
        )

    def arm(self, now, *, next_min=_DEFAULT, after_cancel=None, idle_wait=False):
        """Called only after a valid response. Supersedes earlier review conditions."""
        check(integer(now) >= self._now, "WAKE_CLOCK_REVERSED")
        timer = IDLE_WAIT if idle_wait else self.policy
        minutes = timer.default_minutes if next_min is _DEFAULT else timer.minutes(next_min)
        if after_cancel is not None:
            check(isinstance(after_cancel, str) and after_cancel, "INVALID_ORDER")
        self._scheduled = integer(now + minutes * MINUTE)
        self.idle_wait = idle_wait
        self._reference_only = False
        self._advance(now)
        self._earliest = now + self.policy.min_minutes * MINUTE
        # Start at the accepted reply, not the original crossing. Changing
        # side, price or metric cannot create another fast slot. An unrelated
        # calendar review must neither reset nor prolong the active cooldown.
        if idle_wait and self._price_review:
            self._price_until = now + IDLE_WAIT.min_minutes * MINUTE
        elif not idle_wait or self._price_until <= now:
            self._price_until = 0
        self._price_review = False
        # The reply supersedes only model watches. An independent stream may
        # have crossed its threshold while that reply was in flight.
        self._conditions = {k: v for k, v in self._conditions.items() if k[0] != "decision"}
        if after_cancel is not None:
            self._after_cancel.add(after_cancel)

    def disarm(self):
        """Retire the model reservation without touching protection or order timers."""
        self._scheduled = None
        self.idle_wait = False
        self._conditions.clear()
        self._price_review = False
        self._price_until = 0

    def _confirmed(self, state):
        # This opt-in review survives later reservations. An in-flight fill
        # can still change the canceled quantity or completely fill the order.
        for oid in sorted(self._after_cancel):
            order = state.orders[oid]
            if order.active or oid in state.receipts:
                continue
            self._after_cancel.remove(oid)
            if order.can_rest and order.status == "CANCELED" and order.reason == "USER":
                yield dict(
                    reason="ALO_CANCELED",
                    at_ms=state.now,
                    order_id=oid,
                    plan_id=order.plan_id,
                    filled=format(order.filled, "f"),
                    canceled=format(order.canceled, "f"),
                )

    def _feedback(self, state, incoming, *, waking):
        """Merge repeated misses into the next wake without delaying other events."""
        now = state.now
        prior = self._ioc
        if not (state.mode == "RUNNING" or state.manage_paused) or (state.plan and state.plan.exit_reason):
            self._ioc = None
            return []
        owner = state.plan.plan_id if state.account.qty else None
        if prior and prior.plan != owner:
            self._ioc = prior = None
        if not incoming and not (prior and prior.pending):
            return []
        # Show only the latest batch here. All fills and cancellations since
        # the last acknowledged prompt remain visible in the ledger delta.
        feedback = incoming or prior.pending
        close = any(item["action"] == "CLOSE" for item in feedback)
        if prior and not waking and now < prior.due and not (close and not prior.close):
            prior.pending = feedback
            return []
        level = 0
        if prior and now - prior.last_ms <= _EXIT_GAPS[-1]:
            level = min(prior.level + 1, len(_EXIT_GAPS) - 1)
            close = close or prior.close
        self._ioc = _IocWindow(owner, now, level, close)
        return feedback

    def observe(self, state, records, hits=(), *, conditions=(), external=(), market=None):
        """Group urgent market edges and order events into one review request."""
        now = state.now
        check(integer(now) >= self._now, "WAKE_CLOCK_REVERSED")
        incoming = {}
        for item in external:
            check(
                isinstance(item, dict) and isinstance(item.get("reason"), str) and item["reason"],
                "INVALID_EXTERNAL_WAKE",
            )
            for field in ("at_ms", "recv_ms"):
                if field in item:
                    check(integer(item[field]) <= now, "FUTURE_OBSERVATION")
            if state.config.strategy and (item["reason"] in MARKET_SHOCKS or item["reason"] == "POSITION_RISK"):
                continue
            incoming.setdefault(digest(item), item)
        self._advance(now)
        notices = self.orders.observe(state, records)
        missed = [item for item in notices if item["reason"] in _IOC_RESULTS]
        events = [item for item in notices if item["reason"] not in _IOC_RESULTS]
        if self._entry:
            notice, self._entry = self._entry, None
            order = state.orders.get(notice["order_id"])
            if order and order.primary_entry(state.plan) and not state.plan.exit_reason:
                events.insert(0, notice)
        for item in events:
            if item["reason"] in ("ALO_STALLED", "ALO_NEAR_MISS"):
                item["ioc_preview"] = chase_preview(state, item["order_id"])
        # Receipts advance the account version. Keep the original timestamp
        # so additional observations cannot slide the bounded wait forward.
        if len(events) == 1 and _await_targets(state, events[0]):
            self._entry = events.pop()
        events.extend(self._confirmed(state))
        if any(row["kind"] == "PLAN_ABORTED" and row["time_ms"] == now for row in records):
            events.append(dict(reason="PLAN_ABORTED", at_ms=now))

        # A new decision can match a still-fresh quote at an unchanged
        # market cursor. These edges are scoped to this decision.
        for hit in conditions:
            if priority([hit], state=state) == "condition":
                self._conditions.setdefault(("decision", hit["watch_id"]), hit)
        cursor = self._cursor
        for hit in hits:
            if hit["seq"] <= self._cursor:
                continue
            cursor = max(cursor, hit["seq"])
            level = priority([hit], state=state)
            if level == "condition":
                # Preserve a transient crossing until dispatch, even if price returns.
                self._conditions.setdefault((hit["watch_seq"], hit["watch_id"]), hit)
            elif level == "urgent":
                side = decimal(hit["observed"]) > 0
                reference = hit["reason"] == "binance_shock"
                if self._jump is not None:
                    direction, at = self._jump
                    # Never mask the first actual execution-venue jump while a
                    # decision based on the earlier Binance warning is pending.
                    needs_update = self._reference_only and not reference
                    if (
                        direction == side
                        and at < now < at + self.policy.jump_merge_ms
                        and not needs_update
                    ):
                        continue
                    if direction == side and at == now:
                        reference = reference and self._reference_only
                self._jump = side, now
                self._reference_only = reference
                events.append(hit)
        self._cursor = cursor
        if (state.config.strategy and state.plan and state.plan.exit_reason == "FLAT"
                and not state.account.qty and state.fills
                and state.orders[state.fills[-1]["order_id"]].can_rest):
            # Only cancellation receipts remain. A timer or a pending price
            # hit for this position must not race the settled fill report.
            self.disarm()
        elif self._conditions and state.config.strategy and not self.idle_wait:
            # Include previously queued hits and watches armed before the
            # target became active. Never transfer a closing watch to flat.
            if not state.account.qty and any(r["kind"] == "ROUND_CLOSED" for r in records):
                self._conditions.clear()
            elif state.account.qty and (conditions or hits or events or now >= self._earliest):
                self._conditions = {
                    key: hit for key, hit in self._conditions.items()
                    if not target_reminder(state, hit)
                }
        if any(item["reason"] == "STOP_RESULT" for item in events):
            # A hit for the former position is not an entry candidate. The
            # new flat review still merges independent events on this cut.
            self._conditions.clear()
        for identity, item in incoming.items():
            if identity not in self._external_seen:
                self._external_seen.add(identity)
                if item not in events:
                    events.append(deepcopy(item))

        due = self._scheduled is not None and now >= self._scheduled
        if due and not events:
            # A timer can coincide with the last price print. Do not ask the
            # model for a flat decision in the middle of the one-shot IOC.
            arrival = in_transit_until(state)
            if arrival is not None and arrival > now:
                self._scheduled = arrival
                due = False
            elif state.plan and state.plan.position_policy >= 9 and not state.account.qty:
                # An armed OPEN already has its authorization. Never spend a
                # routine review asking for it again. Expiry, fills, safety
                # actions and independent events still run on their own clocks.
                armed = next((o for o in state.live() if o.awaiting_trigger), None)
                if armed and armed.valid_until_ms > now:
                    self._scheduled = armed.valid_until_ms
                    due = False
        idle = self.idle_wait and idle_account(state)
        ready = []
        if self.idle_wait:
            for key, hit in list(self._conditions.items()):
                if not idle or key[0] != "decision" or not idle_price(hit):
                    del self._conditions[key]
                    continue
                status = _idle_status(hit, market, now, state.config.stale_ms, self._price_until)
                if status == "expired":
                    del self._conditions[key]
                elif status == "ready":
                    ready.append(hit)
        elif now >= self._earliest:
            ready.extend(self._conditions.values())
        condition_due = bool(ready)
        waking = bool(events or due or condition_due)
        if missed or self._ioc:
            cut = self.orders.reduction_due_ms
            events.extend(self._feedback(state, missed, waking=waking or (cut is not None and now >= cut)))
        reduction = self.orders.take_reduction(state, waking=waking or bool(events))
        if reduction:
            events.append(reduction)
        if self._entry and (events or due or condition_due):
            events.insert(0, self._entry)
            self._entry = None
        urgent = bool(events)
        if not (urgent or due or condition_due):
            return None
        # Scheduled, calendar and order reviews are never postponed for a
        # missing condition. Do not label a skipped check as reviewed.
        events.extend(ready if idle else self._conditions.values())
        if idle and condition_due:
            self._price_review = True
        # A timer or the other side can fire while one path awaits evidence.
        # Keep only its id, never treat that path as part of this review.
        pending = [hit["watch_id"] for hit in self._conditions.values()
                   if hit not in ready] if idle else []
        self._conditions.clear()
        if due:
            events.append(dict(reason="SCHEDULED", at_ms=self._scheduled))
        self._scheduled = None
        self.idle_wait = False
        self._earliest = now + self.policy.min_minutes * MINUTE
        return dict(
            at_ms=now,
            urgent=urgent,
            reasons=list(dict.fromkeys(event["reason"] for event in events)),
            observations=events,
            **({"pending_watch": pending} if pending else {}),
            account_version=state.version,
            config_version=state.config_version,
        )
