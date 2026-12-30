"""Closed-only SQLite cache boundaries, immutable reads and correction handling."""

from contextlib import closing
from copy import deepcopy
from decimal import Decimal
import sqlite3
from unittest import TestCase
from unittest.mock import patch

from fly.market.cache_bars import BARS_SQL, prune_bars, read_bars, save_bars
from fly.market.candles import DAY, HOUR, MINUTE, validate_seed
from fly.market.core import Market


def candle(t, price="50000.05", volume="0.0100"):
    return [t, price, price, price, price, volume]


class CacheBarTests(TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(":memory:", isolation_level=None)))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(BARS_SQL)
        self.db.execute("BEGIN")
        self.market = Market()

    def seed(self, t, rows, venue="hl", interval="1m"):
        ignored, hits = self.market.step(
            dict(venue=venue, kind="seed", recv_ms=t, payload={"interval": interval, "rows": rows})
        )
        self.assertIsNone(ignored)
        self.assertFalse(hits)

    def save(self, t, since=None, **kw):
        return save_bars(self.db, self.market, now_ms=t, since_ms=since, **kw)

    def test_exact_close_preserves_prices_and_is_idempotent(self):
        rows = [candle(i * MINUTE, price=f"{50_000 + i}.01") for i in range(5)]
        self.seed(5 * MINUTE, rows)
        self.seed(5 * MINUTE, [candle(0, "48000")], venue="binance")
        self.assertEqual(self.save(MINUTE - 1), 0)
        self.assertEqual(self.save(MINUTE), 2)
        self.assertEqual(self.save(5 * MINUTE, MINUTE), 4)
        self.assertEqual(read_bars(self.db, "hl", "1m", 2), rows[-2:])
        self.assertEqual(read_bars(self.db, "hl", "1m", 0), [])
        self.assertEqual(read_bars(self.db, "binance", "1m", 2), [candle(0, "48000")])
        self.assertEqual(read_bars(self.db, "hl", "1h", 2), [])
        validate_seed(dict(interval="1m", rows=read_bars(self.db, "hl", "1m", 50)), 5 * MINUTE)
        before = self.db.total_changes
        self.assertEqual(self.save(6 * MINUTE, 5 * MINUTE), 0)
        self.assertEqual(self.save(6 * MINUTE), 0)
        self.assertEqual(self.db.total_changes, before)
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertEqual(read_bars(self.db, "hl", "1m", 5), [])

    def test_fresh_live_hour_without_snapshot_or_mutating_rollup(self):
        bars = self.market.venues["hl"].candles
        for i in range(60):
            bars.trade(i * MINUTE, Decimal(50_000 - i), Decimal("0.001"))
        before = deepcopy(vars(bars))
        with (
            patch.object(self.market, "snapshot", side_effect=AssertionError),
            patch.object(type(bars), "snapshot", side_effect=AssertionError),
        ):
            self.assertEqual(self.save(HOUR - 1), 59)
            self.assertEqual(self.save(HOUR, HOUR - 1), 2)
        self.assertEqual(vars(bars), before)
        self.assertEqual(
            read_bars(self.db, "hl", "1h", 1), [[0, "50000", "50000", "49941", "49941", "0.060"]]
        )
        # Closed by the local clock, but an exchange-stamped last fill was delayed.
        bars.trade(HOUR - 1, Decimal("49000"), Decimal("0.004"))
        self.assertEqual(self.save(HOUR + 1, HOUR), 2)
        self.assertEqual(
            read_bars(self.db, "hl", "1h", 1), [[0, "50000", "50000", "49000", "49000", "0.064"]]
        )

    def test_boot_gap_and_repair(self):
        bars = self.market.venues["hl"].candles
        bars.trade(12, Decimal(100), Decimal(1))
        for minute in range(1, 60):
            bars.trade(minute * MINUTE, Decimal(100), Decimal(1))
        bars.gap(60 * MINUTE - 50)
        self.assertEqual(self.save(HOUR), 58)
        self.assertFalse(read_bars(self.db, "hl", "1h", 1))
        self.seed(HOUR, [candle(0, "99", "2"), candle(59 * MINUTE, "102", "3")])
        self.assertEqual(self.save(HOUR), 3)
        self.assertEqual(read_bars(self.db, "hl", "1h", 1), [[0, "99", "102", "99", "102", "63"]])
        self.seed(HOUR, [candle(0, "103", "64")], interval="1h")
        self.assertEqual(self.save(HOUR), 1)
        self.seed(HOUR, [candle(0, "104", "65")], interval="1h")
        self.assertEqual(self.save(HOUR), 0)
        self.assertEqual(read_bars(self.db, "hl", "1h", 1), [candle(0, "103", "64")])

    def test_separate_retention_and_no_backfill_of_expired_bars(self):
        now = 31 * DAY
        minutes = [candle(i) for i in (now - DAY - MINUTE, now - DAY, now - MINUTE)]
        hours = [candle(i) for i in (0, DAY, now - HOUR)]
        for venue in ("hl", "binance"):
            self.seed(now, minutes, venue)
            self.seed(now, hours, venue, "1h")
        self.assertEqual(self.save(now, minute_days=1), 8)
        self.assertEqual(read_bars(self.db, "hl", "1m", 100), minutes[1:])
        self.assertEqual(read_bars(self.db, "hl", "1h", 100), hours[1:])
        self.assertEqual(prune_bars(self.db, now, 1, 30), 0)
        self.assertEqual(prune_bars(self.db, now + 1, 1, 30), 4)
        self.assertEqual(self.save(now + 1, minute_days=1), 0)
        self.assertEqual(prune_bars(self.db, now + 1, 0, 30), 2)
        self.assertEqual(prune_bars(self.db, now + 1, 0, 0), 2)
        self.assertTrue(self.db.in_transaction)

    def test_invalid_inputs_fail_before_writes(self):
        self.seed(MINUTE, [candle(0)])
        self.assertRaises(ValueError, self.save, MINUTE, MINUTE + 1)
        self.assertRaises(ValueError, self.save, MINUTE, hour_days=-1)
        self.assertRaises(ValueError, prune_bars, self.db, MINUTE, True, 30)
        self.assertRaises(ValueError, read_bars, self.db, "hl", "1m", -1)
        self.assertRaises(ValueError, read_bars, self.db, "other", "1m", 1)
        self.assertRaises(ValueError, read_bars, self.db, "hl", "1d", 1)
        self.assertEqual(self.db.total_changes, 0)
