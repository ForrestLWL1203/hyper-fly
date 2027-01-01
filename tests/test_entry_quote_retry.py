"""An unmarketable v7 paper open may sample one replacement book before acceptance."""

from decimal import Decimal as D
from unittest import TestCase

from fly.conditional import in_transit_until
from fly.engine import step
from fly.model import Event
from fly.runtime.session import LiveSession
from fly.store import _pack, _unpack
from fly.strategies import payload
from tests.market.test_paper import T, book as depth, mark
from tests.test_conditional_engine import book, tick, trade
from tests.test_decision_order_plan import PLAN, V9_PLAN
from tests.test_entry_attention import _EntrySession
from tests.test_runtime_session import Controlled


class EntryQuoteTests(TestCase):
    def setUp(self):
        self.initial, _ = tick(None, 1000, ("Init", payload("aggressive")),
                               ("Mark", {"mark": "48000"}), book(1000), trade(1000, 48000))
        self.command = dict(
            command_id="entry", decision_id="dec", account_version=self.initial.version,
            config_version=1, snapshot_id="s", valid_until_ms=5000, action="OPEN", execution="IOC",
            position_policy=7, complete_entry=True, plan=V9_PLAN, leverage=2, direction="LONG",
            qty="0.01", limit_px="48001",
        )

    def arrive(self, quote, **overrides):
        s, _ = tick(self.initial, 1010, ("Command", self.command | overrides))
        self.assertEqual(len(s.live()), 1)
        return tick(s, 1110, quote)

    def waiting(self, **overrides):
        s, rows = self.arrive(book(1110, 48003, 48005), **overrides)
        self.assertEqual([r["kind"] for r in rows], ["ENTRY_QUOTE_WAIT"])
        self.assertEqual((rows[0]["best_px"], rows[0]["limit_px"]), (48005, 48001))
        self.assertEqual(in_transit_until(s), min(2610, s.orders["entry"].valid_until_ms))
        self.assertFalse(s.fills or s.queues)
        return s

    def test_late_snapshot_is_not_a_new_quote_and_checkpoint_cannot_renew_grace(self):
        s = self.waiting()
        kind, quote = book(1150)
        s, _ = step(s, Event("late", s.seq + 1, 1150, kind, quote, 1110))
        self.assertFalse(s.fills)
        self.assertEqual(in_transit_until(s), 2610)
        s, _ = tick(_unpack(_pack(s)), 2609, book(2609))
        self.assertEqual(len(s.orders), 1)
        fill, = s.fills
        self.assertEqual((fill["source"], fill["px"], fill["order_id"]), ("b2609", 48001, "entry"))
        self.assertEqual((s.plan.stop, s.effective_leverage), (47500, 2))
        self.assertFalse(s.live())

    def test_first_refresh_still_outside_limit_never_waits_for_a_third_book(self):
        s, _ = tick(self.waiting(), 1111, book(1111, 48001, 48002))
        self.assertEqual(s.orders["entry"].reason, "IOC_REMAINDER")
        self.assertFalse(s.live() or s.plan)
        s, _ = tick(s, 1112, book(1112))
        self.assertFalse(s.fills)

    def test_order_expiry_and_grace_are_both_exclusive(self):
        for expiry, deadline, reason in ((1250, 1250, "EXPIRED"), (5000, 2610, "IOC_REMAINDER")):
            with self.subTest(expiry=expiry):
                s, _ = tick(self.waiting(valid_until_ms=expiry), deadline, book(deadline))
                self.assertFalse(s.live() or s.plan or s.fills)
                self.assertEqual(s.orders["entry"].reason, reason)

    def test_short_partial_on_either_book_is_final(self):
        for refresh in (False, True):
            with self.subTest(refresh=refresh):
                self.command.update(direction="SHORT", limit_px="47999", plan=dict(V9_PLAN, stop_mark_px="48500"))
                when = 1120 if refresh else 1110
                quote = book(when)
                quote[1]["bids"][0][1] = "0.003"
                if refresh:
                    s, _ = self.arrive(book(1110, 47998, 48000))
                    s, _ = tick(s, when, quote)
                else:
                    s, _ = self.arrive(quote)
                s, _ = tick(s, 1130, book(1130))
                self.assertEqual((s.account.qty, s.plan.stop), (D("-0.003"), 48500))
                self.assertFalse(s.live())
                self.assertEqual(len(s.fills), 1)
                self.assertEqual(s.orders["entry"].canceled, D("0.007"))

    def test_revocation_at_the_same_cut_and_stops_preempt_matching(self):
        waiting = self.waiting()
        for fact in [
            ("Control", dict(action="MANUAL_CANCEL", account_version=waiting.version,
                             plan_id="entry", order_id="entry")),
            ("Control", dict(action="MODEL_OFFLINE")),
            ("Control", dict(action="PAUSE")),
            ("Gap", dict(stream="Trade", active=True)),
            ("Gap", dict(stream="Book", active=True)),
            ("Mark", dict(mark="47500")),
            trade(1120, 47500),
            ("ConfigChanged", dict(contract_tiers=[dict(lowerBound="0", maxLeverage="1")])),
        ]:
            with self.subTest(fact=fact):
                s, _ = tick(waiting, 1120, book(1120), fact)
                self.assertFalse(s.live() or s.fills or s.plan)
                self.assertNotIn("ARRIVE/entry", s.timers)

    def test_refresh_must_pass_final_risk_at_executable_price(self):
        s, _ = tick(self.waiting(), 1120, book(1120, 47498, 47499))
        self.assertFalse(s.live() or s.fills or s.plan)
        self.assertEqual(s.orders["entry"].reason, "PLAN_INVALID")

    def test_consumed_refresh_does_not_buy_stale_depth_or_extend_the_wait(self):
        s, _ = tick(self.waiting(), 1120, book(1120), trade(1120, 47999))
        self.assertEqual(s.orders["entry"].reason, "STALE_BOOK")
        s, _ = tick(s, 1130, book(1130))
        self.assertFalse(s.fills or s.live())

    def test_a_replacement_of_a_canceled_order_gets_no_extra_wait(self):
        s, _ = tick(self.waiting(), 1120, book(1120, 48003, 48005))
        command = dict(self.command, command_id="replace", decision_id="dec2", plan_id="entry",
                       replaces_order_id="entry", account_version=s.version)
        s, _ = tick(s, 1130, ("Command", command))
        s, _ = tick(s, 1230)
        self.assertEqual(s.orders["replace"].reason, "IOC_REMAINDER")
        self.assertFalse(s.live() or s.fills)

    def test_v9_revalidates_same_plan_leverage_even_with_a_different_command_id(self):
        s, _ = tick(self.waiting(position_policy=9, leverage=10), 1120, book(1120, 48003, 48005))
        for side, reason in (("LONG", "LEVERAGE_MISMATCH"), ("SHORT", "PLAN_MISMATCH")):
            cmd = dict(self.command, position_policy=9, command_id="second", decision_id="second",
                       direction=side, plan_id="entry", account_version=s.version)
            rejected, rows = tick(s, 1140, ("Command", cmd))
            self.assertEqual(rows[-1]["reason"], reason)
            self.assertFalse(rejected.live() or rejected.plan or rejected.fills)

    def test_consumed_quote_grace_is_bounded_exclusive_and_versioned(self):
        for policy in (8, 9):
            s, _ = self.arrive(trade(1110, 47999), position_policy=policy)
            self.assertIsNone(s.book)
            if policy == 9:
                self.assertEqual(in_transit_until(s), 2610)
                s, _ = tick(_unpack(_pack(s)), 1160, book(1160), trade(1160, 47999))
                self.assertEqual(in_transit_until(s), 2610)
                s, _ = tick(s, 2610, book(2610))
            self.assertFalse(s.live() or s.fills)

    def test_old_command_and_explicit_leg_keep_their_one_shot_semantics(self):
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                if explicit:
                    leg = {k: self.command.pop(k) for k in ("execution", "qty", "limit_px")}
                    self.command.update(legs=[dict(leg, intent_id="leg")], batch_id="b", plan_id="entry")
                s, _ = self.arrive(book(1110, 48002, 48004), position_policy=7 if explicit else 6)
                order, = s.orders.values()
                self.assertEqual(order.reason, "IOC_REMAINDER")
                self.assertFalse(s.live() or s.plan)


