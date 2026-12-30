"""Order group limits and delayed cancellation races for position policy 2."""

from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.store import Store
from tests.test_execution_plan import price
from tests.test_reduce_priority import SlowCancel


def targets(*sizes, short=False, policy=2):
    p = SlowCancel("1", short=short)
    # Show the full price range once so maker fills have queue evidence.
    p.quote(1200, **({"bid": 96000} if short else {"ask": 104000}))
    step = -1000 if short else 1000
    p.tick(1300, ("Command", dict(
        action="MANAGE", command_id="targets", decision_id="targets", snapshot_id="book",
        account_version=p.s.version, config_version=p.s.config_version, valid_until_ms=5000,
        plan_id="plan", position_policy=policy,
        reduce=[price(100000 + i * step, qty) for i, qty in enumerate(sizes, 1)],
    )))
    p.tick(1400)
    p.quote(1450)
    return p


def submit(p, action, *sizes, policy=2, extra=None):
    legs = [dict(execution="IOC", limit_px="100001" if p.short else "99999", qty=q)
            for q in sizes]
    if extra:
        legs.append(extra)
    if action == "MANAGE":
        fields = dict(reduce=legs)
    else:
        fields = dict(batch_id="batch", legs=[dict(leg, intent_id=f"trim{i}")
                                              for i, leg in enumerate(legs)])
    return p.command(1500, action, plan_id="plan", position_policy=policy, **fields)


def children(p):
    return [o for o in p.s.orders.values() if o.reduce_only and o.execution == "IOC"]


def live_sizes(p):
    return [o.remaining for o in p.s.live() if o.command_id == "targets"]


