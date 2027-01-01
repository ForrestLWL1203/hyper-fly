"""Real paper actor, synthetic market and a time-controlled model. No API calls."""

from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fly.runtime.session import LiveSession
from fly.store import Store
from fly.strategies import payload
from tests.market.test_binance_signal import quote
from tests.market.test_paper import T, book, mark, stream, trade
from tests.test_decision_order_plan import PLAN, V9_PLAN
from tests.test_runtime_session import Controlled


def legacy_price_reviews(test):
    """Replay the v8 WAIT.watch contract, retired for new entry decisions."""
    return patch("fly.decision.protocol.CURRENT_POSITION_POLICY", 8)(test)


class _EntrySession(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(Store(root / "paper.sqlite", compact=True))
        self.worker = Controlled(self.db)
        self.actor = LiveSession(self.db, self.worker, start_ms=T, payload=payload(self.strategy))

    def feed(self, *rows):
        for row in stream(*rows):
            self.actor.add(row)

    def submit(self, **params):
        self.feed(mark(0), book(0))
        self.actor.pulse(T + 1)
        plan = PLAN if self.worker.requests[-1].get("dynamic_add") else V9_PLAN
        self.worker.answer("OPEN", plan=plan, next_min=15, **params)
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 111)


class ConservativeAttentionTests(_EntrySession):
    strategy = "conservative"

    def test_unfilled_order_ignores_jump_but_reports_fill_immediately(self):
        self.submit(execution="ALO", limit_px="48000", rest_ttl_ms=90000)
        self.feed(mark(200, "48600"), book(200, "48599", "48601"))
        self.actor.pulse(T + 201)
        self.assertFalse(self.actor.state.account.qty)
        self.assertTrue(self.actor.state.live())
        self.assertEqual(len(self.worker.requests), 1)
        self.feed(mark(300), book(300), trade(300, "fill", "0.01", "48000"))
        self.actor.pulse(T + 301)
        self.assertEqual(self.actor.state.account.qty, Decimal("0.01"))
        self.assertEqual(self.actor.state.plan.stop, 47500)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["ALO_FILLED"])
        self.actor.close(T + 302)
        self.assertTrue(self.db.verify())


