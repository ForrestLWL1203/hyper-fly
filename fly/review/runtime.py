"""Out-of-band model review. Only a committed paper snapshot can adopt a revision."""

import asyncio
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event
from uuid import uuid4

from fly import diagnostics
from fly.decision.context import Texts
from fly.decision.prompt import style_message
from fly.strategies import STRATEGIES
from fly.market.model import canonical, digest
from fly.model import check
from fly.models.budget import Budget
from . import gate, history, model
from .brief import boundary, HOUR
from .protocol import style_for


def _owner(actor):
    settings = getattr(actor.worker, "review_settings", None)
    mode = settings[0].review_mode if settings else None
    owner = [actor.revision, actor.model, actor.binding, mode, digest(actor.recorder.texts.system)]
    controls = getattr(actor, "settings", None)
    if controls:
        owner.append(controls.review_epoch)
    if epoch := getattr(actor, "control_epoch", 0):
        owner.append(dict(control=epoch))
    return digest(owner)


def _running(actor):
    return (
        not getattr(actor, "control_pending", None)
        and (actor.state is None or actor.state.mode == "RUNNING")
        and not actor.stopping
        and not actor.failed
        and not actor.switching
    )


def activate(actor):
    """Run inside the next fresh capture. No file I/O, inference or orders here."""
    proposal = actor.pending_review
    state = actor.state
    if not proposal or state.mode != "RUNNING" or state.now < proposal["recorded_ms"]:
        return
    controls = getattr(actor, "settings", None)
    if controls and not controls.reviewer:
        actor.pending_review = None
        return
    if state.plan or state.account.qty or state.live() or state.receipts or actor.pending:
        return
    actor.pending_review = None
    applied = actor.review
    trader = getattr(actor, "trader", None)
    strategy = trader if trader in STRATEGIES else None
    if (
        proposal["end_ms"] <= applied.get("processed_end_ms", -1)
        or proposal["session"] != actor.recorder.session
        or proposal.get("strategy") != strategy
    ):
        return
    actor.review = dict(applied, processed_end_ms=proposal["end_ms"])
    old = actor.recorder.texts
    current = digest(style_message(old.style, None)[0])
    if (
        proposal["from_hash"] != current
        or proposal["owner"] != _owner(actor)
        or state.now >= proposal["expires_ms"]
    ):
        actor.log["review_skipped"] = "STYLE_OR_SESSION_CHANGED"
        return
    style, rollback = old.style, applied.get("rollback")
    action = proposal["action"]
    try:
        if action == "TRY":
            style = style_for(proposal["guidance"], actor.recorder.count, strategy=strategy)
            rollback = old.style
        elif action == "REVERT":
            check(rollback, "REVIEW_NO_ROLLBACK")
            style, rollback = rollback, None
        else:
            check(action == "KEEP", "INVALID_REVIEW_ACTION")
        texts = Texts(old.system, style)
        after = digest(style_message(style, actor.recorder.count)[0])
    except ValueError:
        actor.log["review_skipped"] = "INVALID_REVIEW"
        return
    actor.recorder.texts = texts
    actor.text_digest = digest(dict(system=texts.system, style=texts.style))
    actor.review = dict(
        end_ms=proposal["end_ms"],
        processed_end_ms=proposal["end_ms"],
        id=proposal["id"],
        rollback=rollback,
    )
    actor.log["review_applied"] = dict(
        id=proposal["id"],
        action=action,
        at_ms=state.now,
        end_ms=proposal["end_ms"],
        before=current,
        after=after,
    )


