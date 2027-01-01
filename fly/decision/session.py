"""Event-driven, offline-only session. The model substitute never touches the network."""

from copy import deepcopy
from dataclasses import asdict
from decimal import localcontext
from hashlib import sha256
from itertools import groupby
import json
from pathlib import Path
from types import SimpleNamespace

from fly import diagnostics, engine, execution_plan
from fly.market.core import Market
from fly.market.model import canonical, digest
from fly.market.paper import PaperFeed, _Decision, _Round, _observe
from fly.market.reviews import MARKET_SHOCKS, STRATEGY_WATCH_METRICS, Watch, priority
from fly.model import Event, check, integer
from fly.precision import CONTEXT
from fly.report import summary
from fly.runtime.cooldown import Cooldown
from fly.runtime.exit_observations import ExitTracker
from fly.store import Store
from fly.wake import WakePolicy, WakeScheduler
from fly.wake.scheduler import IDLE_WAIT, idle_account

from .alerts import Alerts
from .calendar_alerts import CalendarAlerts
from .context import Texts
from .leadlag import report as lead_lag_report
from .ledger import addition_history
from .limits import Limits
from .prompt import ROOT_PROMPT_HEADER, style_message
from .quality import review as trader_review
from .scenario import Scenario

DAY = 86_400_000


def _earliest(*times):
    return min((t for t in times if t is not None), default=None)


def _restore_scheduler(cp, *, allowed_metrics=None):
    row = cp["scheduler"]
    if "idle_pending" not in cp:
        return WakeScheduler.from_dict(row, allowed_metrics=allowed_metrics)
    pending = cp["idle_pending"]
    check(row.get("idle_wait") is True and row.get("conditions") == []
          and integer(row.get("price_until", 0)) <= integer(row["now"])
          and type(pending) is list and 0 < len(pending) <= 64, "INVALID_WAKE_STATE")
    scheduler = WakeScheduler.from_dict(dict(row, conditions=pending), allowed_metrics=allowed_metrics)
    check(scheduler.to_dict()["conditions"] == pending, "INVALID_WAKE_CONDITION")
    return scheduler


def _sources(archive, news, path, policy, recorder, tokenizer_path, calendar_path=None):
    """Bind an offline continuation to exactly the same immutable inputs.

    These digests are storage guards only. They never enter a prompt or ID.
    """
    fingerprint = sha256()
    if news:
        news.db.execute("BEGIN")
        for row in news.db.execute("SELECT * FROM receipts ORDER BY seq"):
            fingerprint.update(canonical(list(row)).encode())
        for row in news.db.execute("SELECT * FROM reviews ORDER BY seq,event_id,version,reason"):
            fingerprint.update(canonical(list(row)).encode())
    return digest(
        dict(
            archive=archive.fingerprint,
            policy=asdict(policy),
            texts=asdict(recorder.texts),
            news=fingerprint.hexdigest() if news else None,
            timeout=recorder.timeout_ms,
            max_input=recorder.max_input,
            script=sha256(Path(path).read_bytes()).hexdigest(),
            **({"calendar": sha256(calendar_path.read_bytes()).hexdigest()} if calendar_path else {}),
            tokenizer=sha256(Path(tokenizer_path).read_bytes()).hexdigest() if tokenizer_path else None,
        )
    )


