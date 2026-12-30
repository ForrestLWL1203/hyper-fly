"""Validate the logical batch hash across physical checkpoint representations."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fly.model import Event
from fly.runtime import compact_state
from fly.store import Store, _digest, _pack, _unpack
from tests import test_runtime_resume as fixture
from tests.support import events
from tests.test_live_store import stage


class CompactStateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def ledger(self):
        return self.enterContext(Store(self.root / "paper.sqlite", compact=True))

    def roundtrip(self, ledger):
        before = _pack(ledger.state)
        serialized = compact_state.pack(ledger.state)
        self.assertTrue(compact_state.is_compact(serialized))
        self.assertLess(len(serialized), len(before))
        restored = compact_state.unpack(ledger.db, serialized)
        self.assertEqual(_pack(restored), before)
        self.assertEqual(
            _digest(_pack(restored)),
            ledger.db.execute("SELECT state_hash FROM batches ORDER BY id DESC LIMIT 1").fetchone()[0],
        )
        return serialized

    def test_exact_typed_state_on_each_fill_cancel_receipt_and_exit(self):
        for scenario in (
            "ioc_partial_stop",
            "alo_cancel_stop",
            "alo_expiry_ioc",
            "ladder_stop",
            "risk_rejected",
            "exposure_buffer",
        ):
            for version in (1, 2):
                path = self.root / f"{scenario}-{version}.sqlite"
                with self.subTest(scenario=scenario, version=version), Store(path, compact=True) as db:
                    inputs = events(scenario)
                    inputs[0].payload["execution_version"] = version
                    for event in inputs:
                        db.apply_group([event], stage=stage)
                        self.roundtrip(db)
                    self.assertTrue(db.verify())

    def test_insertion_order_of_orders_fills_costs_and_late_funding_is_logical(self):
        db = self.ledger()
        inputs = events()
        for event in inputs:
            db.apply_group([event], stage=stage)

        def send(kind, **values):
            at = db.state.now + 1
            db.apply_group([Event(f"x-{at}", db.state.seq + 1, at, kind, values)], stage=stage)

        for item_id in ("z", "a"):
            send("Expense", source="api", item_id=item_id, amount="0.010000")
        for when in (inputs[-1].recv_ms, inputs[4].recv_ms):
            send("FundingSettled", settlement_ms=when, rate="0.000100", oracle_px="85000")
        self.assertEqual(len(db.state.funding), 3)
        self.assertNotEqual(
            [f["settlement_ms"] for f in db.state.funding],
            sorted(f["settlement_ms"] for f in db.state.funding),
        )
        for table in ("orders", "fills", "costs"):
            db.db.execute(f"UPDATE {table} SET rowid=10000 WHERE rowid=1")
        db.db.execute("PRAGMA reverse_unordered_selects=ON")
        self.roundtrip(db)

    def test_zero_late_funding_can_change_closed_round_decimal_scale(self):
        db = self.ledger()
        inputs = events("alo_cancel_stop")
        for event in inputs:
            db.apply_group([event], stage=stage)
        before = db.state.rounds[0]["net"]
        payload = dict(
            settlement_ms=inputs[-1].recv_ms - 1, rate="0.0000000000000", oracle_px="85000.10000"
        )
        event = Event("late", db.state.seq + 1, db.state.now + 1, "FundingSettled", payload)
        db.apply_group([event], stage=stage)
        after = db.state.rounds[0]["net"]
        self.assertEqual(before, after)
        self.assertNotEqual(str(before), str(after))
        self.roundtrip(db)
        self.assertTrue(db.verify())

    def test_missing_or_duplicate_projection_never_silently_shortens_the_checkpoint(self):
        db = self.ledger()
        for event in events():
            db.apply_group([event], stage=stage)
        payload = self.roundtrip(db)
        for statement in (
            "DELETE FROM orders WHERE rowid=1",
            "DELETE FROM fills WHERE rowid=1",
            "DELETE FROM funding",
            "DELETE FROM rounds",
            "UPDATE rounds SET ordinal=100 WHERE ordinal=0",
            "INSERT INTO costs VALUES('x','x','1','null')",
            "UPDATE fills SET fill_id='unknown' WHERE rowid=1",
        ):
            with self.subTest(statement=statement):
                db.db.execute("SAVEPOINT corrupt")
                try:
                    db.db.execute(statement)
                    with self.assertRaisesRegex(ValueError, "CORRUPT_CHECKPOINT"):
                        compact_state.unpack(db.db, payload)
                finally:
                    db.db.execute("ROLLBACK TO corrupt")
                    db.db.execute("RELEASE corrupt")

    def test_bad_or_oversize_encoding_rejected_and_valid_large_ledger_falls_back(self):
        db = self.ledger()
        db.apply_group([events()[0]], stage=stage)
        good = self.roundtrip(db)
        for bad in (good[:-4], good + "AAAA", good[: len(compact_state._PREFIX)] + "*"):
            with self.assertRaisesRegex(ValueError, "CORRUPT_CHECKPOINT"):
                compact_state.unpack(db.db, bad)
        with patch.object(compact_state, "_MAX_BYTES", 32):
            with self.assertRaisesRegex(ValueError, "CORRUPT_CHECKPOINT"):
                compact_state.unpack(db.db, good)
            legacy = compact_state.pack(db.state)
            self.assertEqual(legacy, _pack(db.state))
            self.assertEqual(_pack(compact_state.unpack(None, legacy)), legacy)

    def test_live_session_can_load_the_previous_layout_then_resume_and_verify(self):
        case = fixture.ResumeTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.opened()
        db = case.store
        raw = db.db.execute("SELECT payload FROM checkpoint").fetchone()[0]
        self.assertTrue(compact_state.is_compact(raw))
        legacy = _pack(db.state)
        self.assertLess(len(raw), len(legacy))
        self.assertEqual(_pack(compact_state.unpack(db.db, raw)), legacy)
        db.db.execute("UPDATE checkpoint SET payload=?", (legacy,))
        self.assertTrue(db.verify())
        db.close()
        with Store(case.file, readonly=True) as reader:
            self.assertEqual(_pack(reader.state), legacy)
        case.start(500)
        case.warm(500)
        raw = case.store.db.execute("SELECT payload FROM checkpoint").fetchone()[0]
        self.assertTrue(compact_state.is_compact(raw))
        self.assertEqual(case.store.state.account.qty, _unpack(legacy).account.qty)
        self.assertTrue(case.store.verify())

    def test_live_checkpoint_rejects_plausible_projection_with_wrong_logical_hash(self):
        case = fixture.ResumeTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.opened()
        db = case.store.db
        payload = db.execute("SELECT payload FROM fills LIMIT 1").fetchone()[0]
        fill = _unpack(payload)
        fill["fee"] += 1
        db.execute("UPDATE fills SET payload=?,fee=?", (_pack(fill), str(fill["fee"])))
        with self.assertRaisesRegex(ValueError, "CORRUPT_CHECKPOINT"):
            with Store(case.file, readonly=True):
                self.fail("must reject altered history")