class EntryAttentionTests(_EntrySession):
    strategy = "aggressive"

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
        opened = self.worker.requests[0]
        self.assertIn("行情急变不会自动唤醒", opened["messages"][0]["content"])
        body = opened["messages"][-1]["content"]
        self.assertIn("1h/4h/8h/12h，日线仅背景", body)
        self.assertIn("数小时计划若窄于1h ATR", body)
        self.assertNotIn("对照短线ATR", body)
        self.assertIn(f'"id":"{opened["id"]}"', body.splitlines()[-1])
        self.assertNotIn("cvd_1m", body)
        self.assertIn("空仓无单WAIT只定时", body)
        self.assertNotIn("10s变化", body)
        held = self.worker.requests[1]["messages"][-1]["content"]
        self.assertIn("执行与风控", held)
        self.assertIn("已收量价 5m缺 15m缺", held)
        self.assertNotIn("10s变化", held)
        self.next_prompt(110, "首仓执行结束")

    def test_hourly_thesis_can_enter_immediately_and_exit_before_short_horizon(self):
        self.submit(basis_tf="1h", horizon_min=15, invalid_if="跌破支撑",
                    why="趋势偏多｜短线约15分钟｜突破延续")
        self.assertEqual(self.actor.state.account.qty, Decimal("0.01"))
        self.assertEqual(self.actor.state.plan.stop, 47500)
        held = self.worker.requests[-1]["messages"][-1]["content"]
        for item in ('"basis_tf":"1h"', '"horizon_min":15', "跌破支撑", "突破延续"):
            self.assertIn(item, held)
        self.worker.answer("WAIT", held=True, next_min=5)
        self.actor.pulse(T + 120)
        for at in range(3000, 300001, 3000):
            self.feed(mark(at), book(at))
            self.actor.pulse(T + at + 1)
        self.assertEqual(len(self.worker.requests), 2)
        self.feed(mark(300120, "48300"), book(300120, "48299", "48301"))
        self.actor.pulse(T + 300121)
        self.assertEqual(len(self.worker.requests), 3)
        self.worker.answer("CLOSE", held=True, why="已到目标", next_min=15)
        self.actor.pulse(T + 300130)
        self.actor.pulse(T + 300231)
        self.assertFalse(self.actor.state.account.qty)
        self.assertEqual(len(self.actor.state.fills), 2)
        self.actor.close(T + 300240)
        self.assertTrue(self.db.verify())

    def test_fifteen_minute_pullback_keeps_original_thesis_and_stop(self):
        self.submit(basis_tf="1h", horizon_min=120, invalid_if="失守47500", why="小时趋势延续")
        self.worker.answer("WAIT", held=True, next_min=15)
        self.actor.pulse(T + 120)
        self.actor.pulse(T + 121)
        for at in range(3000, 900001, 3000):
            price = 48000 - at // 3000
            self.feed(mark(at, str(price)), book(at, str(price - 1), str(price + 1)),
                      trade(at, str(at), "0.01", str(price)))
            self.actor.pulse(T + at + 1)
        self.assertEqual(len(self.worker.requests), 2)
        self.actor.pulse(T + 900121)
        self.assertEqual(len(self.worker.requests), 3)
        body = self.worker.requests[-1]["messages"][-1]["content"]
        for term in ('"horizon_min":120', "小时趋势延续", "失守47500", "标记止损47500"):
            self.assertIn(term, body)
        self.assertNotIn("短线结构 ", body)
        self.worker.answer("WAIT", held=True, why="支撑未破，保留原止损", next_min=5)
        self.actor.pulse(T + 900130)
        self.actor.pulse(T + 900131)
        self.assertEqual(self.actor.state.account.qty, Decimal("0.01"))
        self.assertEqual(self.actor.state.plan.stop, 47500)
        self.feed(mark(900200, "47499"), book(900200, "47498", "47500"))
        self.actor.pulse(T + 900201)
        self.actor.pulse(T + 900301)
        self.assertFalse(self.actor.state.account.qty)
        self.assertEqual(self.actor.state.rounds[-1]["reason"], "STOP")
        self.actor.close(T + 900302)
        self.assertTrue(self.db.verify())

    def test_old_deferred_shocks_do_not_contaminate_the_next_prompt(self):
        self.submit()
        self.actor._remember(dict(observations=[
            dict(reason="mid_10s_bps", venue="hl", observed="65", recv_ms=T),
            dict(reason="binance_shock", venue="binance", observed="70", recv_ms=T,
                 window_ms=10000, depth_loss_pct="91"),
            dict(reason="POSITION_RISK", plan_id=self.actor.state.plan.plan_id, at_ms=T),
            dict(reason="watch", venue="hl", metric="mark", operator="<=", threshold="47900",
                 observed="47890", recv_ms=T),
        ]))
        self.assertCountEqual([event["reason"] for event in self.actor.unconfirmed.values()],
                              ["ENTRY_RESULT", "watch"])
        self.actor.close(T + 122)

    def test_wrong_model_id_rechecks_fresh_snapshot_once_and_never_creates_order(self):
        self.feed(mark(0), book(0))
        self.actor.pulse(T + 1)
        self.worker.answer(error="REPLY_ID_MISMATCH")
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        self.assertEqual(self.actor.alarm, (T + 1010, "RETRY"))
        self.feed(mark(900, "48003"), book(900, "48002", "48004"))
        self.actor.pulse(T + 1011)
        first, second = self.worker.requests
        self.assertNotEqual(first["id"], second["id"])
        body = second["messages"][-1]["content"]
        self.assertIn("标记48003", body)
        self.assertIn("复制本轮id", body)
        self.assertNotIn(first["id"], body)
        self.assertIn(f'"id":"{second["id"]}"', body.splitlines()[-1])
        self.worker.answer(error="REPLY_ID_MISSING")
        self.actor.pulse(T + 1020)
        self.actor.pulse(T + 1021)
        self.assertEqual(self.actor.alarm[1], "RECOVERY")
        self.assertFalse(self.actor.state.orders)
        self.actor.close(T + 1022)
        self.assertTrue(self.db.verify())

    def test_flat_ignores_retired_watches_and_both_venues_shocks_including_price_watch(self):
        self.feed(mark(0), book(0))
        self.actor.pulse(T + 1)
        self.worker.answer(next_min=15, watch=[
            dict(metric="cvd_1m", operator="<=", value="-1"),
            dict(metric="change_10s_pct", operator=">=", value="0"),
            dict(metric="mark", operator=">=", value="49000", direction="LONG", check="oi"),
        ])
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        self.assertFalse(self.actor.watch.conditions)
        self.assertEqual(self.actor.log["result"]["notes"]["watch_skipped"], {"timer_only": 3})
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 10 + 1800000)
        for t in range(1000, 182001, 1000):
            self.feed(mark(t), book(t), trade(t, str(t), "0.1"), quote(t, 48000))
        self.actor.pulse(T + 182001)
        self.assertEqual(len(self.worker.requests), 1)
        self.feed(mark(183000, "47600"), book(183000, "47599", "47601"),
                  quote(183000, 47600, thin="bids"))
        self.actor.pulse(T + 183001)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 10 + 1800000)
        self.feed(mark(184000, "49000", oi="1200"), book(184000, "48999", "49001"))
        self.actor.pulse(T + 184001)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertFalse(self.actor.state.orders)
        message = self.worker.requests[-1]["messages"][-1]["content"]
        self.assertNotIn("急变）", message)
        self.assertNotIn("cvd_1m", message)
        self.assertNotIn("10/60s", message)
        self.actor.close(T + 184002)

    def test_held_price_watch_remembers_transient_crossing_but_waits_for_minimum_interval(self):
        self.submit()
        self.worker.answer("WAIT", held=True, next_min=15, watch=[
            dict(metric="mark", operator="<=", value="47900"),
        ])
        self.actor.pulse(T + 120)
        self.actor.pulse(T + 121)
        self.feed(mark(1000, "47890"), book(1000, "47889", "47891"))
        for t in range(2000, 180001, 2000):
            self.feed(mark(t), book(t))
        self.actor.pulse(T + 180119)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 180120)
        self.actor.pulse(T + 180121)
        self.assertEqual(len(self.worker.requests), 3)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["watch"])
        self.assertEqual(self.actor.state.plan.stop, 47500)
        self.assertEqual(self.actor.state.account.qty, Decimal("0.01"))
        self.actor.close(T + 180122)
        self.assertTrue(self.db.verify())

    def test_held_minute_drift_and_binance_shock_keep_original_reservation(self):
        self.submit()
        self.worker.answer("WAIT", held=True, next_min=15)
        self.actor.pulse(T + 120)
        self.actor.pulse(T + 121)
        observed = set()
        for t in range(1000, 62000, 1000):
            mid = 48000 + t // 100
            for row in stream(mark(t, str(mid)), book(t, str(mid-1), str(mid+1)),
                              quote(t, mid, thin="asks" if t >= 60000 else None)):
                reason, hits = self.actor.add(row)
                self.assertIsNone(reason)
                observed.update((hit["venue"], hit["reason"]) for hit in hits)
        self.actor.pulse(T + 61001)
        self.assertIn(("hl", "mid_1m_bps"), observed)
        self.assertIn(("binance", "mid_1m_bps"), observed)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 120 + 900000)
        self.feed(quote(62000, 49000, thin="asks"))
        self.assertIn("mid_10s_bps", [hit["reason"] for hit in self.actor.feed.last_observations])
        self.actor.pulse(T + 62001)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 120 + 900000)
        self.actor.close(T + 62002)

    def test_held_hl_jumps_in_both_directions_leave_scheduled_wake_intact(self):
        self.submit()
        self.worker.answer("WAIT", held=True, next_min=3)
        self.actor.pulse(T + 120)
        self.actor.pulse(T + 121)
        directions = set()
        for t in range(1000, 180001, 1000):
            mid = 48500 if 10000 <= t < 25000 else 48000
            self.feed(mark(t, str(mid)), book(t, str(mid - 1), str(mid + 1)))
            for hit in self.actor.feed.last_observations:
                if hit["reason"] == "mid_10s_bps":
                    directions.add(Decimal(hit["observed"]) > 0)
        self.assertEqual(directions, {True, False})
        self.actor.pulse(T + 180119)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 180120)
        self.actor.pulse(T + 180121)
        self.assertEqual(len(self.worker.requests), 3)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["SCHEDULED"])
        self.actor.close(T + 180122)
        self.assertTrue(self.db.verify())

    def test_rapid_approach_to_stop_is_quiet_but_crossing_still_closes(self):
        self.submit()
        self.worker.answer("WAIT", held=True, next_min=15)
        self.actor.pulse(T + 120)
        self.actor.pulse(T + 121)
        self.feed(mark(6000, "47700"), book(6000, "47699", "47701"))
        self.feed(mark(7000, "47540"), book(7000, "47539", "47541"))
        self.actor.pulse(T + 7001)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 120 + 900000)
        self.assertEqual(self.actor.state.account.qty, Decimal("0.01"))
        self.assertEqual(self.actor.state.plan.stop, 47500)
        self.feed(mark(7200, "47499"), book(7200, "47498", "47500"))
        self.actor.pulse(T + 7201)
        self.assertEqual(self.actor.state.plan.exit_reason, "STOP")
        self.actor.pulse(T + 7301)
        self.assertFalse(self.actor.state.account.qty)
        self.assertEqual(self.actor.state.rounds[-1]["reason"], "STOP")
        self.actor.close(T + 7302)
        self.assertTrue(self.db.verify())

    def test_venue_bursts_do_not_supersede_an_inflight_fill_review(self):
        self.submit()
        pending = self.actor.pending
        self.assertIsNotNone(pending)
        for t in range(1000, 11000, 1000):
            self.feed(mark(t), book(t), quote(t, 48000))
        self.feed(quote(11000, 48350, thin="asks"))
        self.feed(mark(11100, "48350"), book(11100, "48349", "48351"))
        self.feed(mark(11200), book(11200))
        self.actor.pulse(T + 11201)
        self.assertIs(self.actor.pending, pending)
        self.assertFalse(self.worker.cancelled)
        self.worker.answer("WAIT", held=True, next_min=15)
        self.actor.pulse(T + 11202)
        self.actor.pulse(T + 11203)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 11202 + 900000)
        self.actor.close(T + 11204)
        self.assertTrue(self.db.verify())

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
        for expected in ("已收ATR14美元 5m/15m/1h=160/160/缺", "40.5美元/BTC",
                         "同一波动区", "各档需独立依据", "已平累计", "首仓达90%"):
            self.assertIn(expected, body)
        self.actor.close(T + 2)