def _mirror(out, style):
    """Human-readable mirror of the committed checkpoint, never an input channel."""
    path = Path(out) / "review" / "current.md"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    tmp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(style + "\n")
        Path(tmp.name).replace(path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


class _ReviewFence:
    """Retiring a schedule and an operator action independently revoke a call."""

    def __init__(self, schedule, control):
        self.schedule = schedule
        self.control = control

    def is_set(self):
        return self.schedule.is_set() or self.control.is_set()


def _request(worker, prepared, out, applied, clock, retired):
    profile, path, identity, _, single = worker.review_settings
    with Budget(path, expected_identity=identity) as costs:
        now = clock()
        if retired.is_set() or now >= history.expires(prepared["brief"]):
            return None
        if not history.claim(out, prepared, applied_end=applied, now_ms=now, retired=retired):
            return None
        if retired.is_set():
            return None
        return model.call(
            profile, prepared["request"], costs, call_limit=single, now_ms=now,
            cancelled=retired.is_set,
            attribution=dict(session=prepared["brief"]["session"],
                             trader=prepared["brief"].get("strategy") or "baseline", purpose="REVIEW"),
        )


class ReviewLoop:
    """One opportunity per finished window. Long work stays off the event loop."""

    def __init__(self, out, hours, *, cadence=None, ask_ai=False):
        if cadence is None:
            boundary(0, hours)
        check(cadence is None or cadence.hours == hours, "INVALID_REVIEW_PERIOD")
        self.out, self.hours = out, hours
        self.cadence = cadence
        self.ask_ai, self.waiting = ask_ai, None
        self.last_cut = self.attempt_cut = self.claimed_ms = self.retry_after = 0
        self.empty_at = None
        self.checked = self.mirrored = None
        self.loaded = False
        self._retired = Event()

    def retire(self):
        """Reject new claims. Already admitted requests finish accounting on their original settings."""
        self._retired.set()

    def _start(self, actor):
        return max(
            actor.scenario.initial.recv_ms,
            self.last_cut,
            actor.review.get("processed_end_ms", 0),
            actor.observations.get("skipped_ms", 0),
        )

    def schedule_status(self, actor, now):
        """Report eligibility from memory only. Never start a replay or book a call."""
        if not self.cadence:
            return dict(mode="fixed", hours=self.hours)
        if not self.loaded or not actor.state:
            return dict(mode="hybrid", loaded=False)
        status = self.cadence.progress(
            actor.state, start=self._start(actor), claimed_ms=self.claimed_ms
        )
        pending = actor.pending_review
        return dict(
            status,
            loaded=True,
            pending_until_ms=pending["expires_ms"] if pending and now < pending["expires_ms"] else None,
        )

    async def mirror(self, actor):
        style = actor.recorder.texts.style
        if style != self.mirrored:
            await asyncio.to_thread(_mirror, self.out, style)
            self.mirrored = style

    async def poll(self, actor, clock):
        if self._retired.is_set() or not _running(actor):
            return
        try:
            await self.mirror(actor)
        except OSError as exc:
            # The checkpoint is authoritative even when its optional text
            # mirror cannot be replaced. Retry just the mirror on the next poll.
            diagnostics.emit("REVIEW_MIRROR_FAILED", "WARNING", errno=exc.errno, throttle=True)
        session = actor.recorder.session
        if not self.loaded:
            saved = await asyncio.to_thread(history.latest, self.out, session)
            self.last_cut = saved["end_ms"] if saved else 0
            self.attempt_cut, self.claimed_ms = await asyncio.to_thread(
                history.last_attempt, self.out, session
            )
            if self._retired.is_set() or not _running(actor):
                return
            if (
                saved
                and saved["end_ms"] > actor.review.get("processed_end_ms", -1)
                and saved["owner"] == _owner(actor)
            ):
                actor.pending_review = saved
            self.loaded = True
        now = clock()
        if self.waiting:
            question, prepared, owner = self.waiting
            if (
                now >= question["expires_ms"]
                or owner != _owner(actor)
                or (not actor.recorder.review_gate and not actor.review_vote)
            ):
                actor.recorder.review_gate = actor.review_vote = self.waiting = None
                self.checked = None
                return
            if not actor.review_vote or actor.review_vote[0] != question["id"]:
                return
            _, verdict = actor.review_vote
            actor.recorder.review_gate = actor.review_vote = self.waiting = None
            diagnostics.emit("REVIEW_VOTE", action=verdict, time_ms=question["end_ms"])
            if verdict == "REVIEW":
                await self._complete(actor, prepared, clock, owner)
            return
        if (
            self._retired.is_set()
            or not _running(actor)
            or not actor.state
            or actor.state.now > now
            or now < self.retry_after
        ):
            return
        if actor.pending_review and now < actor.pending_review["expires_ms"]:
            return
        options = {}
        if self.cadence:
            # Use the actual committed account cut, never the wall-clock future.
            start = self._start(actor)
            reason = self.cadence.due(actor.state, start=start, claimed_ms=self.claimed_ms)
            if not reason:
                return
            state = actor.state
            end = state.now
            if end <= self.attempt_cut:
                return
            # The latest committed millisecond is deliberately excluded. Its
            # decisions, fills and closes only count after the clock advances.
            progress = (
                actor.recorder.previous.batch,
                actor.last_accepted_ms == end,
                len(state.rounds),
                len(state.fills),
                bool(state.rounds and state.rounds[-1]["closed_ms"] == end),
                bool(state.fills and state.fills[-1]["time_ms"] == end),
            )
            if self.empty_at == progress:
                return
            cutoff = max(start, end - 24 * HOUR)
            schedule = self.cadence.details(reason)
            if cutoff < self.attempt_cut:
                schedule["unreviewed_end_ms"] = self.attempt_cut
            if cutoff > start:
                schedule["omitted_before_ms"] = cutoff
            options = dict(start_ms=cutoff, schedule=schedule)
            # A temporary failure or an empty journal must not cause full replays every poll.
            self.retry_after = now + 60_000
            diagnostics.emit("REVIEW_DUE", reason=reason, time_ms=end)
        else:
            end = boundary(now, self.hours)
            if self.checked == end or end <= max(self._start(actor), self.attempt_cut) or actor.state.now < end:
                return
            self.checked = end
        owner = _owner(actor)

        settings = getattr(actor.worker, "review_settings", None)
        if settings:
            options["billing"] = settings[1:3]
        try:
            prepared = await asyncio.to_thread(
                history.prepare, self.out, hours=self.hours, end_ms=end, **options
            )
        except ValueError as exc:
            if exc.args != ("EMPTY_REVIEW_WINDOW",):
                raise
            # A long shutdown can leave no committed observations before the
            # exclusive upper bound. Do not backfill from an older trading day.
            if self.cadence:
                self.empty_at = progress
            diagnostics.emit("REVIEW_SKIPPED", reason="NO_OBSERVATIONS")
            return
        brief = prepared["brief"]
        if (
            self._retired.is_set()
            or prepared["skip"]
            or not self._active(actor, brief, owner, clock)
            or brief["current_style"] != actor.recorder.texts.style
        ):
            if self.cadence and prepared["skip"] == "NO_OBSERVATIONS":
                self.empty_at = progress
            diagnostics.emit("REVIEW_SKIPPED", reason=prepared["skip"] or "STALE_REVIEW")
            return
        if self.ask_ai:
            current = gate.summary(brief)
            question = gate.question(
                current,
                actor.observations.get("recent", []),
                nonce=[owner, uuid4().hex],
                expires_ms=history.expires(brief),
            )
            actor.recorder.review_gate, actor.review_vote = question, None
            self.waiting = question, prepared, owner
            diagnostics.emit("REVIEW_AWAITING_DECISION", time_ms=end)
            return
        await self._complete(actor, prepared, clock, owner)

    @staticmethod
    def _active(actor, brief, owner, clock):
        return (
            _running(actor)
            and _owner(actor) == owner
            and brief["end_ms"] <= clock() < history.expires(brief)
            and brief["current_style"] == actor.recorder.texts.style
        )

    async def _complete(self, actor, prepared, clock, owner):
        brief = prepared["brief"]
        worker, session, end = actor.worker, actor.recorder.session, brief["end_ms"]

        def active():
            return actor.worker is worker and self._active(actor, brief, owner, clock)

        if self._retired.is_set() or not active():
            return
        # Recover the claim even when a failed transport produces no usable proposal.
        self.loaded = False
        result = await asyncio.to_thread(
            _request,
            worker,
            prepared,
            self.out,
            actor.review.get("processed_end_ms", -1),
            clock,
            _ReviewFence(self._retired, actor.review_cancel),
        )
        if not result:
            return
        reply, receipt = result
        if (
            not reply
            or not active()
            or (reply["action"] == "REVERT" and not actor.review.get("rollback"))
        ):
            diagnostics.emit(
                "REVIEW_NOT_APPLIED",
                "WARNING",
                reason=receipt["status"] if not reply else "STALE_OR_NO_ROLLBACK",
            )
            return
        try:
            await asyncio.to_thread(
                history.commit, self.out, prepared, canonical(reply), now_ms=clock(), owner=owner
            )
        except ValueError as exc:
            code = str(exc)
            diagnostics.emit(
                "REVIEW_NOT_APPLIED", "WARNING", snapshot_id=prepared["request"]["id"],
                reason=code if code in {
                    "REVIEW_NO_CHANGE", "INVALID_REVIEW_NOTE", "REVIEW_NOT_COMPARABLE",
                    "FIXED_REVIEW_STRATEGY", "WRONG_REVIEW_STRATEGY", "STALE_REVIEW", "DUPLICATE_REVIEW",
                } else "REVIEW_COMMIT_INVALID",
            )
            raise
        proposal = await asyncio.to_thread(history.latest, self.out, session)
        if proposal and active():
            actor.pending_review = proposal
            if self.cadence:
                # Successful reviews consume their window even when the position
                # remains open and the new prompt never reaches activation.
                self.last_cut = proposal["end_ms"]
                self.attempt_cut, self.claimed_ms = await asyncio.to_thread(
                    history.last_attempt, self.out, session
                )
            self.loaded = True
            diagnostics.emit("REVIEW_READY", action=reply["action"], time_ms=end)
