"""Observed counts only. A quiet source and an inaccessible one are different."""

from collections import Counter
import json
import math
from statistics import median

from .model import encode
from .snapshot import health, snapshot


def distribution(samples):
    ordered = sorted(samples)
    return {
        "n": len(ordered),
        "median_ms": median(ordered) if ordered else None,
        "p95_ms": ordered[math.ceil(0.95 * len(ordered)) - 1] if ordered else None,
    }


def report(store, as_of=None, after_cursor=0, *, through=None):
    snap = snapshot(store, as_of, after_cursor, through=through)
    now, end = snap["as_of_ms"], snap["through_cursor"]
    sources = {}
    outage = {}
    since = {}
    first_publications = set()
    for row in store.db.execute("SELECT * FROM receipts WHERE seq<=? ORDER BY seq", (end,)):
        if row["kind"] == "clock":
            continue
        s = sources.setdefault(
            row["source"],
            dict(count=0, unique=set(), outcomes=Counter(), arrival=[], latency=[], routes=Counter()),
        )
        if row["kind"] == "health":
            feed = row["feed"]
            if row["reason"] != "ok":
                since.setdefault(feed, row["available"])
            elif feed in since:
                outage[feed] = outage.get(feed, 0) + row["available"] - since.pop(feed)
            continue
        s["count"] += 1
        s["outcomes"][row["outcome"]] += 1
        s["routes"][row["disposition"]] += 1
        s["latency"].append(row["available"] - row["recv"])
        if row["event_id"]:
            s["unique"].add(row["event_id"])
            payload = json.loads(row["body"])["payload"]
            pub = payload.get("published_ms")
            key = (row["source"], row["event_id"])
            if (
                row["kind"] in {"release", "story"}
                and key not in first_publications
                and pub is not None
                and row["recv"] >= pub
                and not payload.get("backfill")
            ):
                first_publications.add(key)
                s["arrival"].append(row["recv"] - pub)
    for feed, t in since.items():
        outage[feed] = outage.get(feed, 0) + now - t
    for s in sources.values():
        s["unique"] = len(s["unique"])
        s["arrival"] = distribution(s["arrival"])
        s["latency"] = distribution(s["latency"])
        s["duplicate_ratio"] = s["outcomes"]["DUPLICATE"] / s["count"] if s["count"] else None
    return dict(
        as_of_ms=now,
        through_cursor=end,
        sources=sources,
        health=health(store, now, end),
        degraded_ms=outage,
        review_counts=dict(
            store.db.execute("SELECT reason,count(*) FROM reviews WHERE seq<=? GROUP BY reason", (end,))
        ),
        changes_chars=len(encode(snap["changes"])),
        recall=None,
    )
