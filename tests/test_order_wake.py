"""Order observations use the same paper receipts, timing and queue as execution."""

import json
import unittest
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from fly.engine import step_group
from fly.model import Event
from fly.store import Store
from fly.wake.orders import OrderWatch
from tests.support import rows

T = 1735689600000


def opening(*, short=False, target=False, ttl=120000, latency=0, multi=False, stale_ms=300000):
    initial = rows("alo_cancel_stop")[:4]
    initial[0]["payload"].update(order_latency_ms=latency, stale_ms=stale_ms)
    # Sit inside the spread, with visible public depth behind both entry and TP.
    initial[2]["payload"].update(bids=[["84499", "1"]], asks=[["84501", "1"], ["88000", "1"]])
    cmd = initial[3]["payload"]
    cmd.update(direction="SHORT" if short else "LONG", rest_ttl_ms=ttl)
    if target:
        cmd["plan"]["take_profit"] = dict(limit_px="85500", rest_ttl_ms=ttl)
    if multi:
        cmd["plan"].update(allow_adverse_add=True, max_added_qty="0.010")
        leg = {k: cmd.pop(k) for k in ("qty", "execution", "limit_px", "rest_ttl_ms", "on_expiry")}
        cmd.update(
            plan_id="p",
            batch_id="batch",
            legs=[dict(leg, qty="0.010", intent_id=i) for i in ("first", "second")],
        )
    return [Event.parse(row) for row in initial]


def trade(ms, qty, *, tp=False):
    return dict(
        coin="BTC",
        block_time=T + ms,
        tid=f"t-{ms}",
        qty=qty,
        aggressor="BUY" if tp else "SELL",
        px="85500" if tp else "84500",
    )


