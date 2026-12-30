"""Small replaceable operator view. Never used as an input to recovery or trading."""

import asyncio
from contextlib import closing
from pathlib import Path
from shutil import disk_usage
import sqlite3

from fly import diagnostics
from fly.decision.session import _write
from . import performance, totals


def snapshot(session, now, *, stopped=None):
    controls = getattr(session, "settings", None)
    review = controls.reviewer if controls else None
    state = session.state
    plan = state.plan if state else None
    hl = session.market.venues["hl"]
    bn = session.market.venues["binance"]
    active = not (session.stopping or stopped)
    settings = getattr(session.worker, "review_settings", None)
    alert = getattr(session, "call_alert", None) or getattr(session, "balance_alert", None)
    if getattr(session, "protection_only", False):
        alert = dict(code="AUTH_ERROR" if session.auth_failure_ms else "MODEL_VERIFICATION_REQUIRED")
    return dict(
        **({"model_alert": alert} if alert and active else {}),
        session=session.recorder.session,
        updated_ms=now,
        running=active,
        stopped=stopped,
        restarts=session.restarts,
        stalls=session.stalls,
        revision=session.revision,
        provider=session.model,
        thinking=session.binding.get("thinking"),
        review_thinking=settings[0].review_mode if settings else None,
        thinking_adjustable=len(settings[0].modes) > 1 if settings else None,
        settings=controls.snapshot() if controls else None,
        maintenance=dict(controls.maintenance_status) if controls else None,
        totals=totals.summary(getattr(session, "totals", None)),
        performance=performance.summary(getattr(session, "performance", None)),
        review_end_ms=session.review.get("end_ms"),
        review_pending=bool(session.pending_review and now < session.pending_review["expires_ms"]),
        review_awaiting_vote=bool(review and review.waiting and session.recorder.review_gate),
        review_schedule=review.schedule_status(session, now) if review else None,
        model=session.binding.get("model_name"),
        currency=session.binding.get("currency"),
        switching=session.switching,
        worker_busy=session.worker.busy,
        in_flight=session.pending.command["command_id"] if session.pending else None,
        paused_until_ms=session.paused_until if session.paused_until > now else None,
        market_cursor=session.feed.cursor,
        ledger_ms=state.now if state else None,
        hl_book=hl.status("book", now)["status"],
        hl_mark=hl.status("mark", now)["status"],
        binance_book=bn.status("book", now)["status"],
        news_behind=False,
        calendar=session.calendar.status(),
        liquidation_cooldown=dict(
            blocked=session.cooldown.blocked,
            reason=session.cooldown.reason,
            triggered_ms=session.cooldown.triggered_ms,
            settled_ms=session.cooldown.settled_ms,
            baseline_source=session.cooldown.source,
            stable_windows=session.cooldown.passed,
        ),
        qty_btc=str(state.account.qty) if state else None,
        stop_usd=str(plan.stop) if plan and plan.stop is not None else None,
        orders=len(state.live()) if state else 0,
    )


def storage_sources(session):
    """Never add paths to the operator view. Shared files have their own totals."""
    return dict(
        news_path=getattr(session.recorder.news, "path", None),
        costs_path=getattr(session, "costs_path", None),
    )


def _size(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _database(path):
    path = Path(path)
    return tuple(_size(path.with_name(path.name + suffix)) for suffix in ("", "-wal", "-shm"))


def _mb(size):
    return round(size / 1_000_000, 3)


def _reusable(path):
    """Only free whole pages, in the database snapshot. Never count them as OS space."""
    try:
        if not path.is_file() or path.is_symlink():
            return None
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
            db.execute("BEGIN")
            pages = db.execute("PRAGMA freelist_count").fetchone()[0]
            size = db.execute("PRAGMA page_size").fetchone()[0]
            return _mb(pages * size)
    except (OSError, sqlite3.Error):
        return None


def _shared_mb(path):
    if path is not None:
        try:
            return _mb(sum(_database(path)))
        except OSError:
            # An unavailable shared mount must not hide local ledger size.
            return None
    return None


def publish(out, row, *, news_path=None, costs_path=None):
    try:
        free = disk_usage(out).free
        paper, wal, shm = _database(out / "paper.sqlite")
        review, review_wal, review_shm = _database(out / "review/history.sqlite")
        ledger = paper + wal + shm + review + review_wal + review_shm
        storage = dict(
            free_mb=free // 1_000_000,
            paper_mb=_mb(paper),
            paper_wal_mb=_mb(wal),
            paper_shm_mb=_mb(shm),
            paper_reusable_mb=_reusable(out / "paper.sqlite"),
            review_mb=_mb(review + review_wal),  # legacy field includes the WAL
            review_db_mb=_mb(review),
            review_wal_mb=_mb(review_wal),
            review_shm_mb=_mb(review_shm),
            review_reusable_mb=_reusable(out / "review/history.sqlite"),
            session_db_mb=_mb(ledger),
            news_db_total_mb=_shared_mb(news_path),
            costs_db_total_mb=_shared_mb(costs_path),
        )
        if free < ledger:
            diagnostics.emit(
                "LOW_DISK_SPACE",
                "WARNING",
                throttle=True,
                free_mb=storage["free_mb"],
                paper_mb=(paper + wal) // 1_000_000,
            )
        _write(out / "status.json", dict(row, **storage))
    except OSError as exc:
        # A failed operator view must not abort independent protection.
        diagnostics.emit("STATUS_WRITE_FAILED", "WARNING", errno=exc.errno, throttle=True)


async def monitor(out, session, clock):
    while True:
        await asyncio.to_thread(publish, out, snapshot(session, clock()), **storage_sources(session))
        await asyncio.sleep(5)
