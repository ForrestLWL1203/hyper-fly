"""Late data may not restore consumed depth or reactivate a broken maker FIFO."""

import unittest
from decimal import Decimal as D

from fly.engine import step
from fly.model import Event
from fly.store import _pack, _unpack
from tests.support import events
from tests.test_ioc import drive


def push(s, kind, payload, *, exchange_ms=None, delta=1):
    row = dict(
        event_id=f"extra-{s.seq + 1}", seq=s.seq + 1, recv_ms=s.now + delta, kind=kind, payload=payload
    )
    if exchange_ms is not None:
        row["exchange_ms"] = exchange_ms
    return step(s, Event.parse(row))[0]


def book(s, *, at=None, bid="84999", ask="85000"):
    return push(
        s,
        "Book",
        dict(book_id=f"snapshot-{s.seq + 1}", bids=[[bid, "1"]], asks=[[ask, "1"]]),
        exchange_ms=at,
    )


def trade(s, *, at=None, side="BUY", px="85000"):
    return push(
        s,
        "Trade",
        dict(
            coin="BTC",
            tid=f"trade-{s.seq + 1}",
            block_time=at or s.now + 1,
            aggressor=side,
            px=px,
            qty="1",
        ),
    )


class DataGapTests(unittest.TestCase):
    def test_consumed_depth_does_not_reset_time_or_imply_a_feed_gap(self):
        inputs = events()[:4]
        s, _ = drive(inputs[:3])
        previous = s.book_ms
        s = trade(s)
        self.assertFalse(s.fresh("Book"))
        self.assertNotIn("Book", s.gaps)
        for delayed in (previous - 1, previous, s.trade_ms):
            old = book(_unpack(_pack(s)), at=delayed)
            self.assertFalse(old.fresh("Book"))
            self.assertFalse(push(old, "Command", inputs[3].payload).fills)
        self.assertEqual(push(book(s), "Command", inputs[3].payload).account.qty, D("0.020"))

    def test_inside_spread_print_does_not_consume_best_offer(self):
        s, _ = drive(events()[:3])
        s = trade(s, px="84999.5")
        self.assertTrue(s.fresh("Book"))

    def test_pre_gap_book_cannot_fill_protection(self):
        s, _ = drive(events()[:4])
        s = push(s, "Gap", dict(stream="Book", active=True))
        before_gap = s.now - 1
        s = push(s, "Mark", dict(mark="83900"))
        s = book(_unpack(_pack(s)), at=before_gap)
        self.assertFalse(s.fresh("Book"))
        self.assertEqual(s.account.qty, D("0.02"))
        self.assertEqual(s.plan.exit_reason, "STOP")
        s = book(s, bid="83900", ask="83901")
        self.assertFalse(s.account.qty)
        self.assertEqual(s.fills[-1]["px"], D(83900))

    def test_pre_gap_mark_cannot_restore_guard_or_trigger_stop(self):
        s, _ = drive(events()[:4])
        s = push(s, "Gap", dict(stream="Mark", active=True))
        s = push(s, "Mark", dict(mark="83900"), exchange_ms=s.now - 1)
        self.assertFalse(s.fresh("Mark"))
        self.assertEqual(s.account.qty, D("0.02"))
        self.assertFalse(s.plan.exit_reason)
        restored = push(s, "Mark", dict(mark="85000"))
        self.assertTrue(restored.fresh("Mark"))
        self.assertTrue(restored.plan.uncertain)

    def test_reconnecting_prints_cannot_revive_queue_or_delay_existing_cancel(self):
        for count in (4, 8):
            with self.subTest(prefix=count):
                before, _ = drive(events("alo_cancel_stop")[:count])
                s = push(before, "Gap", dict(stream="Trade", active=True))
                deadline = before.timers["CANCEL/open"][0] if count == 8 else s.now + 300
                s = push(s, "Gap", dict(stream="Trade", active=False))
                s = book(_unpack(_pack(s)), bid="84500", ask="84501")
                s = trade(s, side="SELL", px="84490")
                self.assertEqual(s.fills, before.fills)
                self.assertEqual(s.orders["open"].status, "CANCEL_PENDING")
                self.assertEqual(s.orders["open"].remaining, before.orders["open"].remaining)
                self.assertEqual(s.timers["CANCEL/open"][0], deadline)
                s = push(s, "Clock", {}, delta=deadline - s.now)
                self.assertEqual(s.orders["open"].status, "CANCELED")
                self.assertFalse(s.queues)

    def test_print_during_trade_gap_still_invalidates_the_quote(self):
        s, _ = drive(events()[:3])
        s = push(s, "Gap", dict(stream="Trade", active=True))
        self.assertFalse(trade(s).fresh("Book"))

    def test_out_of_order_print_quarantines_queue(self):
        s, _ = drive(events("alo_cancel_stop")[:6])
        old = trade(s, at=s.trade_ms - 1, side="SELL", px="84490")
        self.assertIn("Trade", old.gaps)
        restored = push(old, "Gap", dict(stream="Trade", active=False))
        self.assertEqual(trade(restored, side="SELL", px="84490").fills, s.fills)
