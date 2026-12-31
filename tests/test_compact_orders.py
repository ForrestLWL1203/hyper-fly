"""Snapshot-local references must reconstruct the exact visible book of orders."""

from dataclasses import replace
from decimal import Decimal as D
import re
from unittest import TestCase

from fly.decision.context import Frozen
from fly.decision.ledger import order_refs, project
from fly.decision.prompt import render
from fly.market.model import canonical
from fly.model import ORDER_WORKSPACE
from fly.review.brief import _trace
from fly.store import _pack, _unpack
from tests import test_decision_order_plan as plans
from tests.test_ai_exit import request
from tests.test_controls import send
from tests.test_decision_protocol import reply
from tests.test_managed_protection import book, enter, flat


def targets(n, start=101000, step=10):
    return [dict(qty="0.001", limit_px=str(start + i * step), rest_ttl_ms=5000) for i in range(n)]


def sell_or_buy(n, *, short=False):
    s, _ = enter(flat(short), short, qty="0.03")
    rows = targets(n, 99000, -10) if short else targets(n)
    return request(s, "MANAGE", plan_id=s.plan.plan_id, reduce=[dict(x, execution="GTC") for x in rows])


def attached():
    plan = dict(risk_usd="100", stop_mark_px="99000", allow_adverse_add=True,
                max_added_qty="0.05", take_profits=targets(9))
    s, _ = request(flat(), "OPEN", qty="0.03", direction="LONG", plan=plan,
                   execution="GTC", limit_px="99900", rest_ttl_ms=10000)
    return s


def sweep(s, px, qty, side):
    return send(s, "Trade", dict(coin="BTC", tid="test", px=px, qty=qty,
                                 aggressor=side, block_time=s.now + 1))


