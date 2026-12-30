"""Compact session journals must behave exactly like the original reducer."""

import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from fly.model import Event
from fly.store import Store
from tests.support import events


def stage(state, records):
    return {"seq": state.seq}, {"count": len(records)} if records else {}


class LiveStoreTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "live.sqlite"

    def test_review_replay_rejects_inconsistent_records_and_state(self):
        with Store(self.path, compact=True) as db:
            group = [events()[0]]
            db.apply_group(group, stage=stage)
            state, _ = db.replay_committed(None, 1, group)
            db.check_replay_cut(1, state)
            db.db.execute("UPDATE batches SET records_hash='bad', state_hash='bad' WHERE id=1")
            with self.assertRaisesRegex(ValueError, "REPLAY_MISMATCH:batch=1"):
                db.replay_committed(None, 1, group)
            with self.assertRaisesRegex(ValueError, "REPLAY_MISMATCH:batch=1"):
                db.check_replay_cut(1, state)

    def test_modes_are_explicit_for_writers_and_automatic_for_readers(self):
        initial = events()[0]
        with Store(self.path, compact=True) as db:
            self.assertTrue(db.compact)
            with self.assertRaisesRegex(ValueError, "SESSION_STAGE_REQUIRED"):
                db.apply_once(initial)
            db.apply_group([initial], stage=stage)
            with self.assertRaisesRegex(ValueError, "ALREADY_INITIALIZED"):
                db.preview([replace(initial, event_id="another", seq=2, recv_ms=initial.recv_ms + 1)])
        with self.assertRaisesRegex(ValueError, "COMPACT_MODE_MISMATCH"):
            Store(self.path)
        with Store(self.path, readonly=True) as reader:
            self.assertTrue(reader.compact)
            self.assertTrue(reader.verify())
            self.assertEqual(reader.decision_checkpoint(), {"seq": 1})
        plain = self.path.with_name("plain.sqlite")
        with Store(plain) as writer:
            self.assertFalse(writer.compact)
            state, records = writer.preview([initial])
            self.assertIsNone(writer.state)
            self.assertEqual(writer.apply_once(initial), records)
            self.assertEqual(writer.state, state)
        with self.assertRaisesRegex(ValueError, "COMPACT_MODE_MISMATCH"):
            Store(plain, compact=True)

    def test_preview_execution_and_replay_match_normal_journal(self):
        for case in ("ioc_partial_stop", "alo_cancel_stop"):
            path = self.path.with_name(case + ".sqlite")
            with (
                self.subTest(case=case),
                Store(path, compact=True) as db,
                Store(path.with_suffix(".plain")) as plain,
            ):
                stream = events(case)
                stream[0].payload["execution_version"] = 2
                expense = Event(
                    "bill",
                    stream[-1].seq + 1,
                    stream[-1].recv_ms + 1,
                    "Expense",
                    {"source": "api", "item_id": "bill", "amount": "0.01"},
                )
                for event in (
                    *stream,
                    expense,
                    replace(
                        expense, event_id="retry", seq=expense.seq + 1, recv_ms=expense.recv_ms + 1
                    ),
                ):
                    before, batch = db.state, db.last_batch
                    preview, records = db.preview([event])
                    self.assertEqual(db.state, before)
                    self.assertEqual(db.last_batch, batch)
                    self.assertEqual(db.apply_group([event], stage=stage), records)
                    self.assertEqual(plain.apply_once(event), records)
                    expected = plain.state
                    expected.identities = {
                        k: v
                        for k, v in expected.identities.items()
                        if not k.startswith(("event/", "trade/", "book/"))
                    }
                    self.assertEqual(preview, expected)
                    self.assertEqual(db.state, expected)
                self.assertIn("cost/api/bill", db.state.identities)
                self.assertEqual(len(db.state.costs), 1)
                self.assertTrue(db.verify())
            with Store(path, readonly=True) as reader:
                self.assertEqual(reader.state, expected)
                self.assertTrue(reader.verify())

    def test_market_and_event_conflicts_after_reopen_keep_the_first_payload(self):
        initial, _, book, _, _, trade = events("alo_cancel_stop")[:6]
        with Store(self.path, compact=True) as db:
            db.apply_group([initial], stage=stage)
            db.apply_group([book], stage=stage)
            twin = replace(trade, event_id="twin", seq=7)
            records = db.apply_group([trade, trade, twin], stage=stage)
            self.assertEqual([r["kind"] for r in records], ["DUPLICATE"])
        with Store(self.path, compact=True) as db:
            self.assertEqual(db.apply_group([trade], stage=stage), records)
            self.assertEqual(db.last_batch, 3)
            # A conflicting event id is rejected before the book is processed.
            # Its otherwise fresh physical id must still be usable later.
            t = trade.recv_ms
            conflict = replace(book, seq=8, recv_ms=t + 1, payload=book.payload | {"book_id": "fresh"})
            state, records = db.preview([conflict])
            self.assertTrue(state.frozen)
            self.assertFalse(db.state.frozen)
            self.assertEqual(db.apply_group([conflict], stage=stage), records)
            self.assertEqual(records[0]["key"], "event/" + book.event_id)
            self.assertEqual(db.apply_group([conflict], stage=stage), records)
            valid = replace(conflict, event_id="valid", seq=9, recv_ms=t + 2)
            self.assertEqual(db.apply_group([valid], stage=stage), [])
            variants = [
                (book, {"asks": [["84502", "1"]]}),
                (trade, {"qty": "0.03"}),
            ]
            for i, (event, changed) in enumerate(variants):
                a = replace(
                    event,
                    event_id=f"changed{i}",
                    seq=10 + i * 2,
                    recv_ms=t + 3 + i,
                    payload=event.payload | changed,
                )
                b = replace(event, event_id=f"same{i}", seq=a.seq + 1, recv_ms=a.recv_ms)
                result = db.apply_group([a, b], stage=stage)
                self.assertEqual([r["kind"] for r in result], ["CONFLICT", "DUPLICATE"])
            self.assertEqual(db.db.execute("SELECT COUNT(*) FROM market_keys").fetchone()[0], 3)
            state = None
            for batch, group in enumerate(db.history(), 1):
                state, _ = db.replay_committed(state, batch, group)
                db.check_replay_cut(batch, state)
            self.assertEqual(state, db.state)
            self.assertTrue(db.verify())

    def test_stage_failure_rolls_back_references_and_preview_remains_valid(self):
        initial, _, book = events()[:3]
        with Store(self.path, compact=True) as db:
            db.apply_group([initial], stage=stage)
            expected = db.preview([book])

            def fail(*_):
                self.assertEqual(db.db.execute("SELECT COUNT(*) FROM market_keys").fetchone()[0], 1)
                raise RuntimeError("stage failed")

            with self.assertRaisesRegex(RuntimeError, "stage failed"):
                db.apply_group([book], stage=fail)
            self.assertEqual(db.last_batch, 1)
            self.assertEqual(db.db.execute("SELECT COUNT(*) FROM market_keys").fetchone()[0], 0)
            self.assertEqual(db.preview([book]), expected)
            db.apply_group([book], stage=stage)
            self.assertTrue(db.verify())

    def test_missing_or_retargeted_index_fails_recovery_and_replay(self):
        initial, _, book = events()[:3]
        for name, mutation in (
            ("missing", "DELETE FROM market_keys"),
            ("earlier", "UPDATE market_keys SET batch=1"),
            ("later", "UPDATE market_keys SET batch=3"),
            ("extra", "INSERT INTO market_keys VALUES('book/fake',2,0)"),
        ):
            path = self.path.with_name(name + ".sqlite")
            with self.subTest(name=name), Store(path, compact=True) as db:
                for event in (
                    initial,
                    book,
                    replace(book, event_id="again", seq=4, recv_ms=book.recv_ms + 1),
                ):
                    db.apply_group([event], stage=stage)
                db.db.execute(mutation)
                with self.assertRaisesRegex(ValueError, "REPLAY_MISMATCH:market_keys"):
                    db.verify()
            with self.assertRaisesRegex(ValueError, "CORRUPT_TABLE:market_keys"):
                Store(path, readonly=True)

    def test_market_history_does_not_accumulate_in_checkpoint(self):
        initial, _, book = events()[:3]
        with Store(self.path, compact=True) as db:
            db.apply_group([initial], stage=stage)
            for i in range(60):
                key = f"sample-{i:02}"
                current = Event(key, i + 2, book.recv_ms + i, "Book", book.payload | {"book_id": key})
                db.apply_group([current], stage=stage)
                size = db.db.execute("SELECT length(payload) FROM checkpoint").fetchone()[0]
                if i == 0:
                    first = size
                self.assertLessEqual(size, first + 10)
            self.assertEqual(db.state.identities, {})
            self.assertEqual(db.db.execute("SELECT COUNT(*) FROM market_keys").fetchone()[0], 60)
            self.assertEqual(db.last_batch, 61)
            self.assertTrue(db.verify())