class EntryQuoteSessionTests(_EntrySession):
    strategy = "aggressive"

    def miss(self):
        self.feed(mark(0), depth(0))
        self.actor.pulse(T + 1)
        self.worker.answer("OPEN", plan=PLAN, leverage=2, limit_px="48001")
        self.actor.pulse(T + 10)
        self.feed(depth(50, "48003", "48005"))
        self.actor.pulse(T + 111)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertEqual(in_transit_until(self.db.state), T + 1610)

    def test_no_extra_decision_until_final_receipt_and_journal_replays(self):
        self.miss()
        self.feed(mark(135), depth(150))
        self.actor.pulse(T + 151)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["ENTRY_RESULT"])
        self.assertEqual(self.db.state.account.qty, D("0.01"))
        self.actor.close(T + 152)
        self.assertTrue(self.db.verify())

    def test_restart_cannot_inherit_the_old_permission(self):
        self.miss()
        self.actor = LiveSession(self.db, Controlled(self.db), start_ms=T + 130,
                                 payload=payload(self.strategy), resume=True)
        self.feed(mark(140), depth(140))
        self.actor.pulse(T + 141)
        self.assertFalse(self.db.state.fills or self.db.state.live())
        self.actor.close(T + 142)
        self.assertTrue(self.db.verify())
