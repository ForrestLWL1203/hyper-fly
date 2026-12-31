"""Position-bound profit targets keep quantity, not stale queue evidence."""

from decimal import Decimal as D
from unittest import TestCase

from fly.engine import step
from fly.model import Event
from fly.store import _pack, _unpack
from fly.strategies import payload
from tests import test_runtime_gap54 as recovery
from tests.test_ai_exit import request
from tests.test_conditional_engine import book as quote, tick, trade as print_at
from tests.test_controls import send
from tests.test_exit_policy import trade
from tests.test_managed_protection import book, flat, market


def plan(**terms):
    return dict(allow_adverse_add=False, max_added_qty="0",
                stop_mark_px="99000", **terms)


def opened(*, latency=0, policy=5, **terms):
    if policy < 5:
        terms["risk_usd"] = "50"
    s, rows = request(flat(order_latency_ms=latency), "OPEN", execution="IOC", direction="LONG",
                      qty="0.02", limit_px="100000", position_policy=policy,
                      complete_entry=True, plan=plan(**terms))
    assert rows[0]["kind"] == "APPROVED", rows
    return s


def gap(s, active=True):
    return send(s, "Gap", dict(stream="Trade", active=active))[0]


class PositionBoundOrders(TestCase):
    def test_full_target_stays_working_for_hours_and_can_be_cancelled(self):
        s = opened(take_profit=dict(limit_px="101000"))
        (tp,) = s.live()
        self.assertEqual((tp.execution, tp.status, tp.ttl), ("GTC", "RESTING", 0))
        self.assertNotIn("EXPIRY/" + tp.order_id, s.timers)
        s, _ = send(s, "Clock", {}, delta=3 * 3600_000)
        s = market(_unpack(_pack(s)), 100500)
        self.assertEqual(s.live(), [tp])
        self.assertEqual(s.plan.tp_until, 0)
        s, _ = request(s, "CANCEL", order_id=tp.order_id)
        s, _ = send(s, "Clock", {}, delta=s.config.cancel_latency_ms)
        self.assertFalse(s.plan.tp or s.live())
        self.assertEqual(s.plan.stop, 99000)

    def test_old_explicit_timers_keep_their_original_semantics(self):
        s = opened(policy=4, take_profit=dict(limit_px="101000", rest_ttl_ms=1000))
        (tp,) = s.live()
        self.assertEqual((tp.execution, tp.ttl), ("ALO", 1000))
        s, _ = send(_unpack(_pack(s)), "Clock", {}, delta=1000 + s.config.cancel_latency_ms)
        self.assertFalse(s.plan.tp or s.live())
        self.assertEqual(s.orders[tp.order_id].reason, "EXPIRY")

    def test_historical_round_replays_gap_without_the_new_checkpoint_field(self):
        s = gap(opened(policy=4))
        self.assertIsNone(s.plan.exit_book_after_ms)
        self.assertNotIn("exit_book_after_ms", str(_pack(s)))
        upgraded = gap(opened())
        self.assertEqual(_unpack(_pack(upgraded)).plan.exit_book_after_ms, upgraded.now)

    def test_partial_target_restarts_at_back_of_queue_after_a_gap(self):
        s = opened(take_profits=[dict(limit_px="101000", qty="0.01"),
                                 dict(limit_px="102000", qty="0.01")])
        first, second = s.live()
        s = book(s, 100999, 101000, "0.001")
        s, _ = trade(s, "BUY", "101000", "0.005")
        self.assertEqual(s.account.qty, D("0.016"))
        s = gap(gap(s))
        self.assertFalse(s.queues)
        self.assertEqual([o.reason for o in s.live()], ["QUEUE_PAUSED"] * 2)
        s, _ = trade(s, "BUY", "103000", "1")
        s = book(s, 100999, 101000)
        self.assertFalse(s.queues)
        s = gap(_unpack(_pack(s)), False)
        s, _ = trade(s, "BUY", "103000", "1")
        self.assertEqual(s.account.qty, D("0.016"))
        s = book(s, 100999, 101000, "0.002")
        s = book(s, 100999, 101000, "0.002")
        self.assertEqual(sum(map(len, s.queues.values())), 2)
        self.assertEqual([o.order_id for o in s.live()], [first.order_id, second.order_id])
        s, _ = trade(s, "BUY", "101000", "0.003")
        self.assertEqual(s.account.qty, D("0.015"))
        self.assertEqual([o.remaining for o in s.live()], [D("0.005"), D("0.01")])
        s = book(s, 101999, 102000, "0.001")
        s, _ = trade(s, "BUY", "102001", "1")
        self.assertFalse(s.account.qty or s.live() or s.plan or s.queues)

    def test_late_quote_from_before_last_gap_cannot_rebuild_the_queue(self):
        s, _ = request(opened(), "REDUCE", execution="GTC", limit_px="101000",
                       position_policy=5, qty="0.01")
        s = gap(gap(s), False)
        old_time = s.now
        s = gap(gap(s), False)
        s = _unpack(_pack(s))
        quote = dict(book_id="late", bids=[["100999", "0.001"]], asks=[["101000", "0.001"]])
        s, _ = step(s, Event("book-late", s.seq + 1, s.now + 1, "Book", quote, old_time))
        s, _ = trade(s, "BUY", "101000", "0.005")
        self.assertFalse(s.queues)
        self.assertEqual(s.live()[0].reason, "QUEUE_PAUSED")
        self.assertEqual(s.account.qty, D("0.02"))
        s = book(s, 100999, 101000, "0.001")
        s, _ = trade(s, "BUY", "101000", "0.005")
        self.assertEqual(s.account.qty, D("0.016"))
        self.assertIsNone(s.plan.exit_book_after_ms)

    def test_independent_exit_can_be_repriced_and_cancelled_during_recovery(self):
        s, _ = request(opened(), "REDUCE", execution="GTC", limit_px="101000",
                       position_policy=5, qty="0.01")
        (prior,) = s.live()
        s, _ = request(s, "MANAGE", position_policy=5, plan_id=s.plan.plan_id,
                       replace=[dict(order_id=prior.order_id, execution="ALO", limit_px="101100")])
        s, _ = send(s, "Clock", {}, delta=s.config.cancel_latency_ms)
        (current,) = s.live()
        self.assertEqual((current.parent, current.limit_px, current.ttl), (prior.order_id, 101100, 0))
        s = gap(s)
        s, _ = send(s, "Control", dict(action="MANUAL_CANCEL", account_version=s.version,
                                      order_id=current.order_id, plan_id=s.plan.plan_id))
        s = book(gap(gap(s), False), 100999, 101000)
        s, _ = send(s, "Clock", {}, delta=s.config.cancel_latency_ms)
        self.assertFalse(s.live() or s.queues)
        self.assertEqual(s.orders[current.order_id].reason, "MANUAL_CANCEL")

    def test_first_target_also_waits_for_post_gap_book(self):
        s = gap(gap(book(opened(), 100900, 100901)), False)
        s, _ = trade(s, "BUY", "100400", "0.001")
        terms = dict(execution="GTC", limit_px="100890", position_policy=5, qty="0.01")
        s, rows = request(s, "REDUCE", **terms)
        self.assertEqual(rows[0]["reason"], "STALE_BOOK")
        self.assertEqual(s.account.qty, D("0.02"))
        self.assertFalse(s.live())
        s, rows = request(book(s, 100399, 100400), "REDUCE", **terms)
        self.assertEqual(rows[0]["kind"], "APPROVED")
        self.assertEqual(s.live()[0].status, "RESTING")
        self.assertEqual(s.account.qty, D("0.02"))

    def test_takeover_cannot_reuse_legacy_book_after_trade_gap(self):
        leg = dict(execution="GTC", limit_px="100890", qty="0.01")
        for policy in (3, 4):
            s = gap(gap(book(opened(policy=policy), 100900, 100901)), False)
            s, _ = trade(s, "BUY", "100400", "0.001")
            s = _unpack(_pack(s))
            original = _pack(s.plan)
            for action, fields in (("REDUCE", leg), ("MANAGE", dict(
                    plan_id=s.plan.plan_id, reduce=[leg]))):
                s, rows = request(s, action, position_policy=5, **fields)
                self.assertEqual(rows[0]["reason"], "STALE_BOOK")
                self.assertEqual(_pack(s.plan), original)
                self.assertEqual(s.account.qty, D("0.02"))
            s, rows = request(book(s, 100399, 100400), "REDUCE", position_policy=5, **leg)
            self.assertEqual(rows[0]["kind"], "APPROVED")
            self.assertEqual(s.plan.position_policy, 5)
            self.assertTrue(s.live()[0].position_bound)
            # Later, ordinary prints do not re-arm the one-time transition.
            s, _ = trade(s, "BUY", "100398", "0.001")
            s, rows = request(s, "REDUCE", position_policy=5, **leg)
            self.assertEqual(rows[0]["kind"], "APPROVED")

    def test_legacy_takeover_allows_ioc_trim_without_releasing_stale_book(self):
        s = gap(gap(book(opened(policy=4), 100900, 100901)), False)
        s, _ = trade(s, "BUY", "100400", "0.001")
        s, rows = request(s, "REDUCE", execution="IOC", limit_px="99990",
                          position_policy=5, qty="0.005")
        self.assertEqual(rows[0]["kind"], "APPROVED")
        self.assertEqual(s.account.qty, D("0.015"))
        self.assertEqual(s.plan.exit_book_after_ms, s.trade_ms)
        s, rows = request(_unpack(_pack(s)), "REDUCE", execution="GTC", limit_px="100890",
                          position_policy=5, qty="0.01")
        self.assertEqual(rows[0]["reason"], "STALE_BOOK")
        self.assertIsNone(book(s, 100399, 100400).plan.exit_book_after_ms)

    def test_reprice_does_not_cancel_paused_target_and_take_from_old_book(self):
        s = book(opened(take_profit=dict(limit_px="101000")), 100900, 100901)
        s = gap(gap(s), False)
        s, _ = trade(s, "BUY", "100400", "0.001")
        tp, = s.live()
        for terms in ({}, {"rest_ttl_ms": 30000}):
            s, rows = request(s, "MANAGE", position_policy=5, plan_id=s.plan.plan_id,
                              replace=[dict(order_id=tp.order_id, execution="GTC", limit_px="100890", **terms)])
            self.assertEqual(rows[0]["reason"], "STALE_BOOK")
            s, _ = send(s, "Clock", {}, delta=s.config.cancel_latency_ms)
            self.assertEqual(s.live(), [tp])
            self.assertEqual(s.account.qty, D("0.02"))
            self.assertEqual(s.plan.stop, 99000)

    def test_partial_market_trim_resizes_full_target_and_stop_preempts_it(self):
        s = opened(take_profit=dict(limit_px="101000"))
        s, _ = request(s, "REDUCE", execution="IOC", qty="0.005", position_policy=5, limit_px="99990")
        s, _ = send(s, "Clock", {}, delta=s.config.cancel_latency_ms)
        (tp,) = s.live()
        self.assertEqual((s.account.qty, tp.remaining, tp.ttl), (D("0.015"), D("0.015"), 0))
        s = market(gap(s), 98900)
        s, _ = send(s, "Clock", {}, delta=s.config.cancel_latency_ms)
        self.assertFalse(s.account.qty or s.live() or s.plan or s.queues)
        self.assertEqual(s.rounds[-1]["reason"], "STOP")

    def test_short_target_does_not_resurrect_after_market_close(self):
        s, _ = request(flat(short=True), "OPEN", execution="IOC", direction="SHORT",
                       qty="0.02", limit_px="100000", position_policy=5, complete_entry=True,
                       plan=plan(take_profit=dict(limit_px="99000")) | dict(stop_mark_px="101000"))
        s = gap(s)
        s, _ = request(s, "CLOSE", execution="IOC", qty="0.02", position_policy=5, limit_px="100010")
        s = market(gap(s, False), 99000, short=True)
        s, _ = send(s, "Clock", {}, delta=s.config.cancel_latency_ms)
        self.assertFalse(s.live() or s.plan or s.queues or s.account.qty)
        self.assertEqual([f["role"] for f in s.fills], ["taker", "taker"])

    def test_pending_attached_targets_return_to_plan_until_quotes_recover(self):
        for terms in (dict(take_profit=dict(limit_px="101000")),
                      dict(take_profits=[dict(limit_px="101000", qty="0.02")])):
            with self.subTest(terms=terms):
                s, _ = send(opened(latency=100, **terms), "Clock", {}, delta=100)
                self.assertEqual(s.live()[0].status, "PENDING")
                s = gap(s)
                self.assertFalse(s.live())
                s, _ = send(s, "Clock", {}, delta=5000)
                s = market(gap(s, False), 100500)
                s, _ = send(s, "Clock", {}, delta=100)
                (tp,) = s.live()
                self.assertEqual((tp.remaining, tp.status, tp.ttl), (s.account.qty, "RESTING", 0))
                self.assertEqual(len(s.fills), 1)

    def test_deferred_ladder_waits_for_the_stop_check_before_reactivation(self):
        s = opened(latency=100, take_profits=[dict(limit_px="101000", qty="0.02")])
        s, _ = send(s, "Clock", {}, delta=100)
        s, _ = send(gap(s), "Clock", {}, delta=5000)
        s = book(gap(s, False), 98900, 98901)
        self.assertFalse(s.live())
        s, _ = send(s, "Mark", dict(mark="98900"))
        s, _ = send(s, "Clock", {}, delta=100)
        self.assertEqual(s.rounds[-1]["reason"], "STOP")
        self.assertFalse(s.live() or s.plan or s.account.qty)
        self.assertEqual(sum(o.origin == "TP_LADDER" for o in s.orders.values()), 1)

    def test_fast_reconnect_cannot_take_against_the_pre_gap_book(self):
        for terms in (dict(take_profit=dict(limit_px="101000")),
                      dict(take_profits=[dict(limit_px="101000", qty="0.02")])):
            with self.subTest(terms=terms):
                s, _ = send(opened(latency=100, **terms), "Clock", {}, delta=100)
                s = book(s, 101000, 101001)
                s = gap(gap(s), False)
                s, _ = send(s, "Clock", {}, delta=200)
                self.assertFalse(s.live())
                self.assertEqual(s.account.qty, D("0.02"))
                s = book(s, 99999, 100000)
                s, _ = send(s, "Clock", {}, delta=100)
                self.assertEqual(s.live()[0].status, "RESTING")
                self.assertEqual(len(s.fills), 1)

    def test_attached_order_can_take_at_its_limit_when_book_moves_during_arrival(self):
        s, _ = send(opened(latency=100, take_profit=dict(limit_px="101000")), "Clock", {}, delta=100)
        s = book(s, 101000, 101001, "0.005")
        s, _ = send(s, "Clock", {}, delta=100)
        (tp,) = s.live()
        self.assertEqual((tp.status, tp.remaining, tp.ttl), ("PARTIAL", D("0.015"), 0))
        self.assertEqual((s.fills[-1]["role"], s.fills[-1]["px"]), ("taker", 101000))

    def test_conditional_open_expiry_does_not_apply_to_its_profit_target(self):
        s, _ = tick(None, 1000, ("Init", payload("aggressive")),
                    ("Mark", dict(mark="100000")), quote(1000, 99999, 100001), print_at(1000, 100000))
        s, _ = request(s, "OPEN", execution="IOC", direction="LONG", qty="0.02",
                       limit_px="100100", position_policy=5, complete_entry=True,
                       plan=plan(take_profit=dict(limit_px="101000")),
                       trigger=dict(operator=">=", value="100050", ttl_ms=60000))
        self.assertTrue(s.live()[0].awaiting_trigger)
        s, _ = tick(s, 1010, print_at(1010, 100050))
        s, _ = tick(s, 1110, quote(1110, 100049, 100050))
        s, _ = tick(s, 65000)
        (tp,) = s.live()
        self.assertTrue(tp.position_bound)
        self.assertEqual(s.account.qty, tp.remaining)

    def test_compact_store_restart_does_not_duplicate_target_or_fill_in_gap(self):
        case = recovery.RecoveryGapTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.payload = payload("aggressive")
        case.start()
        case.submit(position_policy=5, complete_entry=True,
                    plan=plan(take_profit=dict(limit_px="49000")) | dict(stop_mark_px="47500"))
        case.tick(205)
        (tp,) = case.db.state.live()
        case.resume(8 * 3600_000)
        case.tick(8 * 3600_000)
        self.assertEqual(case.db.state.live()[0].reason, "QUEUE_PAUSED")
        self.assertFalse(case.db.state.queues)
        case.tick(8 * 3600_000 + 1, "Gap", dict(stream="Trade", active=False))
        case.tick(8 * 3600_000 + 2, "Mark", dict(mark="48999"))
        case.tick(8 * 3600_000 + 3, "Book", quote(1, 48999, 49000)[1])
        self.assertEqual([o.order_id for o in case.db.state.live()], [tp.order_id])
        self.assertEqual(len(case.db.state.fills), 1)
        self.assertEqual(sum(map(len, case.db.state.queues.values())), 1)
        self.assertTrue(case.db.verify())
