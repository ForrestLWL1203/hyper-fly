"""Old rejections remain auditable without limiting the next command."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.model import Event
from fly.store import Store
from tests.support import rows


class HistoricalOrderTests(TestCase):
    def test_old_refusal_then_same_ladder_accepted_while_still_holding(self):
        # Captured before retiring the single-order setting for this exact input.
        recorded = (
            "3ee0ff81b6b2b03dd8012ca6c75b171a5334f92f552f385ba831c257d547dfed",
            "e831cd634825490c55b7611e50660cf6f76ba9310e74934a8f05619a22db60b4",
        )
        path = Path(self.enterContext(TemporaryDirectory())) / "prior.sqlite"
        inputs = rows("ladder_stop")[:6]
        inputs[0]["payload"]["allow_multiple_resting_orders"] = False
        with Store(path) as db:
            for row in inputs[:5]:
                db.apply_once(Event.parse(row))
            old = Event.parse(inputs[5])
            log = db._commit([old], stage=None, expected=recorded)
            self.assertEqual(log[0]["reason"], "MULTIPLE_DISABLED")
            self.assertEqual(
                db.db.execute("SELECT records_hash,state_hash FROM batches WHERE id=6").fetchone(),
                recorded,
            )
        with Store(path) as db:
            renewed = dict(
                inputs[5],
                event_id="retry",
                recv_ms=old.recv_ms + 1,
                seq=old.seq + 1,
                payload=dict(old.payload, command_id="retry", decision_id="retry"),
            )
            log = db.apply_once(Event.parse(renewed))
            self.assertEqual(log[0]["kind"], "APPROVED")
            self.assertEqual(len(db.state.live()), 3)
            self.assertEqual(db.state.config_version, 1)
            self.assertTrue(db.verify())
            # The review path reads archived batches independently of full verification.
            state = None
            for batch, group in enumerate(db.history(checked=True), 1):
                state, _ = db.replay_committed(state, batch, group)
                db.check_replay_cut(batch, state)
            self.assertEqual(state, db.state)
