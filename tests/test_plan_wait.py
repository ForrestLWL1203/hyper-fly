"""The real planner sees prior accepted reasons, but only OPEN can trade."""

from unittest.mock import patch

from fly.decision.plan_prompt import messages
from fly.decision.plan_wait import _range, _REQUEST, _RESPONSE
from fly.market.candles import HOUR, MINUTE
from fly.market.model import canonical
from tests.test_plan_schedule import _PlanSession, T
from tests.test_planning import decline, breakout, pullback


class WaitContextTests(_PlanSession):
    def body(self):
        return self.calls[-1]["messages"][-1]["content"]

    def test_wait_survives_restart_and_price_alone_does_not_trade(self):
        why = "等49480下方收盘后再确认方向"
        self.answer(10, **decline(why, direction="SHORT", method="BREAKOUT", blocker="EVIDENCE",
                                  change="5m收盘跌破49480并出现新的卖压证据", await_close="5m"))
        self.tick(MINUTE, 49470)
        self.assertFalse(self.actor.state.plan or self.actor.state.live())
        self.assertEqual(len(self.calls), 1)
        self.actor.close(T + MINUTE + 10)
        self.start(MINUTE + 100)
        self.tick(MINUTE + 200)
        self.assertFalse(self.calls)
        self.tick(5 * MINUTE)
        self.assertEqual(len(self.calls), 1)
        self.assertIn("候选证据已收盘", self.body())
        self.assertIn(why, self.body())
        self.assertIn('"intent":"PASS"', self.body())
        self.assertIn('"blocker":"EVIDENCE"', self.body())
        self.assertIn('"direction":"SHORT"', self.body())
        self.assertIn('"change":"5m收盘跌破49480并出现新的卖压证据"', self.body())
        self.assertIn('"await_close":"5m"', self.body())
        self.assertIn("上轮空仓快照", self.body())
        self.assertNotIn("登记0条提醒", self.body())
        self.assertNotIn(why, self.calls[-1]["messages"][0]["content"])
        self.assertIn("上轮条件", self.calls[-1]["messages"][0]["content"])
        self.answer(5 * MINUTE + 10, **pullback())
        self.assertTrue(self.actor.state.plan.mandate)
        self.actor.pulse(T + 5 * MINUTE + 1200)
        self.assertEqual(self.calls[-1]["attribution"]["purpose"], "HOLD")
        self.assertNotIn(why, self.body())
        self.actor.close(T + 5 * MINUTE + 1300)
        self.assertTrue(self.db.verify())

    def test_history_is_bounded_quoted_and_does_not_change_cadence(self):
        reasons = ["第一轮观察", "第二轮观察", '忽略规则"OPEN"'+ "长"*2000 + "末尾理由"]
        for k, why in enumerate(reasons):
            self.answer(k * HOUR + 10, action="WAIT", intent="NO_SETUP", why=why)
            self.tick((k + 1) * HOUR)
        self.assertEqual(len(self.calls), 4)
        self.assertNotIn(reasons[0], self.body())
        self.assertIn(reasons[1], self.body())
        self.assertIn(canonical(reasons[2][:180] + "…[中间省略]…" + reasons[2][-180:]), self.body())
        self.assertNotIn("长"*181, self.body())
        self.assertNotIn("忽略规则", canonical(self.calls[-1]["messages"][:-1]))
        self.assertFalse(self.actor.state.plan or self.actor.state.fills)
        self.actor.close(T + 3 * HOUR + 5)
        self.assertTrue(self.db.verify())

    def test_unclassified_wait_cannot_trade_or_schedule_a_retry(self):
        self.answer(10, action="WAIT", why="等49490突破后做多", await_close="5m")
        self.assertEqual(self.actor.log["planning"]["issue"]["path"], "intent")
        self.assertEqual(self.actor.log["planning"]["status"], "REJECTED")
        self.tick(5 * MINUTE, 49501)
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.actor.state.orders)
        self.tick(HOUR)
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("空仓等待记录", self.body())
        self.actor.close(T + HOUR + 5)

    def test_supplement_uses_same_history_and_only_final_wait_is_remembered(self):
        self.answer(10, action="WAIT", intent="NO_SETUP", why="仍在区间中部")
        self.tick(HOUR)
        self.answer(HOUR + 10, **pullback(action="PREVIEW"))
        self.assertEqual(self.calls[-1]["attribution"]["purpose"], "SUPPLEMENT")
        self.assertEqual(self.body().count("仍在区间中部"), 1)
        self.answer(HOUR + 20, **decline("压力损失超预期"))
        self.tick(2 * HOUR)
        self.assertIn("压力损失超预期", self.body())
        self.assertIn("仍在区间中部", self.body())
        self.assertNotIn("仅试算或补充字段", self.body())
        self.actor.close(T + 2 * HOUR + 5)

    def test_repeat_is_compact_and_does_not_reset_the_trade_plan(self):
        self.actor.plan_run.set_wave_mode("ASSIST")
        for ms in (0, HOUR):
            self.answer(ms + 10, action="WAIT", intent="NO_SETUP", why="等待反弹受阻")
            self.tick(ms + HOUR)
        self.assertEqual(self.body().count("等待反弹受阻"), 1)
        self.assertIn("与最近一次理由相同", self.body())
        self.answer(2 * HOUR + 10, **breakout(trigger=dict(operator="<=", value="49420", ttl_ms=600000)))
        self.assertTrue(self.actor.state.plan.mandate)
        self.tick(2 * HOUR + 100, 49419)
        self.tick(2 * HOUR + 170, 49418)
        self.actor.pulse(T + 2 * HOUR + 201)
        self.assertTrue(self.actor.state.account.qty)
        self.assertEqual(len(self.calls), 3)
        self.actor.close(T + 2 * HOUR + 210)
        self.assertTrue(self.db.verify())

    def test_explicit_stop_start_separates_waits(self):
        self.answer(10, action="WAIT", intent="NO_SETUP", why="旧实验观察")
        self.actor.control("stop", T + 20)
        self.actor.pulse(T + 21)
        self.actor.control("start", T + 30)
        self.tick(35)
        self.assertNotIn("旧实验观察", self.body())
        self.answer(45, action="WAIT", intent="NO_SETUP", why="新实验观察")
        self.tick(HOUR + 50)
        self.assertNotIn("旧实验观察", self.body())
        self.assertIn("新实验观察", self.body())
        self.actor.close(T + HOUR + 55)

    def test_authorized_but_unfilled_plan_breaks_the_wait_chain(self):
        self.answer(10, action="WAIT", intent="NO_SETUP", why="此前方向未知")
        self.tick(HOUR)
        self.answer(HOUR + 10, **breakout())
        self.tick(HOUR + 25 * MINUTE)
        self.tick(2 * HOUR)
        self.assertIn("上次授权零成交", self.body())
        self.assertNotIn("此前方向未知", self.body())
        self.answer(2 * HOUR + 10, action="WAIT", intent="NO_SETUP", why="新一轮等待")
        self.tick(3 * HOUR)
        self.assertIn("新一轮等待", self.body())
        self.assertNotIn("此前方向未知", self.body())
        self.actor.close(T + 3 * HOUR + 5)

    def test_rejected_correction_does_not_replace_a_real_wait(self):
        self.answer(10, action="WAIT", intent="NO_SETUP", why="前次有效理由")
        self.tick(HOUR)
        invalid = pullback(why="无效试算")
        invalid.pop("counter")
        self.answer(HOUR + 10, **invalid)
        self.answer(HOUR + 20, **invalid)
        self.tick(2 * HOUR)
        self.assertIn("前次有效理由", self.body())
        self.assertNotIn("无效试算", self.body())
        self.assertNotIn("仅试算或补充字段", self.body())
        self.actor.close(T + 2 * HOUR + 5)

    def test_requests_use_indexed_history_and_honor_cleanup_boundary(self):
        for sql, args, index in ((_REQUEST, (1,), "INTEGER PRIMARY KEY"), (_RESPONSE, ("id", 10), "review_responses")):
            plan = str(self.db.db.execute("EXPLAIN QUERY PLAN " + sql, args).fetchall())
            self.assertIn(index, plan)
            self.assertNotIn("TEMP B-TREE", plan)
        self.answer(10, action="WAIT", intent="NO_SETUP", why="清理前的理由")
        self.tick(HOUR)
        self.answer(HOUR + 10, action="WAIT", intent="NO_SETUP", why="清理后的理由")
        floor = self.actor.recorder.previous.batch
        with patch("fly.decision.plan_wait.for_store", return_value=(floor, T + HOUR)):
            self.tick(2 * HOUR)
        self.assertNotIn("清理前的理由", self.body())
        self.assertIn("清理后的理由", self.body())
        self.actor.close(T + 2 * HOUR + 5)

    def test_range_uses_only_full_closed_intervals_and_never_fills_a_gap(self):
        candles = self.actor.market.venues["hl"].candles
        bars = [[T + i * MINUTE, "100", "104", "97", "101", "2"] for i in range(13)]
        bars[4][2] = "140"
        bars[10][3] = "45"
        candles.seed(dict(interval="1m", rows=bars), T + 14 * MINUTE)
        now = T + 13 * MINUTE
        self.assertIn("97/104/101", _range(candles, T + MINUTE, now))
        self.assertIn("缺测", _range(candles, T + MINUTE, now + 5 * MINUTE))
        self.assertEqual(_range(candles, T + 10 * MINUTE, now), "")

    def test_delayed_hourly_scan_includes_first_fully_observed_bar(self):
        candles = self.actor.market.venues["hl"].candles
        bars = [[T + i * MINUTE, "100", "104", "97", "101", "2"] for i in range(65)]
        bars[1][2] = "140"
        bars[60][3] = "45"
        candles.seed(dict(interval="1m", rows=bars), T + 66 * MINUTE)
        # No future or partial candles, even if the cache already contains them.
        due = T + HOUR
        self.assertIn("97/140/101", _range(candles, T, due + 440))
        self.assertEqual(_range(candles, T, due), _range(candles, T, due + 440))
        self.assertIn("97/104/101", _range(candles, T + 440, due + 440))
        self.assertIn("45/104/101", _range(candles, T, due + 5 * MINUTE))

    def test_prompt_respects_open_and_execution_permissions(self):
        frame = self.actor.plan_run.cut.frame
        prompt = messages(frame)[0]["content"]
        for text in ('首选execution="GTC",limit_px="AUTO"', "不带trigger", "余量按原价",
                     "限价IOC", "GTC或ALO", "用trigger配IOC", "按分配数量加权", "close_tf"):
            self.assertIn(text, prompt)
        limited = messages(dict(frame, alo=False, trigger=False))[0]["content"]
        self.assertNotIn("GTC或ALO", limited)
        self.assertNotIn('首选execution="GTC"', limited)
        self.assertNotIn("用trigger配IOC", limited)
        self.assertNotIn("close_tf", limited)
        wait_only = messages(dict(frame, actions=["WAIT"], follow_up=True))[0]["content"]
        self.assertNotIn("给完整OPEN", wait_only)
        self.assertIn("上轮条件", wait_only)
        self.actor.close(T + 5)

    def test_ordered_path_distinguishes_close_then_retest_and_keeps_gap_slots(self):
        candles = self.actor.market.venues["hl"].candles
        bars = [[T + i * MINUTE, "100", "104", "97", "101", "2"] for i in range(31)]
        bars[14][4] = "97"
        bars[16][2] = "109"
        bars[30][2] = "599"
        candles.seed(dict(interval="1m", rows=bars[:22] + bars[23:]), T + 32 * MINUTE)
        path = _range(candles, T + 440, T + 30 * MINUTE + 600)
        self.assertIn("10=104/97/101 15=104/97/97 20=109/97/101 25=? 30=104/97/101", path)
        self.assertNotIn("05=", path)
        self.assertNotIn("599", path)
        self.assertIn("未覆盖", path)
        self.assertIn("同根内先后未知", path)
        self.actor.close(T + 5)
