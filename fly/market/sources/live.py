"""Public, read-only BTC feeds. Cancellation tears down all sockets and polling.

Each independent feed retries network and wire errors only. A journal failure
escapes to the caller, never masquerading as a dropped connection.
"""

import asyncio
from builtins import anext
from contextlib import aclosing
import random
import re
import time

from fly import diagnostics
from fly.model import check
from ..model import FRAME_TIMEOUT, validate
from . import binance as bn
from . import hyperliquid as hl
from .wire import MAX_BYTES, fetch, packet

OI_INTERVAL = 30
DEPTH_REFRESH_INTERVAL = 15


class _Offline(Exception):
    def __init__(self, reason, minimum_wait=0):
        super().__init__(reason)
        self.minimum_wait = minimum_wait


def _get(url):
    try:
        return fetch(url)
    except OSError as exc:
        raise _Offline(str(exc), getattr(exc, "retry_after", 0)) from exc


async def _watch(url):
    from websockets.asyncio.client import connect
    from websockets.exceptions import InvalidStatus, WebSocketException

    check(url in (hl.URL, bn.DEPTH, bn.MARKET), "UNEXPECTED_ENDPOINT")
    opened_ms = time.time_ns() // 1_000_000
    preconnect_gap = False
    refresh = candidate = None
    refresh_after = 0
    try:
        async with connect(
            url,
            open_timeout=8,
            close_timeout=2,
            max_size=MAX_BYTES,
            max_queue=128,
            ping_interval=20,
            ping_timeout=10,
        ) as ws:
            if url == hl.URL:
                required = ("book", "context")
                decoder = hl.Decoder()
                for subscription in hl.SUBSCRIPTIONS:
                    await ws.send(subscription)
            elif url == bn.MARKET:
                required = ("context",)
                decoder = bn.Market()
            else:
                required = ("book",)
                decoder = None
            # A continuously active trade stream doesn't imply mark or book health.
            pending = dict.fromkeys(required, time.monotonic())
            while True:
                async with asyncio.timeout(FRAME_TIMEOUT):
                    frame = await ws.recv()
                row = packet(frame)
                if decoder is None:
                    # The websocket is already buffering diffs. Bridge them to
                    # the REST update ID before publishing the first book.
                    decoder = bn.Depth(await asyncio.to_thread(_get, bn.SNAPSHOT))
                previous = decoder.last if url == bn.DEPTH else None
                events = decoder.decode(row)
                if events and url == bn.DEPTH:
                    # Keep consuming the current verified book during REST. Its
                    # sequence and depth checks always run first, even on rollover.
                    if refresh is not None and refresh.done():
                        task, refresh = refresh, None
                        try:
                            candidate = bn.Depth(task.result())
                        except (_Offline, ValueError, KeyError, TypeError,
                                ArithmeticError, IndexError, RecursionError) as exc:
                            if isinstance(exc, _Offline) and exc.minimum_wait:
                                raise  # Respect the endpoint's full rate-limit delay.
                            # A malformed optional snapshot does not invalidate
                            # the verified socket. Conflicts below still fail closed.
                            diagnostics.emit("DEPTH_REFRESH_FAILED", "WARNING", source="binance")
                    if candidate is not None and candidate.anchor <= row["u"]:
                        if candidate.bridges(previous, row, events):
                            decoder = candidate
                        candidate = None
                    if (refresh is None and candidate is None and decoder.low_reserve()
                            and time.monotonic() >= refresh_after):
                        refresh_after = time.monotonic() + DEPTH_REFRESH_INTERVAL
                        refresh = asyncio.create_task(asyncio.to_thread(_get, bn.SNAPSHOT))
                for event in events:
                    # HL may greet a new subscription with historical prints.
                    # Never consume an order queue with a pre-connection trade.
                    if url == hl.URL and event[0] == "trade" and event[1] < opened_ms:
                        if not preconnect_gap:
                            preconnect_gap = True
                            yield (
                                "gap",
                                None,
                                dict(stream="trade", active=True, reason="PRECONNECT_TRADES"),
                            )
                        continue
                    if event[0] in pending:
                        pending[event[0]] = time.monotonic()
                    yield event
                if time.monotonic() - min(pending.values()) > FRAME_TIMEOUT:
                    raise _Offline("STREAM_STALLED")
    except InvalidStatus as exc:
        status = exc.response.status_code
        raise _Offline(f"WS_{status}", 120 if status in (403, 429, 451) else 0) from exc
    except (WebSocketException, OSError, EOFError) as exc:
        # Diagnostics accept uppercase reason codes only. Do not log raw socket errors.
        raise _Offline(type(exc).__name__.upper()) from exc
    finally:
        if refresh is not None:
            refresh.cancel()
            await asyncio.gather(refresh, return_exceptions=True)


