"""Explicit, read-only collection. One clock and a single serialized writer."""

import asyncio
import time

from fly import diagnostics
from . import history
from .journal import Archive
from .sources import live


def wall_ms():
    return time.time_ns() // 1_000_000


async def _contract_updates(receive):
    """One public request per feed, independently of packets or model calls."""
    from .sources.contracts import fetch_tiers

    while True:
        try:
            tiers = await fetch_tiers("BTC")
            receive(tiers, wall_ms())
        except Exception as exc:
            # Keep the last validated schedule (BTC preset on first startup).
            diagnostics.failure("HL_CONTRACT_REFRESH_FAILED", exc)
            await asyncio.sleep(max(300, getattr(exc, "retry_after", 0)))
        else:
            await asyncio.sleep(6 * 3600)


async def collect(archive, *, duration=None, watch=None, with_history=True):
    from .sources.funding import Funding

    funding = Funding()
    stop = asyncio.Event()
    recording = isinstance(archive, Archive)

    def emit(venue, kind, exchange_ms, payload):
        if stop.is_set():
            return
        t = wall_ms()
        reason, _ = archive.add(
            dict(venue=venue, kind=kind, recv_ms=t, exchange_ms=exchange_ms, payload=payload)
        )
        if kind == "gap":
            diagnostics.emit(
                "FEED_GAP" if payload["active"] else "FEED_RECOVERED",
                "WARNING" if payload["active"] else "INFO",
                time_ms=t,
                source=venue,
                stream=payload["stream"],
                reason=payload.get("reason"),
            )
        elif reason and reason != "duplicate":
            diagnostics.emit(
                "FEED_REJECTED",
                "WARNING",
                time_ms=t,
                source=venue,
                stream=kind,
                reason=reason.upper(),
                throttle=True,
            )
        if not reason:
            funding.observe(venue, kind, t, payload)
        if recording and not archive.pending and archive.full():
            stop.set()

    async def pulse():
        last = wall_ms()
        while True:
            await asyncio.sleep(0.2)
            if wall_ms() - last >= 1000:
                last = wall_ms()
                emit("system", "clock", None, {})
            if recording:
                archive.flush()
                if archive.full():
                    stop.set()
                    return

    if watch is not None:
        emit("system", "watch", None, watch)
    emit("system", "clock", None, {})
    try:
        async with asyncio.TaskGroup() as tasks:
            jobs = [
                tasks.create_task(c())
                for c in (pulse, lambda: live.run(emit), lambda: funding.run(emit))
            ]
            if with_history:
                jobs.append(tasks.create_task(history.maintain(emit)))
            if receive := getattr(archive, "set_contract_tiers", None):
                jobs.append(tasks.create_task(_contract_updates(receive)))
            try:
                await asyncio.wait_for(stop.wait(), timeout=duration)
            except TimeoutError:
                pass
            finally:
                for job in jobs:
                    job.cancel()
    finally:
        if stop.is_set():
            diagnostics.emit("ARCHIVE_FULL", "WARNING")
        if funding.pending():
            diagnostics.emit("SETTLEMENT_PENDING_AT_CLOSE", "WARNING")
            archive.add(
                dict(
                    venue="hl",
                    kind="gap",
                    recv_ms=wall_ms(),
                    payload={
                        "stream": "settlement",
                        "active": True,
                        "reason": "SETTLEMENT_PENDING_AT_CLOSE",
                    },
                )
            )
        archive.flush()
    return {**archive.report(), "stopped": "size_limit" if stop.is_set() else "duration"}
