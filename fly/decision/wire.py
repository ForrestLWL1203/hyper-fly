"""Decode one v2 reply before the server binds any IDs, versions or deadlines."""

import re

from fly.market.reviews import STRATEGY_WATCH_METRICS, WATCH_CHECKS, idle_price, validate_watch
from fly.model import MANAGEMENT_FIELDS, check, validate_entry_trigger, validate_management
from fly.precision import decimal, positive
from fly.strategies import STRATEGIES
from .response import inspect_reply
from .ranges import validate_range


STYLE_USES = ("APPLIED", "SKIPPED", "NA")
TREND_PERIODS = ("1h", "4h", "12h", "1d")
# Keep short-horizon evidence readable for existing positions and replays.
BASIS_PERIODS = ("10s", "1m", "5m", "15m", *TREND_PERIODS)
ENTRY_REFERENCES = ("basis_tf", "horizon_min")
ENTRY_NOTES = ("why", "invalid_if", *ENTRY_REFERENCES)
_TRADES = {"OPEN", "ADD", "REDUCE", "CLOSE"}
_LEG = {"qty", "limit_px", "execution", "rest_ttl_ms", "on_expiry"}
_NON_TEXT = (
    "tool",
    "tool_call",
    "tool_calls",
    "tool_call_id",
    "function",
    "function_call",
    "refusal",
)
_UNSAFE = re.compile(
    r"sk-[A-Za-z0-9_-]{12,}|(?:AKIA|ASIA)[A-Z0-9]{16}|-----BEGIN [^-]*PRIVATE KEY"
    r"|\bbearer\s+\S+|(?:api[_-]?key|password|secret|access[_-]?token)\s*[:=]\s*\S+"
    r"|<\||</?(?:system|assistant|user|tool)\b|\x60{3}",
    re.IGNORECASE,
)


def _fields(obj, allowed):
    # fly.model.keys includes the unexpected key in its exception. Wire errors
    # can be logged and must never quote any part of the provider payload.
    check(isinstance(obj, dict) and obj.keys() <= allowed, "INVALID_FIELDS")


def valid_entry_reference(key, value):
    """Only evidence. Neither field schedules a wake, a fill, or a forced exit."""
    if key == "basis_tf":
        return value in BASIS_PERIODS
    return key == "horizon_min" and type(value) is int and 0 < value <= (2**63 - 1) // 60_000


def _trade_fields(obj, allowed, item):
    protected = bool(item.get("strategy"))
    execution_plan = item.get("execution_plan") == 1
    if obj["action"] == "OPEN":
        allowed.update(("direction", "plan", "invalid_if", *ENTRY_REFERENCES))
        if "trigger" in obj:
            check(obj.get("execution") == "IOC" and not {
                "legs", "watch", "replaces_order_id", "rest_ttl_ms", "on_expiry",
            }.intersection(obj), "INVALID_ENTRY_TRIGGER")
            try:
                validate_entry_trigger(obj["trigger"])
            except (TypeError, ValueError):
                raise ValueError("INVALID_ENTRY_TRIGGER") from None
            allowed.add("trigger")
        # Invalid optional evidence is unknown. Never infer it from next_min or
        # reconstruct it from an untrusted explanation.
        for key in ENTRY_REFERENCES:
            if key in obj and not valid_entry_reference(key, obj[key]):
                obj.pop(key)
        plan = obj["plan"]
        fields = {"allow_adverse_add", "max_added_qty", "take_profit"}
        if protected and execution_plan:
            fields.add("take_profits")
            if "take_profits" in plan:
                targets = plan["take_profits"]
                check("take_profit" not in plan and targets, "INVALID_TAKE_PROFIT")
                if isinstance(targets, dict):
                    validate_range(item, "TP", targets)
                else:
                    check(isinstance(targets, list), "INVALID_TAKE_PROFIT")
                    for t in targets:
                        _fields(t, {"qty", "limit_px", "rest_ttl_ms"})
        if protected:
            fields.update(("stop_mark_px", "risk_usd"))
            positive(plan.get("stop_mark_px"), "INVALID_STOP")
            positive(plan.get("risk_usd"), "INVALID_RISK")
        _fields(plan, fields)
        if "take_profit" in plan:
            _fields(plan["take_profit"], {"limit_px", "rest_ttl_ms"})
    elif protected and obj["action"] == "ADD":
        # These apply to the whole round, never one leg of a batch.
        allowed.update(("stop_mark_px", "min_profit_usd"))
        if "stop_mark_px" in obj:
            positive(obj["stop_mark_px"], "INVALID_STOP")
        if "min_profit_usd" in obj:
            positive(obj["min_profit_usd"], "INVALID_MIN_PROFIT")
    if "legs" in obj:
        allowed.add("legs")
        if isinstance(obj["legs"], dict):
            validate_range(item, obj["action"], obj["legs"])
            return
        for leg in obj["legs"]:
            _fields(leg, _LEG)
    else:
        allowed.update(_LEG, {"replaces_order_id"})
    for leg in obj.get("legs", (obj,)):
        if "on_expiry" in leg:
            _fields(leg["on_expiry"], {"action", "limit_px", "until_ms"})


