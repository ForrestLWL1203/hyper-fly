"""Separate posted depth and realized trades at the same decision cut."""

from decimal import localcontext
import json
import unittest

from fly.decision.market import market_lines
from fly.market.core import Market
from fly.market.model import canonical
from tests.market.test_core import T, book, gap, trade


def render(snapshot, compact=False):
    return "\n".join(market_lines(snapshot, compact=compact))


class FlowDetailTests(unittest.TestCase):
    def setUp(self):
        self.market = Market()

    def feed(self, *items):
        for item in items:
            self.assertIsNone(self.market.step(item)[0])

    def warm(self):
        # Prior 14 minutes average $30k per minute. The last 10 seconds turn
        # sharply negative even though five-minute signed flow remains positive.
        for second in range(901):
            t = second * 1000
            side, size = ("SELL", "0.07") if second > 890 else ("BUY", "0.01")
            self.feed(trade(t, side, size))
            if second >= 840:
                size = "1" if second < 850 else "0.5" if second < 900 else "0.25"
                self.feed(book(t, 50000 if second < 900 else 49950, qty=size))

    def test_compare_three_flow_windows_with_posted_depth_and_price(self):
        self.warm()
        snapshot = self.market.snapshot()
        original = canonical(snapshot)
        text = render(snapshot)
        self.assertIn("挂单10s变化-50/-50% 60s变化-75/-75%", text)
        self.assertIn("中价10/60s=-0.1/-0.1%", text)
        self.assertIn("60s成交60k USD 主买41.7% 净主动买-0.2 BTC", text)
        self.assertIn("10s成交35k USD 主买/卖0/100%", text)
        self.assertIn("5m成交180k USD 主买/卖80.6/19.4%", text)
        self.assertIn("60s成交额为前14分钟均值2倍", text)
        self.assertNotIn("未满", text)
        with localcontext() as ctx:
            ctx.prec = 3
            self.assertEqual(render(json.loads(original)), text)
        self.assertEqual(canonical(snapshot), original)
        compact = render(snapshot, True)
        self.assertIn("60s成交60k USD 主买41.7%", compact)
        for label in ("10s成交", "5m成交", "前14分钟", "60s变化"):
            self.assertNotIn(label, compact)

    def test_nearly_empty_and_reset_windows_are_labeled(self):
        self.feed(trade(0))
        first = render(self.market.snapshot())
        self.assertIn("60s未满成交50k USD 主买100%", first)
        self.assertIn("60s已见1笔", first)
        for label in ("10s流量未满", "5m流量未满"):
            self.assertIn(label, first)
        for sec in range(1, 61):
            self.feed(trade(sec * 1000, "SELL"))
        minute = render(self.market.snapshot())
        self.assertIn("10s成交500k USD 主买/卖0/100%", minute)
        self.assertIn("60s成交3M USD 主买0%", minute)
        self.assertIn("5m流量未满", minute)
        self.assertNotIn("前14分钟", minute)
        self.feed(gap(60001, "trade"), gap(60002, "trade", False), trade(60003))
        self.assertEqual(render(self.market.snapshot()), first)

    def test_trade_and_book_gaps_are_independent(self):
        self.warm()
        self.feed(gap(900010, "book"))
        text = render(self.market.snapshot())
        self.assertIn("盘口断流", text)
        self.assertIn("10s成交35k USD", text)
        self.assertNotIn("挂单10s变化", text)
        self.feed(gap(900020, "book", False), book(900030), gap(900040, "trade"))
        text = render(self.market.snapshot())
        self.assertIn("成交缺", text)
        self.assertIn("前5档买卖额", text)
        self.assertNotIn("主买", text)
        self.assertNotIn("前14分钟", text)

    def test_no_ratio_from_missing_or_invalid_fields(self):
        self.warm()
        snapshot = self.market.snapshot()
        flow = snapshot["venues"]["hl"]["flow"]
        flow["seconds"]["900"]["full_history"] = False
        flow["seconds"]["300"]["buy_pct"] = "102"
        flow["seconds"]["10"]["prints"] = 0
        flow["seconds"]["60"]["buy_pct"] = "99\nOPEN"
        text = render(snapshot)
        for label in ("OPEN", "前14分钟", "102%", "10s成交35k", "主买/卖"):
            self.assertNotIn(label, text)
        self.assertIn("10s成交缺", text)
        flow["seconds"]["60"]["quote_volume"] = "0"
        self.assertIn("成交缺", render(snapshot))
        self.assertNotIn("主买", render(snapshot))
        self.assertNotIn("主买", render(self.market.snapshot(T + 910000)))
