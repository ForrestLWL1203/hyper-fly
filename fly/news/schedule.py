"""Small, time-causal economic calendar. No news store, worker or model dependency.

Each edition contains only changed releases plus its coverage check. The as-of
view is built from the editions actually received by that time. A network
failure can change the coverage report, never delete a previously known date.
"""

import asyncio
from contextlib import contextmanager
from datetime import datetime
import fcntl
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
import time
from urllib.parse import urlsplit
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

from .calendar import S, event_id, utc_ms
from .model import DAY, encode, link, number, require, string
from .sources import http
from .sources.fed import REVISED_FED_DAYS
from .sources.schedule import official_rows


_SEED = Path(__file__).with_name("schedule_seed.json")
_LIMIT = 4 * 1024 * 1024
_FIELDS = {"topic", "period", "timezone", "local_time", "url", "status"}
_INVALID = (OSError, TypeError, KeyError, ValueError, OverflowError, RecursionError)
_REFRESH_LOCKS = WeakValueDictionary()
_OPEN_FLAGS = os.O_NONBLOCK | os.O_NOFOLLOW


def _wall_ms():
    return time.time_ns() // 1_000_000


def _event(row, source):
    require(isinstance(row, dict) and row.keys() <= _FIELDS, "INVALID_CALENDAR_FIELDS")
    topic = string(row.get("topic"), "topic")
    require(topic in S, "UNSUPPORTED_TOPIC")
    period = string(row.get("period"), "period")
    key = event_id(topic, period)
    status = row.get("status", "SCHEDULED")
    require(status in ("SCHEDULED", "POSTPONED", "CANCELED"), "INVALID_STATUS")
    zone = row.get("timezone")
    require(zone in ("America/New_York", "UTC"), "INVALID_TIMEZONE")
    local = row.get("local_time")
    require(local is not None or status != "SCHEDULED", "MISSING_DATE")
    stamp = utc_ms(string(local, "local_time"), zone) if local is not None else None
    url = link(row.get("url"))
    if source != "manual":
        origin = _owner(row)
        host = "www.bls.gov" if origin == "bls" else "www.federalreserve.gov"
        require(source == origin and urlsplit(url).netloc == host, "INVALID_ORIGIN")
    return dict(
        event_id=key,
        topic=topic,
        period=period,
        timezone=zone,
        local_time=local,
        scheduled_ms=stamp if status == "SCHEDULED" else None,
        status=status,
        source=source,
        url=url,
    )


def _identity(info):
    require(stat.S_ISREG(info.st_mode), "NON_REGULAR_CALENDAR")
    require(info.st_size <= _LIMIT, "OVERSIZED_CALENDAR")
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)


def _load(path):
    try:
        identity = _identity(path.lstat())
    except FileNotFoundError:
        return ()
    return _validated(path, identity)


@lru_cache(maxsize=3)
def _validated(path, identity):
    # One validation per file generation, even if many decisions see it.
    # Nonblocking open and fstat also protect a path swapped after lstat.
    with os.fdopen(os.open(path, os.O_RDONLY | _OPEN_FLAGS), "rb") as fh:
        require(_identity(os.fstat(fh.fileno())) == identity, "CALENDAR_CHANGED")
        raw = fh.read(_LIMIT + 1)
        require(_identity(os.fstat(fh.fileno())) == identity, "CALENDAR_CHANGED")
    require(len(raw) <= _LIMIT, "OVERSIZED_CALENDAR")
    data = json.loads(raw)
    require(isinstance(data, dict) and data["version"] == 1, "INVALID_CALENDAR")
    editions = data["editions"]
    require(isinstance(editions, list), "INVALID_CALENDAR")
    last = 0
    for edition in editions:
        require(isinstance(edition, dict), "INVALID_EDITION")
        now = number(edition["known_ms"])
        require(now >= last, "CALENDAR_CLOCK_REVERSED")
        last = now
        require(type(edition["refresh"]) is bool, "INVALID_REFRESH")
        if edition["covered_until_ms"] is not None:
            require(number(edition["covered_until_ms"]) >= now, "INVALID_COVERAGE")
        if "annual_ms" in edition:
            require(number(edition["annual_ms"]) <= now and edition["covered_until_ms"], "INVALID_SEED")
        require(isinstance(edition["errors"], list), "INVALID_ERRORS")
        for error in edition["errors"]:
            require(re.fullmatch(r"[A-Z0-9_-]+", string(error, "error", 96)), "INVALID_ERROR")
        require(isinstance(edition["events"], list), "INVALID_EVENTS")
        for row in edition["events"]:
            require(isinstance(row, dict), "INVALID_EVENT")
            original = {k: row[k] for k in _FIELDS}
            require(row == _event(original, row["source"]), "INVALID_EVENT")
    return tuple(editions)


