"""Conservative associations for attributed claims. No price or trading dependencies."""

from datetime import datetime
from zoneinfo import ZoneInfo

from . import calendar
from .model import HOUR, decision, digest, link

WINDOW = 6 * HOUR
CORRECTIONS = {"DENIED", "RETRACTED", "ESCALATED", "RESOLVED", "BROKEN", "EFFECTIVE", "SIGNED"}


def keys(item):
    if item["kind"] != "story":
        return None, None, None, None
    p = item["payload"]
    uid = item["source"] + "|" + p["uid"]
    origin = p.get("origin_id")
    canonical = link(p["url"]) if p.get("url") else None
    # A homepage / URL distinguished only by query parameters isn't a story ID.
    if canonical and (canonical.count("/") < 3 or "?" in p["url"]):
        canonical = None
    classification = p.get("classification")
    group = classification and (classification.get("event_key") or "exact:" + p["text_hash"])
    return uid, origin, canonical, group


def apply(store, item):
    p = item["payload"]
    now = item["recv_ms"]
    uid, origin, canonical, group = keys(item)
    previous = store.story_match("uid", uid)
    eid = previous["event_id"] if previous else None
    if previous:
        prior = previous["payload"]
        if p.get("rev") and p["rev"] == prior.get("rev") and eid:
            return decision("DUPLICATE", "REPLAYED_REVISION", event=eid)
        # Offline imports need not have a stream clock or revision ID. An
        # older publication cannot undo a correction merely by arriving later.
        newer = any(p.get(k) and prior.get(k) and p[k] > prior[k] for k in ("stream_us", "rev"))
        replayed_create = (
            p.get("backfill")
            and p["operation"] == "CREATE"
            and prior["operation"] != "CREATE"
            and p["published_ms"] == prior["published_ms"]
        )
        if (
            p.get("stream_us", 0) < prior.get("stream_us", 0)
            or (p.get("rev") and prior.get("rev") and p["rev"] < prior["rev"])
            or (prior["operation"] == "DELETE" and p["operation"] == "CREATE" and not p.get("rev"))
            or (not newer and (p["published_ms"] < prior["published_ms"] or replayed_create))
        ):
            return decision("STALE", "OLD_REVISION", event=eid)
    c = p["classification"]
    if c is None:
        if not eid or prior["operation"] == "DELETE":
            return decision("IGNORED", "NO_ACTIVE_POST", event=eid)
        old = store.latest(eid)
        if not old or old.get("result") or old.get("evidence_uid") != uid:
            return decision("EVIDENCE", "POST_UNAVAILABLE", event=eid)
        old["source_available"] = False
        return decision(
            "UPDATE",
            "POST_UNAVAILABLE",
            event=eid,
            fact=old,
            disposition="URGENT" if old["disposition"] != "LOCAL" else "LOCAL",
        )

    if c["disposition"] == "LOCAL" and not eid:
        return decision("IGNORED", "RULE_EXCLUDED")
    for column, value in (("origin", origin), ("canonical", canonical), ("group_key", group)):
        if not eid and value:
            matched = store.story_match(column, value, now - WINDOW if column == "group_key" else 0)
            if matched:
                eid = matched["event_id"]
    if not eid and c["topic"] == "FOMC":
        day = (
            datetime.fromtimestamp(p["published_ms"] / 1000, ZoneInfo("America/New_York"))
            .date()
            .isoformat()
        )
        eid = calendar.event_id("FOMC", p.get("period", day))
    eid = eid or "story:" + digest(uid)[:24]
    old = store.latest(eid)
    macro = eid.startswith("FOMC:")
    if macro and old and old.get("result"):
        return decision("EVIDENCE", "OFFICIAL_ALREADY_RECEIVED", event=eid)
    if c["disposition"] == "LOCAL":
        if not previous or not old or old.get("evidence_uid") != uid:
            return decision("IGNORED", "RULE_EXCLUDED", event=eid)
        old["source_available"] = False
        return decision(
            "UPDATE",
            "POST_NO_LONGER_SUPPORTS_CLAIM",
            event=eid,
            fact=old,
            disposition="URGENT" if old["disposition"] != "LOCAL" else "LOCAL",
        )
    attribution = (
        "OFFICIAL" if item["source"] in {"official", "sec", "fed", "bls", "bea"} else "UNVERIFIED"
    )
    fields = (
        "topic",
        "subjects",
        "action",
        "scope",
        "status",
        "score",
        "actor",
        "target",
        "attributed_to",
    )
    claim = {k: c[k] for k in fields if k in c}
    claim["attribution"] = attribution
    before = old.get("claim") if old else None
    if before:
        if old["evidence_uid"] != uid and p["published_ms"] < old["reported_ms"]:
            return decision("STALE", "OLDER_REPORT", event=eid)
        same = all(
            claim.get(k) == before.get(k) for k in ("topic", "subjects", "action", "scope", "status")
        )
        if (
            same
            and (attribution == before["attribution"] or before["attribution"] == "OFFICIAL")
            and old["source_available"]
        ):
            return decision("DUPLICATE", "SAME_CLAIM", event=eid)
        if before["attribution"] == "OFFICIAL" and attribution != "OFFICIAL":
            return decision("EVIDENCE", "CONFLICT_WITH_OFFICIAL", event=eid)
    mode = c["disposition"]
    correction = before and (c["status"] in CORRECTIONS or previous and not same)
    if correction and old["disposition"] != "LOCAL":
        mode = "URGENT"
    elif p.get("backfill") or now - p["published_ms"] > HOUR or p["published_ms"] > now + 60_000:
        mode = "LOCAL"
    fact = (old or calendar.base("FOMC", eid.split(":")[1])) if macro else {"topic": c["topic"]}
    fact.update(
        claim=claim,
        evidence_uid=uid,
        source_available=True,
        reported_ms=p["published_ms"],
        occurred_ms=p.get("occurred_ms"),
        claim_source=item["source"],
        claim_receipt=item["receipt_id"],
    )
    reason = "CORRECTION" if correction else "HISTORICAL_RECEIPT" if mode == "LOCAL" else "CLAIM"
    return decision("UPDATE" if old else "NEW", reason, event=eid, fact=fact, disposition=mode)