async def _interest():
    while True:
        yield bn.interest(await asyncio.to_thread(_get, bn.OI))
        await asyncio.sleep(OI_INTERVAL)


async def _reference(factory):
    """Only source-side failures are recoverable. Never wrap the paper writer."""
    try:
        async with aclosing(factory()) as reader:
            async for kind, ts, payload in reader:
                # A malformed reference must be dropped before it reaches
                # Market.step, which shares one cursor with the primary feed.
                validate(
                    dict(
                        venue="binance",
                        kind=kind,
                        exchange_ms=ts,
                        recv_ms=time.time_ns() // 1_000_000,
                        payload=payload,
                    )
                )
                yield kind, ts, payload
    except (_Offline, ValueError, KeyError, TypeError, ArithmeticError, IndexError, RecursionError):
        raise
    except Exception as exc:
        # An unexpected connector failure must not cancel sibling HL tasks.
        # asyncio.CancelledError and process shutdown still propagate.
        diagnostics.emit(
            "REFERENCE_ERROR", "WARNING", source="binance", error_type=type(exc).__name__, throttle=True
        )
        raise _Offline("REFERENCE_UNAVAILABLE") from None


async def _consume(venue, streams, factory, emit):
    failures = 0
    missing = set()
    while True:
        start = time.monotonic()
        async with aclosing(_reference(factory) if venue == "binance" else factory()) as reader:
            while True:
                try:
                    kind, ts, payload = await anext(reader)
                except _Offline as exc:
                    reason, wait = str(exc), exc.minimum_wait
                    break
                except (
                    ValueError,
                    KeyError,
                    TypeError,
                    ArithmeticError,
                    IndexError,
                    RecursionError,
                ) as exc:
                    # No raw data, untrusted strings, endpoint credentials or wallet IDs in gap reasons.
                    reason = (
                        str(exc)
                        if isinstance(exc, ValueError) and re.fullmatch("[A-Z_]{1,64}", str(exc))
                        else "INVALID_FRAME"
                    )
                    wait = 0
                    break
                except StopAsyncIteration:
                    reason, wait = "END_OF_STREAM", 0
                    break
                if kind == "gap":
                    missing.add(payload["stream"])
                else:
                    stream = "oi" if streams == ("oi",) else kind
                    if stream in missing:
                        emit(venue, "gap", None, dict(stream=stream, active=False, reason="RESUMED"))
                        missing.remove(stream)
                emit(venue, kind, ts, payload)

        for stream in streams:
            if stream not in missing:
                emit(venue, "gap", None, dict(stream=stream, active=True, reason=reason))
                missing.add(stream)
        # A handshake alone cannot reset backoff while an endpoint keeps flapping.
        if time.monotonic() - start >= 60:
            failures = 0
        delay = min(60, 2 ** min(failures, 6) * random.uniform(0.9, 1.1))
        diagnostics.emit(
            "RECONNECT",
            "WARNING",
            source=venue,
            stream=".".join(streams),
            reason=reason,
            attempt=failures + 1,
            retry_ms=int(max(delay, wait) * 1000),
        )
        await asyncio.sleep(max(delay, wait))
        failures += 1


async def run(emit):
    """Run the BTC perpetual subscriptions until cancelled. No account is used."""
    async with asyncio.TaskGroup() as group:
        group.create_task(_consume("hl", ("book", "trade", "context"), lambda: _watch(hl.URL), emit))
        group.create_task(_consume("binance", ("book",), lambda: _watch(bn.DEPTH), emit))
        group.create_task(_consume("binance", ("trade", "context"), lambda: _watch(bn.MARKET), emit))
        group.create_task(_consume("binance", ("oi",), _interest, emit))