def _unresolved(latest, now, horizon):
    """An amendment can invalidate a bundled clock or introduce an extra meeting."""
    for event in latest.values():
        if event["status"] != "SCHEDULED":
            continue
        at = event["scheduled_ms"]
        if at is None:
            zone = ZoneInfo(event["timezone"])
            start, end = (datetime.fromtimestamp(t // 1000, zone).date() for t in (now, horizon))
            if start.isoformat() <= event["local_time"] <= end.isoformat():
                return True
        elif event["topic"] == "FOMC" and now <= at <= horizon:
            if "POWELL:" + event["period"] not in latest:
                return True
    return False


def _view(editions, now):
    latest = {}
    version = 0
    checked = refresh = covered = change = None
    annual_until = 0
    errors = []
    for edition in editions:
        at = edition["known_ms"]
        if at > now:
            change = at
            break
        if edition["refresh"]:
            refresh = at
        if "annual_ms" in edition:
            annual_until = edition["covered_until_ms"]
            # Retire only automatic meeting placeholders superseded by the
            # amendment. Never hide a clock, a manual edit or a later notice.
            for date in REVISED_FED_DAYS:
                key = "FOMC:" + date
                old = latest.get(key)
                if (old and old["source"] == "fed" and old["status"] == "SCHEDULED"
                        and old["local_time"] == date):
                    del latest[key]
        if edition["refresh"] or refresh is None:
            errors = edition["errors"]
        if not edition["errors"] or edition["events"]:
            checked = at
        if edition["covered_until_ms"] is not None:
            covered = edition["covered_until_ms"]
        if edition["events"]:
            version += 1
        for event in edition["events"]:
            key = event["event_id"]
            revision = latest.get(key, {}).get("revision", 0) + 1
            latest[key] = dict(event, known_ms=at, revision=revision)
    due = refresh + DAY if refresh is not None else None
    horizon = now + 30 * DAY
    stale = bool(errors) or (due is not None and now >= due)
    if annual_until:
        # A successful rolling update checks only 31 days. Keep the longer
        # verified fallback available if the next day's requests fail.
        covered = max(covered or 0, annual_until)
    missing = covered is None or covered < horizon or (stale and annual_until < horizon)
    if annual_until >= horizon:
        missing = _unresolved(latest, now, horizon)
    return dict(
        events=list(latest.values()),
        revision=version,
        checked_ms=checked,
        coverage_missing=missing,
        cached=not missing and annual_until >= horizon and (refresh is None or stale),
        covered_until_ms=covered,
        errors=list(errors),
        last_refresh_ms=refresh,
        next_due_ms=due,
        next_change_ms=change,
    )


def read_calendar(path, *, as_of_ms):
    """No I/O beyond the local file. next_change_ms is for replay scheduling only."""
    now = number(as_of_ms)
    try:
        return _view(_load(Path(path)), now)
    except _INVALID:
        return dict(_view([], now), errors=["CALENDAR_UNREADABLE"])


@contextmanager
def _lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    target = path.with_name(path.name + ".lock")
    with os.fdopen(os.open(target, os.O_CREAT | os.O_RDWR | _OPEN_FLAGS, 0o600), "r+b") as lock:
        require(stat.S_ISREG(os.fstat(lock.fileno()).st_mode), "INVALID_CALENDAR_LOCK")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _save(path, editions):
    raw = encode(dict(version=1, editions=editions)).encode()
    require(len(raw) <= _LIMIT, "OVERSIZED_CALENDAR")
    tmp = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(raw)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _weaker(prior, event):
    """A date-only fallback must not erase a verified clock for that day.

    A changed release date, on the other hand, invalidates the old clock.
    """
    if event["status"] != "SCHEDULED":
        return False
    if prior["status"] == "CANCELED":
        return True
    if event["scheduled_ms"] is not None:
        return False
    return prior["status"] == "POSTPONED" or (
        prior["scheduled_ms"] is not None and event["local_time"] == prior["local_time"][:10]
    )


def _commit(path, events, now, covered, *, refresh=False, errors=(), seed=False, annual_ms=None):
    now = number(now)
    if covered is not None:
        require(number(covered) >= now, "INVALID_COVERAGE")
    with _lock(path):
        editions = _load(path)
        previous = _view(editions, now)
        if seed and path.exists():
            return previous
        if annual_ms is not None:
            if previous["next_change_ms"] is not None or any(
                item.get("annual_ms", -1) >= annual_ms for item in editions
            ):
                return previous
        require(previous["next_change_ms"] is None, "CALENDAR_CLOCK_REVERSED")
        if refresh and (previous["next_due_ms"] or 0) > now:
            return previous
        by_id = {e["event_id"]: e for e in previous["events"]}
        changes = {}
        for event in events:
            key = event["event_id"]
            prior = by_id.get(key)
            if annual_ms is not None:
                if event["topic"] == "POWELL":
                    meeting = by_id.get("FOMC:" + event["period"])
                    if meeting and (
                        meeting["status"] != "SCHEDULED"
                        or meeting["local_time"][:10] != event["period"]
                    ):
                        continue
                # Fill gaps only. A particular date's explicit time, a manual
                # edit, a withdrawal or a change of day always wins.
                if prior and not (
                    prior["source"] == "fed"
                    and prior["status"] == "SCHEDULED"
                    and prior["local_time"] == event["local_time"][:10]
                ):
                    continue
            if prior:
                if all(prior[k] == event[k] for k in event):
                    continue
                if refresh and _weaker(prior, event):
                    continue
            require(key not in changes, "DUPLICATE_EVENT")
            changes[key] = event
        if changes or refresh or covered is not None:
            edition = dict(
                known_ms=now,
                covered_until_ms=covered,
                refresh=refresh,
                errors=list(errors),
                events=list(changes.values()),
            )
            if annual_ms is not None:
                edition["annual_ms"] = annual_ms
            editions = (*editions, edition)
            _save(path, editions)
        return _view(editions, now)


def import_calendar(path, rows, *, known_ms, covered_until_ms=None):
    """Atomically import a manually verified list. Omission never implies cancellation."""
    require(isinstance(rows, list) and rows, "EMPTY_CALENDAR_IMPORT")
    events = [_event(row, "manual") for row in rows]
    require(len({e["event_id"] for e in events}) == len(events), "DUPLICATE_EVENT")
    return _commit(Path(path), events, known_ms, covered_until_ms)


def bootstrap_calendar(path, *, as_of_ms):
    """Append an annual release once at installation, never backfill previous decisions."""
    path = Path(path)
    now = number(as_of_ms)
    try:
        seed = json.loads(_SEED.read_text(encoding="utf-8"))
        annual = seed.get("annual")
        if annual and annual["known_ms"] <= now < annual["covered_until_ms"]:
            events = [_event(row, _owner(row)) for row in annual["events"]]
            require(events and all(e["scheduled_ms"] is not None for e in events), "INVALID_SEED")
            return _commit(
                path, events, now, annual["covered_until_ms"], annual_ms=annual["known_ms"]
            )
        if not path.exists():
            if seed["known_ms"] <= now < seed["covered_until_ms"]:
                events = [_event(row, _owner(row)) for row in seed["events"]]
                _commit(
                    path,
                    events,
                    seed["known_ms"],
                    seed["covered_until_ms"],
                    errors=seed["errors"],
                    seed=True,
                )
        return read_calendar(path, as_of_ms=now)
    except _INVALID:
        return dict(read_calendar(path, as_of_ms=now), coverage_missing=True, errors=["SEED_FAILED"])


def _owner(row):
    return "bls" if row["topic"] in ("CPI", "NFP") else "fed"


async def refresh_calendar(path, *, fetch=None):
    """At most one committed official check per 24h, including on restart."""
    path = Path(path).absolute()
    key = (asyncio.get_running_loop(), path)
    async with _REFRESH_LOCKS.setdefault(key, asyncio.Lock()):
        return await _refresh(path, fetch or http.get)


async def _refresh(path, fetch):
    start = _wall_ms()
    current = await asyncio.to_thread(read_calendar, path, as_of_ms=start)
    if (current["next_due_ms"] or 0) > start:
        return current
    if current["next_change_ms"] is not None or "CALENDAR_UNREADABLE" in current["errors"]:
        return dict(current, coverage_missing=True, errors=["CALENDAR_NOT_WRITABLE"])
    try:
        watched = {(e["topic"], e["period"]) for e in current["events"]}
        rows, errors = await official_rows(start, fetch, watched)
        # Receipt, not request start, determines the first possible decision.
        now = _wall_ms()
        events = [_event(row, _owner(row)) for row in rows]
        return await asyncio.to_thread(
            _commit,
            path,
            events,
            now,
            None if errors else start + 31 * DAY,
            refresh=True,
            errors=errors,
        )
    except _INVALID:
        return dict(current, coverage_missing=True, errors=["CALENDAR_UPDATE_FAILED"])
