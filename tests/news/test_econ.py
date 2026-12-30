"""Compact offline fixtures for the four public calendar/release formats."""

import unittest
from datetime import datetime, timezone

from fly.news.sources import bls, fed, fred


def rss(*items):
    return ("<rss><channel>" + "".join(items) + "</channel></rss>").encode()


def article(title, description="", pub="Wed, 9 Dec 2026 19:00:00 GMT", link=""):
    return (
        f"<item><title>{title}</title><link>{link}</link>"
        f"<description><![CDATA[{description}]]></description>"
        f"<pubDate>{pub}</pubDate></item>"
    )


def fed_row(label, day="28", clock="2:00 p.m."):
    return (
        f'<div class="row"><div class="col-xs-2"><p>{clock}</p></div>'
        f'<div class="col-xs-7"><p>{label}</p></div>'
        f'<div class="col-xs-3"><p>{day}</p></div></div>'
    )


class BoardTests(unittest.TestCase):
    def test_calendar_distinguishes_press_conference_from_meeting_description(self):
        html = (
            "<title>Federal Reserve Board - Calendar: January 2026 </title>"
            + fed_row(
                '<a href="https://example.invalid"> FOMC Press Conference </a>', clock="2:30 p.m."
            )
            + fed_row("FOMC Meeting </p><p>January&nbsp;27 - 28</p><p>Press Conference")
            + fed_row("FOMC Minutes", "7", "TBD")
            + fed_row("Reminder of FOMC Meeting", "27")
        ).encode()
        rows = fed.parse_calendar(html, 2026, 1)
        self.assertEqual(
            [(r["topic"], r["local_time"]) for r in rows],
            [("MINUTES", "2026-01-07"), ("FOMC", "2026-01-28T14:00"), ("POWELL", "2026-01-28T14:30")],
        )
        self.assertEqual(rows[1]["period"], rows[2]["period"])
        self.assertEqual(rows[1]["timezone"], "America/New_York")
        self.assertNotIn("example.invalid", str(rows))
        with self.assertRaises(ValueError):
            fed.parse_calendar(html, 2026, 12)

    def test_meeting_list_dates_only_in_requested_year(self):
        def entry(month, days):
            return (
                f'<div class="fomc-meeting__month col-xs-5"><strong>{month}</strong></div>'
                f'<div class="fomc-meeting__date col-xs-4">{days}</div>'
            )

        html = (
            "<h4>2023 FOMC Meetings</h4>"
            + entry("Jan/Feb", "31-1")
            + entry("March", "21-22*")
            + entry("May", "5 (notation vote)")
            + "<h4>2024 FOMC Meetings</h4>"
            + entry("May", "1-2")
        ).encode()
        rows = fed.parse_meetings(html, 2023)
        self.assertEqual([r["local_time"] for r in rows], ["2023-02-01", "2023-03-22"])
        self.assertTrue(all(r["topic"] == "FOMC" for r in rows))
        with self.assertRaises(ValueError):
            fed.parse_meetings(html, 2025)

    def test_rss_does_not_conflate_discount_minutes_projections_and_statement(self):
        data = rss(
            article(
                "Federal Reserve issues FOMC statement", link="https://www.federalreserve.gov/release"
            ),
            article(
                "Minutes of the Federal Open Market Committee, October 27-28, 2026",
                pub="Wed, 18 Nov 2026 19:00:00 GMT",
            ),
            article("Minutes of the Board&#39;s discount rate meetings"),
            article("Board releases economic projections from the FOMC meeting"),
        )
        rows = fed.parse_rss(data)
        self.assertEqual(
            [(r["topic"], r["period"]) for r in rows],
            [("FOMC", "2026-12-09"), ("MINUTES", "2026-11-18")],
        )
        self.assertEqual(
            rows[0]["published_ms"],
            int(datetime(2026, 12, 9, 19, tzinfo=timezone.utc).timestamp()) * 1000,
        )
        self.assertEqual(rows[0]["values"], {"rate_lower": None, "rate_upper": None})
        self.assertEqual(rows[1]["values"], {})

    def test_statement_extracts_target_range_not_move_or_dissent(self):
        phrase = "target range for the federal funds rate "
        data = f"<p>{phrase}by 1/4&thinsp;percentage point to 4 to 4-1/4 percent.</p>"
        self.assertEqual(fed.parse_statement(data.encode()), dict(rate_lower="4", rate_upper="4.25"))
        hold = f"<p>{phrase}at 3-1/2 to 3-3/4 percent.</p>"
        self.assertEqual(fed.parse_statement(hold.encode()), dict(rate_lower="3.5", rate_upper="3.75"))
        for text in (
            data + hold,
            phrase + "to 5 to 3 percent",
            "<script>" + data + "</script>",
            "by 1/4 point",
        ):
            self.assertEqual(fed.parse_statement(text.encode()), dict(rate_lower=None, rate_upper=None))

    def test_invalid_sources_do_not_look_like_no_news(self):
        for raw in (
            b"<html>Access denied</html>",
            b"<rss>",
            b"<!DOCTYPE rss><rss/>",
            rss(article("Statement", link="https://www.federalreserve.gov@elsewhere.invalid/")),
            rss(article("Statement", pub="Wed, 9 Dec 2026 19:00:00")),
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                fed.parse_rss(raw)


def fred_page(name="Consumer Price Index", rid="10", count=1):
    content = (
        '<tr class="odd"><td colspan="2"><span>Tuesday January 12, 2027</span> Updated</td></tr>'
        f'<tr><td nowrap> 7:30 am </td><td><a href="/release?rid={rid}">{name}</a></td></tr>'
        if count
        else "No release dates are available for the selected options."
    )
    return (
        f'<meta name="description" content="{count} economic release dates for release: {name}. FRED">'
        '<input id="rc-vs" value="2027-01-01"><input id="rc-ve" value="2027-01-31">'
        f"<table>{content}</table>"
    ).encode()


class FredTests(unittest.TestCase):
    def test_central_time_december_reference_month_and_no_actuals(self):
        for topic, page in (("CPI", fred_page()), ("NFP", fred_page("Employment Situation", "50"))):
            (row,) = fred.parse_calendar(page, topic, 2027, 1)
            self.assertEqual(row["topic"], topic)
            self.assertEqual(row["local_time"], "2027-01-12T07:30")
            self.assertEqual(row["timezone"], "America/Chicago")
            self.assertEqual(row["period"], "2026-12")
            self.assertNotIn("values", row)

    def test_only_explicit_empty_calendar_is_empty(self):
        self.assertEqual(fred.parse_calendar(fred_page(count=0), "CPI", 2027, 1), [])
        for page in (
            b"Access denied",
            fred_page().split(b"<table>")[0],
            fred_page(rid="50"),
            fred_page().replace(b"2027-01-31", b"2026-12-31"),
            fred_page(count=2),
            fred_page("Employment Situation", "50"),
            fred_page().replace(b"7:30", b"27:30"),
        ):
            with self.subTest(page=page), self.assertRaises(ValueError):
                fred.parse_calendar(page, "CPI", 2027, 1)


def ics(*events):
    return (
        "BEGIN:VCALENDAR\r\n"
        + "".join(f"BEGIN:VEVENT\r\n{event}\r\nEND:VEVENT\r\n" for event in events)
        + "END:VCALENDAR\r\n"
    ).encode()


class BlsTests(unittest.TestCase):
    def test_ics_unfolding_timezones_and_unknown_time(self):
        rows = bls.parse_ics(
            ics(
                "SUMMARY:Consumer Price In\r\n dex for December 2025\r\nDTSTART:20260115T133000Z",
                "SUMMARY:Employment Situation\r\nDTSTART:20260702T123000Z",
                "SUMMARY:Producer Price Index\r\nDTSTART;VALUE=DATE:20260716",
                "SUMMARY:Employment Situation of Veterans\r\nDTSTART:20260716T123000Z",
            )
        )
        self.assertEqual(
            [(r["topic"], r["period"], r["local_time"]) for r in rows],
            [
                ("CPI", "2025-12", "2026-01-15T08:30"),
                ("NFP", "2026-06", "2026-07-02T08:30"),
                ("PPI", "2026-06", "2026-07-16"),
            ],
        )
        self.assertTrue(all(r["timezone"] == "America/New_York" for r in rows))

    def test_ics_newest_sequence_preserves_reference_month_after_delay(self):
        event = "UID:cpi-june\r\nSUMMARY:Consumer Price Index for June 2026\r\nDTSTART;TZID=America/New_York:"
        newer = event + "20260803T083000\r\nSEQUENCE:2\r\nSTATUS:CANCELLED"
        older = event + "20260714T083000\r\nSEQUENCE:1"
        (row,) = bls.parse_ics(ics(newer, older))
        self.assertEqual(row["period"], "2026-06")
        self.assertEqual(row["local_time"], "2026-08-03T08:30")
        self.assertEqual(row["status"], "CANCELED")
        with self.assertRaises(ValueError):
            bls.parse_ics(ics(older.replace("America/New_York", "America/Chicago")))
        with self.assertRaises(ValueError):
            bls.parse_ics(ics(older)[:-10])

    def test_rss_distinguishes_headline_core_and_periods(self):
        (row,) = bls.parse_rss(
            rss(
                article(
                    "Consumer Price Index - November 2026",
                    "CPI rose 0.2 percent in November. Over the last 12 months, the all items index rose 2.4 percent. "
                    "The index for all items less food and energy fell 0.1 percent in November. "
                    "Energy prices rose 7.2 percent over the year.",
                )
            )
        )
        self.assertEqual(row["values"], dict(mom="0.2", yoy="2.4", core_mom="-0.1", core_yoy=None))

    def test_payrolls_and_prior_month_revised_level_are_separate(self):
        (row,) = bls.parse_rss(
            rss(
                article(
                    "Employment Situation - November 2026",
                    "Total nonfarm payroll employment increased by 123,000 in November. "
                    "The change for October was revised down by 10,000, from +90,000 to +80,000.",
                )
            )
        )
        self.assertEqual(row["values"], dict(payrolls="123000", prior_revised="80000"))
        (row,) = bls.parse_rss(rss(article("Producer Price Index - November 2026")))
        self.assertEqual(row["values"], dict(mom=None, yoy=None))

    def test_concise_headlines_and_missing_units(self):
        cpi, ppi, nfp, unclear = bls.parse_rss(
            rss(
                article("CPI for all items rises 0.3% in November"),
                article("PPI for final demand falls 0.1% in November"),
                article("Payroll employment rises by 105,000 in November"),
                article(
                    "Employment Situation", "Total nonfarm payroll employment fell by 1.2 percent."
                ),
            )
        )
        self.assertEqual(cpi["values"]["mom"], "0.3")
        self.assertEqual(ppi["values"]["mom"], "-0.1")
        self.assertEqual(nfp["values"]["payrolls"], "105000")
        self.assertIsNone(unclear["values"]["payrolls"])
