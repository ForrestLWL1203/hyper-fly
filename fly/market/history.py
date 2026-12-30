"""Public BTC candle warmup. Each packet becomes visible at actual receipt.

Hyperliquid request shape adapted from Hyper-Echo hyper/market/rest.py:1106.
https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint
https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Kline-Candlestick-Data
"""

import asyncio
import time
from urllib.parse import urlencode

from fly import diagnostics
from fly.model import check, integer
from .candles import SEED_MS, validate_seed
from .sources import wire

# Newest minutes first. Three small pages per venue, far below the HL 5000-bar window.
PAGES = (("1m", 0, 720), ("1h", 0, 720), ("1m", 720, 720))


def _fetch_page(venue, interval, lo, hi):
    step = SEED_MS[interval]
    req = {"interval": interval, "startTime": lo, "endTime": hi - 1}
    if venue == "hl":
        response = wire.fetch(
            "https://api.hyperliquid.xyz/info", {"type": "candleSnapshot", "req": dict(req, coin="BTC")}
        )
    elif venue == "binance":
        params = urlencode(dict(req, symbol="BTCUSDT", limit=(hi - lo) // step))
        response = wire.fetch("https://fapi.binance.com/fapi/v1/klines?" + params)
    else:
        raise ValueError("UNSUPPORTED_HISTORY_VENUE")
    check(isinstance(response, list) and len(response) <= 5000, "INVALID_HISTORY_RESPONSE")
    rows = []
    for bar in response:
        if venue == "hl":
            check(
                isinstance(bar, dict) and bar.get("s") == "BTC" and bar.get("i") == interval,
                "INVALID_HISTORY_INSTRUMENT",
            )
            start = integer(bar["t"])
            end = integer(bar["T"])
            row = [start, *(bar[key] for key in ("o", "h", "l", "c", "v"))]
        else:
            check(isinstance(bar, list) and len(bar) >= 7, "INVALID_HISTORY_COLUMNS")
            start = integer(bar[0])
            end = integer(bar[6])
            row = bar[:6]
        check(end == start + step - 1, "INVALID_HISTORY_DURATION")
        # Never accept a forming candle, even if the response includes one.
        if lo <= start < hi:
            rows.append(row)
    payload = {"interval": interval, "rows": rows}
    validate_seed(payload, hi)
    return payload


def _now():
    return time.time_ns() // 1_000_000


async def _venue(venue, emit, as_of, pages=PAGES):
    """Return minimum retry delay or zero for a complete refresh."""
    complete = True
    for interval, offset, count in pages:
        step = SEED_MS[interval]
        end = (as_of // step - offset) * step
        start = end - count * step
        try:
            payload = await asyncio.to_thread(_fetch_page, venue, interval, start, end)
        except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError) as exc:
            reason = str(exc) if isinstance(exc, OSError) else "INVALID_RESPONSE"
            emit(
                venue,
                "gap",
                None,
                dict(stream="history", active=True, reason=f"{interval}:{reason}"[:320]),
            )
            return max(60, getattr(exc, "retry_after", 0))
        except Exception as exc:
            if venue != "binance":
                raise
            diagnostics.emit(
                "REFERENCE_ERROR",
                "WARNING",
                source=venue,
                stream="history",
                error_type=type(exc).__name__,
                throttle=True,
            )
            emit(
                venue, "gap", None, dict(stream="history", active=True, reason="REFERENCE_UNAVAILABLE")
            )
            return 60
        # Malformed pages fail as a unit; sparse but authentic bars still inform
        # complete sub-windows. Gaps must remain visible to the consumer.
        complete &= len(payload["rows"]) == count
        emit(venue, "seed", None, payload)
    emit(
        venue,
        "gap",
        None,
        dict(
            stream="history", active=not complete, reason="WARMED" if complete else "INCOMPLETE_HISTORY"
        ),
    )
    return 0 if complete else 240


async def warmup(emit):
    """Fetch both public histories once. Never catch consumer/persistence errors."""
    as_of = _now()
    async with asyncio.TaskGroup() as group:
        for name in ("hl", "binance"):
            group.create_task(_venue(name, emit, as_of))


async def _maintain_one(venue, emit):
    last_complete = None
    failures = 0
    while True:
        as_of = _now()
        minute = as_of // 60_000
        reboot = last_complete is None or minute - last_complete >= 720
        # First restore the incomplete startup minute. Subsequent pages
        # overlap a minute and expand for failed repairs or clock jumps.
        pages = PAGES if reboot else (("1m", 0, max(5, minute - last_complete + 1)),)
        pause = await _venue(venue, emit, as_of, pages)
        if pause:
            # Respect venue-level rejection backoff and avoid a retry spin.
            failures += 1
            await asyncio.sleep(max(pause, min(3600, 60 * 2 ** min(6, failures - 1))))
            continue
        last_complete = minute
        failures = 0
        next_minute = minute + (1 if reboot else 4)
        await asyncio.sleep(max(1, (next_minute * 60_000 + 5000 - _now()) / 1000))


async def maintain(emit):
    """Keep closed bars repaired in parallel with the independent trade stream."""
    async with asyncio.TaskGroup() as group:
        for name in ("hl", "binance"):
            group.create_task(_maintain_one(name, emit))
