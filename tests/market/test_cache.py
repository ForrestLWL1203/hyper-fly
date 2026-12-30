"""Rolling storage is independent from live computation and full replay evidence."""

from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fly.market.cache import MarketCache, Retention, open_reader
from fly.market.candles import DAY, HOUR, MINUTE
from fly.market.core import Market
from fly.market.journal import Archive
from fly.market.model import canonical
from fly.replay import load_json
from .test_cache_bars import candle
from .test_core import T, book, row, trade, watch


def clock(at):
    return row("clock", at, {}, "system")


def seed(at=0, interval="1m"):
    return row(
        "seed",
        at,
        dict(interval=interval, rows=[candle(T + at - (HOUR if interval == "1h" else MINUTE))]),
    )


class CacheTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "market.sqlite"

    def writer(self, **kwargs):
        return MarketCache(self.path, writing=True, **kwargs)

    def test_live_outputs_and_observation_requests_match_raw_reducer(self):
        baseline = Market()
        with self.writer() as cache:
            for line in (
                (Path(__file__).parent / "scenarios" / "session.jsonl").read_bytes().splitlines()
            ):
                event = load_json(line)
                self.assertEqual(cache.add(event), baseline.step(event))
                self.assertEqual(canonical(cache.market.snapshot()), canonical(baseline.snapshot()))
                self.assertEqual(cache.snapshot()["venues"], baseline.snapshot()["venues"])
            self.assertEqual(cache.market.quote("BUY", "0.45"), baseline.quote("BUY", "0.45"))
        with open_reader(self.path) as reader:
            saved = reader.snapshot()
            self.assertEqual(saved["source"], "cached_observation")
            self.assertFalse(saved["execution"]["fresh_book_and_mark"])
            self.assertEqual(saved["review_counts"], {"urgent": 2})
            self.assertEqual([r["seq"] for r in reader.reviews(15)], [17])
            self.assertEqual(saved["venues"], canonical_venues(baseline))
            self.assertEqual(reader.snapshot(compact=True)["venues"], canonical_venues(baseline, True))
            self.assertFalse(reader.verify()["full_replay"])

    def test_high_frequency_events_never_create_raw_tables_or_commit_per_frame(self):
        with self.writer() as c:
            c.add(clock(0))
            changes = c.db.total_changes
            for i in range(1, 1001):
                c.add(book(i))
                c.add(trade(i, tid=f"unique-paper-print-{i}"))
            self.assertEqual(c.db.total_changes, changes)
            self.assertEqual(c.snapshot()["venues"]["hl"]["flow"]["seconds"]["60"]["prints"], 1000)
            c.add(clock(30000))
            self.assertEqual(c.db.total_changes - changes, 1)
            self.assertEqual(c.db.execute("select count(*) from latest").fetchone()[0], 1)
            self.assertEqual(
                c.db.execute(
                    "select name from sqlite_master where type='table' order by name"
                ).fetchall(),
                [("bars",), ("latest",), ("signals",)],
            )
            self.assertNotIn("unique-paper-print", canonical(c._load()))
            self.assertEqual(c.report()["through_cursor"], 2002)
            self.assertEqual(c.report()["review_groups"], 0)

    def test_background_depth_is_in_memory_only_and_does_not_replace_urgent_groups(self):
        with self.writer() as c:
            for i in range(10):
                c.add(book(i * 1000))
            c.add(book(10000, qty="0.01"))
            self.assertEqual(c.snapshot()["review_counts"], {"context": 1})
            self.assertEqual(c.report()["review_groups"], 0)
            c.add(clock(HOUR + 10001))
            self.assertEqual(c.snapshot()["review_requests"], [])
        with open_reader(self.path) as reader:
            self.assertEqual(reader.snapshot()["review_requests"], [])

    def test_three_retention_horizons_while_running_even_without_feeds(self):
        with self.writer() as c:
            c.add(seed())
            c.add(seed(interval="1h"))
            c.add(watch())
            c.add(book())
            self.assertEqual(c.report()["review_groups"], 1)
            self.assertEqual(c.report()["bars"], 2)
            c.add(clock(3 * DAY - HOUR))
            self.assertEqual(c.report()["review_groups"], 1)
            c.add(clock(3 * DAY))
            self.assertEqual(c.report()["review_groups"], 0)
            self.assertTrue(c.snapshot()["review_gap"])
            self.assertEqual(c.report()["bars"], 2)
            c.add(clock(7 * DAY))
            self.assertEqual(c.bars("hl", "1m", 10), [])
            self.assertEqual(len(c.bars("hl", "1h", 10)), 1)
            c.add(clock(30 * DAY))
            self.assertEqual(c.report()["bars"], 0)
            self.assertEqual(c.report()["removed"], dict(bars=2, signals=1))
            self.assertEqual(c.db.execute("PRAGMA auto_vacuum").fetchone(), (1,))
            self.assertTrue(c.verify()["verified"])

    def test_resume_keeps_cursors_but_not_old_watches_or_prices(self):
        with self.writer(retention=Retention(max_reviews=2)) as c:
            c.add(book())
            for i in range(4):
                c.add(watch(i))
            self.assertTrue(c.snapshot()["review_gap"])
            self.assertEqual([s["seq"] for s in c.reviews()], [4, 5])
        with self.writer() as c:
            c.add(clock(100))
            self.assertEqual(c.retention.max_reviews, 2)
            fresh = c.snapshot()
            self.assertEqual(fresh["through_cursor"], 6)
            self.assertEqual(fresh["session_start_cursor"], 5)
            self.assertEqual(fresh["review_requests"], [])
            self.assertFalse(fresh["watch"])
            self.assertIsNone(fresh["venues"]["hl"]["book"])
            self.assertEqual(len(list(c.reviews())), 2)
            with self.assertRaisesRegex(ValueError, "STALE_EXECUTION_BOOK"):
                c.market.quote("BUY", "0.1")
        with self.writer() as c:
            c.add(clock(4 * DAY))
            self.assertEqual(c.report()["removed"]["signals"], 2)

    def test_zero_day_storage_affects_neither_actual_windows_nor_in_memory_alerts(self):
        with self.writer(retention=Retention(minute_days=0, hour_days=0, review_days=0)) as c:
            c.add(seed())
            c.add(watch())
            c.add(book())
            self.assertEqual(c.snapshot()["review_counts"], {"condition": 1})
            self.assertIsNotNone(c.snapshot()["venues"]["hl"]["candles"]["windows"]["1m"]["closed"])
            self.assertEqual(c.report()["bars"], 0)
            self.assertEqual(c.report()["review_groups"], 0)

    def test_reader_consistency_and_one_writer(self):
        with self.writer() as c:
            c.add(clock(0))
            with open_reader(self.path) as reader:
                c.add(book(10))
                c.flush()
                self.assertEqual(reader.snapshot()["through_cursor"], 1)
                with self.assertRaisesRegex(RuntimeError, "WRITER_ALREADY_ACTIVE"):
                    self.writer()
            with open_reader(self.path) as reader:
                self.assertEqual(reader.snapshot()["through_cursor"], 2)

    def test_pruning_and_latest_commit_atomically(self):
        with self.writer() as c:
            c.add(book())
            c.add(watch())
            c.add(seed())
            c.flush()
            with patch("fly.market.cache.save_bars", side_effect=OSError("disk")):
                with self.assertRaisesRegex(OSError, "disk"):
                    c.add(clock(8 * DAY))
            self.assertEqual(c.dropped, 0)
            with open_reader(self.path) as reader:
                self.assertEqual(reader.report()["bars"], 1)
                self.assertEqual(reader.report()["review_groups"], 1)
                self.assertEqual(reader.report()["through_cursor"], 3)
            c.flush()
            self.assertEqual(c.report()["removed"], dict(bars=1, signals=1))

    def test_archive_untouched_if_selected_as_cache(self):
        with Archive(self.path, create=True) as writer:
            writer.add(book())
        with open_reader(self.path) as reader:
            before = reader.verify()
        with self.assertRaisesRegex(ValueError, "NOT_A_MARKET_CACHE"):
            self.writer()
        with open_reader(self.path) as reader:
            self.assertEqual(before, reader.verify())

    def test_bad_snapshot_digest_fails_closed(self):
        with self.writer() as c:
            c.add(book())
        con = sqlite3.connect(self.path)
        with con:
            con.execute("update latest set checksum='corrupt'")
        con.close()
        with self.assertRaisesRegex(ValueError, "BAD_CACHE_DIGEST"):
            self.writer()

    def test_disconnected_quotes_and_trades_are_not_fresh(self):
        with self.writer() as c:
            c.add(book())
            c.add(trade(0))
            c.add(clock(HOUR + 1))
            data = c.snapshot()["venues"]["hl"]
            self.assertIsNone(data["book"])
            self.assertIsNone(data["flow"]["last_px"])
            self.assertFalse(data["flow"]["seconds"]["60"]["full_history"])

    def test_retention_policy_validation(self):
        for opts in (
            {"minute_days": -1},
            {"hour_days": True},
            {"cleanup_minutes": 0},
            {"review_days": "3"},
            {"snapshot_seconds": 0},
            {"max_reviews": 0},
            {"allow_trade": True},
        ):
            with self.assertRaises(ValueError):
                Retention.parse(opts)


def canonical_venues(market, compact=False):
    return load_json(canonical(market.snapshot(compact=compact)["venues"]))