class OrderWatchTests(unittest.TestCase):
    def start(self, watch=None, **opts):
        self.watch = watch or OrderWatch()
        self.state = None
        for event in opening(**opts):
            self.assertEqual(self.group(event), [])

    def group(self, *events):
        self.state, records = step_group(self.state, events)
        return self.watch.observe(self.state, records)

    def send(self, ms, kind="Clock", stamp=None, **payload):
        return self.group(Event(f"e{ms}", self.state.seq + 1, T + ms, kind, payload, stamp))

    def fill(self, ms, qty, **kwargs):
        return self.send(ms, "Trade", **trade(ms, qty, **kwargs))

    def book(self, ms, ask, *, bid=None, delay=0):
        return self.send(
            ms,
            "Book",
            T + ms - delay,
            book_id=f"b{ms}",
            asks=[[str(ask), "1"]],
            bids=[[str(bid if bid is not None else ask - 1), "1"]],
        )

    def restart(self):
        data = self.watch.to_dict()
        self.watch = OrderWatch.from_dict(json.loads(json.dumps(data)))
        self.assertEqual(data, self.watch.to_dict())

    def test_stall_uses_last_progress_and_only_once_then_complete(self):
        self.start()
        self.assertEqual(self.fill(100, "0.006"), [])
        self.assertEqual(self.watch.next_due_ms, T + 30100)
        self.assertEqual(self.send(30099), [])
        self.assertEqual(self.fill(30100, "0.004"), [])  # New receipt wins the timer tie.
        self.restart()
        self.assertEqual(self.watch.next_due_ms, T + 60100)
        (notice,) = self.send(60100)
        self.assertEqual(notice["reason"], "ALO_STALLED")
        self.assertEqual(notice["last_fill_ms"], T + 30100)
        self.assertEqual(Decimal(notice["remaining"]), Decimal("0.010"))
        self.assertIsNone(self.watch.next_due_ms)
        self.restart()
        self.assertEqual(self.fill(61000, "0.004"), [])
        self.assertIsNone(self.watch.next_due_ms)
        self.assertEqual(self.send(91000), [])
        (notice,) = self.fill(92000, "0.006")
        self.assertEqual((notice["reason"], notice["order_id"]), ("ALO_FILLED", "open"))
        self.assertEqual((notice["origin"], notice["side"]), ("AI", "BUY"))
        self.assertEqual(Decimal(notice["remaining"]), 0)
        self.assertEqual(self.watch.to_dict()["orders"], {})

    def test_commit_multiple_fills_is_read_only_and_idempotent_after_restore(self):
        with TemporaryDirectory() as folder, Store(Path(folder) / "db.sqlite") as db:
            watch = OrderWatch()
            for event in opening():
                records = db.apply_once(event)
                self.assertEqual(watch.observe(db.state, records), [])
            group = [
                Event(f"print{i}", 5 + i, T + 100, "Trade", dict(trade(100, "0.01"), tid=str(i)))
                for i in range(2)
            ]
            records = db.apply_group(group)
            state, copy = db.state, deepcopy(records)
            (notice,) = watch.observe(state, records)
            self.assertEqual(notice["reason"], "ALO_FILLED")
            self.assertEqual(Decimal(notice["filled"]), Decimal("0.02"))
            self.assertEqual(state, db.state)
            self.assertEqual(records, copy)
            watch = OrderWatch.from_dict(watch.to_dict())
            self.assertEqual(watch.observe(db.state, db.apply_group(group)), [])
            self.assertTrue(db.verify())

    def test_independent_legs_share_a_print_but_not_a_timer(self):
        self.start(multi=True)
        (notice,) = self.fill(10, "0.015")
        self.assertEqual(notice["order_id"], "open/first")
        self.assertEqual(self.watch.next_due_ms, T + 30010)
        (notice,) = self.send(30010)
        self.assertEqual((notice["order_id"], notice["reason"]), ("open/second", "ALO_STALLED"))

    def test_cancel_in_transit_silences_timer_but_real_final_fill_wins(self):
        self.start(OrderWatch(stall_ms=150))
        self.fill(100, "0.006")
        cancel = Event.parse(rows("alo_cancel_stop")[7])
        self.assertEqual(self.group(cancel), [])
        self.assertEqual(self.state.orders["open"].status, "CANCEL_PENDING")
        self.assertIsNone(self.watch.next_due_ms)
        self.assertEqual(self.send(250), [])
        (notice,) = self.fill(500, "0.014")
        self.assertEqual(notice["reason"], "ALO_FILLED")

    def test_expiry_and_trade_gap_remove_pending_timers(self):
        self.start(ttl=30100)
        self.fill(10, "0.005")
        self.assertEqual(self.watch.next_due_ms, T + 30010)
        self.fill(100, "0.005")
        self.assertIsNone(self.watch.next_due_ms)  # Expires precisely at the stall deadline.
        self.assertEqual(self.send(30010), [])
        self.assertEqual(self.send(30100), [])
        self.assertEqual(self.send(30400), [])
        self.start()
        self.fill(100, "0.005")
        self.assertEqual(self.send(200, "Gap", stream="Trade", active=True), [])
        self.assertIsNone(self.watch.next_due_ms)
        self.assertEqual(self.send(30100), [])

    def test_buy_miss_needs_two_distinct_consecutive_fresh_asks(self):
        self.start()
        self.assertEqual(self.book(100, 84510), [])
        self.assertEqual(self.book(200, 84502), [])
        self.assertEqual(self.book(300, 84590), [])
        self.assertEqual(self.send(310), [])
        self.assertEqual(self.book(315, 84595, delay=15), [])  # Same venue time.
        self.assertEqual(self.book(320, 84580), [])  # Away evidence reset.
        self.assertEqual(self.book(330, 84600), [])
        self.restart()
        (notice,) = self.book(340, 84585)
        self.assertEqual(notice["reason"], "ALO_NEAR_MISS")
        self.assertEqual((notice["closest_px"], notice["current_px"]), ("84502", "84585"))
        self.assertEqual(notice["away_since_ms"], T + 330)
        self.assertEqual(notice["at_ms"], T + 340)
        self.restart()
        for i, ask in enumerate((84501, 84600, 84600), 350):
            self.assertEqual(self.book(i, ask), [])
        self.assertEqual(self.state.orders["open"].status, "RESTING")

    def test_sell_uses_bid_and_rolling_closest_inclusive_window(self):
        self.start(OrderWatch(near_window_ms=100), short=True)
        self.assertEqual(self.book(100, 84501, bid=84499), [])
        self.assertEqual(self.book(180, 84501, bid=84490), [])
        self.assertEqual(self.book(200, 84501, bid=84415), [])
        (notice,) = self.book(280, 84501, bid=84400)
        self.assertEqual((notice["side"], notice["closest_px"]), ("SELL", "84490"))
        self.assertEqual(notice["current_px"], "84400")

    def test_pending_prearrival_cross_and_window_expiry_never_imply_miss(self):
        self.start(OrderWatch(near_window_ms=100), latency=50)
        self.assertEqual(self.book(20, 84501), [])
        self.assertEqual(self.book(50, 84502), [])
        self.assertEqual(self.book(60, 84503, delay=10), [])
        for i, ask in [
            (70, 84600),
            (80, 84600),
            (90, 84501),
            (100, 84499),
            (110, 84600),
            (120, 84600),
            (130, 84501),
            (230, 84600),
            (231, 84601),
        ]:
            self.assertEqual(self.book(i, ask), [])
        self.assertEqual(self.state.orders["open"].filled, 0)

    def test_partial_fill_arms_price_check_then_suppresses_same_remainder_stall(self):
        self.start()
        self.fill(10, "0.003")
        self.assertEqual(self.book(20, 84600), [])
        self.assertEqual(self.fill(25, "0.003"), [])  # Previous away quote is no longer evidence.
        self.assertEqual(self.book(30, 84601), [])
        (notice,) = self.book(40, 84602)
        self.assertEqual((notice["reason"], notice["closest_px"]), ("ALO_NEAR_MISS", "84500"))
        self.assertEqual(notice["closest_ms"], T + 25)
        self.assertIsNone(self.watch.next_due_ms)
        self.assertEqual(self.send(30025), [])
        self.fill(30030, "0.004")
        self.assertEqual(self.watch.next_due_ms, T + 60030)
        (notice,) = self.send(60030)
        self.assertEqual(notice["reason"], "ALO_STALLED")

    def test_book_resumes_exactly_at_stale_timer_before_gap_can_be_logged(self):
        self.start(target=True, stale_ms=1000)
        self.fill(10, "0.020")
        self.assertEqual(self.book(20, 85500), [])
        self.assertEqual(self.send(700, "Mark", mark="84500"), [])
        self.assertEqual(self.book(1021, 85400), [])
        self.assertEqual(self.book(1022, 85400), [])
        self.assertEqual(self.book(1023, 85500), [])
        self.assertEqual(self.book(1024, 85400), [])
        (notice,) = self.book(1025, 85400)
        self.assertEqual(notice["closest_ms"], T + 1023)

    def test_tp_keeps_its_identity_and_cannot_bridge_a_book_gap(self):
        self.start(target=True)
        self.fill(10, "0.020")
        self.assertEqual(self.book(20, 85500), [])
        self.assertEqual(self.send(30, "Gap", stream="Book", active=True), [])
        self.assertEqual(self.book(40, 85400), [])
        self.assertEqual(self.book(50, 85400), [])
        self.assertEqual(self.book(60, 85500), [])
        self.assertEqual(self.book(70, 85400), [])
        (notice,) = self.book(80, 85400)
        self.assertEqual((notice["origin"], notice["side"]), ("TP", "SELL"))
        (done,) = self.fill(90, "0.02", tp=True)
        self.assertEqual(done["order_id"], notice["order_id"])
        self.assertEqual(done["reason"], "ALO_FILLED")

    def test_ioc_never_arms_order_watch_and_invalid_settings_fail(self):
        watch = OrderWatch()
        state = None
        for row in rows()[:4]:
            state, records = step_group(state, [Event.parse(row)])
            self.assertEqual(watch.observe(state, records), [])
        self.assertTrue(state.fills)
        self.assertIsNone(watch.next_due_ms)
        for bad in (dict(near_bps="10"), dict(stall_ms=0), dict(near_window_ms=True)):
            with self.assertRaises(ValueError):
                OrderWatch(**bad)
