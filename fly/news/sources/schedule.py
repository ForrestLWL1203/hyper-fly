"""Calendar-only public requests. Every URL is constructed locally."""

import asyncio
from datetime import date, datetime, timedelta
import re
from zoneinfo import ZoneInfo

from ..model import DAY
from . import bls, fed
from .rss import EASTERN, MONTHS, local_time, plain_text

_BLS = "https://www.bls.gov/schedule/news_release/"
_FED = "https://www.federalreserve.gov/"
_LABOR = {
    "CPI": ("Consumer Price Index", _BLS + "cpi.htm"),
    "NFP": ("Employment Situation", _BLS + "empsit.htm"),
}
_MONTHS = {label: i for i, m in enumerate(MONTHS, 1) for label in (m, m[:3])}
_MONTHS["Sept"] = 9
_BAD_PAGE = (TypeError, KeyError, IndexError, ValueError, OverflowError)


def parse_bls_table(raw, topic):
    """BLS reference months are explicit and need not precede the release by one month."""
    name, url = _LABOR[topic]
    page = raw.decode("utf-8-sig")
    if "Schedule of Releases for the " + name not in plain_text(page):
        raise ValueError("WRONG_BLS_TOPIC")
    rows = []
    for table in re.findall(r"<table\b[^>]*>(.*?)</table>", page, re.I | re.S):
        if "Reference Month Release Date Release Time" not in plain_text(table):
            continue
        for line in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table, re.I | re.S):
            cells = [
                plain_text(cell)
                for cell in re.findall(r"<t[hd]\b[^>]*>(.*?)</t[hd]>", line, re.I | re.S)
            ]
            if not cells or cells[0] == "Reference Month":
                continue
            if len(cells) != 3:
                raise ValueError("INVALID_BLS_COLUMNS")
            label, release, clock = cells
            ref = re.fullmatch(r"([A-Za-z]+)\.? (\d{4})", label)
            if not ref:
                raise ValueError("INVALID_BLS_PERIOD")
            row = dict(topic=topic, period=f"{ref[2]}-{_MONTHS[ref[1]]:02d}", timezone=EASTERN, url=url)
            status = next(
                (
                    s.upper()
                    for s in (release, clock)
                    if s.upper() in ("CANCELED", "CANCELLED", "POSTPONED")
                ),
                None,
            )
            if status:
                row["status"] = "CANCELED" if status == "CANCELLED" else status
            else:
                stamp = re.fullmatch(r"([A-Za-z]+)\.? (\d{1,2}), (\d{4})", release)
                if not stamp:
                    raise ValueError("INVALID_BLS_DATE")
                day = date(int(stamp[3]), _MONTHS[stamp[1]], int(stamp[2]))
                row["local_time"] = local_time(day, clock)
            rows.append(row)
    if not rows:
        raise ValueError("EMPTY_BLS_TABLE")
    return rows


async def _request(fetch, url):
    # The shared public curl adapter disables redirects, bounds bytes and
    # process lifetime, and strips model credentials from its environment.
    try:
        response = await asyncio.wait_for(asyncio.to_thread(fetch, url), timeout=6)
        if response.status == 200:
            return response.body, None
        return None, f"HTTP_{int(response.status)}"
    except (OSError, ValueError, TypeError, AttributeError):
        return None, "UNAVAILABLE"


