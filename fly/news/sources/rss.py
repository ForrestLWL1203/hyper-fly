"""Shared parsing for public US releases. No URL in a feed is fetched here."""

import re
from datetime import date, time, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

EASTERN = "America/New_York"
MONTHS = "January February March April May June July August September October November December".split()


def previous_month(day: date) -> str:
    return (day.replace(day=1) - timedelta(days=1)).isoformat()[:7]


def local_time(day: date, clock: str) -> str:
    clock = clock.lower().replace(".", "").strip()
    if clock in ("", "tbd", "tba", "n/a", "time not available"):
        return day.isoformat()
    match = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*([ap])m", clock)
    if not match or not 1 <= int(match[1]) <= 12:
        raise ValueError("INVALID_CALENDAR_TIME")
    hour = int(match[1]) % 12 + (12 if match[3] == "p" else 0)
    return f"{day.isoformat()}T{time(hour, int(match[2] or 0)).isoformat(timespec='minutes')}"


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden = True

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = False

    def handle_data(self, data):
        if not self.hidden:
            self.text.append(data)


def plain_text(html: str) -> str:
    parser = _Text()
    parser.feed(html)
    parser.close()
    return " ".join(" ".join(parser.text).split())


def items(raw: bytes, host: str):
    # The supported feeds are UTF-8 RSS 2.0 and never need a DTD.
    if b"\0" in raw or b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
        raise ValueError("UNSUPPORTED_RSS_XML")
    try:
        root = ElementTree.fromstring(raw.decode("utf-8-sig"))
    except ElementTree.ParseError as exc:
        raise ValueError("MALFORMED_RSS") from exc
    entries = root.findall("./channel/item")
    if root.tag != "rss" or not entries:
        raise ValueError("EMPTY_OR_INVALID_RSS")
    for entry in entries:
        title = plain_text(entry.findtext("title", ""))
        if not title:
            raise ValueError("MISSING_RSS_TITLE")
        published = parsedate_to_datetime(entry.findtext("pubDate", "").strip())
        if published.tzinfo is None:
            raise ValueError("MISSING_RSS_TIMEZONE")
        day = published.astimezone(ZoneInfo(EASTERN)).date()
        release = dict(title=title, published_ms=int(published.timestamp()) * 1000)
        url = entry.findtext("link", "").strip()
        if url:
            parsed = urlsplit(url)
            if parsed.scheme != "https" or parsed.netloc.lower() != host:
                raise ValueError("UNEXPECTED_RSS_ORIGIN")
            release["url"] = url
        uid = entry.findtext("guid", "").strip() or url
        if uid:
            release["uid"] = uid
        yield release, day, plain_text(entry.findtext("description", ""))
