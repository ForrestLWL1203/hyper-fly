"""Bounded reads of the append-only news ledger on the live actor's clock."""

import json
import sqlite3

from fly import diagnostics
from fly.market.model import digest
from fly.model import check, integer
from fly.news.snapshot import snapshot
from .alerts import Alerts, _notice, _reason


_POLL_MS = 250
_BATCH = 256
# Bound the primary-key range, including heartbeats. Versions are consecutive
# per event, so a single exact index lookup suffices even across batch cuts.
_UPDATES = """
SELECT r.fact, v.reason FROM receipts AS r
LEFT JOIN reviews AS v ON v.seq=r.seq AND v.event_id=r.event_id AND v.version=r.version
WHERE r.seq>:after AND r.seq<=:through AND r.version IS NOT NULL
  AND (r.event_id<'story:' OR r.disposition='URGENT')
  AND NOT EXISTS (
    SELECT 1 FROM receipts AS newer
    WHERE newer.event_id=r.event_id AND newer.version=r.version+1 AND newer.seq<=:visible
  )
ORDER BY r.seq
"""


class LiveAlerts(Alerts):
    """Keep the existing calendar timers but replace the immutable replay iterator.

    Only an urgent notice or a due calendar timer wakes the decision scheduler.
    The caller owns the read transaction shared with prompt generation. No
    SQLite result iterator or lock survives polling.
    """

    def __init__(self, news_store_or_none, *, start_ms: int, lead_ms: int = 300_000, saved=None):
        super().__init__(None, start_ms=start_ms, lead_ms=lead_ms)
        self._store = news_store_or_none
        self._cursor = 0
        self._anchor = None
        self._next_read = None
        self.behind = False
        check(saved is None or self._store is not None, "NEWS_REQUIRED_ON_RESUME")
        if self._store is not None:
            if saved is not None:
                self._cursor = integer(saved["cursor"])
                self._sent.update((key, at) for key, at in saved["sent"] if at > start_ms)
            elif start_ms:
                # Old stories stay in the context. A future release may have
                # been scheduled months before the process started.
                _, self._cursor = self._store.cut(start_ms - 1)
            self._anchor = self._identity(self._cursor)
            check(saved is None or self._anchor == saved["anchor"], "NEWS_HISTORY_CHANGED")
            if self._cursor:
                for fact in self._store.facts(self._cursor, agenda=True):
                    self._arm(fact)
            self._schedule_check()
            self._next_read = start_ms

    def _identity(self, cursor):
        if not cursor:
            return None
        rows = self._store.db.execute(
            "SELECT seq,receipt_id,available,fingerprint FROM receipts WHERE seq IN (1,?) ORDER BY seq",
            (cursor,),
        ).fetchall()
        check(rows and rows[-1][0] == cursor, "NEWS_CURSOR_LOST")
        return digest([list(row) for row in rows])

    def checkpoint(self):
        if self._store is not None:
            return dict(
                cursor=self._cursor,
                anchor=self._anchor,
                sent=sorted([k, t] for k, t in self._sent if t > self._now),
            )

    @property
    def next_due_ms(self) -> int | None:
        if self._due is None or self.behind:
            return self._next_read
        return min(self._due, self._next_read)

    def poll(self, now: int, *, force: bool = False) -> list[dict]:
        """Force an indexed freshness check just before admitting a model reply."""
        check(integer(now) >= self._now, "NEWS_CLOCK_REVERSED")
        self._now = now
        if self._store is None or (not force and now < self.next_due_ms):
            return []
        try:
            return self._read(now)
        except sqlite3.OperationalError as exc:
            self._defer_busy(exc, now)
            return []

    def _defer_busy(self, exc, now):
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF not in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        ):
            raise exc
        self.behind = True
        self._next_read = now + _POLL_MS
        diagnostics.emit("NEWS_BUSY", "WARNING", time_ms=now, throttle=True)

    def for_decision(self, request, after):
        """Freeze news under the same WAL snapshot before mutating decision state.

        An order or market wake can fall between two scheduled polls. Include
        any intervening news in that wake instead of scheduling it twice.
        """
        if self._store is None:
            return None
        now = request["at_ms"]
        notices = self.poll(now, force=True)
        if notices:
            request["urgent"] = True
            request["observations"].extend(notices)
            request["reasons"] = list(dict.fromkeys(x["reason"] for x in request["observations"]))
        if self.behind:
            return None
        try:
            return snapshot(self._store, now, after, through=self._cursor, current=True)
        except sqlite3.OperationalError as exc:
            self._defer_busy(exc, now)
            return None

    def _read(self, now):
        # The next transaction can append a receipt that's already eligible,
        # even at the exact timestamp just processed. Resume by seq, not time.
        store = self._store
        last, available = store.last()
        visible = last if available <= now else store.cut(now, through=last)[1]
        check(visible >= self._cursor, "NEWS_CURSOR_LOST")
        through = min(visible, self._cursor + _BATCH)
        next_read = now + _POLL_MS
        if through < visible:
            next_read = now + 1
        elif visible < last:
            future = store.db.execute(
                "SELECT available FROM receipts WHERE seq>? ORDER BY seq LIMIT 1", (visible,)
            ).fetchone()
            next_read = min(next_read, future["available"])

        events = []
        if through > self._cursor:
            anchor = self._identity(through)
            rows = store.db.execute(
                _UPDATES, dict(after=self._cursor, through=through, visible=visible)
            ).fetchall()
            self._anchor = anchor
            for row in rows:
                fact = json.loads(row["fact"])
                self._arm(fact)
                if reason := _reason(fact, row["reason"], now):
                    events.append(_notice(fact, reason, now))
            if rows:
                self._schedule_check()
        self._cursor = through
        self._next_read = next_read
        self.behind = through < visible
        if not self.behind:
            # Disarm moved/canceled calendar slots before testing deadlines.
            events.extend(super().poll(now))
        return events
