"""A single receive millisecond contains market facts and a due cancellation."""

import unittest
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

from fly.engine import step_group
from fly.model import Event
from fly.replay import replay
from fly.store import Store
from tests.support import events


def collision(*, funding_first=False):
    # C has 0.010 BTC after T2. Its cancellation, requested at +200, is due at +500.
    case = events("alo_cancel_stop")
    prefix = case[:9]
    at = next(e.recv_ms for e in case if e.event_id == "cancel-due")
    trade = dict(coin="BTC", tid="T3", block_time=at, aggressor="SELL", px="84500", qty="0.002")
    funding = dict(settlement_ms=at, oracle_px="84000", rate="0.0001")
    facts = [("trade", "Trade", trade), ("fund", "FundingSettled", funding)]
    if funding_first:
        facts.reverse()
    # Stop is latched before the final print, but cancellation has not taken effect.
    batch = [
        ("trigger", "Mark", {"mark": "84000"}),
        *facts,
        ("fresh", "Book", dict(book_id="fresh", bids=[["83900", "1"]], asks=[["83901", "1"]])),
        ("old-add", "Command", events("risk_rejected")[-1].payload),
        ("duplicate-print", "Trade", trade),
        ("duplicate-settlement", "FundingSettled", funding),
    ]
    return prefix, [
        Event.parse(dict(event_id=name, recv_ms=at, seq=i, kind=kind, payload=payload))
        for i, (name, kind, payload) in enumerate(batch, prefix[-1].seq + 1)
    ]


class ConcurrentEventsTests(unittest.TestCase):
    def test_trade_precedes_cancel_and_stop_uses_actual_inventory(self):
        # Settlement uses the position observed at its sequence number, not end-of-ms size.
        for first, qty, payment, cash in [
            (False, ".012", "-.1008", "4992.09404"),
            (True, ".010", "-.084", "4992.11084"),
        ]:
            with self.subTest(funding_first=first):
                prefix, batch = collision(funding_first=first)
                state = None
                for event in prefix:
                    state, _ = step_group(state, [event])
                self.assertEqual(state.orders["open"].status, "CANCEL_PENDING")
                self.assertEqual(state.timers["CANCEL/open"][0], batch[0].recv_ms)
                self.assertEqual(state.account.qty, D(".010"))
                final, records = step_group(state, batch)
                self.assertEqual(final.version, state.version + 1)
                order = final.orders["open"]
                self.assertEqual(
                    (order.status, order.filled, order.canceled), ("CANCELED", D(".012"), D(".008"))
                )
                self.assertEqual(
                    [r["reason"] for r in records if r["kind"] == "REJECTED"], ["STALE_DECISION"]
                )
                self.assertNotIn("add", final.orders)
                self.assertEqual([r["reason"] for r in records if r["kind"] == "PROTECTION"], ["STOP"])
                self.assertEqual(
                    [
                        (f["side"], f["qty"], f["px"], f["fee"])
                        for f in final.fills
                        if f["time_ms"] == final.now
                    ],
                    [
                        (1, D(".002"), D("84500"), D(".02535")),
                        (-1, D(".012"), D("83900"), D(".45306")),
                    ],
                )
                self.assertEqual([f["qty"] for f in final.funding], [D(qty)])
                a = final.account
                self.assertEqual(
                    (a.qty, a.realized, a.fees, a.funding, a.cash),
                    (0, D("-7.2"), D(".60516"), D(payment), D(cash)),
                )
                self.assertEqual([r["net"] for r in final.rounds], [D(cash) - 5000])
                self.assertIsNone(final.plan)
                self.assertFalse(final.live())
                self.assertFalse(final.queues)
                self.assertEqual(step_group(final, batch), (final, []))

    def test_restart_before_collision_and_redelivery_after_commit(self):
        prefix, batch = collision()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "collision.sqlite"
            with Store(path) as store:
                before = replay(store, prefix)
            expected, records = step_group(before, batch)
            with Store(path) as store:
                self.assertEqual(replay(store, batch), expected)
                self.assertEqual(list(store.history())[-1], batch)
                committed = list(store.records())
                self.assertEqual(committed[-len(records) :], records)
            with Store(path) as store:
                self.assertEqual(store.apply_group(batch), records)
                self.assertEqual(store.state, expected)
                self.assertEqual(list(store.records()), committed)
                self.assertEqual(len(list(store.history())), len(prefix) + 1)
                self.assertTrue(store.verify())
