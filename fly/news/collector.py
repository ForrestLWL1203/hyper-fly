"""Offline adapter for reproducing legacy harvests with an explicitly supplied fixture."""

import asyncio
from calendar import monthrange
from datetime import datetime, date, timedelta
import json
import re
from zoneinfo import ZoneInfo

from fly import diagnostics
from .model import HOUR, DAY
from .sources import bls, fed, fred
from .sources.rss import MONTHS
from .store import wall_ms

FED = "https://www.federalreserve.gov"
BLS = "https://www.bls.gov"
FRED = "https://fred.stlouisfed.org/releases/calendar"
RELEASE_TTL = 900_000
CALENDAR_TTL = DAY + HOUR


class Poller:
    def __init__(self, store, *, fetch):
        self.store = store
        self.fetch = fetch
        self.limits = {host: asyncio.Semaphore(2) for host in ("fed", "bls", "fred")}
        self.retry = {}
        self.cache = {}
        for row in store.db.execute("""SELECT body FROM receipts JOIN (
             SELECT max(seq) AS n FROM receipts WHERE feed IS NOT NULL AND reason='ok' GROUP BY feed)
             ON seq=n"""):
            p = json.loads(row[0])["payload"]
            self.cache[p["feed"]] = p

    async def poll(self, feed, url, parse, kind, *, force=False):
        source = feed.split(".")[0]
        retries, next_ms = self.retry.get((feed, url), (0, 0))
        if wall_ms() < next_ms:
            return []
        cache = self.cache.get(feed, {})
        validators = cache.get("validators") if cache.get("url") == url and not force else None
        ttl = CALENDAR_TTL if kind == "schedule" else RELEASE_TTL
        retry_after = 0
        health = dict(feed=feed, url=url, ttl_ms=ttl)
        try:
            async with self.limits[source]:
                response = await asyncio.to_thread(self.fetch, url, validators)
            received = wall_ms()
            retry_after = response.retry_after
            if response.status == 304 and validators:
                self.store.emit("health", source, {**cache, "reason": "NOT_MODIFIED"})
                if retries:
                    diagnostics.emit("FEED_RECOVERED", source=source, stream=feed)
                self.retry.pop((feed, url), None)
                return []
            if response.status != 200:
                raise ValueError(f"HTTP_{response.status}")
            rows = parse(response.body)
            if not rows:
                raise ValueError("NO_MATCHING_ENTRIES")
            rows.sort(key=lambda x: x.get("published_ms", 0))
            if kind == "schedule":
                health["coverage_until"] = max(r["local_time"][:10] for r in rows)
            health.update(count=len(rows), validators=response.validators)
        except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError) as exc:
            message = str(exc)
            reason = message if re.fullmatch(r"[A-Z0-9_]{1,80}", message) else type(exc).__name__
            health.update(status="partial" if reason == "NO_MATCHING_ENTRIES" else "down", reason=reason)
            # Hyper-Echo hyper/market/rest.py uses capped failure steps and respects Retry-After.
            delay = max(retry_after, (60, 300, 900, 3600)[min(retries, 3)])
            if reason == "HTTP_403":
                delay = max(delay, 6 * 3600)
            self.retry[feed, url] = (retries + 1, wall_ms() + delay * 1000)
            health["retry_ms"] = self.retry[feed, url][1]
            self.store.emit("health", source, health)
            diagnostics.emit(
                "FEED_FAILED",
                "WARNING",
                source=source,
                stream=feed,
                reason=reason,
                error_type=type(exc).__name__,
                attempt=retries + 1,
                retry_ms=int(delay * 1000),
            )
            return []
        for row in rows:
            try:
                self.store.emit(kind, source, row, received=received)
            except ValueError:
                health.update(status="partial", reason="INVALID_ENTRY")
        if "status" not in health:
            health.update(status="ok", reason="FETCHED")
            self.cache[feed] = health
        self.store.emit("health", source, health)
        if health["status"] != "ok":
            diagnostics.emit(
                "FEED_PARTIAL", "WARNING", source=source, stream=feed, reason=health["reason"]
            )
        elif retries:
            diagnostics.emit("FEED_RECOVERED", source=source, stream=feed)
        self.retry.pop((feed, url), None)
        return rows

    async def calendars(self):
        today = datetime.now(ZoneInfo("America/New_York")).date()
        start = today.replace(day=1)
        months = (start, (start + timedelta(days=32)).replace(day=1))

        async def meetings():
            def parse(raw):
                rows = fed.parse_meetings(raw, today.year)
                if months[-1].year != today.year:
                    rows += fed.parse_meetings(raw, months[-1].year)
                return [r for r in rows if r["local_time"] >= start.isoformat()]

            await self.poll(
                "fed.meetings", FED + "/monetarypolicy/fomccalendars.htm", parse, "schedule", force=True
            )

        async def monthly(d):
            url = f"{FED}/newsevents/{d.year}-{MONTHS[d.month - 1].lower()}.htm"
            await self.poll(
                "fed.calendar." + d.isoformat()[:7],
                url,
                lambda raw: fed.parse_calendar(raw, d.year, d.month),
                "schedule",
            )

        async def backup(d, topic, rid):
            last = d.replace(day=monthrange(d.year, d.month)[1])
            url = f"{FRED}?rid={rid}&vs={d}&ve={last}"
            await self.poll(
                f"fred.{topic.lower()}.{d.isoformat()[:7]}",
                url,
                lambda raw: fred.parse_calendar(raw, topic, d.year, d.month),
                "schedule",
            )

        async def labor():
            await self.poll(
                "bls.calendar", BLS + "/schedule/news_release/bls.ics", bls.parse_ics, "schedule"
            )
            # An incomplete calendar should not disable fallback for missing months.
            populated = set()
            for fact in self.store.facts(self.store.last()[0], agenda=True):
                s = fact["schedules"].get("bls")
                if s and s["local_time"]:
                    populated.add((fact["topic"], s["local_time"][:7]))
            await asyncio.gather(
                *(
                    backup(d, t, rid)
                    for d in months
                    for t, rid in (("CPI", 10), ("NFP", 50))
                    if (t, d.isoformat()[:7]) not in populated
                )
            )

        await asyncio.gather(meetings(), *(monthly(d) for d in months), labor())

    async def monetary(self):
        await self.poll("fed.rss", FED + "/feeds/press_monetary.xml", fed.parse_rss, "release")
        # A statement link is allowed only when its date and official template match.
        facts = [
            f
            for f in self.store.facts(self.store.last()[0], agenda=True)
            if f["topic"] == "FOMC" and f["result"]
        ]
        if not facts:
            return
        latest = max(facts, key=lambda f: f["result"]["published_ms"])
        result = latest["result"]
        if None not in result["values"].values() and wall_ms() - result["published_ms"] > DAY:
            return
        rid = result["receipt_id"]
        p = json.loads(
            self.store.db.execute("SELECT body FROM receipts WHERE receipt_id=?", (rid,)).fetchone()[0]
        )["payload"]
        day = date.fromisoformat(latest["period"])
        url = f"{FED}/newsevents/pressreleases/monetary{day:%Y%m%d}a.htm"
        if p.get("url") != url:
            return

        def parse(raw):
            values = fed.parse_statement(raw)
            if None in values.values():
                raise ValueError("UNKNOWN_RATE_RANGE")
            return [{**p, "values": values}]

        await self.poll("fed.statement", url, parse, "release")

    async def cpi(self):
        await self.poll("bls.cpi", BLS + "/feed/cpi.rss", bls.parse_rss, "release")
        # Only the official CPI table is needed. Avoid fetching stories or search snippets.
        now = wall_ms()
        latest = max(
            (
                f
                for f in self.store.facts(self.store.last()[0], agenda=True)
                if f["topic"] == "CPI"
                and (
                    f["result"]
                    or (f["schedule"] or {}).get("scheduled_ms") is not None
                    and f["schedule"]["scheduled_ms"] <= now
                )
            ),
            key=lambda f: f["period"],
            default=None,
        )
        if latest and latest["result"] and None not in latest["result"]["values"].values():
            if now - latest["result"]["published_ms"] < 28 * DAY:
                return
        await self.poll("bls.cpi_page", BLS + "/news.release/cpi.htm", bls.parse_cpi_page, "release")

    async def releases(self):
        await asyncio.gather(
            self.monetary(),
            self.cpi(),
            *(
                self.poll("bls." + topic, BLS + "/feed/" + name + ".rss", bls.parse_rss, "release")
                for topic, name in (("nfp", "empsit"), ("ppi", "ppi"))
            ),
        )


async def collect(store, *, once, fetch, horizon_ms=300000):
    """Process one historical snapshot. No network defaults, clock loop or streaming."""
    if not once:
        raise ValueError("LIVE_NEWS_RETIRED")
    poller = Poller(store, fetch=fetch)
    await asyncio.gather(poller.calendars(), poller.releases())
    store.emit("clock", "system", {"horizon_ms": horizon_ms})
