"""Real paper actor, synthetic market and a time-controlled model. No API calls."""

from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.runtime.session import LiveSession
from fly.store import Store
from fly.strategies import payload
from tests.market.test_paper import T, book, mark, stream, trade
from tests.test_decision_order_plan import PLAN
from tests.test_runtime_session import Controlled


class EntryAttentionTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(Store(root / "paper.sqlite", compact=True))
        self.worker = Controlled(self.db)
        self.actor = LiveSession(self.db, self.worker, start_ms=T, payload=payload("aggressive"))

    def feed(self, *rows):
        for row in stream(*rows):
            self.actor.add(row)

    def submit(self, **params):
        self.feed(mark(0), book(0))
        self.actor.pulse(T + 1)
        self.worker.answer("OPEN", plan=PLAN, next_min=15, **params)
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 111)

    def partial(self, qty):
        self.submit(execution="ALO", limit_px="48000", rest_ttl_ms=90000)
        self.feed(trade(200, "first", qty, "48000"))
        self.actor.pulse(T + 201)
        self.assertEqual(self.actor.state.account.qty, Decimal(qty))
        self.assertEqual(self.actor.state.plan.stop, 47500)
        self.assertEqual(len(self.worker.requests), 1)

    def next_prompt(self, when, text):
        self.assertEqual(len(self.worker.requests), 2)
        prompt = self.worker.requests[-1]["messages"][-1]["content"]
        self.assertIn(text, prompt)
        self.assertIn("标记止损47500", prompt)
        self.assertIn("按实际均价和余仓", prompt)
        self.worker.answer("WAIT", held=True, next_min=5)
        self.actor.pulse(T + when + 5)
        self.actor.pulse(T + when + 6)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + when + 5 + 300000)
        self.actor.close(T + when + 7)
        self.assertTrue(self.db.verify())

    def test_open_ioc_does_not_sleep_until_scheduled_fifteen_minute_review(self):
        self.submit()
        self.next_prompt(110, "首仓执行结束")

    def test_complete_passive_fill_wakes_once(self):
        self.partial("0.003")
        self.feed(trade(550, "rest", "0.007", "48000"))
        self.actor.pulse(T + 551)
        self.next_prompt(550, "挂单全成")

    def test_ninety_percent_waits_only_for_cancel_receipt(self):
        self.partial("0.009")
        self.actor.pulse(T + 230)
        self.assertEqual(len(self.worker.requests), 1)
        self.actor.pulse(T + 231)
        self.assertEqual(self.actor.state.account.qty, Decimal("0.009"))
        self.assertFalse(self.actor.state.live())
        self.next_prompt(230, "实成0.009/0.01000BTC 含吃单0")

    def until_cancel(self):
        self.partial("0.004")
        for now in range(2000, 30001, 2000):
            self.feed(book(now), mark(now))
        self.feed(trade(30190, "extra", "0.002", "48000"))
        self.actor.pulse(T + 30201)
        self.assertEqual(self.actor.state.live()[0].status, "CANCEL_PENDING")
        self.assertEqual(len(self.worker.requests), 1)

    def test_notify_after_actual_completion_even_if_partly_filled(self):
        self.until_cancel()
        self.feed(book(30220, sell_qty="0.001"))
        self.actor.pulse(T + 30231)
        self.assertEqual(self.actor.state.live()[0].execution, "IOC")
        self.assertEqual(len(self.worker.requests), 1)
        self.actor.pulse(T + 30331)
        self.assertEqual(self.actor.state.account.qty, Decimal("0.007"))
        self.assertFalse(self.actor.state.live())
        self.next_prompt(30330, "实成0.007/0.01000BTC 含吃单0.001")

    def test_no_top_up_if_cancel_race_reaches_ninety_percent(self):
        self.until_cancel()
        self.feed(trade(30230, "race", "0.003", "48000"))
        self.actor.pulse(T + 30231)
        self.assertFalse(self.actor.state.live())
        self.next_prompt(30230, "实成0.009/0.01000BTC 含吃单0")

    def test_price_escape_does_not_suppress_partial_entry_review(self):
        self.until_cancel()
        self.feed(book(30220, ask="48150"))
        self.actor.pulse(T + 30231)
        self.assertFalse(self.actor.state.live())
        self.next_prompt(30230, "补单超出限价或深度不足")

    def test_trading_prompt_shows_short_atr_in_dollars_and_roundtrip_cost(self):
        minute = 60000
        bars = [[T-i*minute, "45000", "45080", "44920", "45000", "1"] for i in range(240,0,-1)]
        self.feed((0,"seed",dict(interval="1m", rows=bars)), mark(0,"45000"), book(0,"44999","45001"))
        self.actor.pulse(T + 1)
        body = self.worker.requests[0]["messages"][-1]["content"]
        for expected in ("已收ATR14美元 1m/5m/15m/1h=160/160/160/缺", "40.5美元/BTC",
                         "同一波动区", "各档需独立依据", "已平累计", "首成档达90%"):
            self.assertIn(expected, body)
        self.actor.close(T + 2)
