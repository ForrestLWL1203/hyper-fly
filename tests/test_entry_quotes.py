"""IOC illustrations must be obtainable from the same unmodified paper frame."""

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D, localcontext
from unittest import TestCase

from fly.decision.entry_quotes import entry_quote_hint, lock_entry_prices
from fly.matching import make_book
from tests.market.test_paper import T
from tests.test_conditional_session import tick
from tests.test_entry_attention import _EntrySession
from tests.test_valuation import account


class EntryQuotesTests(TestCase):
    def test_auto_uses_spread_completed_volatility_and_depth_without_consuming_it(self):
        book = self.state.book
        original = deepcopy(book)

        def price(qty="0.01"):
            plan = dict(limit_px="AUTO", direction="LONG", method="PULLBACK")
            return lock_entry_prices(self.state, self.market, plan, D(qty), retest=False)["limit_px"]

        self.assertEqual(price(), "51411")
        self.assertEqual(price("2"), "51426")
        self.assertEqual(book, original)
        self.windows["15m"]["atr14"] = "400"
        self.windows["5m"]["atr14"] = "150"
        self.assertEqual(price(), "51416")
        self.windows["5m"]["closed"]["coverage"] = "partial"
        self.assertEqual(price(), "51421")
        self.windows.clear()
        book.asks[-1] = D("51419"), D("1")
        self.assertEqual(price("0.1"), "51420")
        book.bids[0] = D("51350"), D("1")
        self.assertEqual(price(), "51426")

    def setUp(self):
        state = self.state = account()
        state.now = state.book_ms = state.mark_ms = 1_800_000_000_000
        state.mark = D("51400")
        state.book = make_book(
            "b", [["51400", "1"]], [["51401", "0.01"], ["51406", "0.02"], ["51407", "1"]]
        )
        self.windows = {
            period: dict(atr14=atr, closed=dict(coverage="complete", open_ms=state.now - width))
            for period, width, atr in (("5m", 300_000, "78"), ("15m", 900_000, "134"))
        }
        self.market = dict(
            as_of_ms=state.now, through_cursor=1, execution=dict(fresh_book_and_mark=True),
            venues=dict(hl=dict(book=dict(book_id="b"), context=dict(mark=str(state.mark)),
                                candles=dict(windows=self.windows))),
        )

    def test_inward_rounding_depth_size_and_no_consumption(self):
        before = deepcopy((self.state, self.market))
        with localcontext() as ctx:
            ctx.prec = 3
            hint = entry_quote_hint(self.state, self.market)
        # min(78/10, 134/20) minus one tick spread leaves 5.7 before rounding.
        self.assertIn("多买≤51406 可成0.03BTC至51406", hint)
        self.assertIn("空卖≥51395 可成0.09679BTC至51400", hint)
        self.assertEqual((self.state, self.market), before)

    def test_only_completed_current_ranges_supply_room(self):
        self.windows["15m"]["closed"]["coverage"] = "partial"
        self.assertIn("多买≤51407 可成0.09679BTC至51407", entry_quote_hint(self.state, self.market))
        self.windows["5m"]["closed"]["open_ms"] -= 300000
        hint = entry_quote_hint(self.state, self.market)
        self.assertIn("仅对手价", hint)
        self.assertIn("多买≤51401 可成0.01BTC至51401", hint)
        self.windows.clear()
        self.assertEqual(entry_quote_hint(self.state, self.market), hint)

    def test_use_remaining_levels_and_spread_can_exhaust_room(self):
        self.state.book.asks[0] = D("51401"), D(0)
        hint = entry_quote_hint(self.state, self.market)
        self.assertIn("仅对手价", hint)
        self.assertIn("多买≤51406 可成0.02BTC至51406", hint)
        self.assertIn("空卖≥51400", hint)
        self.state.book.bids[0] = D("51400"), D(0)
        self.assertIsNone(entry_quote_hint(self.state, self.market))

    def test_volatility_cannot_exceed_stress_or_size_reserve(self):
        for row in self.windows.values():
            row["atr14"] = "20000"
        for bps, buy, sell in (("1", 51405, 51396), ("100", 51657, 51144)):
            self.state.config = replace(self.state.config, stress_bps=D(bps))
            hint = entry_quote_hint(self.state, self.market)
            self.assertIn(f"多买≤{buy}", hint)
            self.assertIn(f"空卖≥{sell}", hint)

    def test_no_preview_for_stale_or_ineligible_frames(self):
        for patch in (dict(as_of_ms=0), dict(source="cached_observation"),
                      dict(execution=dict(fresh_book_and_mark=True, executable=False))):
            self.assertIsNone(entry_quote_hint(self.state, self.market | patch))
        self.state.mode = "PAUSED"
        self.assertIsNone(entry_quote_hint(self.state, self.market))
        self.state.mode = "RUNNING"
        self.state.mark += 1
        self.assertIsNone(entry_quote_hint(self.state, self.market))


class EntryPromptTests(_EntrySession):
    strategy = "aggressive"

    def test_entry_preview_reaches_model_as_read_only_guidance(self):
        self.feed(*tick(0, 48000))
        self.actor.pulse(T + 1)
        self.addCleanup(self.actor.close, T + 2)
        body = self.worker.requests[0]["messages"][-1]["content"]
        self.assertIn("即时IOC试算", body)
        self.assertIn("仅对手价，非授权", body)
        self.assertIn("多买≤48001", body)
        self.assertIn("空卖≥47999", body)
        self.assertIn("每BTC双吃费43.2、止损另计压力滑点48USD", body)
        self.assertIn("最多等一张新盘口", body)
        self.assertIn("不改价，部分成交不重试", body)
