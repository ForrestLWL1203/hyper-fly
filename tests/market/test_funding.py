"""Offline UTC-boundary funding cases. No network or trading account."""

import asyncio
from contextlib import suppress
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from fly.market.sources import funding as f

T = 500000 * f.HOUR


def row(t=T + 40):
    return dict(coin="BTC", time=t, fundingRate="-0.00001250", premium="0.00042")


class FundingTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.monitor = f.Funding()
        self.observe = self.monitor.observe
        self.events = []
        self.fetch = self.enterContext(patch.object(f.wire, "fetch", return_value=[row()]))
        self.enterContext(patch.object(f.time, "time_ns", return_value=(T + 2 * f.HOUR) * 1_000_000))

    async def process(self, count=1):
        ready = asyncio.Event()

        def emit(*args):
            self.events.append(args)
            if len(self.events) == count:
                ready.set()

        task = asyncio.create_task(self.monitor.run(emit))
        try:
            await asyncio.wait_for(ready.wait(), 1)
            self.assertFalse(self.monitor.pending())
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def test_pre_boundary_index_only_and_published_rate_not_predicted(self):
        self.observe("hl", "context", T - 10_000, dict(index="51000", funding="0.1"))
        self.observe("hl", "context", T - 333, dict(index="51005.0", funding="0.2"))
        self.observe("binance", "context", T - 1, dict(index="50999"))
        self.observe("hl", "context", T, dict(index="51099"))
        self.observe("system", "clock", T + 1000, {})
        self.observe("hl", "context", T - 30, dict(index="50000"))
        self.assertTrue(self.monitor.pending())
        await self.process()
        self.fetch.assert_called_once_with(
            f.ENDPOINT, dict(type="fundingHistory", coin="BTC", startTime=T, endTime=T + 59999)
        )
        self.assertEqual(
            self.events,
            [
                (
                    "hl",
                    "settlement",
                    T + 40,
                    dict(
                        settlement_ms=T, index_observed_ms=T - 333, oracle_px="51005", rate="-0.0000125"
                    ),
                )
            ],
        )

    async def test_start_on_hour_never_backfills(self):
        self.observe("hl", "context", T, dict(index="50000"))
        self.observe("system", "clock", T + 3000, {})
        self.assertFalse(self.monitor.pending())

    async def test_stale_or_interrupted_context_never_forges_index(self):
        self.observe("hl", "context", T - 10_001, dict(index="50999"))
        self.observe("system", "clock", T, {})
        self.observe("hl", "context", T + f.HOUR - 1, dict(index="51000"))
        self.observe("hl", "gap", T + f.HOUR - 1, dict(stream="all", active=True))
        self.observe("system", "clock", T + f.HOUR, {})
        await self.process(2)
        self.fetch.assert_not_called()
        for venue, kind, exchange, p in self.events:
            self.assertEqual(
                (venue, kind, exchange, p["stream"], p["active"]),
                ("hl", "gap", None, "settlement", True),
            )
            self.assertIn("NO_RECENT_INDEX", p["reason"])

    async def test_late_or_missing_rate_and_resume(self):
        self.observe("hl", "context", T - 5000, dict(index="51000"))
        self.observe("system", "clock", T, {})
        self.observe("hl", "context", T + f.HOUR - 10000, dict(index="53000"))
        self.observe("system", "clock", T + f.HOUR, {})
        self.fetch.side_effect = [[], [row(T - 1)], [row(), row()], [row(T + f.HOUR + 5)]]
        await self.process(3)
        self.assertEqual([k for _, k, _, _ in self.events], ["gap", "gap", "settlement"])
        self.assertEqual([self.events[i][3]["active"] for i in range(2)], [True, False])
        self.assertEqual(self.events[-1][3]["settlement_ms"], T + f.HOUR)

    async def test_retries_wait_for_the_real_hour_and_skip_rate_limit(self):
        self.observe("hl", "context", T - 2, dict(index="53000"))
        self.observe("system", "clock", T, {})
        limited = OSError("HTTP_429")
        limited.retry_after = 120
        self.fetch.side_effect = limited
        with (
            patch.object(f.time, "time_ns", return_value=T * 1_000_000),
            patch.object(f.asyncio, "sleep") as delay,
        ):
            await self.process()
            delay.assert_awaited_once_with(3)
        self.fetch.assert_called_once()
        self.assertEqual(self.events[0][1], "gap")

    async def test_cancellation_while_waiting_marks_pending(self):
        self.observe("hl", "context", T - 1, dict(index="53000"))
        self.observe("system", "clock", T, {})
        with patch.object(f.time, "time_ns", return_value=T * 1_000_000):
            task = asyncio.create_task(self.monitor.run(lambda *a: self.events.append(a)))
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(self.monitor.pending())
        self.assertEqual(self.events, [])
        self.fetch.assert_not_called()
