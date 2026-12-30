"""Calendar and official releases share topic + statistical period or meeting ID."""

from datetime import date, datetime, timezone
from decimal import Decimal
import re
from zoneinfo import ZoneInfo

from .model import DAY, decision, number, require, string

S = {"CPI", "NFP", "FOMC", "POWELL"}
FIELDS = {
    "CPI": ("mom", "yoy", "core_mom", "core_yoy"),
    "NFP": ("payrolls", "prior_revised"),
    "PPI": ("mom", "yoy"),
    "FOMC": ("rate_lower", "rate_upper"),
    "MINUTES": (),
    "POWELL": (),
    "GDP": ("growth",),
    "PCE": ("mom", "yoy", "core_mom", "core_yoy"),
}
OWNERS = {
    "fed": {"FOMC", "MINUTES", "POWELL"},
    "bls": {"NFP", "CPI", "PPI"},
    "bea": {"GDP", "PCE"},
    "fred": {"NFP", "CPI"},
    "manual": set(FIELDS),
}
RANK = {"fred": 1, "manual": 2, "fed": 3, "bls": 3, "bea": 3}


def utc_ms(local, zone):
    require(zone in {"America/New_York", "America/Chicago", "UTC"}, "timezone")
    require(re.fullmatch(r"\d{4}-\d\d-\d\d(?:T\d\d:\d\d(?::\d\d)?)?", local), "local_time")
    dt = datetime.fromisoformat(local)
    if len(local) == 10:
        return None
    a = dt.replace(tzinfo=ZoneInfo(zone))
    require(
        a.utcoffset() == a.replace(fold=1).utcoffset()
        and a.astimezone(timezone.utc).astimezone(a.tzinfo).replace(tzinfo=None) == dt,
        "ambiguous or nonexistent local time",
    )
    return number(int(a.timestamp()) * 1000)


def event_id(topic, period):
    string(period, "period", 48)
    if topic in ("FOMC", "POWELL", "MINUTES"):
        require(date.fromisoformat(period).isoformat() == period, "meeting date")
    elif topic == "GDP":
        require(re.fullmatch(r"\d{4}-Q[1-4]", period), "quarter")
    else:
        require(date.fromisoformat(period + "-01").isoformat() == period + "-01", "reference month")
    return f"{topic}:{period}"


def base(topic, period):
    return {
        "topic": topic,
        "period": period,
        "priority": "S" if topic in S else "A",
        "schedules": {},
        "schedule": None,
        "conflict": False,
        "result": None,
    }


def scheduled(item, prev):
    p = item["payload"]
    source = item["source"]
    require(
        set(p)
        <= {
            "local_time",
            "timezone",
            "topic",
            "period",
            "status",
            "uid",
            "sequence",
            "url",
            "published_ms",
            "checked_ms",
        },
        "schedule fields",
    )
    if "sequence" in p:
        require(source == "bls" and p.get("uid"), "BLS calendar revision")
        number(p["sequence"], "calendar sequence", 2**31 - 1)
    zone = p.get("timezone")
    if source == "manual":
        require(p.get("url") and number(p.get("checked_ms")) <= item["recv_ms"], "manual verification")
    else:
        require(
            zone == ("America/Chicago" if source == "fred" else "America/New_York"), "source timezone"
        )
    status = p.get("status", "SCHEDULED")
    require(status in ("SCHEDULED", "POSTPONED", "CANCELED"), "schedule status")
    local = p.get("local_time")
    ts = utc_ms(string(local, "local_time"), zone) if local is not None else None
    require(local or status != "SCHEDULED", "missing date")
    new = {
        "source": source,
        "status": status,
        "local_time": local,
        "timezone": zone,
        "scheduled_ms": ts if status == "SCHEDULED" else None,
    }
    old = prev["schedules"].get(source)
    if (
        old
        and (old.get("scheduled_ms") is not None or old["status"] != "SCHEDULED")
        and ts is None
        and status == "SCHEDULED"
    ):
        return "STALE"
    checked = p.get("checked_ms", p.get("published_ms"))
    if checked is not None:
        number(checked, "schedule verification time")
    if old and checked is not None and checked < old.get("checked_ms", 0):
        return "STALE"
    if old and all(old[k] == v for k, v in new.items()):
        return "DUPLICATE"
    new["receipt_id"] = item["receipt_id"]
    if checked is not None:
        new["checked_ms"] = checked
    prev["schedules"][source] = new
    choices = prev["schedules"].values()
    prev["schedule"] = max(choices, key=lambda x: RANK[x["source"]])
    prev["conflict"] = (
        len(
            {
                (x["status"], x["scheduled_ms"], x["local_time"] if x["scheduled_ms"] is None else None)
                for x in choices
            }
        )
        > 1
    )
    return "CONFLICT" if prev["conflict"] else "SCHEDULE"


