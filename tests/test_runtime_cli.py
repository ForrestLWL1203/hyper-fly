"""Exercise the live CLI with a local collector and zero model/network access."""

import asyncio
from contextlib import redirect_stderr, redirect_stdout
from decimal import getcontext
from io import StringIO
from itertools import count
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fly.news.store import Store as NewsStore
from fly.precision import CONTEXT
from fly.runtime import __main__ as cli
from fly.store import Store
from tests.market.test_paper import T, book, line, mark


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.out = self.root / "run"
        self.db = self.root / "costs.sqlite"
        self.send = [
            "--send",
            "--init",
            str(cli.EXAMPLE),
            "--provider",
            "deepseek",
            "--daily-limit",
            "2",
            "--db",
            str(self.db),
        ]
        self.env = {}
        self.enterContext(patch.object(cli.os, "environ", self.env))
        self.enterContext(patch.object(cli, "wall_ms", side_effect=count(T)))
        self.collect = self.enterContext(patch.object(cli, "collect"))
        self.worker = self.enterContext(patch.object(cli, "Worker"))
        self.worker.return_value = cli.IdleWorker()

    def invoke(self, *extra):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--out", str(self.out), "--duration", "9", *extra])
        return code, out.getvalue(), err.getvalue()

    def test_review_cannot_enable_billing_or_overwrite_the_api_ledger(self):
        for args in (
            ["--auto-review"],
            ["--review-hours", "6"],
            ["--review-rounds", "5"],
            ["--review-min-hours", "2"],
            ["--review-mode", "fixed"],
        ):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.invoke(*args)
        self.env["DEEPSEEK_API_KEY"] = "fake-key-never-send"
        for name in ("current.md", "history.sqlite"):
            self.out = self.root / name
            path = self.out / "review" / name
            self.assertIn("BUDGET_PATH_CONFLICT", self.invoke(*self.send, "--db", str(path))[2])
            self.assertFalse(path.exists())
        self.collect.assert_not_called()

    def test_idle_uses_public_market_and_periodic_pulse_then_exports(self):
        news = self.root / "news.sqlite"
        with NewsStore(news, create=True):
            pass
        pulses = []

        async def feed(session, *, duration, with_history):
            self.assertEqual(duration, 9)
            self.assertFalse(with_history)
            self.assertEqual(getcontext().prec, CONTEXT.prec)
            self.assertIsNone(session.recorder.news)
            self.assertEqual(session.calendar.path, self.out / "calendar.json")
            session.add(line(*mark(0)))
            session.add(line(*book(0)))
            ready = asyncio.Event()
            pulse = session.pulse

            def tick(now):
                pulses.append(now)
                pulse(now)
                if len(pulses) >= 2:
                    ready.set()

            session.pulse = tick
            await asyncio.wait_for(ready.wait(), timeout=2)
            session.flush()
            return session.report()

        self.collect.side_effect = feed
        with (
            patch("fly.news.store.Store", wraps=NewsStore) as reader,
            patch.object(cli, "load") as load,
        ):
            code, out, error = self.invoke("--news-db", str(news), "--no-history")
            reader.assert_not_called()
            load.assert_not_called()
        self.assertEqual((code, error), (0, ""))
        summary = json.loads(out)
        self.assertEqual(
            (summary["mode"], summary["trader"], summary["frames"]), ("mock", "proactive", 1)
        )
        self.assertEqual(summary["market"]["rows"], 2)
        self.worker.assert_not_called()
        self.assertFalse(self.db.exists())
        self.assertGreaterEqual(len(pulses), 2)
        self.assertTrue((self.out / "paper.sqlite.log.jsonl").is_file())
        self.assertFalse(Path(str(self.out) + ".log.jsonl").exists())
        with Store(self.out / "paper.sqlite", readonly=True) as ledger:
            self.assertTrue(ledger.compact)
        index = json.loads((self.out / "index.json").read_text())
        evidence = json.loads((self.out / index["decisions"]).read_text())
        self.assertEqual(evidence["budget"]["mode"], "mock")
        self.assertEqual(evidence["decisions"][0]["action"], "WAIT")
        self.assertEqual(evidence["decisions"][0]["outcome"], "ACCEPTED")
        self.assertIsNone(evidence["in_flight"])
        self.assertTrue((self.out / index["frames"][0]["file"]).is_file())
        self.assertIn("OUTPUT_EXISTS", self.invoke()[2])
        self.collect.assert_awaited_once()

    def test_no_implicit_billing_or_abbreviated_send(self):
        self.env["DEEPSEEK_API_KEY"] = "fake-key-never-send"
        for args in (
            self.send[1:],
            ["--send"],
            self.send[:3] + self.send[5:],
            ["--send", *self.send[3:]],
            [*self.send, "--daily-limit", "0"],
            [*self.send, "--daily-limit", "1e2"],
            [*self.send, "--call-limit", "-1"],
            ["--duration", "0"],
        ):
            with self.subTest(args=args):
                self.assertEqual(self.invoke(*args)[0], 1)
        for bad in ("--sen", "--api-key=fake-key-never-send", "--replay"):
            with self.assertRaises(SystemExit) as error:
                self.invoke(bad, *self.send[1:])
            self.assertEqual(error.exception.code, 2)
        self.assertFalse(self.out.exists() or self.db.exists())
        self.collect.assert_not_awaited()
        self.worker.assert_not_called()

    def test_paid_preflight_rejects_missing_or_malformed_key_and_bad_catalog(self):
        for key in ("", "in valid", "invalid\n", "非ASCII"):
            self.env["DEEPSEEK_API_KEY"] = key
            self.assertIn("MISSING_OR_INVALID_KEY", self.invoke(*self.send)[2])
        catalog = self.root / "bad.toml"
        catalog.write_text("user-secret=do-not-print")
        self.assertEqual(
            self.invoke(*self.send, "--config", str(catalog))[2], "runtime: INVALID_CATALOG\n"
        )
        self.assertFalse(self.out.exists() or self.db.exists())
        self.worker.assert_not_called()
        self.collect.assert_not_awaited()

    def test_init_contract_requires_exact_v2_object(self):
        file = self.root / "init.json"
        example = json.loads(cli.EXAMPLE.read_text())
        for raw in (
            "{}",
            '{"kind":"Init","kind":"Init","payload":{}}',
            json.dumps(dict(example, unknown="private")),
            json.dumps(dict(example, kind="Command")),
            json.dumps(dict(example, payload=dict(example["payload"], execution_version=1))),
        ):
            file.write_text(raw)
            self.assertEqual(self.invoke("--init", str(file))[0], 1)
        self.assertFalse(self.out.exists())
        self.collect.assert_not_awaited()

    def test_explicit_send_passes_profile_limits_and_budget_to_export(self):
        self.env["DEEPSEEK_API_KEY"] = "fake-key-never-send"
        self.collect.return_value = {"rows": 0}
        style = self.root / "style.md"
        style.write_text("测试")
        with patch.object(cli, "export", wraps=cli.export) as export:
            code, out, err = self.invoke(
                *self.send, "--call-limit", "0.5", "--trader", "baseline", "--style", str(style)
            )
        self.assertEqual(code, 0)
        self.assertIn("--daily-limit is deprecated and ignored", err)
        self.assertEqual(json.loads(out)["mode"], "api")
        self.assertEqual(json.loads(out)["model"], "deepseek")
        self.assertEqual(self.worker.call_args.args[0].provider, "deepseek")
        self.assertEqual(self.worker.call_args.args[1], self.db.resolve())
        with cli.Budget(self.db) as costs:
            self.assertEqual(
                self.worker.call_args.kwargs,
                dict(call_limit="0.5", expected_identity=costs.identity),
            )
        self.assertIsInstance(export.call_args.kwargs["costs"], cli.Budget)
        self.assertTrue(self.db.is_file())
        self.assertTrue(self.collect.call_args.kwargs["with_history"])
        self.assertEqual(self.collect.call_args.args[0].recorder.texts.style, "测试")
        self.assertEqual(export.call_args.kwargs["trader"], "baseline")
        self.assertNotIn("fake-key", out)

    def test_billing_ledger_cannot_alias_the_export(self):
        self.env["DEEPSEEK_API_KEY"] = "fake-key-never-send"
        ledger = self.out / "decisions.json"
        self.assertIn("BUDGET_PATH_CONFLICT", self.invoke(*self.send, "--db", str(ledger))[2])
        self.assertFalse(ledger.exists())
        self.worker.assert_not_called()
        self.collect.assert_not_awaited()

    def test_async_cleanup_never_prints_event_loop_context(self):
        async def feed(*args, **kwargs):
            asyncio.get_running_loop().call_exception_handler(
                dict(message="private header", exception=ValueError("private payload"))
            )
            raise KeyboardInterrupt("private message")

        self.collect.side_effect = feed
        self.assertEqual(self.invoke(), (130, "", "runtime: INTERRUPTED\n"))
        logs = (self.out / "paper.sqlite.log.jsonl").read_text()
        self.assertIn("ASYNC_TASK_FAILED", logs)
        self.assertNotIn("private", logs)

    def test_collector_failure_aborts_session_and_redacts_nested_errors(self):
        self.collect.side_effect = ExceptionGroup(
            "private label", [ValueError("private payload"), ConnectionError("private header")]
        )
        with patch.object(
            cli.LiveSession, "abort", autospec=True, side_effect=cli.LiveSession.abort
        ) as abort:
            self.assertEqual(self.invoke(), (1, "", "runtime: RUNTIME_ERROR\n"))
            abort.assert_called_once()
        logs = (self.out / "paper.sqlite.log.jsonl").read_text()
        self.assertNotIn("private", logs)
        self.assertIn("FAILED", logs)
        self.assertFalse((self.out / "index.json").exists())

    def test_timer_failure_cancels_feed_and_aborts(self):
        stopped = []

        async def blocked(*args, **kwargs):
            try:
                await asyncio.sleep(2)
            finally:
                stopped.append(True)

        self.collect.side_effect = blocked
        with patch.object(cli.LiveSession, "pulse", side_effect=ValueError("LIVE_CLOCK_REVERSED")):
            self.assertEqual(self.invoke(), (1, "", "runtime: LIVE_CLOCK_REVERSED\n"))
        self.assertEqual(stopped, [True])
        self.assertFalse((self.out / "index.json").exists())

    def test_init_interruption_closes_worker(self):
        self.env["DEEPSEEK_API_KEY"] = "fake-key-never-send"
        with (
            patch.object(cli, "LiveSession", side_effect=KeyboardInterrupt),
            patch.object(self.worker.return_value, "close") as close,
        ):
            self.assertEqual(
                self.invoke(*self.send[:5], *self.send[7:]), (130, "", "runtime: INTERRUPTED\n")
            )
            close.assert_called_once()
        self.collect.assert_not_awaited()
