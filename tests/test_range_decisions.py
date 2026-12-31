"""End-to-end paper checks. Compact requests must never grant additional authority."""

from decimal import Decimal as D
from unittest import TestCase
from unittest.mock import patch

from fly.decision.context import Frozen
from fly.decision.prompt import render
from fly.decision.wire import decode
from fly.market.model import canonical
from fly.model import ORDER_WORKSPACE
from fly.models.gateway import _interpret
from tests import test_decision_protection as protection
from tests.test_decision_protocol import reply, raw
from tests.test_execution_plan import manage, price, replace, race, targets
from tests.market.test_paper import T, book, mark, gap, trade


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

    def test_arrival_ties_consume_depth_in_submission_order_only_on_new_policy(self):
        for policy in (3, 4):
            for managed in (True, False):
                for exact in (True, False):
                    with self.subTest(policy=policy, managed=managed, exact=exact), patch(
                        "fly.decision.protocol.CURRENT_POSITION_POLICY", policy
                    ):
                        b = book(250, "48290", "48291", buy_qty="0.002")
                        b[2]["bids"].append(["48210", "0.003"])
                        legs = ([price(n, "0.00090") for n in range(48200, 48300, 10)]
                                if exact else ladder(lo="48200", hi="48290", count=10, qty="0.009"))
                        row = manage(reduce=legs) if managed else reply(300, "REDUCE", held=True, legs=legs)
                        s = self.paper(row, plan=protection.LEGACY_PLAN, quotes=(b,))
                        limits = [s.orders[x["order_id"]].limit_px for x in s.fills[1:]]
                        if policy == 3:
                            self.assertEqual(limits, [48200, 48290, 48210, 48210])
                            self.assertEqual(s.account.qty, D("0.00730"))
                        else:
                            self.assertEqual(limits, [48200, 48210, 48220])
                            self.assertEqual(s.account.qty, D("0.008"))
                            self.assertEqual(s.account.fees, D("0.2594655"))

    def test_attached_targets_preserve_priority_on_both_sides(self):
        for short in (True, False):
            with self.subTest(short=short):
                case = protection.ProtectionContractTests()
                self.addCleanup(case.doCleanups)
                if short:
                    b = book(190, "46999", "47000", sell_qty="0.002")
                    b[2]["asks"].append(["47080", "0.003"])
                else:
                    b = book(190, "48290", "48291", buy_qty="0.002")
                    b[2]["bids"].append(["48210", "0.003"])
                targets = dict(lo="47000" if short else "48200", hi="47090" if short else "48290",
                               count=10, qty="0.010")
                plan = dict(protection.PLAN, stop_mark_px="48500" if short else "47500", take_profits=targets)
                case.paper(reply(10, "OPEN", plan=plan, direction="SHORT" if short else "LONG",
                                 limit_px="47995" if short else "48005"), strategy="aggressive", quotes=(b,))
                s = case.state
                self.assertEqual([s.orders[x["order_id"]].limit_px for x in s.fills[1:]],
                                 [47090, 47080] if short else [48200, 48210])
                self.assertEqual(s.account.qty, D("-0.008" if short else "0.008"))

    def test_capacity_rejects_before_expansion_or_mutation(self):
        tp = dict(lo="49000", hi="51999", count=3000, qty="0.03")
        plan = dict(protection.PLAN, take_profits=tp)
        old = [price(49000), price(49100)]
        group = ladder(count=ORDER_WORKSPACE, hi="49999", qty="0.005")
        with patch("fly.decision.ranges.expand", side_effect=AssertionError("oversized expansion")):
            s = self.paper(opening=reply(10, "OPEN", qty="0.03", plan=plan))
            self.assertEqual(self.results[0]["reason"], "ORDER_CAPACITY")
            self.assertFalse(s.orders or s.plan)
            for change in (
                dict(reduce=dict(group, mode="APPEND")),
                dict(reduce=dict(group, mode="REPLACE", targets=["o2"])),
                dict(reduce=dict(group, mode="REPLACE", targets=["o2", "o3"]), add=[price(47900)]),
            ):
                s = self.paper(manage(reduce=old), manage(600, stop_mark_px="47600", **change),
                               reply(950, held=True))
                self.assertEqual(self.results[2]["reason"], "ORDER_CAPACITY")
                self.assertEqual([o.limit_px for o in s.live()], [49000, 49100])
                self.assertEqual(s.plan.stop, 47500)
                self.assertIn("减少档数", self.cuts[950][1]["messages"][-1]["content"])

    def test_capacity_credits_confirmed_replacements_and_never_blocks_immediate_exit(self):
        group = ladder(count=ORDER_WORKSPACE, hi="49999", qty="0.005", mode="REPLACE", targets=["g2"])
        for action in ("REDUCE", "CLOSE"):
            with self.subTest(action=action):
                row = reply(950, action, held=True, qty="0.001" if action == "REDUCE" else "0.01")
                s = self.paper(manage(reduce=ladder()), manage(600, reduce=group), row)
                self.assertEqual([r["outcome"] for r in self.results], ["APPROVED"] * 4)
                self.assertEqual(s.account.qty, D("0.009" if action == "REDUCE" else "0"))
                self.assertEqual(len(s.live()), ORDER_WORKSPACE if action == "REDUCE" else 0)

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

    def test_one_entry_on_new_requests_with_or_without_resting_permission(self):
        for quotes in ((), (gap(1, "trade"),)):
            for legs in ([price(47900), price(47800)], ladder(lo="47800", hi="47900")):
                with self.subTest(quotes=quotes, legs=legs):
                    row = reply(10, "OPEN", plan=protection.PLAN, legs=legs)
                    case = protection.ProtectionContractTests()
                    self.addCleanup(case.doCleanups)
                    results = case.paper(row, strategy="aggressive", quotes=quotes)
                    frame, item = case.cuts[0]
                    self.assertFalse(case.state.orders)
                    self.assertEqual(results[0]["reason"], "SINGLE_ENTRY_REQUIRED")
                    obj = dict(row["reply"], id=item["id"])
                    self.assertEqual(_interpret(item, raw(obj), {}, 1, ()), ("SINGLE_ENTRY_REQUIRED", None))
                    self.assertNotIn("OPEN.legs", item["messages"][-1]["content"])
                    if isinstance(legs, list) and not quotes:
                        facts = frame.facts
                        facts["protocol"]["position_policy"] = 2
                        del facts["protocol"]["range_plan"]
                        del facts["protocol"]["max_leverage"]
                        del obj["leverage"]
                        legacy = render(Frozen(canonical(facts)))
                        self.assertIn("多档OPEN", legacy["messages"][-1]["content"])
                        self.assertEqual(decode(raw(dict(obj, id=legacy["id"])), legacy)["legs"], legs)

    def test_new_add_after_cancel_cannot_claim_the_entry_remainder(self):
        s = self.paper(
            reply(500, "CANCEL", held=True, order_id="o1", review_after_cancel=True),
            reply(650, "ADD", held=True, qty="0.001", replaces_order_id="o1"),
            reply(800, "ADD", held=True, qty="0.001", limit_px="47801"),
            opening=reply(10, "OPEN", plan=protection.PLAN, execution="GTC",
                          limit_px="48000", rest_ttl_ms=45000),
            quotes=(trade(300, "partial", "0.004", "48000"),
                    mark(450, "47800"), book(450, "47799", "47801")))
        self.assertEqual([d["reason"] for d in self.results[2:]], ["INVALID_REPLACEMENT", "OK"])
        self.assertEqual(s.account.qty, D("0.005"))
        self.assertEqual(s.plan.added, D("0.001"))
        self.assertEqual(len(s.plan.adverse_intents), 1)

    def test_attached_range_is_exclusively_gtc_and_allocates_from_nearest_target(self):
        for short in (False, True):
            tp = dict(lo="47000" if short else "49000", hi="47090" if short else "49090",
                      count=4, qty="0.01")
            row = reply(10, "OPEN", direction="SHORT" if short else "LONG",
                        limit_px="47990" if short else "48005",
                        plan=dict(protection.PLAN, stop_mark_px="48500" if short else "47500",
                                  take_profits=tp))
            s = self.paper(opening=row)
            self.assertTrue(s.plan.single_entry)
            self.assertEqual([o.limit_px for o in s.live()], [47090, 47060, 47030, 47000] if short
                             else [49000, 49030, 49060, 49090])
            self.assertTrue(all(o.origin == "TP_LADDER" and o.execution == "GTC"
                                and o.qty == D("0.0025") and o.reduce_only for o in s.live()))
            self.assertEqual(self.results[0]["notes"]["ranges"], [
                dict(tp, execution="GTC", kind="TP", mode="NEW", v=1, targets=[])])
            for extra in (dict(execution="GTC"), dict(mode="APPEND"), dict(qty="0.01001"),
                          dict(lo="47500", hi="48400")):
                row["reply"]["plan"]["take_profits"] = tp | extra
                self.assertFalse(self.paper(opening=row).orders)

    def test_add_legs_match_exact_orders_in_both_directions(self):
        for short in (False, True):
            prices = [48100, 48200, 48300] if short else [47900, 47850, 47800]
            opening = (reply(10, "OPEN", direction="SHORT", limit_px="47990",
                             plan=dict(protection.PLAN, stop_mark_px="48500")) if short else None)
            levels = [price(px, q) for px, q in zip(prices, ("0.00134", "0.00133", "0.00133"))]
            quotes = (book(250, "48049", "48400") if short else book(250, "47700", "47951"),
                      (550, "trade", dict(tid="sweep", px="48301" if short else "47799",
                                           side="BUY" if short else "SELL", qty="0.004")))
            seen = []
            for legs in (ladder(lo=str(min(prices)), hi=str(max(prices)), count=3), levels):
                s = self.paper(reply(300, "ADD", held=True, legs=legs), opening=opening, quotes=quotes)
                self.assertEqual(self.results[-1]["reason"], "OK")
                self.assertEqual(abs(s.account.qty), D("0.014"))
                self.assertEqual(len(s.plan.adverse_intents), 3)
                self.assertEqual(s.plan.added, D("0.004"))
                seen.append((s.account, s.plan.stop, [(r["qty"], r["px"], r["fee"]) for r in s.fills]))
            self.assertEqual(*seen)

    def test_cycle_and_rolling_limits_are_shared_across_all_adds(self):
        plan = dict(protection.PLAN, max_added_qty="0.025")
        spec = ladder(lo="47700", hi="47900")
        for update, reason in [(dict(count=6), "ADVERSE_LIMIT"), (dict(qty="0.006"), "ADVERSE_PACE")]:
            s = self.paper(manage(add=spec | update, reduce=ladder(), stop_mark_px="47600"), plan=plan)
            self.assertEqual(self.results[1]["reason"], reason)
            self.assertFalse(s.live())
            self.assertEqual(s.plan.stop, 47500)
        first = compact("ADD", lo="47700", hi="47900", count=2)
        s = self.paper(first, compact("ADD", at=600, lo="47600", hi="47650", qty="0.002",
                                      count=2, mode="APPEND"), plan=plan)
        self.assertEqual(self.results[-1]["reason"], "ADVERSE_PACE")
        self.assertEqual([o.limit_px for o in s.live()], [47900, 47700])

    def test_two_sided_management_binds_targets_by_purpose_and_revokes_adds_on_exit(self):
        spec = ladder(lo="47700", hi="47900", count=2)
        for fields, reason in [
            ({}, "RANGE_MODE_REQUIRED"),
            (dict(mode="REPLACE", targets=["o4"]), "INVALID_RANGE_TARGET"),
            (dict(mode="REPLACE", targets=["o2", "o3"]), "OK"),
        ]:
            s = self.paper(manage(add=spec, reduce=ladder()),
                           manage(600, add=dict(spec, lo="47600", **fields)))
            self.assertEqual(self.results[2]["reason"], reason)
            self.assertEqual([o.limit_px for o in s.live() if not o.reduce_only],
                             [47900, 47600 if reason == "OK" else 47700])
            self.assertEqual([o.limit_px for o in s.live() if o.reduce_only], [49000, 49030, 49060, 49090])
        s = self.paper(manage(add=spec, reduce=ladder()),
                       manage(600, cancel=["o2"], add=dict(spec, mode="APPEND")),
                       reply(900, "REDUCE", held=True, qty="0.002", limit_px="48100"))
        self.assertEqual(self.results[2]["reason"], "RANGE_APPEND_CONFLICT")
        self.assertEqual(s.account.qty, D("0.008"))
        self.assertEqual([o.reason for o in s.orders.values() if o.action == "ADD"], ["IMMEDIATE_REDUCE"] * 2)
        self.assertEqual([o.origin for o in s.live()], ["AI"] * 4)
        self.assertTrue(all(o.reduce_only for o in s.live()))
