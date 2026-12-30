"""Tail a growing WAL from a separate read-only connection, without network calls."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fly.decision.live_alerts import LiveAlerts
from fly.news.replay import ingest
from fly.news.store import Store
from tests.test_decision_alerts import EAST, FIXTURE, START, T


class LiveAlertTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "news.sqlite"
        self.writer = self.enterContext(Store(path, create=True))
        self.reader = self.enterContext(Store(path, readonly=True))

    def write(self, when, source, kind, **payload):
        return self.writer.record(
            dict(
                receipt_id=f"n{self.writer.last()[0]}",
                recv_ms=when,
                source=source,
                kind=kind,
                payload=payload,
            )
        )

    def slot(self, when, minutes="30", status="SCHEDULED"):
        return self.write(
            when,
            "bls",
            "schedule",
            topic="CPI",
            period="2026-05",
            local_time="2026-06-10T08:" + minutes,
            timezone=EAST,
            status=status,
        )

    def story(self, when, *, denied=False):
        return self.write(
            when,
            "reuters",
            "story",
            uid="wire" if not denied else "denial",
            published_ms=when,
            text="US attacks Cuba" if not denied else "美国否认袭击古巴",
        )

    def test_appends_after_empty_start_and_same_timestamp_after_commit(self):
        tail = LiveAlerts(self.reader, start_ms=START)
        self.assertEqual(tail.poll(START), [])
        self.assertEqual(tail.next_due_ms, START + 250)
        first = self.story(START)
        self.assertEqual(tail.poll(START + 249), [])
        (notice,) = tail.poll(START + 250)
        self.assertEqual((notice["reason"], notice["news_cursor"]), ("NEWS_URGENT", first))
        final = self.story(START + 250, denied=True)
        (correction,) = tail.poll(START + 250, force=True)
        self.assertEqual((correction["reason"], correction["news_cursor"]), ("NEWS_CORRECTION", final))
        self.assertEqual(tail.poll(START + 251, force=True), [])
        self.assertEqual(tail.poll(T), [])
        self.assertFalse(self.reader.db.in_transaction)

    def test_consistent_cut_across_poll_and_prompt_with_sqlite_writer(self):
        tail = LiveAlerts(self.reader, start_ms=START)
        self.reader.db.execute("BEGIN")
        self.assertEqual(tail.poll(START), [])
        seq = self.story(START)
        self.assertEqual(tail.poll(START + 1, force=True), [])
        self.assertEqual(self.reader.cut(START + 1)[1], 0)
        self.reader.db.execute("ROLLBACK")
        (fresh,) = tail.poll(START + 2, force=True)
        self.assertEqual(fresh["news_cursor"], seq)
        self.assertEqual(self.writer.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)

    def test_delayed_availability_and_no_future_revision_leak(self):
        self.writer.record(
            dict(
                receipt_id="delayed",
                recv_ms=START,
                available_ms=START + 100,
                source="reuters",
                kind="story",
                payload=dict(uid="wire", text="US attacks Cuba", published_ms=START),
            )
        )
        self.story(START + 101, denied=True)
        tail = LiveAlerts(self.reader, start_ms=START)
        self.assertEqual(tail.poll(START), [])
        self.assertEqual(tail.next_due_ms, START + 100)
        self.assertEqual(tail.poll(START + 99, force=True), [])
        self.assertEqual(tail.poll(START + 100)[0]["reason"], "NEWS_URGENT")
        self.assertEqual(tail.next_due_ms, START + 101)
        self.assertEqual(tail.poll(START + 101)[0]["reason"], "NEWS_CORRECTION")

    def test_moved_schedule_wins_at_deadline_and_cancel_wins_during_backlog(self):
        self.slot(START - 1)
        tail = LiveAlerts(self.reader, start_ms=START)
        due = T - 300_000
        self.assertEqual(tail.poll(due - 5), [])
        self.assertEqual(tail.next_due_ms, due)
        self.slot(due, "31")
        self.assertEqual(tail.poll(due), [])
        self.write(due + 1, "system", "clock", horizon_ms=300_000)
        self.slot(due + 60000, "31", "CANCELED")
        with patch("fly.decision.live_alerts._BATCH", 1):
            self.assertEqual(tail.poll(due + 60000), [])
            self.assertTrue(tail.behind)
            self.assertEqual(tail.next_due_ms, due + 60001)
            self.assertEqual(tail.poll(due + 60001), [])
            self.assertFalse(tail.behind)
        self.assertEqual(tail.poll(T), [])

    def test_superseded_claim_suppressed_across_page_breaks(self):
        tail = LiveAlerts(self.reader, start_ms=START)
        self.story(START)
        self.story(START, denied=True)
        with patch("fly.decision.live_alerts._BATCH", 1):
            self.assertEqual(tail.poll(START), [])
            (notice,) = tail.poll(START + 1)
            self.assertEqual((notice["reason"], notice["version"]), ("NEWS_CORRECTION", 2))
            self.assertEqual(tail.poll(START + 300), [])

    def test_previous_schedule_rearmed_and_old_claim_not_replayed(self):
        self.slot(START - 1)
        self.story(START - 1)
        tail = LiveAlerts(self.reader, start_ms=START)
        self.assertEqual(tail.poll(START), [])
        (notice,) = tail.poll(T - 300_000)
        self.assertEqual((notice["reason"], notice["scheduled_ms"]), ("CALENDAR_APPROACHING", T))
        self.write(T - 290_000, "system", "clock", horizon_ms=300_000)
        self.assertEqual(tail.poll(T - 290_000), [])
        self.assertEqual(tail.poll(T), [])

    def test_live_append_of_fixture_and_restarting_after_revisions(self):
        tail = LiveAlerts(self.reader, start_ms=START)
        self.assertEqual(tail.poll(START), [])
        notices = []
        for line in FIXTURE.read_text().splitlines():
            row = json.loads(line)
            self.writer.record(row)
            notices.extend(tail.poll(row["recv_ms"]))
        self.assertEqual(
            [n["reason"] for n in notices],
            [
                "CALENDAR_APPROACHING",
                "NEWS_URGENT",
                "NEWS_CORRECTION",
                "CALENDAR_RELEASE",
                "CALENDAR_RELEASE",
            ],
        )
        fresh = LiveAlerts(self.reader, start_ms=T + 120_001)
        self.assertEqual(fresh.poll(T + 120_001), [])
        self.assertEqual(fresh.poll(T + 121_000), [])
        self.assertEqual(self.reader.last()[0], 9)

    def test_quiet_polling_is_throttled_and_none_stays_idle(self):
        ingest(self.writer, FIXTURE)
        now = T + 120_001
        tail = LiveAlerts(self.reader, start_ms=now)
        sql = []
        self.reader.db.set_trace_callback(sql.append)
        for ms in range(1000):
            self.assertEqual(tail.poll(now + ms), [])
        self.assertEqual(len(sql), 4)
        with self.assertRaisesRegex(ValueError, "NEWS_CLOCK_REVERSED"):
            tail.poll(now)
        empty = LiveAlerts(None, start_ms=START)
        self.assertIsNone(empty.next_due_ms)
        self.assertEqual(empty.poll(T, force=True), [])
