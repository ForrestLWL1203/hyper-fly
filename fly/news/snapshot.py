"""Read-only projections. A cursor belongs to the reader, not to this module."""

import json
from . import calendar, events
from .model import DAY, HOUR, VERSION, number, require

DEFAULT_FEEDS = ("fed.rss", "fed.meetings", "bls.calendar", "bls.cpi", "bls.nfp", "reuters")


def health(store, now, end, after_cursor=0):
    feeds = {f: {"status": "unknown"} for f in DEFAULT_FEEDS}
    # Jump between distinct feed names via the (feed,seq) index, then seek
    # individual status records. A high-rate heartbeat is not a news change.
    for row in store.db.execute(
        """WITH RECURSIVE names(name) AS (
              SELECT min(feed) FROM receipts WHERE feed IS NOT NULL
              UNION ALL
              SELECT (SELECT min(feed) FROM receipts WHERE feed>name) FROM names WHERE name IS NOT NULL
           )
           SELECT r.feed,r.body,r.available,
              (SELECT available FROM receipts WHERE feed=name AND reason='ok' AND seq<=:end
               ORDER BY seq DESC LIMIT 1) AS last_ok,
              (SELECT available FROM receipts WHERE feed=name AND reason='gap' AND seq>:start AND seq<=:end
               ORDER BY seq DESC LIMIT 1) AS last_gap
           FROM names JOIN receipts r ON r.seq=(
              SELECT max(seq) FROM receipts WHERE feed=name AND seq<=:end)""",
        {"start": after_cursor, "end": end},
    ):
        feed = row["feed"]
        p = json.loads(row["body"])["payload"]
        data = {k: p[k] for k in ("status", "node", "reason", "coverage_until", "count") if k in p}
        data.update(checked_ms=row["available"], last_ok_ms=row["last_ok"])
        if row["last_gap"] is not None and p["status"] != "gap":
            data["last_gap_ms"] = row["last_gap"]
        ttl = p.get("ttl_ms", 180000 if feed == "reuters" else DAY + HOUR)
        if now - row["available"] > ttl and p["status"] == "ok":
            data["status"] = "stale"
        feeds[feed] = data
    return feeds


def present(fact, now, store=None):
    data = {k: v for k, v in fact.items() if k not in ("evidence_uid", "schedules")}
    # A new FOMC schedule may carry forward a wire claim from another
    # receipt. Resolve its own version within this cut, including withdrawals.
    if store and fact.get("claim") and fact["reason"] in {"SCHEDULE", "CONFLICT"}:
        row = store.db.execute(
            """SELECT seq AS cursor, recv AS received_ms, available AS available_ms,
                      reason, disposition FROM receipts
               WHERE event_id=? AND kind='story' AND version<? ORDER BY version DESC LIMIT 1""",
            (fact["event_id"], fact["version"]),
        ).fetchone()
        data["claim_evidence"] = dict(row)
    if "priority" in fact:
        data["state"] = calendar.state(fact, now)
        when = (fact["schedule"] or {}).get("scheduled_ms")
        data["remaining_ms"] = when - now if when is not None and data["state"] == "COUNTDOWN" else None
    return data


