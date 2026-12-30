"""BLS iCalendar, RSS and CPI Table A, independent of the FRED fallback."""

import re
from datetime import date, datetime
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

from .rss import EASTERN, MONTHS, items, local_time, previous_month

_TOPICS = {
    "CPI": r"consumer price index\b|cpi\b",
    "NFP": r"(?:the )?employment situation\b(?! of veterans)|(?:total )?(?:nonfarm )?payroll employment\b",
    "PPI": r"producer price index(?:es)?\b|ppi\b",
}
_PERIOD = re.compile(r"\b(" + "|".join(MONTHS) + r")[, ]+\s*(\d{4})\b", re.I)


def _topic(title):
    return next((k for k, pattern in _TOPICS.items() if re.match(pattern, title, re.I)), None)


def _period(title, day):
    match = _PERIOD.search(title)
    if match:
        return f"{match[2]}-{MONTHS.index(match[1].title()) + 1:02d}"
    return previous_month(day)


def _start(params, value):
    if re.fullmatch(r"\d{8}", value):
        return date.fromisoformat(value).isoformat()
    utc = value.endswith("Z")
    zone = re.search(r'(?:^|;)TZID="?([^";]+)', params, re.I)
    if zone and (utc or zone[1] not in (EASTERN, "US/Eastern", "Eastern Standard Time")):
        raise ValueError("UNKNOWN_BLS_TIMEZONE")
    if not re.fullmatch(r"\d{8}T\d{6}Z?", value):
        raise ValueError("INVALID_BLS_TIME")
    stamp = datetime.fromisoformat(value)
    if utc:
        stamp = stamp.astimezone(ZoneInfo(EASTERN)).replace(tzinfo=None)
    return stamp.isoformat(timespec="seconds" if stamp.second else "minutes")


def _events(raw):
    # Unfold bytes first, since a continuation may start inside a UTF-8 codepoint.
    text = re.sub(rb"\r?\n[ \t]", b"", raw).decode("utf-8-sig").strip()
    if not text.startswith("BEGIN:VCALENDAR") or not text.endswith("END:VCALENDAR"):
        raise ValueError("INVALID_BLS_CALENDAR")
    blocks = re.findall(r"^BEGIN:VEVENT\r?\n(.*?)^END:VEVENT\r?$", text, re.M | re.S)
    if not blocks or len(blocks) != text.count("BEGIN:VEVENT"):
        raise ValueError("INCOMPLETE_BLS_CALENDAR")
    for block in blocks:
        event = {}
        for line in block.splitlines():
            key, _, value = line.partition(":")
            name, _, params = key.partition(";")
            if name == "BEGIN":  # Ignore nested VALARM fields.
                break
            if name == "DTSTART":
                event["params"] = params
            if name in ("UID", "SUMMARY", "DTSTART", "STATUS", "SEQUENCE"):
                event[name] = value.strip().replace("\\,", ",")
        yield event


def parse_ics(raw: bytes, *, mark_implicit=False) -> list[dict]:
    rows = {}
    for event in _events(raw):
        title = event.get("SUMMARY", "")
        topic = _topic(title)
        if not topic:
            continue
        if "DTSTART" not in event:
            raise ValueError("MISSING_BLS_DATE")
        local = _start(event["params"], event["DTSTART"])
        period = _period(title, date.fromisoformat(local[:10]))
        row = dict(
            topic=topic,
            period=period,
            local_time=local,
            timezone=EASTERN,
            url="https://www.bls.gov/schedule/news_release/bls.ics",
        )
        if mark_implicit and not _PERIOD.search(title):
            row["implicit_period"] = True
        if event.get("UID"):
            row["uid"] = event["UID"]
        status = event.get("STATUS", "").upper()
        if status in ("CANCELLED", "CANCELED"):
            row["status"] = "CANCELED"
        elif status == "POSTPONED":
            row["status"] = "POSTPONED"
        key = row.get("uid", (topic, period))
        sequence = int(event.get("SEQUENCE", "0"))
        if "uid" in row:
            # Keep the revision for comparisons across separate HTTP responses.
            row["sequence"] = sequence
        if key not in rows or sequence > rows[key][0]:
            rows[key] = sequence, row
        elif sequence == rows[key][0] and row != rows[key][1]:
            raise ValueError("AMBIGUOUS_BLS_REVISION")
    return sorted((r for _, r in rows.values()), key=lambda r: r["local_time"])


_CHANGE = r"(rose|rises|increased|increases|advanced|up|fell|falls|declined|decreased|down)"
_NEGATIVE = {"fell", "falls", "declined", "decreased", "down"}
_JOBS = r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)\b(?![.,]\d|\s*(?:percent|%|million|thousand|billion))"


def _payrolls(text, period):
    values = dict(payrolls=None, prior_revised=None)
    jobs = re.search(rf"(?:^|\bnonfarm )payroll employment {_CHANGE} (?:by )?({_JOBS})", text, re.I)
    if jobs:
        number = abs(int(jobs[2].replace(",", "")))
        values["payrolls"] = str(-number if jobs[1].lower() in _NEGATIVE else number)
    before = previous_month(date.fromisoformat(period + "-01"))
    label = MONTHS[int(before[-2:]) - 1]
    revision = re.search(
        rf"\b(?:payroll employment for|change for) {label} was revised [^.]*?"
        rf"\bfrom (?:{_JOBS}) to ({_JOBS})\b",
        text,
        re.I,
    )
    if revision:
        values["prior_revised"] = str(int(revision[1].replace(",", "")))
    return values


