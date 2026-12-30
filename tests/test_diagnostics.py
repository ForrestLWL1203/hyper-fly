"""No network, model, wallet, or wall-clock sleeps."""

from contextlib import redirect_stdout, redirect_stderr
import asyncio
import io
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from fly import diagnostics
from fly.__main__ import main
from fly.market.sources import live
from fly.news import collector
from fly.news.sources import http
from fly.news.store import Store as News
from tests.news.test_collector import RSS


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "paper.sqlite"
        self.log = Path(str(self.path) + ".log.jsonl")

    def rows(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_committed_review_and_deferral_log_metadata_only(self):
        with diagnostics.trace(self.path, "runtime", "follow"):
            diagnostics.decision(
                {
                    "review_applied": {
                        "id": "a" * 64,
                        "action": "TRY",
                        "at_ms": 5,
                        "guidance": "sensitive content",
                    }
                },
                batch=2,
            )
            diagnostics.decision({"review_skipped": "STYLE_OR_SESSION_CHANGED"}, batch=3)
            diagnostics.decision(
                {"deferred": {"at_ms": 10, "reasons": ["SCHEDULED"]}, "deferred_reason": "NEWS_BUSY"},
                batch=4,
            )
        logs = {r["event"]: r for r in self.rows()}
        self.assertEqual(logs["ROOT_PROMPT_APPLIED"]["action"], "TRY")
        self.assertEqual(logs["ROOT_PROMPT_SKIPPED"]["batch"], 3)
        self.assertEqual(logs["DECISION_DEFERRED"]["reason"], "NEWS_BUSY")
        self.assertNotIn("sensitive content", self.log.read_text())

    def test_only_committed_fills_and_no_duplicate_events_during_verify(self):
        source = Path(__file__).parent / "scenarios/ioc_partial_stop.jsonl"
        args = ["--db", str(self.path)]
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["replay", str(source), *args]), 0)
        self.assertTrue(json.loads(output.getvalue()))
        rows = self.rows()
        self.assertEqual(
            [r["event"] for r in rows if r["event"].startswith("STOP")],
            ["STOP_LOCKED", "STOP_TRIGGERED"],
        )
        fills = [r for r in rows if r["event"] == "FILL"]
        self.assertEqual(fills[-1]["px"], "83900")
        self.assertTrue(fills[-1]["order_id"].startswith("ref-"))
        self.assertIn("batch", fills[-1])
        self.assertEqual(self.log.stat().st_mode & 0o077, 0)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["verify", *args]), 0)
            self.assertEqual(main(["status", *args]), 0)
        after = self.rows()[len(rows) :]
        self.assertEqual([r["event"] for r in after], ["START", "FINISH"])
        self.assertNotEqual(rows[0]["run_id"], after[0]["run_id"])

    def test_failure_location_without_exception_text_or_untrusted_data(self):
        raw = "do-not-copy-private-data"
        with self.assertRaises(ValueError), diagnostics.trace(self.path, "market", "paper"):
            diagnostics.emit(
                "TEST",
                order_id=raw,
                command_id=raw,
                reason="INVALID:" + raw,
                prompt=raw,
                wallet=raw,
                authorization=raw,
                answer=raw,
                reasons=["watch", "mid_10s_bps"],
            )
            raise ValueError("BAD_DATA:" + raw)
        self.assertNotIn(raw, self.log.read_text())
        self.assertEqual(self.rows()[1]["reasons"], ["watch", "mid_10s_bps"])
        self.assertEqual(self.rows()[-1]["code"], "BAD_DATA")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(main(["verify", "--db", str(self.path)]), 1)
        row = self.rows()[-1]
        self.assertEqual((row["event"], row["code"]), ("FAILED", "DB_NOT_FOUND"))
        self.assertIn("__main__.py:execute:", row["location"])
        self.assertNotIn(str(self.path.parent), self.log.read_text())

    def test_database_and_filesystem_errors_retain_codes_only(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        with (
            self.assertRaises(sqlite3.OperationalError),
            diagnostics.trace(self.path, "ledger", "replay"),
        ):
            db.execute("select * from do_not_log_this")
        with self.assertRaises(OSError), diagnostics.trace(self.path, "ledger", "replay"):
            raise OSError(28, "do_not_log_this")
        first, last = [r for r in self.rows() if r["event"] == "FAILED"]
        self.assertEqual(first["code"], "SQLITE_ERROR")
        self.assertEqual(first["sqlite_errorcode"], sqlite3.SQLITE_ERROR)
        self.assertEqual(last["errno"], 28)
        self.assertNotIn("do_not_log_this", self.log.read_text())

    def test_rotation_and_throttled_warning(self):
        with diagnostics.trace(self.path, "market", "collect"):
            with patch.object(diagnostics.time, "monotonic", side_effect=[1, 2, 3, 32]):
                for _ in range(4):
                    diagnostics.emit("FEED_REJECTED", "WARNING", reason="LATE", throttle=True)
        self.assertEqual(self.rows()[-2]["skipped"], 2)
        with patch.object(diagnostics, "MAX_BYTES", 500):
            with diagnostics.trace(self.path, "market", "collect"):
                for i in range(20):
                    diagnostics.emit("SAMPLE", attempt=i)
        self.assertEqual(len(list(self.log.parent.glob("*.log.jsonl*"))), 3)
        for path in self.log.parent.glob("*.log.jsonl*"):
            self.assertLessEqual(path.stat().st_size, 500)
            for line in path.read_text().splitlines():
                self.assertIn("run_id", json.loads(line))

    def test_diagnostics_failure_warns_once_and_does_not_break_replay(self):
        source = Path(__file__).parent / "scenarios/ioc_partial_stop.jsonl"
        err = io.StringIO()
        with (
            patch.object(diagnostics._Sink, "write", side_effect=OSError("secret")),
            redirect_stderr(err),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main(["replay", str(source), "--db", str(self.path)]), 0)
        self.assertEqual(err.getvalue(), "diagnostics: LOG_WRITE_FAILED\n")
        target = self.path.read_bytes()
        self.log.symlink_to(self.path)
        with redirect_stderr(io.StringIO()), diagnostics.trace(self.path, "ledger", "verify"):
            pass
        self.assertEqual(self.path.read_bytes(), target)

    def test_disconnected_feed_backoff_and_no_wire_payload(self):
        async def failed():
            raise live._Offline("NETWORK_ERROR", 10)
            yield

        async def poll():
            with (
                patch.object(live.asyncio, "sleep", side_effect=asyncio.CancelledError),
                self.assertRaises(asyncio.CancelledError),
            ):
                await live._consume("hl", ("trade",), failed, Mock())
            with News(self.path, create=True) as db:
                fetch = Mock(
                    side_effect=[http.Response(429, retry_after=180), OSError("secret response")]
                )
                job = collector.Poller(db, fetch=fetch)
                for _ in range(2):
                    job.retry.clear()
                    await job.poll("fed.rss", RSS, Mock(), "release")

        with diagnostics.trace(self.path, "news", "collect"):
            asyncio.run(poll())
        self.assertEqual(
            [r["retry_ms"] for r in self.rows() if "retry_ms" in r], [10000, 180000, 60000]
        )
        self.assertNotIn("secret", self.log.read_text())
        self.assertNotIn(RSS, self.log.read_text())
