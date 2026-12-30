"""Two public books, independent source clocks and bounded, causal follow-ups."""

from decimal import Decimal
import json
import unittest

from fly.market.core import Market
from fly.market.leadlag import LeadLag
from fly.market.model import Policy
from tests.market.test_core import T, book, gap, row, trade


class LeadLagTests(unittest.TestCase):
    def setUp(self):
        self.market = Market()
        self.tracker = LeadLag()

    def feed(self, *rows):
        records = []
        for line in rows:
            reason, hits = self.market.step(line)
            self.assertIsNone(reason)
            records.extend(self.tracker.observe(self.market, line, hits))
        self.assertEqual(json.loads(json.dumps(records, allow_nan=False)), records)
        return records

    def both(self, at, hl=50000, bn=50000):
        return self.feed(book(at, hl), book(at, bn, "binance"))

    def test_both_windows_one_episode_and_arrival_order_can_disagree_with_source_time(self):
        self.assertEqual(self.both(0), [])
        start, pair = self.feed(book(100, 49500, "binance", delay=5), book(120, 49500, delay=40))
        self.assertEqual([start["kind"], pair["kind"]], ["start", "pair"])
        self.assertEqual(start["event_id"], pair["event_id"])
        self.assertEqual(start["reason"], "mid_10s_bps")
        self.assertEqual(start["venue"], "binance")
        self.assertEqual(start["exchange_ms"], T + 95)
        self.assertEqual(start["hl"]["recv_ms"], T)
        self.assertEqual(Decimal(start["observed_bps"]), -100)
        self.assertEqual(Decimal(start["threshold_bps"]), 50)
        self.assertEqual(start["direction"], -1)
        self.assertEqual(start["span_ms"], 100)
        self.assertFalse(start["full_window"])
        self.assertFalse(pair["full_window"])
        self.assertEqual(pair["hl_minus_binance_recv_ms"], 20)
        self.assertEqual(pair["hl_minus_binance_exchange_ms"], -15)

    def test_reverse_and_tied_arrivals_do_not_preassign_leadership(self):
        self.both(0)
        up, down = self.feed(book(500, 50500), book(510, 49500, "binance"))
        self.assertEqual((up["direction"], down["direction"]), (1, -1))
        self.assertNotEqual(up["event_id"], down["event_id"])
        pair_up, pair_down = self.feed(book(510, 50500, "binance", identity="other"), book(510, 49500))
        self.assertEqual(pair_up["event_id"], up["event_id"])
        self.assertEqual(pair_up["hl_minus_binance_recv_ms"], -10)
        self.assertEqual(pair_up["hl_minus_binance_exchange_ms"], -10)
        self.assertEqual(pair_down["event_id"], down["event_id"])
        self.assertEqual(pair_down["hl_minus_binance_recv_ms"], 0)
        self.assertEqual(pair_down["hl_minus_binance_exchange_ms"], 0)

    def test_sample_waits_for_both_quotes_and_measures_each_from_its_own_start(self):
        for t in range(0, 10000, 1000):
            self.assertFalse(self.both(t))
        start, pair = self.feed(book(10000, 49700, "binance"), book(10200, 49700))
        self.assertTrue(start["full_window"])
        self.assertTrue(pair["full_window"])
        self.assertFalse(self.feed(book(15000, 49650, "binance")))
        [sample] = self.feed(book(15150, 49705))
        self.assertEqual(sample["kind"], "sample")
        self.assertEqual(sample["event_id"], start["event_id"])
        self.assertTrue(sample["paired"])
        self.assertEqual(sample["horizon_ms"], 5000)
        self.assertEqual(sample["elapsed_ms"], 5150)
        self.assertEqual(Decimal(sample["hl"]["change_bps"]), -59)
        self.assertEqual(Decimal(sample["binance"]["change_bps"]), Decimal("-10.060362"))
        self.assertEqual(sample["hl"]["recv_ms"], T + 15150)
        self.assertEqual(sample["binance"]["recv_ms"], T + 15000)
        later = []
        for t in range(16000, 72000, 1000):
            later.extend(self.both(t, 49705, 49650))
        self.assertEqual([x["horizon_ms"] for x in later], [15000, 60000])
        self.assertEqual([x["elapsed_ms"] for x in later], [15000, 60000])

    def test_only_one_start_per_direction_through_the_end_of_the_pair_window(self):
        rows = []
        for t in range(0, 31000, 1000):
            rows.extend(self.both(t))
            rows.extend(self.feed(book(t + 100, 49000, "binance"), book(t + 200, 50000, "binance")))
            if t in (15000, 30000):
                rows.extend(self.feed(book(t + 201, 49000, "binance"), book(t + 300, 50000, "binance")))
        starts = [r["recv_ms"] - T for r in rows if r["kind"] == "start"]
        self.assertEqual(starts, [100, 15201])
        self.assertFalse(any(r["kind"] == "pair" for r in rows))

    def test_match_deadline_is_inclusive_but_does_not_assume_unobserved_history(self):
        for elapsed, expected in ((15000, "pair"), (15001, "start")):
            with self.subTest(elapsed=elapsed):
                self.market, self.tracker = Market(), LeadLag()
                self.both(0)
                [start] = self.feed(book(100, 49700, "binance"))
                for t in range(1000, 15100, 1000):
                    self.both(t, bn=49700)
                [edge] = self.feed(book(100 + elapsed, 49700))
                self.assertEqual(edge["kind"], expected)
                self.assertEqual(edge["event_id"] == start["event_id"], expected == "pair")
                self.assertEqual(edge["full_window"], expected == "start")

    def test_1m_only_edge_reports_its_actual_observation_period(self):
        self.market = Market(Policy(jump_10s_bps="500"))
        self.both(0)
        self.both(3000)
        start, pair = self.both(4000, 50500, 50500)
        self.assertEqual(pair["reason"], "mid_1m_bps")
        self.assertEqual(start["span_ms"], 4000)
        self.assertFalse(pair["full_window"])

    def test_sparse_reference_is_not_counted_as_a_complete_10s_window(self):
        for t in (0, 4000, 8000, 11500):
            self.both(t)
        start, pair = self.both(12000, 49500, 49500)
        self.assertEqual(start["span_ms"], 12000)
        self.assertFalse(start["full_window"])
        self.assertFalse(pair["full_window"])

    def test_no_start_without_fresh_aligned_baselines(self):
        self.assertFalse(self.feed(book(0), book(100, 49500)))
        self.assertFalse(self.feed(book(200, venue="binance"), book(1701, 50500)))
        self.assertFalse(self.feed(gap(1850, "book", venue="binance"), book(1900, 49500)))
        self.assertFalse(self.feed(gap(1999, "book", False, "binance"), book(2000, venue="binance")))
        self.assertFalse(self.feed(book(6000, 49500), book(7001, 50500)))

    def test_gap_or_expired_previous_quote_terminates_instead_of_pairing_across_gap(self):
        self.both(0)
        [start] = self.feed(book(100, 49500))
        self.assertFalse(self.feed(gap(110, "trade"), trade(200, venue="binance")))
        [end] = self.feed(gap(500, "all", venue="binance"))
        self.assertEqual(end["event_id"], start["event_id"])
        self.assertEqual(end["missing"], "book_gap")
        self.assertFalse(self.feed(gap(600, "all", False, "binance"), book(700, venue="binance")))
        self.assertFalse(self.feed(book(800, 49500, "binance")))
        [reverse] = self.feed(book(900, 50500))
        [end] = self.feed(book(5801, 50500, "binance"))
        self.assertEqual(end["event_id"], reverse["event_id"])
        self.assertEqual(end["missing"], "book_stale")
        self.assertFalse(self.feed(row("clock", 16000, {}, "system")))

    def test_missing_horizon_never_uses_late_quote(self):
        self.both(0)
        self.feed(book(100, 49500))
        self.both(4000, hl=49500)
        self.assertFalse(self.feed(book(5100, 49500)))
        self.assertFalse(self.feed(row("clock", 6600, {}, "system")))
        [missed] = self.feed(book(6601, venue="binance"))
        self.assertEqual(missed["horizon_ms"], 5000)
        self.assertEqual(missed["missing"], "no_aligned_books")
        self.assertNotIn("hl", missed)
        self.assertNotIn("binance", missed)
