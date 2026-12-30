import unittest
from dataclasses import replace
from decimal import Decimal as D

from fly.engine import step, step_group
from fly.model import Event
from tests.support import events
from tests.test_ioc import drive


class TimeTests(unittest.TestCase):
    def test_ties_require_one_group(self):
        seq = events("alo_cancel_stop")
        i = next(i for i, e in enumerate(seq) if e.event_id == "cancel-due")
        s, _ = drive(seq[:i])
        clock, prior = seq[i : i + 2]
        trade = replace(
            prior, recv_ms=clock.recv_ms, payload=prior.payload | {"block_time": clock.recv_ms}
        )
        together, _ = step_group(s, [clock, trade])
        self.assertEqual(together.account.qty, D(".017"))
        split, _ = step(s, clock)
        with self.assertRaisesRegex(ValueError, "TIME_GROUP_CLOSED"):
            step(split, trade)
        duplicate, _ = step(split, clock)
        self.assertEqual(duplicate, split)

    def test_identity_conflict_cancels_at_observation_not_in_past(self):
        inputs = events("alo_cancel_stop")[:4]
        s, _ = drive(inputs)
        conflict = replace(inputs[1], seq=5, recv_ms=s.now + 1000, payload={"mark": "84501"})
        after, log = step(s, conflict)
        self.assertTrue(after.frozen)
        self.assertEqual(after.now, conflict.recv_ms)
        self.assertEqual(after.seq, 5)
        self.assertEqual(after.timers["CANCEL/open"][0], after.now + 300)

    def test_arrival_does_not_backdate_price(self):
        init, *more = events()[:4]
        init = replace(init, payload=init.payload | {"order_latency_ms": 25})
        s, _ = drive([init, *more])
        self.assertEqual(len(s.fills), 0)
        after, _ = step(
            s,
            Event(
                "delayed",
                5,
                s.now + 25,
                "Book",
                {"book_id": "delay", "bids": [["85020", "1"]], "asks": [["85021", "1"]]},
            ),
        )
        self.assertEqual(len(after.fills), 0)
        self.assertEqual(after.orders["open"].status, "CANCELED")