def _labor(pages, start, end, errors, watched):
    # Prefer explicit statistical periods. The agency's single ICS feed is
    # also useful for releases marked postponed/canceled.
    extra, _ = pages["ICS"]
    try:
        subscriptions = bls.parse_ics(extra, mark_implicit=True) if extra else []
    except _BAD_PAGE:
        subscriptions = []
    for topic in _LABOR:
        raw, error = pages[topic]
        try:
            rows = parse_bls_table(raw, topic) if raw else []
        except _BAD_PAGE:
            rows = []
        subscriber_rows = [r for r in subscriptions if r["topic"] == topic]
        if not rows:
            rows = subscriber_rows
        else:
            # An explicit withdrawal is stronger than a still-listed time.
            withdrawn = {
                r["period"]: r for r in subscriber_rows if r.get("status") in ("CANCELED", "POSTPONED")
            }
            for index, row in enumerate(rows):
                withdrawal = withdrawn.pop(row["period"], None)
                if withdrawal and not row.get("status"):
                    rows[index] = withdrawal
            rows.extend(withdrawn.values())
            # The subscription can include a new year's releases before the
            # table rolls over. A date alone can't identify a delayed report.
            known = {r["period"] for r in rows}
            rows.extend(
                r for r in subscriber_rows if r["period"] not in known and not r.get("implicit_period")
            )
        if not rows:
            errors.append(topic + "_" + (error or "INVALID"))
            continue
        if len({r["period"] for r in rows}) != len(rows):
            errors.append(topic + "_AMBIGUOUS")
            continue
        # Reject old pages that cannot establish future coverage.
        if max((r.get("local_time") or "")[:7] for r in rows) < end[:7]:
            errors.append(topic + "_STALE")
        for row in rows:
            day = (row.get("local_time") or "")[:10]
            # A *known* release can be postponed past the rolling lookahead.
            # Failing to absorb that change would leave the old alarm armed.
            revised = (topic, row["period"]) in watched
            if (start <= day and (day <= end or revised)) or row.get("status") in (
                "CANCELED",
                "POSTPONED",
            ):
                if len(row.get("local_time") or "") == 10 and not row.get("status"):
                    errors.append(topic + "_TIME_UNKNOWN")
                yield {k: v for k, v in row.items() if k not in ("sequence", "uid", "implicit_period")}


def _board(pages, start, end, months, errors):
    raw, error = pages["meetings"]
    selected = {}
    for year in sorted({m.year for m in months}):
        try:
            if not raw:
                raise ValueError("MISSING_YEAR")
            for row in fed.parse_meetings(raw, year):
                if start <= row["period"] <= end:
                    selected["FOMC", row["period"]] = row
        except _BAD_PAGE:
            errors.append(f"FED_{year}_" + (error or "INVALID"))
    for month in months:
        key = month.isoformat()[:7]
        raw, error = pages[key]
        try:
            if not raw:
                raise ValueError("MISSING_MONTH")
            entries = fed.parse_calendar(raw, month.year, month.month)
        except _BAD_PAGE:
            errors.append("FED_" + key + "_" + (error or "INVALID"))
            continue
        for row in entries:
            topic, period = row["topic"], row["period"]
            if topic in ("POWELL", "FOMC") and start <= period <= end:
                selected[topic, period] = row
    for (topic, day), row in selected.items():
        if len(row["local_time"]) == 10:
            errors.append(topic + "_TIME_UNKNOWN")
        if topic == "FOMC" and ("POWELL", day) not in selected:
            # A meeting alone supplies neither an appearance nor a clock.
            errors.append("PRESS_CONFERENCE_UNCONFIRMED")
        yield row


def _parse(pages, start, end, months, watched):
    errors = []
    lo, hi = start.isoformat(), end.isoformat()
    rows = list(_labor(pages, lo, hi, errors, watched))
    rows.extend(_board(pages, lo, hi, months, errors))
    return rows, sorted(set(errors))


async def official_rows(now_ms, fetch, watched=()):
    """At most three monthly Fed pages intersect the rolling preparation window."""
    eastern = ZoneInfo(EASTERN)
    today = datetime.fromtimestamp(now_ms // 1000, eastern).date()
    end = datetime.fromtimestamp((now_ms + 31 * DAY) // 1000, eastern).date()
    start = today - timedelta(days=1)
    months = [start.replace(day=1)]
    while months[-1] < end.replace(day=1):
        months.append((months[-1] + timedelta(days=32)).replace(day=1))
    targets = {k: url for k, (_, url) in _LABOR.items()}
    targets["ICS"] = _BLS + "bls.ics"
    targets["meetings"] = _FED + "monetarypolicy/fomccalendars.htm"
    for month in months:
        label = MONTHS[month.month - 1].lower()
        targets[month.isoformat()[:7]] = f"{_FED}newsevents/{month.year}-{label}.htm"
    responses = await asyncio.gather(*(_request(fetch, url) for url in targets.values()))
    pages = dict(zip(targets, responses))
    return await asyncio.to_thread(_parse, pages, start, end, months, watched)
