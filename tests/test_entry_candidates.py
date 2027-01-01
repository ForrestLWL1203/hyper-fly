"""Synthetic paper sessions. A review is never permission to place an order."""

from decimal import Decimal
import json
from unittest import TestCase

from fly.dashboard.decisions import _review_reason
from fly.decision.wire import decode
from fly.market.reviews import Watch
from fly.model import validate_entry_trigger
from fly.review.brief import window
from fly.review.prompt import render
from tests.market.test_paper import T, book, gap, mark, trade
from tests.test_conditional_session import tick
from tests.test_decision_order_plan import PLAN, V9_PLAN
from tests.test_decision_protocol import raw, reply
from tests.test_entry_attention import _EntrySession, legacy_price_reviews
from tests.test_idle_wake import level


SHORT = dict(level("50454", operator="<=", direction="SHORT"),
             setup=dict(limit_px="50450", target_px="50000", stop_mark_px="50800",
                        confirm="买盘深度不足原先一半", invalid_if="收复50800"))
LONG = dict(level("50500", operator="<="), then=["50600"],
            setup=dict(limit_px="50610", target_px="51000", stop_mark_px="50300",
                       confirm="买盘深度高于卖盘", invalid_if="下破50300"))


class EntryCandidateTests(_EntrySession):
    strategy = "aggressive"

    def advance(self, at, *rows):
        self.feed(*rows)
        self.actor.pulse(T + at)

    def answer(self, at, action="WAIT", **kwargs):
        self.worker.answer(action, **kwargs)
        self.advance(at)
        self.advance(at + 1)
        return self.actor.log["result"]

    def finish(self, at):
        self.actor.close(T + at)
        self.assertTrue(self.db.verify())

    def test_trade_only_after_complete_same_direction_flow_and_fresh_depth(self):
        self.advance(1, *tick(0, 50582))
        self.assertIn("min_flow_pct", self.worker.requests[0]["messages"][-1]["content"])
        result = self.answer(10, "OPEN", direction="SHORT", next_min=15, limit_px="50440",
                             plan=dict(PLAN, stop_mark_px="50800"),
                             trigger=dict(operator="<=", value="50454", ttl_ms=900000, min_flow_pct=55))
        self.assertEqual(result["outcome"], "APPROVED", result)
        # First touch during warm-up cannot execute. The first full window
        # contains 99 buy prints, so the second touch cannot execute either.
        self.advance(31, *tick(30, 50454))
        for at in range(3000, 300000, 3000):
            rows = tick(at, 50582)
            rows[-1][-1]["side"] = "BUY"
            self.advance(at + 1, *rows)
        self.advance(300001, *tick(300000, 50454))
        self.assertTrue(self.actor.state.live()[0].awaiting_trigger)
        # Sufficient selling above the threshold cannot release the price leg.
        self.advance(300011, trade(300010, "large", "1.62", "50460"))
        self.assertTrue(self.actor.state.live()[0].awaiting_trigger)
        self.advance(300021, trade(300020, "down", "0.01", "50454"))
        self.assertFalse(self.actor.state.live()[0].awaiting_trigger)
        self.assertEqual(len(self.worker.requests), 1)
        self.advance(300201, book(300160, "50450", "50451"))
        self.assertEqual(self.actor.state.account.qty, Decimal("-0.01"))
        self.assertEqual(self.actor.state.plan.stop, Decimal("50800"))
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["ENTRY_RESULT"])
        self.finish(300202)
        stats = window(self.db, preview=True)["stats"]["activity"]
        self.assertEqual((stats["open_approved"], stats["open_filled"], stats["opened"]), (1, 1, 1))

    def test_buy_threshold_is_inclusive_and_never_rounded_up(self):
        self.advance(1, *tick(0, 48000))
        result = self.answer(10, "OPEN", next_min=15, limit_px="48110", plan=PLAN,
                             trigger=dict(operator=">=", value="48100", ttl_ms=900000, min_flow_pct=55))
        self.assertEqual(result["outcome"], "APPROVED")
        for at in range(3000, 300000, 3000):
            self.advance(at + 1, *tick(at, 48000))
        rows = tick(300000, 48100)
        rows[-1][-1].update(side="BUY", qty="1.20999")
        self.advance(300001, *rows)
        self.assertTrue(self.actor.state.live()[0].awaiting_trigger)
        exact = trade(300010, "exact", "0.00001", "48100")
        exact[-1]["side"] = "BUY"
        self.advance(300011, exact)
        self.assertFalse(self.actor.state.live()[0].awaiting_trigger)
        self.advance(300201, book(300140, "48100", "48101"))
        self.assertEqual(self.actor.state.account.qty, Decimal("0.01"))
        self.finish(300202)

    @legacy_price_reviews
    def test_watch_carries_independent_path_and_keeps_original_economics(self):
        self.advance(1, *tick(0, 50582))
        result = self.answer(10, next_min=30, watch=[SHORT, LONG])
        self.assertEqual(result["outcome"], "ACCEPTED")
        estimate = result["notes"]["setup_estimates"]["w1"]
        self.assertEqual(Decimal(estimate["net"]), Decimal("404.7975"))
        self.assertEqual(Decimal(estimate["loss"]), Decimal("446.38536"))
        root = self.actor.watch.links["w2"]["root"]
        self.advance(51, *tick(50, 50451))
        body = self.worker.requests[-1]["messages"][-1]["content"]
        for term in ("50450", "50000", "50800", "404.80/446.39", "买盘深度不足原先一半", "change"):
            self.assertIn(term, body)
        self.assertNotIn("买盘深度高于卖盘", body)
        result = self.answer(60, change="现买盘持平，未降至一半", next_min=30)
        self.assertEqual(result["outcome"], "ACCEPTED", result)
        watch = Watch.from_dict(self.db.decision_checkpoint()["watch"])
        remaining, = watch.conditions
        self.assertEqual(remaining["setup"], LONG["setup"])
        self.assertEqual(watch.steps[remaining["id"]], 1)
        self.assertEqual(watch.links[remaining["id"]]["root"], root)
        self.assertFalse(self.actor.state.orders)
        self.finish(100)
        report = window(self.db, preview=True)
        view = json.loads(render(report)["messages"][-1]["content"])
        case = view["entry_cases"][0]
        self.assertIn("买盘深度不足原先一半", case["original_setup"][0])
        self.assertEqual(case["change"], "现买盘持平，未降至一半")
        self.assertEqual(view["stats"]["activity"]["fills"], 0)
        chains = report["candidate_history"]
        self.assertEqual([e["status"] for e in chains[root]], ["NEW", "CARRY"])
        finished, = [chain for key, chain in chains.items() if key != root]
        self.assertEqual(finished[0]["terms"]["setup"], SHORT["setup"])
        self.assertEqual(finished[-1]["why"], case["change"])
        self.assertEqual(finished[-1]["status"], "REVIEWED")
        self.assertNotIn("candidate_history", view)

    @legacy_price_reviews
    def test_review_with_no_new_evidence_cannot_veto_by_cliche(self):
        self.advance(1, *tick(0, 50582))
        self.answer(10, next_min=30, watch=[SHORT])
        self.advance(51, *tick(50, 50451))
        item = self.worker.requests[-1]
        for change in (None, " ", "盈亏空间不足。"):
            data = reply(0, id=item["id"], next_min=30)["reply"]
            if change is not None:
                data["change"] = change
            with self.assertRaisesRegex(ValueError, "INVALID_FIELDS"):
                decode(raw(data), item)
        self.assertFalse(self.actor.state.orders)
        result = self.answer(60, "OPEN", direction="SHORT", plan=dict(V9_PLAN, stop_mark_px="50800"),
                             limit_px="50450", next_min=15)
        self.assertEqual(result["outcome"], "APPROVED")
        self.assertEqual(result["notes"]["candidates"][0]["status"], "OPEN")
        self.finish(62)

    @legacy_price_reviews
    def test_retry_does_not_lose_the_failed_reviews_terms_or_create_a_new_hit(self):
        self.advance(1, *tick(0, 50582))
        self.answer(10, next_min=30, watch=[SHORT, LONG])
        self.advance(51, *tick(50, 50451))
        self.worker.answer(error="REPLY_ID_MISMATCH")
        self.advance(60)
        self.advance(61)
        self.advance(1061, *tick(900, 50510))
        again = self.worker.requests[-1]
        self.assertEqual(self.actor.log["wake"]["reasons"], ["RETRY"])
        self.assertEqual(again["idle_wait"]["reviewed"], ["SHORT"])
        self.assertIn("旧触价不代表当前达标", again["messages"][-1]["content"])
        self.assertIn("买盘深度不足原先一半", again["messages"][-1]["content"])
        self.answer(1070, next_min=30, change="已反弹至50510，卖出条件未持续")
        self.assertEqual([c["direction"] for c in self.actor.watch.conditions], ["LONG"])
        self.assertFalse(self.actor.state.orders)
        self.finish(1072)

    @legacy_price_reviews
    def test_pending_flow_touch_survives_other_side_depth_wake(self):
        self.advance(1, *tick(0, 50582))
        waiting = dict(LONG, check="flow", then=["50540"])
        self.answer(10, next_min=30, watch=[waiting, dict(SHORT, value="50540", operator=">=",
                                                         metric="mark")])
        # Start level already true for the short reminder: leave and re-enter.
        self.advance(21, *tick(20, 50499))
        self.advance(31, *tick(30, 50540))
        wake = self.actor.log["wake"]
        self.assertEqual(wake["pending_watch"], ["w1"])
        self.assertEqual([h["direction"] for h in wake["observations"]], ["SHORT"])
        self.answer(40, change="买盘持平，未降至一半", next_min=30)
        queued = self.db.decision_checkpoint()["scheduler"]["conditions"]
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0][1]["direction"], "LONG")
        self.assertEqual(queued[0][1]["path"], ["50500", "50540"])
        self.finish(42)

    def test_gapped_round_is_visible_but_not_performance_evidence(self):
        self.advance(1, *tick(0, 48000))
        self.answer(10, "OPEN", plan=PLAN, next_min=15)
        self.advance(111)
        self.assertTrue(self.actor.state.account.qty)
        self.advance(151, gap(130, "trade"), gap(140, "trade", False), *tick(150, 48000))
        self.advance(211, *tick(200, 47450))
        self.advance(401, *tick(320, 47440))
        self.finish(450)
        report = window(self.db, preview=True)
        activity = report["stats"]["activity"]
        self.assertEqual((activity["fills"], activity["filled_orders"]), (2, 2))
        self.assertEqual((activity["opened"], activity["ledger_closed"], activity["excluded_closed"]), (1, 1, 1))
        self.assertEqual(Decimal(activity["volume_btc"]), Decimal("0.02"))
        data = json.loads(render(report)["messages"][-1]["content"])
        self.assertEqual(data["stats"]["closed"], 0)
        self.assertEqual(data["stats"]["gap_examples"][0]["exit_reason"], "STOP")
        self.assertIsNone(data["stats"]["net_closed_usd"])
        self.assertIn("账本已平1回合", data["activity_summary"])
        self.assertIn("可核实已平0回合", data["activity_summary"])

    def test_gap_ends_flow_order_before_any_later_price_can_reuse_it(self):
        self.advance(1, *tick(0, 50582))
        self.answer(10, "OPEN", direction="SHORT", next_min=15, limit_px="50440",
                    plan=dict(PLAN, stop_mark_px="50800"),
                    trigger=dict(operator="<=", value="50454", ttl_ms=900000, min_flow_pct=55))
        self.assertTrue(self.actor.state.live())
        self.advance(201, gap(20, "trade"), gap(30, "trade", False), *tick(40, 50450),
                     book(160, "50450", "50451"))
        self.assertFalse(self.actor.state.live())
        self.assertFalse(self.actor.state.fills)
        self.finish(202)

    @legacy_price_reviews
    def test_explicit_retirement_on_opposite_hit(self):
        self.advance(1, *tick(0, 50582))
        self.answer(10, next_min=30, watch=[SHORT, LONG])
        self.advance(51, *tick(50, 50451))
        result = self.answer(60, change="买盘持平，反向结构亦已破坏", cancel_other=True, next_min=30)
        self.assertFalse(self.actor.watch.conditions)
        self.assertEqual({e["status"] for e in result["notes"]["candidates"]}, {"END", "REVIEWED"})
        self.finish(62)

    @legacy_price_reviews
    def test_invalid_authority_and_setup_cannot_turn_into_price_only_order(self):
        self.advance(1, *tick(0, 50582))
        item = self.worker.requests[0]
        for pct in (True, 0, 101, "55", 55.1, None):
            with self.assertRaises(ValueError):
                validate_entry_trigger(dict(operator="<=", value="50454", ttl_ms=60000, min_flow_pct=pct))
        bad = dict(SHORT, setup=dict(SHORT["setup"], target_px="50451"))
        data = raw(reply(0, id=item["id"], next_min=30, watch=[bad, LONG])["reply"])
        self.assertEqual(decode(data, item)["watch"], [dict(LONG, id="w2")])
        self.assertFalse(decode(data, dict(item, idle_wait=dict(item["idle_wait"], setup_rules=0)))["watch"])
        self.finish(2)


