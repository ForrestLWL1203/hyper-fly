"""Serial paper actor shared by real feeds and deterministic fault-injection tests."""

from copy import deepcopy
from dataclasses import dataclass, field, replace
from threading import Event as ThreadEvent
from types import SimpleNamespace

from fly import diagnostics
from fly.conditional import in_transit_until
from fly.execution_plan import increases
from fly.decision.context import Texts
from fly.decision.field_issue import describe
from fly.decision.limits import Limits
from fly.decision.protocol import DEFAULT_TIMEOUT_MS, aligned
from fly.decision.recorder import Recorder
from fly.decision.response import effective_ttl_ms, proposal_json
from fly.decision.scenario import Scenario
from fly.decision.session import Session
from fly.market.core import Market
from fly.market.paper import _Decision, _observe
from fly.market.reviews import priority
from fly.model import MANUAL_ACTIONS, Config, Event, check, integer, validate_manual
from fly.review.runtime import activate
from fly.replay import load_json
from fly.wake.scheduler import idle_account
from . import continuation, performance, recovery, totals
from .accounting import billing_fields
from .revalidation import Revalidation
from .plan_session import PlanRun
from .risk_settings import risk_change
from .worker import Worker


_CONTROL = dict(
    start="RESUME",
    resume="RESUME",
    pause="PAUSE",
    stop="FLATTEN_STOP",
    switch="FLATTEN_SWITCH",
    **MANUAL_ACTIONS,
)
_RESUME_WAIT_MS = 20_000
_NEXT_BOOK_MS = 1_500

# A malformed decision is rejected and recorded per request. Only service
# failures should replace the dashboard's account-wide health indicator.
_CALL_ALERTS = {
    "REPLY_TIMEOUT": "API_TIMEOUT",
    "TIMEOUT": "API_TIMEOUT",
    "AUTH_ERROR": "AUTH_ERROR",
    "MISSING_OR_INVALID_KEY": "MODEL_VERIFICATION_REQUIRED",
    "MODEL_VERIFICATION_REQUIRED": "MODEL_VERIFICATION_REQUIRED",
    "INSUFFICIENT_BALANCE": "INSUFFICIENT_BALANCE",
    "RATE_LIMITED": "RATE_LIMIT",
    "TRANSPORT_ERROR": "TRANSPORT_ERROR",
    "API_ERROR": "MODEL_ERROR",
    "HTTP_REDIRECT": "MODEL_ERROR",
    "SERVER_ERROR": "MODEL_ERROR",
    "WORKER_ERROR": "MODEL_ERROR",
    "BUDGET_ERROR": "MODEL_ERROR",
}


@dataclass
class _Group:
    now: int
    facts: list = field(default_factory=list)
    hits: list = field(default_factory=list)
    conditions: list = field(default_factory=list)
    samples: list = field(default_factory=list)
    control: str | None = None
    revoke_increases: bool = False

    def append(self, source, kind, payload, stamp=None):
        self.facts.append((source, kind, payload, stamp))


