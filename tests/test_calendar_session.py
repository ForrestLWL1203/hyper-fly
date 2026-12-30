"""Acceptance, restart and independent risk boundaries of calendar-only sessions."""

import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fly.decision.calendar_alerts import CalendarAlerts
from fly.news.schedule import import_calendar
from fly.runtime import __main__ as cli
from fly.runtime.audit import audit
from fly.runtime.session import LiveSession
from fly.store import Store
from tests.market.test_paper import SCRIPT, T, book, mark, stream
from tests.test_runtime_session import Controlled

MINUTE = 60_000


def schedule(path, at, known):
    import_calendar(
        path,
        [
            dict(
                topic="CPI",
                period="2026-12",
                timezone="UTC",
                local_time=datetime.fromtimestamp(at / 1000, UTC).isoformat(timespec="seconds")[:19],
                url="https://www.bls.gov/schedule/news_release/cpi.htm",
            )
        ],
        known_ms=known,
    )


class CalendarSessionTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.calendar = self.root / "calendar.json"
        self.payload = json.loads(SCRIPT.read_text().splitlines()[0])["payload"] | dict(
            execution_version=2
        )

    def open(self, offset=0):
        self.store = self.enterContext(Store(self.root / "paper.sqlite", compact=True))
        self.worker = Controlled(self.store)
        self.actor = LiveSession(
            self.store,
            self.worker,
            start_ms=T + offset,
            payload=self.payload,
            calendar_path=self.calendar,
            resume=bool(offset),
        )
        self.warm(offset)

    def warm(self, offset):
        for row in stream(mark(offset), book(offset)):
            self.actor.add(row)
        self.actor.pulse(T + offset + 1)

    def answer(self, at, **fields):
        self.worker.answer(**fields)
        self.actor.pulse(T + at)
        self.actor.pulse(T + at + 1)

    def close(self, at):
        self.actor.close(T + at)
        self.assertTrue(self.store.verify())
        self.store.close()

    def test_release_is_not_a_wake_and_survives_failed_reply_and_restart(self):
        # 1 second left in the observation window at startup.
        schedule(self.calendar, T - 30 * MINUTE + 1000, T - 31 * MINUTE)
        self.open()
        first = self.worker.requests[0]
        self.assertEqual(first["calendar"]["phase"], "OBSERVING")
        self.assertIn("OPEN", first["actions"])
        self.assertNotIn("未接入", first["messages"][-1]["content"])
        self.answer(10, next_min=3)
        self.actor.pulse(T + 1001)
        self.assertEqual(len(self.worker.requests), 1)
        self.warm(3 * MINUTE + 10)
        notice = self.worker.requests[1]["calendar"]
        self.assertEqual(notice["phase"], "ENDED")
        self.answer(3 * MINUTE + 20, error="TRANSPORT_ERROR")
        self.close(3 * MINUTE + 30)
        self.open(3 * MINUTE + 100)
        self.assertEqual(self.worker.requests[0]["calendar"]["notice"], notice["notice"])
        self.answer(3 * MINUTE + 120, next_min=3)
        self.warm(6 * MINUTE + 120)
        self.assertNotIn("calendar", self.worker.requests[-1])
        self.assertNotIn("日历", self.worker.requests[-1]["messages"][-1]["content"])
        self.assertFalse(self.store.state.orders)
        self.close(6 * MINUTE + 140)
        phases = [r["calendar"]["phase"] for r in audit(self.root)["timeline"] if "calendar" in r]
        self.assertEqual(phases, ["OBSERVING", "ENDED", "ENDED"])

    def test_imminent_change_during_pending_open_invalidates_only_once(self):
        # The previous response would increase risk without ever seeing the new schedule.
        schedule(self.calendar, T + 10 * MINUTE, T + 100)
        self.open()
        self.assertNotIn("calendar", self.worker.requests[0])
        self.answer(100, action="OPEN")
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.worker.requests[1]["calendar"]["phase"], "IMMINENT")
        self.assertIn("OPEN", self.worker.requests[1]["actions"])
        self.assertFalse(self.store.state.orders)
        result = next(r["result"] for _, r in self.store.decision_log() if "result" in r)
        self.assertEqual(result["reason"], "STALE_REQUEST")
        self.answer(120, next_min=15)
        self.actor.pulse(T + 140)
        self.assertEqual(len(self.worker.requests), 2)
        self.close(150)

    def test_offline_update_is_ancillary_and_no_wake_on_a_broken_file(self):
        self.calendar.write_text("not-json")
        self.open()
        self.assertTrue(self.actor.calendar.status()["coverage_missing"])
        self.assertNotIn("calendar", self.worker.requests[0])
        self.answer(10, action="OPEN")
        self.actor.pulse(T + 115)
        self.assertTrue(self.store.state.account.qty)
        self.close(125)

    def test_refresh_failure_does_not_cancel_the_trading_group(self):
        with (
            patch.object(cli, "refresh_calendar", side_effect=OSError("offline")) as job,
            patch.object(cli.asyncio, "sleep", side_effect=[None, asyncio.CancelledError]) as pause,
        ):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(cli._calendar_updates(CalendarAlerts(self.calendar, start_ms=T)))
            job.assert_awaited_once_with(self.calendar)
            self.assertEqual(pause.await_args.args, (86400,))

    def test_background_install_during_wait_advances_local_check_only(self):
        self.open()
        self.answer(10)
        actor = self.actor
        schedule(self.calendar, T + 8 * MINUTE, T + 100)
        with (
            patch.object(
                cli, "refresh_calendar", return_value=dict(errors=[], next_due_ms=T + 86400100)
            ),
            patch.object(cli, "wall_ms", return_value=T + 100),
            patch.object(cli.asyncio, "sleep", side_effect=[None, asyncio.CancelledError]),
        ):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(cli._calendar_updates(actor.calendar))
        self.assertEqual(actor.calendar.next_due_ms, T + 100)
        actor.pulse(T + 101)
        self.assertEqual(actor.calendar.status()["revision"], 1)
        self.assertEqual(len(self.worker.requests), 1)
        self.close(115)
