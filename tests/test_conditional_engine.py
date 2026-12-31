"""Check the durable execution boundary independently of the model adapter."""

from unittest import TestCase

from fly.engine import step_group
from fly.model import Event
from fly.report import summary
from fly.store import _copy_live_state, _pack, _unpack
from fly.strategies import payload
from tests.test_decision_order_plan import PLAN as MODEL_PLAN


# Direct journal commands for policy 4 preserve their original risk mandate.
PLAN = dict(MODEL_PLAN, risk_usd="20")


def book(at, bid=47999, ask=48001):
    return "Book", dict(book_id=f"b{at}", bids=[[str(bid), "1"]], asks=[[str(ask), "1"]])


def trade(at, px):
    return "Trade", dict(coin="BTC", tid=f"t{at}", block_time=at, aggressor="SELL",
                         px=str(px), qty="0.01")


def tick(state, at, *facts):
    start = 1 if not state else state.seq + 1
    return step_group(state, [
        Event.parse(dict(event_id=f"e{i}", seq=i, recv_ms=at, kind=kind, payload=data))
        for i, (kind, data) in enumerate(facts or [("Clock", {})], start)
    ])


class ConditionalEngineTests(TestCase):
    def setUp(self):
        self.initial, _ = tick(None, 1000, ("Init", payload("aggressive")),
                               ("Mark", {"mark": "48000"}), book(1000), trade(1000, 48000))
        self.path = dict(operator="<=", value="47950", then=["48020"], ttl_ms=60000)
        self.cmd = dict(
            command_id="entry", decision_id="dec", account_version=self.initial.version,
            config_version=1, snapshot_id="s", valid_until_ms=1200, action="OPEN", execution="IOC",
            position_policy=4, complete_entry=True, plan=PLAN, direction="LONG",
            qty="0.01", limit_px="48030", trigger=self.path,
        )

    def arm(self):
        s, rows = tick(self.initial, 1010, ("Command", self.cmd))
        self.assertIn("ENTRY_ARMED", [r["kind"] for r in rows])
        self.assertNotIn("ARRIVE/entry", s.timers)
        return s

    def test_rejections_never_fall_back_to_immediate_ioc(self):
        for edit, code in [
            (dict(valid_until_ms=1110), "EXPIRED"),
            (dict(limit_px="48019"), "TRIGGER_LIMIT"),
            (dict(trigger=dict(self.path, value="47500")), "TRIGGER_INVALIDATED"),
            (dict(trigger=dict(self.path, value="48001")), "TRIGGER_ALREADY_MET"),
            (dict(trigger=dict(self.path, value="47950.1")), "INVALID_ENTRY_TRIGGER"),
            (dict(qty="0.010001"), "SIZE_PRECISION"),
            (dict(plan=dict(PLAN, risk_usd="200")), "RISK_CAP"),
        ]:
            with self.subTest(code=code):
                s, rows = tick(self.initial, 1010, ("Command", dict(self.cmd, **edit)))
                self.assertEqual([(r["kind"], r["reason"]) for r in rows], [("REJECTED", code)])
                self.assertFalse(s.plan or s.orders or s.fills)

    def test_mutable_path_never_leaks_through_audit_or_committed_state(self):
        s = self.arm()
        original = _pack(s)
        self.path["then"].append("47000")
        view = summary(s, [])["order_details"]["entry"]
        view["trigger"]["then"].clear()
        _copy_live_state(s).orders["entry"].trigger["then"].clear()
        self.assertEqual(_pack(s), original)
        self.assertEqual(_pack(_unpack(original)), original)

    def test_legacy_immediate_order_roundtrip_keeps_original_wire_shape(self):
        del self.cmd["trigger"]
        s, _ = tick(self.initial, 1010, ("Command", self.cmd))
        raw = _pack(s.orders["entry"])
        self.assertNotIn("trigger", raw)
        self.assertEqual(_pack(_unpack(raw)), raw)
        s, _ = tick(s, 1110)
        self.assertEqual(len(s.fills), 1)

    def test_same_cut_manual_cancel_wins_against_trigger_and_arrival(self):
        s, _ = tick(self.arm(), 1030, trade(1030, 47950))
        for at in (1040, 1140):
            with self.subTest(at=at):
                state = s
                if at == 1140:
                    state, _ = tick(s, 1040, trade(1040, 48020))
                control = ("Control", dict(action="MANUAL_CANCEL", account_version=state.version,
                                           order_id="entry", plan_id="entry"))
                fact = trade(1040, 48020) if at == 1040 else book(1140)
                state, _ = tick(state, at, fact, control)
                state, _ = tick(state, 1250, book(1250))
                self.assertEqual(state.orders["entry"].reason, "MANUAL_CANCEL")
                self.assertFalse(state.fills or state.plan or state.live())

    def test_price_through_stop_revokes_without_waiting_for_mark(self):
        s, _ = tick(self.arm(), 1030, trade(1030, 47950))
        s, _ = tick(s, 1040, trade(1040, 48020))
        s, _ = tick(s, 1050, trade(1050, 47500))
        s, _ = tick(s, 1140, book(1140))
        self.assertEqual(s.orders["entry"].reason, "TRIGGER_INVALIDATED")
        self.assertFalse(s.plan or s.fills or s.rounds)

    def test_latest_book_beyond_stop_fails_second_risk_check(self):
        s, _ = tick(self.arm(), 1030, trade(1030, 47950))
        s, _ = tick(s, 1040, trade(1040, 48020))
        s, _ = tick(s, 1140, book(1140, 47498, 47499))
        self.assertEqual(s.orders["entry"].reason, "PLAN_INVALID")
        self.assertFalse(s.plan or s.fills)

    def test_ladder_lifetime_begins_at_fill_and_reserves_only_executed_size(self):
        self.cmd["plan"] = dict(PLAN, take_profits=[
            dict(qty="0.005", limit_px="48400", rest_ttl_ms=5000),
            dict(qty="0.005", limit_px="48500", rest_ttl_ms=5000),
        ])
        s, _ = tick(self.arm(), 1030, trade(1030, 47950))
        s, _ = tick(s, 1040, trade(1040, 48020))
        self.assertEqual(len(s.live()), 1)
        s, _ = tick(s, 1140, book(1140))
        s, _ = tick(s, 1240)
        self.assertEqual(len(s.live()), 2)
        self.assertEqual(sum(o.qty for o in s.live() if o.reduce_only), s.account.qty)
        self.assertEqual(s.plan.stop, 47500)
        self.assertNotIn("EXPIRY/entry", s.timers)
