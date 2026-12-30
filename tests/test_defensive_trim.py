"""A discretionary mark trigger can reduce, never reverse or rearm a position."""

from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.execution_plan import restore_room
from fly.review.evidence import _fills
from fly.review.rounds import summarize_rounds
from fly.store import Store, _pack, _unpack
from tests.test_ai_exit import request
from tests.test_execution_plan import price
from tests.test_gtc_matching import Crossing


def trim(px=99500, qty="0.008"):
    return dict(mark_px=str(px), qty=qty)


def triggered_orders(s):
    return [o for o in s.orders.values() if o.usage == "DEFENSIVE_TRIM"]


def arm(p, **extra):
    return p.command(1200, "MANAGE", plan_id="plan", trim=trim(), **extra)


class TrimTests(TestCase):
    def test_only_a_strict_partial_between_stop_and_mark_may_be_armed(self):
        p = Crossing("1")
        s = p.s
        for leg, reason in (
            (trim(99000), "INVALID_TRIM"), (trim(100000), "INVALID_TRIM"),
            (trim(100010), "INVALID_TRIM"), (trim(qty="0.02"), "INVALID_TRIM"),
            (trim(qty="0.021"), "INVALID_TRIM"), (trim(qty="0.001001"), "SIZE_PRECISION"),
            (trim("99500.1"), "PRICE_PRECISION"),
        ):
            with self.subTest(leg=leg):
                current, log = request(s, "MANAGE", plan_id="plan", trim=leg,
                                       stop_mark_px="99100", reduce=[price(101000)])
                self.assertEqual(log[0]["reason"], reason)
                self.assertFalse(current.live() or current.plan.trim)
                self.assertEqual(current.plan.stop, 99000)
        for leg in ([], {}, trim(qty="0"), trim(qty=1), dict(trim(), triggered=True)):
            with self.subTest(leg=leg), self.assertRaises(ValueError):
                request(s, "MANAGE", plan_id="plan", trim=leg)
        with self.assertRaises(ValueError):
            request(s, "ADD", **price(99800), trim=trim())
        p.tick(1300, ("Gap", dict(active=True, stream="Mark")))
        _, log = request(p.s, "MANAGE", plan_id="plan", trim=trim())
        self.assertEqual(log[0]["reason"], "STALE_MARK")

    def test_omission_replacement_cancel_and_stop_tightening(self):
        p = Crossing("1")
        self.assertNotIn('"trim"', _pack(p.s.plan))
        self.assertIsNone(_unpack(_pack(p.s.plan)).trim)
        self.assertIn("TRIM_ARMED", [r["kind"] for r in arm(p)])
        s, _ = request(p.s, "MANAGE", plan_id="plan", stop_mark_px="99100")
        self.assertEqual(s.plan.trim["mark_px"], "99500")
        s, _ = request(s, "MANAGE", plan_id="plan", trim=trim(99400, "0.002"))
        self.assertEqual(s.plan.trim["qty"], "0.002")
        for action, change in (("PROTECT", dict(stop_mark_px="99400")),
                               ("MANAGE", dict(plan_id="plan", trim=None))):
            after, rows = request(s, action, **change)
            self.assertIsNone(after.plan.trim)
            self.assertIn("TRIM_CLEARED", [r["kind"] for r in rows])
        invalid, rows = request(s, "MANAGE", plan_id="plan", trim=trim(99700),
                                stop_mark_px="99600", reduce=[price(101000, "0.03")])
        self.assertEqual(rows[0]["reason"], "REDUCE_LIMIT")
        self.assertEqual(invalid.plan, s.plan)

    def test_both_sides_profit_or_loss_execute_once_then_stop_covers_remainder(self):
        for short in (False, True):
            for profit in (False, True):
                with self.subTest(short=short, profit=profit):
                    p = Crossing("1", short=short)
                    side = -1 if short else 1
                    px = 100000 + side * (500 if profit else -500)
                    p.quote(1150, mark=px + side * 500)
                    p.command(1200, "MANAGE", plan_id="plan", trim=trim(px))
                    p.quote(1300, mark=px, bid=px - 1, ask=px + 1)
                    self.assertTrue(p.s.plan.trim_pending)
                    p.tick(1399)
                    self.assertEqual(len(p.s.fills), 1)
                    p.tick(1400)
                    self.assertIsNone(p.s.plan.trim)
                    p.quote(1500, mark=px, bid=px - 1, ask=px + 1)
                    p.tick(1600)
                    (order,) = triggered_orders(p.s)
                    self.assertEqual((order.action, order.origin, order.execution), ("REDUCE", "GUARD", "IOC"))
                    self.assertEqual(order.decision_id, "decision-manage")
                    self.assertEqual(order.filled, D("0.008"))
                    self.assertEqual(restore_room(p.s), order.filled)
                    self.assertEqual(p.s.account.realized > 0, profit)
                    self.assertEqual(p.s.account.qty, side * D("0.012"))
                    self.assertEqual(p.s.fills[-1]["fee"], order.filled * (px - side) * p.s.config.taker_rate)
                    stop = 100000 - side * 1000
                    self.assertEqual(p.s.plan.stop, stop)
                    p.quote(1700, mark=stop, bid=stop - 1, ask=stop + 1)
                    p.tick(1800)
                    self.assertEqual(p.s.fills[-1]["qty"], D("0.012"))
                    self.assertEqual(p.s.rounds[0]["reason"], "STOP")
                    self.assertFalse(p.s.account.qty)

    def test_partial_depth_retries_on_new_book_only_and_survives_reopen(self):
        p = Crossing("1")
        arm(p)
        p.tick(1300, ("Mark", dict(mark="99500")), ("Book", dict(
            book_id="thin", bids=[["99499", "0.003"], ["98000", "1"]], asks=[["99501", "1"]])))
        p.tick(1400)
        self.assertEqual(D(p.s.plan.trim["qty"]), D("0.005"))
        self.assertEqual(p.s.plan.trim["original_qty"], "0.008")
        self.assertEqual(p.s.plan.trim["filled_qty"], "0.003")
        p.tick(1450, ("Mark", dict(mark="99600")))
        p.tick(1600)
        self.assertNotIn("GUARD/trim", p.s.timers)
        self.assertEqual(len(triggered_orders(p.s)), 1)
        path = Path(self.enterContext(TemporaryDirectory())) / "trim.sqlite"
        with Store(path) as db:
            for group in p.groups:
                db.apply_group(group)
        p.quote(1700)
        p.tick(1800)
        with Store(path) as db:
            self.assertTrue(db.verify())
            for group in p.groups[-2:]:
                db.apply_group(group)
            db.apply_group(p.groups[-1])
            self.assertTrue(db.verify())
            self.assertEqual(db.state.account, p.s.account)
            self.assertEqual(db.state.account.qty, D("0.012"))
            self.assertEqual([o.filled for o in triggered_orders(db.state)], [D("0.003"), D("0.005")])
            self.assertIsNone(db.state.plan.trim)
            ordered, filled, _ = _fills(db.state)
            self.assertEqual(ordered["decision-manage"], D("0.008"))
            self.assertEqual(filled["decision-manage"], D("0.008"))
            summary, = summarize_rounds(db.state, [], start_ms=0, end_ms=1801, excursions={})
            self.assertEqual(summary["reduce_count"], 1)

    def test_stop_manual_and_market_close_preempt_pending_trim(self):
        for method in ("STOP", "MANUAL_CLOSE", "CLOSE"):
            with self.subTest(method=method):
                p = Crossing("1")
                arm(p)
                p.quote(1300, mark=99500)
                if method == "STOP":
                    p.quote(1350, mark=99000, bid=98999, ask=99001)
                elif method == "MANUAL_CLOSE":
                    p.tick(1350, ("Control", dict(action=method, plan_id="plan", account_version=p.s.version)))
                else:
                    p.command(1350, "CLOSE", qty="0.02", execution="IOC", limit_px="99000")
                p.tick(1400)
                self.assertEqual(len(p.s.fills), 1)
                p.tick(1450)
                self.assertEqual(p.s.account.qty, 0)
                self.assertEqual(p.s.fills[-1]["qty"], D("0.02"))
                self.assertFalse(triggered_orders(p.s))

    def test_exposure_correction_preempts_then_counts_toward_trim(self):
        p = Crossing("1")
        arm(p)
        p.quote(1300, mark=99500, bid=99499, ask=99501)
        # Synthetic funding shock forces the hard exposure band mid-flight.
        p.tick(1350, ("FundingSettled", dict(settlement_ms=1350, oracle_px="100000", rate="2.325")))
        self.assertEqual(p.s.band, "HARD")
        self.assertNotIn("GUARD/trim", p.s.timers)
        p.tick(1450)
        self.assertEqual(p.s.orders[p.s.fills[-1]["order_id"]].usage, "EXPOSURE_CORRECTION")
        self.assertEqual(D(p.s.plan.trim["qty"]), D("0.008") - p.s.fills[-1]["qty"])
        self.assertEqual(p.s.plan.trim["filled_qty"], "0")
        p.tick(1550)
        self.assertEqual(p.s.account.qty, D("0.012"))
        self.assertEqual(restore_room(p.s), triggered_orders(p.s)[0].filled)
        self.assertIsNone(p.s.plan.trim)

    def test_in_transit_quote_refresh_does_not_restart_latency(self):
        p = Crossing("1")
        arm(p)
        p.quote(1300, mark=99500, bid=99499, ask=99501)
        p.fill(1320, "0.001", "99499", aggressor="SELL")
        self.assertIsNone(p.s.book)
        p.quote(1350, mark=99490, bid=99489, ask=99491)
        p.tick(1400)
        self.assertEqual(p.s.account.qty, D("0.012"))
        self.assertEqual(p.s.fills[-1]["px"], 99489)

    def test_trigger_and_stop_preserve_independent_mark_evidence(self):
        p = Crossing("1")
        arm(p)
        p.tick(1300, ("Mark", dict(mark="99500")))
        p.tick(1350, ("Mark", dict(mark="99800")))
        first = next(row for row in p.tick(1400) if row["kind"] == "PROTECTION")
        self.assertTrue(first["uncertain_quote"])
        self.assertEqual(first["trigger_mark"], 99500)
        self.assertIsNone(p.s.plan.trigger_mark)
        p.quote(1500, mark=99000, bid=98999, ask=99001)
        stop = next(row for row in p.tick(1600) if row["kind"] == "PROTECTION")
        self.assertEqual(stop["trigger_mark"], 99000)
        self.assertFalse(stop["uncertain_quote"])

    def test_stale_book_and_mismatched_receipt_defer_until_confirmed(self):
        p = Crossing("1")
        arm(p)
        p.tick(1220, ("Control", dict(action="MODEL_OFFLINE")))
        p.tick(1250, ("Gap", dict(active=True, stream="Book")))
        p.tick(1300, ("Mark", dict(mark="99500")))
        self.assertTrue(p.s.plan.trim_pending)
        p.tick(1500, ("Receipt", dict(order_id="open/a", cumulative_qty="0.015")))
        p.quote(1600)
        p.tick(1800)
        self.assertFalse(triggered_orders(p.s))
        p.tick(1900, ("Receipt", dict(order_id="open/a", cumulative_qty="0.02")))
        p.tick(2000)
        self.assertEqual(p.s.account.qty, D("0.012"))

    def test_trigger_revokes_increases_and_cancel_replacement_authority(self):
        p = Crossing("1")
        p.command(1150, "ADD", **price(99800))
        p.tick(1250)
        p.command(1300, "MANAGE", plan_id="plan", trim=trim(), cancel=["add"], add=[price(99600)])
        self.assertTrue(p.s.plan.adjustment)
        p.quote(1310, mark=99500)
        self.assertIsNone(p.s.plan.adjustment)
        self.assertTrue(p.s.plan.trim_pending)
        for action, fields in (("MANAGE", dict(trim=None, plan_id="plan")), ("ADD", price(99200))):
            _, rows = request(p.s, action, **fields)
            self.assertEqual(rows[0]["reason"], "TRIM_PENDING")
        p.tick(1500)
        self.assertFalse(p.s.live())
        self.assertEqual(p.s.account.qty, D("0.012"))
        self.assertEqual(sum(o.action == "ADD" for o in p.s.orders.values()), 1)

    def test_pending_entry_completion_is_revoked_on_trigger(self):
        p = Crossing()
        p.command(1200, "MANAGE", plan_id="plan", trim=trim(qty="0.001"))
        p.quote(1300, mark=99500)
        self.assertEqual(p.order.reason, "TRIM_TRIGGERED")
        p.tick(1400)
        p.tick(32000)
        self.assertFalse(p.chasers)
        self.assertEqual(p.s.account.qty, D("0.003"))

    def test_other_fills_count_towards_authorization_and_surviving_targets_fit(self):
        for qty in ("0.003", "0.008"):
            with self.subTest(qty=qty):
                p = Crossing("1")
                arm(p, reduce=[price(101000, "0.01"), price(102000, "0.01")])
                p.tick(1300)
                p.quote(1400, mark=99500, ask=103000)
                p.fill(1420, qty, "101001", aggressor="BUY")
                p.quote(1430, mark=99500)
                p.tick(1700)
                self.assertEqual(p.s.account.qty, D("0.012"))
                self.assertEqual(sum(o.filled for o in triggered_orders(p.s)), D("0.008") - D(qty))
                self.assertLessEqual(sum(o.remaining for o in p.s.live()), p.s.account.qty)
                self.assertIsNone(p.s.plan.trim)
