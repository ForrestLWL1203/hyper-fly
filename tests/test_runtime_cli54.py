"""Fresh, resumed and signalled CLI runs without network or paid providers."""

import asyncio
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import count
import json
from pathlib import Path
import signal
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fly.runtime import __main__ as cli
from fly.store import Store
from tests.market.test_paper import T, book, line, mark


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.out = self.root / "run"
        self.path = self.out / "paper.sqlite"
        self.budget = self.root / "costs.sqlite"
        self.api = ["--send", "--provider", "deepseek", "--db", str(self.budget)]
        self.env = {key: "test-only-placeholder" for key in cli.KEYS.values()}
        self.enterContext(patch.object(cli.os, "environ", self.env))
        self.clock = self.enterContext(patch.object(cli, "wall_ms", side_effect=count(T)))
        self.collect = self.enterContext(patch.object(cli, "collect", side_effect=self.feed))
        self.worker = self.enterContext(
            patch.object(cli, "Worker", side_effect=lambda *_a, **_kw: cli.IdleWorker())
        )
        self.signals = {}
        # Capture the registered callbacks without delivering OS signals to the test runner.
        run = asyncio.run

        def runner(coro):
            async def invoke():
                loop = asyncio.get_running_loop()

                def install(sig, func, *args):
                    self.signals[sig] = lambda: func(*args)

                with (
                    patch.object(loop, "add_signal_handler", side_effect=install),
                    patch.object(loop, "remove_signal_handler"),
                ):
                    return await coro

            return run(invoke())

        self.enterContext(patch.object(cli.asyncio, "run", side_effect=runner))

    @staticmethod
    def warm(session):
        at = cli.wall_ms() - T
        session.add(line(*mark(at)))
        session.add(line(*book(at)))
        session.pulse(cli.wall_ms())

    async def feed(self, session, **kwargs):
        self.warm(session)
        for _ in range(3):
            session.pulse(cli.wall_ms())
        return dict(session.report(), stopped="duration")

    def invoke(self, *args, follow=False):
        duration = ["--follow"] if follow else ["--duration", "10"]
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--out", str(self.out), *duration, *args])
        return code, json.loads(out.getvalue()) if out.getvalue() else {}, err.getvalue()

    def read(self):
        with Store(self.path, readonly=True) as db:
            self.assertTrue(db.verify())
            return db.decision_checkpoint()

    def test_resume_uses_original_init_trader_style_and_continues_one_journal(self):
        init = self.root / "init.json"
        example = json.loads(cli.EXAMPLE.read_text())
        example["payload"]["initial_cash"] = "7364"
        init.write_text(json.dumps(example))
        style = self.root / "style.md"
        style.write_text("保持耐心")
        self.assertEqual(
            self.invoke("--trader", "baseline", "--style", str(style), "--init", str(init))[0], 0
        )
        before = self.read()
        style.write_text("此版本没有要求替换")
        code, summary, err = self.invoke("--resume")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(summary["trader"], "baseline")
        cp = self.read()
        self.assertEqual(cp["style"], "保持耐心")
        self.assertEqual(cp["recorder"]["session"], before["recorder"]["session"])
        self.assertGreater(cp["cursor"], before["cursor"])
        with Store(self.path, readonly=True) as db:
            self.assertEqual(db.state.account.initial_cash, 7364)
            self.assertEqual(sum(e.kind == "Init" for batch in db.history() for e in batch), 1)
        report = json.loads((self.out / "decisions.json").read_text())
        self.assertEqual(len(report["decisions"]), 2)
        self.assertEqual(len({r["command_id"] for r in report["decisions"]}), 2)
        self.assertNotIn("test-only-placeholder", json.dumps(report))
        self.worker.assert_not_called()

    def test_unsafe_or_foreign_paths_are_never_initialized_by_resume(self):
        self.assertIn("NO_SESSION_TO_RESUME", self.invoke("--resume")[2])
        self.assertFalse(self.out.exists())
        self.out.mkdir()
        self.path.touch()
        self.assertIn("NO_SESSION_TO_RESUME", self.invoke("--resume")[2])
        self.assertEqual(self.path.stat().st_size, 0)
        with sqlite3.connect(self.path) as foreign:
            foreign.execute("CREATE TABLE foreign_table(id)")
        before = self.path.read_bytes()
        self.assertIn("NOT_LIVE_SESSION", self.invoke("--resume")[2])
        self.assertEqual(before, self.path.read_bytes())
        foreign.close()
        original = self.path.rename(self.root / "original.sqlite")
        self.path.symlink_to(original)
        self.assertIn("NO_SESSION_TO_RESUME", self.invoke("--resume")[2])
        self.assertEqual(before, original.read_bytes())
        self.collect.assert_not_awaited()

    def test_trader_handover_preserves_saved_style_without_reading_default_style(self):
        style = self.root / "first.md"
        style.write_text("严格复核")
        self.assertEqual(self.invoke("--trader", "baseline", "--style", str(style))[0], 0)
        read_text = Path.read_text

        def read(file, *args, **kwargs):
            if file in {style, cli.ROOT / "memory/current.md"}:
                raise FileNotFoundError
            return read_text(file, *args, **kwargs)

        with patch.object(Path, "read_text", read):
            code, summary, err = self.invoke("--resume", "--trader", "proactive")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(summary["trader"], "proactive")
        self.assertEqual(self.read()["style"], "严格复核")
        report = json.loads((self.out / "decisions.json").read_text())
        self.assertIn("HANDOVER", report["wakeups"][-1]["reasons"])
        replacement = self.root / "next.md"
        replacement.write_text("观察回撤")
        self.assertEqual(self.invoke("--resume", "--style", str(replacement))[0], 0)
        self.assertEqual(self.read()["style"], "观察回撤")

    def test_reject_changed_init_duplicate_writer_and_clock_rollback(self):
        self.assertEqual(self.invoke()[0], 0)
        before = self.read()
        config = json.loads(cli.EXAMPLE.read_text())
        config["payload"]["initial_cash"] = "5010"
        init = self.root / "different.json"
        init.write_text(json.dumps(config))
        self.assertIn("INIT_MISMATCH", self.invoke("--resume", "--init", str(init))[2])
        with Store(self.path, compact=True):
            self.assertIn("WRITER_ALREADY_ACTIVE", self.invoke("--resume")[2])
        self.clock.side_effect = None
        self.clock.return_value = T - 100
        self.assertIn("LIVE_CLOCK_REVERSED", self.invoke("--resume")[2])
        self.assertEqual(before, self.read())
        self.collect.assert_awaited_once()

    def test_provider_switch_and_explicit_mock_retain_budget_identity(self):
        self.assertEqual(self.invoke(*self.api, "--init", str(cli.EXAMPLE))[0], 0)
        identity = self.read()["runtime"]["binding"]["budget_id"]
        self.assertIn("EXPLICIT_MODE_REQUIRED", self.invoke("--resume")[2])
        wrong = self.root / "new.sqlite"
        self.assertIn("BUDGET_IDENTITY_MISMATCH", self.invoke("--resume", *self.api[:-1], str(wrong))[2])
        self.assertFalse(wrong.exists())
        qwen = ["qwen" if a == "deepseek" else a for a in self.api]
        code, summary, err = self.invoke("--resume", *qwen)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(summary["model"], "qwen")
        self.assertEqual(self.worker.call_args.kwargs["expected_identity"], identity)
        code, summary, err = self.invoke("--resume", "--mock", "--db", str(self.budget))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(summary["mode"], "mock")
        self.assertEqual(self.read()["runtime"]["binding"]["budget_id"], identity)
        self.assertEqual(self.worker.call_count, 2)
        self.assertEqual(self.invoke("--resume", *self.api)[0], 0)
        self.assertEqual(self.worker.call_args.kwargs["expected_identity"], identity)

    def test_missing_or_corrupt_legacy_news_has_no_effect_on_runtime_or_resume(self):
        news = self.root / "news.sqlite"
        self.assertEqual(self.invoke("--news-db", str(news))[0], 0)
        self.assertFalse(news.exists())
        self.assertEqual(self.invoke("--resume")[0], 0)
        news.write_bytes(b"unreadable")
        self.assertEqual(self.invoke("--resume", "--news-db", str(news))[0], 0)
        self.assertEqual(news.read_bytes(), b"unreadable")
        self.assertIsNone(self.read()["runtime"]["news"])

    def test_stop_signals_close_pending_calls_and_export_follow_and_duration(self):
        for sig, follow in ((signal.SIGTERM, True), (signal.SIGINT, False)):
            with self.subTest(sig=sig):
                final = []

                async def stop(session, *, duration, with_history):
                    self.assertEqual(duration, None if follow else 10)
                    self.warm(session)
                    self.assertTrue(session.pending)
                    try:
                        self.signals[sig]()
                        self.signals[sig]()  # duplicate signal cannot cancel cleanup
                        await asyncio.Event().wait()
                    finally:
                        # Public collector can still emit a final gap during shutdown.
                        session.add(
                            dict(
                                venue="hl",
                                kind="gap",
                                recv_ms=cli.wall_ms(),
                                payload=dict(stream="settlement", active=True, reason="PENDING"),
                            )
                        )
                        final.append(True)

                self.collect.side_effect = stop
                with patch.object(cli.IdleWorker, "poll", return_value=None):
                    code, summary, err = self.invoke(
                        *(["--resume"] if self.out.exists() else []), follow=follow
                    )
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(summary["market"]["stopped"], sig.name)
                self.assertEqual(final, [True])
                report = json.loads((self.out / "decisions.json").read_text())
                self.assertEqual(report["decisions"][-1]["reason"], "INTERRUPTED")
                self.assertIsNone(self.read()["in_flight"])
                self.assertIn("STOP_REQUESTED", (self.out / "paper.sqlite.log.jsonl").read_text())

    def test_collector_cleanup_failure_cannot_look_like_graceful_shutdown(self):
        async def fault(session, **kwargs):
            self.warm(session)
            self.signals[signal.SIGTERM]()
            try:
                await asyncio.Event().wait()
            finally:
                raise OSError("private failure")

        self.collect.side_effect = fault
        code, _, err = self.invoke(follow=True)
        self.assertEqual(code, 1)
        self.assertIn("IO_ERROR", err)
        self.assertNotIn("private", err)
        self.assertFalse((self.out / "index.json").exists())

    def test_session_settings_restore_without_review_arguments_and_never_upgrade_mock(self):
        def local_worker(profile, db, *, expected_identity, **kwargs):
            worker = cli.IdleWorker()
            worker.review_settings = (profile, db, expected_identity, None, None)
            return worker

        async def edit(session, **kwargs):
            self.warm(session)
            self.assertFalse(session.settings.snapshot()["review_active"])
            saved = await session.settings.update(
                {"review": {"enabled": True, "hours": 8, "rounds": 6}}, expected_revision=0
            )
            self.assertTrue(saved["review_active"])
            return session.report()

        def view():
            return json.loads((self.out / "status.json").read_text())["settings"]

        self.worker.side_effect = local_worker
        self.collect.side_effect = edit
        with patch("fly.models.transport.post") as post:
            self.assertEqual(self.invoke(*self.api, "--init", str(cli.EXAMPLE), follow=True)[0], 0)
            saved = view()
            self.assertEqual(saved["revision"], 1)
            self.assertEqual(saved["review"]["rounds"], 6)
            self.collect.side_effect = self.feed
            self.assertEqual(self.invoke("--resume", *self.api)[0], 0)
            self.assertEqual(view(), saved)
            self.assertEqual(self.invoke("--resume", "--mock", "--db", str(self.budget))[0], 0)
            self.assertEqual(view()["review"], saved["review"])
            self.assertFalse(view()["review_active"])
            self.assertFalse(view()["review_available"])
            post.assert_not_called()

    def test_follow_switch_file_is_opt_in_and_cancels_watcher_on_exit(self):
        switch = self.root / "switch.json"
        self.assertIn(
            "SWITCH_REQUIRES_FOLLOW_API", self.invoke("--switch-file", str(switch), follow=True)[2]
        )
        args = (*self.api, "--init", str(cli.EXAMPLE), "--switch-file")
        self.assertIn("SWITCH_REQUIRES_FOLLOW_API", self.invoke(*args, str(switch))[2])
        self.assertIn(
            "SWITCH_PATH_CONFLICT", self.invoke(*args, str(self.out / "index.json"), follow=True)[2]
        )
        self.assertFalse(self.out.exists())
        watcher = []

        async def inspect(session, clock):
            watcher.append(session)
            try:
                await asyncio.Event().wait()
            finally:
                watcher.append("cancelled")

        with patch.object(cli, "SwitchFile") as switcher:
            switcher.return_value.run = inspect
            code, _, err = self.invoke(*args, str(switch), follow=True)
            self.assertEqual((code, err), (0, ""))
            switcher.assert_called_once_with(
                switch,
                config=None,
                db=self.budget.resolve(),
                budget_id=self.read()["runtime"]["binding"]["budget_id"],
            )
        status = json.loads((self.out / "status.json").read_text())
        self.assertFalse(status["running"])
        self.assertEqual(status["session"], self.read()["recorder"]["session"])
        self.assertGreaterEqual(status["free_mb"], 0)
        self.assertGreater(status["paper_mb"] + status["paper_wal_mb"], 0)
        self.assertGreaterEqual(status["review_mb"], 0)
        self.assertNotIn("test-only-placeholder", json.dumps(status))
        self.assertEqual(watcher, [self.collect.call_args.args[0], "cancelled"])
