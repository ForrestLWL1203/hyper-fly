"""Storage contracts. Lock cases adapted from Hyper-Echo f0fb9c37 test_sqlite_tx.py:36-80."""

import sqlite3
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fly.ledger import Account
from fly.model import Event
from fly.sqlite_tx import immediate
from fly.state import State
from fly.store import Store, _pack, _unpack
from tests.support import config, events


class StoreTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "fly.sqlite"

    def test_begin_retries_before_body_only(self):
        db = sqlite3.connect(self.path, timeout=0)
        blocker = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        self.addCleanup(blocker.close)
        db.execute("CREATE TABLE demo(id INTEGER PRIMARY KEY)")
        blocker.execute("BEGIN IMMEDIATE")
        with patch("fly.sqlite_tx.time.sleep", side_effect=lambda _: blocker.rollback()) as sleep:
            with immediate(db, attempts=2, base_delay_s=0):
                db.execute("INSERT INTO demo VALUES(1)")
        sleep.assert_called_once()
        self.assertEqual(db.execute("SELECT * FROM demo").fetchall(), [(1,)])
        tries = []
        with self.assertRaises(sqlite3.OperationalError):
            with immediate(db, attempts=3):
                tries.append(1)
                db.execute("INSERT INTO demo VALUES(2)")
                raise sqlite3.OperationalError("database is locked")
        self.assertEqual(tries, [1])
        self.assertEqual(db.execute("SELECT * FROM demo").fetchall(), [(1,)])

    def test_state_codec_roundtrips_types_and_rejects_arbitrary_objects(self):
        state = State(config(), Account(D("5000")), now=1234)
        state.gaps = {"Book", "Mark"}
        state.timers = {"first": (1235, "open", [D("0.01000"), None, False])}
        payload = _pack(state)
        restored = _unpack(payload)
        self.assertIsInstance(restored, State)
        self.assertEqual(restored, state)
        self.assertEqual(_pack(restored), payload)
        self.assertEqual(str(restored.timers["first"][2][0]), "0.01000")
        for invalid in (object(), 1.5, D("NaN")):
            with self.assertRaises(ValueError):
                _pack(invalid)
        with self.assertRaises(ValueError):
            _unpack('{"type":"os.system", "data":"unknown"}')

    def test_wal_fully_synced_and_single_writer(self):
        stream = events()
        with Store(self.path) as writer:
            self.assertEqual(writer.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(writer.db.execute("PRAGMA synchronous").fetchone()[0], 2)
            self.assertEqual(writer.db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertIsNone(writer.state)
            writer.apply_once(stream[0])
            with self.assertRaisesRegex(RuntimeError, "WRITER"):
                with Store(self.path):
                    self.fail("second writer acquired the same ledger")
            with Store(self.path, readonly=True) as reader:
                self.assertEqual(reader.state, writer.state)
                with self.assertRaises(PermissionError):
                    reader.apply_once(stream[1])
                self.assertTrue(reader.verify())
            writer.apply_once(stream[1])
        with Store(self.path) as reopened:
            self.assertEqual(list(reopened.history()), [[stream[0]], [stream[1]]])

    def test_unknown_schema_and_missing_readonly_file(self):
        with self.assertRaises((FileNotFoundError, sqlite3.OperationalError)):
            Store(self.path, readonly=True)
        self.assertFalse(self.path.exists())
        db = sqlite3.connect(self.path)
        db.execute("CREATE TABLE previous(id INTEGER)")
        db.execute("INSERT INTO previous VALUES(12)")
        db.execute("PRAGMA user_version=789")
        db.commit()
        db.close()
        with self.assertRaisesRegex(ValueError, "SCHEMA"):
            Store(self.path)
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 789)
        self.assertEqual(db.execute("SELECT * FROM previous").fetchall(), [(12,)])

    def test_group_order_and_duplicate_retry(self):
        first, mark, book, command = events()[:4]
        group = [mark, replace(book, recv_ms=mark.recv_ms)]
        with Store(self.path) as store:
            store.apply_once(first)
            for bad in ([mark, book], group[::-1]):
                with self.assertRaises(ValueError):
                    store.apply_group(bad)
            store.apply_group(group)
            result = store.apply_once(command)
            before = list(store.records())
            self.assertEqual(store.apply_once(command), result)
            self.assertEqual(list(store.records()), before)
            self.assertEqual(list(store.history()), [[first], group, [command]])
            self.assertEqual(store.state.account.cash, D("4999.235"))
            self.assertTrue(store.verify())

    def test_identical_input_repeated_in_same_delivery_is_processed_once(self):
        first, mark = events()[:2]
        with Store(self.path) as store:
            store.apply_group([first, first])
            store.apply_group([mark, mark])
            self.assertEqual(list(store.history()), [[first], [mark]])
            self.assertTrue(store.verify())

    def test_every_configuration_in_one_time_group_is_recoverable(self):
        first = events()[0]
        a = Event("cfg1", 2, first.recv_ms + 1, "ConfigChanged", {"stale_ms": 5000})
        b = Event("cfg2", 3, a.recv_ms, "ConfigChanged", {"order_latency_ms": 2})
        with Store(self.path) as store:
            store.apply_once(first)
            store.apply_group([a, b])
            rows = store.db.execute("SELECT version FROM config_versions ORDER BY version").fetchall()
            self.assertEqual(rows, [(1,), (2,), (3,)])
            self.assertEqual(store.state.config.stale_ms, 5000)
            self.assertEqual(store.state.config.order_latency_ms, 2)
        with Store(self.path, readonly=True) as store:
            self.assertTrue(store.verify())

    def test_mutating_caller_input_or_results_cannot_change_published_state(self):
        first = events()[0]
        expense = Event(
            "cost",
            2,
            first.recv_ms + 1,
            "Expense",
            {"source": "api", "item_id": "bill", "amount": "0.01"},
        )
        with Store(self.path) as store:
            store.apply_once(first)
            result = store.apply_once(expense)
            before = store.state
            expense.payload["amount"] = result[0]["amount"] = "20"
            self.assertEqual(store.state, before)
            self.assertTrue(store.verify())

    def test_conflicting_event_keeps_first_execution_and_freezes(self):
        stream = events()[:4]
        with Store(self.path) as store:
            for event in stream:
                store.apply_once(event)
            command = stream[-1]
            conflict = replace(
                command, seq=5, recv_ms=command.recv_ms + 1, payload=command.payload | {"qty": "0.1"}
            )
            result = store.apply_once(conflict)
            self.assertIn("CONFLICT", [record["kind"] for record in result])
            self.assertTrue(store.state.frozen)
            self.assertEqual(store.state.account.qty, D(".02"))
            self.assertEqual(len(store.state.fills), 1)
            before = store.state
            self.assertEqual(store.apply_once(conflict), result)
            self.assertEqual(store.state, before)
        with Store(self.path, readonly=True) as store:
            self.assertTrue(store.state.frozen)
            self.assertTrue(store.verify())