def _prices(text, topic, period):
    values = dict(mom=None, yoy=None)
    if topic == "CPI":
        values.update(core_mom=None, core_yoy=None)
        subjects = r"cpi(?:-u)?(?: for all items)?|all items index|index for all items|core cpi"
        subjects += r"|consumer price index for all urban consumers \(cpi-u\)"
    else:
        subjects = r"(?:producer price index|ppi|index) for final demand|final demand index"
    # Only extract a named measure with an explicit horizon. Component prices are not headline CPI.
    matches = re.finditer(
        rf"\b({subjects})( less food and energy)? {_CHANGE} (?:by )?(\d+(?:\.\d+)?)\s*(?:percent\b|%)",
        text,
        re.I,
    )
    month = MONTHS[int(period[-2:]) - 1].lower()
    for found in matches:
        core = bool(found[2]) or found[1].lower() == "core cpi"
        suffix = text[found.end() : found.end() + 80].lower()
        prefix = text[max(0, found.start() - 40) : found.start()].lower()
        if re.search(r"over the (?:last )?12 months, (?:the )?$", prefix) or re.match(
            r" (?:over|for|in) (?:the )?(?:last |past )?(?:12 months|12-month|year)\b", suffix
        ):
            field = "yoy"
        elif re.match(rf" (?:in {month}|over the month)\b", suffix):
            field = "mom"
        else:
            continue
        key = ("core_" if core else "") + field
        if key in values and values[key] is None:
            values[key] = ("-" if found[3].lower() in _NEGATIVE else "") + found[4]
    return values


def parse_rss(raw: bytes) -> list[dict]:
    rows = []
    for release, day, description in items(raw, "www.bls.gov"):
        title = release["title"]
        topic = _topic(title)
        if not topic:
            continue
        period = _period(title, day)
        text = title + ". " + description
        values = _payrolls(text, period) if topic == "NFP" else _prices(text, topic, period)
        rows.append(dict(release, topic=topic, period=period, values=values))
    return rows


_TABLE_A = re.compile(
    r"Table A\. Percent changes in CPI for All Urban Consumers \(CPI-U\): U\.S\. city average", re.I
)


class _CpiPage(HTMLParser):
    """Keep cell boundaries, including empty cells. Later CPI tables reuse the row names."""

    def __init__(self):
        super().__init__()
        self.intro = []
        self.rows = []
        self.reading = self.done = self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden = True
        if tag == "tr" and not self.done:
            if not self.reading:
                self.reading = bool(_TABLE_A.search(" ".join(self.intro[-32:])))
            if self.reading:
                self.rows.append([])
        if tag in ("th", "td") and self.reading:
            self.rows[-1].append([])

    def handle_data(self, data):
        if not self.done and not self.hidden:
            if not self.reading:
                self.intro.extend(data.split())
            elif self.rows[-1]:
                self.rows[-1][-1].extend(data.split())

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = False
        if tag == "table" and self.reading:
            self.done = True
            self.reading = False


def parse_cpi_page(raw: bytes) -> list[dict]:
    """Accept the official monthly release only when Table A and its release header agree."""
    page = _CpiPage()
    page.feed(raw.decode("utf-8-sig"))
    page.close()
    intro = " ".join(page.intro)
    embargo = re.search(
        r"embargoed until (\d{1,2}:\d\d [ap]\.m\.) \(ET\) ([A-Za-z]+), ([A-Za-z]+) (\d{1,2}), (\d{4})\b",
        intro,
        re.I,
    )
    titles = re.findall(r"Consumer Price Index [-–—] ([A-Za-z]+) (\d{4})\b", intro, re.I)
    if (
        not embargo
        or intro.lower().count("embargoed until") != 1
        or len(titles) != 1
        or not page.done
        or len(page.rows) < 4
    ):
        raise ValueError("INVALID_CPI_PAGE")
    day = date(int(embargo[5]), MONTHS.index(embargo[3].title()) + 1, int(embargo[4]))
    published = datetime.fromisoformat(local_time(day, embargo[1])).replace(tzinfo=ZoneInfo(EASTERN))
    month, year = titles[0]
    reference = date(int(year), MONTHS.index(month.title()) + 1, 1)
    weekdays = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()
    if day.replace(day=1) <= reference or weekdays[day.weekday()] != embargo[2].title():
        raise ValueError("INVALID_CPI_DATE")

    headers, months, *data = [[" ".join(cell) for cell in row] for row in page.rows]
    label = rf"(?:{month}|{month[:3]}\.?) {year}"
    if not (
        len(headers) >= 2
        and headers[-2].lower() == "seasonally adjusted changes from preceding month"
        and re.fullmatch(r"un-?\s*adjusted 12-mos\. ended " + label, headers[-1], re.I)
        and len(months) == 7
        and re.fullmatch(label, months[-1], re.I)
    ):
        raise ValueError("UNKNOWN_CPI_COLUMNS")
    values = {}
    for name, prefix in (("All items", ""), ("All items less food and energy", "core_")):
        rows = [r for r in data if r and r[0] == name]
        if len(rows) != 1 or len(rows[0]) != 9:
            raise ValueError("INVALID_CPI_ROW")
        mom, yoy = (v.replace("−", "-") for v in rows[0][-2:])
        if not all(re.fullmatch(r"-?\d{1,3}\.\d+", v) for v in (mom, yoy)):
            raise ValueError("MISSING_CPI_VALUES")
        values[prefix + "mom"], values[prefix + "yoy"] = mom, yoy
    period = reference.isoformat()[:7]
    return [
        dict(
            topic="CPI",
            period=period,
            published_ms=int(published.timestamp()) * 1000,
            uid=f"bls-cpi:{period}",
            title=f"Consumer Price Index - {month.title()} {year}",
            url="https://www.bls.gov/news.release/cpi.htm",
            values=values,
        )
    ]
