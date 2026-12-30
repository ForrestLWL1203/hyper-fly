"""The reference venue may interrupt a decision only on a corroborated move."""

from decimal import Decimal as D
import unittest

from fly.market.binance_signal import BinanceSignal
from fly.market.core import Market
from fly.market.model import Policy, canonical
from fly.market.reviews import priority
from tests.market.test_core import T, book, gap, trade


def quote(t, mid=50000, *, thin=None, size="0.01", **kwargs):
    row = book(t, mid, "binance", **kwargs)
    if thin:
        for level in row["payload"][thin]:
            level[1] = size
    return row


class BinanceSignalTests(unittest.TestCase):
    def setUp(self):
        self.market = Market()
        self.signal = BinanceSignal()

    def step(self, row):
        reason, self.raw = self.market.step(row)
        self.assertIsNone(reason)
        return self.signal.observe(self.market, row)

    def warm_book(self, at=10000):
        self.assertIsNone(self.step(quote(at - 10000)))
        self.assertIsNone(self.step(quote(at - 5000)))

    def warm_trades(self):
        for t in range(0, 900000, 1000):
            if t >= 890000:
                self.assertIsNone(self.step(quote(t)))
            self.assertIsNone(self.step(trade(t, qty="0.5", venue="binance")))

    def test_falling_book_requires_bid_loss_rising_book_requires_ask_loss(self):
        self.warm_book()
        self.assertIsNone(self.step(quote(10000, 49750, thin="asks")))
        self.assertIn("mid_10s_bps", [h["reason"] for h in self.raw])
        hit = self.step(quote(10001, 49750, thin="bids"))
        self.assertEqual(priority([hit]), "urgent")
        self.assertEqual((hit["reason"], hit["venue"], hit["seq"]), ("binance_shock", "binance", 4))
        self.assertEqual((D(hit["observed"]), D(hit["threshold"])), (-50, 50))
        self.assertEqual(hit["evidence"], "depth")
        self.assertGreater(D(hit["depth_loss_pct"]), 89)
        self.assertIsNone(self.step(quote(10002, 50250, thin="bids")))
        reverse = self.step(quote(10003, 50250, thin="asks"))
        self.assertEqual(D(reverse["observed"]), 50)
        self.assertTrue(all(h["reason"] != "binance_shock" for h in self.raw))
        self.assertIsNone(self.step(book(10004, 51000)))

    def test_price_only_depth_only_incomplete_and_stale_books_are_quiet(self):
        self.warm_book()
        self.assertIsNone(self.step(quote(10000, 50001, thin="asks")))
        self.assertIsNone(self.step(quote(10001, 51000)))
        self.assertIsNone(self.step(quote(10002, 51000, count=4, thin="asks")))
        self.assertIsNone(self.step(quote(10003, 51000, thin="asks")))
        self.market = Market()
        self.warm_book()
        self.assertIsNone(self.step(quote(10000, 51000, delay=1501, thin="asks")))
        self.assertIsNone(self.step(quote(16000, 52000, thin="asks")))

    def test_new_book_after_a_gap_or_cold_market_requires_its_own_window(self):
        self.warm_book()
        self.assertIsNone(self.step(gap(5100, "book", venue="binance")))
        self.assertIsNone(self.step(gap(5200, "book", False, "binance")))
        self.warm_book(16000)
        self.assertIsNone(self.step(quote(15999, 49500, thin="bids")))
        self.assertIsNotNone(self.step(quote(16000, 49500, thin="bids")))
        self.market = Market()
        self.warm_book(30000)
        self.assertIsNotNone(self.step(quote(30000, 49500, thin="bids")))

    def test_completed_trade_baseline_with_book_or_trade_arriving_first(self):
        for trades_first in (False, True):
            with self.subTest(trades_first=trades_first):
                self.market = Market()
                self.warm_trades()
                price = quote(900000 if not trades_first else 900100, 49500, delay=7)
                burst = trade(900000 if trades_first else 900100, "SELL", "400", venue="binance")
                self.assertIsNone(self.step(burst if trades_first else price))
                event = self.step(price if trades_first else burst)
                self.assertEqual(event["evidence"], "flow")
                self.assertEqual(event["exchange_ms"], price["exchange_ms"])
                self.assertEqual(event["book_recv_ms"], price["recv_ms"])
                self.assertEqual(event["trade_recv_ms"], burst["recv_ms"])
                self.assertEqual(event["recv_ms"], T + 900100)
                self.assertLess(D(event["flow_imbalance_pct"]), -80)
                self.assertGreater(D(event["volume_multiple"]), 4)
                self.assertIsNone(self.step(quote(900110, 49500, thin="bids")))

    def test_no_trade_confirmation_on_opposite_skewed_or_weak_flow(self):
        self.warm_trades()
        self.assertIsNone(self.step(trade(900000, "SELL", "400", venue="binance")))
        self.assertIsNone(self.step(quote(900100, 50600)))
        self.assertIsNone(self.step(quote(901600, 49400)))
        self.assertIsNone(self.step(trade(901601, "BUY", "400", venue="binance")))
        self.assertIsNone(self.step(gap(901602, "trade", venue="binance")))
        self.assertIsNone(self.step(gap(901603, "trade", False, "binance")))
        self.assertIsNone(self.step(trade(901604, "SELL", "500", venue="binance")))
        self.assertIsNone(self.step(quote(901605, 49400)))
        self.assertEqual(self.step(quote(901610, 49400, thin="bids"))["evidence"], "depth")

    def test_trade_window_must_be_complete_and_current(self):
        self.warm_trades()
        self.assertIsNone(self.step(trade(899999, "BUY", "150", venue="binance")))
        self.assertIsNone(self.step(quote(900000, 50500)))
        self.assertEqual(self.step(trade(900100, "BUY", "150", venue="binance"))["evidence"], "flow")

    def test_signed_flow_without_volume_or_with_delayed_exchange_time_is_insufficient(self):
        self.warm_trades()
        self.assertIsNone(self.step(quote(900000, 50600)))
        self.assertIsNone(self.step(trade(900000, "BUY", "1", venue="binance")))
        self.assertIsNone(self.step(quote(901700, 50600)))
        self.assertIsNone(self.step(trade(901700, "BUY", "400", venue="binance", delay=1600)))
        self.assertIsNotNone(self.step(trade(901701, "BUY", venue="binance")))

    def test_conflicting_timeframes_use_shorter_window_once(self):
        for t in range(0, 60000, 5000):
            self.assertIsNone(self.step(quote(t, 50000 - t // 50)))
        # 49,000 -> 49,300 over ten seconds, 50,000 -> 49,300 over one minute.
        hit = self.step(quote(60000, 49300, qty="0.001"))
        self.assertEqual(hit["window_ms"], 10000)
        self.assertGreater(D(hit["observed"]), 0)
        self.assertIsNone(self.step(trade(60020, venue="binance")))

    def test_confirmation_does_not_advance_aggregate_windows(self):
        self.warm_trades()
        self.step(trade(900000, "BUY", "150", venue="binance"))
        row = quote(901001, 50600, thin="asks")
        self.market.step(row)
        flow = self.market.venues["binance"].flow
        totals = canonical({k: v.summary() for k, v in flow.total.items()})
        before = canonical(self.market.snapshot())
        self.assertEqual(self.signal.observe(self.market, row)["evidence"], "both")
        self.assertEqual(canonical({k: v.summary() for k, v in flow.total.items()}), totals)
        self.assertEqual(canonical(self.market.snapshot()), before)

    def test_same_direction_lingers_or_recrosses_within_10s_only_once(self):
        self.warm_book()
        self.assertIsNotNone(self.step(quote(10000, 49500, thin="bids")))
        self.assertIsNone(self.step(quote(10100)))
        self.assertIsNone(self.step(quote(10200, 49500, thin="bids")))
        self.assertIsNone(self.step(quote(15000, 49500, thin="bids")))
        self.assertIsNone(self.step(quote(20000, 49000, thin="bids", size="0.001")))
        self.assertIsNone(self.step(quote(20100, 49500)))
        self.assertIsNotNone(self.step(quote(20200, 49000, thin="bids", size="0.001")))

    def test_sustained_one_minute_and_adaptive_fast_thresholds(self):
        for t in range(0, 60000, 5000):
            self.assertIsNone(self.step(quote(t, 50000 - t // 100)))
        event = self.step(quote(60000, 49400, thin="bids"))
        self.assertEqual((event["window_ms"], D(event["observed"])), (60000, -120))
        self.market = Market(Policy(jump_1m_bps="300"))
        for t in range(0, 210000, 5000):
            self.assertIsNone(self.step(quote(t, 50000 + t // 100)))
        self.assertIsNone(self.step(quote(210000, 51700, thin="bids")))
        event = self.step(quote(210100, 51300, thin="bids"))
        self.assertGreater(D(event["threshold"]), 90)