class Session:
    """A single writer. Only committed evidence can leave the transaction."""

    def __init__(
        self,
        store,
        archive,
        scenario,
        recorder,
        policy,
        sources,
        *,
        calendar_path=None,
        calendar_start_ms=None,
    ):
        self.store = store
        self.archive = archive
        self.policy = policy
        self.scenario = scenario
        self.recorder = recorder
        recorder.sink = self._collect
        self.sources = sources
        self.market = Market(archive.policy)
        self.feed = PaperFeed(scenario.initial, self.market)
        self.scheduler = WakeScheduler(policy)
        self.watch = Watch()
        # Only an explicitly supplied historical archive can populate these.
        self.alerts = Alerts(recorder.news, start_ms=scenario.initial.recv_ms, lead_ms=scenario.lead_ms)
        self.model = scenario.model
        self.limits = scenario.limits
        self.rounds = {}
        self.unconfirmed = {}
        self.index = 0
        self.switches = dict(scenario.switches)
        self.pending = self.orphan = None
        self.attempt = 0
        self.alarm = None
        self._exit_retry = None
        self.exit_tracker = ExitTracker()
        self.state = store.state
        cp = {}
        if self.state is not None:
            cp = store.decision_checkpoint()
            self._restore(cp)
            diagnostics.emit(
                "RESTORED",
                batch=store.last_batch,
                cursor=self.feed.cursor,
                time_ms=self.state.now,
                model=self.model,
                in_flight=bool(self.orphan),
            )
        start = self.state.now + 1 if self.state else scenario.initial.recv_ms
        self.calendar = CalendarAlerts(
            calendar_path,
            start_ms=calendar_start_ms if calendar_start_ms is not None else start,
            saved=cp.get("calendar_state"),
        )
        self._calendar_view = None
        self.cooldown = Cooldown(cp.get("cooldown"), stale_ms=scenario.initial.payload.get("stale_ms"))
        if self.sources != "live" and cp.get("scripted_cooldown"):
            self.cooldown.restore_script(cp["scripted_cooldown"])
        self._recovered = cp.get("cooldown_clear", False)
        self._sent_recovery = False
        if self.state and "cooldown" not in cp:
            # Old ledgers had no recovery evidence. Start observing from the
            # last confirmed cut, never infer a healthy interval from downtime.
            closed = self.state.rounds
            liquidated = not self.state.plan and closed and closed[-1]["reason"] == "LIQUIDATION"
            self.cooldown.update(self.state, [{"kind": "LIQUIDATION_TRIGGERED"}] if liquidated else [])

    def _calendar_poll(self, now):
        state = self.state
        exposed = (
            bool(state.plan or state.receipts or state.account.qty)
            if state
            else ("position" in self.scenario.initial.payload)
        )
        return self.calendar.poll(
            now, exposed=exposed or self.pending is not None or self.scheduler.idle_wait,
            next_review_ms=self.scheduler.next_review_ms
        )

    def _update_cooldown(self, state, records):
        lock = self.cooldown
        if lock.observation:
            self.log["cooldown_window"] = lock.observation
            lock.observation = None
        prior = lock.blocked, lock.settled_ms, lock.reason, lock.source
        if lock.update(state, records):
            self._recovered = True
        elif lock.blocked:
            self._recovered = False
        if prior != (lock.blocked, lock.settled_ms, lock.reason, lock.source):
            self.log["cooldown_transition"] = dict(
                at_ms=state.now,
                blocked=lock.blocked,
                reason=lock.reason,
                triggered_ms=lock.triggered_ms,
                settled_ms=lock.settled_ms,
                source=lock.source,
                baseline_bps=lock.baseline_bps,
            )

    def _quiet(self, request):
        # The guard owns the entire stop, including depth retries and late
        # cancellations. ROUND_CLOSED will request one fresh flat decision.
        plan = self.state.plan
        if (self.state.config.strategy and plan and plan.exit_reason == "STOP"
                and plan.started_ms is not None):
            self.log["stop_skipped"] = request["reasons"]
        elif self.cooldown.blocked and self.cooldown.settled_ms is not None:
            self.log["cooldown_skipped"] = request["reasons"]
        else:
            return False
        # A liquidation can supersede a pending stop. Keep an independent
        # timer so lifting the lock itself can never trigger a trade.
        self.alarm = None
        self.scheduler.arm(self.state.now)
        return True

    def _check_increase(self, decision, records):
        # Also fence a ticket created before liquidation on this very ledger cut.
        if (
            not decision.reason
            and execution_plan.increases(decision.command, self.state)
            and (self.cooldown.blocked or any(r["kind"] == "LIQUIDATION_TRIGGERED" for r in records))
        ):
            decision.reason = "LIQUIDATION_COOLDOWN"

    def _collect(self, frame, result):
        # In-memory staging only. No filesystem or external calls before commit.
        self.log["frame"] = result

    def _restore_state(self, cp):
        check(cp["version"] == 1 and cp["sources"] == self.sources, "SESSION_INPUT_CHANGED")
        check(cp["now"] == self.state.now, "SESSION_TIME_MISMATCH")
        metrics = STRATEGY_WATCH_METRICS if self.state.config.strategy else None
        self.scheduler = _restore_scheduler(cp, allowed_metrics=metrics)
        self.watch = Watch.from_dict(cp["watch"], allowed_metrics=metrics)
        saved = cp["recorder"]
        for key in ("entry_reference", "idle_extended"):
            if key in cp:
                saved = {**saved, key: cp[key]}
        self.recorder.restore(saved)
        if "entry_reference" in saved:
            check(saved["entry_reference"]["at_ms"] <= cp["now"], "INVALID_ENTRY_REFERENCE")
        self.recorder.texts = Texts(self.recorder.texts.system, cp["style"])
        self.limits = Limits.from_dict(cp["limits"])
        self.model, self.index, self.attempt = cp["model"], cp["index"], cp["attempt"]
        self.rounds = {pid: _Round(**item) for pid, item in cp["rounds"].items()}
        self.alarm = cp["alarm"]
        self.feed.print_gap = cp["print_gap"]
        self.feed.diagnostics.update(cp["diagnostics"])
        self.feed.settlements = set(cp["settlements"])

    def _restore(self, cp):
        self._restore_state(cp)
        if "scripted_observations" in cp:
            self.exit_tracker.restore_script(cp["scripted_observations"])
        self.switches = {t: s for t, s in self.switches.items() if t > self.state.now}
        # Rebuild observation windows from the original accepted archive.
        # Nothing is sent to matching twice, including trade or funding receipts.
        for row in self.archive.paper_rows(through=cp["cursor"], preserve_rejections=True):
            # Rebuild alert cooldowns and unfinished pairs without re-exporting old evidence.
            self.feed.project(row, [])
        self.feed.cursor = self.market.seq
        while self.alerts.next_due_ms is not None and self.alerts.next_due_ms <= self.state.now:
            self.alerts.poll(self.alerts.next_due_ms)
        # A dispatched wake is consumed for scheduling, but its transient evidence
        # stays unread until the model actually acknowledges that input cut.
        for batch, entry in self.store.decision_log(after_batch=self.recorder.previous.batch):
            if "wake" in entry:
                self._remember(entry["wake"])
        self.orphan = cp["in_flight"]
        if self.orphan:
            # A transport handle cannot survive a restart. Preserve the reservation
            # and record its loss on the next real virtual-clock tick.
            self.alarm = (integer(self.state.now + 1), "RECOVERY")

    def _exit_evidence(self, before, state, facts, records):
        result = self.log.get("result")
        admitted = result and result["outcome"] == "APPROVED" and result["action"] in ("REDUCE", "CLOSE")
        if self.exit_tracker.orders or admitted:
            self.exit_tracker.record(
                before,
                state,
                facts,
                records,
                result,
                self.recorder.to_dict()["opening"] if admitted else None,
                digest(ROOT_PROMPT_HEADER + self.recorder.texts.style) if admitted else None,
            )
        self.exit_tracker.flush(self.log, state.now)

    def _checkpoint(self):
        cp = dict(
            version=1,
            sources=self.sources,
            now=self.state.now,
            cursor=self.feed.cursor,
            scheduler=self.scheduler.to_dict(),
            watch=self.watch.to_dict(),
            recorder=self.recorder.to_dict(),
            limits=self.limits.to_dict(),
            model=self.model,
            style=self.recorder.texts.style,
            index=self.index,
            attempt=self.attempt,
            alarm=self.alarm,
            print_gap=self.feed.print_gap,
            diagnostics=dict(self.feed.diagnostics),
            settlements=sorted(self.feed.settlements),
            rounds={pid: vars(r) for pid, r in self.rounds.items()},
            calendar_state=self.calendar.checkpoint(),
            cooldown=self.cooldown.checkpoint(),
            cooldown_clear=self._recovered,
            in_flight=self._pending_report(),
        )

        # Older engines validate the recorder keys strictly. On rollback
        # they can ignore this optional comparison at the session boundary.
        for key in ("entry_reference", "idle_extended"):
            if key in cp["recorder"]:
                cp[key] = cp["recorder"].pop(key)
        # Older schedulers only support queued hits during a future cooldown.
        # A rollback can ignore unavailable evidence and keep the true timer.
        scheduler = cp["scheduler"]
        if (scheduler.get("idle_wait") and scheduler["conditions"]
                and scheduler.get("price_until", 0) <= scheduler["now"]):
            cp["idle_pending"], scheduler["conditions"] = scheduler["conditions"], []
        if self.sources != "live" and (self.exit_tracker.orders or self.exit_tracker.active):
            cp["scripted_observations"] = self.exit_tracker.script_checkpoint()
        if self.sources != "live" and (partial := self.cooldown.script_checkpoint()):
            cp["scripted_cooldown"] = partial
        return cp

    def _pending_report(self):
        if not self.pending:
            return self.orphan
        # Store neither a raw response nor a reusable order authorization.
        d = self.pending
        return dict(
            command_id=d.command["command_id"],
            snapshot_id=d.command["snapshot_id"],
            snapshot_ms=d.at,
            deadline_ms=d.deadline,
            model=self.model,
            attempt=self.attempt,
            maximum=d.fixture.get("maximum", "0"),
        )

    def _response_due(self):
        if self.pending:
            return min(self.pending.deadline, self.pending.response)

    def _timer(self):
        return _earliest(
            self.scheduler.next_due_ms,
            self._response_due(),
            self.alarm[0] if self.alarm else None,
            next(iter(self.switches), None),
            self.alerts.next_due_ms,
            self.calendar.next_due_ms,
            *(t[0] for t in self.state.timers.values()),
        )

    def _remember(self, request):
        # Use the last example per kind/side with a count. The original observations
        # remain in decision_log. No stale IOC quotes or actionable orders carry over.
        for event in request["observations"]:
            reason = event["reason"]
            if reason == "watch":
                if self.state.config.strategy and event["metric"] not in STRATEGY_WATCH_METRICS:
                    continue
                key = (reason, event["venue"], event["metric"], event["operator"], event["threshold"])
            elif reason in MARKET_SHOCKS:
                if self.state.config.strategy:
                    continue
                key = (reason, event["venue"], str(event["observed"]).startswith("-"))
            elif reason in ("REDUCE_RESULT", "STOP_RESULT"):
                if reason == "STOP_RESULT":
                    self.unconfirmed.clear()
                key = (reason, event["plan_id"])
            elif reason.startswith("ALO_") or reason in (
                "ENTRY_RESULT", "EXIT_INCOMPLETE", "ENTRY_MISSED", "TRIM_RESULT"
            ):
                key = (reason, event["order_id"])
            else:
                continue
            previous = self.unconfirmed.get(key)
            item = dict(event, count=previous["count"] + 1 if previous else 1)
            item.pop("ioc_preview", None)
            self.unconfirmed[key] = item

    def _handoff_note(self):
        return None

    def _capture(self, request):
        now = self.state.now
        # A distinct urgent event preempts a pending retry or a budget timer.
        reasons = request["reasons"]
        # A late maker receipt merged into the correction is still the same
        # retry. Do not give each fragment another correction budget.
        retry = "RETRY" in reasons and set(reasons) <= {"RETRY", "REDUCE_RESULT"}
        self.attempt = self.attempt + 1 if retry else 0
        self.alarm = None
        self._exit_retry = None
        self.watch.begin_review(request, self.feed.cursor)
        self.log["wake"] = request
        self.log["model"] = self.model
        self.log["attempt"] = self.attempt
        view = SimpleNamespace(
            state=self.state, last_batch=self.store.last_batch, records=self.store.records
        )
        current = self.rounds.get(self.state.plan.plan_id) if self.state.plan else None
        normal = not request["urgent"] or any(
            reason in ("SCHEDULED", "STARTUP", "RECOVERY", "RETRY", "HANDOVER") for reason in reasons
        )
        self._calendar_view = self.calendar.for_decision(now, normal=normal)
        self._sent_recovery = self._recovered
        note = self.cooldown.note(now)
        if self._sent_recovery:
            note = "强平后已恢复评估资格。请根据当前盘口独立判断，可继续等待。"
        if handoff := self._handoff_note():
            note = (note + "\n" if note else "") + handoff
        # The flat ledger samples only a fraction of the public ticks. Keep
        # coverage at the actual decision cut, outside model input and the UI.
        hl = self.market.venues["hl"]
        self.log["trade_flow"] = dict(
            reset=hl.flow_reset_reason,
            since_ms=hl.flow.started,
            last_frame_ms=hl.last_flow_frame,
            ready_5m=hl.flow_ready(now, 300),
            ready_15m=hl.flow_ready(now, 900),
        )
        ticket = self.recorder.capture(
            view,
            self.market.snapshot(now),
            [current.report(self.state)] if current else [],
            dict(request, unconfirmed=list(self.unconfirmed.values())),
            self.policy,
            calendar_view=self._calendar_view if self.calendar.path or self.sources == "live" else None,
            risk_note=note,
            block_increase=self.cooldown.blocked,
            strategy_since=(getattr(self, "strategy_state", None) or {}).get("since_ms", 0),
        )
        self._remember(request)
        if ticket.blocked:
            self.log["blocked"] = "INPUT_LIMIT"
            # A later cut can be smaller once transient observations expire.
            self.alarm = (integer(now + self.policy.default_minutes * 60000), "RECOVERY")
            return
        return ticket

    def _dispatch(self, request):
        now = self.state.now
        if self._quiet(request):
            return
        ticket = self._capture(request)
        if not ticket:
            return
        if self.index >= len(self.scenario.answers):
            self.log["blocked"] = "NO_FIXTURE"
            return
        fixture = self.scenario.answers[self.index]
        if not self.limits.reserve(ticket.command_id, now, fixture.get("maximum", "0")):
            self.log["blocked"] = "BUDGET_EXHAUSTED"
            self.alarm = ((now // DAY + 1) * DAY, "BUDGET_RESET")
            return
        self.index += 1
        self.log["request_id"] = ticket.command_id
        blank = dict(action="REPLY", command_id=None, valid_until_ms=None)
        d = _Decision(now, integer(now + fixture["delay_ms"]), blank, 0, [], False, {}, fixture=fixture)
        d.bind(self.state, self.feed.cursor, ticket, market=self.market)
        self.pending = d

    def _finish(self, records, conditions):
        d = self.pending
        now = self.state.now
        cid = d.command["command_id"]
        review = next(
            (
                row
                for row in records
                if row.get("command_id") == cid and row["kind"] in ("REJECTED", "APPROVED")
            ),
            None,
        )
        accepted = d.outcome == "SUBMITTED" and (not review or review["kind"] == "APPROVED")
        d.outcome = "ACCEPTED" if accepted else "REJECTED"
        if accepted and not getattr(self, "plan_run", None):
            conditions[:] = d.arm(self.state, self.scheduler, self.watch, self.market, self.feed.cursor)
        self.recorder.resolve(
            d.at, d.command, d.notes, accepted, batch=self.store.last_batch, precheck=d.reason, watch=d.watch
        )
        result = d.report({cid: review} if review else {})
        result.update(
            model=self.model, attempt=self.attempt, delay_ms=now - d.at, **self._account(d, now, cid)
        )
        self.log["result"] = result
        self.pending = None
        if accepted:
            self.calendar.acknowledge(self._calendar_view)
            if self._sent_recovery:
                self._recovered = False
            self.unconfirmed.clear()
        else:
            # Never resubmit an old command. Every permitted retry takes a new
            # cut. No fast retry after an execution veto or stale reply.
            due = self.limits.retry_at(d.reason, now=now, attempt=self.attempt)
            if (self.attempt == 0 and self.limits.max_retries and self.state.account.qty
                    and d.reason in ("CLOSE_SIZE", "SIZE_PRECISION", "PRICE_PRECISION")
                    and d.notes.get("field_issue") in ("CLOSE:invalid:qty", "CLOSE:invalid:limit_px")):
                # Valid standalone full-exit intent but no authority to change
                # the given quantity or price. Ask once on a new snapshot.
                due = integer(now + self.limits.retry_ms)
                self._exit_retry = (self.state.plan.plan_id, now)
            if due is not None:
                self.alarm = (due, "RETRY")
            elif d.reason != "STALE_REQUEST":
                # Once the bounded retry path ends, a broken reply must not
                # turn a flat account into a recurring five-minute model poll.
                delay = self.policy.default_minutes
                if idle_account(self.state) and (
                    (d.reason or "").startswith("REPLY_") or d.reason in {
                        "WRONG_ID", "EMPTY", "TRUNCATED", "INVALID_REPLY", "NOT_JSON",
                        "INVALID_NEXT_MIN", "NOT_COMPLETE", "INVALID_MESSAGE",
                    }
                ):
                    delay = max(delay, IDLE_WAIT.min_minutes)
                self.alarm = (integer(now + delay * 60000), "RECOVERY")

    def _retire_exit_retry(self, state, external):
        if not self._exit_retry:
            return False
        plan_id, failed_at = self._exit_retry
        if state.account.qty and state.plan and state.plan.plan_id == plan_id and not state.plan.exit_reason:
            return False
        self._exit_retry = None
        # A stop can arrive on the very millisecond the correction is due.
        # Keep unrelated wakes, including the next normal flat-account review.
        external[:] = [e for e in external if e["reason"] != "RETRY"]
        if not self.alarm or self.alarm[1] == "RETRY":
            self.alarm = (integer(max(state.now + 1, failed_at + self.policy.default_minutes * 60000)),
                          "RECOVERY")
        return True

    def _account(self, d, now, cid):
        returned = now == d.response and now < d.deadline and d.reason != "STALE_REQUEST"
        cost = d.fixture.get("actual") if returned else None
        self.limits.settle(cid, cost)
        return dict(
            maximum=d.fixture.get("maximum", "0"),
            actual=cost,
            usage=d.fixture.get("usage") if returned else None,
            response_ms=now if returned else None,
        )

    def _prepare(self, now, batch, hits, conditions, external):
        """Preview same-time facts, protection and new wakes before admission."""
        d = self.pending
        if not d or self._response_due() != now:
            return False
        # Stalls and fills can wake even without a market edge.
        observed, changes = engine.step_group(self.state, batch)
        newer = deepcopy(self.scheduler).observe(
            observed, changes, hits, conditions=conditions, external=external, market=self.market
        )
        if newer:
            d.reason = "STALE_REQUEST"
        elif now >= d.deadline:
            d.reason = self.recorder.gate.expire(d.ticket, now=now)
        elif "error" in d.fixture:
            d.reason = "TRANSPORT_ERROR"
        elif observed.config.strategy and (gap := d.observe_gap(observed, changes, batch)):
            self.recorder.gate.discard(d.ticket)
            d.reason = gap
        else:
            d.receive(self.recorder.gate, observed, self.market.snapshot(now), superseded=False)
            if not d.reason and d.market_gap and d.command["action"] != "WAIT":
                d.reason = "MARKET_GAP"
            self._check_increase(d, changes)
            if not d.reason:
                seq = batch[-1].seq + 1
                batch.append(Event(f"response:{seq}", seq, now, "Command", d.command))
                d.outcome = "SUBMITTED"
        return True

    def tick(self, now, group):
        first = self.state is None
        batch = [self.scenario.initial] if first else []
        seq = 1 if first else self.state.seq
        self.log = {}

        def append(source, kind, payload, stamp=None):
            nonlocal seq
            seq += 1
            batch.append(Event(f"{source}:{seq}", seq, now, kind, payload, stamp))

        samples = []
        hits, conditions = self.feed.ingest(group, self.watch, append, samples=samples, state=self.state)
        if samples:
            self.log["lead_lag"] = samples
        external = self.alerts.poll(now)
        external.extend(self._calendar_poll(now))
        if first:
            external.append(dict(reason="STARTUP", at_ms=now))
        switch = self.switches.pop(now, None)
        if switch:
            external.append(dict(reason="HANDOVER", at_ms=now))
        if self.alarm and self.alarm[0] == now:
            external.append(dict(reason=self.alarm[1], at_ms=now))
        if not batch:
            if not (
                external
                or conditions
                or priority(hits, state=self.state) != "context"
                or now == self.scheduler.next_due_ms
                or now == self._response_due()
                or any(t[0] == now for t in self.state.timers.values())
                or group
            ):
                return
            append("tick", "Clock", {})
        facts = [
            (e.event_id, e.kind, e.payload, e.exchange_ms)
            for e in batch
            if e.kind not in ("Init", "Clock")
        ]
        self.exit_tracker.advance(now, facts)
        self.cooldown.observe(self.market, now, hits=hits, facts=facts)
        finish = self._prepare(now, batch, hits, conditions, external)

        def stage(state, records):
            before, self.state = self.state, state
            _observe(self.rounds, before, state, records)
            self._update_cooldown(state, records)
            if self.orphan:
                old = self.orphan
                self.limits.settle(old["command_id"], None)
                self.recorder.resolve(
                    old["snapshot_ms"],
                    dict(command_id=old["command_id"], action="REPLY"),
                    {},
                    False,
                    batch=self.store.last_batch,
                    precheck="INTERRUPTED",
                )
                self.log["result"] = dict(
                    old,
                    action=None,
                    outcome="REJECTED",
                    reason="INTERRUPTED",
                    actual=None,
                    usage=None,
                    response_ms=None,
                    delay_ms=now - old["snapshot_ms"],
                )
                self.orphan = None
            if finish:
                self._finish(records, conditions)
            elif self.pending and state.config.strategy:
                # Preserve timer-only idle WAITs. An explicit gap retires the
                # in-flight ticket even if a fresh quote precedes its response.
                if gap := self.pending.observe_gap(state, records, batch):
                    self.pending.reason = gap
                    self.recorder.gate.discard(self.pending.ticket)
                    self._finish(records, conditions)
            self._exit_evidence(before, state, facts, records)
            self._retire_exit_retry(state, external)
            if switch:
                if self.pending:
                    self.pending.reason = "STALE_REQUEST"
                    self._finish(records, conditions)
                self.model = switch.get("model", self.model)
                if "style" in switch:
                    self.recorder.texts = Texts(self.recorder.texts.system, switch["style"])
            request = self.scheduler.observe(
                state, records, hits, conditions=conditions, external=external, market=self.market
            )
            if request:
                if self.pending:
                    self.pending.reason = "STALE_REQUEST"
                    self._finish(records, conditions)
                self._dispatch(request)
            return self._checkpoint(), self.log

        try:
            self.store.apply_group(batch, stage=stage)
        except Exception as exc:
            diagnostics.failure("BATCH_FAILED", exc, time_ms=now, cursor=self.feed.cursor)
            raise

    def run(self, through):
        previous = self.feed.cursor
        check(previous <= through, "SESSION_CURSOR_REVERSED")
        if previous == through:
            return
        for at, group in groupby(
            self.archive.paper_rows(through=through, preserve_rejections=True),
            key=lambda r: r["recv_ms"],
        ):
            if self.state is not None and at <= self.state.now:
                check(all(r["seq"] <= previous for r in group), "SPLIT_TIME_GROUP")
                continue
            while self.state is not None:
                due = self._timer()
                if due is None or due >= at:
                    break
                check(due > self.state.now, "SESSION_TIMER_STALLED")
                self.tick(due, ())
            self.tick(at, group)


def _write(path, value):
    # Regenerate derived views after a crash; SQLite is authoritative.
    from tempfile import NamedTemporaryFile

    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as out:
        json.dump(value, out, ensure_ascii=False, allow_nan=False, indent=2)
        out.write("\n")
    Path(out.name).replace(path)


def export(store, out, *, trader="baseline", costs=None, bounded=False):
    cp = store.decision_checkpoint()
    state = store.state
    scheduler = _restore_scheduler(cp)
    results, wakes, frames, transitions, samples = [], [], [], [], []
    permissions = {}
    observations = []
    artifacts = scope = None
    if bounded:
        from .runtime_export import RuntimeFrames, linked_records, recent_log

        check("runtime" in cp, "NOT_LIVE_SESSION")
        rows, scope = recent_log(store, cp["now"])
        artifacts = RuntimeFrames(out, cp["recorder"]["session"])
    else:
        rows = store.decision_log()
    for batch, row in rows:
        observations.extend(row.get("exit_observations", ()))
        samples.extend(dict(record, batch=batch) for record in row.get("lead_lag", ()))
        if "transition" in row:
            transitions.append(dict(row["transition"], batch=batch))
        if "result" in row:
            results.append(row["result"])
        if "frame" in row:
            frame = row["frame"]
            if "request_id" in row:
                permissions[row["request_id"]] = (frame["held"], frame["actions"])
            if artifacts:
                artifact = artifacts.emit(batch, frame)
            else:
                name = f"{len(frames) + 1:04d}-{frame['id']}.json"
                _write(out / name, frame)
                artifact = dict(file=name)
            frames.append(
                dict(
                    **artifact,
                    model=row["model"],
                    blocked=row.get("blocked"),
                    attempt=row["attempt"],
                    as_of=frame["as_of"],
                    cut=frame["cut"],
                    body_tokens=frame["body_tokens"],
                    mode=frame["mode"],
                )
            )
            wakes.append(
                dict(
                    row["wake"],
                    through_batch=batch,
                    through_cursor=frame["cut"]["market"],
                    model=row["model"],
                    blocked=row.get("blocked"),
                    request_id=row.get("request_id"),
                )
            )
    truncated = bool(scope and scope["truncated"])
    if truncated:
        results, samples = linked_records(results, permissions, samples, scope)
    evidence = dict(
        trader=state.config.strategy or trader,
        review=trader_review(
            state,
            permissions,
            results,
            len(frames) - len(permissions),
            cp["in_flight"],
            full_history=not truncated,
        ),
        decisions=results,
        wakeups=wakes,
        orders=None if truncated else summary(state, store.records())["order_details"],
        additions=None if truncated else addition_history(state),
        in_flight=cp["in_flight"],
        previous=cp["recorder"]["previous"],
        model=cp["model"],
        next_check_ms=_earliest(scheduler.next_due_ms, cp["alarm"][0] if cp["alarm"] else None,
                                cp.get("runtime", {}).get("plan_clock", {}).get("next_due_ms")),
        excursions=None if truncated else [_Round(**r).report(state) for r in cp["rounds"].values()],
        diagnostics=cp["diagnostics"],
        lead_lag=lead_lag_report(samples, wakes, results),
    )
    if observations:
        evidence["exit_observations"] = observations
    if "runtime" in cp:
        from fly.runtime.accounting import session_costs

        evidence["runtime"] = cp["runtime"]
        if artifacts and "totals" in cp["runtime"]:
            from fly.runtime.totals import summary as compact_totals

            evidence["runtime"] = dict(cp["runtime"], totals=compact_totals(cp["runtime"]["totals"]))
        evidence["transitions"] = transitions
        evidence["budget"] = session_costs(results, costs, model=cp["model"])
        if truncated:
            evidence["budget"]["scope"] = "exported_decisions"
    else:
        evidence["budget"] = Limits.from_dict(cp["limits"]).summary()
    index = dict(through=cp["cursor"], frames=frames, decisions="decisions.json")
    if artifacts:
        evidence["scope"] = scope
        artifacts.seal(index, scope)
    _write(out / "decisions.json", json.loads(canonical(evidence)))
    _write(out / "index.json", index)
    if artifacts:
        artifacts.retire(index)
    return index


def run_session(args, archive, recorder, wake_policy):
    policy = wake_policy or WakePolicy()
    through = archive.end if args.through is None else integer(args.through, minimum=1)
    check(0 < through <= archive.end, "INVALID_SESSION_WINDOW")
    if through < archive.end:
        last, after = list(
            row["recv_ms"] for row, _, _ in archive.records(through=through + 1) if row["seq"] >= through
        )
        check(after > last, "SPLIT_TIME_GROUP")
    start = next(archive.records(through=1))[0]["recv_ms"]
    script = Scenario.read(args.script, start, recorder.texts)
    if strategy := script.initial.payload.get("strategy"):
        # Bind both texts before preflight and the immutable source digest.
        # A resumed session restores its own reviewed root in _restore_state.
        recorder.texts = Texts.read(getattr(args, "style", None), trader=strategy)
    # Reject an unusable future handover before opening the paper ledger.
    # Otherwise the immutable script could fail on every resume with a position open.
    style_message(recorder.texts.style, recorder.count)
    for switch in script.switches.values():
        if "style" in switch:
            style_message(switch["style"], recorder.count)
    p = archive.policy
    check(
        script.initial.payload["stale_ms"] <= min(p.book_ms, p.context_ms, p.trade_ms),
        "SCRIPT_STALENESS_EXCEEDS_MARKET_POLICY",
    )
    calendar_path = Path(args.script).with_name("calendar.json")
    if recorder.news or not calendar_path.is_file():
        calendar_path = None
    sources = _sources(
        archive, recorder.news, args.script, policy, recorder, args.tokenizer, calendar_path
    )
    path = args.out / "paper.sqlite"
    if getattr(args, "resume", False):
        check(path.is_file(), "NO_SESSION_TO_RESUME")
    else:
        args.out.mkdir(mode=0o700, parents=True, exist_ok=False)
        path.touch(mode=0o600, exist_ok=False)
    with Store(path) as store, localcontext(CONTEXT):
        if store.state is not None:
            check(store.session_mode, "NOT_DECISION_SESSION")
        runtime = Session(store, archive, script, recorder, policy, sources, calendar_path=calendar_path)
        runtime.run(through)
        result = export(store, args.out, trader=getattr(args, "trader", "baseline"))
        diagnostics.emit(
            "SESSION_CUT",
            batch=store.last_batch,
            time_ms=runtime.state.now,
            cursor=runtime.feed.cursor,
            qty=runtime.state.account.qty,
            in_flight=bool(runtime.pending or runtime.orphan),
            model=runtime.model,
        )
        return result
