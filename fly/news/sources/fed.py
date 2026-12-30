"""Board of Governors monthly calendar and monetary policy releases."""

import re
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser

from .rss import EASTERN, MONTHS, items, local_time, plain_text

# The 2026-11-12 amendment (monetary20261112a) reserved October for strategy
# and moved December's decision to November. Explicit releases still count.
REVISED_FED_DAYS = {"2027-10-27", "2027-12-08"}


def parse_meetings(raw: bytes, year: int) -> list[dict]:
    """Date-only fallback from the year list. Never invent a conference or its time."""
    html = raw.decode("utf-8-sig")
    sections = re.split(r"\b(\d{4}) FOMC Meetings\b", html)
    by_year = dict(zip(sections[1::2], sections[2::2]))
    if str(year) not in by_year:
        raise ValueError("MISSING_FED_YEAR")
    cells = re.findall(
        r"<div\b[^>]*\bfomc-meeting__(month|date)\b[^>]*>(.*?)</div>", by_year[str(year)], re.S
    )
    rows = []
    month = None
    for field, cell in cells:
        text = plain_text(cell)
        if field == "month":
            # A Jan/Feb 31-1 meeting concludes on February 1.
            label = text.split("/")[-1]
            month = next((i for i, m in enumerate(MONTHS, 1) if label in (m, m[:3])), None)
            continue
        match = re.fullmatch(r"\d{1,2}\s*[-–]\s*(\d{1,2})\*?", text)
        if match and month:
            day = date(year, month, int(match[1])).isoformat()
            rows.append(
                dict(
                    topic="FOMC",
                    period=day,
                    local_time=day,
                    timezone=EASTERN,
                    url="https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
                )
            )
        month = None
    if not rows:
        raise ValueError("MISSING_FED_MEETINGS")
    return [row for row in rows if row["period"] not in REVISED_FED_DAYS]


class _Calendar(HTMLParser):
    """Read the non-JS row columns. Alerts and paragraphs can also mention meeting times."""

    def __init__(self):
        super().__init__()
        self.title = ""
        self.rows = []
        self._row = {}
        self._column = None
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        if tag == "div":
            classes = (dict(attrs).get("class") or "").split()
            if "row" in classes:
                self._row = {}
            for width in (2, 7, 3):
                if f"col-xs-{width}" in classes:
                    self._column = width
                    self._row[width] = []

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self._column:
            self._row[self._column].extend(data.split())

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag == "div" and self._column:
            if self._column == 3 and 7 in self._row:
                self.rows.append([" ".join(self._row.get(i, [])) for i in (2, 7, 3)])
            self._column = None


def parse_calendar(raw: bytes, year: int, month: int) -> list[dict]:
    date(year, month, 1)
    parser = _Calendar()
    parser.feed(raw.decode("utf-8-sig"))
    parser.close()
    name = MONTHS[month - 1]
    if f"Calendar: {name} {year}" not in parser.title or not parser.rows:
        raise ValueError("INVALID_FED_MONTH")
    rows = []
    for clock, label, days in parser.rows:
        match = re.match(r"FOMC (Meeting|Statement|Press Conference|Minutes)\b", label)
        if not match:
            continue
        topic = {"Press Conference": "POWELL", "Minutes": "MINUTES"}.get(match[1], "FOMC")
        # The meeting description may mention a two-day range. Only the release column counts.
        day = date(year, month, int(days))
        if match[1] == "Meeting" and day.isoformat() in REVISED_FED_DAYS:
            continue
        rows.append(
            dict(
                topic=topic,
                period=day.isoformat(),
                local_time=local_time(day, clock),
                timezone=EASTERN,
                url=f"https://www.federalreserve.gov/newsevents/{year}-{name.lower()}.htm",
            )
        )
    return sorted(rows, key=lambda r: r["local_time"])


_RATE = r"(?:\d{1,2}[- ])?[1-3]/[24]|\d{1,2}(?:\.\d{1,3})?"
_RANGE = re.compile(
    r"\btarget range for the federal funds rate"
    r"(?: by (?:\d+/\d+|\d+(?:\.\d+)?) (?:percentage|basis) points?)?"
    rf" (?:at|to|of) ({_RATE}) to ({_RATE}) percent\b",
    re.I,
)


def _rate(number: str) -> Decimal:
    if "/" not in number:
        return Decimal(number)
    whole, _, fraction = number.replace(" ", "-").rpartition("-")
    numerator, denominator = fraction.split("/")
    return Decimal(whole or 0) + Decimal(numerator) / Decimal(denominator)


def _values(text: str) -> dict:
    ranges = {(_rate(a), _rate(b)) for a, b in _RANGE.findall(text)}
    if len(ranges) == 1:
        low, high = ranges.pop()
        if low < high:
            return dict(rate_lower=str(low), rate_upper=str(high))
    return dict(rate_lower=None, rate_upper=None)


def parse_statement(raw: bytes) -> dict:
    return _values(plain_text(raw.decode("utf-8-sig")))


def parse_rss(raw: bytes) -> list[dict]:
    rows = []
    for release, day, description in items(raw, "www.federalreserve.gov"):
        title = release["title"]
        if title == "Federal Reserve issues FOMC statement":
            release.update(topic="FOMC", values=_values(description))
        elif title.startswith("Minutes of the Federal Open Market Committee,"):
            release.update(topic="MINUTES", values={})
        else:
            # Projections, discount rate votes and implementation notes are separate publications.
            continue
        release["period"] = day.isoformat()
        rows.append(release)
    return rows