class TrimRaceTests(TestCase):
    def test_whole_batch_reconciles_once_and_preserves_nearest_fitting_target(self):
        for action in ("REDUCE", "MANAGE"):
            for short in (False, True):
                with self.subTest(action=action, short=short):
                    p = targets("0.010", "0.006", "0.004", short=short)
                    rows = submit(p, action, "0.006", "0.005")
                    self.assertEqual(rows[0]["kind"], "APPROVED")
                    self.assertEqual([o.reduce_floor for o in children(p)], [D("0.009")] * 2)
                    self.assertEqual(live_sizes(p), [D("0.010"), D("0.006"), D("0.004")])
                    p.tick(1600)
                    self.assertEqual(abs(p.s.account.qty), D("0.009"))
                    # At the intermediate position of .014 a per-leg pass would
                    # wrongly cancel the middle target. It fits the final .009.
                    self.assertEqual([o.status for o in p.s.live()],
                                     ["CANCEL_PENDING", "RESTING", "CANCEL_PENDING"])
                    p.tick(1850)
                    self.assertEqual(live_sizes(p), [D("0.006")])
                    self.assertEqual(p.s.plan.stop, 101000 if short else 99000)

    def test_late_maker_fill_on_retiring_target_rechecks_retained_volume(self):
        p = targets("0.015", "0.005")
        submit(p, "MANAGE", "0.012")
        p.tick(1600)
        self.assertEqual(p.s.account.qty, D("0.008"))
        self.assertEqual([o.status for o in p.s.live()], ["CANCEL_PENDING", "RESTING"])
        p.fill(1650, "0.006", "101001", aggressor="BUY")
        self.assertEqual(p.s.account.qty, D("0.002"))
        p.tick(2200)
        self.assertFalse(p.s.live())
        self.assertEqual([f["qty"] for f in p.s.fills[1:]], [D("0.012"), D("0.006")])
        p.quote(2210, mark=99000, bid=98999, ask=99001)
        p.tick(2310)
        self.assertEqual(p.s.account.qty, 0)
        self.assertEqual(p.s.fills[-1]["qty"], D("0.002"))
        self.assertEqual(p.s.rounds[-1]["reason"], "STOP")

    def test_late_fill_and_empty_followup_ioc_at_one_timestamp_still_reconcile(self):
        p = targets("0.015", "0.005")
        submit(p, "MANAGE", "0.012")
        p.tick(1600)
        p.command(1610, "REDUCE", execution="IOC", limit_px="99999", qty="0.001",
                  position_policy=2)
        # The print invalidates the book just before the next IOC arrives.
        # Reconciliation must run even though the last child cannot fill.
        p.fill(1710, "0.006", "101001", aggressor="BUY")
        self.assertEqual(p.s.orders["reduce"].filled, 0)
        self.assertEqual(p.s.account.qty, D("0.002"))
        self.assertEqual([o.status for o in p.s.live()], ["CANCEL_PENDING"] * 2)
        p.tick(1960)
        self.assertFalse(p.s.live())

    def test_empty_last_leg_reconciles_only_actual_fills(self):
        for first_fills in (True, False):
            with self.subTest(first_fills=first_fills):
                p = targets("0.010", "0.006", "0.004")
                submit(p, "REDUCE", "0.006", "0.005")
                p.quote(1550, bid=99999 if first_fills else 99990, size="0.006")
                p.tick(1850)
                one, two = children(p)
                self.assertEqual((one.filled, two.filled), (D("0.006") if first_fills else 0, 0))
                self.assertEqual(two.reason, "IOC_REMAINDER")
                kept = [D("0.010"), D("0.004")] if first_fills else [
                    D("0.010"), D("0.006"), D("0.004")
                ]
                self.assertEqual(live_sizes(p), kept)
                self.assertEqual(abs(p.s.account.qty), sum(kept))

    def test_resting_fill_in_transit_counts_toward_shared_floor_after_restart(self):
        for amount, expected in (("0.003", ["0.004", "0.001"]),
                                 ("0.004", ["0.004", "0"]), ("0.008", ["0", "0"])):
            with self.subTest(maker=amount):
                p = targets("0.010", "0.006", "0.004")
                submit(p, "MANAGE", "0.004", "0.004")
                p.fill(1550, amount, "101001", aggressor="BUY")
                p.quote(1560)
                path = Path(self.enterContext(TemporaryDirectory())) / "pending.sqlite"
                with Store(path) as db:
                    for group in p.groups:
                        db.apply_group(group)
                p.tick(1600)
                p.tick(1850)
                self.assertEqual(p.s.account.qty, D("0.012"))
                self.assertEqual([o.qty for o in children(p)], [D("0.004")] * 2)
                self.assertEqual([o.filled for o in children(p)], list(map(D, expected)))
                self.assertLessEqual(sum(live_sizes(p)), abs(p.s.account.qty))
                with Store(path) as db:
                    floors = [o.reduce_floor for o in db.state.live() if o.execution == "IOC"]
                    self.assertEqual(floors, [D("0.012")] * 2)
                    for group in p.groups[-2:]:
                        db.apply_group(group)
                    self.assertTrue(db.verify())
                    self.assertEqual(db.state.orders, p.s.orders)
                    self.assertEqual(db.state.fills, p.s.fills)

    def test_mixed_group_cannot_spend_reserved_volume_or_cancel_targets(self):
        for action in ("MANAGE", "REDUCE"):
            with self.subTest(action=action):
                p = targets("0.010", "0.010")
                rows = submit(p, action, "0.003", extra=price(101500, "0.002"))
                self.assertEqual(rows[0]["reason"], "REDUCE_LIMIT")
                self.assertFalse(children(p))
                self.assertEqual([o.status for o in p.s.live()], ["RESTING", "RESTING"])

    def test_replacement_and_new_ioc_cannot_spend_one_cancellation_twice(self):
        p = targets("0.010", "0.010")
        old = p.s.live()[0].order_id
        replace = dict(order_id=old, execution="GTC", limit_px="101100", rest_ttl_ms=5000)
        rows = p.command(1500, "MANAGE", plan_id="plan", position_policy=2, replace=[replace],
                         reduce=[dict(execution="IOC", limit_px="99999", qty="0.002")])
        self.assertEqual(rows[0]["reason"], "REDUCE_LIMIT")
        self.assertFalse(p.s.plan.adjustment or children(p))
        self.assertEqual([o.status for o in p.s.live()], ["RESTING", "RESTING"])

    def test_explicit_cancel_frees_quantity_for_gtc_only_after_ack(self):
        p = targets("0.010", "0.010")
        old = p.s.live()[0].order_id
        p.command(1500, "MANAGE", plan_id="plan", position_policy=2, cancel=[old],
                  reduce=[price(101100, "0.010")])
        p.tick(1749)
        self.assertEqual(p.s.orders[old].status, "CANCEL_PENDING")
        self.assertFalse(any(o.command_id == "manage" for o in p.s.orders.values()))
        p.tick(1850)
        self.assertEqual(p.s.orders[old].status, "CANCELED")
        self.assertEqual([(o.limit_px, o.remaining) for o in p.s.live()],
                         [(102000, D("0.010")), (101100, D("0.010"))])

    def test_partial_exit_cannot_spend_entire_position(self):
        for action in ("MANAGE", "REDUCE"):
            with self.subTest(action=action):
                p = targets("0.010", "0.010")
                rows = submit(p, action, "0.010", "0.010")
                self.assertEqual(rows[0]["reason"], "REDUCE_LIMIT")
                self.assertFalse(children(p))
                self.assertEqual([o.status for o in p.s.live()], ["RESTING", "RESTING"])

    def test_policy_one_keeps_old_admission_and_replay(self):
        for action in ("MANAGE", "REDUCE"):
            with self.subTest(action=action):
                p = targets("0.010", "0.010", policy=1)
                rows = submit(p, action, "0.006", "0.005", policy=1)
                self.assertEqual(rows[0]["reason"], "REDUCE_LIMIT")
                self.assertFalse(children(p))
                path = Path(self.enterContext(TemporaryDirectory())) / "old.sqlite"
                with Store(path) as db:
                    for group in p.groups:
                        db.apply_group(group)
                with Store(path) as db:
                    self.assertTrue(db.verify())
                    self.assertEqual(db.state.plan.position_policy, 1)
                    self.assertEqual(db.state.orders, p.s.orders)
