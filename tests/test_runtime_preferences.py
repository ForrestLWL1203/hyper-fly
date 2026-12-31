"""Exercise the Dashboard settings file and its handoff to one paper actor, offline."""

import asyncio
from dataclasses import asdict
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fly.review.history import hybrid_preview
from fly.runtime.options import Options, ReviewOptions
from fly.runtime.preferences import Preferences, preference_path, read_preferences, save_preferences
from fly.runtime.session import LiveSession
from fly.runtime.settings import SessionSettings
from fly.store import Store
from fly.strategies import payload
from tests.market.test_paper import T, book, mark, stream
from tests.test_runtime_risk_profiles import FAST, SAFE, PROFILES
from tests.test_runtime_session import Controlled


class PreferenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "paper"
        self.path = preference_path(self.root)

    def test_prestart_edits_merge_profiles_compare_revisions_and_skip_unchanged_writes(self):
        self.assertEqual(read_preferences(self.root), Preferences())
        review = ReviewOptions(enabled=True, hours=8, ask_ai=True)
        first = save_preferences(self.root, 0, profiles={"aggressive": FAST}, review=review)
        with self.assertRaisesRegex(ValueError, "STALE_SETTINGS"):
            save_preferences(self.root, 0, profiles={"conservative": SAFE}, review=None)
        self.assertEqual(read_preferences(self.root), first)
        second = save_preferences(self.root, 1, profiles={"conservative": SAFE}, review=None)
        self.assertEqual(second, Preferences(2, PROFILES, review, first.epoch))
        with patch("fly.runtime.preferences._write", side_effect=AssertionError):
            same = save_preferences(self.root, 2, profiles=PROFILES, review=review)
            self.assertEqual(same, second)
        self.assertEqual(read_preferences(self.root), second)
        self.assertFalse(self.root.exists())

    def test_partial_validation_or_interrupted_replace_never_partially_publishes(self):
        current = save_preferences(self.root, 0, profiles=PROFILES, review=None)
        before = set(self.path.parent.iterdir())
        for invalid in ({"other": SAFE}, {"aggressive": FAST | {"adverse_limit": 6}}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                save_preferences(self.root, 1, profiles=invalid, review=ReviewOptions(enabled=True))
        with patch("fly.runtime.preferences.os.replace", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                save_preferences(self.root, 1, profiles={}, review=ReviewOptions(enabled=True))
        self.assertEqual(set(self.path.parent.iterdir()), before)
        self.assertEqual(read_preferences(self.root), current)

    def test_hybrid_preview_uses_dashboard_schedule_only_after_explicit_review_save(self):
        with Store(self.root / "paper.sqlite", compact=True) as db:
            actor = LiveSession(db, Controlled(db), start_ms=T, payload=payload("aggressive"))
            for row in stream(mark(0), book(0)):
                actor.add(row)
            actor.pulse(T + 1)
            actor.worker.answer("WAIT")
            actor.pulse(T + 10)
            actor.pulse(T + 11)
            actor.close(T + 25)
        legacy = Options(actor.recorder.session, 1, ReviewOptions(hours=7, rounds=9))
        (self.root / "settings.json").write_text(json.dumps(asdict(legacy)))
        original = hybrid_preview(self.root)["review_schedule"]
        self.assertEqual((original["hours"], original["rounds"]), (7, 9))
        save_preferences(self.root, 0, profiles=PROFILES, review=None)
        self.assertEqual(hybrid_preview(self.root)["review_schedule"], original)
        review = ReviewOptions(enabled=True, hours=8, rounds=3, min_hours=2)
        save_preferences(self.root, 1, profiles={}, review=review)
        preview = hybrid_preview(self.root)
        self.assertEqual(preview["brief"]["schedule"], review.cadence().details("PREVIEW"))
        self.assertEqual(preview["review_schedule"]["cooldown_until_ms"], T + 2 * 3_600_000)
        override = hybrid_preview(self.root, legacy.review.cadence())
        self.assertEqual(override["review_schedule"], original)
        self.assertFalse((self.root / "review/history.sqlite").exists())

    def test_reject_untrusted_files_and_invalid_settings(self):
        row = asdict(Preferences(1, PROFILES, ReviewOptions(enabled=True), "a" * 32))
        for invalid in (
            {"revision": True},
            {"epoch": None},
            {"retention": False},
            {"profiles": {"conservative": SAFE | {"first_multiple": "1"}}},
            {"review": row["review"] | {"ask_ai": "false"}},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.path.write_text(json.dumps(row | invalid))
                read_preferences(self.root)
        self.path.write_text(json.dumps(row) + " " * 2049)
        with self.assertRaises(ValueError):
            read_preferences(self.root)
        self.path.write_text(json.dumps(row))
        self.path.chmod(0o666)
        with self.assertRaises(ValueError):
            read_preferences(self.root)
        self.path.chmod(0o600)
        self.path.rename(self.root)
        self.path.symlink_to(self.root)
        with self.assertRaises((ValueError, OSError)):
            read_preferences(self.root)


class ControlledSettingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "paper"
        self.actor = SimpleNamespace(
            model="offline",
            worker=SimpleNamespace(review_settings=object()),
            recorder=SimpleNamespace(session="test", review_gate=None),
            stopping=False,
            failed=False,
            pending_review=None,
            review_vote=None,
            set_risk_profiles=Mock(),
        )

    def start(self):
        return SessionSettings(self.actor, self.root, controlled=True)

    async def test_defaults_survive_restart_and_local_settings_cannot_override_dashboard(self):
        self.actor.model = "mock"
        settings = self.start()
        snapshot = settings.snapshot()
        self.assertTrue(snapshot["review"]["enabled"])
        self.assertFalse(snapshot["review_active"])
        self.assertTrue(snapshot["retention"]["enabled"])
        self.assertTrue(settings.review_epoch)
        self.assertEqual(self.start().review_epoch, settings.review_epoch)
        with self.assertRaisesRegex(ValueError, "DASHBOARD_SETTINGS_ONLY"):
            await settings.update({"retention": {"enabled": False}}, expected_revision=0)
        self.assertFalse(self.root.exists())

    async def test_explicit_legacy_schedule_survives_risk_edits_until_dashboard_override(self):
        self.root.mkdir()
        legacy = asdict(Options("test", revision=4, review=ReviewOptions(hours=8)))
        del legacy["retention"], legacy["review"]["ask_ai"]
        path = self.root / "settings.json"
        path.write_text(json.dumps(legacy))
        save_preferences(self.root, 0, profiles=PROFILES, review=None)
        settings = self.start()
        self.assertEqual(settings.snapshot()["review"], asdict(ReviewOptions(hours=8)))
        self.assertIsNone(settings.reviewer)
        self.assertTrue(settings.snapshot()["retention"]["enabled"])
        self.actor.set_risk_profiles.assert_called_once_with(PROFILES)
        review = ReviewOptions(enabled=True, hours=6, mode="fixed")
        saved = save_preferences(self.root, 1, profiles={}, review=review)
        await settings.refresh_preferences()
        self.assertEqual(settings.review_epoch, saved.epoch)
        self.assertEqual(settings.reviewer.hours, 6)
        self.assertIsNone(settings.reviewer.cadence)
        self.assertEqual(self.start().snapshot(), settings.snapshot())
        self.assertEqual(json.loads(path.read_text()), legacy)

    async def test_legacy_epoch_survives_restart_and_local_sessions_ignore_dashboard(self):
        self.root.mkdir()
        legacy = Options("test", 5, ReviewOptions(enabled=True, hours=8), "b" * 32)
        (self.root / "settings.json").write_text(json.dumps(asdict(legacy)))
        save_preferences(self.root, 0, profiles=PROFILES, review=None)
        controlled = self.start()
        self.assertEqual(controlled.review_epoch, legacy.review_epoch)
        self.assertEqual(controlled.reviewer.hours, 8)
        self.assertTrue(controlled.snapshot()["retention"]["enabled"])
        self.actor.set_risk_profiles.reset_mock()
        local = SessionSettings(self.actor, self.root)
        save_preferences(self.root, 1, profiles={}, review=ReviewOptions(enabled=False))
        await local.refresh_preferences()
        self.assertEqual(local.review_epoch, legacy.review_epoch)
        self.assertEqual(local.snapshot()["revision"], 5)
        self.assertFalse(local.snapshot()["retention"]["enabled"])
        self.actor.set_risk_profiles.assert_not_called()
        self.assertIsNone(self.start().reviewer)

    async def test_bad_startup_file_preserves_committed_risk_and_cleanup_without_new_reviews(self):
        path = preference_path(self.root)
        path.write_text("{")
        settings = self.start()
        self.assertEqual(settings.snapshot()["error"], "INVALID_SETTINGS")
        self.assertTrue(settings.snapshot()["retention"]["enabled"])
        self.assertIsNone(settings.reviewer)
        self.actor.set_risk_profiles.assert_not_called()
        path.unlink()
        save_preferences(self.root, 0, profiles=PROFILES, review=ReviewOptions(enabled=True))
        await settings.refresh_preferences()
        self.assertIsNone(settings.snapshot()["error"])
        self.assertTrue(settings.snapshot()["review_active"])
        self.actor.set_risk_profiles.assert_called_once_with(PROFILES)

    async def test_same_revision_is_idempotent_only_when_file_contents_match(self):
        saved = save_preferences(self.root, 0, profiles=PROFILES, review=None)
        settings = self.start()
        path = preference_path(self.root)
        replacement = path.with_suffix(".replacement")
        replacement.write_bytes(path.read_bytes())
        replacement.replace(path)
        await settings.refresh_preferences()
        self.assertIsNone(settings.snapshot()["error"])
        self.assertEqual(settings.snapshot()["revision"], saved.revision)
        replacement.write_text(json.dumps(asdict(saved) | {"profiles": {"conservative": SAFE}}))
        replacement.replace(path)
        with self.assertRaisesRegex(ValueError, "STALE_SETTINGS"):
            await settings.refresh_preferences()
        self.actor.set_risk_profiles.assert_called_once_with(PROFILES)

    async def test_risk_only_edits_preserve_review_but_toggle_revokes_unapplied_suggestion(self):
        review = ReviewOptions(enabled=True)
        first = save_preferences(self.root, 0, profiles={}, review=review)
        settings = self.start()
        actor, reviewer = self.actor, settings.reviewer
        actor.review_vote = actor.pending_review = actor.recorder.review_gate = token = object()
        save_preferences(self.root, 1, profiles=PROFILES, review=None)
        await settings.refresh_preferences()
        self.assertIs(settings.reviewer, reviewer)
        self.assertIs(actor.review_vote, token)
        self.assertIs(actor.recorder.review_gate, token)
        self.assertIs(actor.pending_review, token)
        self.assertEqual(settings.review_epoch, first.epoch)
        # Both edits can happen during one watcher interval.
        save_preferences(self.root, 2, profiles={}, review=ReviewOptions(enabled=False))
        saved = save_preferences(self.root, 3, profiles={}, review=review)
        with patch.object(reviewer, "retire", wraps=reviewer.retire) as retire:
            await settings.refresh_preferences()
            retire.assert_called_once()
        self.assertEqual(settings.review_epoch, saved.epoch)
        self.assertNotEqual(settings.review_epoch, first.epoch)
        self.assertIsNot(settings.reviewer, reviewer)
        self.assertIsNone(actor.pending_review)
        self.assertIsNone(actor.review_vote)
        self.assertIsNone(actor.recorder.review_gate)

    async def test_watcher_rejects_bad_revision_without_losing_last_good_then_recovers(self):
        save_preferences(self.root, 0, profiles=PROFILES, review=ReviewOptions(enabled=True))
        settings = self.start()
        reviewer = settings.reviewer
        path = preference_path(self.root)
        good = path.read_bytes()
        path.write_text("{")
        with patch("fly.runtime.settings.asyncio.sleep", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await settings.watch_preferences()
        self.assertEqual(settings.snapshot()["error"], "INVALID_SETTINGS")
        self.assertEqual(settings.snapshot()["revision"], 1)
        self.assertIs(settings.reviewer, reviewer)
        self.actor.set_risk_profiles.assert_called_once_with(PROFILES)
        path.write_bytes(good)
        save_preferences(self.root, 1, profiles={}, review=ReviewOptions(enabled=False))
        await settings.refresh_preferences()
        self.assertIsNone(settings.snapshot()["error"])
        self.assertEqual(settings.snapshot()["revision"], 2)
        self.assertIsNone(settings.reviewer)

    async def test_unchanged_stamp_skips_reads_and_shutdown_never_publishes(self):
        settings = self.start()
        with patch("fly.runtime.settings.read_preferences", side_effect=AssertionError):
            await settings.refresh_preferences()
        save_preferences(self.root, 0, profiles=PROFILES, review=None)
        self.actor.set_risk_profiles.reset_mock()
        self.actor.stopping = True
        await settings.refresh_preferences()
        self.actor.set_risk_profiles.assert_not_called()
        self.assertEqual(settings.snapshot()["revision"], 0)

    async def test_hot_reload_replaces_flat_inflight_prompt_and_replays_once(self):
        with Store(self.root / "paper.sqlite", compact=True) as db:
            actor = LiveSession(db, Controlled(db), start_ms=T, payload=payload("aggressive"))
            actor.settings = SessionSettings(actor, self.root, controlled=True)
            for row in stream(mark(0), book(0)):
                actor.add(row)
            actor.pulse(T + 1)
            self.assertTrue(actor.worker.busy)
            save_preferences(self.root, 0, profiles=PROFILES, review=None)
            await actor.settings.refresh_preferences()
            actor.pulse(T + 2)
            actor.pulse(T + 3)
            self.assertEqual(len(actor.worker.cancelled), 1)
            self.assertEqual(db.state.config.first_multiple, Decimal("0.7"))
            self.assertEqual(db.state.config_version, 2)
            self.assertFalse(db.state.account.qty or db.state.orders)
            actor.close(T + 30)
            self.assertTrue(db.verify())

    async def test_slow_watcher_cannot_restore_an_earlier_revision_after_entry_check(self):
        settings = self.start()
        save_preferences(self.root, 0, profiles=PROFILES, review=None)

        async def interleave(fn, *args):
            result = fn(*args)
            if fn is read_preferences:
                save_preferences(self.root, 1, profiles={"aggressive": SAFE}, review=None)
                self.assertTrue(settings.sync_for_entry())
            return result

        with patch("fly.runtime.settings.asyncio.to_thread", side_effect=interleave):
            await settings.refresh_preferences()
        self.assertEqual(settings.snapshot()["revision"], 2)
        self.assertEqual(self.actor.set_risk_profiles.call_count, 2)
        self.actor.set_risk_profiles.assert_called_with(dict(aggressive=SAFE, conservative=SAFE))