class LiveSession(Session):
    """Keep one receive millisecond open. Only this actor touches the market or paper state.

    The collector and timer both call pulse before adding to the current group. A reply
    can never be timestamped earlier than its first observation on the actor thread.
    """

    def __init__(
        self,
        store,
        worker,
        *,
        start_ms,
        payload,
        news=None,
        calendar_path=None,
        texts=None,
        model="mock",
        timeout_ms=DEFAULT_TIMEOUT_MS,
        policy=None,
        wake_policy=None,
        clock=None,
        resume=False,
        binding=None,
        trader="proactive",
        allow_mock=False,
        recovery_close=None,
        plan_mode=False,
        wave_mode=None,
    ):
        if payload.get("strategy"):
            # Init is immutable. The current preset can have changed in a
            # subsequent StrategyChanged event on this same account.
            active = store.state.config.strategy if resume and store.state else payload["strategy"]
            check(trader in ("proactive", active), "STRATEGY_MISMATCH")
            trader = active
        self.trader = trader
        self.binding = dict(binding or {})
        check(
            self.binding.keys() <= {"model_name", "currency", "thinking", "budget_id"},
            "INVALID_BINDING",
        )
        cp = continuation.checkpoint(
            store,
            resume=resume,
            start_ms=start_ms,
            payload=payload,
            model=model,
            binding=self.binding,
            allow_mock=allow_mock,
        )
        check(payload.get("execution_version") == 2, "PROTOCOL_VERSION")
        initial = (
            next(store.history())[0]
            if resume
            else Event.parse(
                dict(
                    kind="Init",
                    event_id="paper-init",
                    seq=1,
                    recv_ms=start_ms,
                    payload=deepcopy(payload),
                )
            )
        )
        market_policy, wake_policy, session_id = continuation.settings(cp, policy, wake_policy)
        check(
            payload["stale_ms"]
            <= min(market_policy.book_ms, market_policy.trade_ms, market_policy.context_ms),
            "SCRIPT_STALENESS_EXCEEDS_MARKET_POLICY",
        )
        scenario = Scenario(initial, model, Limits(), 300_000, [], {})
        if texts is None:
            texts = Texts.read(trader=trader, saved_style=cp["style"] if cp else None)
        if payload.get("strategy"):
            check(not cp or cp["runtime"]["trader"] == trader, "STRATEGY_MISMATCH")
            check(
                texts.system == Texts.read(trader=trader, saved_style=texts.style).system,
                "STRATEGY_MISMATCH",
            )
        self.review = cp["runtime"].get("review", {}) if cp else {}
        if cp and texts.style == cp["style"] and payload.get("strategy"):
            texts = continuation.upgrade_seed(texts, trader, self.review)
        self.legacy_news = cp["runtime"].get("legacy_news") if cp else None
        self.totals = cp["runtime"].get("totals") if cp else None
        self.performance = cp["runtime"].get("performance") if cp else None
        self.review_vote = None
        self.observations = cp["runtime"].get("observations", {}) if cp else {}
        if cp and texts.style != cp["style"]:
            self.review = dict(processed_end_ms=self.review.get("processed_end_ms", -1))
        self.pending_review = None
        self.review_cancel = ThreadEvent()
        self.control_epoch = cp["runtime"].get("control_epoch", 0) if cp else 0
        self.strategy_state = cp["runtime"].get("strategy_state") if cp else None
        self.stop_flattened = cp["runtime"].get("stop_flattened", False) if cp else False
        self.handoff = None
        self.paused_since = cp["runtime"].get("paused_since") if cp else None
        # One receipt bridges the journal commit and the separate mailbox
        # acknowledgement. On restart a latched exit needs quotes, not a retry
        # of the operator request against the now-changed account version.
        self.manual = cp["runtime"].get("manual") if cp else None
        self.control_pending = None
        if self.manual and self.manual["status"] == "PENDING":
            self.control_pending = self.manual["action"]
        self._control_deadline = 0
        # In-memory hint for the reviewer's empty-window cache only. Both are
        # rebuilt on resume. The paper ledger remains the decision authority.
        self.last_accepted_ms = None
        self.text_digest = continuation.texts_digest(texts)
        recorder = Recorder(
            None,
            texts=texts,
            session=session_id,
            timeout_ms=integer(timeout_ms, minimum=1),
        )
        super().__init__(
            store,
            SimpleNamespace(policy=market_policy),
            scenario,
            recorder,
            wake_policy,
            "live",
            calendar_path=calendar_path,
            calendar_start_ms=start_ms,
        )
        self.worker = worker
        self._clock = clock
        self.starting = True
        self.deferred = False
        self._resume_reason = "RECOVERY"
        self._quote_wake = None
        self._recheck = None
        self.closing = self.failed = False
        self.paused_until = 0
        self._now = start_ms
        self._group = _Group(start_ms)
        self._latest = {}
        self._cancel = None
        self._late = None
        self._change = self._next_worker = None
        self.protection_only = False
        self.supervised_model = False
        self.credential_ref = None
        self.rejected_credential = cp["runtime"].get("rejected_credential") if cp else None
        self.auth_failure_ms = None
        self.call_alert = self.balance_alert = None
        self._warm_until = 0
        self._risk_change = None
        self._contract_change = None
        self._contract_checked_ms = None
        self._fenced = False
        self.stopping = False
        self.resumed_ms = self.restarts = self.revision = self.stalls = 0
        saved_clock = cp["runtime"].get("plan_clock") if cp else None
        held = store.state.plan if cp else None
        # A resume option must not replace a committed scheduler, even while
        # flat. A prior owner may still have a paid call or control in flight.
        if cp and plan_mode and saved_clock is None and not (held and held.mandate):
            raise ValueError("OFFLINE_PLAN_SWITCH_REQUIRED")
        self.plan_run = None
        if plan_mode or saved_clock is not None or (held and held.mandate):
            check(payload.get("strategy") and (not held or held.mandate), "PLAN_MODE_UNAVAILABLE")
            offline = model == "mock" and not isinstance(worker, Worker)
            self.plan_run = PlanRun(saved_clock, offline=offline, wave_mode=wave_mode)
        else:
            check(wave_mode in (None, "OFF"), "WAVE_REQUIRES_PLAN_MODE")
        if cp:
            continuation.restore_boundary(self, cp, start_ms, recovery_close=recovery_close)

    def set_contract_tiers(self, tiers, recv_ms):
        """Queue a changed HL schedule, never backdate it into a buffered cut."""
        cfg = self.state.config if self.state else Config.initial(self.scenario.initial.payload)[0]
        if not cfg.strategy:
            return
        changed = Config.parse(vars(cfg) | dict(tiers=tiers))
        self._contract_checked_ms = integer(recv_ms)
        self._contract_change = None if changed.tiers == cfg.tiers else (recv_ms, changed.tiers)

    def set_risk_profiles(self, profiles):
        """Stage only the latest persisted profile for this actor's active style."""
        config = (
            self.state.config
            if self.state is not None
            else Config.initial(self.scenario.initial.payload)[0]
        )
        self._risk_change = risk_change(config, profiles)
        if self.state and self._risk_ready() and not self._group and self._now > self.state.now:
            self._group = _Group(self._now)

    def _risk_ready(self):
        if not self._risk_change or self.stopping or self.closing or self._fenced:
            return False
        state = self.state
        # Unfilled entries still belong to the old round. Let all of them,
        # including cancellation races and late receipts, settle first.
        return state is None or not (
            state.plan or state.account.qty or state.receipts or state.frozen or state.next_config
            or state.live()
        )

    def _sync_entry_settings(self):
        settings = getattr(self, "settings", None)
        if settings is None or settings.sync_for_entry():
            return True
        # Drop only unapplied changes. The watcher will re-stage them on
        # recovery. Leaving them queued would journal a retry every pulse.
        self._risk_change = None
        return False

    def _restore(self, cp):
        # Session restores script inputs from its archive. Live memory starts
        # cold, with monotonic cursors continuing at the committed checkpoint.
        model, texts = self.model, self.recorder.texts
        self._restore_state(cp)
        old_news = cp["runtime"].get("news")
        if old_news is not None or self.recorder.previous.news:
            self.legacy_news = dict(acknowledged=self.recorder.previous.news, reader=old_news)
            self.recorder.previous = replace(self.recorder.previous, news=0)
        self.model, self.recorder.texts = model, texts
        self.market.seq = self.feed.cursor = integer(cp["cursor"])
        self.orphan = cp["in_flight"]
        for _, entry in self.store.decision_log(after_batch=self.recorder.previous.batch):
            # The original deferred cut already recorded this observation.
            if "quote_wake_ms" in entry:
                continue
            for key in ("wake", "deferred", "suppressed"):
                if key in entry:
                    self._remember(entry[key])

    def request_stop(self):
        """Revoke authority immediately. Permit final collector gaps until close()."""
        self.stopping = True
        self.review_cancel.set()
        self._withdraw()

    def wait_for_history(self, now):
        """Bound only the first flat decision. Never delay a control or an existing plan."""
        if not self.state or (not self.state.plan and not self.state.account.qty):
            self._warm_until = now + 5000

    def _warming(self, now):
        return now < self._warm_until and not (self.state and self.state.plan)

    def suspend_model(self, reason):
        """Fence uncommitted authority without modifying the user's pause/stop intent."""
        if self.protection_only:
            return
        self.protection_only = True
        self.review_cancel.set()
        self.recorder.review_gate = self.review_vote = self.pending_review = None
        self.alarm = None
        self._withdraw()
        if self.pending:
            self.pending.reason = reason
        if not self._group:
            self._group = _Group(self._now)
        self._group.revoke_increases = True
        if hasattr(self, "settings"):
            self.settings.model_changed()
        diagnostics.emit("MODEL_PROTECTION_ONLY", "WARNING", reason=reason, time_ms=self._now)

    def control(self, action, now, *, request=None):
        """Fence replies now, commit the operator action at the open receive cut.

        Process shutdown (request_stop) must not be used for flattening. The
        actor continues consuming quotes and timers until the ledger is flat.
        """
        check(action in _CONTROL, "INVALID_CONTROL")
        if action in MANUAL_ACTIONS:
            check(
                isinstance(request, dict) and request.get("action") == _CONTROL[action],
                "INVALID_CONTROL",
            )
            validate_manual(request)
        else:
            check(request is None, "INVALID_CONTROL")
        check(not self.stopping and not self.failed and not self.closing, "SESSION_CLOSED")
        check(not self.control_pending, "CONTROL_BUSY")
        if self.state:
            check(self.state.mode != "STOPPING" or action in ("stop", "switch"), "FLATTEN_IN_PROGRESS")
            check(
                self.state.mode != "STOPPED" or action in ("start", "stop", "switch"), "SESSION_STOPPED"
            )
        check(integer(now) >= self._now, "LIVE_CLOCK_REVERSED")
        # Do not allow a previous group whose response was just collected to
        # cross this boundary. Workers may already be outside the event loop.
        self.review_cancel.set()
        self._fenced = True
        try:
            self._withdraw()
            self.pulse(now)
        finally:
            self._fenced = False
        self.review_cancel = ThreadEvent()
        self.control_epoch += 1
        self.recorder.review_gate = self.review_vote = self.pending_review = None
        self.control_pending = action
        self.manual = dict(action=action, request=dict(request), status="PENDING") if request else None
        self._control_deadline = now + _RESUME_WAIT_MS
        if not self._group:
            self._group = _Group(now)
        self._group.control = action

    @property
    def switching(self):
        return self._change is not None or self._next_worker is not None

    def handover(self, worker, *, model, timeout_ms, binding, revision, now):
        """Stage a validated operator selection at a receive-time boundary."""
        check(not self.plan_run or not self.plan_run.clock.baseline, "BASELINE_LOCKED")
        check(not self.stopping and not self._next_worker and not self._change, "HANDOVER_BUSY")
        check(integer(revision, minimum=1) > self.revision, "STALE_HANDOVER")
        check(
            set(binding) <= {"budget_id", "model_name", "thinking", "currency"}
            and binding.get("budget_id") == self.binding.get("budget_id"),
            "BUDGET_IDENTITY_MISMATCH",
        )
        integer(timeout_ms, minimum=1)
        check(not self.closing and not self.failed, "SESSION_CLOSED")
        check(integer(now) >= self._now, "LIVE_CLOCK_REVERSED")
        # Even a reply already polled into the still-open group has no
        # authority until commit. Fence that group before advancing it.
        self._fenced = True
        try:
            self._withdraw()
            self.pulse(now)
        finally:
            self._fenced = False
        self._change = dict(model=model, timeout_ms=timeout_ms, binding=dict(binding), revision=revision)
        self._next_worker = worker
        if not self._group:
            self._group = _Group(now)
        if self.state and any(o.trigger for o in self.state.live()):
            # A conditional entry is still a local mandate of the old model.
            # Fence even a triggered IOC before same-cut arrival timers run.
            self._group.revoke_increases = True

    def _apply_change(self, now):
        change = self._change
        self.handoff = recovery.handoff(self.state, "MODEL", previous=self.handoff)
        self.recorder.review_gate = self.review_vote = self.pending_review = None
        previous = continuation.signature(self)
        self.model = change["model"]
        self.binding = change["binding"]
        self.revision = change["revision"]
        self.recorder.timeout_ms = change["timeout_ms"]
        self.log["transition"] = dict(
            kind="HANDOVER",
            at_ms=now,
            previous=previous,
            current=continuation.signature(self),
            revision=self.revision,
        )
        self.starting, self.deferred, self._resume_reason = False, True, "HANDOVER"
        self.paused_until = 0
        self.alarm = None
        self._change = None

    def add(self, row):
        self.pulse(row["recv_ms"])
        # A feed may reuse mutable buffers after emit() returns.
        row = dict(deepcopy(row), seq=self.market.seq + 1)
        row.setdefault("exchange_ms", None)
        if not self._group:
            self._group = _Group(self._now)
        group = self._group
        hits, conditions = self.feed.ingest([row], self.watch, group.append, samples=group.samples, state=self.state)
        if self.plan_run and self.plan_run.waves:
            self.plan_run.waves.observe(self.market, row, self.feed.last_rejection)
        if (
            self._warm_until and row["venue"] == "hl" and row["kind"] == "gap"
            and row["payload"].get("stream") == "history" and not row["payload"].get("active")
            and not self.feed.last_rejection
        ):
            self._warm_until = 0
        group.hits.extend(hits)
        group.conditions.extend(conditions)
        return self.feed.last_rejection, self.feed.last_observations

    def flush(self):
        # collect() can call this before the last same-ms packet or shutdown.
        # Only pulse and close advance the receive boundary.
        pass

    def report(self):
        return dict(rows=self.feed.cursor, requests=self.index)

    def pulse(self, now):
        check(not self.closing and not self.failed, "SESSION_CLOSED")
        check(integer(now) >= self._now, "LIVE_CLOCK_REVERSED")
        if now > self._now:
            if self._stalled(now):
                self._recover_stall(now)
            else:
                self._advance(now)
            self._now = now
            if self.control_pending in ("start", "resume") and now >= self._control_deadline:
                # No quote may have arrived at all. Never auto-start later
                # after the operator has already seen a failed request.
                self.control_pending = None
                self.deferred = self.state.manage_paused
            elif not self._group and (
                self._can_retry_control(now) or self._risk_ready() or self._contract_change
                or (self._warm_until and now >= self._warm_until)
            ):
                # Cancellation can finish on a timer with no packet following it.
                self._group = _Group(now)
            if now >= self._warm_until:
                self._warm_until = 0
        if self.worker.busy and (done := self.worker.poll()) is not None:
            if not self._group:
                self._group = _Group(now)
            d = self.pending
            if d and done.request_id == d.command["command_id"]:
                # The previous group might have taken time to commit. Do not
                # backdate a completion to the beginning of a slow pulse.
                d.response = max(now, self._clock()) if self._clock else now
                d.fixture = dict(status=done.status, receipt=done.receipt, choice=done.choice)
                if describe(done.field_issue):
                    d.fixture["field_issue"] = done.field_issue
                if (self.supervised_model and not self.switching
                        and done.status in ("AUTH_ERROR", "MISSING_OR_INVALID_KEY")):
                    self.auth_failure_ms = now
                    if self.credential_ref:
                        # Commit the rejection with the decision. The separate
                        # account receipt may be updated after a process restart.
                        self.rejected_credential = dict(ref=self.credential_ref, at=now)
                    self.suspend_model(done.status)
            else:
                # A superseded call may still have incurred a charge. Keep only its
                # identity here. Export reconciles costs from the separate ledger.
                self._late = done
                diagnostics.emit(
                    "LATE_COMPLETION",
                    "WARNING",
                    command_id=done.request_id,
                    time_ms=now,
                    status=done.status,
                )

    def _stalled(self, now):
        # In live mode a separate pulse runs even on a silent market. If that
        # pulse also vanished, never run elapsed timers against pre-sleep quotes.
        return self._clock is not None and now - self._now > self.feed.stale_ms

    def _recover_stall(self, now):
        fenced, self._fenced = self._fenced, True
        try:
            self._withdraw()
            if self._group:
                self._commit(self._group)
            cp = self.store.decision_checkpoint()
            if self.pending:
                self.recorder.gate.discard(self.pending.ticket)
                self.pending = None
                self._recheck = None
                self.orphan = cp["in_flight"]
            hl_lot = self.market.venues["hl"].trade_lot
            self.market = self.feed.market = Market(self.market.policy)
            if self.plan_run and self.plan_run.waves:
                from .wave_input import WaveInput
                self.plan_run.waves = WaveInput()
            self.feed.reset_reference()
            self.market.seq = self.feed.cursor
            self.market.venues["hl"].trade_lot = hl_lot
            self._latest.clear()
            self._group = _Group(now)
            continuation.restore_boundary(self, cp, now, stalled=True)
        except BaseException as exc:
            self.failed = True
            diagnostics.failure("STALL_RECOVERY_FAILED", exc, time_ms=now)
            raise
        finally:
            self._fenced = fenced

    def _advance(self, until):
        if self._group:
            self._commit(self._group)
            self._group = None
        while (due := self._timer()) is not None and due < until:
            check(due > self.state.now, "SESSION_TIMER_STALLED")
            # A just-in-time settings refresh is already inside this cut, so
            # set_risk_profiles must not enqueue a second group at the old clock.
            self._group = _Group(due)
            self._commit(self._group)
            self._group = None

    def _response_due(self):
        if self.pending and self.pending.book_wait_until is not None:
            return self.pending.book_wait_until
        return super()._response_due()

    def _timer(self):
        due = super()._timer()
        if self.plan_run:
            clock = self.plan_run.clock
            return min((t for t in (due, clock.next_due_ms, clock.cadence.probe, clock.freeze_at)
                        if t is not None), default=None)
        return due

    def _ready(self, now):
        hl = self.market.venues["hl"]
        return (
            hl.can_quote(now)
            and hl.fresh("mark", now)
            and all(0 <= now - hl.stamps[key].at <= self.feed.stale_ms for key in ("book", "mark"))
        )

    def _can_retry_control(self, now):
        return (
            self.control_pending in ("start", "resume")
            and not self.stopping
            and now < self._control_deadline
            and self._ready(now)
            and not any(o.status == "CANCEL_PENDING" for o in self.state.live())
        )

    def _settle_manual(self, state, records):
        """Keep model authority fenced until this exact target is terminal."""
        if any(row["kind"] == "MANUAL_REJECTED" for row in records):
            self.manual["status"] = "STALE"
        elif self.control_pending == "close":
            if state.plan or state.account.qty or state.live() or state.receipts:
                return False
            self.manual["status"] = "DONE"
        else:
            oid = self.manual["request"]["order_id"]
            order = state.orders[oid]
            if order.active or oid in state.receipts:
                return False
            self.manual["status"] = "DONE" if order.canceled else "FILLED"
        return True

    def _facts(self, group):
        # With no round there are no maker queues, fills, stops or exposure to
        # replay. Project the latest quotes at a decision/timer cut, preserving
        # their ORIGINAL age. All raw updates still enter the in-memory Market.
        active = self.state.plan if self.state else "position" in self.scenario.initial.payload
        if active:
            return group.facts
        evidence = []
        for source, kind, payload, stamp in group.facts:
            if kind in ("Book", "Mark", "Trade"):
                # Re-insert to retain the relative order of the last three observations.
                self._latest.pop(kind, None)
                self._latest[kind] = source, kind, payload, group.now if stamp is None else stamp
            else:
                if kind == "Gap" and payload["active"]:
                    self._latest.pop(payload["stream"], None)
                evidence.append((source, kind, payload, stamp))
        return evidence

    def _commit(self, group):
        now = group.now
        try:
            self._tick(group)
            # No network, worker delivery or task cancellation during a paper
            # transaction. Failure to commit permanently poisons this actor.
            if self._cancel:
                self.worker.supersede(self._cancel)
                self._cancel = None
            if self._next_worker is not None and not self.worker.busy and self._change is None:
                self.worker.close()
                self.worker, self._next_worker = self._next_worker, None
                if self.protection_only or self.supervised_model:
                    was_offline = self.protection_only
                    self.protection_only = False
                    self.auth_failure_ms = None
                    self.rejected_credential = None
                    self.call_alert = self.balance_alert = None
                    self.review_cancel.set()
                    self.review_cancel = ThreadEvent()
                    self.settings.model_changed()
                    if was_offline:
                        self.deferred = self.state.mode == "RUNNING" or self.state.manage_paused
            if "transition" in self.log:
                diagnostics.emit(
                    "MODEL_HANDOVER",
                    model=self.model,
                    time_ms=now,
                    batch=self.store.last_batch,
                    in_flight=self.worker.busy,
                )
            if "request_id" in self.log:
                frame = self.log["frame"]
                if frame.get("wave", {}).get("mode") == "RECORD":
                    # This arm must be indistinguishable from OFF to the model stub too.
                    frame = {key: value for key, value in frame.items() if key != "wave"}
                check(
                    self.worker.submit(frame, deadline_ms=self.pending.deadline),
                    "WORKER_NOT_AVAILABLE",
                )
        except BaseException as exc:
            self.failed = True
            self._withdraw()
            diagnostics.failure("LIVE_BATCH_FAILED", exc, time_ms=now, cursor=self.feed.cursor)
            raise

    def _tick(self, group):
        now = group.now
        self.log = {}
        if group.samples:
            self.log["lead_lag"] = group.samples
        first = self.state is None
        # Capture raw public facts before _facts drops most flat-account ticks.
        # Only a completed observation can require an additional journal cut.
        self.exit_tracker.advance(now, group.facts)
        self.cooldown.observe(self.market, now, hits=group.hits, facts=group.facts)
        if self.plan_run:
            self.plan_run.track(group.facts)
        facts = self._facts(group)
        if self.plan_run and self.plan_run.clock.freeze_at == now:
            facts.append(("horizon", "Control", dict(action="REVIEW_EXPIRED",
                                                      plan_id=self.plan_run.clock.held), None))
        risk_ready = self._risk_ready()
        ready = self._ready(now)
        action = group.control
        if self.protection_only and self.control_pending in ("start", "resume"):
            # Key revocation can race an accepted command waiting for fresh quotes.
            self.control_pending = action = None
        if not action and self._can_retry_control(now):
            action = self.control_pending
        apply_contract = (
            self._contract_change is not None and now >= self._contract_change[0]
            and action not in MANUAL_ACTIONS and not self._fenced and not self.stopping
        )
        due = self._response_due() == now or bool(
            self.pending and self.pending.book_wait_until is not None and ready
        )
        can_resume = (
            ready
            and not self.protection_only
            and not self._warming(now)
            and not self.control_pending
            and (first or self.state.mode == "RUNNING" or self.state.manage_paused)
            and (self.starting or self.deferred)
            and in_transit_until(self.state) is None
            and not self.worker.busy
            and not self.stopping
            and not self._change
            and not self._fenced
        )
        external = self._calendar_poll(now)
        if can_resume and self._quote_wake is None:
            external.append(dict(reason="STARTUP" if self.starting else self._resume_reason, at_ms=now))
        if self.alarm and self.alarm[0] == now:
            external.append(dict(reason=self.alarm[1], at_ms=now))
            self.alarm = None
        if self._late:
            self.log["late_request_id"] = self._late.request_id
            if self._late.receipt:
                self.log["late_receipt"] = dict(
                    command_id=self._late.request_id, **billing_fields(self._late.receipt)
                )
            self._late = None

        if not (
            first
            or can_resume
            or risk_ready
            or apply_contract
            or group.revoke_increases
            or action
            or facts
            or external
            or group.conditions
            or self.scheduler.idle_watch_changed(self.market, now, self.feed.stale_ms)
            or priority(group.hits, state=self.state) != "context"
            or now == self.scheduler.next_due_ms
            or (self.plan_run and now in (self.plan_run.clock.next_due_ms, self.plan_run.clock.cadence.probe))
            or due
            or self._change
            or (self.stopping and self.pending)
            or self.log
            or self.exit_tracker.results
            or self.cooldown.dirty
            or self.closing
            or any(t[0] == now for t in self.state.timers.values())
        ):
            return
        # Refresh only on a committed flat cut, after dropping ordinary feed
        # packets. A save can land after worker.poll() but before admission.
        entry_settings_ok = True
        if (first or not self.state.plan) and not (self.stopping or self._fenced):
            entry_settings_ok = self._sync_entry_settings()
            risk_ready = entry_settings_ok and self._risk_ready()
        apply_risk = risk_ready and self.pending is None
        if apply_risk:
            facts.insert(0, ("risk", "ConfigChanged", self._risk_change, None))
        if apply_contract:
            facts.insert(0, ("hl_tiers", "ConfigChanged", dict(contract_tiers=self._contract_change[1]), None))
        batch = [self.scenario.initial] if first else []
        seq = 0 if first else self.state.seq
        for source, kind, payload, stamp in self._latest.values():
            if 0 <= now - stamp <= self.feed.stale_ms:
                facts.append((source, kind, payload, stamp))
        self._latest.clear()
        if action:
            payload = (
                self.manual["request"] if action in MANUAL_ACTIONS else dict(action=_CONTROL[action])
            )
            facts.append(("control", "Control", payload, None))
        if group.revoke_increases:
            # Keep genuine market changes ahead of manual version checks, but
            # never let an internal model fence supersede a same-cut exit.
            facts.append(("model", "Control", dict(action="MODEL_OFFLINE"), None))
        if not batch and not facts:
            facts.append(("tick", "Clock", {}, None))
        for source, kind, payload, stamp in facts:
            number = seq + len(batch) + 1
            batch.append(Event(f"{source}:{number}", number, now, kind, payload, stamp))

        if self.pending and self.protection_only:
            self.pending.reason = self.pending.reason or "STALE_REQUEST"
        elif self.pending and (self.control_pending or self._change or self.stopping or self._fenced):
            self._admit(batch, group, external)
        elif self.pending and not entry_settings_ok:
            self.pending.reason = "SETTINGS_UNAVAILABLE"
        elif self.pending and risk_ready:
            # An older flat reply cannot open a new round under retired limits.
            # Retire it at this cut, then commit the settings at the next cut.
            self.pending.reason = "RISK_PROFILE_CHANGED"
        elif (self.pending and self.plan_run and self.plan_run.exchange
              and any(event["reason"].startswith("CALENDAR_") for event in external)):
            # An in-flight entry proposal predates this risk notice. Retire it
            # even when the model reply arrives on the same cut.
            self.pending.reason = "STALE_REQUEST"
        elif self.pending and due:
            self._admit(batch, group, external)

        def stage(state, records):
            before, self.state = self.state, state
            if apply_risk:
                self._risk_change = None
            if apply_contract:
                self._contract_change = None
            if state.mode in ("STOPPING", "STOPPED"):
                if (before and before.account.qty) or state.account.qty:
                    self.stop_flattened = True
            else:
                self.stop_flattened = False
            _observe(self.rounds, before, state, records)
            self._update_cooldown(state, records)
            if self.pending:
                d = self.pending
                if not d.reason and d.outcome != "SUBMITTED":
                    d.reason = self._recheck.observe(d, before, state, records, batch)
                    if not d.reason and d.market_gap and d.book_wait_until is not None:
                        d.reason = "MARKET_GAP"
                if d.reason or d.outcome == "SUBMITTED":
                    self._finish(records, group.conditions)
            self._exit_evidence(before, state, group.facts, records)
            if self._retire_exit_retry(state, external) and self._resume_reason == "RETRY":
                self.deferred = False
                self._resume_reason = "RECOVERY"
            if self._change and not self.stopping:
                self._apply_change(now)
                external.append(dict(reason="HANDOVER", at_ms=now))
            manual = self.control_pending in MANUAL_ACTIONS
            if action or manual:
                self.alarm = None
                if action == "pause" and state.mode == "PAUSED":
                    self.paused_since = now
                    self.handoff = recovery.handoff(state, "PAUSE", previous=self.handoff)
                elif action == "resume" and state.mode == "RUNNING":
                    self.handoff = recovery.handoff(
                        state, "RESUME", since=self.paused_since, previous=self.handoff
                    )
                    self.paused_since = None
                elif action in ("stop", "switch"):
                    self.paused_since = None
                finished = (
                    self._settle_manual(state, records)
                    if manual
                    else (
                        action not in ("start", "resume")
                        or state.mode == "RUNNING"
                        or state.frozen
                        or state.receipts
                    )
                )
                if finished:
                    self.control_pending = None
                    if state.mode == "RUNNING" or state.manage_paused:
                        self._resume_reason = "RECOVERY"
                        external.append(dict(reason="RECOVERY", at_ms=now))
            elif state.manage_paused and before and not before.manage_paused:
                # A partial maker fill can beat its PAUSE cancellation. Such an
                # order is no longer resting, so no fill-stall alarm will fire.
                external.append(dict(reason="RECOVERY", at_ms=now))
            if self.plan_run:
                self.plan_run.stage(self, before, records, external, entry_settings_ok)
                return self._checkpoint(), self.log
            request = self.scheduler.observe(
                state, records, group.hits, conditions=group.conditions, external=external,
                market=self.market,
            )
            if request and self.pending and self._recheck.absorbs(request):
                # The new passive fill can only narrow the outstanding
                # ticket to a full exit. Preserve its evidence for the
                # follow-up if the pending answer cannot do that.
                self._remember(request)
                self.log.update(deferred=request, deferred_reason="EXIT_REVALIDATION")
                request = None
            if self._quote_wake is not None and (request or can_resume):
                delayed, self._quote_wake = self._quote_wake, None
                if request:
                    # A newer fill, control or calendar event takes precedence.
                    self._remember(delayed)
                else:
                    # The scheduler already consumed this reservation. Keep its
                    # observations but capture a completely fresh decision frame.
                    self.log["quote_wake_ms"] = delayed["at_ms"]
                    request = dict(delayed, at_ms=now, account_version=state.version,
                                   config_version=state.config_version)
            if (not request and self.scheduler.fill_review_pending
                    and self.log.get("result", {}).get("reason") == "STALE_REQUEST"):
                # The expired response cannot execute. Let the receipt window
                # take a fresh snapshot instead of retrying on every fragment.
                self.deferred = False
                # A full exit before that cut drops the position-only timer.
                self.alarm = (integer(now + self.policy.default_minutes * 60000), "RECOVERY")
            if self.control_pending or not (state.mode == "RUNNING" or state.manage_paused):
                self.starting = self.deferred = False
                self.alarm = None
                self.watch.replace(dict(conditions=[]), self.feed.cursor)
                self.scheduler.disarm()
            elif request and not self.stopping:
                if self.pending:
                    self.pending.reason = "STALE_REQUEST"
                    self._finish(records, group.conditions)
                # An exit or cancellation may have settled the previous plan
                # in this very batch. Do not issue a new prompt on old limits.
                current = entry_settings_ok
                if before and before.plan and idle_account(state):
                    current = self._sync_entry_settings()
                self._dispatch(request, entry_settings_ok=current)
            return self._checkpoint(), self.log

        self.store.apply_group(batch, stage=stage)

    def _admit(self, batch, group, external):
        d = self.pending
        now = group.now
        if self.stopping:
            d.reason = "INTERRUPTED"
        elif self._change or self._fenced or self.control_pending:
            d.reason = "STALE_REQUEST"
        elif now >= d.deadline:
            # The second planning turn shares the shorter, original deadline.
            if self.plan_run and d.deadline < d.ticket.frame.facts["protocol"]["deadline_ms"]:
                d.reason = "REPLY_TIMEOUT"
            else:
                d.reason = self.recorder.gate.expire(d.ticket, now=now)
        elif d.fixture.get("status") != "CANDIDATE":
            d.reason = d.fixture["status"]
            if issue := d.fixture.get("field_issue"):
                d.notes["field_issue"] = issue
        else:
            observed, records = self.store.preview(batch)
            newer = None if self.plan_run else deepcopy(self.scheduler).observe(
                observed, records, group.hits, conditions=group.conditions, external=external,
                market=self.market,
            )
            scope = self._recheck
            d.reason = scope.observe(d, self.state, observed, records, batch)
            if newer and not scope.absorbs(newer):
                d.reason = "STALE_REQUEST"
            if d.reason:
                return
            if scope.causes:
                if scope.exit_only:
                    plan = observed.plan
                    if (plan.exit_book_after_ms is not None or observed.gaps
                            or not self._ready(now)):
                        if d.book_wait_until is None:
                            d.book_wait_until = min(now + _NEXT_BOOK_MS, d.deadline)
                        if now < d.book_wait_until:
                            return
                        d.reason = "MARKET_GAP" if observed.gaps else "STALE_EXECUTION"
                        return
                if observed.version != self.state.version:
                    # Commands at this millisecond would run before timer
                    # effects and the ledger version increment. Commit the
                    # fills first, never forge a lower expected version.
                    d.book_wait_until = now + 1
                    return
            # Peek only to decide whether to await a replacement quote. The
            # one-shot gate still validates the original response on admission.
            idle = idle_account(observed)
            protocol = d.ticket.frame.facts["protocol"]
            used = self.market.venues["hl"].book_used
            if (idle and (d.market_gap or used)) or (used and protocol.get("market_close")):
                try:
                    read = proposal_json if self.plan_run and self.plan_run.exchange else load_json
                    proposal = read(d.fixture["choice"]["message"]["content"])
                except (KeyError, TypeError, ValueError, RecursionError):
                    proposal = None
                if isinstance(proposal, dict) and (
                        (idle and proposal.get("action") == "OPEN")
                        or (proposal.get("action") == "CLOSE" and proposal.get("execution") == "MARKET")):
                    if d.market_gap:
                        d.reason = "MARKET_GAP"
                        return
                    ttl = effective_ttl_ms(protocol, proposal)
                    hl = self.market.venues["hl"]
                    if (d.book_wait_until is None and type(ttl) is int
                            and "Book" not in observed.gaps and hl.fresh("book", now)
                            and 0 <= now - hl.stamps["book"].at <= self.feed.stale_ms
                            and observed.fresh("Mark") and hl.fresh("mark", now)):
                        # A public trade can consume the displayed best level
                        # between thinking and admission. Wait for new depth,
                        # never extend either the AI's TTL or the model deadline.
                        until = min(now + _NEXT_BOOK_MS, d.deadline - 1, d.at + ttl - 1)
                        if until > now:
                            d.book_wait_until = until
                            return
            if self.plan_run and self.plan_run.exchange:
                self.plan_run.receive(self, d, observed, self.market.snapshot(now), now)
                if d.outcome == "SUBMITTED":
                    return
            else:
                d.receive(self.recorder.gate, observed, self.market.snapshot(now), superseded=False,
                          exit_only=scope.exit_only, idle_wait_only=scope.idle_wait_only)
            self._check_increase(d, records)
            if not d.reason:
                if d.market_gap and d.command["action"] != "WAIT":
                    d.reason = "MARKET_GAP"
                    return
                # The group remains open until a subsequent pulse. Physical
                # expiry can win even when the event timestamp is still valid.
                admission = max(now, self._clock()) if self._clock else now
                if admission >= d.deadline:
                    d.reason = "REPLY_TIMEOUT"
                    return
                if admission >= d.command["valid_until_ms"]:
                    d.reason = "EXPIRED"
                    return
                if scope.causes and not self._ready(admission):
                    d.reason = "STALE_EXECUTION"
                    return
                action = d.command["action"]
                if increases(d.command, observed) and not self._ready(admission):
                    d.reason = "STALE_EXECUTION"
                    return
                if "trigger" in d.command and admission - observed.trade_ms > self.feed.stale_ms:
                    d.reason = "STALE_EXECUTION"
                    return
                needs_mark = (
                    action == "PROTECT" or "stop_mark_px" in d.command
                    or d.command.get("trim") is not None
                )
                if needs_mark and admission - observed.mark_ms > self.feed.stale_ms:
                    d.reason = "STALE_EXECUTION"
                    return
                if (action in ("CLOSE", "REDUCE") or d.command.get("replace") or d.command.get("reduce")) and admission - observed.book_ms > self.feed.stale_ms:
                    d.reason = "STALE_EXECUTION"
                    return
                if scope.causes:
                    scope.audit(observed)
                seq = batch[-1].seq + 1
                batch.append(Event(f"response:{seq}", seq, now, "Command", d.command))
                d.outcome = "SUBMITTED"

    def _handoff_note(self):
        note = recovery.handoff_note(self.handoff, self.state)
        checked = self._contract_checked_ms
        if self.state.config.strategy and (
            checked is None or not 0 <= self.state.now - checked <= 6 * 3600_000
            or self._contract_change
        ):
            return (note + "\n" if note else "") + "HL分档待刷新，沿用账本或BTC模拟预设，强平估值仅供参考"
        return note

    def _dispatch(self, request, *, entry_settings_ok=True):
        now = self.state.now
        # The crossing is already captured. Even if the worker or HL is not
        # ready yet, a second tick cannot consume the same decision twice.
        self.watch.begin_review(request, self.feed.cursor)
        if self.protection_only or self._warming(now):
            self.starting = False
            self.deferred = True
            self._remember(request)
            self.log["deferred"] = request
            self.log["deferred_reason"] = "MODEL_OFFLINE" if self.protection_only else "HISTORY_WARMUP"
            return
        self._warm_until = 0
        if self._quiet(request):
            self.starting = self.deferred = False
            return
        if not entry_settings_ok and idle_account(self.state):
            # No paid retry loop or new risk on an unreadable preferences file.
            self._remember(request)
            self.log.update(deferred=request, deferred_reason="SETTINGS_UNAVAILABLE")
            self.starting = self.deferred = False
            self.alarm = (integer(now + self.policy.default_minutes * 60000), "RECOVERY")
            return
        blocked = None
        if self._fenced:
            blocked = "FENCED"
        elif self._risk_ready():
            # The last fill/receipt may have ended the previous round in
            # this very batch. Avoid one prompt with the previous limits.
            blocked = "RISK_CHANGE_PENDING"
        elif self.worker.busy:
            blocked = "WORKER_BUSY"
        elif not aligned(self.state, market_cut := self.market.snapshot(now)):
            blocked = "MARKET_NOT_ALIGNED"
        if blocked:
            self.log["deferred"] = request
            self.log["deferred_reason"] = blocked
            if request["reasons"] == ["STOP_RESULT"] or (
                blocked == "MARKET_NOT_ALIGNED" and set(request["reasons"]) <= {
                    "watch", "SCHEDULED", "CALENDAR_APPROACHING", "CALENDAR_RELEASE"
                }
            ):
                # A settled stop is a passive fact too. Keep the cause while
                # the old position's worker drains, never a command or quote.
                self._quote_wake = request
            else:
                self._remember(request)
            self.deferred = True
            if self._resume_reason != "HANDOVER":
                self._resume_reason = "RETRY" if request["reasons"] == ["RETRY"] else "RECOVERY"
            return
        self.starting = self.deferred = False
        self._resume_reason = "RECOVERY"
        if request.get("purpose") != "SUPPLEMENT":
            activate(self)
        if self.plan_run:
            self.plan_run.capture_wave(self, request, market_cut)
        try:
            ticket = self._capture(request)
        finally:
            # Only the frozen management frame and its audit need this input.
            request.pop("wave_update", None)
        if not ticket:
            return
        if self.plan_run:
            try:
                self.plan_run.prepare(self, request, ticket)
            except ValueError as exc:
                self.recorder.gate.discard(ticket)
                self.log["blocked"] = str(exc).split(":")[0]
                return
        self.index += 1
        self.log["request_id"] = ticket.command_id
        # Journal metadata only. Never rewrite a dispatched frame or infer its
        # owner later from the account's then-current model settings.
        self.log["request_context"] = dict(
            trader=self.trader,
            model=self.binding.get("model_name"),
            thinking=self.binding.get("thinking"),
            plan_id=self.state.plan.plan_id if self.state.plan else None,
        )
        blank = dict(action="REPLY", command_id=None, valid_until_ms=None)
        d = _Decision(now, now + self.recorder.timeout_ms, blank, 0, [], False, {}, fixture={})
        d.bind(self.state, self.feed.cursor, ticket, market=self.market)
        if self.plan_run and self.plan_run.exchange:
            d.deadline = min(d.deadline, self.plan_run.cut.frame["deadline_ms"])
        self._recheck = Revalidation(ticket)
        self.pending = d

    def _account(self, d, now, cid):
        fields = billing_fields(d.fixture.get("receipt"))
        received = d.fixture.get("status") and d.response <= now
        return dict(**fields, response_ms=d.response if received else None)

    def _finish(self, records, conditions):
        d = self.pending
        self.recorder.gate.discard(d.ticket)
        if self.worker.busy:
            self._cancel = d.command["command_id"]
        super()._finish(records, conditions)
        scope, self._recheck = self._recheck, None
        if scope.binding:
            # Decision log only. This audit data is not part of the
            # model's prior notes or the next prompt.
            key = "exit_rebind" if scope.exit_only else "idle_rebind"
            self.log["result"]["notes"][key] = scope.binding
            if scope.exit_only and d.outcome == "ACCEPTED":
                # The bound quantity includes this burst. A scheduled receipt
                # review must not race an approved IOC during its latency.
                # An incomplete IOC still has independent execution feedback.
                if receipt := self.scheduler.orders.take_reduction(self.state, waking=True):
                    self.log["exit_receipt"] = receipt
        if self.model != "mock" or self.supervised_model:
            # A completed response proves connectivity even if the decision
            # failed validation. Superseded work says nothing about recovery.
            if d.reason not in (
                "STALE_REQUEST", "INTERRUPTED", "STALE_DECISION", "MARKET_GAP",
                "RISK_PROFILE_CHANGED", "SETTINGS_UNAVAILABLE",
            ):
                code = _CALL_ALERTS.get(d.reason)
                self.call_alert = dict(code=code) if code else None
        question = getattr(self.recorder, "review_gate", None)
        if question is not None:
            from fly.review.gate import vote

            verdict = vote(self.log["result"], question)
            if verdict and self.state.now < question["expires_ms"]:
                self.review_vote = (question["id"], verdict)
                self.recorder.review_gate = None
                recent = self.observations.get("recent", [])
                self.observations = dict(self.observations, recent=[*recent[-1:], question["summary"]])
                if verdict == "SKIP":
                    self.observations["skipped_ms"] = question["end_ms"]
        if self.log["result"]["outcome"] in ("ACCEPTED", "APPROVED"):
            self.last_accepted_ms = self.state.now
            self.handoff = None
        if self.plan_run:
            self.plan_run.finish(self, d)
            # The legacy wire's compatibility minutes schedule nothing here.
            self.log["result"]["next_min"] = None
            self.alarm = None
            return
        if self.stopping:
            self.alarm = None
        elif (
            d.reason == "STALE_REQUEST" and self.state.plan and self.state.plan.trim_pending
            and any(row["kind"] == "FILL" and self.state.orders[row["order_id"]].usage == "DEFENSIVE_TRIM"
                    for row in records)
        ):
            # Discard the superseded reply, but avoid an immediate RECOVERY call
            # for every IOC fragment. Completion or another urgent wake preempts
            # this fallback through the usual scheduler.
            self.deferred = False
            self.alarm = (integer(self.state.now + self.policy.stall_ms), "RECOVERY")
        elif d.reason in (
            "STALE_REQUEST", "STALE_EXECUTION", "STALE_DECISION", "MARKET_GAP", "RISK_PROFILE_CHANGED"
        ):
            self.deferred = True
            self.alarm = None
        # Fee exceptions keep the normal recovery timer from Session.
        # No failure of one paid request can suspend the whole UTC day.

    def _checkpoint(self):
        cp = super()._checkpoint()
        cp["runtime"] = continuation.runtime_state(self)
        if self.plan_run:
            cp["runtime"]["plan_clock"] = self.plan_run.clock.checkpoint()
        if self.rejected_credential:
            cp["runtime"]["rejected_credential"] = self.rejected_credential
        if self.control_epoch:
            cp["runtime"]["control_epoch"] = self.control_epoch
        if self.manual:
            cp["runtime"]["manual"] = self.manual
        if self.strategy_state:
            cp["runtime"]["strategy_state"] = self.strategy_state
        if self.stop_flattened:
            cp["runtime"]["stop_flattened"] = True
        if self.handoff:
            cp["runtime"]["handoff"] = self.handoff
        if self.paused_since is not None:
            cp["runtime"]["paused_since"] = self.paused_since
        self.totals = totals.update(self.totals, self.state)
        cp["runtime"]["totals"] = self.totals
        try:
            self.performance = performance.observe(
                self.performance, self.state, self.totals["account"], self.log
            )
        except Exception as exc:
            # An observation gap must never prevent a protection or manual exit.
            self.performance = None
            diagnostics.failure("PERFORMANCE_GAP", exc, throttle=True)
        if self.performance:
            cp["runtime"]["performance"] = self.performance
        cp["runtime"]["observations"] = self.observations
        if self.exit_tracker.active:
            cp["runtime"]["exit_pending"] = self.exit_tracker.checkpoint()
        if cp["in_flight"]:
            cp["in_flight"].pop("maximum", None)
        return cp

    def _withdraw(self):
        if self._quote_wake is not None:
            self._remember(self._quote_wake)
            self._quote_wake = None
        if self._cancel:
            self.worker.supersede(self._cancel)
            self._cancel = None
        if self.pending:
            self.worker.supersede(self.pending.command["command_id"])

    def abort(self):
        self.failed = True
        self.review_cancel.set()
        self._withdraw()
        if self._next_worker:
            self._next_worker.close()
        self.worker.close()

    def close(self, now):
        check(not self.closing and not self.failed, "SESSION_CLOSED")
        check(integer(now) >= self._now, "LIVE_CLOCK_REVERSED")
        self.closing = True
        self.request_stop()
        try:
            if self._stalled(now):
                self._recover_stall(now)
            if self._group and self._group.now == now:
                self._commit(self._group)
                self._group = None
            else:
                self._advance(now)
                self._commit(_Group(now))
        finally:
            if self._next_worker:
                self._next_worker.close()
            self.worker.close()
        if late := self.worker.poll():
            diagnostics.emit("SHUTDOWN_COMPLETION", command_id=late.request_id, status=late.status)
        diagnostics.emit(
            "SESSION_CUT",
            time_ms=now,
            cursor=self.feed.cursor,
            batch=self.store.last_batch,
            model=self.model,
            qty=self.state.account.qty,
            in_flight=False,
        )
