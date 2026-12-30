"""Offline collection through the actual source parsers, SQLite writer and curl adapter."""

import json
import subprocess
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from fly.news import collector, store
from fly.news.sources import fed, fred, http
from tests.news.test_econ import article, fed_row, fred_page, ics, rss

RSS = collector.FED + "/feeds/press_monetary.xml"
STATEMENT = collector.FED + "/newsevents/pressreleases/monetary20261209a.htm"
CPI = collector.FRED + "?rid=10&vs=2027-01-01&ve=2027-01-31"
NFP = CPI.replace("rid=10", "rid=50")
ETAG = {"If-None-Match": '"data-v1"'}


def announcement(url=STATEMENT):
    return rss(article("Federal Reserve issues FOMC statement", link=url))


class PollerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.db = self.enterContext(store.Store(Path(folder) / "news.db", create=True))
        self.now = int(datetime(2027, 1, 3, 9, tzinfo=UTC).timestamp() * 1000)
        for module in (collector, store):
            self.enterContext(patch.object(module, "wall_ms", lambda: self.now))
        self.enterContext(patch.object(collector, "datetime")).now.side_effect = (
            lambda tz: datetime.fromtimestamp(self.now / 1000, tz)
        )
        self.fetch = Mock()
        self.poller = collector.Poller(self.db, fetch=self.fetch)

    def health(self, feed):
        row = self.db.db.execute(
            "SELECT body FROM receipts WHERE feed=? ORDER BY seq DESC LIMIT 1", (feed,)
        ).fetchone()
        return json.loads(row[0])["payload"]

    async def test_once_captures_approaching_release_if_other_feeds_time_out(self):
        self.now = int(datetime(2027, 1, 12, 13, 27, tzinfo=UTC).timestamp() * 1000)

        def respond(url, _):
            if url == CPI:
                return http.Response(200, fred_page())
            raise OSError("CURL_TIMEOUT")

        self.fetch.side_effect = respond
        with patch("fly.news.sources.bluesky.consume") as stream:
            await collector.collect(self.db, once=True, fetch=self.fetch)
            stream.assert_not_called()
        self.assertEqual(self.health("fed.rss")["status"], "down")
        rows = self.db.db.execute("SELECT event_id,reason FROM reviews")
        self.assertEqual([tuple(r) for r in rows], [("CPI:2026-12", "APPROACHING")])
        self.now += 15 * 60_000
        with self.assertRaisesRegex(ValueError, "LIVE_NEWS_RETIRED"):
            await collector.collect(self.db, once=False, fetch=self.fetch)
        self.assertIsNone(self.db.latest("CPI:2026-12")["result"])

    async def test_calendars_fallback_preserves_source_and_reports_gaps(self):
        responses = {
            collector.BLS + "/schedule/news_release/bls.ics": http.Response(403),
            CPI: http.Response(200, fred_page()),
            NFP: http.Response(200, fred_page("Employment Situation", "50", 0)),
            collector.FED + "/monetarypolicy/fomccalendars.htm": http.Response(
                200,
                b'2027 FOMC Meetings<div class="fomc-meeting__month">January</div>'
                b'<div class="fomc-meeting__date">26-27</div>',
            ),
            collector.FED + "/newsevents/2027-january.htm": http.Response(
                200, ("<title>Calendar: January 2027</title>" + fed_row("FOMC Meeting", "27")).encode()
            ),
        }
        self.fetch.side_effect = lambda url, _: responses.get(url, http.Response(503))
        await self.poller.calendars()
        bls = self.health("bls.calendar")
        self.assertEqual(bls["reason"], "HTTP_403")
        self.assertGreaterEqual(bls["retry_ms"] - self.now, 6 * 3600_000)
        self.assertEqual(self.health("fred.nfp.2027-01")["status"], "partial")
        self.assertIsNone(self.db.latest("NFP:2026-12"))
        fact = self.db.latest("CPI:2026-12")
        self.assertEqual(fact["schedule"]["source"], "fred")
        self.assertIsNone(fact["result"])
        self.assertEqual(self.db.latest("FOMC:2027-01-27")["schedule"]["local_time"], "2027-01-27T14:00")

    async def test_partial_primary_coverage_only_falls_back_for_missing_reports(self):
        calendar = ics("SUMMARY:Consumer Price Index for December 2026\r\nDTSTART:20270112T133000Z")
        responses = {
            collector.BLS + "/schedule/news_release/bls.ics": http.Response(200, calendar),
            NFP: http.Response(200, fred_page("Employment Situation", "50")),
        }
        self.fetch.side_effect = lambda url, _: responses.get(url, http.Response(503))
        await self.poller.calendars()
        self.assertNotIn(CPI, [c.args[0] for c in self.fetch.call_args_list])
        self.assertEqual(self.db.latest("CPI:2026-12")["schedule"]["source"], "bls")
        self.assertEqual(self.db.latest("NFP:2026-12")["schedule"]["source"], "fred")

    async def test_http_failures_and_empty_page_never_erase_known_date(self):
        self.fetch.side_effect = [
            http.Response(200, fred_page()),
            http.Response(429, retry_after=180),
            http.Response(200, fred_page(count=0)),
            OSError("CURL_TIMEOUT"),
        ]

        async def poll():
            return await self.poller.poll(
                "fred.cpi.2027-01",
                CPI,
                lambda raw: fred.parse_calendar(raw, "CPI", 2027, 1),
                "schedule",
            )

        await poll()
        before = self.db.latest("CPI:2026-12")
        self.assertIsNotNone(before)
        await poll()
        self.assertEqual(self.health("fred.cpi.2027-01")["retry_ms"], self.now + 180_000)
        self.now += 179_999
        await poll()
        self.assertEqual(self.fetch.call_count, 2)
        self.now += 1
        await poll()
        self.assertEqual(self.health("fred.cpi.2027-01")["status"], "partial")
        self.now += 3600_000
        await poll()
        self.assertEqual(self.health("fred.cpi.2027-01")["status"], "down")
        self.assertEqual(self.db.latest("CPI:2026-12"), before)

    async def test_restart_reuses_validator_only_for_same_resource(self):
        self.fetch.side_effect = [
            http.Response(200, announcement(), ETAG),
            http.Response(304),
            http.Response(304),
        ]
        await self.poller.poll("fed.rss", RSS, fed.parse_rss, "release")
        before = self.db.latest("FOMC:2026-12-09")
        restarted = collector.Poller(self.db, fetch=self.fetch)
        await restarted.poll("fed.rss", RSS, fed.parse_rss, "release")
        self.fetch.assert_called_with(RSS, ETAG)
        self.assertEqual(self.health("fed.rss")["reason"], "NOT_MODIFIED")
        alternate = RSS + "?v=2"
        await restarted.poll("fed.rss", alternate, fed.parse_rss, "release")
        self.fetch.assert_called_with(alternate, None)
        self.assertEqual(self.health("fed.rss")["status"], "down")
        self.assertEqual(self.db.latest("FOMC:2026-12-09"), before)

    async def test_announcement_before_statement_does_not_supply_a_rate(self):
        self.fetch.side_effect = [
            http.Response(200, announcement(), ETAG),
            http.Response(200, b"<p>Not ready</p>"),
            http.Response(304),
            http.Response(200, b"<p>target range for the federal funds rate at 4 to 4-1/4 percent.</p>"),
        ]
        await self.poller.monetary()
        result = self.db.latest("FOMC:2026-12-09")["result"]
        self.assertEqual(result["values"], dict(rate_lower=None, rate_upper=None))
        self.assertEqual(self.health("fed.statement")["reason"], "UNKNOWN_RATE_RANGE")
        self.now += 3600_000
        await self.poller.monetary()
        self.assertEqual(
            [c.args[0] for c in self.fetch.call_args_list], [RSS, STATEMENT, RSS, STATEMENT]
        )
        enriched = self.db.latest("FOMC:2026-12-09")["result"]
        self.assertEqual(enriched["values"], dict(rate_lower="4", rate_upper="4.25"))
        self.assertEqual(enriched["published_ms"], result["published_ms"])
        self.assertNotEqual(enriched["receipt_id"], result["receipt_id"])

    async def test_feed_cannot_choose_an_arbitrary_statement_path_or_day(self):
        wrong_day = STATEMENT.replace("1209", "1210")
        self.fetch.return_value = http.Response(200, announcement(wrong_day))
        await self.poller.monetary()
        self.fetch.assert_called_once_with(RSS, None)


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.run = self.enterContext(patch.object(http.subprocess, "run"))

    def reply(self, body, headers=b"HTTP/1.1 200 OK\r\n"):
        def write(args, **kwargs):
            Path(args[args.index("--dump-header") + 1]).write_bytes(headers)
            Path(args[args.index("--output") + 1]).write_bytes(body)
            return subprocess.CompletedProcess(args, 0, b"200")

        self.run.side_effect = write

    def test_only_configured_https_origins_can_reach_curl(self):
        for url in (
            "http://www.bls.gov/feed/",
            "https://www.bls.gov.proxy.invalid/",
            "https://example.invalid@www.bls.gov/",
            "https://www.bls.gov:444/",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                http.get(url)
        self.run.assert_not_called()

    def test_proxy_headers_ignored_and_conditional_headers_allowlisted(self):
        self.reply(
            b"feed",
            b"HTTP/1.1 200 Connection established\r\nETag: proxy\r\n\r\n"
            b'HTTP/1.1 200 OK\r\nETag: "real"\r\nRetry-After: 120\r\n\r\n',
        )
        response = http.get(
            RSS, {**ETAG, "Authorization": "secret", "If-Modified-Since": "a\r\nInjected: x"}
        )
        self.assertEqual(response, http.Response(200, b"feed", {"If-None-Match": '"real"'}, 120))
        args = self.run.call_args.args[0]
        self.assertEqual(
            [args[i + 1] for i, arg in enumerate(args) if arg == "--header"],
            ['If-None-Match: "data-v1"'],
        )
        self.assertNotIn("--location", args)
        self.assertNotIn("-L", args)
        self.assertIn("--max-filesize", args)

    def test_oversized_reply_and_transport_errors_do_not_escape_as_data(self):
        self.reply(b"x" * (http.MAX_BYTES + 1))
        with self.assertRaisesRegex(ValueError, "TOO_LARGE"):
            http.get(RSS)
        self.run.side_effect = subprocess.TimeoutExpired(["curl"], 15)
        with self.assertRaisesRegex(OSError, "TIMEOUT"):
            http.get(RSS)
