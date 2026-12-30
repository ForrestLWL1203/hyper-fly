"""An approved active reduction disarms increases, a passive TP only on its first fill."""

from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.store import Store
from tests.test_execution_plan import WithTargets
from tests.test_gtc_matching import Crossing


class SlowCancel(Crossing):
    """Make an exit arrive *before* the venue can confirm cancellations."""

    def tick(self, when, *items):
        if not self.s:
            items = (("Init", dict(items[0][1], cancel_latency_ms=250)),)
        return super().tick(when, *items)

    def command(self, when, action, **fields):
        if action == "OPEN":
            fields["position_policy"] = 1
        return super().command(when, action, **fields)


def resting(p, *, policy=False):
    p.quote(1200)
    p.command(
        1250, "ADD", execution="ALO", qty="0.002", limit_px="100001" if p.short else "99999",
        rest_ttl_ms=1500,
        on_expiry=dict(action="IOC_REMAINDER", until_ms=5000,
                       limit_px="99999" if p.short else "100001"),
        **({"position_policy": 1} if policy else {}),
    )
    p.tick(1350)
    return p


def target(p, execution="ALO"):
    p.command(1400, "REDUCE", execution=execution, limit_px="100001", qty="0.005", rest_ttl_ms=500)
    p.tick(1500)


