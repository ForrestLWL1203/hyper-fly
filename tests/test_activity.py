"""The ledger remains usable across decision intervals and reader failures."""

import unittest
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

from fly.model import Event
from fly.replay import replay
from fly.store import Store
from tests.support import events


class ActivityTests(unittest.TestCase):
    def test_five_minutes_without_decisions_and_retry_after_reopen(self):
        seq = events("ioc_partial_stop")
        with TemporaryDirectory() as folder:
            path = Path(folder) / "state.sqlite"
            with Store(path) as db:
                state = replay(db, seq[:11])
                self.assertEqual(state.account.qty, D(".015"))
                last_seen = db.last_batch
                replay(db, seq[11:])
                db.apply_once(Event("awake", 17, state.now + 300000, "Clock", {}))
                records = list(db.records(after_batch=last_seen))
                through = db.last_batch
            with Store(path, readonly=True) as db:
                self.assertEqual(records, list(db.records(after_batch=last_seen)))
                self.assertEqual(list(db.records(after_batch=through)), [])
                self.assertEqual(db.state.account.qty, 0)
                (triggered,) = [r for r in records if r["kind"] == "STOP_TRIGGERED"]
                (closed,) = [r for r in records if r["kind"] == "ROUND_CLOSED"]
                (trade,) = [r for r in records if r["kind"] == "FILL"]
                self.assertEqual(triggered["time_ms"], seq[-2].recv_ms)
                self.assertEqual((triggered["mark"], triggered["stop"]), (84000, 84000))
                self.assertEqual(trade["time_ms"], seq[-1].recv_ms)
                self.assertEqual((trade["qty"], trade["px"]), (D(".015"), 83900))
                self.assertEqual(closed["net"], D("-7.118"))
                self.assertEqual(closed["reason"], "STOP")
                self.assertTrue(db.verify())
                with self.assertRaisesRegex(ValueError, "INVALID_BATCH"):
                    list(db.records(after_batch=through + 1))
