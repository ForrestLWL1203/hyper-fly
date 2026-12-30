"""Cold decision storage must be invisible to audit, feedback, exports and replay."""

import json
from pathlib import Path
from random import Random
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fly.decision import runtime_export
from fly.decision.session import export
from fly.model import Event
from fly.review import cuts
from fly.runtime import log_archive as cold
from fly.runtime.audit import audit
from fly.store import Store, _json
from tests import test_review_runtime as fixture
from tests.support import events
from tests.test_review_window import NOON


class ColdLogTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.out / "paper.sqlite"
        self.session = "offline"
        self.start = events()[0].recv_ms
        self.now = self.start + cold.AGE_MS + 60_000

    def archive(self, now=None):
        return cold.maintain(self.out, session=self.session, now_ms=self.now if now is None else now)

    def prepare(self, count=3, *, noisy=0):
        db = self.enterContext(Store(self.path, compact=True))

        def stage(state, records):
            batch = db.last_batch
            cp = dict(
                sources="live",
                recorder=dict(session=self.session, previous=dict(batch=batch)),
                runtime={},
                rounds={},
                now=state.now,
            )
            if batch > count:
                return cp, {}
            evidence = dict(
                request_id=f"d-{batch}",
                model="mock",
                frame=dict(
                    session=self.session,
                    cut=dict(batch=batch),
                    id=f"id-{batch}",
                    account_version=state.version,
                    body_tokens=1000,
                    text="当前盘口与持仓 📊\n" * 300,
                ),
            )
            if batch > 1:
                evidence["result"] = dict(command_id=f"d-{batch - 1}", action="WAIT")
            if batch <= noisy:
                alphabet = "".join(chr(k) for k in range(33, 127) if k not in (34, 92))
                evidence["frame"]["text"] = "".join(Random(batch).choices(alphabet, k=5000))
            return cp, evidence

        db.apply_group([events()[0]], stage=stage)
        for i in range(2, count + 2):
            at = self.now if i > count else self.start + i
            db.apply_group([Event(f"tick:{i}", i, at, "Clock", {})], stage=stage)
        self.assertTrue(db.review_cuts)
        return db

    @staticmethod
    def raw(db):
        return db.db.execute("SELECT batch,payload,chain FROM decision_log ORDER BY batch").fetchall()

    def test_acknowledged_live_frames_still_export_and_audit_after_reopen(self):
        a = fixture.LoopTests()
        self.addCleanup(a.doCleanups)
        a.setUp()
        a.feed(-1000)
        a.decide(-1000)
        a.cut(0)
        a.decide(0)
        self.session, self.out = a.actor.recorder.session, a.root
        late = NOON + cold.AGE_MS + 5000
        # The host's future time cannot age the last committed observation.
        self.assertEqual(self.archive(late), 0)
        a.actor.close(late)
        previous = a.db.decision_checkpoint()["recorder"]["previous"]["batch"]
        current = list(a.db.decision_log())
        before = self.raw(a.db)
        expected = audit(a.root, a.root / "costs.sqlite")
        at = NOON - 1000 + cold.AGE_MS
        self.assertEqual(self.archive(at), 0)
        self.assertEqual(self.archive(late), 1)
        self.assertEqual(self.archive(late), 0)
        after = self.raw(a.db)
        self.assertLess(len(after[0][1].encode()), len(before[0][1].encode()))
        self.assertEqual(before[1:], after[1:])
        self.assertEqual(after[2][0], previous)
        a.db.close()
        with Store(a.root / "paper.sqlite", readonly=True) as reader:
            self.assertEqual(list(reader.decision_log()), current)
            self.assertTrue(reader.verify())
            rows, scope = runtime_export.recent_log(reader, at)
            self.assertEqual(next(rows), current[0])
            full = export(reader, a.root, costs=a.costs)
            self.assertEqual(len(full["frames"]), 2)
            recent = export(reader, a.root, costs=a.costs, bounded=True)
            self.assertTrue(recent["scope"]["truncated"])
            self.assertFalse(recent["frames"])
        self.assertEqual(audit(a.root, a.root / "costs.sqlite"), expected)

    def test_bounded_indexed_work_keeps_both_keys_and_byte_exact_hash_inputs(self):
        db = self.prepare(cold.BATCH_SIZE + 1)
        before = self.raw(db)
        expected = cuts._facts(db.db, db.last_batch, db.state, db.decision_checkpoint())
        with Store(self.path, readonly=True) as pinned:
            self.assertEqual(self.archive(), cold.BATCH_SIZE)
            self.assertEqual(self.raw(pinned), before)
        self.assertEqual(self.archive(), 1)
        self.assertEqual(self.archive(), 0)
        after = self.raw(db)
        self.assertEqual(
            [(batch, cold.expand(payload), chain) for batch, payload, chain in after], before
        )
        for i, body, _ in after:
            wrapper = json.loads(body)
            self.assertIn("_fly_log", wrapper)
            self.assertEqual(wrapper["request_id"], f"d-{i}")
            if i > 1:
                self.assertEqual(wrapper["result"], dict(command_id=f"d-{i - 1}"))
        for field, index, batch in (
            ("request_id", "review_requests", 1),
            ("result.command_id", "review_responses", 2),
        ):
            query = f"SELECT batch FROM decision_log INDEXED BY {index} WHERE json_extract(payload,'$.{field}')=?"
            self.assertEqual(db.db.execute(query, ("d-1",)).fetchall(), [(batch,)])
        self.assertEqual(
            cuts._facts(db.db, db.last_batch, db.state, db.decision_checkpoint()), expected
        )
        self.assertTrue(db.verify())

    def test_rejects_corrupt_stream_index_or_digest(self):
        db = self.prepare()
        self.archive()
        body = self.raw(db)[1][1]
        outer = json.loads(body)
        packed = outer["_fly_log"]
        for bad in (
            outer | dict(request_id="other"),
            outer | dict(result=dict(command_id="other")),
            outer | dict(_fly_log=packed | dict(digest="0" * 64)),
            outer | dict(_fly_log=packed | dict(body=packed["body"][:-4])),
            outer | dict(_fly_log=packed | dict(body=packed["body"] + "AAAA")),
            outer | dict(_fly_log=packed | dict(v=2)),
        ):
            with self.assertRaisesRegex(ValueError, "CORRUPT_DECISION_LOG"):
                cold.expand(_json(bad))
        with (
            patch.object(cold, "_MAX_BYTES", 512),
            self.assertRaisesRegex(ValueError, "CORRUPT_DECISION_LOG"),
        ):
            cold.expand(body)
        db.db.execute(
            "UPDATE decision_log SET payload=? WHERE batch=2",
            (_json(outer | dict(request_id="other")),),
        )
        with self.assertRaisesRegex(ValueError, "CORRUPT_DECISION_LOG"):
            with Store(self.path, readonly=True):
                self.fail("must reject invalid command references")

    def test_wrong_session_broken_chain_or_snapshot_never_authorizes_writes(self):
        db = self.prepare()
        before = self.raw(db)
        with self.assertRaisesRegex(ValueError, "WRONG_SESSION"):
            cold.maintain(self.out, session="other", now_ms=self.now)
        self.assertEqual(self.raw(db), before)
        db.db.execute("UPDATE decision_log SET payload=replace(payload,'当前','历史') WHERE batch=2")
        damaged = self.raw(db)
        with self.assertRaisesRegex(ValueError, "CORRUPT_DECISION_LOG"):
            self.archive()
        self.assertEqual(self.raw(db), damaged)
        db.db.execute("UPDATE decision_state SET checksum='bad'")
        with self.assertRaisesRegex(ValueError, "CORRUPT_DECISION_STATE"):
            self.archive()
        self.assertEqual(self.raw(db), damaged)

    def test_partial_write_failure_rolls_back_all_rows(self):
        db = self.prepare()
        before = self.raw(db)
        db.db.execute("""CREATE TRIGGER stop_middle BEFORE UPDATE OF payload ON decision_log
            WHEN OLD.batch=2 BEGIN SELECT RAISE(ABORT,'stop'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "stop"):
            self.archive()
        self.assertEqual(self.raw(db), before)
        self.assertTrue(db.verify())

    def test_incompressible_prefix_is_left_untouched_and_does_not_starve_following_rows(self):
        db = self.prepare(cold.BATCH_SIZE + 1, noisy=cold.BATCH_SIZE)
        before = self.raw(db)
        self.assertEqual(self.archive(), 0)
        self.assertEqual(self.raw(db), before)
        self.assertEqual(self.archive(), 1)
        after = self.raw(db)
        self.assertEqual(after[:-1], before[:-1])
        self.assertLess(len(after[-1][1].encode()), len(before[-1][1].encode()))
        self.assertTrue(db.verify())

    def test_changed_rows_between_read_and_apply_are_not_overwritten(self):
        db = self.prepare()
        original = cold._compress

        def raced(*args):
            chosen = original(*args)
            db.db.execute("UPDATE decision_log SET payload='{}' WHERE batch=2")
            return chosen

        before = self.raw(db)
        with patch.object(cold, "_compress", side_effect=raced):
            self.assertEqual(self.archive(), 0)
        after = self.raw(db)
        self.assertEqual(after[1][1], "{}")
        self.assertEqual(after[::2], before[::2])

    def test_absent_plain_and_linked_files_are_not_maintenance_targets(self):
        self.assertEqual(self.archive(), 0)
        self.assertFalse(self.path.exists())
        with Store(self.path) as plain:
            plain.apply_once(events()[0])
            self.assertEqual(self.archive(), 0)
        alias = self.out / "other"
        alias.mkdir()
        (alias / "paper.sqlite").symlink_to(self.path)
        with self.assertRaisesRegex(ValueError, "UNSAFE_JOURNAL"):
            cold.maintain(alias, session=self.session, now_ms=self.now)
