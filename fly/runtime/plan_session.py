"""Bridge a frozen proposal to one current paper execution cut."""

from dataclasses import dataclass
from decimal import DecimalException
from types import SimpleNamespace

from fly.decision.authorization import deliver
from fly.decision.planning import Inputs, Planning
from fly.decision.plan_wait import recent
from fly.decision.proposal import BASELINES, decision_reason
from fly.decision.wire import decode
from fly.market.candles import WINDOW_MS
from fly.market.model import canonical, digest
from fly.model import MODEL_REQUEST_BYTES, check
from fly.precision import decimal
from fly.wake.plans import PlanClock
from fly.wake.scheduler import idle_account
from .preferences import WAVE_MODES
from .wave_input import WaveInput


_TRIGGER_ERRORS = {
    "trigger.then": "回测路径须有一至两步，每步相对上一价位严格反向",
    "trigger.zone": "触发区间须按低价、高价排列且不能相等",
    "trigger.value": "首个触发价须为正数",
    "trigger.operator": "首步触发方向须为大于等于或小于等于",
    "trigger.min_flow_pct": "同向主动成交比例须为1至100的整数",
    "trigger.close_tf": "收盘确认须选5m、15m或1h，指定直接执行或后续回测路径，二选一",
}


@dataclass(frozen=True)
class Cut:
    frame: dict
    state: object
    market: dict

    def capture(self):
        return self.frame, self.state


