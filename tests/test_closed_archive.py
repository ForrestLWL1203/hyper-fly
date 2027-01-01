"""Lossless projection archive in temporary, deterministic live paper sessions."""

from contextlib import closing
from decimal import Decimal
import json
import sqlite3
import unittest
from unittest.mock import patch

from fly.runtime import closed_archive as archive
from fly.runtime import compact_state, totals
from fly.store import Store, _pack
from tests import test_review_window as fixture
from tests.market.test_paper import SCRIPT, T, settlement, stream
from tests.test_review_window import NOON


NOW = archive.AGE_MS + 100_000


class ClosedArchiveTests(unittest.TestCase):
    def setUp(self):
        self.a = fixture.WindowTests()
        self.addCleanup(self.a.doCleanups)

    def prepare(self, *, count=1, action="WAIT"):
        a = self.a
        for i in range(count):
            at = (i + 1 - count) * 1_800_000
            a.start(at - 1000, resume=i > 0)
            a.answer(at - 1000, "OPEN")
            a.feed(at, 48300)
            a.answer(at, "CLOSE", held=True)
        self.assertEqual(len(a.db.state.rounds), count)
        a.start(NOW, resume=True)
        if action:
            a.answer(NOW, action)

    @property
    def db(self):
        return self.a.db.db

    def maintain(self, **opts):
        a = self.a
        args = dict(session=a.session.recorder.session, now_ms=a.db.state.now)
        return archive.maintain(a.path.parent, **(args | opts))

    def rows(self, table):
        return self.db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()

    def logical(self, table):
        return sorted(self.rows(table) + list(archive.rows(self.db, table)))

    def settle(self):
        at = NOON - T
        for item in stream(settlement(at + NOW + 200, at - 500)):
            self.a.session.add(item)
        self.a.session.pulse(NOON + NOW + 201)

    def test_lossless_closed_only_restart_and_late_funding(self):
        self.prepare(action="OPEN")
        a = self.a
        self.assertEqual(a.db.state.account.qty, Decimal("0.01"))
        before = _pack(a.db.state)
        checkpoint = a.db.decision_checkpoint()
        tables = ("orders", "fills", "rounds", "funding", "costs", "account", "events", "batches")
        saved = {table: self.rows(table) for table in tables}
        self.assertEqual(self.maintain(), 1)
        self.assertEqual(self.maintain(), 0)
        for table in ("orders", "fills"):
            self.assertEqual(self.logical(table), saved[table])
            self.assertEqual(len(self.rows(table)), 1)
        for table in tables[2:]:
            self.assertEqual(self.rows(table), saved[table])
        self.assertEqual(a.db.decision_checkpoint(), checkpoint)
        summary = archive.summary(self.db)
        self.assertEqual((summary["rounds"], summary["orders"], summary["fills"]), (1, 2, 2))
        self.assertGreater(summary["raw_bytes"], summary["packed_bytes"])
        with Store(a.path, readonly=True) as replay:
            self.assertEqual(_pack(replay.state), before)
            self.assertTrue(replay.verify())

        net = a.db.state.rounds[0]["net"]
        self.settle()
        self.assertEqual(a.db.state.rounds[0]["net"], net - Decimal("0.048"))
        self.assertEqual(archive.summary(self.db), summary)
        self.assertEqual(self.maintain(), 0)
        self.assertEqual(
            a.db.decision_checkpoint()["runtime"]["totals"], totals.update(None, a.db.state)
        )
        with Store(a.path, readonly=True) as replay:
            self.assertEqual(_pack(replay.state), _pack(a.db.state))
            self.assertTrue(replay.verify())

    def test_compact_restore_scans_and_decodes_each_page_once(self):
        self.prepare(count=2, action="OPEN")
        before = self.a.db.state
        payload = self.db.execute("SELECT payload FROM checkpoint WHERE id=1").fetchone()[0]
        self.assertTrue(compact_state.is_compact(payload))
        self.assertEqual(self.maintain(), 2)
        self.assertEqual(len(self.rows("orders")), 1)
        statements = []
        self.db.set_trace_callback(statements.append)
        try:
            with patch.object(archive, "_decode", wraps=archive._decode) as decode:
                restored = compact_state.unpack(self.db, payload)
        finally:
            self.db.set_trace_callback(None)
        self.assertEqual(sum("FROM closed_archive" in s for s in statements), 1)
        self.assertEqual([call.args[0][0] for call in decode.call_args_list], [0, 1])
        self.assertEqual(list(restored.orders), list(before.orders))
        self.assertEqual(_pack(restored), _pack(before))
        Store._check_ledger(restored)

    def test_compact_restore_rejects_duplicates_between_archived_and_live_rows(self):
        self.prepare()
        payload = compact_state.pack(self.a.db.state)
        self.assertEqual(self.maintain(), 1)
        for table in ("orders", "fills"):
            with self.subTest(table=table):
                row = next(archive.rows(self.db, table))
                self.db.execute("SAVEPOINT duplicate")
                try:
                    self.db.execute(f"INSERT INTO {table} VALUES({','.join('?' * len(row))})", row)
                    with self.assertRaisesRegex(ValueError, "CORRUPT_CHECKPOINT"):
                        compact_state.unpack(self.db, payload)
                finally:
                    self.db.execute("ROLLBACK TO duplicate")
                    self.db.execute("RELEASE duplicate")

    def test_latest_clock_confirmed_cut_inflight_and_age(self):
        self.prepare(action=None)
        self.assertIsNotNone(self.a.db.decision_checkpoint()["in_flight"])
        self.assertEqual(self.maintain(), 0)
        self.a.answer(NOW, "WAIT")
        with self.assertRaisesRegex(ValueError, "WRONG_SESSION"):
            self.maintain(session="wrong")
        boundary = self.a.db.state.rounds[0]["closed_ms"] + archive.AGE_MS
        self.assertEqual(self.maintain(now_ms=boundary), 0)
        cp = self.a.db.decision_checkpoint()
        pending = self.a.db.decision_checkpoint()
        pending["recorder"]["previous"]["batch"] = 1
        self.a.db._stage_decisions(pending, {})
        self.assertEqual(self.maintain(), 0)
        self.a.db._stage_decisions(cp, {})
        self.assertEqual(self.maintain(now_ms=boundary + 1), 1)

    def test_seed_never_archived(self):
        first = json.loads(SCRIPT.read_text().splitlines()[0])
        first["payload"]["position"] = dict(qty="0.01", entry_px="48000")
        a = self.a
        with patch.object(fixture, "SCRIPT") as source:
            source.read_text.return_value = json.dumps(first)
            a.start(0)
            a.answer(0, "CLOSE", held=True)
            self.assertEqual(a.db.state.rounds[0]["plan_id"], "seed")
            a.start(NOW, resume=True)
            a.answer(NOW, "WAIT")
        self.assertEqual(self.maintain(), 0)
        self.assertEqual(len(self.rows("fills")), 1)
        self.assertTrue(a.db.verify())

    def test_pending_order_reference_and_oversized_round_keep_details(self):
        self.prepare()
        baseline = self.a.db.decision_checkpoint()
        pending = self.a.db.decision_checkpoint()
        pending["watch"]["orders"] = {self.rows("orders")[0][0]: {}}
        self.a.db._stage_decisions(pending, {})
        self.assertEqual(self.maintain(), 0)
        self.a.db._stage_decisions(baseline, {})
        with patch.object(archive, "_MAX_PAGE", 32):
            self.assertEqual(self.maintain(), 0)
        self.assertEqual(len(self.rows("orders")), 2)
        self.assertEqual(len(self.rows("fills")), 2)
        self.assertEqual(self.maintain(), 1)

    def test_bounded_pages_rollback_and_legacy(self):
        self.prepare(count=2)
        before = {t: self.rows(t) for t in ("orders", "fills", "closed_archive")}
        self.db.execute("""CREATE TRIGGER cancel_archive BEFORE INSERT ON closed_archive
            WHEN NEW.ordinal=1 BEGIN SELECT RAISE(ABORT,'second page'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "second page"):
            self.maintain()
        self.assertEqual({t: self.rows(t) for t in before}, before)
        self.db.execute("DROP TRIGGER cancel_archive")
        self.db.execute("DROP TABLE closed_archive")
        self.assertEqual(self.maintain(), 0)
        self.assertEqual(list(archive.rows(self.db, "orders")), [])
        self.assertEqual(archive.summary(self.db)["rounds"], 0)
        archive.install(self.db)
        archive.install(self.db)
        with patch.object(archive, "BATCH_SIZE", 1):
            self.assertEqual([self.maintain() for _ in range(3)], [1, 1, 0])
        self.assertEqual(archive.summary(self.db)["rounds"], 2)
        self.assertEqual(self.logical("orders"), before["orders"])
        self.assertTrue(self.a.db.verify())

    def test_corrupt_checksum_and_index_columns_fail_before_pruning(self):
        self.prepare()
        self.db.execute("UPDATE orders SET qty='99'")
        with self.assertRaisesRegex(ValueError, "CORRUPT_TABLE:orders"):
            self.maintain()
        self.assertEqual(len(self.rows("fills")), 2)
        self.assertEqual(self.rows("closed_archive"), [])
        self.db.execute("UPDATE decision_state SET checksum='bad'")
        with self.assertRaisesRegex(ValueError, "CORRUPT_DECISION_STATE"):
            self.maintain()

    def test_corrupt_rollup_and_page_rejected(self):
        self.prepare()
        cp = self.a.db.decision_checkpoint()
        bad = self.a.db.decision_checkpoint()
        bad["runtime"]["totals"]["execution"]["fills"] = 0
        self.a.db._stage_decisions(bad, {})
        with self.assertRaisesRegex(ValueError, "CORRUPT_ARCHIVE_TOTALS"):
            self.maintain()
        self.assertEqual(len(self.rows("fills")), 2)
        self.a.db._stage_decisions(cp, {})
        self.assertEqual(self.maintain(), 1)
        self.db.execute("UPDATE closed_archive SET packed=X'01'")
        with self.assertRaisesRegex(ValueError, "CORRUPT_CLOSED_ARCHIVE"):
            list(archive.rows(self.db, "fills"))
        with self.assertRaisesRegex(ValueError, "CORRUPT_CHECKPOINT|CORRUPT_CLOSED_ARCHIVE"):
            with Store(self.a.path, readonly=True):
                self.fail("corrupt archive was accepted")

    def test_concurrent_late_funding_aborts_old_snapshot(self):
        self.prepare()
        pages = archive._pages

        def concurrent(*args):
            yield from pages(*args)
            self.settle()

        with patch.object(archive, "_pages", concurrent):
            with self.assertRaises(sqlite3.OperationalError):
                self.maintain()
        self.assertFalse(self.rows("closed_archive"))
        self.assertEqual(len(self.rows("fills")), 2)
        self.assertEqual(self.maintain(), 1)
        self.assertTrue(self.a.db.verify())

    def test_absent_archive_no_side_effects(self):
        with closing(sqlite3.connect(":memory:")) as db:
            self.assertFalse(list(archive.rows(db, "fills")))
            self.assertFalse(list(archive.rows(db, "orders")))
            self.assertFalse(db.execute("SELECT name FROM sqlite_master").fetchall())
