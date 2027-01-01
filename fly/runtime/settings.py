"""Local operator API. The session's event loop is the sole settings writer."""

import asyncio
import sqlite3
from dataclasses import asdict, replace
from pathlib import Path

from fly import diagnostics
from fly.decision.session import _write
from fly.model import check, integer
from fly.review.runtime import ReviewLoop
from fly.review import retention as review_history
from . import retention, closed_archive, log_archive
from .options import Options, ReviewOptions, read_options
from .preferences import Preferences, preference_path, read_preferences


class SessionSettings:
    """Save one complete revision, then notify the next background check immediately."""

    def __init__(self, actor, out, *, controlled=False):
        self.actor = actor
        self.out = Path(out)
        self._lock = asyncio.Lock()
        self._changed = asyncio.Event()
        self._cleanup_changed = asyncio.Event()
        self.maintenance_status = {}
        self._page_size = retention.BATCHES
        self.error = None
        self.controlled = controlled
        self._file_stamp = None
        self._saved = None
        session = actor.recorder.session
        try:
            self._options = read_options(self.out, session)
        except (ValueError, OSError, RecursionError, TypeError) as exc:
            # A damaged optional feature must not stop the independent risk loop.
            self._options = Options(session)
            self.error = "INVALID_SETTINGS"
            diagnostics.failure("SETTINGS_REJECTED", exc)
        self._base = self._options
        if controlled:
            try:
                self._file_stamp = self._stamp()
                saved = read_preferences(self.out)
                self._apply_engine_preferences(saved)
                if self.error and not saved.review:
                    saved = replace(saved, review=ReviewOptions(enabled=False))
                self._options = saved.effective(self._base)
                self._saved = saved
            except (ValueError, OSError, RecursionError, TypeError) as exc:
                self.error = "INVALID_SETTINGS"
                diagnostics.failure("SETTINGS_REJECTED", exc)
                self._options = Preferences(review=ReviewOptions(enabled=False)).effective(self._base)
        self.reviewer = self._reviewer(self._options.review)

    def _apply_engine_preferences(self, saved):
        self.actor.set_risk_profiles(saved.profiles)
        run = getattr(self.actor, "plan_run", None)
        if not self.controlled or not run or run.clock.baseline or saved.wave_mode is None:
            return
        if self.actor.model == "mock" and not getattr(self.actor, "supervised_model", False):
            return
        # The actor owns this projection. Only future captures use the new
        # mode. A draft, its supplement and an admitted plan keep their packets.
        if run.clock.wave_mode != saved.wave_mode:
            run.set_wave_mode(saved.wave_mode)

    def _stamp(self):
        try:
            info = preference_path(self.out).stat(follow_symlinks=False)
        except FileNotFoundError:
            return None
        return info.st_ino, info.st_mtime_ns, info.st_size

    async def refresh_preferences(self):
        """Publish a complete file revision on the actor loop. Never mutate a live round."""
        if not self.controlled:
            return
        previous = self._saved
        stamp = await asyncio.to_thread(self._stamp)
        if previous is not self._saved or stamp == self._file_stamp:
            return
        saved = await asyncio.to_thread(read_preferences, self.out)
        # A decision boundary can have installed a newer revision during either await.
        if previous is not self._saved or self.actor.stopping or self.actor.failed:
            return
        self._install_preferences(saved, stamp)

    def sync_for_entry(self):
        """Close the watcher interval at a flat decision or admission boundary.

        The Dashboard replaces one small local file atomically. No lock waits,
        history reads or network calls. Never run this on each market update.
        """
        if not self.controlled:
            return True
        try:
            stamp = self._stamp()
            if stamp != self._file_stamp or self._saved is None:
                self._install_preferences(read_preferences(self.out), stamp)
            return True
        except (ValueError, OSError, RecursionError, TypeError) as exc:
            self.error = "INVALID_SETTINGS"
            # Force a re-read even if a transient failure leaves the same inode.
            self._file_stamp = object()
            diagnostics.failure("SETTINGS_REJECTED", exc, throttle=True)
            return False

    def _install_preferences(self, saved, stamp):
        if saved == self._saved:
            # Replacement between stat and read can expose the same revision twice.
            if self.error:
                self._apply_engine_preferences(saved)
            self._file_stamp = stamp
            self.error = None
            return
        check(self._saved is None or saved.revision > self._options.revision, "STALE_SETTINGS")
        options = saved.effective(self._base)
        changed = options.review != self._options.review or options.review_epoch != self.review_epoch
        reviewer = self._reviewer(options.review) if changed else self.reviewer
        self._apply_engine_preferences(saved)
        self._publish(options, changed, reviewer)
        self._saved = saved
        self._file_stamp = stamp

    async def watch_preferences(self):
        # A blocked review request or a disabled reviewer cannot delay risk edits.
        while True:
            try:
                await self.refresh_preferences()
            except (ValueError, OSError, RecursionError, TypeError) as exc:
                self.error = "INVALID_SETTINGS"
                diagnostics.failure("SETTINGS_REJECTED", exc, throttle=True)
            await asyncio.sleep(1)

    @property
    def review_epoch(self):
        return self._options.review_epoch

    @property
    def review_available(self):
        return (
            not getattr(self.actor, "protection_only", False)
            and self.actor.model != "mock"
            and bool(getattr(self.actor.worker, "review_settings", None))
        )

    def model_changed(self):
        if self.reviewer:
            self.reviewer.retire()
        self.reviewer = self._reviewer(self._options.review)
        self._changed.set()

    def _reviewer(self, review):
        if not review.enabled or not self.review_available:
            return None
        cadence = review.cadence() if review.mode == "hybrid" else None
        return ReviewLoop(self.out, review.hours, cadence=cadence, ask_ai=review.ask_ai)

    def snapshot(self):
        return dict(
            revision=self._options.revision,
            review=asdict(self._options.review),
            retention=asdict(self._options.retention),
            review_available=self.review_available,
            review_active=self.reviewer is not None,
            error=self.error,
        )

    async def update(self, changes, *, expected_revision):
        """Called on the actor loop. Disconnecting the UI cannot split a save and its publication."""
        async with self._lock:
            check(not self.controlled, "DASHBOARD_SETTINGS_ONLY")
            check(not self.actor.stopping and not self.actor.failed, "SESSION_CLOSED")
            current = self._options
            check(integer(expected_revision) == current.revision, "STALE_SETTINGS")
            options = current.patched(changes)
            if options is current and not self.error:
                return self.snapshot()
            if self.error and options is current:
                options = Options(current.session, 1)
            if options.review.enabled and options.review != current.review:
                check(self.review_available, "REVIEW_UNAVAILABLE")
            save = asyncio.create_task(self._save(options))
            try:
                return await asyncio.shield(save)
            except asyncio.CancelledError:
                await save
                raise

    async def _save(self, options):
        changed = options.review != self._options.review
        reviewer = self._reviewer(options.review) if changed else self.reviewer
        await asyncio.to_thread(_write, self.out / "settings.json", asdict(options))
        self._publish(options, changed, reviewer)
        return self.snapshot()

    def _publish(self, options, changed, reviewer):
        if changed:
            if self.reviewer:
                self.reviewer.retire()
            self.actor.recorder.review_gate = self.actor.review_vote = None
        if options.review_epoch != self.review_epoch:
            self.actor.pending_review = None
        if self._options.retention != options.retention:
            self._cleanup_changed.set()
        self._options, self.reviewer, self.error = options, reviewer, None
        if changed:
            self._changed.set()
        diagnostics.emit(
            "SETTINGS_SAVED",
            config_version=options.revision,
            active=reviewer is not None,
            mode=options.review.mode,
        )

    async def maintenance(self):
        """One short transaction at a time. A stop drains only the admitted pass."""
        while True:
            self._cleanup_changed.clear()
            if not self._options.retention.enabled:
                await self._cleanup_changed.wait()
                continue
            actor = self.actor
            if actor.stopping or actor.failed:
                return
            delay = 5
            if actor.state:
                work = asyncio.create_task(
                    self._maintain(
                        actor.state.now, actor.recorder.previous.batch, actor.recorder.session
                    )
                )
                try:
                    delay = await asyncio.shield(work)
                except asyncio.CancelledError:
                    await work
                    raise
            try:
                async with asyncio.timeout(delay):
                    await self._cleanup_changed.wait()
            except TimeoutError:
                pass

    async def _maintain(self, now, confirmed, session):
        options = dict(session=session, now_ms=now)
        status = self.maintenance_status
        errors, busy = [], []
        changed = False
        jobs = (
            ("market", retention.maintain, dict(confirmed_batch=confirmed, limit=self._page_size)),
            ("closed", closed_archive.maintain, {}),
            ("decisions", log_archive.maintain, {}),
            ("reviews", review_history.maintain, {}),
        )
        for name, maintain, kwargs in jobs:
            if not self._options.retention.enabled or self.actor.stopping or self.actor.failed:
                break
            try:
                result = await asyncio.to_thread(maintain, self.out, **options, **kwargs)
                if name == "market":
                    changed |= status.get(name) != result
                    status[name] = result
                    self._page_size = min(retention.BATCHES, self._page_size + 8)
                else:
                    status[name + "_this_run"] = status.get(name + "_this_run", 0) + result
                    changed |= result > 0
                    if result:
                        diagnostics.emit("HISTORY_ARCHIVED", source=name, written=result)
                    if name == "reviews" and (result or name not in status):
                        status[name] = await asyncio.to_thread(
                            review_history.totals, self.out, session=session
                        )
            except Exception as exc:
                code = getattr(exc, "sqlite_errorcode", 0)
                if code & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    busy.append(name)
                    if name == "market":
                        self._page_size = max(8, self._page_size // 2)
                    diagnostics.emit("RETENTION_BUSY", source=name, throttle=True)
                else:
                    errors.append(name)
                    diagnostics.failure("RETENTION_FAILED", exc, source=name, throttle=True)
        status.update(last_check_ms=now, failed=errors, busy=busy, confirmed_batch=confirmed)
        if errors:
            return 30
        if busy:
            return 1
        return 2 if changed else 60

    async def run(self, clock):
        # Keep one reviewer in flight. A signal during a slow request survives until
        # that request settles. A disabled session sleeps without polling disk.
        while True:
            self._changed.clear()
            reviewer = self.reviewer
            if not reviewer:
                await self._changed.wait()
                continue
            try:
                await reviewer.poll(self.actor, clock)
            except Exception as exc:
                diagnostics.failure("REVIEW_FAILED", exc)
            try:
                async with asyncio.timeout(5):
                    await self._changed.wait()
            except TimeoutError:
                pass
