"""End-to-end paper checks. Compact requests must never grant additional authority."""

from decimal import Decimal as D
from unittest import TestCase
from unittest.mock import patch

from fly.decision.context import Frozen
from fly.decision.prompt import render
from fly.decision.wire import decode
from fly.market.model import canonical
from fly.models.gateway import _interpret
from tests import test_decision_protection as protection
from tests.test_decision_protocol import reply, raw
from tests.test_execution_plan import manage, price, replace, race, targets
from tests.market.test_paper import T, book, mark, gap


def ladder(**fields):
    return dict(dict(lo="49000", hi="49090", count=4, qty="0.004",
                     execution="GTC", rest_ttl_ms=5000), **fields)


def compact(action="REDUCE", at=300, **fields):
    return reply(at, action, held=action != "OPEN", legs=ladder(**fields))


class RangeDecisions(TestCase):
    def paper(self, *rows, plan=protection.PLAN, quotes=(), opening=None):
        case = protection.ProtectionContractTests()
        self.addCleanup(case.doCleanups)
        self.results = case.paper(
            opening or reply(10, "OPEN", plan=plan), *rows, strategy="aggressive",
            quotes=(mark(200, "48200"), book(200, "48199", "48201"), *quotes))
        self.cuts = {f.facts["now"] - T: (f, item) for f, item in case.cuts}
        return case.state

    def test_compact_and_precise_orders_execute_identically(self):
        quotes = (book(470, "49049", "49050"),)
        submits = (compact(), reply(300, "REDUCE", held=True,
                                    legs=[price(49000 + i * 30, "0.001") for i in range(4)]))
        seen = []
        for opening in submits:
            s = self.paper(opening, quotes=quotes)
            self.assertEqual(self.results[1]["outcome"], "APPROVED")
            seen.append((s.account, [(o.qty, o.limit_px, o.status, o.remaining, o.ttl)
                                    for o in s.orders.values()], s.plan.stop))
        self.assertEqual(*seen)

    def test_versioned_wire_and_replay(self):
        self.paper(compact(), reply(600, held=True))
        f, item = self.cuts[300]
        self.assertIn("REDUCE.legs", item["messages"][-1]["content"])
        obj = dict(compact()["reply"], id=item["id"])
        self.assertEqual(decode(raw(obj), item), obj)
        self.assertEqual(_interpret(item, raw(obj), {"output_tokens": 100}, 10, ()),
                         ("CANDIDATE", "REDUCE"))
        self.assertEqual(render(f), item)
        old = f.facts
        del old["protocol"]["range_plan"]
        archived = render(Frozen(canonical(old)))
        obj["id"] = archived["id"]
        self.assertNotIn("REDUCE.legs", archived["messages"][-1]["content"])
        with self.assertRaises(ValueError):
            decode(raw(obj), archived)
        self.assertEqual(self.results[1]["notes"]["ranges"], [
            dict(ladder(), v=1, kind="REDUCE", mode="NEW", targets=[])])
        self.assertNotIn("ranges", self.cuts[600][0].facts["prior"])

    def test_disabled_or_trade_gap_does_not_allow_expansion(self):
        for available, quotes in ((0, ()), (1, (gap(250, "trade"),))):
            with self.subTest(available=available), patch("fly.decision.ranges.VERSION", available):
                s = self.paper(compact(), quotes=quotes)
                self.assertNotIn("range_plan", self.cuts[300][1])
                self.assertEqual(self.results[1]["outcome"], "REJECTED")
                self.assertFalse(s.live())

    def test_new_append_replace_and_missing_intent(self):
        for fields, expected, error in (
            (dict(mode="APPEND"), "0.010", None),
            (dict(mode="REPLACE", targets=["g2"]), "0.006", None),
            ({}, "0.004", "RANGE_MODE_REQUIRED"),
            (dict(mode="REPLACE"), "0.004", "RANGE_TARGET_REQUIRED"),
            (dict(mode="REPLACE", targets=["g2", "o3"]), "0.004", "DUPLICATE_ORDER"),
            (dict(mode="REPLACE", targets=["g1"]), "0.004", "INVALID_RANGE_TARGET"),
            (dict(mode="APPEND", targets=["o2"]), "0.004", "INVALID_RANGE_TARGET"),
            (dict(mode="APPEND", qty="0.007"), "0.004", "REDUCE_LIMIT"),
            (dict(mode="REPLACE", targets=["g2"], hi="49101", lo="49100"),
             "0.004", "RANGE_PRICE_COLLISION"),
        ):
            with self.subTest(fields=fields):
                spec = ladder(qty="0.006", lo="49200", hi="49300", count=3) | fields
                s = self.paper(manage(reduce=ladder()), manage(600, reduce=spec),
                               reply(950, held=True))
                self.assertEqual(self.results[2]["reason"], error or "OK")
                self.assertEqual(sum(o.remaining for o in s.live()), D(expected))
                self.assertEqual(s.plan.stop, 47500)
                old = list(s.orders.values())[1:5]
                if error:
                    self.assertEqual(len(s.orders), 5)
                    self.assertTrue(all(o.status == "RESTING" and o.ttl == 5000 for o in old))
                    if not fields:
                        self.assertIn("已有同类委托", self.cuts[950][1]["messages"][-1]["content"])
                elif fields["mode"] == "REPLACE":
                    self.assertEqual(self.results[2]["notes"]["ranges"][0]["targets"],
                                     [o.order_id for o in old])
                    self.assertTrue(all(o.status == "CANCELED" for o in old))

    def test_only_requested_subset_is_replaced(self):
        s = self.paper(manage(reduce=ladder()),
                       manage(600, reduce=ladder(mode="APPEND", lo="49100", hi="49190")),
                       manage(850, reduce=ladder(mode="REPLACE", targets=["g2"], lo="49500", hi="49590")))
        self.assertEqual(self.results[-1]["outcome"], "APPROVED")
        self.assertEqual([o.limit_px for o in s.live()], [49100,49130,49160,49190,49500,49530,49560,49590])

    def test_cancellation_race_full_group_aborts_single_reprice_inherits_only_remainder(self):
        for rebuild in (True, False):
            request = (manage(reduce=ladder(qty="0.010", count=2, mode="REPLACE", targets=["o2", "o3"]))
                       if rebuild else manage(replace=[replace()]))
            s = self.paper(request, reply(600, held=True), plan=targets(), quotes=race())
            self.assertEqual(s.account.qty, D("0.009"))
            self.assertEqual(s.plan.stop, 47500)
            self.assertIsNone(s.plan.adjustment)
            if rebuild:
                self.assertFalse(s.live())
                self.assertIn("撤单期间仓位变化", self.cuts[340][1]["messages"][-1]["content"])
            else:
                self.assertEqual(s.live()[-1].remaining, D("0.003"))

    def test_malformed_or_colliding_groups_never_cancel_or_tighten(self):
        for extra in (dict(count=1), dict(count=True), dict(hi="49000.3"), dict(qty="0.000001"),
                      dict(qty="0.00002"), dict(execution="IOC"), dict(intent_id="bypass"),
                      dict(on_expiry={}), dict(mode="NEW"), dict(targets=[["o2"]])):
            with self.subTest(extra=extra):
                s = self.paper(manage(reduce=ladder(mode="REPLACE", targets=["o2"]) | extra,
                                      stop_mark_px="48000"), plan=targets())
                self.assertEqual(self.results[-1]["outcome"], "REJECTED")
                self.assertEqual([o.limit_px for o in s.live()], [49000, 49200])
                self.assertEqual(s.plan.stop, 47500)

    def test_immediate_trim_and_close_displace_reserved_targets_without_range_mode(self):
        s = self.paper(manage(reduce=ladder(qty="0.01")),
                       reply(600, "REDUCE", held=True, qty="0.003", limit_px="48100"),
                       reply(900, "CLOSE", held=True, qty="0.007", limit_px="48100"))
        self.assertEqual([r["outcome"] for r in self.results], ["APPROVED"] * 4)
        self.assertFalse(s.account.qty)
        self.assertFalse(s.live())
