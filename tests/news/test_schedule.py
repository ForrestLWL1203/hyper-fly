"""Local revisions, archived visibility and offline checks for the BTC event calendar."""

import asyncio
from datetime import UTC, datetime
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from fly.decision.calendar_alerts import CalendarAlerts, LEAD
from fly.news import schedule
from fly.news.model import DAY
from fly.news.sources import http
from fly.news.sources.schedule import parse_bls_table
from tests.news.test_econ import fed_row, ics


def ms(utc):
    return int(datetime.fromisoformat(utc).replace(tzinfo=UTC).timestamp()) * 1000


NOW = ms("2027-01-02T12:00")
SEED = ms("2026-12-29T09:10:51")
BLS = "https://www.bls.gov/schedule/news_release/"
FED = "https://www.federalreserve.gov/"


def cpi(**changes):
    return (
        dict(
            topic="CPI",
            period="2026-12",
            local_time="2027-01-13T08:30",
            timezone="America/New_York",
            url=BLS + "cpi.htm",
        )
        | changes
    )


def table(topic, january="13", february="11"):
    name = "Consumer Price Index" if topic == "CPI" else "Employment Situation"
    return (
        f"<h1>Schedule of Releases for the {name}</h1>"
        "<table><tr><th>Reference Month</th><th>Release Date</th><th>Release Time</th></tr>"
        f"<tr><td>December 2026</td><td>Jan. {january}, 2027</td><td>08:30 AM</td></tr>"
        f"<tr><td>January 2027</td><td>Feb. {february}, 2027</td><td>08:30 AM</td></tr>"
        "</table>"
    ).encode()


class LocalTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "calendar.json"

    def read(self, now):
        return schedule.read_calendar(self.path, as_of_ms=now)

    def test_verified_seed_neither_backdates_nor_overwrites_an_existing_calendar(self):
        for instant in (SEED - 1, ms("2028-01-01T05:00")):
            self.assertFalse(schedule.bootstrap_calendar(self.path, as_of_ms=instant)["events"])
            self.assertFalse(self.path.exists())
        view = schedule.bootstrap_calendar(self.path, as_of_ms=SEED)
        self.assertEqual(view["checked_ms"], SEED)
        self.assertTrue(view["coverage_missing"])
        self.assertEqual(
            {e["event_id"]: e["scheduled_ms"] for e in view["events"]},
            {
                "CPI:2026-12": ms("2027-01-13T13:30"),
                "NFP:2026-12": ms("2027-01-08T13:30"),
                "FOMC:2027-01-27": None,
                "NFP:2027-01": ms("2027-02-05T13:30"),
                "CPI:2027-01": ms("2027-02-11T13:30"),
            },
        )
        self.assertFalse(self.read(SEED - 1)["events"])
        schedule.import_calendar(self.path, [cpi(status="CANCELED")], known_ms=SEED + 1)
        before = self.path.read_bytes()
        schedule.bootstrap_calendar(self.path, as_of_ms=SEED + 2)
        self.assertEqual(self.path.read_bytes(), before)

    def test_annual_refresh_fills_gaps_once_at_install_without_overwriting_revisions(self):
        schedule.bootstrap_calendar(self.path, as_of_ms=SEED)
        edits = [
            cpi(status="CANCELED"),
            cpi(topic="NFP", period="2027-01", status="POSTPONED", local_time=None),
            cpi(period="2027-01", local_time="2027-02-15T11:00"),
            cpi(topic="FOMC", period="2027-03-17", local_time="2027-03-17"),
        ]
        prior = schedule.import_calendar(self.path, edits, known_ms=NOW)
        upgraded = schedule.bootstrap_calendar(self.path, as_of_ms=NOW + 1)
        self.assertEqual(self.read(NOW)["events"], prior["events"])
        by_id = {e["event_id"]: e for e in upgraded["events"]}
        for e in prior["events"]:
            if e["source"] == "manual":
                self.assertEqual(e, by_id[e["event_id"]])
        self.assertEqual(by_id["FOMC:2027-01-27"]["revision"], 2)
        self.assertEqual(by_id["FOMC:2027-01-27"]["scheduled_ms"], ms("2027-01-27T19:00"))
        self.assertEqual(by_id["POWELL:2027-01-27"]["known_ms"], NOW + 1)
        self.assertEqual(by_id["POWELL:2027-01-27"]["scheduled_ms"], ms("2027-01-27T19:30"))
        before = self.path.read_bytes()
        schedule.bootstrap_calendar(self.path, as_of_ms=NOW + DAY)
        self.assertEqual(self.path.read_bytes(), before)

    def test_annual_calendar_has_explicit_dst_aware_times_and_an_expiry(self):
        view = schedule.bootstrap_calendar(self.path, as_of_ms=NOW)
        self.assertFalse(self.read(NOW - 1)["events"])
        self.assertTrue(view["cached"])
        self.assertFalse(view["coverage_missing"])
        by_id = {e["event_id"]: e["scheduled_ms"] for e in view["events"]}
        self.assertEqual(len(by_id), 38)
        self.assertNotIn("FOMC:2027-10-27", by_id)
        self.assertNotIn("FOMC:2027-12-08", by_id)
        self.assertEqual(by_id["FOMC:2027-11-17"], ms("2027-11-17T19:00"))
        self.assertEqual(by_id["FOMC:2027-06-09"], ms("2027-06-09T18:00"))
        self.assertEqual(by_id["CPI:2027-06"], ms("2027-07-14T12:30"))
        self.assertEqual(by_id["NFP:2027-11"], ms("2027-12-03T13:30"))
        self.assertTrue(self.read(ms("2027-12-04T00:00"))["coverage_missing"])

    def test_old_automatic_meeting_dates_retire_only_when_the_revision_is_available(self):
        def meeting(day):
            return dict(topic="FOMC", period=day, timezone="America/New_York",
                        local_time=day, url=FED + "monetarypolicy/fomccalendars.htm")

        days = ("2027-10-27", "2027-12-08")
        old = [schedule._event(meeting(day), "fed") for day in days]
        schedule._commit(self.path, old, SEED, None, refresh=True)
        upgraded = schedule.bootstrap_calendar(self.path, as_of_ms=NOW)
        self.assertEqual([r["period"] for r in self.read(NOW - 1)["events"]], list(days))
        self.assertFalse([e for e in upgraded["events"] if e["period"] in days and e["status"] == "SCHEDULED"])
        updated = meeting(days[0]) | dict(
            local_time=days[0] + "T14:00", url=FED + "newsevents/2027-october.htm"
        )
        live = schedule._commit(self.path, [schedule._event(updated, "fed")], NOW + DAY, None, refresh=True)
        event, = [e for e in live["events"] if e["period"] == days[0]]
        self.assertEqual(event["scheduled_ms"], ms("2027-10-27T18:00"))

    def test_revisions_postponement_unknown_clock_and_cancel_are_visible_only_on_receipt(self):
        changes = [
            cpi(),
            cpi(local_time=None, status="POSTPONED"),
            cpi(local_time="2027-01-19"),
            cpi(local_time="2027-01-19T13:30", timezone="UTC"),
            cpi(status="CANCELED", local_time=None),
        ]
        for index, event in enumerate(changes):
            schedule.import_calendar(self.path, [event], known_ms=NOW + index)
        self.assertEqual(self.read(NOW - 1)["next_change_ms"], NOW)
        for index, expected in enumerate(changes):
            view = self.read(NOW + index)
            (actual,) = view["events"]
            self.assertEqual((actual["known_ms"], actual["revision"]), (NOW + index, index + 1))
            self.assertEqual(actual["local_time"], expected["local_time"])
            self.assertEqual(actual["status"], expected.get("status", "SCHEDULED"))
            self.assertEqual(actual["event_id"], "CPI:2026-12")
            if index in (1, 2, 4):
                self.assertIsNone(actual["scheduled_ms"])
        self.assertEqual(self.read(NOW + 3)["events"][0]["scheduled_ms"], ms("2027-01-19T13:30"))
        initial = self.path.read_bytes()
        schedule.import_calendar(self.path, [changes[-1]], known_ms=NOW + 5)
        self.assertEqual(self.path.read_bytes(), initial)
        with self.assertRaisesRegex(ValueError, "CLOCK_REVERSED"):
            schedule.import_calendar(self.path, [cpi()], known_ms=NOW + 3)

    def test_summer_time_bad_dates_and_unsupported_topics_never_partially_commit(self):
        summer = cpi(period="2027-06", local_time="2027-07-14T08:30")
        schedule.import_calendar(self.path, [summer], known_ms=NOW, covered_until_ms=NOW + 40 * DAY)
        self.assertEqual(self.read(NOW)["events"][0]["scheduled_ms"], ms("2027-07-14T12:30"))
        self.assertFalse(self.read(NOW)["coverage_missing"])
        self.assertTrue(self.read(NOW + 11 * DAY)["coverage_missing"])
        original = self.path.read_bytes()
        for bad in (
            cpi(topic="PPI"),
            cpi(topic="MINUTES", period="2027-01-04"),
            cpi(timezone="EST"),
            cpi(local_time="2027-03-14T02:30"),
            cpi(local_time="2027-11-07T01:30"),
            cpi(url="https://user:password@www.bls.gov/cpi"),
            cpi(known_ms=0),
            cpi(actual="not part of calendar"),
            cpi(),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                schedule.import_calendar(self.path, [cpi(), bad], known_ms=NOW + 1)
            self.assertEqual(self.path.read_bytes(), original)

    def test_corruption_and_atomic_replace_failure_do_not_discard_history(self):
        schedule.import_calendar(self.path, [cpi()], known_ms=NOW)
        before = self.path.read_bytes()
        with patch.object(schedule.os, "replace", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                schedule.import_calendar(self.path, [cpi(status="CANCELED")], known_ms=NOW + 1)
        self.assertEqual(self.path.read_bytes(), before)
        self.path.write_text("{broken")
        view = self.read(NOW + 2)
        self.assertFalse(view["events"])
        self.assertTrue(view["coverage_missing"])
        self.assertEqual(view["revision"], 0)
        self.assertEqual(view["errors"], ["CALENDAR_UNREADABLE"])

    def test_cached_file_rechecks_identity_and_never_exposes_mutable_storage(self):
        schedule.bootstrap_calendar(self.path, as_of_ms=SEED)
        with patch.object(schedule.json, "loads", wraps=schedule.json.loads) as decode:
            original = self.read(SEED)
            changed = self.read(SEED + 1)
            changed["events"][0]["local_time"] = "forged"
            changed["events"].clear()
            changed["errors"].clear()
            self.assertEqual(self.read(SEED), original)
            self.assertFalse(self.read(SEED - 1)["events"])
            self.assertLessEqual(decode.call_count, 1)
            # A same-size file with the same mtime but a new inode must be rechecked.
            prior = self.path.stat()
            other = self.path.with_name("swap.json")
            other.write_bytes(self.path.read_bytes().replace(b"2027-01-08", b"2027-01-09"))
            os.utime(other, ns=(prior.st_atime_ns, prior.st_mtime_ns))
            os.replace(other, self.path)
            self.assertEqual(self.read(NOW)["errors"], ["CALENDAR_UNREADABLE"])

    def test_nonregular_calendar_is_rejected_before_open(self):
        os.mkfifo(self.path)
        with patch.object(schedule.os, "open", side_effect=AssertionError("opened FIFO")):
            view = self.read(NOW)
            self.assertTrue(view["coverage_missing"])
            self.assertEqual(view["errors"], ["CALENDAR_UNREADABLE"])

    def test_bls_topic_and_statistical_month_are_not_guessed_from_the_release_date(self):
        page = table("CPI").replace(b"Jan. 13", b"Feb. 01").replace(b"08:30 AM", b"TBD", 1)
        first, second = parse_bls_table(page, "CPI")
        self.assertEqual((first["period"], first["local_time"]), ("2026-12", "2027-02-01"))
        self.assertEqual(second["local_time"], "2027-02-11T08:30")
        with self.assertRaises(ValueError):
            parse_bls_table(page, "NFP")


class RefreshTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "calendar.json"
        self.clock = self.enterContext(patch.object(schedule, "_wall_ms", return_value=NOW))
        self.calls = []
        self.pages = {
            BLS + "cpi.htm": table("CPI"),
            BLS + "empsit.htm": table("NFP", "08", "05"),
            FED + "monetarypolicy/fomccalendars.htm": (
                b'2027 FOMC Meetings<div class="fomc-meeting__month">January</div>'
                b'<div class="fomc-meeting__date">26-27</div>'
            ),
            FED + "newsevents/2027-january.htm": (
                "<title>Calendar: January 2027</title>"
                + fed_row("FOMC Meeting", "27")
                + fed_row("FOMC Press Conference", "27", "2:30 p.m.")
                + fed_row("FOMC Minutes", "7")
            ).encode(),
            FED + "newsevents/2027-february.htm": (
                "<title>Calendar: February 2027</title>" + fed_row("Unrelated", "1")
            ).encode(),
        }

    def fetch(self, url):
        self.calls.append(url)
        if url not in self.pages:
            return http.Response(403)
        return http.Response(200, self.pages[url])

    async def refresh(self):
        return await schedule.refresh_calendar(self.path, fetch=self.fetch)

    async def test_concurrent_checks_and_restart_share_one_daily_refresh(self):
        first, same = await asyncio.gather(self.refresh(), self.refresh())
        self.assertEqual(first, same)
        self.assertFalse(first["errors"])
        self.assertFalse(first["coverage_missing"])
        self.assertEqual(first["next_due_ms"], NOW + DAY)
        self.assertEqual({e["topic"] for e in first["events"]}, {"CPI", "NFP", "FOMC", "POWELL"})
        self.assertCountEqual(self.calls, [*self.pages, BLS + "bls.ics"])
        self.clock.return_value = NOW + DAY - 1
        self.assertEqual((await self.refresh())["events"], first["events"])
        self.assertCountEqual(self.calls, [*self.pages, BLS + "bls.ics"])
        self.clock.return_value += 1
        self.pages[BLS + "cpi.htm"] = table("CPI", "15")
        changed = await self.refresh()
        self.assertEqual(changed["revision"], 2)
        edited = [e for e in changed["events"] if e["revision"] > 1]
        self.assertEqual([e["local_time"] for e in edited], ["2027-01-15T08:30"])
        before = schedule.read_calendar(self.path, as_of_ms=NOW + DAY - 1)
        self.assertEqual(before["events"], first["events"])

    async def test_failure_preserves_last_good_events_and_reported_coverage(self):
        before = await self.refresh()
        self.pages.clear()
        self.clock.return_value += DAY
        failed = await self.refresh()
        self.assertEqual(failed["events"], before["events"])
        self.assertEqual(failed["checked_ms"], NOW)
        self.assertEqual(failed["last_refresh_ms"], NOW + DAY)
        self.assertTrue(failed["coverage_missing"])
        self.assertIn("NFP_HTTP_403", failed["errors"])
        self.assertEqual((await self.refresh()), failed)
        self.assertEqual(len(self.calls), 12)

    async def test_annual_cache_distinguishes_http_failure_from_unknown_amendment(self):
        schedule.bootstrap_calendar(self.path, as_of_ms=NOW)
        fresh = await self.refresh()
        self.assertFalse(fresh["cached"])
        pages = self.pages
        self.pages = {}
        self.clock.return_value += DAY
        failed = await self.refresh()
        self.assertIn("NFP_HTTP_403", failed["errors"])
        self.assertTrue(failed["cached"])
        self.assertFalse(failed["coverage_missing"])
        self.assertEqual(failed["events"], fresh["events"])
        upcoming = ms("2027-01-27T19:00") - LEAD
        alerts = CalendarAlerts(self.path, start_ms=upcoming)
        notice = alerts.for_decision(upcoming)
        self.assertIn("已存日程", notice["lines"][0])
        self.assertNotIn("日历覆盖不全", notice["lines"][0])
        self.assertTrue(alerts.status()["cached"])
        self.pages = pages
        self.pages[BLS + "cpi.htm"] = table("CPI", "15").replace(b"08:30 AM", b"TBD", 1)
        self.clock.return_value += DAY
        changed = await self.refresh()
        self.assertTrue(changed["coverage_missing"])
        self.assertFalse(changed["cached"])
        self.assertIn("CPI_TIME_UNKNOWN", changed["errors"])

    async def test_upgrade_preserves_daily_failure_and_next_retry(self):
        schedule.bootstrap_calendar(self.path, as_of_ms=SEED)
        self.pages.clear()
        failed = await self.refresh()
        upgraded = schedule.bootstrap_calendar(self.path, as_of_ms=NOW + 1)
        self.assertEqual(upgraded["next_due_ms"], failed["next_due_ms"])
        self.assertEqual(upgraded["errors"], failed["errors"])
        self.assertTrue(upgraded["cached"])
        self.assertFalse(upgraded["coverage_missing"])

    async def test_known_time_is_completion_and_a_meeting_does_not_invent_a_conference(self):
        del self.pages[FED + "newsevents/2027-january.htm"]
        self.clock.side_effect = (NOW, NOW + 300)
        view = await self.refresh()
        self.assertTrue(view["coverage_missing"])
        self.assertEqual(view["checked_ms"], NOW + 300)
        self.assertFalse(schedule.read_calendar(self.path, as_of_ms=NOW + 299)["events"])
        fed = [e for e in view["events"] if e["source"] == "fed"]
        self.assertEqual([e["topic"] for e in fed], ["FOMC"])
        self.assertEqual(fed[0]["local_time"], "2027-01-27")
        self.assertIsNone(fed[0]["scheduled_ms"])
        self.assertIn("PRESS_CONFERENCE_UNCONFIRMED", view["errors"])

    async def test_partial_annual_list_cannot_downgrade_precise_fed_clock(self):
        first = await self.refresh()
        del self.pages[FED + "newsevents/2027-january.htm"]
        self.clock.return_value += DAY
        second = await self.refresh()
        self.assertEqual(first["events"], second["events"])
        self.assertTrue(second["coverage_missing"])
        self.assertEqual(second["revision"], first["revision"])

    async def test_rescheduled_past_the_horizon_with_unknown_time_retires_old_clock(self):
        await self.refresh()
        self.clock.return_value += DAY
        self.pages[BLS + "cpi.htm"] = (
            table("CPI").replace(b"Jan. 13", b"Mar. 12").replace(b"08:30 AM", b"TBD", 1)
        )
        revised = await self.refresh()
        (event,) = [e for e in revised["events"] if e["event_id"] == "CPI:2026-12"]
        self.assertEqual(event["local_time"], "2027-03-12")
        self.assertIsNone(event["scheduled_ms"])
        self.assertIn("CPI_TIME_UNKNOWN", revised["errors"])

    async def test_ics_fallback_cancellation_and_only_supported_topics(self):
        del self.pages[BLS + "cpi.htm"]
        self.pages[BLS + "bls.ics"] = ics(
            "SUMMARY:Consumer Price Index for December 2026\r\n"
            "DTSTART;TZID=America/New_York:20270113T083000\r\nSTATUS:CANCELLED",
            "SUMMARY:Producer Price Index for December 2026\r\n"
            "DTSTART;TZID=America/New_York:20270120T083000",
        )
        view = await self.refresh()
        self.assertNotIn("PPI", {e["topic"] for e in view["events"]})
        (event,) = [e for e in view["events"] if e["topic"] == "CPI"]
        self.assertEqual((event["status"], event["scheduled_ms"]), ("CANCELED", None))
        self.assertEqual(event["url"], BLS + "bls.ics")
        self.pages[BLS + "cpi.htm"] = table("CPI")
        self.clock.return_value += DAY
        second = await self.refresh()
        updated = {r["event_id"]: r["status"] for r in second["events"]}
        self.assertEqual(updated["CPI:2026-12"], "CANCELED")
