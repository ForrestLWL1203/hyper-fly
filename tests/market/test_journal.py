"""Reproducible, isolated archive reads, public collection lifecycle, and CLI tests."""

import asyncio
from builtins import ExceptionGroup
from contextlib import redirect_stdout, redirect_stderr
from decimal import Decimal
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fly.market.__main__ import main
from fly.market.candles import DAY, HOUR
from fly.market.collector import collect
from fly.market.journal import Archive, _LegacyFlowPolicy, replay
from fly.market.model import Policy, canonical
from fly.market.reviews import priority
from fly.store import Store
from .test_core import T, book, trade, watch

SCENARIOS = Path(__file__).parent / "scenarios"
SESSION = SCENARIOS / "session.jsonl"
SCRIPT = SCENARIOS / "paper.jsonl"


class JournalTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "market.sqlite"
        self.ledger = self.root / "paper.sqlite"

    def cli(self, *args, error=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([str(s) for s in (*args, "--db", self.path)])
        if error:
            self.assertEqual(code, 1)
            self.assertIn(error, err.getvalue())
            self.assertEqual(out.getvalue(), "")
        else:
            self.assertEqual(code, 0, err.getvalue())
            return json.loads(out.getvalue())

    def test_asof_and_cursor_cut_off_before_the_drop(self):
        self.assertEqual(self.cli("replay", SESSION)["through_cursor"], 24)
        with Archive(self.path) as a:
            first = a.snapshot(through=14)
            self.assertFalse(first["review_requests"])
            self.assertEqual(first, a.snapshot(as_of=T + 2200))
            self.assertEqual(a.snapshot(as_of=T + 3000)["through_cursor"], 16)
            self.assertEqual(a.snapshot(through=15)["venues"]["hl"]["context"]["mark"], 48020)
            self.assertEqual(a.snapshot(as_of=T + 3000)["venues"]["hl"]["context"]["mark"], 47300)
            self.assertEqual(a.snapshot(through=0)["through_cursor"], 0)
            self.assertEqual(a.snapshot()["snapshot_id"], a.verify()["snapshot_id"])
            self.assertEqual(a.snapshot(after_cursor=17)["review_requests"], [])
            self.assertEqual([r["seq"] for r in a.reviews(15)], [17])
            self.assertEqual(a.snapshot(through=14), first)
            with self.assertRaisesRegex(ValueError, "INVALID_CURSOR"):
                a.snapshot(through=14, after_cursor=15)
            with self.assertRaisesRegex(ValueError, "PAST_END"):
                a.snapshot(through=25)

    def test_old_archives_rebuild_their_original_volume_alerts(self):
        for policy, expected in ((_LegacyFlowPolicy(), 0), (Policy(), 1)):
            path = self.root / f"coverage-{expected}.sqlite"
            with Archive(path, create=True, policy=policy) as archive:
                archive.add(watch(metric="volume_1m", value="1000000"))
                for t in range(0, 60001, 6000):
                    archive.add(trade(t))
                frozen = archive.snapshot()
            with Archive(path) as reader:
                self.assertEqual(reader.verify()["reviews"], expected)
                self.assertEqual(reader.snapshot(), frozen)

    def test_cli_archive_to_first_stage_with_costs_and_jump(self):
        self.cli("replay", SESSION)
        self.assertEqual(self.cli("report")["review_groups"], 2)
        self.assertTrue(self.cli("verify")["verified"])
        self.assertEqual(self.cli("snapshot", "--compact")["review_counts"], {"urgent": 2})
        self.assertEqual(self.cli("reviews", "--after-cursor", 14)[0]["priority"], "urgent")
        self.assertEqual(self.cli("quote", "BUY", "0.45")["average_px"], "47352.777778")
        self.cli("quote", "BUY", "0.01", "--as-of", T + 11000, error="STALE_EXECUTION_BOOK")
        out = self.cli("paper", SCRIPT, "--paper-db", self.ledger)
        self.assertEqual(Decimal(out["status"]["account"]["cash"]), Decimal("4992.55115"))
        self.assertEqual(out["through_cursor"], 24)
        with Store(self.ledger, readonly=True) as ledger:
            self.assertTrue(ledger.verify())
            self.assertEqual([str(r["px"]) for r in ledger.state.fills], ["48001", "47299"])

    def test_paper_through_is_an_observed_cutoff(self):
        self.cli("replay", SESSION)
        out = self.cli("paper", SCRIPT, "--paper-db", self.ledger, "--through", 14)
        self.assertEqual(out["through_cursor"], 14)
        self.assertEqual(out["end_ms"], T + 2200)
        self.assertEqual(out["status"]["fills"]["count"], 1)

    def test_ignored_last_observation_advances_clock_without_its_price(self):
        with Archive(self.path, create=True) as a:
            a.add(book())
            reason, _ = a.add(trade(9000, px="1", delay=8000))
            self.assertEqual(reason, "late")
        with Archive(self.path) as a:
            rows = list(a.paper_rows())
            self.assertEqual(rows[-1]["kind"], "clock")
            self.assertEqual(rows[-1]["payload"], {})
        out = self.cli("paper", SCRIPT, "--paper-db", self.ledger)
        self.assertEqual((out["end_ms"], out["through_cursor"]), (T + 9000, 2))

    def test_unknown_config_and_paper_staleness(self):
        policy = self.root / "policy.json"
        policy.write_text('{"order_direction":"LONG"}')
        self.cli("replay", SESSION, "--policy", policy, error="order_direction")
        self.assertFalse(self.path.exists())
        policy.write_text('{"book_ms":2000}')
        self.cli("replay", SESSION, "--policy", policy)
        self.cli("paper", SCRIPT, "--paper-db", self.ledger, error="SCRIPT_STALENESS")
        self.assertFalse(self.ledger.exists())

    def test_live_projection_commits_before_read_and_cannot_be_mutated_by_consumer(self):
        with Archive(self.path, create=True) as writer:
            writer.add(book())
            writer.add(trade(100))
            with patch.object(writer, "rebuild", side_effect=AssertionError("unexpected replay")):
                view = writer.snapshot()
                view["venues"]["hl"]["candles"]["windows"]["1h"]["recent_closes"].append("1")
                expected = writer.snapshot()
            self.assertFalse(expected["venues"]["hl"]["candles"]["windows"]["1h"]["recent_closes"])
            with Archive(self.path) as reader:
                self.assertEqual(reader.snapshot(), expected)
            self.assertEqual(writer.snapshot(through=1)["through_cursor"], 1)

    def test_replayed_holding_ranges_and_long_bars_follow_seed_receipt(self):
        end = 2 * DAY
        rows = [[i * HOUR, "100", "105", "99", "101", "1"] for i in range(48)]
        repair = rows.pop(-2)
        with Archive(self.path, create=True) as writer:
            for offset, batch in enumerate((rows, [repair])):
                writer.add(
                    dict(
                        venue="hl",
                        kind="seed",
                        recv_ms=end + offset,
                        payload={"interval": "1h", "rows": batch},
                    )
                )
            live = writer.snapshot()
        with Archive(self.path) as reader:
            before = reader.snapshot(as_of=end)["venues"]["hl"]["candles"]["windows"]
            self.assertIsNone(before["8h"]["closed"])
            self.assertEqual(before["1h"]["holding_ranges"]["n"], 0)
            self.assertEqual(reader.snapshot(), live)
            candles = reader.snapshot(compact=True)["venues"]["hl"]["candles"]
            for name in ("8h", "12h", "24h"):
                self.assertEqual(candles[name]["change_pct"], "1")
            windows = live["venues"]["hl"]["candles"]["windows"]
            self.assertEqual(windows["1h"]["holding_ranges"]["median_usd"]["3h"], "6")

    def test_stable_reader_commit_and_mutable_producer_buffers(self):
        row = book()
        with Archive(self.path, create=True) as writer:
            writer.add(row)
            row["payload"]["bids"][0][0] = "12345"
            writer.flush()
            with Archive(self.path) as old:
                writer.add(book(5))
                writer.flush()
                self.assertEqual(old.verify()["through_cursor"], 1)
                self.assertEqual(next(old.records())[0]["payload"]["bids"][0][0], "49999")
            self.assertEqual(writer.end, 2)
        with Archive(self.path) as new:
            self.assertEqual(new.verify()["through_cursor"], 2)

    def test_compact_limits_each_priority_independently(self):
        with Archive(self.path, create=True) as a:
            a.add(book())
            a.add(book(1, 49000))
            for i in range(12):
                a.add(watch(2 + i))
        with Archive(self.path) as a:
            brief = a.snapshot(compact=True)
            self.assertEqual(brief["review_counts"], {"urgent": 1, "condition": 12})
            self.assertEqual(brief["omitted_groups"], 8)
            self.assertEqual([r["seq"] for r in brief["review_requests"]], [2, 11, 12, 13, 14])
            self.assertEqual(len(list(a.reviews())), 13)
        self.assertEqual(priority([dict(reason="top5_loss_10s_pct")]), "context")

    def test_deterministic_replay_and_bad_tail_never_published(self):
        first = replay(self.path, SESSION)
        self.assertEqual(first, replay(self.root / "second.sqlite", SESSION))
        with self.assertRaises(FileExistsError):
            replay(self.path, SESSION)
        invalid = self.root / "invalid.jsonl"
        for tail in [b'{"key":1,"key":2}', b'{"a":1.1}', canonical(book(1)).encode()]:
            invalid.write_bytes(SESSION.read_bytes().rstrip() + b"\n" + tail)
            dest = self.root / "rejected.sqlite"
            with self.assertRaisesRegex(ValueError, "line 25"):
                replay(dest, invalid)
            self.assertFalse(dest.exists())

    def test_detects_truncated_and_altered_history_and_reviews(self):
        for i, (sql, msg) in enumerate(
            [
                ("DELETE FROM blocks WHERE last_seq=24", "ARCHIVE_TRUNCATED"),
                ("UPDATE blocks SET packed=x'00' WHERE first_seq=1", "BLOCK_MISMATCH"),
                ("DELETE FROM reviews WHERE seq=15", "REVIEW_MISMATCH"),
                ("INSERT INTO reviews VALUES(24,'[]')", "EXTRA_REVIEW"),
            ]
        ):
            db = self.root / f"corrupt-{i}.sqlite"
            replay(db, SESSION)
            con = sqlite3.connect(db)
            with con:
                con.execute(sql)
            con.close()
            with Archive(db) as a, self.assertRaisesRegex(ValueError, msg):
                a.verify()

    def test_refuses_unrelated_or_missing_database(self):
        self.cli("verify", error="unable to open database")
        self.assertFalse(self.path.exists())
        self.path.touch()
        self.cli("verify", error="NOT_A_MARKET_ARCHIVE")

    def test_collector_size_limit_flushes_and_cancels_sources(self):
        closed = []

        async def stream(emit):
            try:
                r = book()
                emit("hl", "book", T, r["payload"])
                await asyncio.Event().wait()
            finally:
                closed.append(True)

        with (
            Archive(self.path, create=True, max_bytes=1) as a,
            patch("fly.market.collector.wall_ms", return_value=T),
            patch("fly.market.collector.live.run", stream),
            patch("fly.market.collector.history.maintain") as warm,
        ):
            data = asyncio.run(collect(a, duration=1, with_history=False, watch=watch()["payload"]))
            warm.assert_not_called()
            self.assertEqual(data["stopped"], "size_limit")
            self.assertEqual(closed, [True])
        with Archive(self.path) as a:
            self.assertEqual(a.verify()["reviews"], 1)
            self.assertEqual(a.snapshot()["review_counts"], {"condition": 1})

    def test_writer_errors_stop_collection_and_cannot_be_misreported_as_network_failure(self):
        async def failure(emit):
            raise OSError("disk full")

        with Archive(self.path, create=True) as a, patch("fly.market.collector.live.run", failure):
            with self.assertRaises(ExceptionGroup) as caught:
                asyncio.run(collect(a, duration=1, with_history=False))
            self.assertIn("disk full", str(caught.exception.exceptions[0]))
        with Archive(self.path) as a:
            self.assertEqual(a.verify()["through_cursor"], 1)
