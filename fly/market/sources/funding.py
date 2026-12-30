"""Capture confirmed hourly HL funding, with an explicit pre-boundary index proxy.

Public fundingHistory returns time, fundingRate and premium, but no historical
oraclePx. Never infer it from the mark or from a post-boundary observation.
"""

import asyncio
import time

from fly.model import check, integer
from . import wire

HOUR = 3_600_000
MAX_INDEX_AGE = 10_000
ATTEMPTS_MS = (3_000, 15_000, 45_000)
ENDPOINT = "https://api.hyperliquid.xyz/info"


def _history(boundary, now, observed):
    # The venue timestamps a settlement a few milliseconds after the UTC hour.
    # Query just this minute, and never accept a record from the future.
    end = min(boundary + 59_999, now)
    request = dict(type="fundingHistory", coin="BTC", startTime=boundary, endTime=end)
    rows = wire.fetch(ENDPOINT, request)
    check(isinstance(rows, list) and len(rows) == 1, "MISSING_OR_AMBIGUOUS_FUNDING")
    row = rows[0]
    check(isinstance(row, dict) and row["coin"] == "BTC", "INVALID_FUNDING_SYMBOL")
    ts = wire.stamp(row["time"])
    check(boundary <= ts <= end, "INVALID_FUNDING_TIME")
    rate = wire.plain(wire.amount(row["fundingRate"], signed=True))
    observed_ms, index = observed
    return ts, dict(settlement_ms=boundary, oracle_px=index, rate=rate, index_observed_ms=observed_ms)


class Funding:
    def __init__(self):
        self._hour = None
        self._last_ms = None
        self._index = None
        self._queue = asyncio.Queue()
        self._processing = False
        self._gap = False

    def observe(self, venue, kind, recv_ms, payload):
        """Called synchronously on accepted receipts including the one-second clock."""
        integer(recv_ms)
        if self._last_ms is not None and recv_ms < self._last_ms:
            return
        self._last_ms = recv_ms
        hour = recv_ms // HOUR * HOUR
        if self._hour is not None and hour != self._hour:
            boundary = self._hour + HOUR
            self._queue.put_nowait((boundary, self._index))
            if hour > boundary:
                # A long suspension cannot provide extra oracle observations.
                self._queue.put_nowait((hour, None))
            self._index = None
        self._hour = hour
        if venue != "hl":
            return
        if kind == "gap" and payload["stream"] in ("context", "all") and payload["active"]:
            self._index = None
        elif kind == "context" and "index" in payload:
            self._index = recv_ms, wire.price(payload["index"])

    def pending(self):
        """Allow orderly shutdown to record a gap if confirmation is outstanding."""
        return self._processing or not self._queue.empty()

    async def _confirm(self, boundary, observed):
        if observed is None or not 0 < boundary - observed[0] <= MAX_INDEX_AGE:
            return None
        for delay in ATTEMPTS_MS:
            now = time.time_ns() // 1_000_000
            if now < boundary + delay:
                await asyncio.sleep((boundary + delay - now) / 1000)
            try:
                return await asyncio.to_thread(
                    _history, boundary, time.time_ns() // 1_000_000, observed
                )
            except OSError as err:
                if getattr(err, "retry_after", 0):
                    break
            except (ValueError, TypeError, KeyError, RecursionError):
                continue
        return None

    async def run(self, emit):
        while True:
            boundary, observed = await self._queue.get()
            self._processing = True
            result = await self._confirm(boundary, observed)
            if result is None:
                self._gap = True
                reason = (
                    "NO_RECENT_INDEX"
                    if observed is None or boundary - observed[0] > MAX_INDEX_AGE
                    else "UNCONFIRMED_RATE"
                )
                emit(
                    "hl",
                    "gap",
                    None,
                    dict(stream="settlement", active=True, reason=f"{reason}:{boundary}"),
                )
            else:
                ts, payload = result
                if self._gap:
                    emit("hl", "gap", None, dict(stream="settlement", active=False, reason="RESUMED"))
                    self._gap = False
                emit("hl", "settlement", ts, payload)
            self._processing = False
