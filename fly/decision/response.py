"""Provider envelope checks for measurement. Does not validate or authorize orders."""

from decimal import Decimal
import json
import re

from fly.model import check, integer
from fly.replay import _invalid_number, _pairs, load_json
from .field_issue import leg_issue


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


def direct_exit(item, obj):
    """The relaxed metadata rules never apply to a ladder, replacement or partial exit."""
    return bool(
        item.get("market_close") == 1 and item.get("held") and item.get("strategy")
        and obj.get("action") == "CLOSE" and obj.get("execution") in ("IOC", "MARKET")
        and "legs" not in obj and "replaces_order_id" not in obj
    )


def _held_timer(item):
    return (item.get("held_wait_timer") == 1 and item.get("held") is True
            and item.get("strategy") and item.get("execution_plan") == 1
            and "default_minutes" in item)


class _TimerLiteral(str):
    """Tag a JSON decimal without converting it to a price or quantity string."""


class _ProposalDecimal(str):
    """Original JSON number token, never a binary floating-point value."""


# None denotes one actual array index, never a key supplied by the model.
_PROPOSAL_PRICES = {
    ("limit_px",), ("stop_mark_px",), ("targets", None, "limit_px"),
    ("trigger", "value"), ("trigger", "zone", None), ("trigger", "then", None),
    ("adds", None, "limit_px"), ("adds", None, "at_px"), ("adds", None, "stop_mark_px"),
    ("adds", None, "targets", None, "limit_px"),
}
_PROPOSAL_SIZES = {("qty",), ("adds", None, "qty")}


def proposal_json(text):
    """Read proposal.1 amounts losslessly. The ledger and sealed commands stay strict."""
    obj = json.loads(text, object_pairs_hook=_pairs, parse_float=_ProposalDecimal,
                     parse_constant=_invalid_number)
    plan = isinstance(obj, dict) and obj.get("action") in ("OPEN", "PREVIEW")

    def normalize(value, path):
        if isinstance(value, dict):
            for name, child in value.items():
                value[name] = normalize(child, (*path, name))
        elif isinstance(value, list):
            for i, child in enumerate(value):
                value[i] = normalize(child, (*path, None))
        elif isinstance(value, _ProposalDecimal):
            if (not plan or (path not in _PROPOSAL_PRICES and path not in _PROPOSAL_SIZES)
                    or "e" in value.lower()):
                _invalid_number(value)
            return str(value)
        elif plan and type(value) is int and path in _PROPOSAL_PRICES:
            return str(value)
        return value

    return normalize(obj, ())


def reply_json(item, text):
    """Decode only the numeric slots allowed by the active request protocol."""
    if item.get("proposal_id"):
        return proposal_json(text)
    if not (_held_timer(item) or item.get("management")):
        return load_json(text)
    literals = []

    def number(value):
        if literals:
            _invalid_number(value)
        literals.append(_TimerLiteral(value))
        return literals[0]

    obj = json.loads(text, object_pairs_hook=_pairs, parse_float=number, parse_constant=_invalid_number)
    if literals and not (isinstance(obj, dict) and obj.get("action") == "WAIT"
                         and obj.get("next_min") is literals[0]):
        _invalid_number(literals[0])
    return obj


def _wait_minutes(item, obj, note):
    """Repair scheduling metadata only. The rest of the WAIT must still validate."""
    value = obj.get("next_min")
    if isinstance(value, (list, dict)):
        return  # Never hide a nested payload inside a timer.
    kind = "decimal" if isinstance(value, _TimerLiteral) else type(value).__name__
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}(?:\.0+)?", value.strip()):
        value = int(value.strip().split(".")[0])
    if type(value) is int and value > 0:
        minutes = min(item["max_minutes"], max(item["min_minutes"], value))
        if minutes == value and kind == "int":
            return
        reason = "clamped" if minutes != value else "converted"
    else:
        minutes = item["default_minutes"]
        reason = "default" if "next_min" in obj else "missing"
    obj["next_min"] = minutes
    if note is not None:
        note.update(reason=reason, received=kind, minutes=minutes)


def inspect_reply(item, choice, *, expired=False, exit_defaults=None, timer_note=None):
    """Reject truncation even if its prefix looks valid. No fallback decision."""
    if expired:
        return "STALE", None
    if choice.get("finish_reason") != "stop":
        return ("TRUNCATED" if choice.get("finish_reason") == "length" else "NOT_COMPLETE"), None
    text = (choice.get("message") or {}).get("content")
    if not isinstance(text, str) or not text.strip():
        return "EMPTY", None
    try:
        obj = reply_json(item, text)
    except (ValueError, RecursionError):
        return "NOT_JSON", None
    expected = item.get("proposal_id") or item["id"]
    if not isinstance(obj, dict) or obj.get("id") != expected:
        return "WRONG_ID", None
    action = obj.get("action")
    if not isinstance(action, str) or action not in item["actions"] or item.get("blocked"):
        return "NOT_ALLOWED", None
    if item.get("proposal_id"):
        # The actor binds the full proposal to the original cut, including a
        # possible correction. The gateway only needs envelope and expiry.
        if action != "WAIT" and (type(obj.get("ttl_ms")) is not int or obj["ttl_ms"] <= 0):
            return "MISSING_TTL", None
        return "CANDIDATE", obj
    if item.get("management"):
        # A valid reduction or exit must not be lost to obsolete reminders.
        # These fields have no scheduling authority in a managed round.
        obj.pop("watch", None)
        obj.pop("next_min", None)
        if action == "CANCEL":
            obj.pop("review_after_cancel", None)
    if "trigger" in obj and not (
        action == "OPEN" and item.get("strategy") and item.get("execution_plan") == 1
        and item.get("single_entry") and item.get("held") is False and item.get("entry_trigger") == 1
    ):
        return "NOT_ALLOWED", None
    immediate = direct_exit(item, obj)
    if immediate and "plan_state" not in obj:
        obj["plan_state"] = "unknown"
        if exit_defaults is not None:
            exit_defaults.append("plan_state")
    if item.get("held") and obj.get("plan_state") not in ("valid", "invalid", "unknown"):
        return "MISSING_PLAN_STATE", None
    idle = item.get("idle_wait") if action == "WAIT" and not item.get("held") else None
    timer = idle or item
    if action == "WAIT" and _held_timer(item):
        _wait_minutes(item, obj, timer_note)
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
        if not immediate or type(delay) is not int or "default_minutes" not in timer:
            return "INVALID_NEXT_MIN", None
        obj["next_min"] = timer["default_minutes"]
        if exit_defaults is not None:
            exit_defaults.append("next_min")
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
    if immediate and obj["execution"] == "MARKET":
        # No implicit price or size authorization. wire.decode checks the exact field set.
        return "CANDIDATE", obj
    if action in ("OPEN", "ADD", "REDUCE", "CLOSE"):
        if action == "OPEN" and (
            obj.get("direction") not in ("LONG", "SHORT") or not isinstance(obj.get("plan"), dict)
        ):
            return "MISSING_OPEN", None
        if action == "OPEN" and item.get("strategy"):
            if not isinstance(obj["plan"].get("stop_mark_px"), str):
                return "MISSING_STOP", None
            if item.get("program_budget") != 1 and not isinstance(obj["plan"].get("risk_usd"), str):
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
        position_exit = (action in ("REDUCE", "CLOSE") and item.get("position_targets") == 1
                         and item.get("held") and item.get("strategy"))
        if leg_issue(obj, executions, position_exit=position_exit):
            return "MISSING_LEG", None
    return "CANDIDATE", obj
