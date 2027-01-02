"""Receipt-driven scheduler for admitted plans. Never creates a trading command."""

from dataclasses import asdict, dataclass, field
from decimal import localcontext

from fly.market.candles import HOUR, MINUTE, WINDOW_MS
from fly.market.model import canonical
from fly.precision import CONTEXT, decimal
from .flat import FlatCadence, HALF, regular
from .scheduler import idle_account


def _bar(market, tf, now):
    from fly.decision.plan_evidence import _closed

    snapshot = market.snapshot(now)
    windows = snapshot["venues"]["hl"].get("candles", {}).get("windows", {})
    prices = _closed(windows, tf, now)
    if prices:
        return dict(tf=tf, end=(now // WINDOW_MS[tf]) * WINDOW_MS[tf], px=str(prices[-1]))


def _receipt(state, plan, row, item):
    p = plan.mandate["proposal"]
    totals = {1: [decimal("0"), decimal("0")], -1: [decimal("0"), decimal("0")]}
    with localcontext(CONTEXT):
        for fill in state.fills:
            if fill["plan_id"] == plan.plan_id:
                part = totals[fill["side"] * plan.side]
                part[0] += fill["qty"]
                part[1] += fill["qty"] * fill["px"]
        reason = row["reason"]
        if reason == "FLAT":
            last = next((f for f in reversed(state.fills) if f["plan_id"] == plan.plan_id), None)
            order = state.orders.get(last["order_id"]) if last else None
            reason = "TAKE_PROFIT" if order and order.origin in ("TP", "TP_LADDER") else "REDUCTION"
        result = dict(direction=p["direction"], plan_id=plan.plan_id, opened_ms=row["opened_ms"],
                      closed_ms=row["closed_ms"],
                      reason=reason, net=str(row["net"]),
                      fees=str(item.fees), funding=str(item.funding), uncertain=row["uncertain"],
                      method=p["method"], basis=p["basis_tf"], anchor=p["anchor"],
                      horizon_min=p["horizon_min"], stop=p["stop_mark_px"],
                      targets=[leg["limit_px"] for leg in p["targets"]])
        for name, (qty, gross) in zip(("entry", "exit"), totals.values()):
            result[name] = dict(qty=str(qty), avg=str(gross / qty) if qty else None)
        return result


def _event(reason, at, detail=""):
    return dict(reason=reason, at_ms=at, detail=detail)


def _miss_receipt(before, state, row, records, reason):
    """Report a single expired authority on the next scan without scheduling a retry."""
    mandate = before.plan.mandate if before and before.plan else None
    if not mandate or mandate["proposal"]["id"] != row["decision_id"]:
        return reason
    p = mandate["proposal"]
    order = state.orders.get(mandate.get("delivery_id", "p1." + p["id"]))
    if not order or order.decision_id != p["id"]:
        return reason
    receipt = dict(reason=reason, ended_ms=row["time_ms"], created_ms=order.created_ms,
                   **{k: p[k] for k in ("method", "direction", "limit_px", "execution", "stop_mark_px")})
    if order.trigger:
        receipt.update(trigger=order.trigger, trigger_step=order.trigger_step,
                       triggered=order.triggered_ms is not None)
    gaps = sorted({e["stream"] for e in records if e["kind"] == "GAP"})
    if gaps:
        receipt["gap_streams"] = gaps
    return canonical(receipt)


@dataclass
class PlanClock:
    """Only bounded event identities and outstanding receipts survive a restart.

    A request consumes its reasons in the same transaction as the request log.
    Merely inspecting a wake or waiting for quotes/the worker does not consume it.
    """
    scan: int = 0
    early: dict | None = None
    early_used: bool = False
    held: str | None = None
    entry: int | None = None
    hourly: int | None = None
    horizon: int | None = None
    freeze_at: int | None = None
    horizon_used: bool = False
    continuation_end: int = 0
    event_used: bool = False
    boundary_used: bool = False
    calendar: list = field(default_factory=list)
    questions: dict = field(default_factory=dict)
    close: dict | None = None
    carry: dict | None = None
    last_miss: str = ""
    next_due_ms: int | None = None
    counts: dict = field(default_factory=dict)
    baseline: str | None = None
    wave_mode: str = "OFF"
    cadence: FlatCadence = field(default_factory=FlatCadence)

    def __post_init__(self):
        if isinstance(self.cadence, dict):
            self.cadence = FlatCadence(**self.cadence)

    def settled(self, snapshot, intent, now, log):
        self.cadence.settled(snapshot, intent, now)
        if self.cadence.quiet == 2:
            self.scan = regular(self.cadence.last, quiet=True)
            self.note(log, "STABLE_NO_SETUP", next_ms=self.scan)

    def checkpoint(self):
        saved = asdict(self)
        if self.baseline is None:
            del saved["baseline"]
        if self.wave_mode == "OFF":
            del saved["wave_mode"]
        return saved

    def note(self, log, code, **facts):
        self.counts[code] = self.counts.get(code, 0) + 1
        log.setdefault("checks", []).append(dict(code=code, **facts))

    def _flat(self):
        self.held = self.entry = self.hourly = self.horizon = self.freeze_at = None
        self.horizon_used = self.event_used = self.boundary_used = False
        self.continuation_end = 0
        self.questions.clear()

    def observe(self, before, state, records, rounds, external, market, log):
        now, plan = state.now, state.plan
        self.next_due_ms = None
        missed = None
        if self.scan and self.cadence.last is None:
            # A pre-grid checkpoint used a one-hour rolling deadline.
            self.cadence.last = min(now, max(0, self.scan - HOUR))
            if self.scan > now:
                slot = max(regular(self.cadence.last), (now + HALF - 1) // HALF * HALF)
                self.scan = min(self.scan, slot)
        if before and before.mode == "STOPPED" and state.mode == "RUNNING":
            # An explicit new start permits planning. Process recovery does not.
            self.scan = 0
            self.early = None
            self.cadence = FlatCadence()
            self.carry, self.close = self.close or self.carry, None
            self.calendar.clear()
        for row in records:
            kind = row["kind"]
            if kind == "ROUND_CLOSED" and before and before.plan and before.plan.mandate:
                self.close = _receipt(state, before.plan, row, rounds[row["plan_id"]])
                if self.questions or self.entry:
                    self.note(log, "CLOSED_BEFORE_MANAGEMENT")
                self._flat()
                self.calendar.clear()
            elif kind == "MANDATE_ENDED" and not row["filled"]:
                reason = row.get("entry_reason") or row["reason"]
                missed = reason
                self.last_miss = _miss_receipt(before, state, row, records, reason)
                self.note(log, "NO_FILL", reason=reason)
            elif kind == "MANDATE_BOUNDARY" and row["reason"] in ("MARK", "CLOSE"):
                if not self.boundary_used:
                    self.questions["BOUNDARY"] = _event("PLAN_BOUNDARY", now, canonical(row))
            elif kind == "FILL" and plan and plan.started_ms is not None and self.held == plan.plan_id:
                self.note(log, "PLANNED_FILL", order_id=row["order_id"])
        for event in external:
            if event["reason"].startswith("CALENDAR_"):
                # The calendar reader groups overlapping events. Keep the
                # latest notice until the corresponding request can run.
                self.calendar = [event]
        if self.calendar and self.calendar[0].get("scheduled_ms", now + 1) <= now:
            self.calendar.clear()
            self.note(log, "CALENDAR_ELAPSED")
        if plan and plan.mandate and state.account.qty and not plan.exit_reason:
            if self.held != plan.plan_id:
                self.held = plan.plan_id
                self.entry = plan.started_ms + 1000
                self.hourly = plan.started_ms + HOUR
            self._held(state, market, log)
        elif not plan:
            self._flat()
        idle = idle_account(state)
        if state.frozen or not idle:
            self.cadence.probe = None
        if state.mode != "RUNNING" or state.frozen:
            return
        if plan:
            if not state.account.qty and self.scan:
                # Keep the *original* deadline owed through both trigger wait
                # and cancellation latency. No extra requests while authorized.
                if self.scan > now:
                    self.next_due_ms = self.scan
                else:
                    self.next_due_ms = min((o.valid_until_ms for o in state.live()
                                            if o.awaiting_trigger and o.valid_until_ms > now), default=None)
            if plan.exit_reason or not state.account.qty or not plan.mandate:
                return
            # Await actual increase cancellation before asking about a breached boundary.
            if self.questions.get("BOUNDARY") and any(not o.reduce_only for o in state.live()):
                return
            if state.receipts:
                return
            reasons = [k for k in ("BOUNDARY", "HORIZON", "MANUAL", "ENTRY", "HOURLY")
                       if k in self.questions]
            if not reasons and not self.calendar:
                return
            return self.request(state, "HOLD", [self.questions[k] for k in reasons],
                                 reasons[0] if reasons else "CALENDAR")
        if not idle:
            return
        if self.close:
            manual = self.close["reason"] in ("MANUAL", "STYLE_SWITCH")
            detail = "上回合已全平 " + canonical(self.close)
            if not manual:
                detail += " 同向立即再入场需引用上次首成后新收盘的结构依据或预授权新触发条件，计入重开双边费用。"
            return dict(self.request(state, "CLOSE", [_event("PLAN_CLOSE", now, detail)],
                                     "MANUAL" if manual else None), previous_close=self.close)
        if missed in ("USER", "MANUAL_CANCEL", "MANUAL") and self.scan <= now:
            self.scan = regular(now)
        elif missed and now < self.scan:
            self.cadence.missed(missed, market, now)
        if self.cadence.probe and now >= self.cadence.probe:
            was_quiet = self.cadence.quiet == 2
            self.cadence.inspect(market.snapshot(now), now)
            if was_quiet and not self.cadence.quiet:
                # Losing the evidence for a quiet hour restores the half-hour grid.
                self.scan = min(self.scan, (now + HALF - 1) // HALF * HALF)
                self.note(log, "QUIET_ENDED")
        events = []
        if not self.scan or now >= self.scan:
            events.append(_event("SCHEDULED" if self.scan else "STARTUP", now))
        if self.early and now >= self.early["end"]:
            bar = _bar(market, self.early["tf"], now)
            if bar and bar["end"] == self.early["end"]:
                events.append(_event("PLAN_EVIDENCE", now, canonical(bar)))
            else:
                self.note(log, "EVIDENCE_UNAVAILABLE", **self.early)
                self.early = None
        extra = self.cadence.extra(self.scan)
        if self.cadence.pending and (events or self.calendar or (extra and now >= extra)):
            events.append(self.cadence.pending)
        if events or self.calendar:
            return self.request(state, "PLAN", events)
        self.next_due_ms = min(t for t in (self.scan, extra, self.early and self.early["end"]) if t)

    def _held(self, state, market, log):
        now, m = state.now, state.plan.mandate
        if self.entry is not None and now >= self.entry:
            self.questions["ENTRY"] = _event("PLAN_ENTRY", self.entry)
            self.entry = None
        if m.get("horizon_due") and not self.horizon_used:
            self.questions.setdefault("HORIZON", _event("PLAN_HORIZON", now))
        if self.horizon is not None and now >= self.horizon:
            # A follow-up is only useful if a new admissible bar can support it.
            p = m["proposal"]
            if state.plan.validity == "valid" and any(
                    (bar := _bar(market, p[key], now)) and bar["end"] > self.continuation_end
                    for key in ("basis_tf", "structure_tf")):
                self.questions["HORIZON"] = _event("PLAN_HORIZON", now)
            else:
                self.note(log, "NO_CONTINUATION_EVIDENCE", previous_end=self.continuation_end)
                if state.plan.validity == "valid":
                    self.freeze_at = now + 1
            self.horizon = None
        if self.hourly is not None and now >= self.hourly:
            self.hourly += ((now - self.hourly) // HOUR + 1) * HOUR
            p = m["proposal"]
            tf = p["basis_tf"]
            current = _bar(market, tf, now)
            initial = m["references"][tf + ".close"]
            event = p.get("management_event")
            if not current or current["end"] <= max(initial["closed_ms"], state.plan.started_ms):
                self.note(log, "NO_NEW_BAR", tf=tf)
            elif not event or self.event_used or state.plan.validity != "valid":
                self.note(log, "NO_OPEN_QUESTION", bar=current, baseline=initial["px"])
            else:
                level = m["references"][event["ref"]]["px"]
                hit = (decimal(current["px"]) >= decimal(level) if event["operator"] == ">="
                       else decimal(current["px"]) <= decimal(level))
                if hit:
                    detail = canonical(dict(event=event, baseline=level, bar=current))
                    self.questions.setdefault("HOURLY", _event("PLAN_HOURLY", now, detail))
                else:
                    self.note(log, "EVENT_NOT_MET", bar=current, baseline=level)
        if self.entry and (self.questions or self.calendar):
            self.questions["ENTRY"] = _event("PLAN_ENTRY", now)
            self.entry = None
        self.next_due_ms = min((v for v in (self.entry, self.hourly, self.horizon) if v), default=None)

    def request(self, state, purpose, events, management=None):
        events = events + self.calendar
        if purpose == "PLAN" and self.carry:
            events.append(_event("PLAN_CLOSE", self.carry["closed_ms"], "上次未确认结果 " + canonical(self.carry)))
        if purpose == "PLAN" and self.last_miss:
            events.append(_event("PLAN_MISS", state.now, self.last_miss +
                                 " 原授权已结束。trigger_step为完成步数。按新事实重估，勿盲目续挂或追价。"))
        roles = ["PLAN"] if purpose == "CLOSE" and not management else []
        return dict(at_ms=state.now, purpose=purpose, roles=roles, management=management,
                    account_version=state.version, config_version=state.config_version,
                    urgent=purpose != "PLAN", observations=events,
                    reasons=list(dict.fromkeys(e["reason"] for e in events)))

    def issued(self, request, log):
        now = request["at_ms"]
        if request["purpose"] == "HOLD":
            self.boundary_used |= "BOUNDARY" in self.questions
            self.horizon_used |= "HORIZON" in self.questions
            self.event_used |= "HOURLY" in self.questions
            self.questions.clear()
        elif request["purpose"] != "SUPPLEMENT":
            self.early_used = "PLAN_EVIDENCE" in request["reasons"]
            self.cadence.issued(request)
            self.scan = self.next_due_ms = regular(now)
            self.carry = self.close or self.carry
            self.early = self.close = None
            self.last_miss = ""
        if len(request["observations"]) > 1:
            self.note(log, "MERGED", reasons=request["reasons"])
        self.calendar.clear()

    def wait_for(self, tf, at, now, log):
        end = (at // WINDOW_MS[tf] + 1) * WINDOW_MS[tf]
        if self.early_used or end >= self.scan or end <= now:
            self.note(log, "EARLY_NOT_RENEWED", tf=tf)
            return
        self.early = dict(tf=tf, end=end)
        self.next_due_ms = end
