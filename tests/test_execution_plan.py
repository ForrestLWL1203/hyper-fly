"""A paper decision is an authorization, not a guarantee of future fills."""

from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fly.decision.wire import decode
from fly.execution_plan import restore_room
from fly.model import CURRENT_POSITION_POLICY
from fly.store import Store, _pack, _unpack
from tests import test_decision_protection as protection
from tests import test_decision_protocol as protocol
from fly.decision.ledger import project
from fly.strategies import payload
from tests.market.test_paper import book, mark
from tests.test_decision_protocol import reply, raw
from tests.test_gtc_matching import Crossing, leg


PLAN = protection.PLAN


def price(px, qty="0.002"):
    return dict(qty=qty, execution="GTC", limit_px=str(px), rest_ttl_ms=5000)


def targets():
    return dict(PLAN, take_profits=[dict(qty="0.004", limit_px="49000"),
                                   dict(qty="0.006", limit_px="49200")])


def replace(ref="o2", px=48900):
    return dict(order_id=ref, execution="GTC", limit_px=str(px), rest_ttl_ms=2000)


def manage(at=300, **fields):
    row = reply(at, "MANAGE", held=True, **fields)
    for name in ("execution", "limit_px", "qty"):
        del row["reply"][name]
    return row


def race():
    v = book(250, "48249", "48251")
    v[2]["asks"].append(["49500", "1"])
    return (v, (330, "trade", dict(tid="partial", px="49001", side="BUY", qty="0.001")),
            book(335, "48249", "48251"))