class ReducePriorityTests(TestCase):
    def test_primary_remainder_and_add_disarmed_before_exit_without_waiting_for_ack(self):
        p = resting(SlowCancel("0.008"))
        self.assertEqual(p.s.plan.position_policy, 1)
        self.assertEqual(p.order.status, "PARTIAL")
        p.quote(1400, bid=100080, ask=100081)
        p.command(1450, "REDUCE", execution="IOC", limit_px="100080", qty="0.003",
                  release_reductions=True)
        self.assertEqual([p.order.status, p.s.orders["add"].status], ["CANCEL_PENDING"] * 2)
        self.assertIsNone(p.s.orders["add"].fallback_px)
        p.tick(1550)
        self.assertEqual(p.s.account.qty, D("0.005"))
        self.assertEqual(p.s.orders["add"].status, "CANCEL_PENDING")
        p.tick(31500)
        self.assertFalse(p.s.live() or p.chasers)
        self.assertEqual(p.s.account.qty, D("0.005"))
        self.assertEqual(p.s.plan.stop, 99000)

    def test_ioc_and_marketable_gtc_disarm_non_crossing_add_for_both_sides(self):
        for short in (False, True):
            for execution in ("IOC", "GTC"):
                with self.subTest(short=short, execution=execution):
                    p = resting(Crossing("1", short=short))
                    bid = 99919 if short else 100080
                    p.quote(1400, bid=bid, ask=bid + 1, size="0.001")
                    p.command(1450, "REDUCE", position_policy=1, execution=execution, qty="0.003",
                              limit_px=str(bid + int(short)),
                              **({"rest_ttl_ms": 2000} if execution == "GTC" else {}))
                    self.assertEqual(p.s.orders["add"].status, "CANCEL_PENDING")
                    p.tick(1550)
                    self.assertEqual(p.s.orders["reduce"].filled, D("0.001"))
                    self.assertEqual(abs(p.s.account.qty), D("0.019"))
                    self.assertEqual(p.s.orders["add"].status, "CANCELED")

    def test_passive_tp_can_expire_unfilled_and_only_its_first_fill_cancels_add(self):
        for execution in ("ALO", "GTC"):
            for fill in (False, True):
                with self.subTest(execution=execution, fill=fill):
                    p = resting(Crossing("1"), policy=True)
                    target(p, execution)
                    self.assertEqual(p.s.orders["add"].status, "RESTING")
                    if fill:
                        p.fill(1600, "0.001", "100002", aggressor="BUY")
                        self.assertEqual(p.s.orders["reduce"].status, "PARTIAL")
                        self.assertEqual(p.s.orders["add"].status, "CANCEL_PENDING")
                    p.tick(2030)
                    self.assertEqual(p.s.orders["add"].status, "CANCELED" if fill else "RESTING")
                    self.assertEqual(p.s.account.qty, D("0.019" if fill else "0.020"))

    def test_attached_target_cancels_add_but_keeps_the_rest_of_the_ladder(self):
        p = resting(WithTargets("1"), policy=True)
        p.quote(1400, ask=100600)
        p.fill(1500, "0.002", "100301", aggressor="BUY")
        p.tick(1530)
        self.assertEqual(p.s.orders["add"].status, "CANCELED")
        self.assertEqual([(o.limit_px, o.remaining) for o in p.s.live()],
                         [(100300, D("0.008")), (100500, D("0.010"))])
        self.assertEqual(p.s.account.qty, D("0.018"))
        self.assertEqual(p.s.plan.stop, 99000)

    def test_rejection_leaves_authority_intact_but_approved_ioc_with_no_fill_revokes_it(self):
        for rejected in (True, False):
            with self.subTest(rejected=rejected):
                p = resting(Crossing("1"))
                rows = p.command(1450, "REDUCE", position_policy=1, execution="IOC", limit_px="100200",
                                 qty="0.03" if rejected else "0.003")
                self.assertEqual(rows[0]["kind"], "REJECTED" if rejected else "APPROVED")
                p.tick(1550)
                self.assertEqual(p.s.plan.position_policy, int(not rejected))
                self.assertEqual(p.s.orders["add"].status, "RESTING" if rejected else "CANCELED")
                self.assertEqual(p.s.orders["add"].fallback_px is not None, rejected)
                self.assertEqual(p.s.account.qty, D("0.02"))

    def test_fill_in_cancel_race_is_booked_once_and_protection_covers_the_remainder(self):
        p = resting(Crossing("1"), policy=True)
        p.quote(1400, bid=100080, ask=100081)
        p.command(1450, "REDUCE", execution="IOC", qty="0.003", limit_px="100080")
        p.fill(1460, "0.001", "99998")
        p.quote(1470, bid=100080, ask=100081)
        p.tick(1550)
        self.assertEqual(p.s.orders["add"].filled, D("0.001"))
        self.assertEqual(p.s.orders["add"].canceled, D("0.001"))
        self.assertEqual(p.s.account.qty, D("0.018"))
        p.quote(1600, bid=98999, ask=99001, mark=99000)
        p.tick(1800)
        self.assertEqual(p.s.account.qty, 0)
        self.assertEqual(p.s.fills[-1]["qty"], D("0.018"))

    def test_expiring_add_cannot_chase_before_or_after_its_cancellation_ack(self):
        # The add expires at 2850. At 2880 its IOC child can be approved, due at 2980.
        for at in (2860, 2890):
            with self.subTest(at=at):
                p = resting(Crossing("1"), policy=True)
                p.quote(2800, mark=99999)
                p.tick(at - 1)
                if at < 2880:
                    self.assertEqual(p.s.orders["add"].status, "CANCEL_PENDING")
                    self.assertIsNotNone(p.s.orders["add"].fallback_px)
                else:
                    self.assertEqual(p.s.orders["add~ioc"].status, "PENDING")
                p.command(at, "REDUCE", execution="IOC", release_reductions=True,
                          qty="0.002", limit_px="99999")
                p.tick(3050)
                self.assertFalse(any(o.active or o.filled for o in p.chasers))
                self.assertEqual(p.s.account.qty, D("0.018"))

    def test_pending_reprice_is_aborted_if_passive_exit_fills_during_cancel(self):
        p = resting(Crossing("1"))
        target(p)
        p.command(1550, "MANAGE", position_policy=1, plan_id="plan", replace=[
            dict(order_id="add", execution="GTC", limit_px="99800", rest_ttl_ms=1000)
        ])
        self.assertTrue(p.s.plan.adjustment)
        p.fill(1560, "0.001", "100002", aggressor="BUY")
        self.assertIsNone(p.s.plan.adjustment)
        p.quote(1570)
        p.tick(1700)
        self.assertFalse(any(o.parent == "add" or not o.reduce_only for o in p.s.live()))
        self.assertEqual(p.s.account.qty, D("0.019"))

    def test_mixed_active_reduction_and_add_are_rejected_atomically(self):
        for execution in ("IOC", "GTC"):
            with self.subTest(execution=execution):
                p = resting(Crossing("1"))
                p.quote(1400, bid=100080, ask=100081)
                exit_leg = dict(qty="0.002", limit_px="100080", execution=execution)
                if execution == "GTC":
                    exit_leg["rest_ttl_ms"] = 1500
                rows = p.command(
                    1450, "MANAGE", position_policy=1, plan_id="plan", stop_mark_px="99500",
                    add=[dict(execution="ALO", qty="0.001", limit_px="99800", rest_ttl_ms=1500)],
                    reduce=[exit_leg],
                )
                self.assertEqual(rows[0]["reason"], "MIXED_EXIT_INCREASE")
                self.assertEqual(p.s.plan.stop, 99000)
                self.assertEqual(p.s.plan.position_policy, 0)
                self.assertEqual([o.order_id for o in p.s.live()], ["add"])
                self.assertEqual(p.s.orders["add"].status, "RESTING")

    def test_explicit_cancel_with_ioc_does_not_abort_its_own_exit_at_ack(self):
        p = resting(Crossing("1"))
        p.quote(1400, bid=100080, ask=100081)
        p.command(1450, "MANAGE", position_policy=1, plan_id="plan", cancel=["add"],
                  reduce=[dict(execution="IOC", qty="0.002", limit_px="100080")])
        p.tick(1600)
        self.assertEqual(p.s.orders["add"].status, "CANCELED")
        self.assertEqual(p.s.account.qty, D("0.018"))
        self.assertFalse(p.s.live() or p.s.plan.adjustment)

    def test_old_and_opted_in_rounds_keep_distinct_behavior_on_replay(self):
        for version in (0, 1):
            with self.subTest(version=version):
                p = resting(Crossing("1"))
                p.quote(1400, bid=100080, ask=100081)
                p.command(1450, "CLOSE", execution="GTC", qty="0.020", limit_px="100080",
                          rest_ttl_ms=1000, **({"position_policy": 1} if version else {}))
                path = Path(self.enterContext(TemporaryDirectory())) / "ledger.sqlite"
                with Store(path) as db:
                    for group in p.groups:
                        db.apply_group(group)
                with Store(path) as db:
                    self.assertTrue(db.verify())
                    self.assertEqual(db.state.plan.position_policy, version)
                    self.assertEqual(db.state.orders["add"].status, "CANCEL_PENDING" if version else "RESTING")