class RevisionTests(TestCase):
    def test_legacy_summary_cannot_deny_recorded_close_or_hide_inactivity(self):
        old = json.dumps([None, 1, 1, 27, 5, None])
        message = _review_reason(old, "本窗无可比平仓或成交回合，样本不足。")
        self.assertIn("账本已平1回合", message)
        self.assertIn("触价后仍等待5次", message)
        self.assertNotIn("无可比", message)
        self.assertIn("第二单无成交", _review_reason(old, "第二单无成交。"))
        new = json.dumps(["可开仓时等待3次，未提交开仓指令。", 0, 0, 3, 1, 0])
        self.assertEqual(_review_reason(new, "样本不足。"), "可开仓时等待3次，未提交开仓指令。")

    def test_unchanged_path_survives_reordering_but_repricing_restarts_it(self):
        watch = Watch()
        watch.renew([dict(LONG, id="w1")], 1, T, {})
        root = watch.links["w1"]["root"]
        watch.steps["w1"] = 1
        wake = dict(at_ms=T + 1, reasons=["SCHEDULED"], observations=[])
        watch.begin_review(wake, 2)
        self.assertEqual(wake["watch_progress"]["w1"]["step"], 1)
        watch.renew([dict(SHORT, id="w1"), dict(LONG, id="w2", value="50500.0")], 3, T + 2, {})
        self.assertEqual(watch.steps, {"w2": 1})
        self.assertEqual(watch.links["w2"], dict(root=root, rev=1))
        watch.begin_review(dict(wake, at_ms=T + 3), 4)
        watch.renew([dict(LONG, id="w1", then=["50610"])], 5, T + 4, {})
        self.assertFalse(watch.steps)
        self.assertEqual(watch.links["w1"], dict(root=root, rev=2))
