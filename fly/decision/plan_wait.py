"""Recent accepted flat decisions are historical observations, never instructions."""

import json
from decimal import Decimal

from fly.market.candles import HOUR, MINUTE
from fly.market.model import canonical
from fly.runtime.log_archive import expand
from .history_scope import for_store

# Follow the acknowledged request cursor. Rejected or interrupted calls never
# advance it. Both lookups are indexed even on pre-upgrade paper journals.
_REQUEST = "SELECT payload FROM decision_log WHERE batch=?"
_RESPONSE = """SELECT payload FROM decision_log
               WHERE json_extract(payload,'$.result.command_id')=? AND batch>=?
               ORDER BY batch LIMIT 1"""


def recent(store, facts, *, since_ms=0):
    """At most two distinct WAIT decisions. Never follow text or a rejected reply."""
    previous = facts["previous"]["batch"]
    if not previous or (facts.get("prior") or {}).get("action") != "WAIT":
        return []
    floor, _ = for_store(store, facts["session"])
    waits = []
    # Each final answer can be preceded by one internal trial.
    for _ in range(4):
        batch = previous
        if not batch or batch < floor:
            break
        row = store.db.execute(_REQUEST, (batch,)).fetchone()
        if not row:
            break
        request = json.loads(expand(row[0]))
        if "request_id" not in request:
            break
        frame = request["frame"]
        origin = frame.get("attribution", {})
        if (origin.get("session") != facts["session"] or origin.get("trader") != facts["protocol"]["strategy"]
                or not frame.get("proposal_id") or origin.get("purpose") not in ("PLAN", "CLOSE", "SUPPLEMENT")):
            break
        row = store.db.execute(_RESPONSE, (request["request_id"], batch)).fetchone()
        if not row:
            break
        record = json.loads(expand(row[0]))
        result = record["result"]
        planning = record.get("planning", {})
        if (result["outcome"] != "ACCEPTED" or planning.get("id") != frame["proposal_id"]
                or planning["received_ms"] > facts["now"]):
            break
        previous = frame["previous"]["batch"]
        if origin["purpose"] == "CLOSE" or "STARTUP" in request["wake"]["reasons"]:
            previous = 0
        if planning.get("status") == "SUPPLEMENT":
            continue
        if (planning.get("status") != "WAIT" or result["action"] != "WAIT"
                or not since_ms <= result["snapshot_ms"] < facts["now"]):
            break
        proposal = planning["proposal"]
        why = proposal["why"]
        if len(why) > 360:
            why = why[:180] + "…[中间省略]…" + why[-180:]
        elif waits and waits[0]["why"] == why:
            why = "与最近一次理由相同"
        item = dict(at_ms=result["snapshot_ms"], why=why)
        # Historical free-text waits have no evidence of a particular intent.
        if intent := planning.get("intent"):
            item["intent"] = intent
            if intent == "PASS":
                item.update({key: proposal[key] for key in ("method", "direction", "blocker", "change")})
        if "await_close" in proposal:
            item["await_close"] = proposal["await_close"]
        if "OPEN" not in frame["actions"]:
            item["open_allowed"] = False
        waits.append(item)
        if len(waits) == 2:
            break
    return waits


def _range(candles, at, now):
    # Exclude the partial bars straddling both cuts. Do not turn a missing
    # interval, or a bar spanning two prices, into an inferred trading path.
    step = 5 * MINUTE
    end = now // step * step
    # Count back from the last completed bar. A late scheduler tick must
    # not discard the oldest complete bar of an otherwise aligned hour.
    first = max((at + step - 1) // step * step, end - HOUR)
    if first >= end:
        return ""
    bars = {row[0]: row for row in candles.closed_rows("1m", first, end)}
    path = []
    for start in range(first, end, step):
        # Preserve the order of separate bars, never the order of their extrema.
        parts = [bars.get(t) for t in range(start, start + step, MINUTE)]
        minute = (start + step) // MINUTE % 60
        if None in parts:
            path.append(f"{minute:02d}=?")
            continue
        high = max(Decimal(bar[2]) for bar in parts)
        low = min(Decimal(bar[3]) for bar in parts)
        path.append(f"{minute:02d}={high:f}/{low:f}/{parts[-1][4]}")
    if len(bars) != (end - first) // MINUTE:
        summary = f"等待后HL已收5m区间[{first},{end}) 有缺测，缺段不能推断是否触价。"
    else:
        low = min(Decimal(bar[3]) for bar in bars.values())
        high = max(Decimal(bar[2]) for bar in bars.values())
        summary = f"等待后HL完整5m区间[{first},{end}) 低/高/末收={low:f}/{high:f}/{bars[end - MINUTE][4]}。"
    if first > at:
        summary += "快照至区间起点未覆盖。"
    # The closing minute labels identify 15m and hourly boundaries without
    # giving the planner individual minute prints or new executable anchors.
    return (summary + "依次5m收盘分钟=高/低/收（?缺测） "
            + " ".join(path) + "。同根内先后未知，不能证明成交。")


def lines(waits, live, now):
    if not waits:
        return []
    result = ["空仓等待记录（最新在前，仅供核对，无授权）" + canonical(waits)]
    if live is not None and (summary := _range(live.venues["hl"].candles, waits[0]["at_ms"], now)):
        result.append(summary)
    return result
