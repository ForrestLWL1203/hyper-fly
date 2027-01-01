"""Decode one v2 reply before the server binds any IDs, versions or deadlines."""

from collections import Counter
import re

from fly.market.model import canonical
from fly.market.reviews import STRATEGY_WATCH_METRICS, WATCH_CHECKS, idle_price, validate_watch
from fly.model import MANAGEMENT_FIELDS, NestedFieldError, check, validate_entry_trigger, validate_management
from fly.precision import decimal, positive
from fly.strategies import STRATEGIES
from .field_issue import FieldError, check_fields, nested_error
from .mandate_management import continuation
from .response import direct_exit, inspect_reply
from .ranges import validate_range


STYLE_USES = ("APPLIED", "SKIPPED", "NA")
TREND_PERIODS = ("1h", "4h", "8h", "12h", "1d")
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
_SECRET_KEY = re.compile(r'"(?:api[_-]?key|password|secret|access[_-]?token)"\s*:', re.IGNORECASE)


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
        if (item.get("idle_wait") or {}).get("timer_only") and "watch" in obj:
            # A misplaced entry condition must never become an immediate buy.
            raise FieldError("INVALID_ENTRY_TRIGGER", "conflict", "watch")
        if (limit := item.get("max_leverage")) is not None:
            check(protected and type(limit) is int and limit > 0, "INVALID_PERMISSIONS")
            allowed.add("leverage")
            retry = (item.get("idle_wait") or {}).get("retry")
            if retry and retry["direction"] == obj.get("direction"):
                # On a same-side retry leverage belongs to the original
                # mandate. A stale echoed integer is audited at binding.
                obj.setdefault("leverage", retry["leverage"])
            if "leverage" not in obj:
                raise FieldError("INVALID_FIELDS", "missing", "leverage")
            if type(obj["leverage"]) is not int:
                raise FieldError("INVALID_FIELDS", "integer", "leverage")
            if not 1 <= obj["leverage"] <= limit:
                raise FieldError("INVALID_FIELDS", "range", "leverage")
        if "trigger" in obj:
            if obj.get("execution") != "IOC":
                raise FieldError("INVALID_ENTRY_TRIGGER", "conflict", "execution")
            for field in ("legs", "watch", "replaces_order_id", "rest_ttl_ms", "on_expiry"):
                if field in obj:
                    raise FieldError("INVALID_ENTRY_TRIGGER", "conflict", field)
            try:
                validate_entry_trigger(obj["trigger"])
            except (TypeError, ValueError) as exc:
                raise nested_error(exc, "trigger", code="INVALID_ENTRY_TRIGGER") from None
            if "min_flow_pct" in obj["trigger"] and (item.get("idle_wait") or {}).get("setup_rules") != 1:
                raise FieldError("INVALID_ENTRY_TRIGGER", "conflict", "trigger.min_flow_pct")
            if "zone" in obj["trigger"] and not (item.get("idle_wait") or {}).get("timer_only"):
                raise FieldError("INVALID_ENTRY_TRIGGER", "conflict", "trigger.zone")
            allowed.add("trigger")
        # Invalid optional evidence is unknown. Never infer it from next_min or
        # reconstruct it from an untrusted explanation.
        for key in ENTRY_REFERENCES:
            if key in obj and not valid_entry_reference(key, obj[key]):
                obj.pop(key)
        plan = obj["plan"]
        # Do not silently stretch an explicitly timed authorization. An old
        # decision cut uses the old fields, a new one accepts lifetime TPs only.
        target_fields = {"limit_px"}
        if item.get("position_targets") != 1:
            target_fields.add("rest_ttl_ms")
        fields = {"take_profit"}
        if not item.get("dynamic_add"):
            fields.update(("allow_adverse_add", "max_added_qty"))
        if protected and execution_plan:
            fields.add("take_profits")
            if "take_profits" in plan:
                targets = plan["take_profits"]
                if "take_profit" in plan:
                    raise FieldError("INVALID_TAKE_PROFIT", "conflict", "plan.take_profits")
                if not isinstance(targets, (list, dict)) or not targets:
                    raise FieldError("INVALID_TAKE_PROFIT", "invalid", "plan.take_profits")
                if isinstance(targets, dict):
                    validate_range(item, "TP", targets, path="plan.take_profits")
                else:
                    for index, t in enumerate(targets):
                        check_fields(t, target_fields | {"qty"}, f"plan.take_profits.{index}", exact=True)
        if protected:
            fields.add("stop_mark_px")
            positive(plan.get("stop_mark_px"), "INVALID_STOP")
            if item.get("program_budget") != 1:
                # Historical requests explicitly delegated the round budget.
                fields.add("risk_usd")
                positive(plan.get("risk_usd"), "INVALID_RISK")
        check_fields(plan, fields, "plan")
        if "take_profit" in plan:
            check_fields(plan["take_profit"], target_fields, "plan.take_profit", exact=True)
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
        for index, leg in enumerate(obj["legs"]):
            check_fields(leg, _LEG, f"legs.{index}")
    else:
        allowed.update(_LEG, {"replaces_order_id"})
    for index, leg in enumerate(obj.get("legs", (obj,))):
        if "on_expiry" in leg:
            prefix = f"legs.{index}." if "legs" in obj else ""
            check_fields(leg["on_expiry"], {"action", "limit_px", "until_ms"}, prefix + "on_expiry")


