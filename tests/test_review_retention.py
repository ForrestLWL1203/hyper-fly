"""Prune only old committed review details. All databases use synthetic calls."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fly.decision.prompt import ROOT_PROMPT_HEADER
from fly.market.model import canonical, digest
from fly.models.budget import Budget
from fly.review import history, retention
from fly.runtime.audit import _review_budget, _review_ids
from tests.test_model_budget import bill, claim
from tests.test_review_prompt import PRIOR, brief
from tests.test_review_window import HOUR, NOON


SID = "session1"
STEP = 12 * HOUR
OLD = NOON + 90 * 24 * HOUR


class ReviewRetentionTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = history._path(self.out)

    def prepare(self, i, session=SID):
        data = brief()
        data.update(
            session=session,
            start_ms=NOON + i * STEP,
            end_ms=NOON + (i + 1) * STEP,
            style_hash=digest(ROOT_PROMPT_HEADER + data["current_style"]),
        )
        return history._prepare_brief(self.out, data)

    def add(self, i, action="TRY", session=SID, *, attempt_only=False):
        prepared = self.prepare(i, session)
        data = prepared["brief"]
        end = data["end_ms"]
        self.assertTrue(history.claim(self.out, prepared, applied_end=data["start_ms"], now_ms=end))
        if not attempt_only:
            reply = dict(PRIOR, action=action, id=prepared["request"]["id"])
            if action != "TRY":
                reply["guidance"] = None
            history.commit(self.out, prepared, canonical(reply), now_ms=end + 1, owner="owner")
        return prepared

    def rows(self, session=SID):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT * FROM reviews_v1 WHERE session=? ORDER BY end_ms", (session,)
            ).fetchall()

    def run_once(self, now=OLD):
        return retention.maintain(self.out, session=SID, now_ms=now)

    def totals(self):
        return retention.totals(self.out, session=SID)

    def test_missing_and_legacy_history(self):
        self.assertEqual((self.run_once(), self.totals()["archived"]), (0, 0))
        self.assertFalse(self.path.parent.exists())
        for i in range(4):
            self.add(i)
        before = self.rows()
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            # Migrate a journal from before the first claim-clock column.
            db.execute("CREATE TABLE legacy AS SELECT session,end_ms,request_id FROM attempts_v1")
            db.execute("DROP TABLE attempts_v1")
            self.assertEqual(self.run_once(), 0)
            self.assertEqual(self.rows(), before)
            db.execute("ALTER TABLE legacy RENAME TO attempts_v1")
            db.execute("DELETE FROM attempts_v1 WHERE end_ms=?", (before[0][1],))
        self.assertEqual(self.run_once(), 1)
        self.assertEqual(self.rows(), before[:1] + before[-2:])
        self.assertEqual(history.last_attempt(self.out, SID), (before[-1][1],) * 2)
        self.assertEqual(self.run_once(), 0)

    def test_unrelated_and_redirected_history_are_never_modified(self):
        self.path.parent.mkdir()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE other (id TEXT PRIMARY KEY)")
            mode = db.execute("PRAGMA journal_mode").fetchone()
            with self.assertRaisesRegex(ValueError, "UNKNOWN_REVIEW_SCHEMA"):
                self.run_once()
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), mode)
        target = self.path.rename(self.out / "other.sqlite")
        self.path.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "UNSAFE_REVIEW_HISTORY"):
            self.run_once()

    def test_old_proposals_protect_active_pair_claims_billing_and_next_prompt(self):
        first = self.add(0, action="KEEP")
        self.assertEqual(self.run_once(), 0)
        self.assertFalse(first["previous"])
        self.add(1, action="REVERT")
        self.add(2)
        self.add(3)
        self.add(4)
        for i in range(3):
            self.add(i, session="other")
        others = self.rows("other")
        before = self.rows()
        active = history.latest(self.out, SID)
        prior = self.prepare(4)
        following = self.prepare(5)
        self.assertIsNotNone(prior["previous"])
        self.assertIsNotNone(following["previous"])
        self.add(5, attempt_only=True)
        last = history.last_attempt(self.out, SID)
        ids = _review_ids(self.out, SID)
        with Budget(self.out / "costs.sqlite") as db:
            for rid in ids:
                self.assertTrue(claim(db, rid, daily_limit="5")["allowed"])
                bill(db, rid)
            snapshot = _review_budget(self.out, SID, db, set(ids[:2]))
            self.assertEqual(snapshot["billed"], len(ids))
            self.assertEqual(self.run_once(), 3)
            self.assertEqual(_review_budget(self.out, SID, db, set(ids[:2])), snapshot)
        self.assertEqual(self.rows(), before[-2:])
        self.assertEqual(self.rows("other"), others)
        self.assertEqual(_review_ids(self.out, SID), ids)
        self.assertEqual(history.latest(self.out, SID), active)
        self.assertEqual(history.last_attempt(self.out, SID), last)
        self.assertEqual(self.prepare(4), prior)
        self.assertEqual(self.prepare(5), following)
        self.assertFalse(history.claim(self.out, first, applied_end=0))
        self.assertEqual(self.run_once(), 0)
        self.assertEqual(retention.totals(self.out, session="other")["archived"], 0)
        counts = self.totals()
        self.assertEqual(counts["archived"], 3)
        self.assertEqual(counts["actions"], dict(KEEP=1, REVERT=1, TRY=1))
        self.assertEqual(counts["assessments"]["UNVERIFIED"], 3)
        self.assertEqual(counts["last_end_ms"], before[2][1])
        size = sum(len(text.encode()) for row in before[:-2] for text in row[4:7])
        self.assertEqual(counts["payload_bytes"], size)

    def test_cutoff_and_unexpired_proposal(self):
        for i in range(4):
            self.add(i)
        first_recorded = self.rows()[0][2]
        now = first_recorded + retention.RETENTION_MS
        self.assertEqual(self.run_once(now), 0)
        self.assertEqual(self.run_once(now + 1), 1)
        with patch.object(history, "expires", return_value=OLD + 1):
            self.assertEqual(self.run_once(), 0)
        self.assertEqual(len(self.rows()), 3)
        self.assertEqual(self.run_once(), 1)

    def test_bounded_batches_and_checksum(self):
        n = retention.BATCH_SIZE
        for i in range(n + 5):
            self.add(i)
        self.assertEqual(self.run_once(), n)
        self.assertEqual(self.totals()["archived"], n)
        self.assertEqual(self.run_once(), 3)
        self.assertEqual(self.run_once(), 0)
        self.assertEqual(self.totals()["archived"], n + 3)
        self.add(n + 5)
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute("UPDATE review_totals_v1 SET payload='{}'")
        before = self.rows()
        with self.assertRaisesRegex(ValueError, "CORRUPT_REVIEW_TOTALS"):
            self.run_once()
        self.assertEqual(self.rows(), before)

    def test_write_failure_rolls_back_entire_batch(self):
        for i in range(4):
            self.add(i)
        before = self.rows()
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute(
                f"""CREATE TRIGGER fail BEFORE DELETE ON reviews_v1 WHEN OLD.end_ms={before[1][1]}
                    BEGIN SELECT RAISE(ABORT, 'test'); END"""
            )
            with self.assertRaises(sqlite3.IntegrityError):
                self.run_once()
            self.assertEqual(self.rows(), before)
            self.assertEqual(self.totals()["archived"], 0)
            db.execute("DROP TRIGGER fail")
        self.assertEqual(self.run_once(), 2)
        self.assertEqual(self.totals()["archived"], 2)
        self.add(4)
        before = self.rows()
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute(
                """CREATE TRIGGER fail BEFORE UPDATE ON review_totals_v1
                   BEGIN SELECT RAISE(IGNORE); END"""
            )
        with self.assertRaisesRegex(ValueError, "REVIEW_TOTALS_NOT_WRITTEN"):
            self.run_once()
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.totals()["archived"], 2)

    def test_changed_snapshot_and_corrupt_detail(self):
        for i in range(4):
            self.add(i)
        before = self.rows()
        validate = retention._validate

        def change_after_read(*args):
            with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
                db.execute("UPDATE reviews_v1 SET brief='{}' WHERE end_ms=?", (before[1][1],))
            return validate(*args)

        with patch.object(retention, "_validate", side_effect=change_after_read):
            self.assertEqual(self.run_once(), 0)
        with self.assertRaisesRegex(ValueError, "CORRUPT_REVIEW_DETAIL"):
            self.run_once()
        self.assertEqual(len(self.rows()), len(before))
        self.assertEqual(self.totals()["archived"], 0)
