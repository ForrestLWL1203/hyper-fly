"""A price path is one idle review, never an order or an independent alert per leg."""

from decimal import Decimal

from fly.decision.wire import decode
from fly.market.reviews import Watch
from fly.models.gateway import _interpret
from fly.review.opportunities import _watch_sample
from fly.review.brief import window
from fly.review.prompt import render
from tests.test_review_prompt import body as review_body
from tests.market.test_paper import T, book, gap, mark, trade
from tests.test_decision_order_plan import V9_PLAN as PLAN
from tests.test_decision_protocol import raw, reply
from tests.test_entry_attention import _EntrySession, legacy_price_reviews
from tests.test_model_adapters import COUNTS

SHORT = dict(metric="price", operator=">=", value="49100", then=["49000"], direction="SHORT", check="flow")


@legacy_price_reviews
class PathTests(_EntrySession):
    strategy = "aggressive"

    def setUp(self):
        super().setUp()
        # These path tests start with an already observed flow window.
        self.actor.market.venues["hl"].flow.add(T - 300000, Decimal("49000"), Decimal("1"), "BUY")

    def quote(self, at, price):
        self.feed(mark(at, str(price)), book(at, str(price - 1), str(price + 1)),
                  trade(at, str(at), "0.01", str(price)))
        self.actor.pulse(T + at + 1)

    def arm(self, *conditions):
        self.quote(0, 49013)
        self.worker.answer("WAIT", review="上冲后跌破49000评估短空", next_min=45, watch=list(conditions))
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        self.assertEqual(self.actor.log["result"]["outcome"], "ACCEPTED")

    def test_idle_horizon_annotations_do_not_change_watches_or_authorize_a_trade(self):
        self.quote(0, 49013)
        item = self.worker.requests[-1]
        self.assertIn("勿填plan_state", item["messages"][-1]["content"])
        notes = dict(review="留意回落", next_min=30, watch=[SHORT], basis_tf="4h", horizon_min=60)
        data = dict(reply(0, "WAIT", **notes)["reply"], id=item["id"])
        legacy = dict(item, idle_wait={k: v for k, v in item["idle_wait"].items() if k != "field_rules"})
        self.assertEqual(_interpret(legacy, raw(data), COUNTS, 1, ()), ("REPLY_FIELDS", None))
        for extra in (dict(qty="0.001"), dict(plan=PLAN), dict(ttl_ms=30000), dict(horizon_min=-1),
                      dict(basis_tf="bad"), dict(direction="LONG")):
            self.assertEqual(_interpret(item, raw(data | extra), COUNTS, 1, ()), ("REPLY_FIELDS", None))
        self.assertEqual(_interpret(item, raw(data), COUNTS, 1, ()), ("CANDIDATE", "WAIT"))
        self.worker.answer("WAIT", **notes)
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        result = self.actor.log["result"]
        self.assertEqual((result["outcome"], result["next_min"]), ("ACCEPTED", 30))
        self.assertNotIn("basis_tf", result["notes"])
        self.assertNotIn("horizon_min", result["notes"])
        self.assertFalse(self.actor.state.orders)
        self.quote(20, 49100)
        self.quote(30, 48979)
        self.assertEqual(len(self.worker.requests), 2)
        self.actor.close(T + 32)
        self.assertTrue(self.db.verify())

    def test_rejection_needs_both_prices_then_ai_can_short_with_protection(self):
        self.arm(SHORT)
        self.quote(20, 48999)  # Wrong order.
        self.quote(30, 49100)
        self.quote(40, 49060)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertFalse(self.actor.state.live())
        self.quote(50, 48979)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertFalse(self.actor.state.orders)
        event, = self.actor.log["wake"]["observations"]
        self.assertEqual((event["operator"], event["threshold"], event["path"], event["direction"]),
                         ("<=", "49000", ["49100", "49000"], "SHORT"))
        body = self.worker.requests[-1]["messages"][-1]["content"]
        for term in ("上冲后跌破49000评估短空", "原候选做空", "49100→49000", "当时48979", "反证"):
            self.assertIn(term, body)
        self.worker.answer("OPEN", direction="SHORT", limit_px="48970", plan=dict(PLAN, stop_mark_px="49300"))
        self.actor.pulse(T + 60)
        self.actor.pulse(T + 161)
        self.assertEqual(self.actor.state.account.qty, Decimal("-0.01"))
        self.assertEqual(self.actor.state.plan.stop, Decimal("49300"))
        self.actor.close(T + 162)
        self.assertTrue(self.db.verify())
        self.assertEqual(window(self.db, preview=True)["opportunities"]["entry_watch_results"], {"OPEN": 1})

    def test_review_links_actual_hit_to_prior_test_not_the_new_watch(self):
        self.arm(SHORT)
        self.quote(30, 49100)
        self.quote(40, 48979)
        frame = self.worker.requests[-1]
        message = frame["messages"][-1]["content"]
        self.assertIn("指定指标实值", message)
        baseline = next(s for s in message.splitlines() if s.startswith("上轮空仓快照"))
        self.assertIn("HL买卖49012/49014", baseline)
        flow = next(s for s in message.splitlines() if s.startswith("触价核对 "))
        other = dict(direction="LONG", metric="price", operator="<=", value="48600", check="depth")
        self.worker.answer("WAIT", why="无法核验主动卖出", review="另看支撑买盘", watch=[other], next_min=30)
        self.actor.pulse(T + 50)
        self.actor.pulse(T + 51)
        self.actor.close(T + 60)
        self.assertTrue(self.db.verify())
        # The original request predates this window, but the recheck saw its handoff.
        data = review_body(render(window(self.db, preview=True, start_ms=T + 20)))
        self.assertEqual(data["opportunities"]["entry_watch_wakes"], 1)
        self.assertEqual(data["opportunities"]["entry_watch_results"], {"WAIT": 1})
        self.assertEqual(data["opportunities"]["watch_checks"], {"depth": 1})
        case, = data["entry_cases"]
        self.assertEqual(case["prior_review"], "上冲后跌破49000评估短空")
        self.assertEqual(case["prior_market"], baseline)
        self.assertNotIn(baseline, case["market"])
        self.assertIn("49100→49000 原候选做空 待核对主动成交", case["triggered_by"][0])
        self.assertIn(flow, case["market"])
        self.assertEqual(case["why"], "无法核验主动卖出")
        self.assertEqual(case["watch_sample"], ["hl.price<=48600 LONG depth"])
        self.assertFalse(self.actor.state.orders)

    def test_rejected_hit_is_not_a_decision_to_wait(self):
        self.arm(SHORT)
        self.quote(30, 49100)
        self.quote(40, 48979)
        self.worker.answer("OPEN", direction="SHORT", limit_px="48970", plan=dict(PLAN, stop_mark_px="48000"))
        self.actor.pulse(T + 50)
        self.actor.pulse(T + 51)
        self.actor.close(T + 60)
        data = window(self.db, preview=True)
        self.assertEqual(data["opportunities"]["entry_watch_results"], {"REJECTED": 1})
        self.assertEqual(data["opportunities"]["wait_entry_allowed"], 1)
        self.assertNotIn("triggered_by", data["entry_cases"][0])

    def test_only_the_hit_check_requests_flow_evidence(self):
        self.arm(dict(SHORT, check="depth"),
                 dict(metric="price", operator="<=", value="48500", direction="LONG", check="flow"))
        self.quote(20, 49100)
        self.quote(30, 48979)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.log["wake"]["observations"][0]["check"], "depth")
        self.assertNotIn("触价核对", self.worker.requests[-1]["messages"][-1]["content"])
        self.actor.close(T + 32)
        self.assertTrue(self.db.verify())

    def test_checkpoint_partial_path_and_multiple_candidates(self):
        long = dict(SHORT, direction="LONG", then=["49060", "49100"])
        self.arm(long, SHORT)
        self.quote(30, 49100)
        self.quote(40, 49060)
        watch = self.actor.watch.to_dict()
        self.assertEqual(watch["steps"], {"w1": 2, "w2": 1})
        self.actor.watch = Watch.from_dict(watch)
        self.assertEqual(self.actor.watch.to_dict(), watch)
        with self.assertRaises(ValueError):
            Watch.from_dict(dict(watch, steps={"w1": 3}))
        self.assertEqual(len(self.worker.requests), 1)
        self.quote(50, 49102)
        self.assertEqual(len(self.worker.requests), 2)
        event, = self.actor.log["wake"]["observations"]
        self.assertEqual(event["path"], ["49100", "49060", "49100"])
        self.assertEqual(event["direction"], "LONG")
        self.assertEqual(_watch_sample([long]), ["hl.price>=49100→49060→49100 LONG flow"])
        self.assertFalse(self.actor.state.orders)
        self.actor.close(T + 52)
        self.assertTrue(self.db.verify())

    def test_no_confirmation_across_trade_gap(self):
        self.arm(SHORT)
        self.quote(30, 49100)
        self.feed(gap(40, "trade"), gap(45, "trade", False))
        self.quote(50, 48999)
        self.assertFalse(self.actor.watch.steps)
        self.assertEqual(len(self.worker.requests), 1)
        self.actor.close(T + 52)
        self.assertTrue(self.db.verify())

    def test_optional_confirmation_is_bounded_and_never_flattened(self):
        self.quote(0, 49013)
        item, = self.worker.requests
        def read(w, **overrides):
            data = reply(0, id=item["id"], watch=[w])["reply"]
            return decode(raw(data), dict(item, **overrides))["watch"]
        for path in ([], ["49100"], ["49101"], ["49060", "49020"], ["49060", "49100", "49000"],
                     ["0"], [49060], "49060"):
            with self.subTest(path=path):
                self.assertEqual(read(dict(SHORT, then=path)), [])
        self.assertEqual(read(dict(SHORT, direction="SELL")), [])
        with self.assertRaisesRegex(ValueError, "INVALID_WATCH"):
            read(SHORT, idle_wait=None)
        self.assertEqual(read(dict(metric="spread_bps", operator=">=", value="1")), [])
        self.assertEqual(read(dict(metric="price", operator=">=", value="49999", venue="binance")), [])
        self.actor.close(T + 2)

    def test_bad_optional_watch_preserves_wait_timer_and_other_full_candidates(self):
        self.quote(0, 48900)
        item, = self.worker.requests
        mixed = [dict(SHORT, then=["49200"]), dict(SHORT, value=49100),
                 dict(SHORT, then=[{"operator": "<=", "value": "49000"}]),
                 dict(SHORT, metric=[]), dict(SHORT, mystery="not-persisted"), None, SHORT]
        data = reply(0, id=item["id"], next_min=45, watch=mixed)["reply"]
        self.assertEqual(_interpret(item, raw(data), COUNTS, 10, ()), ("CANDIDATE", "WAIT"))
        self.worker.answer("WAIT", next_min=45, watch=mixed)
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        r = self.actor.log["result"]
        self.assertEqual((r["outcome"], r["watch"]), ("ACCEPTED", [dict(SHORT, id="w7")]))
        self.assertEqual(r["notes"]["watch_skipped"],
                         {"price": 2, "path": 1, "format": 1, "source": 1, "extra": 1})
        self.assertEqual(r["notes"]["review"], "下一次复核")
        self.actor.recorder.restore(self.actor.recorder.to_dict())
        self.assertNotIn("not-persisted", str(self.actor.log))
        self.assertIsNone(self.actor.alarm)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 10 + 45 * 60000)
        self.quote(30, 49100)
        self.assertEqual(len(self.worker.requests), 1)
        self.quote(40, 49000)
        self.assertEqual(len(self.worker.requests), 2)
        current = self.worker.requests[-1]["messages"][-1]["content"]
        self.assertIn("程序未登记提醒的原因", current)
        self.assertIn("提醒含多余字段", current)
        self.assertNotIn("not-persisted", current)
        self.assertFalse(self.actor.state.orders)
        self.actor.close(T + 42)
        self.assertTrue(self.db.verify())

    def test_invalid_watch_envelope_only_degrades_for_flat_wait(self):
        self.quote(0, 48900)
        item, = self.worker.requests
        for watch in (None, {}, "price", SHORT, [SHORT] * 65):
            data = reply(0, id=item["id"], watch=watch)["reply"]
            result = decode(raw(data), item)
            self.assertEqual((result["watch"], result["watch_skipped"]), ([], {"format": 1}))
            trade_data = reply(0, "OPEN", id=item["id"], plan=PLAN, watch=watch)["reply"]
            with self.assertRaisesRegex(ValueError, "INVALID_WATCH"):
                decode(raw(trade_data), item)
            with self.assertRaisesRegex(ValueError, "INVALID_WATCH"):
                decode(raw(data), dict(item, idle_wait=dict(item["idle_wait"], price_path=1)))
            with self.assertRaisesRegex(ValueError, "WRONG_ID"):
                decode(raw(dict(data, id="wrong")), item)
        self.actor.close(T + 2)

    def test_watch_diagnostics_distinguish_invalid_fields_without_echoing_values(self):
        self.quote(0, 48900)
        item, = self.worker.requests
        for issue, bad in (
            ("source", dict(SHORT, venue="other")),
            ("operator", dict(SHORT, operator="≥")),
            ("missing", {k: v for k, v in SHORT.items() if k != "metric"}),
            ("extra", dict(SHORT, review="not-persisted")),
            ("extra", dict(SHORT, id="not-persisted")),
        ):
            with self.subTest(issue=issue):
                result = decode(raw(reply(0, id=item["id"], watch=[bad])["reply"]), item)
                self.assertEqual(result["watch_skipped"], {issue: 1})
                self.assertEqual(result["watch"], [])
                self.assertNotIn("not-persisted", str(result))
        self.actor.close(T + 2)

    def test_unqualified_2332_touch_cannot_ask_the_model_for_the_missing_second_leg(self):
        self.quote(0, 48900)
        body = self.worker.requests[0]["messages"][-1]["content"]
        for term in ("OPEN单笔IOC", "trigger.ttl_ms", "勿拆项", "必填的direction", "和check("):
            self.assertIn(term, body)
        self.assertNotIn('"check":"flow"', body)
        self.worker.answer("WAIT", next_min=30, review="回踩收回再做多，冲高受阻再做空", watch=[
            dict(direction="LONG", metric="price", operator="<=", value="48750"),
            dict(direction="SHORT", metric="price", operator=">=", value="49180"),
        ])
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        r = self.actor.log["result"]
        self.assertEqual((r["outcome"], r["watch"], r["notes"]["watch_skipped"]),
                         ("ACCEPTED", [], {"incomplete": 2}))
        self.quote(142000, 48750)
        self.quote(143000, 49180)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertFalse(self.actor.state.orders)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 10 + 30 * 60000)
        self.actor.recorder.restore(self.actor.recorder.to_dict())
        self.actor.close(T + 143002)
        self.assertTrue(self.db.verify())

    def test_opposing_prices_for_one_question_do_not_become_independent_wakes(self):
        down = dict(direction="LONG", metric="price", operator="<=", value="48650", check="flow")
        up = dict(down, operator=">=", value="48900")
        self.arm(down, up, SHORT)
        result = self.actor.log["result"]
        self.assertEqual(result["notes"]["watch_skipped"], {"split": 2})
        self.assertEqual(result["watch"], [dict(SHORT, id="w3")])
        self.assertEqual(result["watch"], self.actor.watch.conditions)
        self.quote(30, 48650)
        self.quote(40, 48900)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertFalse(self.actor.state.orders)
        self.actor.close(T + 42)
        self.assertTrue(self.db.verify())

    def test_review_can_authorize_same_side_entry_direct_rally_cannot_substitute_for_dip(self):
        self.quote(0, 48900)
        self.worker.answer("WAIT", next_min=30, review="回踩看成交", watch=[
            dict(direction="LONG", metric="price", operator="<=", value="48750", check="flow")
        ])
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        self.quote(20, 48750)
        self.assertEqual(self.worker.requests[-1]["idle_wait"]["reviewed"], ["LONG"])
        self.worker.answer(
            "OPEN", direction="LONG", next_min=15, limit_px="48905", plan=dict(PLAN, stop_mark_px="48500"),
            trigger=dict(operator="<=", value="48650", then=["48900"], ttl_ms=900000),
        )
        self.actor.pulse(T + 30)
        self.actor.pulse(T + 31)
        order, = self.actor.state.live()
        self.assertTrue(order.awaiting_trigger)
        self.quote(50, 48900)
        self.quote(60, 49104)
        self.assertEqual(self.actor.state.orders[order.order_id].trigger_step, 0)
        self.quote(80, 48650)
        self.quote(90, 48890)
        self.quote(110, 48900)
        self.quote(130, 48901)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertFalse(self.actor.state.fills)
        self.actor.pulse(T + 211)
        self.assertEqual(len(self.actor.state.fills), 1)
        self.assertEqual(self.actor.state.account.qty, Decimal("0.01"))
        self.assertEqual(self.actor.state.plan.stop, Decimal("48500"))
        self.assertEqual(len(self.worker.requests), 3)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["ENTRY_RESULT"])
        self.actor.close(T + 212)
        self.assertTrue(self.db.verify())

    def test_review_one_completed_pullback_only_then_allow_open_or_retire_the_side(self):
        self.quote(0, 48900)
        self.assertNotIn("触价核对", self.worker.requests[0]["messages"][-1]["content"])
        down = dict(direction="LONG", metric="price", operator="<=", value="48750",
                    then=["48900"], check="flow")
        self.worker.answer("WAIT", next_min=30, review="收回48900且主动买入恢复才做多", watch=[down])
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        for at, px in ((30, 48750), (40, 48875), (50, 48720)):
            self.quote(at, px)
        self.assertEqual(len(self.worker.requests), 1)
        self.quote(60, 48900)
        self.assertEqual(len(self.worker.requests), 2)
        request = self.worker.requests[-1]
        self.assertEqual(request["idle_wait"]["reviewed"], ["LONG"])
        self.assertIn("OPEN", request["actions"])
        body = request["messages"][-1]["content"]
        start, end = request["market_span"]
        self.assertTrue(any(line.startswith("触价核对 15m主动成交未知 5m成交")
                            for line in body.splitlines()[start:end]))
        self.assertIn("挂单深度不能证明主动成交", request["messages"][0]["content"])
        for term in ("收回48900且主动买入恢复才做多", "48750→48900", "待核对主动成交", "新反证"):
            self.assertIn(term, body)
        self.worker.answer("WAIT", next_min=30, review="主动卖出持续，原候选放弃", watch=[
            dict(down, value="48650", check="depth", metric="mark"), SHORT,
        ])
        self.actor.pulse(T + 70)
        self.actor.pulse(T + 71)
        result = self.actor.log["result"]
        self.assertEqual(result["notes"]["watch_skipped"], {"reviewed": 1})
        self.assertEqual(result["watch"], [dict(SHORT, id="w2")])
        self.quote(15 * 60000 + 100, 48650)
        self.quote(15 * 60000 + 200, 48900)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertFalse(self.actor.state.orders)
        due = 70 + 30 * 60000
        self.quote(due, 48900)
        self.assertEqual(len(self.worker.requests), 3)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["SCHEDULED"])
        self.assertNotIn("reviewed", self.worker.requests[-1]["idle_wait"])
        self.actor.close(T + due + 2)
        self.assertTrue(self.db.verify())

    def test_frozen_v1_reminders_remain_compatible_and_check_is_never_a_command(self):
        self.quote(0, 48900)
        item, = self.worker.requests
        legacy = dict(item, idle_wait=dict(item["idle_wait"], price_path=1))
        level = dict(metric="price", operator=">=", value="49180", direction="SHORT")
        def read(frame, w, **extra):
            return decode(raw(reply(0, id=item["id"], watch=[w], **extra)["reply"]), frame)
        self.assertEqual(read(legacy, level)["watch"], [dict(level, id="w1")])
        with self.assertRaisesRegex(ValueError, "INVALID_WATCH"):
            read(legacy, SHORT)
        for value in (None, 1, {}, [], "unknown", "price"):
            self.assertEqual(read(item, dict(level, check=value))["watch"], [])
        with self.assertRaisesRegex(ValueError, "INVALID_FIELDS"):
            read(item, SHORT, watch_skipped={"incomplete": 5})
        self.actor.close(T + 2)
