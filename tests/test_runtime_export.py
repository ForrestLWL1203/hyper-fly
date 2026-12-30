"""Runtime views are bounded, replaceable projections. They must never prune the ledger."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fly.decision import runtime_export as recent
from fly.decision.session import export
from fly.runtime import status
from tests import test_review_runtime as fixture


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.a = a = fixture.LoopTests()
        self.addCleanup(a.doCleanups)
        a.setUp()
        self.out = a.root
        a.feed(-1000)
        a.decide(-1000)

    def next(self, at=0):
        self.a.cut(at)
        self.a.decide(at)

    def read(self, *, bounded=True):
        index = export(self.a.db, self.out, bounded=bounded)
        report = json.loads((self.out / index["decisions"]).read_text())
        return index, report

    def test_complete_short_session_reuses_frames_no_full_scan_after_limit(self):
        with patch.object(recent, "MAX_FRAMES", 2):
            self.next()
            first, evidence = self.read()
            self.assertFalse(first["scope"]["truncated"])
            self.assertEqual(evidence["scope"], first["scope"])
            self.assertEqual(evidence["budget"]["scope"], "session")
            oldest, keep = [self.out / f["file"] for f in first["frames"]]
            stamp = keep.stat().st_mtime_ns
            self.next(600)
            with (
                patch.object(self.a.db, "records", side_effect=AssertionError("global records scan")),
                patch.object(self.a.db, "decision_log", side_effect=AssertionError("global log scan")),
            ):
                index, report = self.read()
            self.assertEqual(len(index["frames"]), 2)
            self.assertFalse(oldest.exists())
            self.assertEqual(keep.stat().st_mtime_ns, stamp)
            self.assertEqual(index["scope"]["reason"], "FRAME_LIMIT")
            self.assertEqual(report["budget"]["scope"], "exported_decisions")
            self.assertEqual(report["budget"]["decisions"], 2)
            self.assertEqual(report["review"]["decisions"]["accepted"], 2)
            self.assertEqual(report["review"]["account"]["qty_btc"], "0")
            self.assertIsNone(report["review"]["account"]["opened_plans_filled"])
            self.assertIsNone(report["review"]["closed"])
            self.assertIsNone(report["orders"])
            self.assertIsNone(report["additions"])
            self.assertIsNone(report["excursions"])
            self.assertTrue(self.a.db.verify())
            all_rows, report = self.read(bounded=False)
            self.assertEqual(len(all_rows["frames"]), 3)
            self.assertNotIn("scope", report)

    def test_rolling_horizon_includes_exact_cut_and_ignores_older_dangling_result(self):
        at = self.a.db.db.execute("SELECT min(recv_ms) FROM batches").fetchone()[0]
        limit = 30 * 86_400_000
        rows, scope = recent.recent_log(self.a.db, at + limit)
        self.assertFalse(scope["truncated"])
        self.assertIn("frame", next(rows)[1])
        rows, scope = recent.recent_log(self.a.db, at + limit + 1)
        self.assertEqual(scope["reason"], "AGE_LIMIT")
        self.assertTrue(all("frame" not in row for _, row in rows))
        rows, scope = recent.recent_log(self.a.db, at + limit + 500)
        self.assertEqual(list(rows), [])
        self.assertTrue(scope["truncated"])

    def test_unlinked_results_and_crossing_leadlag_pairs_do_not_imply_decisions(self):
        with patch.object(recent, "MAX_ROWS", 1):
            index, report = self.read()
        self.assertEqual(index["scope"]["reason"], "ROW_LIMIT")
        self.assertEqual(report["scope"]["unlinked_results"], 1)
        self.assertEqual(report["decisions"], [])
        self.assertEqual(report["review"]["decisions"]["accepted"], 0)
        self.assertEqual(report["budget"]["scope"], "exported_decisions")
        scope = {}
        pair = dict(kind="pair", event_id="old")
        start = dict(kind="start", event_id="new")
        sample = dict(kind="sample", event_id="new")
        gap = dict(kind="gap")
        _, rows = recent.linked_records([], {}, [pair, start, sample, gap], scope)
        self.assertEqual(rows, [start, sample, gap])
        self.assertEqual(scope["unlinked_observations"], 1)

    def test_private_copies_legacy_exports_and_edited_frames_are_never_retired(self):
        with patch.object(recent, "MAX_FRAMES", 1):
            old, _ = self.read(bounded=False)
            legacy = self.out / old["frames"][0]["file"]
            before = legacy.read_bytes()
            first, _ = self.read()
            old_owned = self.out / first["frames"][0]["file"]
            self.assertNotEqual(legacy, old_owned)
            old_owned.write_text("my own notes")
            second, _ = self.read()
            self.assertNotEqual(second["frames"][0]["file"], old_owned.name)
            self.next()
            self.read()
            self.assertEqual(old_owned.read_text(), "my own notes")
            self.assertEqual(legacy.read_bytes(), before)

    def test_tampered_manifest_and_symlink_are_not_cleanup_authority(self):
        with patch.object(recent, "MAX_FRAMES", 1):
            index, _ = self.read()
            path = self.out / index["frames"][0]["file"]
            user = self.out / "other.json"
            path.rename(user)
            path.symlink_to(user)
            self.next()
            index, _ = self.read()
            self.assertTrue(user.exists())
            self.assertTrue(path.is_symlink())
            keeper = self.out / index["frames"][0]["file"]
            index["session"] = "not-the-current-session"
            (self.out / "index.json").write_text(json.dumps(index))
            self.next(500)
            self.read()
            self.assertTrue(keeper.exists())


class StorageTests(unittest.TestCase):
    def test_whole_free_pages_are_measured_even_before_wal_checkpoint(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / "paper.sqlite"
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            db.execute("PRAGMA auto_vacuum=NONE")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE sample(payload BLOB)")
            db.execute("INSERT INTO sample VALUES(zeroblob(256000))")
            db.execute("DELETE FROM sample")
            pages = db.execute("PRAGMA freelist_count").fetchone()[0]
            size = db.execute("PRAGMA page_size").fetchone()[0]
            self.assertGreater(pages, 0)
            status.publish(root, {})
            view = json.loads((root / "status.json").read_text())
            self.assertEqual(view["paper_reusable_mb"], round(pages * size / 1_000_000, 3))
            self.assertIsNone(view["review_reusable_mb"])
            self.assertFalse((root / "review").exists())

    def test_shared_totals_never_include_private_paths_and_wal_is_distinct(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        out = root / "run"
        (out / "review").mkdir(parents=True)
        for base, size in (
            (out / "paper.sqlite", 1),
            (out / "review/history.sqlite", 10),
            (root / "private-news", 100),
            (root / "private-costs", 1000),
        ):
            for multiple, suffix in enumerate(("", "-wal", "-shm"), 1):
                with base.with_name(base.name + suffix).open("wb") as f:
                    f.truncate(1000 * multiple * size)
        status.publish(out, {}, news_path=root / "private-news", costs_path=root / "private-costs")
        text = (out / "status.json").read_text()
        self.assertNotIn("private-", text)
        view = json.loads(text)
        self.assertEqual(view["session_db_mb"], 0.066)
        self.assertEqual(view["paper_shm_mb"], 0.003)
        self.assertEqual(view["review_mb"], 0.03)
        self.assertEqual(view["review_db_mb"], 0.01)
        self.assertEqual(view["review_wal_mb"], 0.02)
        self.assertEqual(view["review_shm_mb"], 0.03)
        self.assertEqual(view["news_db_total_mb"], 0.6)
        self.assertEqual(view["costs_db_total_mb"], 6)
        status.publish(out, {})
        view = json.loads((out / "status.json").read_text())
        self.assertIsNone(view["news_db_total_mb"])
        self.assertIsNone(view["costs_db_total_mb"])
