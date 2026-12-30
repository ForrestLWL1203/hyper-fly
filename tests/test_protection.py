import unittest
from decimal import Decimal as D

from tests.support import events
from tests.test_ioc import drive


class ProtectionTests(unittest.TestCase):
    def test_no_causal_price_until_book_resumes(self):
        before, _ = drive(events()[:-1])
        self.assertEqual(before.account.qty, D(".015"))
        self.assertEqual(before.plan.exit_reason, "STOP")
        after, _ = drive(events())
        self.assertEqual(after.fills[-1]["px"], D("83900"))

    def test_short_stop_buy(self):
        from fly.model import Event

        seq = events()[:4]
        p = seq[-1].payload
        p.update(direction="SHORT", limit_px="84999")
        seq[0].payload["stop_distance_usd"] = "1001"
        now = seq[-1].recv_ms
        seq.extend(
            [
                Event(
                    "b",
                    5,
                    now + 1,
                    "Book",
                    {"book_id": "b", "bids": [["85999", "1"]], "asks": [["86005", "1"]]},
                ),
                Event("m", 6, now + 2, "Mark", {"mark": "86000"}),
            ]
        )
        state, _ = drive(seq)
        self.assertEqual(state.fills[-1]["side"], 1)
        self.assertEqual(state.fills[-1]["px"], D(86005))
        self.assertEqual(state.account.qty, 0)
