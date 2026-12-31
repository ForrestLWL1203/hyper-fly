"""Exchange timestamp alignment, trade coverage and strictly historical features."""

import json
import unittest
from decimal import Decimal

from fly.market.candles import Candles, DAY, HOUR, MINUTE, validate_seed


def row(ts, px=100):
    return [ts, str(px), str(px + 1), str(px - 1), str(px), "2"]


def seed(rows, interval="1m"):
    return {"interval": interval, "rows": rows}


class CandleTests(unittest.TestCase):
    def setUp(self):
        self.c = Candles()

    def windows(self, now):
        return self.c.snapshot(now)["windows"]

    def test_early_clock_and_sparse_history(self):
        self.assertIsNone(self.windows(0)["1m"]["closed"])
        self.c.trade(0, Decimal(100), Decimal(1))
        self.assertEqual(self.windows(0)["1m"]["forming"]["open"], "100")
        self.assertEqual(self.windows(MINUTE)["1m"]["closed"]["close"], "100")
        self.assertIsNone(self.windows(2 * MINUTE)["1m"]["closed"])
        self.assertIsNone(self.windows(HOUR)["1h"]["closed"])
        self.assertEqual(self.windows(HOUR)["1h"]["atr14_pct_history"]["n"], 0)
        json.dumps(self.windows(HOUR))

    def test_cannot_seed_unfinished_or_corrupt_rows(self):
        bad = [
            seed([]),
            seed([row(1)]),
            seed([row(0), row(MINUTE)]),
            seed([row(0), row(0)]),
            seed([row(0)], "3m"),
            seed([[0, 100, "101", "99", "100", "1"]]),
            seed([[0, "100", "101", "99", "102", "1"]]),
            seed([[0, "100", "101", "99", "100", "-1"]]),
            seed([[0, "NaN", "101", "99", "100", "1"]]),
        ]
        for payload in bad:
            with self.subTest(payload), self.assertRaises(ValueError):
                self.c.seed(payload, MINUTE)
        self.assertIsNone(self.windows(MINUTE)["1m"]["closed"])
        payload = seed([row(0)])
        validate_seed(payload, MINUTE)
        with self.assertRaisesRegex(ValueError, "UNFINISHED_SEED"):
            validate_seed(payload, MINUTE - 1)

    def test_live_vwap_and_exact_utc_close(self):
        self.c.trade(0, Decimal("100"), Decimal("1.2"))
        self.c.trade(20_000, Decimal("104"), Decimal("0.4"))
        self.c.trade(59_999, Decimal("102"), Decimal("1.6"))
        minute = self.windows(59_999)["1m"]
        self.assertIsNone(minute["closed"])
        self.assertEqual(minute["forming"]["coverage"], "complete")
        self.c.trade(60_000, Decimal("90"), Decimal("5"))
        m = self.windows(60_000)["1m"]
        self.assertEqual(m["closed"]["vwap"], "101.5")
        self.assertEqual(m["closed"]["change_pct"], "2")
        self.assertEqual(m["closed"]["range_pct"], "4")
        self.assertEqual(m["closed"]["volume"], "3.2")
        self.assertEqual(m["forming"]["close"], "90")

    def test_incomplete_boot_window_and_connection_gap_are_not_training_examples(self):
        self.c.trade(1, Decimal("100"), Decimal("1"))
        self.assertEqual(self.windows(1)["1m"]["forming"]["coverage"], "partial")
        self.assertIsNone(self.windows(MINUTE)["1m"]["closed"])
        self.c.trade(MINUTE + 3, Decimal("102"), Decimal("1"))
        self.assertEqual(self.windows(MINUTE + 3)["1m"]["forming"]["coverage"], "complete")
        self.c.gap(MINUTE + 20)
        self.assertEqual(self.windows(MINUTE + 20)["1m"]["forming"]["coverage"], "partial")
        self.c.trade(2 * MINUTE + 1, Decimal(105), Decimal(1))
        self.assertIsNone(self.windows(3 * MINUTE)["1m"]["closed"])
        self.c.trade(3 * MINUTE + 1, Decimal(100), Decimal(1))
        self.assertEqual(self.windows(4 * MINUTE)["1m"]["samples"], 1)

    def test_hourly_and_minute_warmup_cannot_double_count(self):
        self.c.trade(0, Decimal(100), Decimal(7))
        self.c.seed(seed([row(t * MINUTE, 100 + t) for t in range(60)]), HOUR)
        self.c.trade(30_000, Decimal(101), Decimal(9))
        self.assertEqual(self.windows(HOUR)["1h"]["closed"]["volume"], "120")
        self.assertIsNone(self.windows(HOUR)["1h"]["closed"]["vwap"])
        self.c.seed(seed([[0, "100", "160", "99", "159", "121"]], "1h"), HOUR)
        self.c.trade(HOUR, Decimal(160), Decimal(1))
        self.assertEqual(self.windows(HOUR)["1h"]["closed"]["volume"], "121")
        self.assertEqual(self.windows(HOUR)["4h"]["forming"]["volume"], "122")

    def test_rolling_aggregate_has_no_double_count_at_hour_boundary(self):
        for minute in range(240):
            self.c.trade(minute * MINUTE, Decimal(100 + minute), Decimal(1))
        self.assertEqual(self.windows(4 * HOUR)["4h"]["closed"]["volume"], "240")
        self.c.trade(4 * HOUR, Decimal(500), Decimal(4))
        w = self.windows(4 * HOUR)
        self.assertEqual(w["4h"]["forming"]["volume"], "4")
        self.assertEqual(w["4h"]["closed"]["high"], "339")
        self.assertEqual(w["12h"]["forming"]["volume"], "244")

    def test_incomplete_hour_excluded_until_gap_is_repaired(self):
        raw = [row(i * MINUTE) for i in range(60) if i != 32]
        self.c.seed(seed(raw), HOUR)
        self.assertIsNone(self.windows(HOUR)["1h"]["closed"])
        self.c.seed(seed([row(32 * MINUTE)]), HOUR + 1)
        self.assertEqual(self.windows(HOUR + 1)["1h"]["closed"]["volume"], "120")

    def test_rolling_volume_uses_disjoint_closed_minutes_not_fixed_quarters(self):
        end = 33 * MINUTE
        rows = [row(t * MINUTE)[:-1] + [str(t + 1)] for t in range(33)]
        self.c.seed(seed(rows), end)
        self.c.trade(end, "101", "9000")
        data = self.windows(end + MINUTE - 1)["15m"]
        self.assertEqual(data["closed"]["volume"], str(sum(range(16, 31))))
        self.assertEqual(
            data["rolling_volume"],
            {"end_ms": end, "previous_btc": "165", "recent_btc": "390"},
        )
        self.assertEqual(self.windows(end + MINUTE)["15m"]["rolling_volume"]["recent_btc"], "9371")

    def test_rolling_volume_holes_and_late_repairs_preserve_the_previous_cut(self):
        end = 30 * MINUTE
        self.c.seed(seed([row(t * MINUTE) for t in range(30) if t != 9]), end)
        first = self.windows(end)["15m"]["rolling_volume"]
        self.assertEqual(first, {"end_ms": end, "previous_btc": None, "recent_btc": "30"})
        self.c.seed(seed([row(9 * MINUTE)]), end + 1)
        self.assertEqual(self.windows(end + 1)["15m"]["rolling_volume"]["previous_btc"], "30")
        self.assertIsNone(first["previous_btc"])
        self.c.trade(end + 10, "100", "9")
        self.assertIsNone(self.windows(end + MINUTE)["15m"]["rolling_volume"]["recent_btc"])

    def test_daily_close_requires_the_immediately_preceding_24_complete_utc_hours(self):
        midnight = 2 * DAY
        self.c.seed(seed([row(t * HOUR) for t in range(46)], "1h"), midnight - 1)
        self.assertEqual(self.windows(midnight - 1)["24h"]["closed"]["open_ms"], 0)
        self.c.seed(seed([row(47 * HOUR, 105)], "1h"), midnight)
        self.assertIsNone(self.windows(midnight)["24h"]["closed"])
        self.c.seed(seed([row(46 * HOUR)], "1h"), midnight + 1)
        closed = self.windows(midnight + 1)["24h"]["closed"]
        self.assertEqual((closed["open_ms"], closed["close"]), (DAY, "105"))

    def test_eight_hour_bars_use_utc_hours_and_exclude_new_live_trade(self):
        end = 16 * HOUR
        self.c.seed(seed([row(i * HOUR, 100 + i) for i in range(15)], "1h"), end - 1)
        self.assertEqual(self.windows(end - 1)["8h"]["closed"]["open_ms"], 0)
        self.c.seed(seed([row(15 * HOUR, 115)], "1h"), end)
        self.c.trade(end, "9999", "7")
        window = self.windows(end)["8h"]
        closed = window["closed"]
        self.assertEqual(closed["open_ms"], 8 * HOUR)
        self.assertEqual(
            tuple(closed[field] for field in ("open", "high", "low", "close", "volume")),
            ("108", "116", "107", "115", "16"),
        )
        self.assertEqual(closed["change_pct"], "6.48148148")
        self.assertEqual(window["recent_closes"], ["107", "115"])
        self.assertEqual(window["forming"]["high"], "9999")
        self.assertIsNone(window["atr14"])

    def test_long_window_gap_breaks_atr_until_its_repair_is_visible(self):
        end = 15 * DAY
        missing = end - 7 * HOUR
        self.c.seed(seed([row(t) for t in range(0, end, HOUR) if t != missing], "1h"), end)
        before = self.windows(end)
        self.assertEqual(before["4h"]["closed"]["open_ms"], end - 4 * HOUR)
        self.c.seed(seed([row(missing)], "1h"), end + 1)
        after = self.windows(end + 1)
        for period in ("8h", "12h", "24h"):
            self.assertIsNone(before[period]["closed"])
            self.assertIsNone(before[period]["atr14"])
            self.assertEqual(after[period]["closed"]["coverage"], "complete")
            self.assertEqual(after[period]["atr14"], "2")
            self.assertEqual(after[period]["atr14_pct"], "2")

    def test_holding_ranges_use_same_closed_end_times_for_each_duration(self):
        # At 17 closed hours, each duration has 14 shared endpoints.
        rows = [[i * HOUR, "100", f"{104 + i}.25", "100", "100", "1"] for i in range(17)]
        self.c.seed(seed(rows, "1h"), 17 * HOUR)
        self.c.trade(17 * HOUR, "9999", "1")
        ranges = self.windows(17 * HOUR)["1h"]["holding_ranges"]
        self.assertEqual(ranges["n"], 14)
        self.assertEqual(ranges["median_usd"], dict.fromkeys(("1h", "2h", "3h", "4h"), "13.75"))

    def test_holding_ranges_do_not_bridge_a_gap_or_fill_with_old_samples(self):
        rows = [row(i * HOUR, 100 + i * 10) for i in range(48)]
        missing = rows.pop(-17)
        end = 48 * HOUR
        self.c.seed(seed(rows, "1h"), end)
        incomplete = self.windows(end)["1h"]["holding_ranges"]
        self.assertEqual(incomplete["n"], 13)
        self.assertTrue(all(value is None for value in incomplete["median_usd"].values()))
        self.c.seed(seed([missing], "1h"), end + 1)
        repaired = self.windows(end + 1)["1h"]["holding_ranges"]
        self.assertEqual(repaired["n"], 30)
        self.assertEqual(repaired["median_usd"], {"1h": "2", "2h": "12", "3h": "22", "4h": "32"})
        self.assertEqual(self.windows(end + HOUR)["1h"]["holding_ranges"]["n"], 0)

    def test_range_history_atr_warmup_and_outlier_isolation(self):
        self.c.seed(seed([row(t * HOUR) for t in range(14)], "1h"), 14 * HOUR)
        self.assertIsNone(self.windows(14 * HOUR)["1h"]["atr14"])
        self.c.seed(seed([row(t * HOUR) for t in range(14, 720)], "1h"), 30 * DAY)
        before = self.windows(30 * DAY)
        for period in ("1h", "4h", "8h", "12h"):
            self.assertEqual(before[period]["atr14"], "2")
            self.assertEqual(before[period]["atr14_pct"], "2")
            self.assertEqual(
                before[period]["range_pct_history"], {"n": 30, "mean": "2.02020202", "percentile": "50"}
            )
            self.assertEqual(before[period]["ema20"], "100")
        self.c.trade(30 * DAY, Decimal(180), Decimal(5))
        self.assertEqual(self.windows(30 * DAY)["1h"]["atr14"], "2")
        self.c.seed(seed([row(30 * DAY, 180)], "1h"), 30 * DAY + HOUR)
        outlier = self.windows(30 * DAY + HOUR)["1h"]
        self.assertEqual(outlier["atr14"], "7.64285714")
        self.assertEqual(outlier["atr14_pct_history"]["percentile"], "100")

    def test_signed_streak_and_closed_price_path(self):
        self.c.seed(
            seed(
                [
                    [i * MINUTE, str(101 - i), str(101 - i), str(100 - i), str(100 - i), "1"]
                    for i in range(6)
                ]
            ),
            6 * MINUTE,
        )
        m = self.windows(6 * MINUTE)["1m"]
        self.assertEqual(m["streak"], -6)
        self.assertEqual(m["recent_closes"], ["100", "99", "98", "97", "96", "95"])

    def test_empty_market_over_time_bounded(self):
        self.c.seed(seed([row(t * HOUR) for t in range(720)], "1h"), 30 * DAY)
        self.c.seed(seed([row(30 * DAY)]), 30 * DAY + MINUTE)
        self.assertIsNone(self.windows(70 * DAY)["7d"]["closed"])
        self.assertEqual(self.windows(30 * DAY + MINUTE)["1m"]["closed"]["close"], "100")
        self.c.trade(70 * DAY, Decimal(100), Decimal(1))
        self.assertEqual((len(self.c._minutes), len(self.c._hours)), (1, 0))

    def test_historical_seed_vs_hourly_rollup_independent_of_snapshot_queries(self):
        other = Candles()
        for minute in range(60):
            for c in (other, self.c):
                c.trade(minute * MINUTE, Decimal(100), Decimal(1))
        # Read only one of the engines before receiving the hourly seed.
        self.windows(HOUR)
        for c in (other, self.c):
            c.seed(seed([row(0, 101)], "1h"), HOUR)
        self.assertEqual(self.c.snapshot(HOUR), other.snapshot(HOUR))
        self.assertEqual(other.snapshot(HOUR)["history_conflicts"], 1)

    def test_rolling_trends_start_at_first_open_end_at_last_close(self):
        rows = [
            [i * MINUTE, str(300 - i), str(300 - i), str(299 - i), str(299 - i), "1"] for i in range(240)
        ]
        self.c.seed(seed(rows), 4 * HOUR)
        self.c.trade(4 * HOUR, Decimal(9999), Decimal(1))
        t = self.c.trends(4 * HOUR + 30_000)
        self.assertEqual(t["4h"], {"change_pct": "-80", "efficiency": "1"})
        self.assertEqual(t["1h"], {"change_pct": "-50", "efficiency": "1"})

    def test_rolling_chop_and_missing_minutes(self):
        self.c.seed(
            seed([row(t * MINUTE, 100 if t < 235 else 101) for t in range(240) if t != 1]), 4 * HOUR
        )
        t = self.c.trends(4 * HOUR)
        self.assertNotIn("4h", t)
        self.assertEqual(t["1h"], {"change_pct": "1", "efficiency": "1"})
        choppy = Candles()
        rows = [row(t * MINUTE, 100 if t < 235 else 101) for t in range(240)]
        rows[229] = row(229 * MINUTE, 102)
        choppy.seed(seed(rows), 4 * HOUR)
        self.assertEqual(choppy.trends(4 * HOUR)["1h"]["efficiency"], "0.2")

    def test_conflicting_repeat_is_audited_without_overwriting_prior_confirmation(self):
        self.c.trade(0, Decimal(100), Decimal(1))
        self.c.seed(seed([row(0, 102)]), MINUTE)
        snap = self.c.snapshot(MINUTE)
        self.assertEqual(snap["history_conflicts"], 1)
        self.assertEqual(snap["last_conflict"]["resolution"], "used_first_seed")
        self.c.seed(seed([row(0, 104)]), MINUTE + 5)
        snap = self.c.snapshot(MINUTE + 5)
        self.assertEqual(snap["history_conflicts"], 2)
        self.assertEqual(snap["last_conflict"]["resolution"], "kept_first_seed")
        self.assertEqual(snap["windows"]["1m"]["closed"]["close"], "102")

    def test_matching_live_confirmation_preserves_exact_vwap(self):
        self.c.trade(0, Decimal(100), Decimal(1))
        self.c.trade(10, Decimal(102), Decimal(1))
        self.c.seed(seed([[0, "100", "102", "100", "102", "2"]]), MINUTE)
        self.c.trade(15, Decimal(102), Decimal(9))
        result = self.windows(MINUTE)["1m"]["closed"]
        self.assertEqual(result["volume"], "2")
        self.assertEqual(result["vwap"], "101")
        self.assertEqual(self.c.snapshot(MINUTE)["history_conflicts"], 0)