def release(item, prev):
    p = item["payload"]
    require(
        set(p)
        <= {
            "topic",
            "period",
            "values",
            "published_ms",
            "url",
            "uid",
            "title",
            "edition",
            "ingested_via",
        },
        "release fields",
    )
    require(item["source"] not in {"fred", "manual"}, "no unofficial actuals")
    published = number(p.get("published_ms"))
    require(published <= item["recv_ms"], "future release")
    if "ingested_via" in p:
        require(
            p["ingested_via"] == "saved_page" and item["source"] == "bls" and p["topic"] == "CPI",
            "import type",
        )
    fields = FIELDS[p["topic"]]
    values = p.get("values")
    require(isinstance(values, dict) and set(values) <= set(fields), "values")
    vals = {k: values.get(k) for k in fields}
    for k, v in vals.items():
        if v is not None:
            require(
                isinstance(v, str) and re.fullmatch(r"-?\d{1,12}(?:\.\d{1,8})?", v), "numeric string"
            )
            if p["topic"] == "NFP":
                require("." not in v, "NFP in persons")
    if p["topic"] == "FOMC" and None not in vals.values():
        require(Decimal(vals["rate_lower"]) <= Decimal(vals["rate_upper"]), "inverted target")
    old = prev["result"]
    edition = p.get("edition")
    if edition is not None:
        string(edition, "edition", 64)
    if old:
        if published < old["published_ms"]:
            return "STALE"
        # Repeated titles and partial updates cannot erase already observed fields.
        vals = {k: v if v is not None else old["values"][k] for k, v in vals.items()}
        if vals == old["values"] and edition == old["edition"]:
            return "DUPLICATE"
    amended = old and any(old["values"][k] is not None and vals[k] != old["values"][k] for k in vals)
    for key in (
        "claim",
        "claim_source",
        "claim_receipt",
        "evidence_uid",
        "reported_ms",
        "occurred_ms",
        "source_available",
    ):
        prev.pop(key, None)
    prev["result"] = {
        "published_ms": published,
        "values": vals,
        "source": item["source"],
        "edition": edition,
        "receipt_id": item["receipt_id"],
        "expected": None,
        "ingested_via": p.get("ingested_via", "feed"),
        "revision": old["revision"] + int(bool(amended) or edition != old["edition"]) if old else 1,
    }
    return ("REVISION" if amended or edition != old["edition"] else "VALUES") if old else "RELEASE"


def _older_than_confirmation(store, eid, item, prior):
    """Only compare the fields actually confirmed by the newer source receipt.

    A title-only repeat must not block later delivery of the missing data table.
    Changes are checked before materializing a fact, never during a snapshot read.
    """
    if not prior or item.get("calendar_order", 1) < 2:
        return False
    p = item["payload"]
    checked = p.get("checked_ms", p.get("published_ms"))
    if checked is None and "sequence" not in p:
        return False
    for seen in store.confirmations(eid, item):
        if "sequence" in p and p["uid"] == seen.get("uid") and p["sequence"] < seen.get("sequence", 0):
            return True
        if checked is None or seen.get("checked_ms", seen.get("published_ms", 0)) <= checked:
            continue
        if item["kind"] == "schedule" or p.get("edition") != seen.get("edition"):
            return True
        if any(
            value is not None
            and value != prior["values"][key]
            and seen["values"].get(key) not in (None, value)
            for key, value in p["values"].items()
        ):
            return True
    return False


def apply(store, item):
    p = item["payload"]
    topic = p.get("topic")
    require(isinstance(topic, str) and topic in OWNERS.get(item["source"], ()), "source/topic")
    eid = event_id(topic, p.get("period"))
    old = store.latest(eid)
    fact = old or base(topic, p["period"])
    result = item["kind"] == "release"
    if not result and fact["result"]:
        scheduled(item, fact)
        return decision("EVIDENCE", "RESULT_ALREADY_RECEIVED", event=eid)
    prior = fact["result"] if result else fact["schedules"].get(item["source"])
    reason = release(item, fact) if result else scheduled(item, fact)
    if reason not in {"STALE", "DUPLICATE"} and _older_than_confirmation(store, eid, item, prior):
        reason = "STALE"
    if reason in {"STALE", "DUPLICATE"}:
        return decision(reason, reason, event=eid)
    mode = "URGENT" if result and topic in S else "NEXT"
    if result and item["recv_ms"] - p["published_ms"] > DAY:
        mode = "LOCAL"
        if old and reason in ("REVISION", "VALUES") and old.get("disposition") != "LOCAL":
            mode = "URGENT" if topic in S else "NEXT"
    if not result and (fact["schedule"]["scheduled_ms"] or item["recv_ms"]) < item["recv_ms"] - DAY:
        mode = "LOCAL"
    return decision("UPDATE" if old else "NEW", reason, event=eid, fact=fact, disposition=mode)


def state(fact, now):
    if fact["result"]:
        values = fact["result"]["values"]
        if values and all(v is None for v in values.values()):
            return "PENDING_VALUES"
        return "REVISED" if fact["result"]["revision"] > 1 else "PUBLISHED"
    if fact["conflict"]:
        return "CONFLICT"
    sched = fact["schedule"]
    if not sched:
        return "UNVERIFIED"
    if sched["status"] != "SCHEDULED":
        return sched["status"]
    if sched["scheduled_ms"] is None:
        return "DATE_ONLY"
    return "COUNTDOWN" if now < sched["scheduled_ms"] else "PENDING_RESULT"