class ManagementTests(TestCase):
    def test_lifetime_exit_replacements_do_not_grant_permanent_adds(self):
        exit_leg = dict(qty="0.002", limit_px="49000", execution="GTC")
        ref = dict(order_id="o2", execution="GTC", limit_px="49100")
        for initial in (reply(300, "REDUCE", held=True, **exit_leg),
                        manage(reduce=[exit_leg]),
                        manage(reduce=dict(lo="49000", hi="49200", qty="0.004", count=2, execution="GTC"))):
            with self.subTest(initial=initial):
                s = self.run_plan(initial, manage(600, replace=[ref]), reply(950, held=True))
                self.assertTrue(all(x["outcome"] in ("APPROVED", "ACCEPTED") for x in self.results))
                self.assertTrue(all(o.position_bound for o in s.live()))
                self.assertEqual(s.live()[-1].limit_px, 49100)
                body = self.cuts[-1][1]["messages"][-1]["content"]
                self.assertIn("随仓有效", body)
                self.assertNotIn("挂单余-", body)
        s = self.run_plan(manage(add=[price(47900)]), manage(600, replace=[dict(ref, limit_px="47800")]))
        self.assertEqual(self.results[-1]["outcome"], "REJECTED")
        self.assertEqual([(o.ttl, o.limit_px) for o in s.live()], [(5000, 47900)])

    def run_plan(self, *rows, plan=PLAN, quotes=()):
        case = protection.ProtectionContractTests()
        self.addCleanup(case.doCleanups)
        self.results = case.paper(
            reply(10, "OPEN", plan=plan), *rows, strategy="aggressive",
            quotes=(mark(200, "48200"), book(200, "48199", "48201"), *quotes)
        )
        self.cuts = case.cuts
        return case.state

    def test_one_snapshot_authorizes_multiple_directions_and_stop(self):
        state = self.run_plan(manage(stop_mark_px="47700", add=[price(47900), price(47800)],
                                     reduce=[price(49000), price(49100)]), reply(600, held=True))
        self.assertEqual(self.results[1]["outcome"], "APPROVED")
        self.assertEqual(state.plan.stop, 47700)
        self.assertEqual([o.action for o in state.live()], ["ADD", "ADD", "REDUCE", "REDUCE"])
        self.assertEqual(len({o.command_id for o in state.live()}), 1)
        self.assertEqual(len({o.intent_id for o in state.live()}), 4)
        prompt = self.cuts[-1][1]["messages"][-1]["content"]
        for part in ("逆势上限5次 已用0 预占2 可用3", "待增全成压力回合净", "距止损500", "剩余",
                     "可用watch只唤醒", "单笔或分档自选", "标记止损47700"):
            self.assertIn(part, prompt)
        self.assertNotIn("最近1~2档", prompt)
        self.assertIn("plan.take_profits", self.cuts[0][1]["messages"][-1]["content"])

    def test_cancel_reprice_add_and_retain_original_protection(self):
        state = self.run_plan(manage(cancel=["o3"], replace=[replace()], add=[price(47800)]),
                              plan=targets())
        self.assertEqual([o.limit_px for o in state.live()], [47800, 48900])
        new = state.live()[1]
        self.assertEqual(new.qty, D("0.004"))
        self.assertEqual(state.orders[new.parent].intent_id, new.intent_id)
        self.assertEqual(state.plan.stop, 47500)
        self.assertIsNone(state.plan.adjustment)

    def test_immediate_reduction_choices_with_fully_reserved_ladder(self):
        legs = [dict(qty=q, execution="IOC", limit_px="48100") for q in ("0.001", "0.003")]
        for row, size, stop in (
            (manage(reduce=legs[:1]), "0.009", 47500),
            (manage(reduce=legs, stop_mark_px="47700"), "0.006", 47700),
            (reply(300, "REDUCE", held=True, legs=legs), "0.006", 47500),
        ):
            with self.subTest(row=row):
                state = self.run_plan(row, plan=targets())
                self.assertEqual(self.results[1]["outcome"], "APPROVED")
                self.assertEqual(state.plan.position_policy, CURRENT_POSITION_POLICY)
                self.assertEqual(state.account.qty, D(size))
                self.assertEqual(state.plan.stop, stop)
                self.assertEqual([o.remaining for o in state.live()], [D("0.004")])
                self.assertTrue(all(f["role"] == "taker" for f in state.fills[1:]))
                prompt = self.cuts[1][1]["messages"][-1]["content"]
                self.assertIn("纯IOC单笔或整批", prompt)
                self.assertIn("可挂减仓0", prompt)

    def test_close_or_conflicting_order_cannot_use_immediate_trim_override(self):
        ioc = dict(qty="0.003", execution="IOC", limit_px="48100")
        for fields, reason in (
            (dict(reduce=[ioc], add=[price(47900)]), "MIXED_EXIT_INCREASE"),
            (dict(reduce=[ioc, price(49100)]), "REDUCE_LIMIT"),
            (dict(reduce=[ioc, dict(ioc, qty="0.007")]), "REDUCE_LIMIT"),
        ):
            with self.subTest(fields=fields):
                s = self.run_plan(manage(stop_mark_px="47700", **fields), plan=targets())
                self.assertEqual(self.results[1]["reason"], reason)
                self.assertEqual(s.account.qty, D("0.010"))
                self.assertEqual(s.plan.stop, 47500)
                self.assertEqual([o.remaining for o in s.live()], [D("0.004"), D("0.006")])

    def test_ioc_and_optional_mark_trim_share_the_confirmed_reduction(self):
        s = self.run_plan(manage(reduce=[dict(qty="0.004", execution="IOC", limit_px="48100")],
                                 trim=dict(mark_px="48000", qty="0.007")), plan=targets())
        self.assertEqual(s.account.qty, D("0.006"))
        self.assertEqual(D(s.plan.trim["qty"]), D("0.003"))
        self.assertEqual(s.plan.stop, 47500)

    def test_seventeen_gtc_targets_partial_fill_during_reprice_then_taker_exit(self):
        ladder = [dict(qty="0.0005" if i < 16 else "0.002", limit_px=str(49000 + i * 10))
                  for i in range(17)]
        quotes = race()
        quotes[1][2].update(px="49000", qty="0.0002")
        reduce = [dict(qty=q, limit_px="48100", execution="IOC") for q in ("0.001", "0.0015")]
        s = self.run_plan(
            manage(300, replace=[replace("o2", 48900), replace("o3", 48980)]),
            manage(600, reduce=reduce), reply(900, held=True),
            plan=dict(PLAN, take_profits=ladder), quotes=quotes,
        )
        self.assertEqual([r["outcome"] for r in self.results[:3]], ["APPROVED"] * 3)
        self.assertEqual([(f["role"], f["qty"]) for f in s.fills[1:]],
                         [("maker", D("0.0002")), ("taker", D("0.001")), ("taker", D("0.0015"))])
        self.assertEqual({o.limit_px: o.qty for o in s.live() if o.parent},
                         {48900: D("0.0003"), 48980: D("0.0005")})
        self.assertEqual(s.account.qty, D("0.0073"))
        self.assertEqual(sum(o.remaining for o in s.live()), s.account.qty)
        self.assertEqual(s.plan.stop, 47500)

    def test_reprice_uses_only_the_remainder_confirmed_at_ack(self):
        state = self.run_plan(manage(replace=[replace()]), plan=targets(), quotes=race())
        self.assertEqual(state.account.qty, D("0.009"))
        self.assertEqual([o.remaining for o in state.live()], [D("0.006"), D("0.003")])
        self.assertEqual(state.live()[-1].origin, "REPLACE")

    def test_new_independent_orders_abort_after_intervening_fill(self):
        state = self.run_plan(manage(cancel=["o2"], add=[price(47800)], stop_mark_px="47600"),
                              reply(600, held=True), plan=targets(), quotes=race())
        self.assertEqual([(o.action, o.limit_px) for o in state.live()], [("REDUCE", 49200)])
        self.assertEqual(state.plan.stop, 47600)
        self.assertEqual(state.account.qty, D("0.009"))
        self.assertIsNone(state.plan.adjustment)
        self.assertIn("撤单期间仓位变化", str(self.cuts))

    def test_invalid_group_has_no_partial_side_effects(self):
        for fields, reason in (
            (dict(reduce=[price(49111, "0.005")]), "REDUCE_LIMIT"),
            (dict(add=[price(47800, "0.006")]), "ADVERSE_PACE"),
            (dict(add=[price(47800, "0.002001")]), "SIZE_PRECISION"),
            (dict(add=[price(47800)], reduce=[price(47800)]), "SELF_CROSS"),
            (dict(replace=[replace()]), "DUPLICATE_ORDER"),
            (dict(replace=[replace("o55")]), "NOT_CANCELABLE"),
            (dict(ttl_ms=125, add=[price(47800)]), "EXPIRED"),
            (dict(add=[price(47800)], restore_qty="0.001"), "RESTORE_LIMIT"),
        ):
            with self.subTest(reason=reason):
                state = self.run_plan(manage(cancel=["o2"], stop_mark_px="47600", **fields),
                                      plan=targets())
                self.assertEqual(self.results[-1]["reason"], reason)
                self.assertEqual(state.plan.stop, 47500)
                self.assertEqual([o.status for o in state.live()], ["RESTING", "RESTING"])

    def test_no_forged_legs_or_server_fields(self):
        self.run_plan(reply(300, held=True), plan=targets())
        item = self.cuts[-1][1]
        valid = dict(manage(cancel=["o2"])["reply"], id=item["id"])
        for extra in (dict(plan_id="x"), dict(cancel=[]), dict(restore_qty="0.1"),
                      dict(replace=[dict(replace("o3"), qty="0.1")]),
                      dict(add=[dict(price(47800), intent_id="repeat")])):
            with self.assertRaises(ValueError):
                decode(raw(valid | extra), item)
        with self.assertRaises(ValueError):
            decode(raw(valid), dict(item, execution_plan=None))

    @patch("fly.decision.protocol.CURRENT_POSITION_POLICY", 9)
    def test_one_reduction_cannot_be_reauthorized_twice(self):
        readd = dict(restore_qty="0.003", add=[price(47800, "0.003")])
        state = self.run_plan(reply(300, "REDUCE", held=True, qty="0.003"),
                              manage(600, **readd), manage(900, **readd),
                              plan=dict(PLAN, allow_adverse_add=True, max_added_qty="0"))
        self.assertEqual(self.results[2]["outcome"], "APPROVED")
        self.assertEqual(self.results[3]["reason"], "RESTORE_LIMIT")
        self.assertEqual(restore_room(state), 0)
        self.assertEqual(state.plan.max_added, D("0.003"))
        self.assertGreater(state.plan.paid, 0)
        self.assertEqual(state.plan.target, 100)
        self.assertTrue(any("restore_qty" in item["messages"][-1]["content"]
                            for _, item in self.cuts))

    def test_invalid_or_conflicting_targets_block_entry(self):
        for patch in (dict(qty="0.005"), dict(limit_px="48005"), dict(rest_ttl_ms=80),
                      dict(qty="0.003123"), dict(limit_px="49000.1")):
            plan = targets()
            plan["take_profits"][0].update(patch)
            self.assertFalse(self.run_plan(plan=plan).orders)
        self.assertFalse(self.run_plan(plan=dict(targets(), take_profit=dict(
            limit_px="49000", rest_ttl_ms=1000))).orders)

    def test_six_distinct_adverse_intents_veto_even_if_size_fits(self):
        state = self.run_plan(manage(add=[price(47900 - i, "0.0005") for i in range(6)]))
        self.assertEqual(self.results[-1]["reason"], "ADVERSE_LIMIT")
        self.assertFalse(state.live())

    def test_distant_watch_on_a_shock_wakes_without_recreating_expired_order(self):
        case = protocol.ProtocolTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.init["payload"] = payload("aggressive")
        quotes = [event for ms in range(3000, 181000, 3000)
                  for event in (mark(ms, "48200"), book(ms, "48199", "48201"))]
        out = case.paper(
            mark(0), book(0), mark(200, "48200"), book(200, "48199", "48201"), *quotes,
            mark(180500, "47900"), book(180500, "47899", "47901"),
            replies=[reply(10, "OPEN", plan=PLAN),
                     manage(add=[price(48000)], watch=[dict(metric="mark", operator="<=", value="47950")])],
        )
        self.assertIn("watch", out["wakeups"][-1]["reasons"])
        self.assertEqual(case.state.account.qty, D("0.01"))
        self.assertEqual([o.reason for o in case.state.orders.values()], ["", "EXPIRY"])
        self.assertFalse(case.state.plan.adverse_intents)


