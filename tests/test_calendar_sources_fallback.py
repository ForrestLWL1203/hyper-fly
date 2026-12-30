"""Cross-check the calendar feeds without any network or wall clock."""

from datetime import date
from unittest import TestCase

from fly.news.sources.schedule import _board, _labor
from tests.news.test_econ import fed_row, ics
from tests.news.test_schedule import table


class LaborScheduleTests(TestCase):
    def labor(self, html, *events):
        pages = {
            "CPI": (html, None if html else "HTTP_403"),
            "NFP": (table("NFP", "08", "05"), None),
            "ICS": (ics(*events), None),
        }
        errors = []
        releases = _labor(pages, "2027-01-02", "2027-02-12", errors, ())
        return [r for r in releases if r["topic"] == "CPI"], errors

    def test_subscription_extends_stale_table_but_never_replaces_published_time(self):
        old = table("CPI").split(b"<tr><td>January")[0] + b"</table>"
        rows, errors = self.labor(
            old,
            "SUMMARY:Consumer Price Index for December 2026\r\nDTSTART:20270114T133000Z",
            "SUMMARY:Consumer Price Index for January 2027\r\nDTSTART:20270211T133000Z",
        )
        self.assertEqual(errors, [])
        self.assertEqual(
            [(r["period"], r["local_time"]) for r in rows],
            [("2026-12", "2027-01-13T08:30"), ("2027-01", "2027-02-11T08:30")],
        )
        self.assertTrue(rows[1]["url"].endswith("/bls.ics"))

    def test_undated_reference_month_does_not_fill_a_gap_in_explicit_table(self):
        old = table("CPI").split(b"<tr><td>January")[0] + b"</table>"
        event = "SUMMARY:Consumer Price Index\r\nDTSTART:20270211T133000Z"
        rows, errors = self.labor(old, event)
        self.assertEqual(errors, ["CPI_STALE"])
        self.assertEqual([r["period"] for r in rows], ["2026-12"])
        # If the entire table is unavailable, retain the existing ICS fallback.
        (row,), errors = self.labor(None, event)
        self.assertEqual(errors, [])
        self.assertNotIn("implicit_period", row)


class BoardScheduleTests(TestCase):
    def board(self, month, name, day, extra=""):
        annual = (
            f'2027 FOMC Meetings<div class="fomc-meeting__month">{name}</div>'
            f'<div class="fomc-meeting__date">{day-1}-{day}</div>'
        ).encode()
        monthly = f"<title>Calendar: {name} 2027</title>" + fed_row("Unrelated", "13") + extra
        pages = {"meetings": (annual, None), f"2027-{month}": (monthly.encode(), None)}
        errors = []
        rows = list(_board(pages, "2027-10-01", "2027-12-31", [date(2027, month, 1)], errors))
        self.assertEqual(errors, [])
        return rows

    def test_generic_meeting_does_not_imply_a_decision_on_superseded_dates(self):
        for month, name, day in ((10, "October", 27), (12, "December", 8)):
            with self.subTest(month=month):
                self.assertEqual(self.board(month, name, day), [])
                self.assertEqual(self.board(month, name, day, fed_row("FOMC Meeting", str(day))), [])

    def test_explicit_monthly_releases_still_take_precedence(self):
        for month, name, day in ((10, "October", 27), (11, "November", 17), (12, "December", 8)):
            with self.subTest(month=month):
                event = "FOMC Meeting" if month == 11 else "FOMC Statement"
                rows = self.board(
                    month, name, day,
                    fed_row(event, str(day)) + fed_row("FOMC Press Conference", str(day), "2:30 p.m."),
                )
                stamp = f"2027-{month}-{day:02}"
                self.assertEqual(
                    [(r["topic"], r["local_time"]) for r in rows],
                    [("FOMC", stamp + "T14:00"), ("POWELL", stamp + "T14:30")],
                )
