"""Settings and one real end-to-end, offline 31-day retention cycle."""

import asyncio
from contextlib import suppress
import json
import sqlite3
from threading import Event
import unittest
from unittest.mock import patch

from fly.review import history
from fly.runtime import retention, closed_archive
from fly.runtime.audit import audit
from fly.runtime.settings import SessionSettings
from fly.runtime.status import snapshot
from fly.store import Store, _pack
from tests import test_review_runtime as fixture
from tests.market.test_paper import T, mark, stream
from tests.test_review_window import NOON, HOUR


class MaintenanceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.a = a = fixture.LoopTests()
        self.addCleanup(a.doCleanups)
        a.setUp()
        self.settings = a.actor.settings = SessionSettings(a.actor, a.root)

    async def toggle(self, enable):
        return await self.settings.update(
            dict(retention=dict(enabled=enable)), expected_revision=self.settings.snapshot()["revision"]
        )

    async def test_disabled_rejects_invalid_updates_and_old_file_defaults_off(self):
        self.assertFalse(self.settings.snapshot()["retention"]["enabled"])
        for change in (
            {},
            {"retention": {}},
            {"retention": {"enabled": 1}},
            {"retention": {"enabled": True, "age_days": 0}},
        ):
            with self.assertRaises(ValueError):
                await self.settings.update(change, expected_revision=0)
        await self.toggle(True)
        path = self.a.root / "settings.json"
        saved = json.loads(path.read_text())
        del saved["retention"], saved["review"]["ask_ai"]
        path.write_text(json.dumps(saved))
        old = SessionSettings(self.a.actor, self.a.root).snapshot()
        self.assertIsNone(old["error"])
        self.assertFalse(old["retention"]["enabled"])
        self.assertFalse(old["review"]["ask_ai"])

    async def test_toggle_preserves_active_review_and_unapplied_vote(self):
        a = self.a
        a.actor.model = "deepseek"
        await self.settings.update({"review": {"enabled": True, "ask_ai": True}}, expected_revision=0)
        reviewer = self.settings.reviewer
        epoch = self.settings.review_epoch
        a.actor.review_vote = ("a", "REVIEW")
        for enabled in (True, False):
            changed = await self.toggle(enabled)
            self.assertEqual(changed["retention"]["enabled"], enabled)
            self.assertIs(self.settings.reviewer, reviewer)
            self.assertEqual(self.settings.review_epoch, epoch)
            self.assertEqual(a.actor.review_vote, ("a", "REVIEW"))
            self.assertEqual(SessionSettings(a.actor, a.root).snapshot(), changed)

    async def test_stopping_prevents_next_pass_and_never_cancels_a_transaction(self):
        a = self.a
        a.feed(-1000)
        a.decide(-1000)
        started, release, finished = Event(), Event(), Event()

        def busy(*args, **kwargs):
            started.set()
            if not release.wait(5):
                raise AssertionError("blocked forever")
            finished.set()

        with (
            patch.object(retention, "maintain", side_effect=busy) as work,
            patch.object(closed_archive, "maintain") as next_job,
        ):
            task = asyncio.create_task(self.settings.maintenance())
            try:
                await asyncio.sleep(0)
                work.assert_not_called()
                await self.toggle(True)
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                await self.toggle(False)
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
            finally:
                release.set()
                with suppress(asyncio.CancelledError):
                    await task
            self.assertTrue(finished.is_set())
            next_job.assert_not_called()

    async def test_busy_and_corrupt_jobs_cannot_stop_other_work_or_the_trader(self):
        a = self.a
        a.feed(-1000)
        a.decide(-1000)
        await self.toggle(True)
        busy = sqlite3.OperationalError("busy")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY_SNAPSHOT
        with (
            patch.object(retention, "maintain", side_effect=busy),
            patch.object(closed_archive, "maintain", side_effect=ValueError("CORRUPT_CHECKPOINT")),
            patch("fly.runtime.log_archive.maintain", return_value=3),
        ):
            await self.settings._maintain(a.actor.state.now, 1, a.actor.recorder.session)
        status = snapshot(a.actor, NOON)["maintenance"]
        self.assertEqual(status["busy"], ["market"])
        self.assertEqual(status["failed"], ["closed"])
        self.assertEqual(status["decisions_this_run"], 3)
        self.assertLess(self.settings._page_size, retention.BATCHES)
        a.cut(500)
        a.decide(500)
        self.assertTrue(a.db.verify())

    async def test_market_pruning_with_closed_and_decision_archives_reopens_identically(self):
        a = self.a
        a.feed(-1000)
        a.decide(-1000, "OPEN")
        for row in stream(mark(NOON - T - 700, "48100")):
            a.actor.add(row)
        a.cut(0, 48300)
        a.decide(0, "CLOSE", held=True)
        a.cut(HOUR)
        a.decide(HOUR)
        end = 31 * 24 * HOUR
        a.cut(end)
        a.decide(end)
        actor = a.actor
        initial = _pack(a.db.state)
        before = history.prepare(a.root, start_ms=NOON + end - 1000, preview=True)
        log = list(a.db.decision_log())
        expected = audit(a.root, a.root / "costs.sqlite")
        await self.toggle(True)
        for _ in range(2):
            await self.settings._maintain(
                actor.state.now, actor.recorder.previous.batch, actor.recorder.session
            )
        status = self.settings.maintenance_status
        self.assertEqual(status["failed"], [])
        self.assertEqual(status["closed_this_run"], 1)
        self.assertGreater(status["decisions_this_run"], 0)
        self.assertGreaterEqual(status["market"]["removed"], 1)
        self.assertEqual(
            expected | {"replay_boundary": status["market"]}, audit(a.root, a.root / "costs.sqlite")
        )
        with Store(a.root / "paper.sqlite", readonly=True) as verified:
            self.assertEqual(_pack(verified.state), initial)
            self.assertTrue(verified.verify())
            self.assertEqual(list(verified.decision_log()), log)
        self.assertEqual(history.prepare(a.root, start_ms=NOON + end - 1000, preview=True), before)
        a.cut(end + 1000)
        a.decide(end + 1000, "OPEN")
        self.assertTrue(a.db.verify())
        self.assertTrue(actor.state.account.qty)