def snapshot(store, as_of=None, after_cursor=0, *, through=None, limit=12, current=False):
    """For decisions keep the whole active window, independent of the CLI page size."""
    now, end = store.cut(as_of, through)
    number(after_cursor, "after_cursor", end)
    require(number(limit, "limit", 1000) > 0, "limit")
    expired = store.cut(now - events.WINDOW - 1, through=end)[1] if now > events.WINDOW else 0
    if current:
        limit = end  # At most one current fact per receipt.
    story_after = expired if current else min(expired, after_cursor)
    agenda, changes, pending = [], [], []
    reviews = []
    active = {}
    for fact in store.facts(end, story_after=story_after):
        key = fact["event_id"]
        active[key] = fact
        data = present(fact, now, store)
        if "priority" in fact:
            sched = fact["schedule"] or {}
            when = sched.get("scheduled_ms")
            if data["state"] == "PENDING_VALUES" and now - fact["result"]["published_ms"] <= DAY:
                agenda.append(data)
            elif data["state"] in {
                "COUNTDOWN",
                "CONFLICT",
                "PENDING_RESULT",
                "DATE_ONLY",
                "POSTPONED",
            }:
                if (
                    when is not None
                    and when >= now - DAY
                    or when is None
                    and (
                        (sched.get("local_time") or "")[:10] >= _date(now - DAY)
                        or fact["available_ms"] >= now - DAY
                    )
                ):
                    agenda.append(data)
        if fact["disposition"] == "LOCAL":
            continue
        if fact["cursor"] > after_cursor:
            changes.append(data)
        evidence = data.get("claim_evidence", fact)
        if (
            fact.get("claim")
            and evidence["disposition"] != "LOCAL"
            and fact["claim"]["attribution"] == "UNVERIFIED"
            and not fact.get("result")
            and fact["source_available"]
            and now - evidence["available_ms"] <= events.WINDOW
            and fact["claim"]["status"] not in {"DENIED", "RETRACTED", "RESOLVED"}
        ):
            pending.append(data)
    invalidated = 0
    review_after = after_cursor
    if current and now > DAY:
        review_after = max(after_cursor, store.cut(now - DAY - 1, through=end)[1])
    for row in store.db.execute(
        "SELECT * FROM reviews WHERE seq>? AND seq<=? ORDER BY seq", (review_after, end)
    ):
        fact = active.get(row["event_id"])
        if fact is None:  # The wire event has already left the active window.
            continue
        if row["version"] != fact["version"] or (
            row["reason"] == "APPROACHING" and calendar.state(fact, now) != "COUNTDOWN"
        ):
            invalidated += 1
            continue
        reviews.append(dict(row))

    def change_order(fact):
        source = fact.get("claim_evidence", fact)
        expired_claim = "claim" in fact and now - source["available_ms"] > events.WINDOW
        return (
            expired_claim,
            fact["disposition"] != "URGENT",
            fact["reason"] != "CORRECTION",
            -fact["cursor"],
        )

    changes.sort(key=change_order)
    agenda.sort(
        key=lambda x: (
            x["priority"] != "S",
            x["remaining_ms"] if x["remaining_ms"] is not None else -1,
        )
    )
    pending.reverse()
    return {
        "schema": VERSION,
        "as_of_ms": now,
        "after_cursor": after_cursor,
        "through_cursor": end,
        "agenda": agenda[:limit],
        "changes": changes[:limit],
        "unverified": pending[:limit],
        "review_requests": reviews,
        "invalidated": invalidated,
        "sources": health(store, now, end, after_cursor),
        "omitted": {
            k: max(0, len(rows) - limit)
            for k, rows in (("changes", changes), ("agenda", agenda), ("unverified", pending))
        },
    }


def _date(ms):
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ms / 1000, timezone.utc).date().isoformat()


def explain(store, receipt_id, as_of=None, *, through=None):
    _, end = store.cut(as_of, through)
    row = store.db.execute(
        "SELECT * FROM receipts WHERE receipt_id=? AND seq<=?", (receipt_id, end)
    ).fetchone()
    if not row:
        raise KeyError("no such receipt at this cutoff")
    data = {
        k: row[k]
        for k in ("seq", "event_id", "version", "outcome", "reason", "disposition", "fingerprint")
    }
    data["receipt"] = json.loads(row["body"])
    data["reviews"] = [
        dict(r) for r in store.db.execute("SELECT * FROM reviews WHERE seq=?", (row["seq"],))
    ]
    return data


def lookup(store, event_id, as_of=None, *, through=None):
    now, end = store.cut(as_of, through)
    versions = []
    evidence = []
    for row in store.db.execute(
        "SELECT * FROM receipts WHERE event_id=? AND seq<=? ORDER BY seq", (event_id, end)
    ):
        if row["fact"]:
            versions.append(json.loads(row["fact"]))
        p = json.loads(row["body"])["payload"]
        evidence.append(
            {
                "seq": row["seq"],
                "receipt_id": row["receipt_id"],
                "source": row["source"],
                "received_ms": row["recv"],
                "available_ms": row["available"],
                "reason": row["reason"],
                **{
                    k: p[k]
                    for k in (
                        "uid",
                        "origin_id",
                        "url",
                        "published_ms",
                        "text_hash",
                        "operation",
                        "rev",
                    )
                    if k in p
                },
            }
        )
    if not versions:
        raise KeyError("no such event at this cutoff")
    return {
        "event_id": event_id,
        "through_cursor": end,
        "as_of_ms": now,
        "versions": versions,
        "evidence": evidence,
        "current": present(versions[-1], now, store),
    }


def between(store, start_ms, end_ms, as_of=None, *, through=None):
    require(number(start_ms) < number(end_ms), "invalid calendar range")
    now, end = store.cut(as_of, through)
    rows = []
    for fact in store.facts(end, agenda=True):
        when = (fact["schedule"] or {}).get("scheduled_ms")
        if when is not None and start_ms <= when < end_ms:
            rows.append(present(fact, now, store))
    return sorted(rows, key=lambda f: f["schedule"]["scheduled_ms"])
