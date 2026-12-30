"""The model sees one protected position and authorizes each ladder only once."""

from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.decision.context import Frozen
from fly.decision.prompt import render
from fly.decision.recorder import Recorder
from fly.market.model import Policy, canonical
from fly.market.paper import simulate
from fly.store import Store
from fly.strategies import payload
from tests.market.test_paper import T, book, mark, stream, trade
from tests.market.test_wake import clock
from tests.test_decision_protocol import reply


PLAN = dict(allow_adverse_add=True, max_added_qty="0.005", stop_mark_px="47500", risk_usd="20")


def maker(px, qty="0.001"):
    return dict(execution="ALO", limit_px=str(px), qty=qty, rest_ttl_ms=20000)


class OrderPlanTests(TestCase):
    def paper(self, replies, *quotes):
        root = Path(self.enterContext(TemporaryDirectory()))
        script, db = root / "script.jsonl", root / "ledger.sqlite"
        init = dict(kind="Init", payload=payload("aggressive"))
        script.write_text("".join(json.dumps(row) + "\n" for row in (init, *replies)))
        self.cuts = {}

        def capture(frozen, item):
            self.cuts[frozen.facts["now"] - T] = frozen, item["messages"][-1]["content"]

        result = simulate(
            stream(mark(0), book(0), *quotes, clock(1400)),
            script, db, policy=Policy(), recorder=Recorder(capture),
        )
        self.assertTrue(all(d["outcome"] in ("APPROVED", "ACCEPTED") for d in result["decisions"]))
        with Store(db, readonly=True) as ledger:
            self.assertTrue(ledger.verify())
            return ledger.state

    def test_two_preapproved_adds_and_discretionary_close_before_stop(self):
        state = self.paper(
            [
                reply(10, "OPEN", plan=PLAN),
                reply(300, "ADD", held=True, stop_mark_px="47600", legs=[maker(47900), maker(47800)]),
                reply(800, "CLOSE", held=True, qty="0.012", limit_px="47700", plan_state="invalid"),
            ],
            mark(250, "47950"), book(250, "47700", "47951"),
            trade(550, "through", "0.002", "47799"),
            mark(570, "47780"), book(570, "47779", "47781"),
        )
        self.assertIn("首笔成交即保护", self.cuts[10][1])
        self.assertIn("OPEN仅一笔首仓", self.cuts[10][1])
        self.assertNotIn("多档OPEN", self.cuts[10][1])
        self.assertIn("同一动作各档一次授权", self.cuts[300][1])
        self.assertIn("watch仅唤醒", self.cuts[300][1])
        self.assertEqual(len(self.cuts[550][0].facts["wake"]), 2)
        before = self.cuts[800][1]
        for detail in (
            "逆势上限5次 已用2 预占0 可用3", "标记止损47600", "可一次不加", "无需等止损",
            "实际均价和余仓", "已平累计", "现仓压力退出回合净", "即平后累计",
        ):
            self.assertIn(detail, before)
        self.assertEqual(state.account.qty, 0)
        self.assertEqual(state.rounds[0]["adverse_adds"], 2)
        self.assertEqual(state.rounds[0]["reason"], "FLAT")
        self.assertLess(state.rounds[0]["net"], 0)
        self.assertEqual(state.rounds[0]["protection_version"], 2)
        self.assertIn("已平累计-", self.cuts[1400][1])

    def test_reprice_only_the_confirmed_remainder_after_a_fill_during_cancel(self):
        visible = book(250, "48249", "48251")
        visible[2]["asks"].append(["48600", "1"])
        state = self.paper(
            [
                reply(10, "OPEN", plan=dict(PLAN, take_profit=dict(limit_px="48500", rest_ttl_ms=30000))),
                reply(300, "CANCEL", held=True, order_id="o2", review_after_cancel=True),
                reply(480, "CLOSE", held=True, replaces_order_id="o2", **maker(48300, "0.006")),
            ],
            mark(250, "48250"), visible,
            (330, "trade", dict(tid="partial", px="48501", side="BUY", qty="0.004")),
            book(370, "48249", "48251"),
        )
        self.assertIn("改价先撤活动ALO", self.cuts[300][1])
        self.assertIn("撤单确认 已成0.004 实撤0.006", self.cuts[340][1])
        self.assertIn("replaces_order_id=o2", self.cuts[480][1])
        self.assertEqual(state.account.qty, Decimal("0.006"))
        self.assertEqual(state.plan.stop, Decimal("47500"))
        self.assertEqual(state.plan.protection_version, 1)
        (order,) = state.live()
        self.assertEqual((order.limit_px, order.remaining), (48300, Decimal("0.006")))
        self.assertEqual(order.origin, "REPLACE")

    def test_pending_entry_and_older_frozen_contract(self):
        state = self.paper([
            reply(10, "OPEN", plan=PLAN, **maker(47999, "0.01")),
            reply(300, "WAIT"),
        ])
        self.assertFalse(state.account.qty)
        self.assertIn("待首成生效", self.cuts[300][1])
        old = self.cuts[10][0].facts
        del old["protocol"]["order_plan"]
        legacy = render(Frozen(canonical(old)))["messages"][-1]["content"]
        self.assertNotIn("同一动作各档一次授权", legacy)
        self.assertIn("结合结构和波动先定失效价", legacy)
