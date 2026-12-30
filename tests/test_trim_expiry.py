"""An in-flight partial exit must not silently revoke a resting target's expiry mandate."""

from decimal import Decimal as D
from unittest import TestCase

from fly.store import _pack, _unpack
from tests.test_ai_exit import request
from tests.test_controls import send
from tests.test_managed_protection import enter, flat, market


class TrimExpiryTests(TestCase):
    def concurrent_exits(self, qty, limit):
        s = flat(initial_cash="1000000", order_latency_ms=100, cancel_latency_ms=30)
        s, _ = enter(s, qty="1", risk="3000")
        s, _ = send(s, "Clock", {}, delta=100)
        s = market(s, 100500, size="2")
        s, _ = request(
            s,
            "REDUCE",
            execution="ALO",
            qty="0.5",
            limit_px="101000",
            rest_ttl_ms=40,
            on_expiry=dict(action="IOC_REMAINDER", limit_px="100498", until_ms=s.now + 1500),
        )
        s, _ = send(s, "Clock", {}, delta=100)
        (target,) = s.live()
        self.assertEqual(target.status, "RESTING")
        s, _ = request(
            s, "REDUCE", execution="IOC", qty=qty, limit_px=limit, release_reductions=True
        )
        # Relative to the target resting, the cancel settles at +70 ms,
        # the trim arrives at +101 ms and the expiry IOC at +170 ms.
        s, rows = send(s, "Clock", {}, delta=70)
        self.assertFalse(any(r["kind"] == "EXPIRY_SKIPPED" for r in rows), rows)
        (child,) = [o for o in s.live() if o.origin == "EXPIRY"]
        self.assertEqual((child.parent, child.qty), (target.order_id, D("0.5")))
        self.assertTrue(child.reduce_only)
        self.assertEqual(s.account.qty, 1)
        return _unpack(_pack(s)), child.order_id

    def test_unfilled_trim_preserves_authorized_expiry_ioc(self):
        for qty in ("0.2", "0.7"):
            with self.subTest(qty=qty):
                s, child = self.concurrent_exits(qty, "100501")
                s, _ = send(s, "Clock", {}, delta=200)
                self.assertEqual(s.orders[child].filled, D("0.5"))
                self.assertEqual(s.account.qty, D("0.5"))
                self.assertEqual(s.plan.stop, 99000)
                self.assertFalse(s.live())

    def test_filled_trim_only_revokes_oversized_expiry_ioc(self):
        for qty, filled in (("0.2", "0.5"), ("0.7", "0")):
            with self.subTest(qty=qty):
                s, child = self.concurrent_exits(qty, "100498")
                s, _ = send(s, "Clock", {}, delta=200)
                self.assertEqual(s.orders[child].filled, D(filled))
                if filled == "0":
                    self.assertEqual(s.orders[child].reason, "IMMEDIATE_REDUCE")
                self.assertFalse(s.live())
                self.assertEqual(s.account.qty, D("0.3"))
                self.assertEqual(s.plan.stop, 99000)
                s = market(s, 99000)
                s, _ = send(s, "Clock", {}, delta=100)
                self.assertEqual(s.account.qty, 0)
                self.assertEqual(s.fills[-1]["qty"], D("0.3"))
                self.assertEqual(s.orders[s.fills[-1]["order_id"]].origin, "GUARD")
