"""Held proposal.1 authority, frozen evidence and protective hand-off."""
from unittest import TestCase

from fly.decision.context import Texts, freeze
from fly.decision.prompt import render
from fly.decision.protocol import Gate
from fly.decision.wire import decode
from fly.market.core import Market
from fly.market.model import canonical
from tests.market.test_paper import T, book, mark, stream, trade
from tests.test_mandate import admitted, liquid_until, prepared, push
from tests.test_plan_adds import trend
from tests.test_planning import pullback


def reply(ident, **fields):
    return {"finish_reason": "stop", "message": {"content": canonical(dict(id=ident, **fields))}}


def snapshot(state):
    market = Market()
    for event in stream(mark(0, "49499"), book(0, "49498", "49500"), trade(0, "seed", "0.2", "49499")):
        market.step(event)
    return market.snapshot(as_of=state.now)


def capture(store, reason="ENTRY", *, market=None, purpose="HOLD", continuation_end=0):
    s = store.state
    request = dict(purpose=purpose, management=reason, at_ms=s.now, continuation_end=continuation_end,
                   account_version=s.version, config_version=s.config_version,
                   observations=[dict(reason="PLAN_" + reason, at_ms=s.now, detail="原证据测试")])
    return freeze(store, market or snapshot(s), texts=Texts.read(trader="aggressive"),
                  request=request, prior={"action": "OPEN", "why": "过期依据"})


def accept(store, frame, action="WAIT", **fields):
    gate = Gate()
    ticket = gate.issue(frame)
    args = {"why": "原结构未破"}
    if frame.facts["held"]:
        args["plan_state"] = "valid"
    if action == "WAIT":
        args["review"] = "维持现有保护"
    choice = reply(ticket.snapshot_id[:12], action=action, **(args | fields))
    return gate.receive(ticket, choice, state=store.state, market=snapshot(store.state))


