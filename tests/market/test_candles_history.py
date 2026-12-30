"""Offline warmup pages from both public schemas."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

from fly.market import history
from fly.market.candles import Candles, MINUTE, HOUR, DAY


NOW = 45 * DAY + 35 * MINUTE + 20_000


def fake(url, body=None):
    history.wire._allowed(url, body)
    if body is not None:
        req = body["req"]
    else:
        req = dict(parse_qsl(urlsplit(url).query))
    start, end = int(req["startTime"]), int(req["endTime"])
    delta = MINUTE if req["interval"] == "1m" else HOUR
    data = []
    for t in range(start, end + 1, delta):
        if body:
            data.append(
                dict(
                    t=t,
                    T=t + delta - 1,
                    o="100",
                    h="101",
                    l="99",
                    c="100",
                    v="1",
                    s="BTC",
                    i=req["interval"],
                )
            )
        else:
            data.append([t, "100", "101", "99", "100", "1", t + delta - 1, "100", 1, "1", "100", "0"])
    return data


class WarmupTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.history = self.enterContext(patch.object(history.wire, "fetch", side_effect=fake))
        self.enterContext(patch.object(history.time, "time_ns", return_value=NOW * 1_000_000))

    def append(self, *args):
        self.events.append(args)

    async def test_exact_complete_disjoint_pages_before_now(self):
        await history.warmup(self.append)
        self.assertEqual(self.history.call_count, 6)
        for name in ("hl", "binance"):
            events = [e for e in self.events if e[0] == name]
            self.assertEqual([e[1] for e in events], ["seed"] * 3 + ["gap"])
            self.assertFalse(events[-1][3]["active"])
            c = Candles()
            for _, _, exchange, data in events[:3]:
                self.assertIsNone(exchange)
                c.seed(data, NOW)
            self.assertEqual(len(c._hours), 720)
            self.assertEqual(len(c._minutes), 1440)
            self.assertEqual(max(c._hours) + HOUR, 45 * DAY)
            self.assertEqual(max(c._minutes) + MINUTE, NOW - 20_000)
            self.assertEqual(c.snapshot(NOW)["windows"]["1h"]["atr14"], "2")

    async def test_unavailable_binance_does_not_disable_hl(self):
        def unavailable(url, body=None):
            if body is None:
                raise OSError("HTTP_429")
            return fake(url, body)

        self.history.side_effect = unavailable
        await history.warmup(self.append)
        self.assertEqual(self.history.call_count, 4)
        gaps = {venue: p for venue, k, _, p in self.events if k == "gap"}
        self.assertTrue(gaps["binance"]["active"])
        self.assertEqual(gaps["binance"]["reason"], "1m:HTTP_429")
        self.assertFalse(gaps["hl"]["active"])

    async def test_sparse_response_keeps_observations_and_marks_gap(self):
        self.history.side_effect = lambda *args: fake(*args)[1:]
        await history._venue("hl", self.append, NOW)
        self.assertEqual(len(self.events), 4)
        self.assertEqual(len(self.events[0][3]["rows"]), 719)
        self.assertTrue(self.events[-1][3]["active"])

    async def test_forming_excluded_and_wrong_symbol_rejected(self):
        self.history.side_effect = None
        raw = fake(
            "https://api.hyperliquid.xyz/info",
            {
                "type": "candleSnapshot",
                "req": {"coin": "BTC", "interval": "1h", "startTime": HOUR, "endTime": 3 * HOUR - 1},
            },
        )
        self.history.return_value = raw
        p = history._fetch_page("hl", "1h", HOUR, 2 * HOUR)
        self.assertEqual(len(p["rows"]), 1)
        raw[0]["s"] = "ETH"
        with self.assertRaisesRegex(ValueError, "INSTRUMENT"):
            history._fetch_page("hl", "1h", HOUR, 2 * HOUR)
        raw[0].update(s="BTC", T=2 * HOUR)
        with self.assertRaisesRegex(ValueError, "DURATION"):
            history._fetch_page("hl", "1h", HOUR, 2 * HOUR)

    async def test_persistence_error_propagates(self):
        def write(*args):
            raise OSError("database")

        with self.assertRaisesRegex(OSError, "database"):
            await history._venue("binance", write, NOW)

    async def test_refresh_repairs_overlapping_minute_in_bounded_batches(self):
        # Advance a simulated clock through boot, a failed repair and recovery.
        current = NOW
        sleeps = []

        async def sleep(seconds):
            nonlocal current
            current += int(seconds * 1000)
            sleeps.append(seconds)
            if len(sleeps) == 4:
                raise RuntimeError("stop")

        def respond(url, body):
            if len(sleeps) == 1:
                error = OSError("HTTP_403")
                error.retry_after = 600
                raise error
            return fake(url, body)

        self.history.side_effect = respond
        with (
            patch.object(history, "_now", side_effect=lambda: current),
            patch.object(history.asyncio, "sleep", sleep),
        ):
            with self.assertRaisesRegex(RuntimeError, "stop"):
                await history._maintain_one("hl", self.append)
        self.assertEqual(sleeps, [45, 600, 240, 240])
        rows = [len(p["rows"]) for _, kind, _, p in self.events if kind == "seed"]
        self.assertEqual(rows, [720, 720, 720, 12, 5])
        gaps = [p["active"] for _, kind, _, p in self.events if kind == "gap"]
        self.assertEqual(gaps, [False, True, False, False])
