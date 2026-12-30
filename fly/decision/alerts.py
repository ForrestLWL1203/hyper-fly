"""Replay the offline news archive on its availability clock, independently of quotes."""

import json

from fly.model import check, integer
from fly.news import calendar
from fly.news.events import WINDOW
from fly.news.model import DAY


def _arrivals(store, start):
    # Read only timer metadata ahead of the replay. Recreate APPROACHING from
    # the schedule itself, even when the archive has no collector clock ticks.
    for row in store.db.execute(
        """SELECT available, disposition, event_id FROM receipts
           WHERE available>=? AND version IS NOT NULL
             AND (event_id NOT LIKE 'story:%' OR disposition='URGENT')
           ORDER BY available,seq""",
        (start,),
    ):
        if row["disposition"] == "URGENT" or row["event_id"].partition(":")[0] in calendar.S:
            yield row["available"]


def _updates(store, start, now):
    # At the same boundary a correction, cancellation or official confirmation
    # supersedes the older version, just as in fly.news.snapshot.
    latest = {}
    for row in store.db.execute(
        """SELECT r.event_id,r.fact,v.reason FROM receipts r
           LEFT JOIN reviews v ON v.seq=r.seq AND v.event_id=r.event_id AND v.version=r.version
           WHERE r.available BETWEEN ? AND ? AND r.version IS NOT NULL
           ORDER BY r.available,r.seq""",
        (start, now),
    ):
        latest[row["event_id"]] = row
    for row in latest.values():
        yield json.loads(row["fact"]), row["reason"]


def _reason(fact, review, now):
    if not review or fact["disposition"] != "URGENT":
        return None
    age = now - fact["available_ms"]
    if fact.get("result"):
        if fact["priority"] == "S" and age <= DAY and calendar.state(fact, now) != "PENDING_VALUES":
            return "CALENDAR_RELEASE"
    elif fact.get("claim") and fact["source"] != "manual" and age <= WINDOW:
        if review != "CLAIM" or fact["claim"]["status"] in ("DENIED", "RETRACTED"):
            return "NEWS_CORRECTION"
        return "NEWS_URGENT"
    return None


def _notice(fact, reason, now):
    calendar_event = reason.startswith("CALENDAR_")
    return dict(
        reason=reason,
        at_ms=now,
        event_id=fact["event_id"],
        version=fact["version"],
        topic=fact["topic"] if calendar_event else fact["claim"]["topic"],
        change="APPROACHING" if reason == "CALENDAR_APPROACHING" else fact["reason"],
        news_cursor=fact["cursor"],
        recv_ms=fact["received_ms"],
        available_ms=fact["available_ms"],
    )


class Alerts:
    """Consume one immutable replay, not a live tail or a decision acknowledgement.

    next_due_ms is an internal check time. A new schedule can silently move or
    disarm a timer. Only poll() produces observations for the wake scheduler.
    """

    def __init__(self, news_store_or_none, *, start_ms: int, lead_ms: int = 300_000):
        self._store = news_store_or_none
        self._now = integer(start_ms)
        self._lead = integer(lead_ms)
        self._pending = {}
        self._sent = set()
        self._times = iter(())
        if self._store is not None:
            if start_ms:
                # Earlier reports are context only. Keep still-future calendar slots.
                _, end = self._store.cut(start_ms - 1)
                for fact in self._store.facts(end, agenda=True):
                    self._arm(fact)
            self._times = _arrivals(self._store, start_ms)
        self._arrival = next(self._times, None)
        self._schedule_check()

    def _arm(self, fact):
        key = fact["event_id"]
        self._pending.pop(key, None)
        if (
            self._lead
            and fact.get("priority") == "S"
            and calendar.state(fact, self._now) == "COUNTDOWN"
        ):
            when = fact["schedule"]["scheduled_ms"]
            if (key, when) not in self._sent:
                self._pending[key] = (max(self._now, when - self._lead), when, fact)

    def _schedule_check(self):
        self._due = min((due for due, _, _ in self._pending.values()), default=self._arrival)
        if self._arrival is not None:
            self._due = min(self._due, self._arrival)

    @property
    def next_due_ms(self) -> int | None:
        return self._due

    def poll(self, now: int) -> list[dict]:
        check(integer(now) >= self._now, "NEWS_CLOCK_REVERSED")
        self._now = now
        if self._due is None or now < self._due:
            return []

        events = []
        if self._arrival is not None and self._arrival <= now:
            for fact, review in _updates(self._store, self._arrival, now):
                self._arm(fact)
                if reason := _reason(fact, review, now):
                    events.append(_notice(fact, reason, now))
            while self._arrival is not None and self._arrival <= now:
                self._arrival = next(self._times, None)

        for key, (due, when, fact) in list(self._pending.items()):
            if due > now:
                continue
            del self._pending[key]
            if now < when:
                self._sent.add((key, when))
                event = _notice(fact, "CALENDAR_APPROACHING", now)
                events.append(dict(event, scheduled_ms=when))
        self._schedule_check()
        return events