class MandateManagementTests(TestCase):
    def held(self, plan=None, *, delta=201):
        store, cmd = admitted(self, plan=plan)
        push(store, "Command", cmd)
        push(store, delta=delta)
        return store

    def test_entry_reports_true_coverage_original_terms_and_only_bound_actions(self):
        store = self.held()
        frame = capture(store)
        item = render(frame)
        text = "\n".join(m["content"] for m in item["messages"])
        for token in ("原证据测试", "PULLBACK", "4h", "1h.low", "反弹成交减弱", "实仓止损覆盖0.04BTC",
                      "止盈/减仓已挂0.04BTC", "48300", "50300", "已成", "原计划", frame.facts["style"]):
            self.assertIn(token, text)
        for token in ("过期依据", "next_min", "watch", "可新增", "原依据及失效条件未记录"):
            self.assertNotIn(token, text)
        self.assertNotIn("ADD", item["actions"])
        self.assertNotIn("ADD", item["range_plan"]["kinds"])
        self.assertNotIn("can_increase", frame.facts["protocol"])
        self.assertNotIn("held_wait_timer", item)
        with self.assertRaisesRegex(ValueError, "NOT_ALLOWED"):
            accept(store, frame, action="ADD", qty="0.001", execution="IOC", limit_px="49500")
        with self.assertRaisesRegex(ValueError, "INCREASE_BLOCKED"):
            accept(store, frame, action="MANAGE", add=[dict(qty="0.001", execution="IOC", limit_px="49500")])
        with self.assertRaisesRegex(ValueError, "INCREASE_BLOCKED"):
            accept(store, frame, action="MANAGE", replace=[
                dict(order_id="o3", execution="GTC", limit_px="49201", rest_ttl_ms=300000)])
        cmd = accept(store, frame, action="CLOSE", execution="MARKET").command
        self.assertEqual(cmd["execution"], "IOC")

    def test_pending_targets_and_unactivated_trend_increments_are_visible(self):
        store = self.held(trend(second=True), delta=100)
        text = render(capture(store))["messages"][-1]["content"]
        for token in ("止盈/减仓已挂0BTC", "在途或暂停0.04BTC", "待执行增量1 TREND", "触发标记50000",
                      "先收紧至49800", "待执行增量2"):
            self.assertIn(token, text)
        push(store, delta=101)
        d = accept(store, capture(store), plan_state="unknown")
        push(store, "Command", d.command)
        text = render(capture(store, "BOUNDARY"))["messages"][-1]["content"]
        self.assertIn("未执行增量已撤权", text)
        self.assertNotIn("待执行增量1", text)

    def test_obsolete_timers_watches_and_cancel_reviews_cannot_request_calls(self):
        store = self.held()
        frame = capture(store)
        d = accept(store, frame, next_min=1, watch=[{"metric": "mark", "operator": ">=", "value": "50300"}])
        self.assertFalse(d.watch)
        self.assertEqual(d.next_min, frame.facts["policy"]["default_minutes"])
        self.assertNotIn("wait_timer", d.notes)
        self.assertFalse(accept(store, frame, next_min=1.5).watch)
        d = accept(store, frame, action="CANCEL", order_id="o3", review_after_cancel=True)
        self.assertFalse(d.review_after_cancel)
        with self.assertRaisesRegex(ValueError, "INVALID_FIELDS"):
            accept(store, frame, continuation={"minutes": 1})

    def test_hourly_question_cannot_authorize_unrelated_actions(self):
        for choice, expected in (("PROTECT_OR_HOLD", "PROTECT"), ("REDUCE_OR_HOLD", "REDUCE")):
            event = dict(choice=choice, ref="4h.low", operator="<=")
            store = self.held(pullback(management_event=event))
            frame = capture(store, "HOURLY")
            self.assertEqual(render(frame)["actions"], ["WAIT", expected])
            self.assertIn(choice, render(frame)["messages"][-1]["content"])
            with self.assertRaisesRegex(ValueError, "NOT_ALLOWED"):
                accept(store, frame, action="MANAGE", stop_mark_px="48400")

    def test_unsubstantiated_review_retires_adds_but_does_not_exit(self):
        store = self.held(pullback(horizon_min=1, repeat_if="新回撤"))
        until = store.state.plan.mandate["horizon_ms"]
        liquid_until(store, until)
        push(store, delta=until - store.state.now)
        frame = capture(store, "HORIZON")
        self.assertEqual(frame.facts["protocol"]["management"]["evidence"], {})
        d = accept(store, frame)
        self.assertEqual(d.notes["continuation_issue"], "FIELDS")
        self.assertEqual(d.command["plan_state"], "unknown")
        push(store, "Command", d.command)
        push(store, delta=31)
        s = store.state
        self.assertTrue(s.account.qty)
        self.assertEqual(s.plan.validity, "unknown")
        self.assertTrue(s.plan.mandate["revoked"])
        self.assertEqual(s.plan.stop, 48300)
        self.assertEqual([o.reduce_only for o in s.live()], [True])

    def test_continuation_binds_complete_post_entry_bar_and_original_invalidation(self):
        store = self.held(pullback(horizon_min=5, repeat_if="下一次独立回撤", structure_tf="5m",
                                   anchor="5m.low", invalidation=dict(ref="5m.low", confirm="MARK"),
                                   adds=[], no_add_reason="无第二档"))
        due = store.state.plan.mandate["horizon_ms"]
        liquid_until(store, due)
        push(store, delta=due - store.state.now)
        market = snapshot(store.state)
        bucket = market["venues"]["hl"]["candles"]["windows"]["5m"]
        bar = dict(open_ms=T, coverage="complete", open="49499", high="49700", low="49480", close="49690")
        bucket["closed"] = bar
        frame = capture(store, "HORIZON", market=market)
        valid = dict(minutes=30, invalidation="5m.low", evidence="5m.close")
        d = accept(store, frame, continuation=valid)
        self.assertEqual(d.command["plan_state"], "valid")
        self.assertEqual(d.notes["continuation"], valid)
        self.assertNotIn("continuation", d.command)
        self.assertIn("49690", render(frame)["messages"][-1]["content"])
        repeated = capture(store, "HORIZON", market=market, continuation_end=T + 300000)
        self.assertEqual(accept(store, repeated, continuation=valid).command["plan_state"], "unknown")
        for bad in (dict(minutes=True), dict(minutes=0), dict(minutes=61), dict(invalidation="1h.low"),
                    dict(evidence="1h.close"), dict(evidence={}), dict(execution="IOC")):
            d = accept(store, frame, continuation=valid | bad)
            self.assertEqual(d.command["plan_state"], "unknown")
            self.assertNotIn("continuation", d.notes)
        for bad in (dict(coverage="partial"), dict(open_ms=T - 300000), dict(open_ms=T + 300000)):
            bucket["closed"] = bar | bad
            frame = capture(store, "HORIZON", market=market)
            self.assertEqual(accept(store, frame, continuation=valid).command["plan_state"], "unknown")

    def test_manual_close_notification_cannot_start_a_round(self):
        store = prepared(self).store
        frame = capture(store, "MANUAL", purpose="CLOSE")
        item = render(frame)
        self.assertEqual(item["actions"], ["WAIT"])
        self.assertNotIn("idle_wait", item)
        self.assertIn("不可重开", item["messages"][-1]["content"])
        d = accept(store, frame, next_min=1, watch=[{}])
        self.assertFalse(d.watch)
        with self.assertRaisesRegex(ValueError, "NOT_ALLOWED"):
            accept(store, frame, action="OPEN")

    def test_proposal_transport_leaves_corrections_to_planning(self):
        item = dict(proposal_id="proposal-123", actions=["OPEN", "WAIT", "PREVIEW"])
        for action in item["actions"]:
            fields = {} if action == "WAIT" else {"ttl_ms": 30000}
            obj = decode(reply(item["proposal_id"], action=action, why="需要试算", **fields), item)
            self.assertEqual(obj["action"], action)
        with self.assertRaisesRegex(ValueError, "WRONG_ID"):
            decode(reply("wrong", action="WAIT"), item)
        with self.assertRaisesRegex(ValueError, "INVALID_TEXT"):
            decode(reply(item["proposal_id"], action="WAIT", why="Bearer credential"), item)
        with self.assertRaisesRegex(ValueError, "INVALID_TEXT"):
            decode(reply(item["proposal_id"], action="WAIT", extra={"api_key": "unsafe"}), item)
        for ttl in (0, None, True, "3"):
            with self.assertRaisesRegex(ValueError, "MISSING_TTL"):
                decode(reply(item["proposal_id"], action="OPEN", ttl_ms=ttl), item)
