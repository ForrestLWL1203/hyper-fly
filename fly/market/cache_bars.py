"""Compact OHLCV cache. All transactions belong to the caller."""

from decimal import localcontext

from fly.model import check, integer
from fly.precision import CONTEXT
from .candles import DAY, SEED_MS
from .model import VENUES

BARS_SQL = """
CREATE TABLE IF NOT EXISTS bars (
    venue TEXT NOT NULL CHECK(venue IN ('hl','binance')),
    interval TEXT NOT NULL CHECK(interval IN ('1m','1h')),
    open_ms INTEGER NOT NULL CHECK(open_ms >= 0),
    o TEXT NOT NULL, h TEXT NOT NULL, l TEXT NOT NULL, c TEXT NOT NULL, v TEXT NOT NULL,
    PRIMARY KEY(venue,interval,open_ms)
) WITHOUT ROWID;
"""

_UPSERT = """
INSERT INTO bars(venue,interval,open_ms,o,h,l,c,v) VALUES (?,?,?,?,?,?,?,?)
ON CONFLICT(venue,interval,open_ms)
DO UPDATE SET o=excluded.o,h=excluded.h,l=excluded.l,c=excluded.c,v=excluded.v
WHERE (o,h,l,c,v) != (excluded.o,excluded.h,excluded.l,excluded.c,excluded.v)
"""


def _cutoffs(now_ms, minute_days, hour_days):
    now = integer(now_ms)
    return {
        "1m": max(0, now - integer(minute_days) * DAY),
        "1h": max(0, now - integer(hour_days) * DAY),
    }


def save_bars(db, market, *, since_ms=None, now_ms, minute_days=7, hour_days=30):
    """Sync closed bars and report changed rows. Use since_ms=None for REST repairs."""
    cutoffs = _cutoffs(now_ms, minute_days, hour_days)
    if since_ms is not None:
        check(integer(since_ms) <= now_ms, "INVALID_SYNC_WINDOW")
    changed = 0
    with localcontext(CONTEXT):
        for interval, start in cutoffs.items():
            if since_ms is not None:
                # Include one previously closed bucket for late trade delivery.
                step = SEED_MS[interval]
                start = max(start, (since_ms // step - 1) * step)
            if start >= now_ms:
                continue
            for venue in VENUES:
                candles = market.venues[venue].candles
                rows = candles.closed_rows(interval, start, now_ms)
                changed += db.executemany(_UPSERT, ((venue, interval, *row) for row in rows)).rowcount
    return changed


def prune_bars(db, now_ms, minute_days=7, hour_days=30):
    """Use the primary key's venue/interval prefix to avoid scanning retained rows."""
    removed = 0
    for interval, cut in _cutoffs(now_ms, minute_days, hour_days).items():
        if cut:
            removed += db.executemany(
                "DELETE FROM bars WHERE venue=? AND interval=? AND open_ms<?",
                ((venue, interval, cut) for venue in VENUES),
            ).rowcount
    return removed


def read_bars(db, venue, interval, limit):
    """Return the most recent complete rows in chronological seed order."""
    check(venue in VENUES and interval in tuple(SEED_MS), "INVALID_BAR_SERIES")
    rows = db.execute(
        "SELECT open_ms,o,h,l,c,v FROM bars WHERE venue=? AND interval=? ORDER BY open_ms DESC LIMIT ?",
        (venue, interval, integer(limit)),
    ).fetchall()
    return [list(row) for row in reversed(rows)]
