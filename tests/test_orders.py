import unittest
from decimal import Decimal as D

from fly.orders import Plan, build_orders
from tests.support import command, config, rows


class OrderTests(unittest.TestCase):
    def test_partial_and_cancel(self):
        cfg = config()
        plan = Plan.open(rows()[3]["payload"], cfg, D(5000))
        (o,) = build_orders(command(), cfg, plan, 0)
        o.fill(D(".005"))
        self.assertEqual(o.remaining, D(".015"))
        o.cancel("IOC_REMAINDER")
        self.assertFalse(o.active)
        self.assertEqual(o.filled + o.canceled, o.qty)
        with self.assertRaises(ValueError):
            o.fill(D(".001"))

    def test_expiry_before_arrival(self):
        cfg = config()
        p = Plan.open(rows()[3]["payload"], cfg, D(5000))
        with self.assertRaises(ValueError):
            build_orders(
                command(
                    execution="ALO",
                    rest_ttl_ms=100,
                    on_expiry={"action": "IOC_REMAINDER", "limit_px": "84525", "until_ms": 100},
                ),
                cfg,
                p,
                0,
            )
