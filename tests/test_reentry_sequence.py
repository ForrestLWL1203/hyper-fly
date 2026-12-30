"""Cancel → actual reduction → confirmed inventory → new decision to re-enter."""

from decimal import Decimal as D
from unittest import TestCase

from fly.add_guard import allowance
from fly.decision.ledger import order_refs, project
from fly.decision.protocol import permissions
from fly.execution_plan import restore_room
from fly.store import _pack, _unpack
from tests.test_ai_exit import request
from tests.test_defensive_trim import arm, triggered_orders
from tests.test_gtc_matching import Crossing
from tests.test_reduce_priority import SlowCancel, resting, target


def visible(s, records=()):
    view = project(s, records)
    p = permissions(s, order_refs(s), records, view["actions"], executable=True, timeout_ms=30000)
    return view["actions"], p


def reenter(s):
    return request(s, "MANAGE", plan_id="plan", position_policy=1, restore_qty="0.003",
                   add=[dict(qty="0.003", execution="IOC", limit_px="99801")])


class ReentrySequenceTests(TestCase):
    def test_partial_loss_then_rebound_needs_new_decision_after_cancel_ack(self):
        p = resting(SlowCancel("1"))
        p.quote(1400, bid=99499, ask=99500, mark=99500)
        p.command(1450, "REDUCE", execution="IOC", limit_px="99499", qty="0.003")
        p.tick(1550)
        self.assertEqual(p.s.account.realized, D("-1.503"))
        self.assertEqual(p.s.account.qty, D("0.017"))
        self.assertEqual(restore_room(p.s), D("0.003"))
        # The quote recovers before the older add's cancellation is confirmed.
        p.quote(1600, bid=99799, ask=99801, mark=99800)
        p.s = _unpack(_pack(p.s))
        actions, info = visible(p.s)
        self.assertNotIn("ADD", actions)
        self.assertNotIn("can_increase", info)
        self.assertIn("CLOSE", actions)
        for _, log in (reenter(p.s), request(p.s, "ADD", execution="IOC",
                                              qty="0.003", limit_px="99801")):
            self.assertEqual(log[0]["reason"], "INVENTORY_PENDING")
        p.tick(1700)
        self.assertEqual(p.s.orders["add"].status, "CANCELED")
        self.assertEqual(p.s.account.qty, D("0.017"))
        actions, info = visible(p.s)
        self.assertIn("ADD", actions)
        self.assertEqual(D(info["restore_room"]), D("0.003"))
        self.assertTrue(info["can_increase"])
        p.s, log = reenter(p.s)
        self.assertEqual(log[0]["kind"], "APPROVED")
        p.tick(1801)
        self.assertEqual(p.s.account.qty, D("0.020"))
        self.assertEqual(p.s.plan.stop, 99000)
        self.assertEqual(p.s.plan.losses, D("1.503"))
        self.assertEqual(len(p.s.plan.adverse_intents), 1)
        self.assertEqual(allowance(p.s).filled, D("0.003"))
        self.assertEqual(restore_room(p.s), 0)
        self.assertNotEqual(p.s.fills[-1]["order_id"], "add")

    def test_canceled_primary_cannot_bypass_reentry_limits_even_after_restart(self):
        p = SlowCancel("0.004")
        p.command(1200, "CANCEL", order_id="open/a")
        p.quote(1230, bid=99899, ask=99900, mark=99900)
        p.command(1250, "REDUCE", execution="IOC", limit_px="99899", qty="0.001")
        records = p.tick(1450)
        s = _unpack(_pack(p.s))
        self.assertEqual(allowance(s).remaining, D("0.0015"))
        self.assertFalse(visible(s, records)[1]["replacements"])
        s, log = request(s, "ADD", execution="IOC", replaces_order_id="open/a",
                         qty="0.016", limit_px="99900")
        self.assertEqual(log[0]["reason"], "ENTRY_REDUCED")
        self.assertEqual(s.account.qty, D("0.003"))

    def test_subsequent_partial_tp_disarms_a_new_add_again(self):
        p = resting(SlowCancel("1"))
        target(p)
        p.fill(1600, "0.001", "100002", aggressor="BUY")
        p.quote(1650)
        p.tick(1850)
        p.s, rows = request(p.s, "ADD", execution="ALO", limit_px="99998", qty="0.001",
                            rest_ttl_ms=5000)
        self.assertEqual(rows[0]["kind"], "APPROVED")
        p.tick(1951)
        latest, = [o for o in p.s.live() if not o.reduce_only]
        self.assertEqual(latest.status, "RESTING")
        p.fill(1970, "0.001", "100002", aggressor="BUY")
        self.assertEqual(p.s.orders[latest.order_id].status, "CANCEL_PENDING")
        self.assertEqual(p.s.account.qty, D("0.018"))

    def test_same_millisecond_tp_invalidates_old_add_even_before_version_commit(self):
        p = SlowCancel("1")
        p.quote(1200)
        target(p)
        old = dict(command_id="late", decision_id="ai", snapshot_id="before",
                   account_version=p.s.version, config_version=p.s.config_version,
                   action="ADD", valid_until_ms=3000, qty="0.001", execution="IOC", limit_px="99990")
        rows = p.tick(1600, ("Trade", dict(coin="BTC", tid="tp", block_time=1600,
                    px="100002", qty="0.001", aggressor="BUY")),
                    ("Book", dict(book_id="new", bids=[["99989", "1"]], asks=[["99990", "1"]])),
                    ("Command", old))
        self.assertTrue(any(r["kind"] == "FILL" for r in rows))
        self.assertEqual([r["reason"] for r in rows if r["kind"] == "REJECTED"], ["STALE_DECISION"])
        self.assertNotIn("late", p.s.orders)

    def test_crossing_gtc_exit_preempts_old_add_and_blocks_reentry_until_arrival(self):
        p = resting(Crossing("1"), policy=True)
        p.quote(1400, bid=100080, ask=100081)
        rows = p.command(1410, "REDUCE", execution="GTC", limit_px="99998",
                         rest_ttl_ms=1000, qty="0.002")
        self.assertEqual(rows[0]["kind"], "APPROVED")
        p.tick(1440)
        self.assertEqual(p.s.orders["add"].status, "CANCELED")
        self.assertNotIn("ADD", visible(p.s)[0])
        _, log = request(p.s, "ADD", execution="IOC", limit_px="99900", qty="0.001")
        self.assertEqual(log[0]["reason"], "INVENTORY_PENDING")
        p.tick(1510)
        self.assertEqual(p.s.account.qty, D("0.018"))

    def test_discretionary_ioc_takes_priority_over_triggered_trim_in_flight(self):
        for execution in ("IOC", "GTC"):
            p = Crossing("1")
            arm(p, position_policy=1)
            p.quote(1300, bid=99499, ask=99501, mark=99500)
            self.assertTrue(p.s.plan.trim_pending)
            leg = dict(execution=execution, limit_px="99499", qty="0.008")
            if execution == "GTC":
                leg["rest_ttl_ms"] = 2000
            p.s, rows = request(p.s, "MANAGE", plan_id="plan", reduce=[leg])
            self.assertEqual(rows[0]["kind"], "APPROVED")
            p.tick(1400)
            self.assertEqual(p.s.account.qty, D("0.020"))
            p.tick(1502)
            self.assertEqual(p.s.account.qty, D("0.012"))
            self.assertIsNone(p.s.plan.trim)
            self.assertFalse(triggered_orders(p.s))
