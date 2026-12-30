"""Hyper-Echo f0fb9c37 test_mirror_recovery.py:206-234, now local SQLite only."""

import sqlite3
import unittest
from contextlib import contextmanager
from decimal import Decimal as D
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fly.engine import step_group
from fly.sqlite_tx import immediate
from fly.store import Store
from tests.support import events


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "fly.sqlite"

    def test_reopen_each_boundary_of_all_seven_scenarios(self):
        for case in (
            "risk_rejected",
            "ioc_partial_stop",
            "alo_cancel_stop",
            "alo_expiry_ioc",
            "ladder_stop",
            "ladder_budget",
            "exposure_buffer",
        ):
            path = self.path.with_name(case + ".sqlite")
            groups, log, expected = [], [], None
            for at, group in groupby(events(case), key=lambda e: e.recv_ms):
                batch = list(group)
                with self.subTest(case=case, time=at), Store(path) as store:
                    self.assertEqual(store.state, expected)
                    expected, records = step_group(expected, batch)
                    self.assertEqual(store.apply_group(batch), records)
                    groups.append(batch)
                    log.extend(records)
                    self.assertEqual(store.state, expected)
            with self.subTest(case=case), Store(path, readonly=True) as store:
                self.assertEqual(store.state, expected)
                self.assertEqual(list(store.history()), groups)
                self.assertEqual(list(store.records()), log)
                self.assertTrue(store.verify())

    def test_failure_before_commit_rolls_back_timer_and_fill(self):
        stream = events("alo_expiry_ioc")
        due = next(i for i, event in enumerate(stream) if event.event_id == "cancel-due")
        with Store(self.path) as store:
            for event in stream[:due]:
                store.apply_once(event)
            before, log = store.state, list(store.records())
            store.db.execute("""CREATE TEMP TRIGGER fail_checkpoint BEFORE INSERT ON checkpoint
                                BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted"):
                store.apply_once(stream[due])
            self.assertEqual(store.state, before)
            self.assertEqual(list(store.records()), log)
        with Store(self.path) as store:
            self.assertEqual(store.state, before)
            self.assertEqual(store.state.account.qty, D(".01"))
            for event in stream[due:]:
                store.apply_once(event)
            self.assertEqual(store.state.account.qty, D(".02"))
            self.assertEqual(len(store.state.fills), 3)
            self.assertTrue(store.verify())

    def test_crash_after_commit_retry_does_not_repeat_fill(self):
        @contextmanager
        def commit_then_crash(*args, **kwargs):
            with immediate(*args, **kwargs):
                yield
            raise RuntimeError("lost reply")

        stream = events()[:4]
        with Store(self.path) as store:
            for event in stream[:-1]:
                store.apply_once(event)
            with (
                patch("fly.store.immediate", commit_then_crash),
                self.assertRaisesRegex(RuntimeError, "lost reply"),
            ):
                store.apply_once(stream[-1])
        with Store(self.path) as store:
            store.apply_once(stream[-1])
            self.assertEqual(store.state.account.cash, D("4999.235"))
            self.assertEqual(len(store.state.fills), 1)
            self.assertTrue(store.verify())

    def test_corrupt_projections_or_checkpoint_fail_closed(self):
        for table in ("account", "fills", "orders", "events", "checkpoint"):
            path = self.path.with_name(table + ".sqlite")
            with self.subTest(table=table):
                with Store(path) as store:
                    for event in events()[:4]:
                        store.apply_once(event)
                    cursor = store.db.execute("DELETE FROM " + table)
                    self.assertGreater(cursor.rowcount, 0)
                    store.db.commit()
                    with self.assertRaises(ValueError):
                        store.verify()
                with self.assertRaises(ValueError):
                    Store(path)
