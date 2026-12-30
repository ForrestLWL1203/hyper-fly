"""A GTC sweep and its resting remainder share identity, inventory and protection."""

from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.model import validate_leg
from fly.store import Store
from tests.test_entry_completion import Paper


def leg(intent="a", **options):
    return dict(
        intent_id=intent, execution="GTC", limit_px="100000", qty="0.02", rest_ttl_ms=60000
    ) | options


class Crossing(Paper):
    """Queue at 100000 after consuming the only opposite price level."""

    def __init__(self, depth="0.004", **options):
        self.depth = depth
        super().__init__(**({"legs": [leg()]} | options))

    def quote(self, when, **options):
        if when == 200:
            options = dict(size=self.depth, **({"bid": 100000} if self.short else {"ask": 100000}))
        super().quote(when, **options)

    @property
    def order(self):
        return self.s.orders["open/a"]


class GtcTests(TestCase):
    def test_taker_then_maker_share_protected_order_but_not_fee_rate(self):
        for short in (False, True):
            with self.subTest(short=short):
                p = Crossing(short=short)
                self.assertEqual(p.order.status, "PARTIAL")
                self.assertEqual(p.order.remaining, D("0.016"))
                self.assertEqual(p.s.plan.stop, 101000 if short else 99000)
                self.assertEqual(p.s.plan.entry_fees_left, D("0.18"))
                self.assertEqual(list(p.order.routes(p.s.config)), [(100000, p.s.config.maker_rate)])
                p.fill(1200, "0.016")
                self.assertEqual(p.order.status, "FILLED")
                self.assertEqual(
                    [(f["order_id"], f["role"], f["fee"]) for f in p.s.fills],
                    [("open/a", "taker", D("0.18")), ("open/a", "maker", D("0.24"))],
                )
                self.assertEqual(p.s.account.qty, D("-0.02") if short else D("0.02"))
                self.assertEqual(p.s.plan.entry_fees_left, D("0.42"))
                self.assertFalse(p.s.plan.adverse_intents)
                self.assertFalse(p.s.queues)
                self.assertNotIn("EXPIRY/open/a", p.s.timers)

    def test_batch_cannot_reuse_taker_depth_and_residual_fills_fifo(self):
        p = Crossing(legs=[leg(), leg("b")])
        self.assertEqual(p.s.account.qty, D("0.004"))
        self.assertEqual(p.s.orders["open/b"].status, "RESTING")
        p.fill(1200, "0.018")
        self.assertEqual(p.order.status, "FILLED")
        self.assertEqual(p.s.orders["open/b"].filled, D("0.002"))
        self.assertEqual(p.s.account.qty, D("0.022"))

    def test_adverse_add_sweeps_through_limit_only_and_counts_once(self):
        p = Crossing("1")
        asks = [["99899", "0.003"], ["99900", "0.002"], ["99901", "1"]]
        book = dict(book_id="levels", bids=[["99898", "1"]], asks=asks)
        p.tick(1200, ("Mark", dict(mark="99900")), ("Book", book))
        p.command(1300, "ADD", execution="GTC", qty="0.01", limit_px="99900", rest_ttl_ms=5000)
        p.tick(1400)
        self.assertEqual([f["px"] for f in p.s.fills[1:]], [99899, 99900])
        self.assertEqual(p.s.orders["add"].remaining, D("0.005"))
        p.fill(1500, "0.005", "99900")
        self.assertEqual(p.s.plan.adverse_intents, {"add"})
        self.assertEqual(p.s.plan.added, D("0.01"))
        self.assertEqual(p.s.fills[-1]["role"], "maker")

    def test_full_sweep_and_90_percent_cutoff_preserve_actual_size(self):
        for depth in ("0.025", "0.018"):
            with self.subTest(depth=depth):
                p = Crossing(depth)
                if depth == "0.018":
                    self.assertEqual((p.order.status, p.order.reason), ("CANCEL_PENDING", "ENTRY_ENOUGH"))
                else:
                    self.assertEqual(p.order.status, "FILLED")
                p.tick(32000)
                self.assertFalse(p.chasers or p.s.queues)
                self.assertEqual(p.s.account.qty, min(D(depth), p.order.qty))
                self.assertEqual(p.order.filled + p.order.canceled, p.order.qty)

    def test_first_taker_fill_starts_timeout_once_and_replay_preserves_fees(self):
        p = Crossing()
        p.fill(3000, "0.006")
        p.tick(31100)
        self.assertEqual(p.order.reason, "ENTRY_TIMEOUT")
        p.fill(31129, "0.001")
        p.tick(31130)
        self.assertEqual([o.qty for o in p.chasers], [D("0.009")])
        p.tick(31230)
        self.assertEqual(p.s.account.qty, D("0.02"))
        path = Path(self.enterContext(TemporaryDirectory())) / "gtc.sqlite"
        with Store(path) as db:
            for group in p.groups:
                db.apply_group(group)
        with Store(path) as db:
            self.assertTrue(db.verify())
            self.assertEqual(db.state.fills, p.s.fills)
            self.assertEqual(db.state.account, p.s.account)

    def test_authorized_expiry_chases_only_the_remainder_within_its_cap(self):
        auth = dict(action="IOC_REMAINDER", limit_px="100001", until_ms=4000)
        p = Crossing(legs=[leg(rest_ttl_ms=500, on_expiry=auth)])
        p.quote(1400)
        p.tick(1730)
        self.assertEqual(p.order.reason, "EXPIRY")
        self.assertEqual([o.filled for o in p.chasers], [D("0.016")])

    def test_manual_cancel_and_trade_gap_revoke_unfilled_authority_without_fee(self):
        for manual in (False, True):
            with self.subTest(manual=manual):
                p = Paper(legs=[leg()])
                self.assertEqual(p.s.orders["open/a"].status, "RESTING")
                if manual:
                    p.tick(1200, ("Control", dict(
                        action="MANUAL_CANCEL", account_version=p.s.version, plan_id="plan", order_id="open/a"
                    )))
                else:
                    p.tick(1200, ("Gap", dict(active=True, stream="Trade")))
                p.tick(1230)
                self.assertEqual(p.s.orders["open/a"].reason, "MANUAL_CANCEL" if manual else "QUEUE_UNCERTAIN")
                self.assertEqual(p.s.account.cash, 5000)
                self.assertFalse(p.s.queues or p.s.fills or p.s.live())

    def test_partial_reduction_then_stop_only_exits_actual_inventory(self):
        p = Crossing("1")
        p.quote(1200, size="0.002")
        p.command(1300, "REDUCE", execution="GTC", qty="0.01", limit_px="99999", rest_ttl_ms=5000)
        p.tick(1400)
        self.assertEqual(p.s.orders["reduce"].remaining, D("0.008"))
        p.fill(1500, "0.003", "99999", aggressor="BUY")
        self.assertEqual(p.s.account.qty, D("0.015"))
        p.quote(1600, bid=98999, ask=99001, mark=99000)
        p.tick(1800)
        self.assertFalse(p.s.live() or p.s.account.qty)
        self.assertEqual(p.s.fills[-1]["qty"], D("0.015"))
        self.assertEqual(p.s.rounds[-1]["reason"], "STOP")

    def test_requires_ttl_and_reserves_taker_rate_before_arrival(self):
        with self.assertRaises(ValueError):
            validate_leg(leg(rest_ttl_ms=None), True)
        self.assertTrue(Paper(legs=[leg(execution="ALO")], risk="23.5").s.live())
        self.assertFalse(Paper(legs=[leg()], risk="23.5").s.orders)