class CompactOrderTests(TestCase):
    def test_exact_command_cannot_bypass_engine_preflight_or_cancel_existing_orders(self):
        s, _ = enter(flat(), qty="0.03")
        levels = [dict(row, execution="GTC", qty="0.0001") for row in targets(ORDER_WORKSPACE + 1)]
        s, _ = request(s, "MANAGE", plan_id=s.plan.plan_id, position_policy=4, reduce=levels[:1])
        old, = s.live()
        for change in (dict(reduce=levels[1:]), dict(cancel=[old.order_id], reduce=levels)):
            s, rows = request(s, "MANAGE", plan_id=s.plan.plan_id, stop_mark_px="99500", **change)
            self.assertEqual(rows[-1]["reason"], "ORDER_CAPACITY")
            self.assertEqual(s.plan.stop, 99000)
            self.assertIsNone(s.plan.adjustment)
            self.assertEqual(s.live(), [old])

    def test_pending_targets_report_arrival_and_deadline_without_claiming_acceptance(self):
        plan = dict(risk_usd="100", stop_mark_px="99000", allow_adverse_add=True,
                    max_added_qty="0.05", take_profits=targets(17))
        s, _ = request(flat(order_latency_ms=100), "OPEN", qty="0.03", direction="LONG",
                       plan=plan, execution="IOC", limit_px="100000", position_policy=4, complete_entry=True)
        s, rows = send(s, "Clock", {}, 100)
        view = project(s, rows, compact=True)
        self.assertEqual(view["order_groups"], {"g2": [f"o{i}" for i in range(2, 19)]})
        self.assertIn("17档各余0.001@101000至101160步10 在途100ms 截止余5000ms 挂4900ms", view["lines"][1])
        self.assertEqual(project(_unpack(_pack(s)), rows, compact=True), view)
        old = replace(s, plan=replace(s.plan, position_policy=3))
        self.assertNotIn("order_groups", project(old, rows, compact=True))
        s.live()[0].valid_until_ms -= 1
        s.timers["ARRIVE/" + s.live()[-1].order_id] = (s.now + 110, 4, s.live()[-1].order_id, "ARRIVE")
        view = project(s, rows, compact=True)
        self.assertEqual(view["order_groups"], {"g3": [f"o{i}" for i in range(3, 18)]})
        self.assertIn("截止余4999ms", view["lines"][1])
        self.assertIn("在途110ms", view["lines"][3])

    def test_regular_both_sides_roundtrip_and_checkpoint(self):
        for short in (False, True):
            with self.subTest(short=short):
                s, rows = sell_or_buy(17, short=short)
                before = _pack(s)
                verbose, view = project(s, rows), project(s, rows, compact=True)
                self.assertNotIn("order_groups", verbose)
                self.assertEqual(view["actions"], verbose["actions"])
                self.assertEqual(view["changes"], verbose["changes"])
                self.assertEqual(view["lines"][0], verbose["lines"][0])
                self.assertEqual(view["lines"][2:], verbose["lines"][18:])
                self.assertEqual(view["order_line_count"], 1)
                members = [f"o{i}" for i in range(2, 19)]
                self.assertEqual(view["order_groups"], {"g2": members})
                line = view["lines"][1]
                self.assertIn("g2(o2–o18含首尾) 减仓 GTC" + ("买" if short else "卖"), line)
                match = re.search(r"17档各余([.0-9]+)@(\d+)至(\d+)步(-?\d+) 挂单余(\d+)ms 到期撤余", line)
                qty, start, end, step, ttl = map(D, match.groups())
                self.assertEqual(start + 16 * step, end)
                refs = order_refs(s)
                self.assertEqual(
                    [(member, start + i * step, qty, ttl) for i, member in enumerate(members)],
                    [(refs[o.order_id], o.limit_px, o.remaining, o.accepted_ms + o.ttl - s.now)
                     for o in s.live()],
                )
                self.assertEqual(_pack(s), before)
                self.assertEqual(project(_unpack(before), rows, compact=True), view)

    def test_partial_and_canceling_levels_break_group_even_after_cancel_ack(self):
        s, _ = sell_or_buy(9)
        s, rows = sweep(book(s, 99999, 101500), "101001", "0.0003", "BUY")
        view = project(s, rows, compact=True)
        self.assertIn("o2 减仓 GTC卖余0.0007@101000 已成0.0003", view["lines"][1])
        self.assertEqual(view["changes"], project(s, rows)["changes"])
        s, _ = request(s, "CANCEL", order_id=s.live()[4].order_id)
        groups = {"g3": ["o3", "o4", "o5"], "g7": ["o7", "o8", "o9", "o10"]}
        view = project(s, [], compact=True)
        self.assertEqual(view["order_groups"], groups)
        self.assertEqual(view["order_line_count"], 4)
        self.assertIn("o6 减仓 GTC卖余0.001@101040 撤单在途", view["lines"][3])
        s, _ = send(s, "Clock", {}, s.config.cancel_latency_ms)
        view = project(s, [], compact=True)
        self.assertEqual(view["order_groups"], groups)
        self.assertEqual(view["order_line_count"], 3)

    def test_unrelated_or_exceptional_orders_stay_individual(self):
        s, _ = sell_or_buy(3)
        # A single mismatch must defeat grouping even with identical economics.
        for change in (dict(command_id="other"), dict(decision_id="other"), dict(batch_id="other"),
                       dict(usage="TP"), dict(parent="old"), dict(execution="ALO"), dict(ttl=4200),
                       dict(fallback_px=D("99000"), fallback_until=s.now + 10000),
                       dict(qty=D("0.002")), dict(limit_px=D("101011")), dict(limit_px=D("101000"))):
            with self.subTest(change=change):
                other = _unpack(_pack(s))
                middle = other.live()[1]
                other.orders[middle.order_id] = replace(middle, **change)
                self.assertEqual(project(other, [], compact=True), project(other, []))
        for old in (replace(s, execution_version=1), replace(s, config=replace(s.config, strategy=""))):
            self.assertEqual(project(old, [], compact=True), project(old, []))

    def test_unassigned_targets_never_become_members_or_reduce_available_qty(self):
        s = attached()
        view = project(s, [], compact=True)
        self.assertNotIn("order_groups", view)
        text = " ".join(view["lines"])
        self.assertIn("未分配9档各0.001@101000至101080步10(首成起5000ms)", text)
        self.assertNotIn("无预设止盈", text)
        # The trade invalidates the book. No attached order can be placed yet.
        s, _ = sweep(book(s, 99700, 100000), "99600", "0.0035", "SELL")
        view = project(s, [], compact=True)
        self.assertNotIn("order_groups", view)
        text = " ".join(view["lines"])
        for part in ("可挂减仓0.0035", "累计已分配0.0035", "待挂0.001@101000",
                     "未分配0.0005@101030(余5000ms)"):
            self.assertIn(part, text)
        s = book(s, 99700, 100000)
        view = project(s, [], compact=True)
        self.assertEqual(view["order_groups"], {"g2": ["o2", "o3", "o4"]})
        text = " ".join(view["lines"])
        self.assertIn("可挂减仓0 ", text)
        self.assertIn("o5 止盈 GTC卖余0.0005@101030", text)
        self.assertIn("未分配0.0005@101030(余4999ms)", text)
        self.assertNotIn("待挂", text)

    def test_review_receives_identical_market_performance_and_adverse_evidence(self):
        case = plans.OrderPlanTests()
        self.addCleanup(case.doCleanups)
        plan = dict(plans.PLAN, take_profits=[dict(qty="0.001", limit_px=str(49000 + 10*i))
                                             for i in range(10)])
        s = case.paper([reply(10, "OPEN", plan=plan), reply(300, held=True)])
        facts = case.cuts[300][0].facts
        evidence = []
        for compact in (False, True):
            facts["ledger"] = project(replace(s, now=facts["now"]), [], compact=compact)
            frame = render(Frozen(canonical(facts)))
            log = dict(frame=frame, model="mock", request_id="d-" + frame["snapshot_hash"])
            row = _trace(log, frame["cut"]["batch"], facts["now"], {}, [], s, 0)
            self.assertTrue(all(row["holding"][k] for k in ("market", "performance", "adverse")))
            evidence.append(row["holding"])
        self.assertEqual(evidence[0], evidence[1])