def _watch(conditions, *, idle):
    check(isinstance(conditions, list) and len(conditions) <= 64, "INVALID_WATCH")
    for i, condition in enumerate(conditions, 1):
        check(isinstance(condition, dict) and "id" not in condition, "INVALID_WATCH")
        condition["id"] = f"w{i}"
    try:
        # The caller owns the lifetime. The wire format has no watch deadline.
        validate_watch({"conditions": conditions}, now=0, idle=idle)
    except (ValueError, TypeError):
        raise ValueError("INVALID_WATCH") from None


def _review_problem(w):
    """Return only a fixed diagnostic, never a model field or exception text."""
    if (w.get("direction") not in ("LONG", "SHORT") or not isinstance(w.get("check"), str)
            or w["check"] not in WATCH_CHECKS):
        return "incomplete"
    if not {"metric", "operator", "value"} <= w.keys():
        return "missing"
    if w.get("venue", "hl") != "hl" or w["metric"] not in ("price", "mid", "mark"):
        return "source"
    if w["operator"] not in (">=", "<="):
        return "operator"
    try:
        validate_watch({"conditions": [w]}, now=0, idle=True, allow_check=True)
    except (TypeError, ValueError) as error:
        code = str(error).partition(":")[0]
        if code == "UNKNOWN_FIELD":
            return "extra"
        if code == "INVALID_WATCH_PATH":
            return "path"
        if code in ("INVALID_DECIMAL", "MUST_BE_POSITIVE", "UNSUPPORTED_WATCH"):
            return "price"
        return "format"