class PlanRun:
    """Only the clock is durable. Never resume a half-finished model exchange."""

    def __init__(self, checkpoint=None, *, offline=False, wave_mode=None):
        self.clock = PlanClock(**(checkpoint or {}))
        self._started = checkpoint is not None
        self._offline = offline
        check(self.clock.baseline in (None, *BASELINES), "INVALID_BASELINE")
        check(not self.clock.baseline or offline, "OFFLINE_BASELINE_ONLY")
        self.set_wave_mode(self.clock.wave_mode if wave_mode is None else wave_mode)
        self.reset()

    def set_baseline(self, group):
        """Opt into one isolated offline trial before the first ledger cut."""
        check(group in BASELINES, "INVALID_BASELINE")
        check(self._offline, "OFFLINE_BASELINE_ONLY")
        check(not self._started and self.clock.baseline is None, "BASELINE_LOCKED")
        self.clock.baseline = group
        self.set_wave_mode("ASSIST" if group in ("C", "D") else "OFF")

    def set_wave_mode(self, mode):
        """Opt in on the actor thread. Never retarget an outstanding draft or a hold."""
        check(mode in WAVE_MODES, "INVALID_WAVE_MODE")
        if group := self.clock.baseline:
            check(mode == ("ASSIST" if group in ("C", "D") else "OFF"), "BASELINE_LOCKED")
        self.clock.wave_mode = mode
        if mode == "OFF":
            self.waves = None
        elif not getattr(self, "waves", None):
            self.waves = WaveInput()

    def capture_wave(self, actor, request, market):
        # The supplement must refer to the first request even if new bars arrived.
        if request["purpose"] == "SUPPLEMENT":
            return
        self.wave = None
        if not self.waves or request["management"] == "MANUAL":
            return
        self.wave = self.waves.capture(self.clock.wave_mode, actor.market, market)
        if request["purpose"] == "HOLD" and self.wave["mode"] == "ASSIST":
            original = actor.state.plan.mandate["context"].get("wave")
            if original:
                request["wave_update"] = self.wave
            else:
                # Do not add an interpretation to a previously unassisted plan.
                self.wave["mode"] = "RECORD"

    def reset(self):
        self.wave = None
        self.ledger_version = None
        self.question = self.exchange = self.cut = self.supplement = self.evidence = None
        self.low = self.high = None

    def track(self, facts):
        # A brief excursion through a hard invalidation during model latency
        # cannot be erased by the flat-account last-quote projection.
        if self.exchange:
            for _, kind, payload, _ in facts:
                if kind == "Mark":
                    value = decimal(payload["mark"])
                    self.low, self.high = min(self.low, value), max(self.high, value)

    def prepare(self, actor, request, ticket):
        frame = actor.log["frame"]
        purpose = request["purpose"]
        self.question = request
        if self.wave:
            frame["wave"] = self.wave
        if self.clock.baseline:
            frame["baseline"] = self.clock.baseline
        frame["attribution"] = dict(session=actor.recorder.session, trader=actor.trader,
                                    purpose=purpose, roles=request["roles"], attempt=1)
        if purpose == "HOLD" or request["management"] == "MANUAL":
            return
        facts = ticket.frame.facts
        if purpose != "SUPPLEMENT":
            # The reducer allocates a separate state for each subsequent cut.
            market = actor.market.snapshot(actor.state.now)
            model_version = digest(dict(binding=actor.binding, revision=actor.revision))
            view = SimpleNamespace(state=actor.state, last_batch=actor.store.last_batch)
            wave = self.wave.get("packet") if self.wave and self.wave["mode"] == "ASSIST" else None
            inputs = Inputs(view, market, actor.recorder.texts, actor.model, model_version,
                            baseline=self.clock.baseline, wave=wave)
            waits = ()
            if purpose == "PLAN" and "STARTUP" not in request["reasons"]:
                waits = recent(actor.store, facts, since_ms=(actor.strategy_state or {}).get("since_ms", 0))
            proposal, state = inputs.from_frozen(ticket.frame, live=actor.market, waits=waits)
            self.cut = Cut(proposal, state, market)
            self.ledger_version = state.version
            self.exchange = Planning(self.cut)
            self.high = self.low = state.mark
        else:
            actor.log["attempt"] = actor.attempt = 1
            if self.supplement.get("issue"):
                frame["attribution"]["attempt"] = 2
            self.supplement = None
        choices = list(self.cut.frame["actions"])
        if purpose == "SUPPLEMENT":
            choices = [a for a in choices if a != "PREVIEW"]
            # The direction and anchors remain tied to the first request.
            # Supply the actual execution facts, retaining the first expiry.
            lines = [*facts["ledger"]["changes"], *facts["market"]]
            addition = [f"补充时点{actor.state.now}ms，沿用原快照期限，最新执行事实", *lines]
            self.exchange.supplement_facts(addition)
        messages = self.exchange.request()
        check(len(canonical(messages).encode()) <= MODEL_REQUEST_BYTES, "PROMPT_TOO_LARGE")
        body = messages[-1]["content"].split("\n")
        market = "\n".join(facts["market"]).split("\n") if facts["market"] else []
        span = None
        if market:
            start = next((i for i in range(len(body)) if body[i:i + len(market)] == market), None)
            check(start is not None, "MARKET_SPAN_MISSING")
            span = [start, start + len(market)]
        frame.update(messages=messages, message_hash=digest(messages), template_hash=digest(messages[0]["content"]),
                     style_hash=digest(messages[1]["content"]), proposal_id=self.exchange.id,
                     market_span=span, actions=choices)
        if window := self.cut.frame.get("review_gate"):
            frame["review_gate"] = window
        else:
            frame.pop("review_gate", None)
        for key in ("idle_wait", "range_plan", "held_wait_timer"):
            frame.pop(key, None)

    def _guard(self, p, result, now):
        if previous := self.question.get("previous_close"):
            if p["direction"] == previous["direction"] and not p.get("trigger"):
                anchors = result["references"]
                if self.clock.baseline:
                    # Extra corroboration cannot unlock a trade denied in the single-method arm.
                    anchors = {ref: anchors[ref] for ref in
                               (p["anchor"], p.get("opposite_anchor"), p["invalidation"]["ref"]) if ref}
                check(any(ref["closed_ms"] > previous["opened_ms"] for ref in anchors.values()),
                      "REENTRY_EVIDENCE_MISSING")
        extreme = self.low if p["direction"] == "LONG" else self.high
        side = 1 if p["direction"] == "LONG" else -1
        check(side * (extreme - decimal(p["stop_mark_px"])) > 0, "STOP_CROSSED")
        rule = result["conditions"]["invalidation"]
        if rule["metric"] == "MARK":
            check(side * (extreme - decimal(rule["value"])) > 0, "ALREADY_INVALID")
        else:
            width = WINDOW_MS[rule["tf"]]
            check(now // width == self.cut.frame["now"] // width, "STRUCTURE_CHANGED")

    def receive(self, actor, d, state, market, now):
        """A WAIT or a quote has no reducer side effects. Only OPEN enters the journal."""
        try:
            check(self.exchange and self.cut, "STALE_REQUEST")
            choice = d.fixture["choice"]
            decode(choice, dict(strategy=actor.trader, proposal_id=self.exchange.id,
                                actions=self.cut.frame["actions"], held=False, id=d.ticket.snapshot_id[:12]))
            result = self.exchange.submit(choice["message"]["content"], self.cut, at_ms=now)
            actor.log["planning"] = result
            status = result["status"]
            d.notes["planning_status"] = status
            if status == "REJECTED":
                d.reason = result["issue"]["reason"]
                path = result["issue"]["path"]
                if d.reason == "INVALID_ENTRY_TRIGGER" and path in _TRIGGER_ERRORS:
                    d.notes["why"] = _TRIGGER_ERRORS[path]
                elif d.reason == "ENTRY_CLOSE_CONFLICT":
                    d.notes["why"] = "入场所需的收盘价同时会让交易计划失效"
                elif d.reason == "STOP_CROSSED" and "proposal" in result:
                    p = result["proposal"]
                    side = "多" if p["direction"] == "LONG" else "空"
                    d.notes["why"] = (f"规划时标记价 {self.cut.state.mark:f} 已触及或越过"
                                      f"{side}单止损价 {p['stop_mark_px']}，未提交委托")
                elif d.reason == "PRICE_PRECISION" and path.startswith("trigger."):
                    d.notes["why"] = f"条件价精度不符合合约要求（{path}）"
                return
            p = result["proposal"]
            if status != "SUPPLEMENT":
                d.notes["why"] = decision_reason(p, result["intent"])
                if sizing := result.get("sizing"):
                    prefix = f"首仓缩量 {sizing['requested_qty']}→{sizing['qty']} BTC｜"
                    d.notes["why"] = (prefix + d.notes["why"])[:240]
                for key in ("review_window", "review_vote"):
                    if key in result:
                        d.notes[key] = result[key]
            if status in ("PROPOSED", "SUPPLEMENT"):
                scope = actor._recheck
                check(not d.market_gap and scope.version == self.ledger_version, "STALE_EXECUTION")
                # Revalidation.observe checks every intervening batch. A flat
                # zero settlement advances the journal without changing risk.
                if scope.causes:
                    check(scope.causes == {"ZERO_FUNDING"} and idle_account(state)
                          and state.account == self.cut.state.account and state.config == self.cut.state.config
                          and state.config_version == self.cut.state.config_version, "STALE_EXECUTION")
                    self.ledger_version = state.version
                check(state.version == self.ledger_version, "STALE_EXECUTION")
            if status == "PROPOSED":
                self._guard(p, result, now)
                d.command = deliver(self.exchange, self.cut, state, market, at_ms=now,
                                    command_id=d.ticket.command_id, funding_version=self.ledger_version)
                d.notes["invalid_if"] = p["invalidation"]["ref"]
                return
            if status == "SUPPLEMENT":
                d.notes["why"] = "仅试算或补充字段，未授权交易"
                self.supplement = result
            d.command.update(action="WAIT", valid_until_ms=d.deadline)
            d.outcome = "SUBMITTED"
        except (ValueError, DecimalException) as exc:
            d.reason = str(exc).split(":")[0] or "INVALID_REPLY"
            if d.reason == "STOP_CROSSED" and (draft := actor.log.get("planning", {}).get("proposal")):
                high = draft["direction"] == "SHORT"
                extreme = self.high if high else self.low
                d.notes["why"] = (f"决策期间标记价最{'高' if high else '低'}到 {extreme:f}，"
                                  f"已触及或越过止损价 {draft['stop_mark_px']}，未提交委托")

    def finish(self, actor, d):
        request = self.question
        if request and request["purpose"] != "HOLD" and not (
                d.outcome == "ACCEPTED" and self.supplement):
            final = actor.log.get("planning", {}) if d.outcome == "ACCEPTED" and self.cut else {}
            self.clock.settled(self.cut.market if final else None, final.get("intent"), actor.state.now, actor.log)
            if tf := final.get("proposal", {}).get("await_close"):
                self.clock.wait_for(tf, self.cut.frame["now"], actor.state.now, actor.log)
        if d.outcome == "ACCEPTED" and not self.supplement:
            self.clock.carry = None
        if request and request["management"] == "HORIZON":
            if d.outcome == "ACCEPTED" and (note := d.notes.get("continuation")):
                self.clock.freeze_at = None
                info = self.evidence[note["evidence"]]
                self.clock.continuation_end = info["closed_ms"]
                self.clock.horizon = actor.state.now + note["minutes"] * 60_000
            elif self.clock.freeze_at:
                self.clock.freeze_at = min(self.clock.freeze_at, actor.state.now + 1)
        if d.outcome != "ACCEPTED" or not self.supplement:
            self.reset()

    def stage(self, actor, before, records, external, current):
        self._started = True
        if self.clock.baseline:
            check(actor.model == "mock" and not actor.supervised_model, "OFFLINE_BASELINE_ONLY")
        state, log = actor.state, actor.log
        now = state.now
        request = self.clock.observe(before, state, records, actor.rounds, external, actor.market, log)
        if self.clock.freeze_at and (self.clock.freeze_at <= now or not state.plan
                                     or state.plan.validity != "valid" or state.plan.exit_reason):
            self.clock.freeze_at = None
        if ("HORIZON" in self.clock.questions and state.plan and state.plan.validity == "valid"
                and not state.plan.exit_reason and not self.clock.freeze_at):
            self.clock.freeze_at = now + actor.recorder.timeout_ms
        actor.scheduler.disarm()
        actor.alarm = None
        if self.supplement:
            if (request or actor.control_pending or not idle_account(state)
                    or any(e["reason"] == "HANDOVER" for e in external)
                    or state.version != self.ledger_version or state.config_version != self.cut.state.config_version
                    or now >= self.cut.frame["deadline_ms"] or actor.protection_only or actor._change
                    or actor._risk_ready() or actor._fenced or actor.stopping):
                self.clock.note(log, "SUPPLEMENT_RETIRED")
                self.reset()
            else:
                request = self.clock.request(state, "SUPPLEMENT", [dict(reason="PLAN_SUPPLEMENT", at_ms=now)])
                if self.question.get("previous_close"):
                    request["previous_close"] = self.question["previous_close"]
        if actor.control_pending or state.mode != "RUNNING" or actor.stopping or actor.closing:
            actor.starting = actor.deferred = False
            return
        if actor.pending or not request:
            if not actor.pending and (actor.starting or actor.deferred) and actor._ready(now):
                actor.starting = actor.deferred = False
            return
        if actor.deferred and (actor.protection_only or actor.worker.busy or actor._warming(now)
                               or not actor._ready(now)):
            return
        if before and before.plan:
            # A held position skips the flat-account settings check. Pick up a
            # wave edit on this natural request even if the watcher hasn't run.
            current = actor._sync_entry_settings()
        if request["management"] == "HORIZON":
            request["continuation_end"] = self.clock.continuation_end
        if self.clock.baseline:
            request["baseline"] = self.clock.baseline
        actor._dispatch(request, entry_settings_ok=current)
        actor._quote_wake = None
        if actor.pending:
            self.clock.issued(request, log)
            if request["management"] == "HORIZON":
                self.evidence = log["frame"]["management"]["evidence"]
        elif actor.alarm or log.get("blocked") or log.get("cooldown_skipped"):
            self.clock.note(log, log.get("blocked") or log.get("deferred_reason", "COOLDOWN"))
            self.clock.issued(request, log)
            actor.scheduler.disarm()
            actor.alarm = None
            self.reset()
