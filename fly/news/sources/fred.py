"""Fallback release dates from the St. Louis Fed. No actual values are inferred."""

import re
from calendar import monthrange
from datetime import date
from html.parser import HTMLParser

from .rss import MONTHS, local_time, previous_month

_RELEASES = {"CPI": ("10", "Consumer Price Index"), "NFP": ("50", "Employment Situation")}


class _Calendar(HTMLParser):
    def __init__(self):
        super().__init__()
        self.bounds = {}
        self.description = ""
        self.rows = []
        self.empty = False
        self._row = []
        self._cell = None
        self._link = None

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "input" and fields.get("id") in ("rc-vs", "rc-ve"):
            self.bounds[fields["id"]] = fields.get("value")
        if tag == "meta" and fields.get("name") == "description":
            self.description = fields.get("content") or ""
        if tag == "tr":
            self._row = []
            self._link = None
        if tag == "td":
            self._cell = []
        if tag == "a" and self._cell is not None:
            self._link = fields.get("href")

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.extend(data.split())
        if "No release dates are available for the selected options." in data:
            self.empty = True

    def handle_endtag(self, tag):
        if tag == "td" and self._cell is not None:
            self._row.append(" ".join(self._cell))
            self._cell = None
        if tag == "tr" and self._row:
            self.rows.append((self._row, self._link))


def parse_calendar(raw: bytes, topic: str, year: int, month: int) -> list[dict]:
    if topic not in _RELEASES:
        raise ValueError("UNSUPPORTED_FRED_TOPIC")
    rid, name = _RELEASES[topic]
    start = date(year, month, 1)
    end = date(year, month, monthrange(year, month)[1])
    parser = _Calendar()
    parser.feed(raw.decode("utf-8-sig"))
    parser.close()
    # FRED can clamp an unsupported future month and return unrelated historical rows.
    if parser.bounds != {"rc-vs": start.isoformat(), "rc-ve": end.isoformat()}:
        raise ValueError("INVALID_FRED_RANGE")
    match = re.match(r"(\d+) economic release dates for release: " + name + r"\.", parser.description)
    if not match:
        raise ValueError("INVALID_FRED_TOPIC")
    count = int(match[1])
    if count == 0 and parser.empty:
        return []
    if count != 1:
        # The site doesn't identify the reference month. Never merge two delayed reports by guess.
        raise ValueError("AMBIGUOUS_FRED_PERIOD")
    day = None
    rows = []
    for cells, link in parser.rows:
        if len(cells) == 1:
            found = re.search(rf"\b{MONTHS[month - 1]} (\d{{1,2}}), {year}\b", cells[0])
            day = date(year, month, int(found[1])) if found else None
        elif link == f"/release?rid={rid}" and cells[1] == name and day:
            rows.append(
                dict(
                    topic=topic,
                    period=previous_month(day),
                    local_time=local_time(day, cells[0]),
                    timezone="America/Chicago",
                    url=f"https://fred.stlouisfed.org/releases/calendar?rid={rid}&vs={start}&ve={end}",
                )
            )
    if len(rows) != count:
        raise ValueError("INVALID_FRED_ROWS")
    return rows
