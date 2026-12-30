"""Provider envelope checks for measurement. Does not validate or authorize orders."""

from decimal import Decimal

from fly.model import check, integer
from fly.replay import load_json


def output_limit(
    input_estimate,
    *,
    context_tokens,
    output_tokens,
    remaining=None,
    input_per_million=None,
    output_per_million=None,
):
    """Compute the available completion space, optionally reserving uncached input.

    All prices and the unreserved budget must use the same currency. The
    provider's model limits and the request's current budget are independent.
    """
    prompt = integer(input_estimate)
    space = min(integer(context_tokens, minimum=1) - prompt, integer(output_tokens, minimum=1))
    if remaining is not None:
        for x in (remaining, input_per_million, output_per_million):
            check(isinstance(x, Decimal) and x.is_finite() and x >= 0, "INVALID_BUDGET")
        check(output_per_million > 0, "INVALID_OUTPUT_PRICE")
        budget = remaining * 1_000_000 - prompt * input_per_million
        space = min(space, int(budget // output_per_million))
    return max(space, 0)


def effective_ttl_ms(item, proposal):
    """Resolve command authorization from the frozen snapshot, never from receipt time."""
    cap = item.get("default_ttl_ms") if item.get("strategy") else None
    ttl = proposal.get("ttl_ms", cap)
    if type(ttl) is not int or ttl <= 0:
        return None
    if cap is None:
        # Legacy requests require an explicit TTL and never advertised a cap.
        return ttl
    if type(cap) is not int or not 0 < cap < 2**63 or ttl >= 2**63:
        return None
    return min(ttl, cap)


def inspect_reply(item, choice, *, expired=False):
    """Reject truncation even if its prefix looks valid. No fallback decision."""
    if expired:
        return "STALE", None
    if choice.get("finish_reason") != "stop":
        return ("TRUNCATED" if choice.get("finish_reason") == "length" else "NOT_COMPLETE"), None
    text = (choice.get("message") or {}).get("content")
    if not isinstance(text, str) or not text.strip():
        return "EMPTY", None
    try:
        obj = load_json(text)
    except (ValueError, RecursionError):
        return "NOT_JSON", None
    if not isinstance(obj, dict) or obj.get("id") != item["id"]:
        return "WRONG_ID", None
    action = obj.get("action")
    if not isinstance(action, str) or action not in item["actions"] or item.get("blocked"):
        return "NOT_ALLOWED", None
    if "trigger" in obj and not (
        action == "OPEN" and item.get("strategy") and item.get("execution_plan") == 1
        and item.get("single_entry") and item.get("held") is False and item.get("entry_trigger") == 1
    ):
        return "NOT_ALLOWED", None
    if item.get("held") and obj.get("plan_state") not in ("valid", "invalid", "unknown"):
        return "MISSING_PLAN_STATE", None
    idle = item.get("idle_wait") if action == "WAIT" and not item.get("held") else None
    timer = idle or item
    if "next_min" not in obj and "default_minutes" in timer:
        obj["next_min"] = timer["default_minutes"]
    delay = obj.get("next_min")
    # A legacy short WAIT is harmless; retain its watch and record the actual
    # longer reservation. Never stretch the review window for a trade action.
    if idle and type(delay) is int and item.get("min_minutes", 3) <= delay < idle["min_minutes"]:
        obj["next_min"] = delay = idle["min_minutes"]
    if type(delay) is not int or not timer.get("min_minutes", 3) <= delay <= timer.get(
        "max_minutes", 15
    ):
        return "INVALID_NEXT_MIN", None
    required = ["why"]
    if action == "WAIT":
        required.append("review")
    if action == "OPEN":
        required.append("invalid_if")
    if any(not isinstance(obj.get(k), str) or not obj[k].strip() for k in required):
        return "MISSING_TEXT", None
    if action != "WAIT":
        ttl = effective_ttl_ms(item, obj)
        if ttl is None:
            return "MISSING_TTL", None
        obj["ttl_ms"] = ttl
    if action == "CANCEL" and not obj.get("order_id"):
        return "MISSING_ORDER", None
    if action == "PROTECT":
        if not item.get("strategy") or not item.get("held"):
            return "NOT_ALLOWED", None
        if not isinstance(obj.get("stop_mark_px"), str):
            return "MISSING_STOP", None
    if action in ("OPEN", "ADD", "REDUCE", "CLOSE"):
        if action == "OPEN" and (
            obj.get("direction") not in ("LONG", "SHORT") or not isinstance(obj.get("plan"), dict)
        ):
            return "MISSING_OPEN", None
        if action == "OPEN" and item.get("strategy"):
            if not isinstance(obj["plan"].get("stop_mark_px"), str):
                return "MISSING_STOP", None
            if not isinstance(obj["plan"].get("risk_usd"), str):
                return "MISSING_RISK", None
        legs = obj.get("legs", [obj])
        if action == "OPEN" and item.get("single_entry") and (
            not isinstance(legs, list) or len(legs) != 1
        ):
            return "SINGLE_ENTRY_REQUIRED", None
        if isinstance(legs, dict) and action in ("ADD", "REDUCE") and item.get("range_plan"):
            # Compact leg objects are strictly validated by wire.decode. A list
            # is always explicit and may not contain nested ranges.
            return "CANDIDATE", obj
        executions = (
            ("IOC", "ALO", "GTC")
            if item.get("strategy") and item.get("execution_plan") == 1
            else ("IOC", "ALO")
        )
        if (
            not isinstance(legs, list)
            or not legs
            or any(
                not isinstance(leg, dict)
                or leg.get("execution") not in executions
                or not all(isinstance(leg.get(k), str) for k in ("qty", "limit_px"))
                or (leg.get("execution") in ("ALO", "GTC") and type(leg.get("rest_ttl_ms")) is not int)
                for leg in legs
            )
        ):
            return "MISSING_LEG", None
    return "CANDIDATE", obj