class WithTargets(Crossing):
    def command(self, when, action, **fields):
        if action == "OPEN":
            fields["plan"]["take_profits"] = [
                dict(qty="0.01", limit_px="100300", rest_ttl_ms=2000),
                dict(qty="0.01", limit_px="100500", rest_ttl_ms=3000),
            ]
        return super().command(when, action, **fields)


class ReconciliationTests(TestCase):
    def test_slots_are_reserved_through_cancellation_and_released_on_ack(self):
        p = Crossing("1")
        p.command(1200, "ADD", **price(99800))
        p.tick(1300)
        p.command(1400, "MANAGE", plan_id="plan", cancel=["add"])
        self.assertIn("已用0 预占1 可用4", " ".join(project(p.s, [])["lines"]))
        p.tick(1430)
        self.assertIn("已用0 预占0 可用5", " ".join(project(p.s, [])["lines"]))

    def test_secondary_entry_cannot_be_repriced_beyond_unallocated_target(self):
        p = WithTargets("1", legs=[leg(qty="0.01"), leg("b", qty="0.01", limit_px="99800")])
        p.quote(1200)
        rows = p.command(1250, "MANAGE", plan_id="plan", cancel=["~tp/plan/1"],
                         replace=[replace("open/b", 100600)])
        self.assertEqual(rows[-1]["reason"], "INVALID_TAKE_PROFIT")
        self.assertEqual([o.status for o in p.s.live()], ["RESTING", "RESTING"])

    def test_partial_entry_allocates_exact_size_and_does_not_reissue_sold_slices(self):
        p = WithTargets()
        self.assertEqual(sum(o.remaining for o in p.s.live() if o.reduce_only), D("0.004"))
        p.fill(1250, "0.016")
        self.assertEqual(sum(o.remaining for o in p.s.live()), D("0.02"))
        p.quote(1260, ask=100600)
        p.tick(1400)
        self.assertEqual({o.accepted_ms + o.ttl for o in p.s.live()}, {3100, 4100})
        p.fill(1450, "0.01", "100301", aggressor="BUY")
        p.quote(1500, bid=100299, ask=100301, mark=100300)
        self.assertEqual(p.s.account.qty, D("0.01"))
        self.assertEqual([o.limit_px for o in p.s.live()], [100500])
        self.assertEqual(p.s.plan.stop, 99000)

    def test_mismatch_before_arrival_defers_attached_targets_without_extending_expiry(self):
        p = WithTargets("1")
        p.tick(1130, ("Receipt", dict(order_id="open/a", cumulative_qty="0.015")))
        p.tick(1200)
        self.assertFalse(p.s.live())
        p.tick(1300, ("Receipt", dict(order_id="open/a", cumulative_qty="0.020")))
        p.tick(1400)
        self.assertEqual({o.accepted_ms + o.ttl for o in p.s.live()}, {3100, 4100})
        self.assertEqual(sum(o.qty for o in p.s.live()), D("0.02"))

    def test_auto_entry_completion_cannot_be_repriced_to_bypass_90_percent(self):
        p = Crossing()
        rows = p.command(1200, "MANAGE", plan_id="plan", replace=[replace("open/a", 100000)])
        self.assertEqual(rows[-1]["reason"], "ENTRY_COMPLETION_ACTIVE")
        p.fill(1210, "0.014")
        p.tick(1300)
        self.assertFalse(p.s.live())
        self.assertEqual(p.s.account.qty, D("0.018"))

    def test_model_offline_preserves_pure_exit_but_never_recreates_increase(self):
        for action in ("MODEL_OFFLINE", "PAUSE"):
            for include_add in (False, True):
                with self.subTest(action=action, increase=include_add):
                    p = WithTargets("1")
                    p.tick(1200)
                    extra = dict(add=[price(99800)]) if include_add else {}
                    p.command(1300, "MANAGE", plan_id="plan",
                              replace=[replace("~tp/plan/1", 100200)], **extra)
                    p.tick(1310, ("Control", dict(action=action)))
                    p.tick(1500)
                    self.assertIsNone(p.s.plan.adjustment)
                    self.assertFalse(any(not o.reduce_only for o in p.s.live()))
                    self.assertEqual(any(o.limit_px == 100200 for o in p.s.live()), not include_add)
                    self.assertEqual(p.s.plan.stop, 99000)

    def test_recovery_at_cancel_boundary_and_single_roll_profit_baseline(self):
        p = Crossing("1")
        p.quote(1200, bid=101999, ask=102001, mark=102000)
        p.command(1300, "REDUCE", **price(103000, "0.02"))
        p.tick(1400)
        p.command(1500, "MANAGE", plan_id="plan", cancel=["reduce"],
                  stop_mark_px="101000", add=[price(101990, "0.005")])
        self.assertEqual(p.s.plan.stop, 101000)
        self.assertTrue(p.s.plan.adjustment)
        p.s = _unpack(_pack(p.s))
        p.tick(1700)
        self.assertIsNone(p.s.plan.adjustment)
        self.assertEqual([o.limit_px for o in p.s.live()], [101990])
        self.assertGreater(p.s.plan.profit_floor, 0)
        path = Path(self.enterContext(TemporaryDirectory())) / "plan.sqlite"
        with Store(path) as db:
            for group in p.groups[:-1]:
                db.apply_group(group)
        with Store(path) as db:
            self.assertTrue(db.verify())
            db.apply_group(p.groups[-1])
            self.assertTrue(db.verify())
            self.assertEqual(db.state.plan, p.s.plan)

    def test_stop_during_cancel_revokes_entire_followup(self):
        p = WithTargets("1")
        p.tick(1200)
        p.command(1300, "MANAGE", plan_id="plan", cancel=["~tp/plan/1"], add=[price(99800)])
        p.quote(1310, bid=98999, ask=99001, mark=99000)
        p.tick(1600)
        self.assertFalse(p.s.account.qty or p.s.plan or p.s.live())
        self.assertEqual(p.s.rounds[0]["reason"], "STOP")
        self.assertFalse(any(o.action == "ADD" for o in p.s.orders.values()))
