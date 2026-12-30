"""Exercise the future UI boundary on the live actor, with local model receipts only."""

import asyncio
from contextlib import suppress
import json
from threading import Event
import unittest
from unittest.mock import patch

from fly.review import history
from fly.review.brief import HOUR
from fly.runtime.settings import SessionSettings
from fly.runtime.status import snapshot
from tests import test_review_runtime as fixture
from tests.test_review_window import NOON


class SettingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.a = a = fixture.LoopTests()
        self.addCleanup(a.doCleanups)
        a.setUp()
        a.actor.model = "deepseek"
        self.path = a.root / "settings.json"
        self.restore()

    def restore(self):
        a = self.a
        self.settings = a.actor.settings = SessionSettings(a.actor, a.root)

    async def change(self, **review):
        return await self.settings.update(
            {"review": review}, expected_revision=self.settings.snapshot()["revision"]
        )

    def due(self, *, hours=12):
        a = self.a
        a.feed(-1000)
        a.decide(-1000)
        a.cut(hours * HOUR)
        self.now = NOON + hours * HOUR + 10

    async def poll(self):
        await self.settings.reviewer.poll(self.a.actor, lambda: self.now)

    async def test_immediate_check_uses_saved_parameters_without_disturbing_current_decision(self):
        self.due(hours=7)
        a = self.a
        pending = a.actor.pending
        initial = self.settings.snapshot()
        self.assertTrue(initial["review_available"])
        self.assertFalse(initial["review_active"])
        task = asyncio.create_task(self.settings.run(lambda: self.now))
        try:
            await asyncio.sleep(0)
            enabled = await self.change(enabled=True)
            self.assertTrue(enabled["review_active"])
            async with asyncio.timeout(2):
                while not self.settings.reviewer.loaded:
                    await asyncio.sleep(0.005)
            self.assertEqual(a.requests, [])
            changed = await self.change(hours=7, rounds=3)
            async with asyncio.timeout(2):
                while not a.actor.pending_review:
                    await asyncio.sleep(0.005)
            (data,) = a.requests
            self.assertEqual(data["schedule"]["hours"], 7)
            self.assertEqual(data["schedule"]["rounds"], 3)
            self.assertIs(a.actor.pending, pending)
            self.assertEqual(a.actor.recorder.texts.style, a.base)
            self.assertEqual(a.actor.revision, 0)
            self.assertEqual(snapshot(a.actor, self.now)["settings"], changed)
            self.assertEqual(await self.change(hours=7), changed)
            self.assertEqual(len(a.requests), 1)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def test_turn_off_disposes_pending_even_after_reenable_and_reload(self):
        self.due()
        a = self.a
        await self.change(enabled=True)
        await self.poll()
        self.assertTrue(a.actor.pending_review)
        await self.change(enabled=False)
        self.assertIsNone(a.actor.pending_review)
        self.assertIsNone(snapshot(a.actor, self.now)["review_schedule"])
        self.restore()
        self.assertFalse(self.settings.snapshot()["review_active"])
        await self.change(enabled=True)
        self.restore()
        await self.poll()
        self.assertIsNone(a.actor.pending_review)
        self.assertEqual(self.settings.reviewer.last_cut, NOON + 12 * HOUR)
        a.decide(12 * HOUR)
        a.cut(12 * HOUR + 500)
        self.assertEqual(a.actor.recorder.texts.style, a.base)
        self.assertEqual(len(a.requests), 1)

    async def test_already_applied_root_prompt_survives_disable(self):
        self.due()
        a = self.a
        await self.change(enabled=True)
        await self.poll()
        a.decide(12 * HOUR)
        a.cut(12 * HOUR + 500)
        self.assertEqual(a.actor.recorder.texts.style, a.answer["guidance"])
        await self.change(enabled=False)
        self.assertEqual(a.actor.recorder.texts.style, a.answer["guidance"])

    async def test_disable_during_model_call_allows_billing_but_never_activates_late_answer(self):
        self.due()
        a = self.a
        sent, release = Event(), Event()

        def hold(*args, **kwargs):
            sent.set()
            if not release.wait(4):
                raise RuntimeError("test did not release")
            return a.respond(*args, **kwargs)

        a.post.side_effect = hold
        await self.change(enabled=True)
        request = asyncio.create_task(self.poll())
        try:
            self.assertTrue(await asyncio.to_thread(sent.wait, 2))
            await self.change(enabled=False)
            await self.change(enabled=True)
        finally:
            release.set()
            await request
        self.assertIsNone(a.actor.pending_review)
        self.assertIsNone(history.latest(a.root, a.actor.recorder.session))
        await self.poll()
        (data,) = a.requests
        self.assertEqual(a.costs.receipt("review-" + data["id"])["status"], "CANDIDATE")
        self.assertIsNone(a.actor.pending_review)

    async def test_disabled_before_claim_prevents_charge(self):
        self.due()
        started, release = Event(), Event()
        prepare = history.prepare

        def hold(*args, **kwargs):
            started.set()
            if not release.wait(4):
                raise RuntimeError("test did not release")
            return prepare(*args, **kwargs)

        await self.change(enabled=True)
        with patch.object(history, "prepare", side_effect=hold):
            task = asyncio.create_task(self.poll())
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                await self.change(enabled=False)
            finally:
                release.set()
                await task
        self.a.post.assert_not_called()
        self.assertEqual(history.last_attempt(self.a.root, self.a.actor.recorder.session), (0, 0))

    async def test_failed_save_keeps_last_revision_and_scheduler(self):
        current = await self.change(enabled=True, mode="fixed", hours=6)
        original = self.settings.reviewer
        self.assertIsNone(original.cadence)
        with patch("fly.runtime.settings._write", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                await self.change(enabled=False)
        self.assertIs(original, self.settings.reviewer)
        self.restore()
        self.assertEqual(self.settings.snapshot(), current)
        self.assertEqual(self.settings.reviewer.hours, 6)
        updated = await self.change(mode="hybrid")
        self.assertEqual(updated["review"]["hours"], 6)
        self.assertEqual(self.settings.reviewer.cadence.hours, 6)

    async def test_partial_updates_are_atomic_and_reject_stale_writers_or_unknown_fields(self):
        results = await asyncio.gather(
            self.settings.update({"review": {"hours": 8}}, expected_revision=0),
            self.settings.update({"review": {"rounds": 7}}, expected_revision=0),
            return_exceptions=True,
        )
        self.assertCountEqual([type(result) for result in results], [dict, ValueError])
        saved = self.path.read_bytes()
        for changes in (
            {"risk": {}},
            {"review": {"enabled": True, "key": "anything"}},
            {"review": {"hours": 2}},
            {"review": {"rounds": 0}},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                await self.settings.update(changes, expected_revision=1)
        self.assertEqual(self.path.read_bytes(), saved)
        current = self.settings.snapshot()
        current["review"]["enabled"] = True
        self.assertFalse(self.settings.snapshot()["review_active"])
        self.a.post.assert_not_called()

    async def test_wrong_session_invalid_file_and_mock_resume_stay_off(self):
        a = self.a
        await self.change(enabled=True)
        a.actor.model = "mock"
        self.restore()
        self.assertTrue(self.settings.snapshot()["review"]["enabled"])
        self.assertFalse(self.settings.snapshot()["review_active"])
        self.assertFalse(self.settings.snapshot()["review_available"])
        await self.change(enabled=False)
        with self.assertRaisesRegex(ValueError, "REVIEW_UNAVAILABLE"):
            await self.change(enabled=True)
        a.actor.model = "deepseek"
        await self.change(enabled=True)
        wrong = json.loads(self.path.read_text())
        wrong["session"] = "another-session"
        for text in ("{", json.dumps(wrong)):
            self.path.write_text(text)
            self.restore()
            self.assertEqual(self.settings.snapshot()["error"], "INVALID_SETTINGS")
            self.assertIsNone(self.settings.reviewer)
        self.assertIsNone((await self.change(enabled=False))["error"])
        self.restore()
        self.assertIsNone(self.settings.snapshot()["error"])
        a.post.assert_not_called()
