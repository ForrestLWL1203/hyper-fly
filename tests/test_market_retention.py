"""Exercise live-paper maintenance with real SQLite transactions and synthetic quotes."""

from decimal import Decimal as D
import sqlite3
import unittest
from unittest.mock import patch

from fly.runtime import retention
from fly.runtime.audit import audit
from tests import test_review_window as fixture
from tests.market.test_paper import T, book, mark, settlement, stream, trade
from tests.test_review_window import NOON


class MarketRetentionTests(unittest.TestCase):
    def setUp(self):
        a = self.a = fixture.WindowTests()
        self.addCleanup(a.doCleanups)
        a.start(-1000)
        a.answer(-1000, "OPEN")
        at = NOON - T
        timed = book(at - 880)
        timed[2]["book_id"] = f"hl:{NOON - 880}"
        for item in stream(
            mark(at - 880, "48035"),
            timed,
            mark(at - 750, "47950"),
            trade(at - 640, "t1", "0.02"),
            settlement(at - 500, at - 560),
            book(at - 450),  # Synthetic, non-expiring identity. Must be retained.
        ):
            a.session.add(item)
        a.feed(0, 48300)
        a.answer(0, "WAIT", held=True)
        for item in stream(mark(at + 500, "48010")):
            a.session.add(item)
        a.session.close(NOON + retention.AGE_MS + 250)
        self.root = a.path.parent
        self.sid = a.session.recorder.session
        self.anchor = self.batches()[0]

    def maintain(self, **opts):
        db = self.a.db
        settings = dict(session=self.sid, now_ms=db.state.now, confirmed_batch=db.last_batch)
        return retention.maintain(self.root, **(settings | opts))

    def batches(self):
        return {
            t - NOON: b for b, t in self.a.db.db.execute("SELECT id,recv_ms FROM batches ORDER BY id")
        }

    def journal(self):
        db = self.a.db.db
        return {
            table: db.execute(f"SELECT * FROM {table} ORDER BY 1,2").fetchall()
            for table in ("batches", "inputs", "market_keys", "journal_seal")
        }

    def test_only_aged_market_batches_removed_while_holding_and_audit_unchanged(self):
        a = self.a
        before = audit(self.root)
        original = self.batches()
        self.assertEqual(a.db.state.account.qty, D("0.01"))
        self.assertEqual(a.db.state.account.funding, D("-0.048"))
        self.assertIsNone(before["replay_boundary"])
        seal = self.maintain()
        self.assertEqual(seal["batch"], self.anchor)
        self.assertEqual(seal["through_ms"], NOON)
        self.assertEqual((seal["removed"], seal["inputs"]), (3, 4))
        for offset in (-880, -750, -640):
            del original[offset]
        # Both the trigger and settlement remain, as does the younger, effect-free mark.
        self.assertEqual(self.batches(), original)
        self.assertEqual(audit(self.root), dict(before, replay_boundary=seal))
        self.assertTrue(a.db.verify())
        with self.assertRaisesRegex(ValueError, "OUTSIDE_REPLAY_HISTORY"):
            list(a.db.history())
        saved = self.journal()
        self.assertEqual(self.maintain(), seal)
        self.assertEqual(self.journal(), saved)

    def test_small_cleanups_progress_past_multiple_fully_protected_pages(self):
        # The first two pages contain an OPEN and the initial fill. Neither is disposable.
        before = self.batches()
        self.maintain(limit=1)
        self.assertEqual(self.batches(), before)
        for _ in range(self.anchor + 1):
            self.maintain(limit=1)
        seal = self.a.db.replay_boundary()
        self.assertIsNotNone(seal)
        self.assertEqual((seal["removed"], seal["inputs"]), (3, 4))
        self.assertEqual(before.keys() - self.batches().keys(), {-880, -750, -640})
        self.assertTrue(audit(self.root)["replay_verified"])

    def test_age_and_last_confirmed_decision_both_bound_the_cut(self):
        before = self.journal()
        self.maintain(now_ms=NOON + retention.AGE_MS - 1)
        self.maintain(confirmed_batch=self.anchor - 1)
        with self.assertRaisesRegex(ValueError, "WRONG_SESSION"):
            self.maintain(session="another-session")
        self.assertEqual(self.journal(), before)
        seal = self.maintain(now_ms=NOON + retention.AGE_MS, confirmed_batch=self.anchor)
        self.assertEqual(seal["batch"], self.anchor)

    def test_abort_after_deletes_rolls_back_market_keys_inputs_and_boundary_together(self):
        sql = self.a.db.db
        before = self.journal()
        sql.execute(
            """CREATE TRIGGER fail_before_seal BEFORE INSERT ON journal_seal
               BEGIN SELECT RAISE(ABORT, 'synthetic seal failure'); END"""
        )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic seal failure"):
            self.maintain()
        self.assertEqual(self.journal(), before)
        self.assertTrue(self.a.db.verify())
        sql.execute("DROP TRIGGER fail_before_seal")
        self.assertEqual(self.maintain()["removed"], 3)

    def test_concurrent_pin_aborts_stale_cleanup_and_survives_fresh_pass(self):
        before = self.journal()
        pinned = self.batches()[-640]
        removable = retention._removable

        def concurrent_write(reader, batch, expected):
            count = removable(reader, batch, expected)
            if batch == pinned:
                self.assertEqual(count, 1)
                # The original live writer commits a duplicate identity while
                # the housekeeping connection still has a read-only WAL snapshot.
                self.a.db.db.execute("INSERT INTO market_pins(batch) VALUES (?)", (batch,))
            return count

        with patch.object(retention, "_removable", side_effect=concurrent_write):
            with self.assertRaises(sqlite3.OperationalError) as conflict:
                self.maintain()
        self.assertEqual(conflict.exception.sqlite_errorcode & 255, sqlite3.SQLITE_BUSY)
        self.assertEqual(self.journal(), before)
        self.assertEqual(self.maintain()["removed"], 2)
        self.assertEqual(self.batches()[-640], pinned)
        self.assertTrue(audit(self.root)["replay_verified"])

    def test_corrupt_last_decision_cannot_confirm_market_cleanup(self):
        self.a.db.db.execute("UPDATE decision_state SET checksum='broken'")
        before = self.journal()
        with self.assertRaisesRegex(ValueError, "CORRUPT_DECISION_STATE"):
            self.maintain()
        self.assertEqual(self.journal(), before)

    def test_old_fill_tampering_is_detected_even_before_replay_boundary(self):
        self.maintain()
        self.a.db.db.execute("UPDATE events SET payload='{}' WHERE kind='FILL'")
        with self.assertRaisesRegex(ValueError, "CORRUPT_EVENTS"):
            audit(self.root)

    def test_damaged_candidate_is_not_deleted(self):
        sql = self.a.db.db
        sql.execute("UPDATE inputs SET payload='{}' WHERE batch=?", (self.batches()[-750],))
        before = self.journal()
        with self.assertRaisesRegex(ValueError, "CORRUPT_MARKET_INPUT"):
            self.maintain()
        self.assertEqual(self.journal(), before)

    def test_damaged_anchor_cannot_authorize_first_cleanup(self):
        self.a.db.db.execute("UPDATE review_cuts SET packed=x'00' WHERE batch=?", (self.anchor,))
        before = self.journal()
        with self.assertRaisesRegex(ValueError, "CORRUPT_REVIEW_CUT"):
            self.maintain()
        self.assertEqual(self.journal(), before)

    def test_corrupt_quote_reference_cannot_be_erased_by_housekeeping(self):
        batch = self.batches()[-880]
        sql = self.a.db.db
        self.assertEqual(sql.execute("DELETE FROM market_keys WHERE batch=?", (batch,)).rowcount, 1)
        before = self.journal()
        with self.assertRaisesRegex(ValueError, "CORRUPT_TABLE:market_keys"):
            self.maintain()
        self.assertEqual(self.journal(), before)

    def test_damaged_anchor_cannot_authorize_further_pages(self):
        seal = self.maintain(limit=3)
        self.assertEqual(seal["removed"], 1)
        self.a.db.db.execute("UPDATE review_cuts SET packed=x'00' WHERE batch=?", (self.anchor,))
        before = self.journal()
        with self.assertRaisesRegex(ValueError, "CORRUPT_REVIEW_CUT|INVALID_REPLAY_BOUNDARY"):
            self.maintain()
        self.assertEqual(self.journal(), before)
        with self.assertRaisesRegex(ValueError, "CORRUPT_REVIEW_CUT|INVALID_REPLAY_BOUNDARY"):
            audit(self.root)

    def test_tampered_boundary_is_rejected_by_cleanup_and_audit(self):
        self.maintain()
        self.a.db.db.execute("UPDATE journal_seal SET removed=removed+1")
        before = self.journal()
        with self.assertRaisesRegex(ValueError, "INVALID_REPLAY_BOUNDARY"):
            self.maintain()
        self.assertEqual(self.journal(), before)
        with self.assertRaisesRegex(ValueError, "INVALID_REPLAY_BOUNDARY"):
            audit(self.root)

    def test_resume_close_and_advance_to_next_aged_boundary_without_double_counting(self):
        a = self.a
        first = self.maintain()
        old_stop = a.db.state.plan.stop
        restart = retention.AGE_MS + 500
        a.start(restart, resume=True)
        self.assertEqual(a.session.recorder.session, self.sid)
        self.assertEqual(a.db.state.plan.stop, old_stop)
        self.assertEqual(len(a.db.state.fills), 1)
        a.answer(restart, "CLOSE", held=True)
        a.session.close(NOON + 2 * retention.AGE_MS + 750)
        before = audit(self.root)
        self.assertEqual(before["replay_boundary"], first)
        second = self.maintain()
        self.assertGreater(second["batch"], first["batch"])
        self.assertGreater(second["removed"], first["removed"])
        self.assertNotIn(500, self.batches())
        self.assertEqual(audit(self.root), dict(before, replay_boundary=second))
        state = a.db.state
        self.assertEqual(len(state.fills), 2)
        self.assertEqual(len(state.rounds), 1)
        self.assertEqual(state.account.qty, 0)
        self.assertEqual(state.account.funding, D("-0.048"))
        self.assertEqual(state.account.fees, D("0.432"))
        self.assertEqual(state.rounds[0]["net"], D("-0.5"))
        self.assertEqual(state.account.cash, D("4999.5"))
        self.assertEqual(self.maintain(), second)