def _entry_reviews(obj, policy):
    """Only for idle WAIT. Isolate malformed reminders, never salvage a partial path."""
    conditions = obj["watch"]
    if not isinstance(conditions, list) or len(conditions) > 64:
        obj["watch"] = []
        obj["watch_skipped"] = {"format": 1}
        return
    skipped, valid = Counter(), []
    for i, candidate in enumerate(conditions, 1):
        if not isinstance(candidate, dict):
            skipped["format"] += 1
            continue
        if "id" in candidate or ("setup" in candidate and policy.get("setup_rules") != 1):
            skipped["extra"] += 1
            continue
        w = dict(candidate, id=f"w{i}")
        if reason := _review_problem(w):
            skipped[reason] += 1
        elif "setup" in w and any(_UNSAFE.search(w["setup"][k]) for k in ("confirm", "invalid_if")):
            skipped["format"] += 1
        elif w["direction"] in policy.get("reviewed", ()):
            skipped["reviewed"] += 1
        else:
            valid.append(w)

    def key(w):
        return w["direction"], w["metric"], w["check"]

    def path(w):
        return tuple(decimal(px) for px in (w["value"], *w.get("then", ())))

    # A second watch on the first leg of the same question would wake the
    # model before the requested reversal. Compare exact prices, never prose.
    prefixes = set()
    if policy.get("path_rules") == 1:
        for w in valid:
            if "then" in w:
                prices = path(w)
                prefixes.update((key(w), w["operator"], prices[:n]) for n in range(1, len(prices)))

    # Two opposing single levels for the same question could mean an OR
    # or a sequence. Only the model can authorize the intended ordering.
    singles = {(key(w), w["operator"]) for w in valid if "then" not in w}
    accepted = []
    for w in valid:
        opposite = "<=" if w["operator"] == ">=" else ">="
        if (("then" not in w and (key(w), opposite) in singles)
                or (prefixes and (key(w), w["operator"], path(w)) in prefixes)):
            skipped["split"] += 1
        else:
            accepted.append(w)
    obj["watch"] = accepted
    if skipped:
        obj["watch_skipped"] = dict(skipped)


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
        exit_defaults = []
        timer_note = {}
        status, obj = inspect_reply(item, choice, exit_defaults=exit_defaults, timer_note=timer_note)
    except (AttributeError, KeyError, TypeError, RecursionError, OverflowError):
        raise ValueError("INVALID_MESSAGE") from None
    check(status == "CANDIDATE", status)
    check(isinstance(obj.get("id"), str) and obj["id"].strip(), "WRONG_ID")
    action = obj["action"]
    if item.get("proposal_id"):
        raw = canonical(obj)
        check(not _UNSAFE.search(raw) and not _SECRET_KEY.search(raw), "INVALID_TEXT")
        # Never let an unvalidated draft masquerade as a decoded order.
        return {k: obj[k] for k in ("id", "action", "ttl_ms") if k in obj}
    immediate = direct_exit(item, obj)
    # Optional self-report for later review. A malformed value carries no
    # evidence and must never block a valid order or be echoed into the ledger.
    if obj.get("style_use") not in STYLE_USES:
        obj.pop("style_use", None)
    if not item.get("review_gate") or obj.get("review_vote") not in ("SKIP", "REVIEW"):
        obj.pop("review_vote", None)
    allowed = {"id", "action", "why", "next_min", "watch", "style_use", "review_vote"}
    if item.get("held"):
        allowed.add("plan_state")
    managed = item.get("management")
    if managed and managed["reason"] == "HORIZON":
        allowed.add("continuation")
    if immediate:
        allowed.add("review")
    if action != "WAIT":
        allowed.add("ttl_ms")
    if action == "WAIT":
        allowed.add("review")
        # Only a fresh idle WAIT may discard well-formed, non-executable
        # horizon annotations. Never drop an order field, condition or TTL.
        idle = item.get("idle_wait") or {}
        if (item.get("held") is False and item.get("strategy") and item.get("execution_plan") == 1
                and idle.get("price_path") == 2 and idle.get("field_rules") == 1):
            if idle.get("setup_rules") == 1 and idle.get("reviewed"):
                allowed.add("cancel_other")
                check(type(obj.get("cancel_other", False)) is bool, "INVALID_FIELDS")
                if idle.get("review_setup"):
                    allowed.add("change")
                    text = obj.get("change")
                    if not (type(text) is str and text.strip() and text.isprintable()
                            and len(text) <= 120 and not _UNSAFE.search(text)
                            and not re.fullmatch(r"(?:盈亏|盈利|净|利润|收益)?空间不足|继续等待|条件未达标|未达标",
                                                 text.strip(" 。！"))):
                        raise FieldError("INVALID_FIELDS", "missing" if text is None else "invalid", "change")
            for key in ENTRY_REFERENCES:
                if key in obj and valid_entry_reference(key, obj[key]):
                    obj.pop(key)
    elif action == "CANCEL":
        allowed.update(("order_id", "review_after_cancel"))
        check(type(obj.get("review_after_cancel", False)) is bool, "INVALID_CANCEL_WATCH")
    elif action == "PROTECT":
        allowed.add("stop_mark_px")
        positive(obj.get("stop_mark_px"), "INVALID_STOP")
    elif action == "MANAGE":
        check(item.get("strategy") and item.get("execution_plan") == 1, "NOT_ALLOWED")
        if item.get("dynamic_add") and "restore_qty" in obj:
            raise FieldError("RESTORE_LIMIT", "extra", "restore_qty")
        if "trim" in obj:
            check(item.get("held") and item.get("defensive_trim") == 1, "NOT_ALLOWED")
        allowed.update(MANAGEMENT_FIELDS.split())
        try:
            validate_management(
                obj, position_targets=item.get("position_targets") == 1,
                range_validator=lambda kind, spec: validate_range(item, kind, spec, path=kind.lower()),
            )
        except FieldError:
            raise
        except NestedFieldError as exc:
            raise nested_error(exc, exc.path) from None
        except ValueError as exc:
            raise ValueError(str(exc).partition(":")[0]) from None
    elif immediate and obj["execution"] == "MARKET":
        allowed.add("execution")
    elif action in _TRADES:
        _trade_fields(obj, allowed, item)
    else:
        raise ValueError("NOT_ALLOWED")
    # A management annotation cannot block a valid reduction or protective exit.
    # It is never merged with a command, continuation, or ordinary structure ref.
    wave = None
    wave_issue = None
    if managed and "wave" in obj and "wave_refs" in managed:
        from .wave_evidence import validate_management_use
        use = obj.pop("wave")
        try:
            validate_management_use(use, managed["wave_refs"], action)
            wave = use
        except ValueError as exc:
            wave_issue = str(exc)
    check_fields(obj, allowed)
    if wave:
        obj["wave"] = wave
    elif wave_issue:
        obj["wave_issue"] = wave_issue
    if managed and managed["reason"] == "HORIZON":
        continuation(obj, managed)
    for field in ("order_id", "replaces_order_id"):
        if field in obj:
            name = obj[field]
            check(isinstance(name, str) and name.strip() and name.isprintable(), "INVALID_ORDER")
    for field in ("why", "review", "invalid_if"):
        if field in obj:
            text = obj[field]
            check(isinstance(text, str) and text.isprintable() and not _UNSAFE.search(text),
                  "INVALID_TEXT")
            if immediate and field == "review":
                obj.pop(field)
                exit_defaults.append(field)
            elif immediate and field == "why" and len(text) > 240:
                check(text[:240].strip(), "INVALID_TEXT")
                obj[field] = text[:240]
                exit_defaults.append(field)
            else:
                check(len(text) <= 240, "INVALID_TEXT")
    if exit_defaults:
        obj["exit_defaults"] = exit_defaults
    if timer_note:
        obj["wait_timer"] = timer_note
    if "watch" in obj:
        policy = (item.get("idle_wait") or {}) if action == "WAIT" and not item.get("held") else {}
        if policy.get("timer_only"):
            # Legacy advisory fields have no order authority. Preserve the
            # valid WAIT timer, but never schedule a second approval request.
            if obj["watch"]:
                count = len(obj["watch"]) if isinstance(obj["watch"], list) else 1
                obj["watch_skipped"] = {"timer_only": count}
            obj["watch"] = []
            return obj
        if policy.get("price_path") == 2:
            _entry_reviews(obj, policy)
            return obj
        idle = policy.get("price_path") == 1
        _watch(obj["watch"], idle=idle)
        if idle:
            obj["watch"] = [w for w in obj["watch"] if idle_price(w) and decimal(w["value"]) > 0]
        elif item.get("strategy"):
            # A removed optional reminder cannot invalidate a protective exit.
            # Never reinterpret a one-minute threshold as a five-minute one.
            obj["watch"] = [w for w in obj["watch"] if w["metric"] in STRATEGY_WATCH_METRICS]
    return obj
