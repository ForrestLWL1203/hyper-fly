"""Binance connector failures must not cancel the primary market tasks."""

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from fly.market import history
from fly.market.sources import live
from tests.market.test_core import T, book


class ReferenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_unexpected_connector_error_does_not_cancel_hl(self):
        arrived = asyncio.Event()
        continued = asyncio.Event()
        rows = []

        async def events(url=live.bn.OI):
            if url == live.hl.URL:
                await arrived.wait()
                yield "book", T, book()["payload"]
                continued.set()
                await asyncio.Event().wait()
            raise RuntimeError("private connector error")

        def emit(venue, kind, ts, payload):
            rows.append((venue, kind, payload))
            if venue == "binance" and kind == "gap" and payload["stream"] == "book":
                arrived.set()

        with patch.object(live, "_watch", events), patch.object(live, "_interest", events):
            task = asyncio.create_task(live.run(emit))
            try:
                await asyncio.wait_for(continued.wait(), 1)
                self.assertFalse(task.done())
                self.assertEqual(rows[-1][:2], ("hl", "book"))
                self.assertNotIn("private", str(rows))
                self.assertIn("REFERENCE_UNAVAILABLE", str(rows))
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

    async def test_invalid_reference_isolated_but_ledger_errors_always_escape(self):
        async def invalid():
            yield "book", T, {"bids": []}

        def emit(venue, kind, ts, payload):
            self.assertEqual(
                (venue, kind, payload["stream"], payload["active"]), ("binance", "gap", "book", True)
            )
            raise RuntimeError("write failed")

        with self.assertRaisesRegex(RuntimeError, "write failed"):
            await live._consume("binance", ("book",), invalid, emit)

    async def test_reference_history_failure_does_not_disable_hl_or_hide_storage_error(self):
        calls = []
        with patch.object(
            history.asyncio, "to_thread", new=AsyncMock(side_effect=RuntimeError("private"))
        ):
            delay = await history._venue("binance", lambda *row: calls.append(row), T)
            self.assertGreaterEqual(delay, 60)
            self.assertEqual(
                calls[0][-1], dict(stream="history", active=True, reason="REFERENCE_UNAVAILABLE")
            )
            with self.assertRaisesRegex(RuntimeError, "private"):
                await history._venue("hl", lambda *row: calls.append(row), T)

            def broken(*row):
                raise OSError("disk")

            with self.assertRaisesRegex(OSError, "disk"):
                await history._venue("binance", broken, T)