def _watch(conditions, *, idle, explicit=False):
    check(isinstance(conditions, list) and len(conditions) <= 64, "INVALID_WATCH")
    for i, condition in enumerate(conditions, 1):
        check(isinstance(condition, dict) and "id" not in condition, "INVALID_WATCH")
        condition["id"] = f"w{i}"
        if explicit and ("direction" not in condition or not isinstance(condition.get("check"), str)
                         or condition["check"] not in WATCH_CHECKS):
            # An incomplete advisory must not turn a valid WAIT into a paid retry.
            condition.pop("check", None)
    try:
        # The caller owns the lifetime. The wire format has no watch deadline.
        validate_watch({"conditions": conditions}, now=0, idle=idle, allow_check=explicit)
    except (ValueError, TypeError):
        raise ValueError("INVALID_WATCH") from None


def _entry_reviews(obj, reviewed):
    """Keep independent, actionable reviews. Never infer a path or an order."""
    def key(w):
        return w.get("direction"), w["metric"], w.get("check")

    # Two opposing single levels for the same question could mean an OR
    # or a sequence. Only the model can authorize the intended ordering.
    singles = {(key(w), w["operator"]) for w in obj["watch"] if "then" not in w}
    accepted, skipped = [], {}
    for w in obj["watch"]:
        opposite = "<=" if w["operator"] == ">=" else ">="
        if "check" not in w:
            reason = "incomplete"
        elif w["direction"] in reviewed:
            reason = "reviewed"
        elif "then" not in w and (key(w), opposite) in singles:
            reason = "split"
        else:
            accepted.append(w)
            continue
        skipped[reason] = skipped.get(reason, 0) + 1
    obj["watch"] = accepted
    if skipped:
        obj["watch_skipped"] = skipped


def decode(choice, item) -> dict:
    """Validate a trade reply, dropping invalid or unsolicited advisory fields."""
    check(isinstance(choice, dict) and isinstance(item, dict), "INVALID_MESSAGE")
    check(item.get("strategy") in (None, *STRATEGIES), "INVALID_STRATEGY")
    message = choice.get("message")
    check(message is None or isinstance(message, dict), "INVALID_MESSAGE")
    check((message or {}).get("role", "assistant") == "assistant", "INVALID_MESSAGE")
    for envelope in (choice, message or {}):
        check(all(envelope.get(key) is None for key in _NON_TEXT), "INVALID_MESSAGE")
    try:
        status, obj = inspect_reply(item, choice)
    except (AttributeError, KeyError, TypeError, RecursionError, OverflowError):
        raise ValueError("INVALID_MESSAGE") from None
    check(status == "CANDIDATE", status)
    check(isinstance(obj.get("id"), str) and obj["id"].strip(), "WRONG_ID")
    action = obj["action"]
    # Optional self-report for later review. A malformed value carries no
    # evidence and must never block a valid order or be echoed into the ledger.
    if obj.get("style_use") not in STYLE_USES:
        obj.pop("style_use", None)
    if not item.get("review_gate") or obj.get("review_vote") not in ("SKIP", "REVIEW"):
        obj.pop("review_vote", None)
    allowed = {"id", "action", "why", "next_min", "watch", "style_use", "review_vote"}
    if item.get("held"):
        allowed.add("plan_state")
    if action != "WAIT":
        allowed.add("ttl_ms")
    if action == "WAIT":
        allowed.add("review")
    elif action == "CANCEL":
        allowed.update(("order_id", "review_after_cancel"))
        check(type(obj.get("review_after_cancel", False)) is bool, "INVALID_CANCEL_WATCH")
    elif action == "PROTECT":
        allowed.add("stop_mark_px")
        positive(obj.get("stop_mark_px"), "INVALID_STOP")
    elif action == "MANAGE":
        check(item.get("strategy") and item.get("execution_plan") == 1, "NOT_ALLOWED")
        if "trim" in obj:
            check(item.get("held") and item.get("defensive_trim") == 1, "NOT_ALLOWED")
        allowed.update(MANAGEMENT_FIELDS.split())
        try:
            validate_management(obj, range_validator=lambda kind, spec: validate_range(item, kind, spec))
        except ValueError as exc:
            raise ValueError(str(exc).partition(":")[0]) from None
    elif action in _TRADES:
        _trade_fields(obj, allowed, item)
    else:
        raise ValueError("NOT_ALLOWED")
    _fields(obj, allowed)
    for field in ("order_id", "replaces_order_id"):
        if field in obj:
            name = obj[field]
            check(isinstance(name, str) and name.strip() and name.isprintable(), "INVALID_ORDER")
    for field in ("why", "review", "invalid_if"):
        if field in obj:
            text = obj[field]
            check(
                len(text) <= 240 and text.isprintable() and not _UNSAFE.search(text), "INVALID_TEXT"
            )
    if "watch" in obj:
        policy = (item.get("idle_wait") or {}) if action == "WAIT" and not item.get("held") else {}
        idle = policy.get("price_path") in (1, 2)
        explicit = policy.get("price_path") == 2
        _watch(obj["watch"], idle=idle, explicit=explicit)
        if idle:
            obj["watch"] = [w for w in obj["watch"] if idle_price(w) and decimal(w["value"]) > 0]
            if explicit:
                _entry_reviews(obj, policy.get("reviewed", ()))
        elif item.get("strategy"):
            # A removed optional reminder cannot invalidate a protective exit.
            # Never reinterpret a one-minute threshold as a five-minute one.
            obj["watch"] = [w for w in obj["watch"] if w["metric"] in STRATEGY_WATCH_METRICS]
    return obj
