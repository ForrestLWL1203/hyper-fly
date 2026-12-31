import unittest
from decimal import Decimal as D

from tests.support import events
from tests.test_ai_exit import request
from tests.test_controls import send
from tests.test_ioc import drive
from tests.test_managed_protection import flat, market


class EntryRiskTests(unittest.TestCase):
    def test_program_ceiling_leaves_room_for_a_wider_stop_at_the_same_size(self):
        # Same limit, quantity, fees and stress. Only the source of authority changes.
        for version, stop, expected, used in (
            (4, "48500", "RISK_BUDGET", "51.23"),
            (5, "48500", "OK", "51.23"),
            (5, "48000", "RISK_BUDGET", "101.16"),
        ):
            with self.subTest(version=version, stop=stop):
                plan = dict(allow_adverse_add=False, max_added_qty="0", stop_mark_px=stop)
                if version == 4:
                    plan["risk_usd"] = "50"
                state, events = request(
                    market(flat(), 48891), "OPEN", direction="LONG", execution="IOC",
                    limit_px="48920", qty="0.1", complete_entry=True, position_policy=version, plan=plan,
                )
                self.assertEqual(events[0]["reason"], expected)
                self.assertEqual(round(events[0]["risk"]["used"], 2), D(used))
                if expected == "OK":
                    self.assertEqual(state.account.qty, D("0.1"))
                    self.assertEqual(state.plan.stop, D(stop))
                    self.assertEqual(state.plan.target, D("100"))
                else:
                    self.assertFalse(state.account.qty)
                    self.assertIsNone(state.plan)

    def test_sibling_opening_leg_uses_add_capacity_once(self):
        s, _ = drive(events()[:3])
        plan = dict(allow_adverse_add=True, max_added_qty="0.010")
        s, _ = request(
            s,
            "OPEN",
            plan_id="p",
            direction="LONG",
            plan=plan,
            batch_id="batch",
            legs=[
                dict(intent_id="a", qty="0.010", limit_px="85000", execution="IOC"),
                dict(intent_id="b", qty="0.010", limit_px="84999", execution="ALO", rest_ttl_ms=1000),
            ],
        )
        self.assertEqual(s.plan.primary_intent, "a")
        self.assertEqual(s.plan.added, 0)
        blocked, log = request(s, "ADD", qty="0.001", limit_px="85000", execution="IOC")
        self.assertEqual(blocked.account, s.account)
        self.assertEqual(log[0]["reason"], "ADD_LIMIT")
        for i, size in enumerate(["1.003", "0.007"]):
            s, _ = send(
                s,
                "Trade",
                dict(
                    coin="BTC",
                    block_time=s.now + 1,
                    tid=f"T{i}",
                    aggressor="SELL",
                    px="84999",
                    qty=size,
                ),
            )
        self.assertEqual(s.plan.added, D("0.010"))
        self.assertEqual(s.account.qty, D("0.020"))
        self.assertEqual(s.plan.stop, 84000)

    def test_short_limit_exceeds_cap_only_at_resting_price(self):
        s, _ = drive(events()[:3])
        s, _ = send(s, "ConfigChanged", dict(risk_target={"mode": "fixed_usd", "value": "1000"}))
        # At 85k this appears to be $24,650. At 87k it would be $25,230.
        s, log = request(
            s,
            "OPEN",
            direction="SHORT",
            qty="0.290",
            limit_px="87000",
            execution="ALO",
            rest_ttl_ms=1000,
            plan=dict(allow_adverse_add=False, max_added_qty="0"),
        )
        self.assertEqual(log[0]["reason"], "EXPOSURE_LIMIT")
        self.assertFalse(s.live())

    def test_no_multi_order_flattening_at_loss(self):
        s, _ = drive(events()[:4])
        s, _ = send(
            s,
            "Book",
            dict(book_id="loss", bids=[["84499", "1"]], asks=[["84500", "1"], ["85500", "1"]]),
        )
        orders = [
            dict(intent_id=f"o{i}", qty="0.010", limit_px="84600", execution="ALO", rest_ttl_ms=1000)
            for i in range(2)
        ]
        s, log = request(s, "REDUCE", batch_id="loss", plan_id=s.plan.plan_id, legs=orders)
        self.assertEqual(log[0]["reason"], "LOSS_EXIT_BLOCKED")
        self.assertFalse(s.live())
        self.assertEqual(s.account.qty, D(".020"))

    def test_pending_expiry_exit_loses_authorization_before_arrival(self):
        from tests.test_ai_exit import open_position, quote

        for kind, payload in [
            ("Control", dict(action="PAUSE")),
            ("Gap", dict(stream="Mark", active=True)),
            ("Receipt", dict(order_id="open", cumulative_qty="0.010")),
        ]:
            with self.subTest(kind=kind):
                s, _ = send(open_position(), "ConfigChanged", dict(order_latency_ms=10))
                s = quote(s, 85200)
                s, _ = request(
                    s,
                    "REDUCE",
                    qty="0.020",
                    limit_px="85900",
                    execution="ALO",
                    rest_ttl_ms=100,
                    on_expiry=dict(action="IOC_REMAINDER", limit_px="85200", until_ms=s.now + 2000),
                )
                s, _ = send(s, "Clock", {}, 110)
                (child,) = s.live()
                self.assertEqual((child.status, child.origin), ("PENDING", "EXPIRY"))
                s, _ = send(s, kind, payload)
                s, _ = send(s, "Clock", {}, 9)
                self.assertEqual(s.account.qty, D("0.020"))
                self.assertFalse(s.live())

    def test_single_print_cannot_flatten_at_net_loss_after_entry_price_changes(self):
        s, _ = drive(events()[:4])
        s, _ = send(s, "ConfigChanged", dict(cancel_latency_ms=50))
        s, _ = send(
            s,
            "Book",
            dict(book_id="gap", bids=[["85049", "1"]], asks=[["85050", "1"], ["85100", "0.001"]]),
        )
        legs = [
            dict(intent_id=name, qty=amount, execution="ALO", limit_px=limit, rest_ttl_ms=1000)
            for name, amount, limit in [("first", "0.019", "85051"), ("last", "0.001", "85100")]
        ]
        s, _ = request(s, "REDUCE", batch_id="ladder", plan_id="open", legs=legs)
        self.assertEqual(len(s.live()), 2)
        s, _ = request(s, "ADD", qty="0.020", execution="IOC", limit_px="85050")
        s, _ = request(s, "REDUCE", qty="0.020", execution="IOC", limit_px="85049")
        self.assertEqual(s.account.entry_px, D("85025"))
        self.assertEqual(s.account.qty, D(".020"))
        s, _ = send(
            s,
            "Trade",
            dict(
                coin="BTC", block_time=s.now + 1, tid="sweep", aggressor="BUY", px="85101", qty="0.020"
            ),
        )
        self.assertGreater(s.account.qty, 0)
        self.assertEqual(s.plan.stop, 84000)
