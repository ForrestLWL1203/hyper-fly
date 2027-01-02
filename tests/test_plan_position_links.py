"""Plan-mode dashboard projection against an actual temporary paper ledger."""

from pathlib import Path
from unittest import TestCase

from fly.dashboard import mapper
from fly.dashboard.board import Board
from fly.dashboard.decision_index import DecisionIndex, _ORDER_ENDS
from fly.dashboard.decisions import collect, _plan_trigger
from fly.dashboard.routes import filters
from fly.dashboard.inventory import Inventory
from fly.decision import history_scope
from tests import test_plan_schedule as schedule
from tests.market.test_paper import T, gap, stream, trade
from tests.test_planning import breakout, decline, pullback


class PlanPositionLinks(TestCase):
    def setUp(self):
        self.app = app = schedule.PlanSessionTests()
        self.addCleanup(app.doCleanups)
        app.setUp()
        self.out = Path(app.db.db.execute("PRAGMA database_list").fetchone()[2]).parent
        self.board = Board(self.out.parent)
        self.board.out = self.out

    def page(self, kind="all"):
        return self.board.get("decisions", filters("decisions", "kind=" + kind, False))

    def detail(self, row):
        return self.board.get("decision", {"id": row["id"]})

    def test_declined_candidate_shows_the_blocker_without_a_phantom_position(self):
        app = self.app
        app.answer(10, **decline("原止损距离超过预算" * 40, direction="SHORT"))
        row, = self.page("PLAN")["rows"]
        self.assertEqual(row["action"], "WAIT")
        self.assertTrue(row["summary"].startswith("放弃回撤做空·风险不合适"))
        self.assertNotIn("positionId", self.detail(row))
        self.assertFalse(self.page("trades")["rows"])
        self.assertTrue(app.actor.log["result"]["notes"]["why"].endswith(decline()["change"]))

    def test_closed_round_and_new_planning_share_one_call_and_no_fake_exit(self):
        app = self.app
        app.open()
        app.tick(1500, 50299)
        app.tp(1600)
        app.tick(1800, 50301)
        app.answer(1900, action="WAIT", intent="NO_SETUP", why="暂无重入依据")
        page = self.page()
        self.assertEqual(page["counts"]["all"], 3)
        self.assertEqual([r["stage"] for r in page["rows"]], ["CLOSE", "HOLD", "PLAN"])
        close, = self.page("CLOSE")["rows"]
        self.assertEqual(close["action"], "WAIT")
        self.assertEqual(self.detail(close)["trigger"], "止盈平仓，同步规划下一轮")
        self.assertNotIn("positionId", self.detail(close))
        held, = self.page("HOLD")["rows"]
        self.assertEqual((held["method"], held["action"]), ("趋势回撤", "HOLD"))
        self.assertEqual(self.detail(held)["trigger"], "首笔成交")
        self.assertEqual(len(self.page("trades")["rows"]), 1)
        self.assertEqual(len(app.calls), 3)

    def test_manual_close_is_acknowledged_once(self):
        app = self.app
        app.open()
        state = app.actor.state
        app.actor.control("close", T + 1500, request=dict(
            action="MANUAL_CLOSE", account_version=state.version, plan_id=state.plan.plan_id))
        app.actor.pulse(T + 1800)
        app.worker.answer("WAIT")
        app.actor.pulse(T + 1900)
        app.actor.pulse(T + 1901)
        receipt, = self.page("CLOSE")["rows"]
        self.assertEqual(receipt["action"], "ACK")
        self.assertIn("仅反馈结果", self.detail(receipt)["trigger"])
        self.assertNotIn("side", receipt)

    def assert_no_position(self, pid):
        page = self.board.get("positions", force=True)
        self.assertEqual(page["counts"], dict(all=0, active=0, closed=0))
        self.assertEqual(page["rows"], [])
        self.assertFalse(any(page["summary"][k] for k in ("opens", "holding", "pending", "closed")))
        self.assertIsNone(self.board.inventory.current)
        self.assertIsNone(self.board.get("position", {"id": pid}))
        for row in self.page()["rows"]:
            self.assertNotIn("positionId", self.detail(row))
        return page

    def test_rested_gtc_disappears_but_trade_gap_receipt_links_to_authorization(self):
        app = self.app
        app.answer(10, **pullback(execution="GTC", rest_ttl_ms=120000, limit_px="49495"))
        app.tick(200)
        initial, = self.board.get("positions")["rows"]
        self.assertEqual(initial["status"], "pending")
        for row in stream(gap(400, "trade")):
            app.actor.add(row)
        app.actor.pulse(T + 600)
        self.assert_no_position(initial["id"])
        receipt, original = self.page()["rows"]
        self.assertIn("逐笔成交中断", receipt["summary"])
        detail = self.detail(receipt)
        self.assertEqual(detail["originalId"], original["id"])
        self.assertIn("GTC 限价挂单，有效期 2 分钟", detail["result"])
        self.assertIn("限价 $49495，成交 0 /", detail["result"])

    def test_alo_expiry_keeps_original_quote_only_in_decisions(self):
        app = self.app
        app.answer(10, **pullback(execution="ALO", rest_ttl_ms=60000, limit_px="49495"))
        app.tick(200)
        initial, = self.board.get("positions")["rows"]
        for ms in range(2000, 62000, 2000):
            app.tick(ms)
        app.tick(60500)
        self.assert_no_position(initial["id"])
        receipt, = self.page("PROGRAM")["rows"]
        self.assertEqual((receipt["summary"], receipt["orderState"]), ("限价挂单到期", "EXPIRED"))
        self.assertIn("ALO 限价挂单，有效期 1 分钟", self.detail(receipt)["result"])

    def test_expired_entry_leaves_inventory_without_losing_its_receipt(self):
        app = self.app
        app.answer(10, **breakout(trigger=dict(operator="<=", value="49420", ttl_ms=60000)))
        row, = self.page()["rows"]
        self.assertEqual(row["orderState"], "ARMED")
        initial = self.board.get("positions")
        self.assertEqual(initial["counts"]["active"], 1)
        pid = initial["rows"][0]["id"]
        self.assertEqual(self.detail(row)["positionId"], pid)
        for ms in range(2000, 60000, 2000):
            app.tick(ms)
        app.tick(60012)
        rows = self.assert_no_position(pid)
        self.assertEqual(self.board.get("positions", {"kind":"active"})["rows"], [])
        receipt, row = self.page()["rows"]
        self.assertEqual((receipt["stage"], receipt["action"]), ("PROGRAM", "CANCEL"))
        self.assertEqual(receipt["at"], T + 60010)
        self.assertIn("未满足全部条件，授权到期", receipt["summary"])
        self.assertIn("已达 0/1", receipt["summary"])
        self.assertEqual(self.page("PROGRAM")["rows"], [receipt])
        self.assertEqual(self.page("PLAN")["rows"], [row])
        self.assertFalse(self.page("issues")["rows"])
        self.assertIsNone(receipt.get("tokens"))
        self.assertEqual(rows["usage"]["count"], 1)
        detail = self.detail(receipt)
        self.assertEqual(detail["originalId"], row["id"])
        self.assertIn("原条件 ≤$49420，有效期 1 分钟", detail["result"])
        self.assertIn("成交 0 /", detail["result"])
        self.assertEqual(self.board.get("decisions", force=True)["rows"], [receipt, row])
        plan = app.db.db.execute("EXPLAIN QUERY PLAN " + _ORDER_ENDS, (0,)).fetchall()
        self.assertIn("SEARCH events USING INDEX order_end_receipts", str(plan))
        self.assertEqual(row["orderState"], "EXPIRED")

    def test_expiring_conditional_order_does_not_invent_a_second_decision(self):
        app = self.app
        app.answer(10, **breakout(trigger=dict(operator="<=", value="49420", ttl_ms=600000)))
        app.tick(25 * 60000)
        self.assertFalse(app.actor.state.plan)
        receipt, row = self.page()["rows"]
        self.assertEqual(receipt["stage"], "PROGRAM")
        self.assertIn("中断", receipt["summary"])
        self.assertEqual(self.board.get("positions")["usage"]["count"], 1)
        self.assertTrue(row["success"] and row["conditional"])
        self.assertEqual(row["method"], "突破延续")
        self.assertIn("未成交", self.detail(row)["result"])
        self.assertFalse(self.page("issues")["rows"])

    def test_correctable_draft_then_invalid_final_are_distinct(self):
        app = self.app
        draft = pullback()
        draft.pop("counter")
        app.answer(10, **draft)
        app.answer(20, **draft)
        failed, repair = self.page("PLAN")["rows"]
        self.assertEqual((repair["action"], failed["action"]), ("REVISE", "ERROR"))
        self.assertEqual(self.page("issues")["rows"], [failed])
        self.assertEqual(failed["summary"], "计划缺少反证")
        self.assertFalse(self.page("WAIT")["rows"])
        self.assertFalse(self.page("trades")["rows"])

    def test_new_state_skips_only_the_superseded_request(self):
        app = self.app
        app.worker.answer(error="STALE_REQUEST")
        app.actor.pulse(T + 10)
        app.actor.pulse(T + 11)
        skip, = self.page("SKIP")["rows"]
        self.assertEqual(self.page("PLAN")["rows"], [skip])
        self.assertEqual(skip["action"], "SKIP")
        self.assertIsNone(skip["success"])
        self.assertFalse(self.page("issues")["rows"])

    def test_carry_and_miss_are_not_triggers_and_details_are_allowlisted(self):
        self.assertEqual(_plan_trigger(dict(
            purpose="PLAN", reasons=["PLAN_STRUCTURE", "PLAN_MISS"])), "15 分钟放量收盘突破原小时区间")
        self.assertEqual(_plan_trigger(dict(
            purpose="PLAN", reasons=["PLAN_REASSESS", "PLAN_MISS"])), "原开仓条件失效后重新规划")
        self.assertEqual(_plan_trigger(dict(
            purpose="PLAN", reasons=["SCHEDULED","PLAN_CLOSE","PLAN_MISS"],
            observations=[{"detail": "NEVER_SEND"}])), "空仓定时规划")
        self.assertEqual(_plan_trigger(dict(
            purpose="HOLD", reasons=["PLAN_BOUNDARY","PLAN_HORIZON","PLAN_ENTRY","NEVER_SEND"])),
            "触及计划失效边界、到达持仓期限、首笔成交")

    def test_preview_and_program_fills_share_only_the_final_open_authorization(self):
        app, store, out = self.app, self.app.db, self.out
        index = DecisionIndex()
        app.answer(10, **pullback(action="PREVIEW"))
        proposal = app.calls[0]["proposal_id"]
        self.assertEqual(app.calls[1]["proposal_id"], proposal)
        index.refresh(store.db, store.decision_checkpoint(), out)
        self.assertIsNone(index.link(proposal))
        draft, = index.page("PLAN")["rows"]
        self.assertEqual(draft["action"], "PREVIEW")
        self.assertFalse(index.page("WAIT")["rows"])
        self.assertFalse(index.page("trades")["rows"])

        app.answer(20, **pullback())
        app.actor.pulse(T + 1200)
        app.worker.answer("WAIT", plan_state="valid")
        app.actor.pulse(T + 1300)
        app.actor.pulse(T + 1301)
        app.tick(1500, 49201)
        for row in stream(trade(1501, "through", "0.2", "49199")):
            app.actor.add(row)
        app.tick(1800, 50299)
        app.tp(1900)
        app.actor.close(T + 2100)

        state = store.state
        cp = store.decision_checkpoint()
        calls = [(b, e["request_id"]) for b, e in store.decision_log() if "request_id" in e]
        self.assertEqual(len(calls), 3)
        opened = calls[1][1]
        receipt, = [r for r in collect(store, cp, out)["decisions"] if r["action"] == "OPEN"]
        self.assertEqual((receipt["id"], receipt["planId"]), (opened, proposal))
        self.assertIn("实成 0.04 BTC", receipt["detail"])  # Excludes the 0.006 BTC program add.
        positions = Inventory(state, {})
        detail = positions.detail(proposal, state)
        for view in (index, DecisionIndex()):
            view.refresh(store.db, cp, out)
            fills = mapper.position(detail, view, 1)["fills"]
            self.assertEqual([f["action"] for f in fills], ["TP", "ADD", "OPEN"])
            self.assertEqual({f["decisionId"] for f in fills}, {opened[-12:]})
            entry = mapper.decision(view.detail(fills[0]["decisionId"]), positions.rows)
            self.assertEqual(entry["positionId"], proposal)
            self.assertEqual(entry["action"], "OPEN")
            self.assertEqual(entry["trigger"], "补充同一份计划")
            self.assertEqual((entry["method"], entry["basis"], entry["horizonMin"]), ("趋势回撤", "4h", 240))
            self.assertEqual(view.page()["counts"]["PLAN"], 2)
            self.assertEqual(view.page()["counts"]["all"], 3)
            self.assertEqual(view.page()["counts"]["trades"], 1)
            self.assertNotIn("horizonMin", mapper.decisions(view.page(), view)["rows"][1])

        # Retiring the opening request must also retire all links derived from it.
        history_scope.retain_from(store.db, out, cp["recorder"]["session"], *calls[2])
        for view in (index, DecisionIndex()):
            view.refresh(store.db, cp, out)
            self.assertIsNone(view.link(proposal))
            fills = mapper.position(detail, view, 1)["fills"]
            self.assertTrue(all("decisionId" not in f for f in fills))

    def test_active_exit_and_entry_link_to_different_requests_on_the_same_position(self):
        app = self.app
        app.answer(10, **pullback())
        app.actor.pulse(T + 1200)
        app.worker.answer("CLOSE", held=True, qty="0.04", limit_px="49490")
        app.actor.pulse(T + 1300)
        app.actor.pulse(T + 1301)
        app.tick(1600)
        app.actor.close(T + 2100)

        board = self.board
        row, = board.get("positions", now_ms=T + 2100)["rows"]
        self.assertEqual(row["status"], "closed")
        fills = board.get("position", {"id": row["id"]})["fills"]
        self.assertEqual([f["action"] for f in fills], ["CLOSE", "OPEN"])
        for f in fills:
            linked = board.get("decision", {"id": f["decisionId"]})
            self.assertEqual(linked["action"], f["action"])
            self.assertEqual(linked["positionId"], row["id"])
