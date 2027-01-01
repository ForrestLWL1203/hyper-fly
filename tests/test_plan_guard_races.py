"""A held plan can lose its authority while earlier orders are in flight."""

from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.store import Store
from tests.test_ai_exit import request
from tests.test_entry_completion import ACK, ARRIVE, DUE, FIRST, Paper
from tests.test_execution_plan import WithTargets, price, replace
from tests.test_gtc_matching import Crossing


class PlanGuardRaceTests(TestCase):
    def freeze(self, p, when, validity):
        p.command(when, "WAIT", plan_id=p.s.plan.plan_id, plan_state=validity)
        self.assertEqual(p.s.plan.validity, validity)

    def test_partial_entry_cannot_complete_before_or_after_ioc_is_created(self):
        for validity in ("unknown", "invalid"):
            for when, status in ((DUE, "PARTIAL"), (ACK, "CANCEL_PENDING"), (ARRIVE, "CANCELED")):
                with self.subTest(validity=validity, when=when):
                    p = Paper()
                    p.fill(FIRST, "0.005")
                    p.tick(when - 1)
                    self.assertEqual(p.order.status, status)
                    if when == ARRIVE:
                        self.assertEqual([o.status for o in p.chasers], ["PENDING"])
                    self.freeze(p, when, validity)
                    p.tick(ARRIVE + 100)
                    self.assertEqual(len(p.chasers), int(when == ARRIVE))
                    self.assertFalse(p.s.live())
                    self.assertEqual(p.s.account.qty, D("0.005"))
                    self.assertEqual(p.s.plan.stop, 99000)

    def test_racing_fill_at_cancel_ack_survives_restart_and_stop_covers_actual_inventory(self):
        for validity in ("unknown", "invalid"):
            for short in (False, True):
                with self.subTest(validity=validity, short=short), TemporaryDirectory() as tmp:
                    p = Crossing(short=short)
                    self.assertEqual(p.order.filled, D("0.004"))
                    self.freeze(p, 1150, validity)
                    self.assertEqual(p.order.status, "CANCEL_PENDING")
                    path = Path(tmp) / "guard.sqlite"
                    with Store(path) as db:
                        for group in p.groups:
                            db.apply_group(group)
                    resume_at = len(p.groups)
                    # A maker print at the cancel deadline precedes the ACK.
                    p.fill(1180, "0.003")
                    self.assertEqual(p.order.filled, D("0.007"))
                    self.assertEqual(p.order.status, "CANCELED")
                    stop = 101000 if short else 99000
                    p.quote(1190, mark=stop, bid=stop - 1, ask=stop + 1)
                    p.tick(1290)
                    with Store(path) as db:
                        self.assertEqual(db.state.plan.validity, validity)
                        for group in p.groups[resume_at:]:
                            db.apply_group(group)
                        self.assertTrue(db.verify())
                        state = db.state
                        self.assertEqual(state.fills, p.s.fills)
                        self.assertEqual(state.fills[-1]["qty"], D("0.007"))
                        self.assertEqual(state.account.qty, 0)
                        self.assertEqual([r["reason"] for r in state.rounds], ["STOP"])

    def test_reconciliation_cannot_revive_expired_add_remainder(self):
        for validity in ("unknown", "invalid"):
            with self.subTest(validity=validity):
                p = Crossing("1")
                p.quote(1200, bid=99949, ask=99951, mark=99950)
                fallback = dict(action="IOC_REMAINDER", limit_px="99951", until_ms=3000)
                p.command(1250, "ADD", execution="ALO", limit_px="99800", qty="0.002",
                          rest_ttl_ms=200, on_expiry=fallback)
                p.tick(1550)
                p.tick(1551, ("Receipt", dict(order_id=p.order.order_id, cumulative_qty="0.01")))
                p.tick(1580)
                self.assertEqual(p.s.orders["add"].status, "CANCELED")
                self.assertTrue(p.s.orders["add"].fallback_px)
                self.freeze(p, 1590, validity)
                p.tick(1600, ("Receipt", dict(order_id=p.order.order_id, cumulative_qty="0.02")))
                p.tick(1700)
                self.assertFalse(p.s.receipts or p.chasers)
                self.assertEqual(p.s.account.qty, D("0.02"))

    def test_pending_replan_aborts_increases_but_preserves_pure_exit_repricing(self):
        for validity in ("unknown", "invalid"):
            for kind in ("add", "mixed", "exit"):
                with self.subTest(validity=validity, kind=kind):
                    p = WithTargets("1")
                    p.tick(1200)
                    p.command(1250, "ADD", **price(99800))
                    p.tick(1350)
                    leg = replace("add", 99700) if kind == "add" else replace("~tp/plan/1", 100200)
                    extra = dict(add=[price(99600)]) if kind == "mixed" else {}
                    p.command(1400, "MANAGE", plan_id="plan", replace=[leg], **extra)
                    self.assertTrue(p.s.plan.adjustment)
                    self.freeze(p, 1410, validity)
                    self.assertEqual(bool(p.s.plan.adjustment), kind == "exit")
                    p.tick(1600)
                    self.assertIsNone(p.s.plan.adjustment)
                    self.assertTrue(all(o.reduce_only for o in p.s.live()))
                    self.assertIn(100500, [o.limit_px for o in p.s.live()])
                    self.assertEqual([o.limit_px for o in p.s.live() if o.parent],
                                     [100200] if kind == "exit" else [])
                    self.assertEqual(p.s.plan.stop, 99000)

    def test_revoking_with_explicit_cancel_still_tightens_stop_and_submits_exit(self):
        for validity in ("unknown", "invalid"):
            with self.subTest(validity=validity):
                p = Crossing("1")
                p.command(1250, "ADD", **price(99800))
                p.tick(1350)
                p.command(1400, "MANAGE", plan_id="plan", plan_state=validity,
                          cancel=["add"], stop_mark_px="99500", reduce=[price(100200)])
                self.assertEqual(p.s.plan.stop, 99500)
                self.assertEqual(p.s.plan.validity, validity)
                self.assertEqual(p.s.orders["add"].status, "CANCEL_PENDING")
                p.tick(1600)
                self.assertEqual([(o.action, o.limit_px) for o in p.s.live()], [("REDUCE", 100200)])
                self.assertEqual(p.s.plan.validity, validity)

    def test_fresh_authority_unlocks_only_after_successful_replan_activation(self):
        for intervening_fill in (False, True):
            with self.subTest(intervening_fill=intervening_fill):
                p = WithTargets("1")
                p.quote(1200, ask=100600)
                self.freeze(p, 1250, "unknown")
                p.command(1300, "MANAGE", plan_id="plan", plan_state="valid",
                          cancel=["~tp/plan/1"], add=[price(99800)])
                self.assertTrue(p.s.plan.adjustment)
                self.assertEqual(p.s.plan.validity, "unknown")
                if intervening_fill:
                    p.fill(1310, "0.003", "100301", aggressor="BUY")
                p.tick(1450)
                self.assertIsNone(p.s.plan.adjustment)
                self.assertEqual(p.s.account.qty, D("0.017" if intervening_fill else "0.02"))
                self.assertEqual(p.s.plan.validity, "unknown" if intervening_fill else "valid")
                self.assertEqual(any(o.action == "ADD" for o in p.s.live()), not intervening_fill)

    def test_fresh_validity_cannot_reprice_retired_add_on_legacy_position(self):
        p = Crossing("1")
        p.command(1250, "ADD", **price(99800))
        p.tick(1350)
        self.freeze(p, 1400, "unknown")
        self.assertEqual(p.s.orders["add"].status, "CANCEL_PENDING")
        p.s, records = request(p.s, "ADD", plan_id="plan", plan_state="valid", **price(99600))
        self.assertIn("REJECTED", [row["kind"] for row in records])
        self.assertEqual(p.s.plan.validity, "unknown")
        p.tick(1450)
        self.assertEqual(p.s.orders["add"].status, "CANCELED")
        state, records = request(p.s, "ADD", plan_id="plan", plan_state="valid",
                                 replaces_order_id="add", **price(99700))
        self.assertIn("REJECTED", [row["kind"] for row in records])
        self.assertEqual(state.plan.validity, "unknown")
        self.assertFalse(state.live())
        state, _ = request(state, "ADD", plan_id="plan", plan_state="valid", **price(99600))
        self.assertEqual(state.plan.validity, "valid")
        state, records = request(state, "ADD", plan_id="plan", plan_state="valid",
                                 replaces_order_id="add", **price(99700))
        self.assertIn("REJECTED", [row["kind"] for row in records])
        self.assertEqual([o.limit_px for o in state.live()], [99600])
