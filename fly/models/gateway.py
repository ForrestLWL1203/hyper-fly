"""A one-shot model boundary. No trading credentials, market access, retries or order submission."""

from copy import deepcopy
from dataclasses import dataclass, field
import json
import os
import re
from time import monotonic_ns, time_ns

from fly import diagnostics
from fly.decision.field_issue import diagnose
from fly.decision.protocol import SCHEMA
from fly.decision.response import reply_json
from fly.decision.wire import STYLE_USES, _UNSAFE, decode
from fly.market.model import canonical, digest
from fly.model import MODEL_REQUEST_BYTES, check, integer
from fly.replay import _pairs
from fly.strategies import STRATEGIES

from . import adapters, reply_archive, transport
from .budget import FORMAT_ERRORS, _attribution
from .catalog import KEYS, Profile

_BOUND = MODEL_REQUEST_BYTES
_ACTIONS = frozenset(("WAIT", "OPEN", "ADD", "REDUCE", "CLOSE", "CANCEL", "PROTECT", "MANAGE"))
_SECRET = re.compile(
    r"(?<![a-z0-9])sk-[\w-]{12,}|AIza[\w-]{20,}|\bbearer\s+\S+|-----BEGIN [^-]*PRIVATE KEY", re.I
)
_ERRORS = {"EMPTY", "TRUNCATED", "WRONG_ID", "NOT_ALLOWED", "NOT_COMPLETE", "SINGLE_ENTRY_REQUIRED"}
# Wire validators can reject multiple shapes for the same reason. Only these
# fixed labels may cross into billing, logs and the next trading decision.
_REPLY_ERRORS = {
    "NOT_JSON": "REPLY_JSON",
    "INVALID_FIELDS": "REPLY_FIELDS",
    "UNKNOWN_FIELD": "REPLY_FIELDS",
    "MISSING_PLAN_STATE": "REPLY_PLAN_STATE",
    "INVALID_NEXT_MIN": "REPLY_SCHEDULE",
    "MISSING_TEXT": "REPLY_TEXT",
    "INVALID_TEXT": "REPLY_TEXT",
    "MISSING_TTL": "REPLY_TTL",
    "MISSING_ORDER": "REPLY_ORDER",
    "MISSING_OPEN": "REPLY_ORDER",
    "MISSING_LEG": "REPLY_ORDER",
    "MISSING_LEG_FIELDS": "REPLY_ORDER",
    "MISSING_FIELD": "REPLY_ORDER",
    "INVALID_ORDER": "REPLY_ORDER",
    "INVALID_INTEGER": "REPLY_ORDER",
    "INVALID_EXECUTION": "REPLY_ORDER",
    "INVALID_ENTRY_TRIGGER": "REPLY_ORDER",
    "INVALID_IOC_EXPIRY": "REPLY_ORDER",
    "INVALID_TAKE_PROFIT": "REPLY_ORDER",
    "INVALID_PRICE": "REPLY_SIZE_PRICE",
    "INVALID_SIZE": "REPLY_SIZE_PRICE",
    "MUST_BE_POSITIVE": "REPLY_SIZE_PRICE",
    "INVALID_WATCH": "REPLY_WATCH",
    "INVALID_CANCEL_WATCH": "REPLY_WATCH",
    "MISSING_STOP": "REPLY_STOP",
    "INVALID_STOP": "REPLY_STOP",
    "MISSING_RISK": "REPLY_RISK",
    "INVALID_RISK": "REPLY_RISK",
    "INVALID_MIN_PROFIT": "REPLY_RISK",
    "EMPTY_PLAN": "REPLY_MANAGE",
    "INVALID_LEGS": "REPLY_MANAGE",
    "EXPECTED_OBJECT": "REPLY_MANAGE",
    "INVALID_TRIM": "REPLY_MANAGE",
    "INVALID_REPLACEMENT": "REPLY_MANAGE",
    "DUPLICATE_ORDER": "REPLY_MANAGE",
    "ADD_REQUIRED": "REPLY_MANAGE",
    "INVALID_RANGE": "REPLY_RANGE",
    "INVALID_RANGE_MODE": "REPLY_RANGE",
    "INVALID_RANGE_TARGET": "REPLY_RANGE",
}


def utc_ms():
    return time_ns() // 1_000_000


@dataclass(frozen=True)
class Result:
    """Only choice can be passed to Gate.receive, with the original active ticket."""

    receipt: dict
    action: str | None = None
    choice: dict | None = field(default=None, repr=False)
    field_issue: str | None = None

    def report(self):
        return dict(self.receipt, action=self.action,
                    **({"field_issue": self.field_issue} if self.field_issue else {}))


def _validate(item):
    check(type(item) is dict and item.get("schema") == SCHEMA, "PROTOCOL_VERSION")
    check("blocked" in item and item["blocked"] is None, "BLOCKED_FRAME")
    snapshot = item.get("snapshot_hash")
    check(
        isinstance(snapshot, str)
        and re.fullmatch("[a-f0-9]{64}", snapshot)
        and snapshot[:12] == item.get("id"),
        "INVALID_SNAPSHOT",
    )
    actions = item.get("actions")
    strategy = item.get("strategy")
    proposal = item.get("proposal_id")
    if "proposal_id" in item:
        check(isinstance(proposal, str) and re.fullmatch("proposal-[0-9a-f]{24}", proposal)
              and strategy in STRATEGIES and item.get("held") is False, "INVALID_PROPOSAL")
    if "attribution" in item:
        session, trader, purpose, _, _ = _attribution(item["attribution"])
        check(
            session == item.get("session") and trader == (strategy or "baseline") and purpose != "REVIEW",
            "INVALID_CALL_ATTRIBUTION",
        )
    check(
        type(item.get("held")) is bool
        and strategy in (None, *STRATEGIES)
        and type(actions) is list
        and all(isinstance(action, str) for action in actions)
        and "WAIT" in actions
        and set(actions) <= ({"WAIT", "OPEN", "PREVIEW"} if proposal else _ACTIONS)
        and ("PROTECT" not in actions or (strategy is not None and item["held"]))
        and ("MANAGE" not in actions or (strategy is not None and item.get("execution_plan") == 1))
        and len(set(actions)) == len(actions),
        "INVALID_PERMISSIONS",
    )
    minimum, maximum = (
        integer(item.get("min_minutes"), minimum=1),
        integer(item.get("max_minutes"), minimum=1),
    )
    check(minimum <= maximum, "INVALID_MINUTES")
    if "default_minutes" in item:
        check(minimum <= integer(item["default_minutes"]) <= maximum, "INVALID_MINUTES")
    messages = item.get("messages")
    check(isinstance(messages, list) and len(messages) == 3, "INVALID_MESSAGES")
    for m, role in zip(messages, ("system", "user", "user")):
        check(
            type(m) is dict
            and m.keys() == {"role", "content"}
            and m["role"] == role
            and isinstance(m["content"], str)
            and m["content"].strip(),
            "INVALID_MESSAGES",
        )
        check(not _SECRET.search(m["content"]), "SENSITIVE_MESSAGE")
    check(
        digest(messages) == item.get("message_hash")
        and digest(messages[0]["content"]) == item.get("template_hash")
        and digest(messages[1]["content"]) == item.get("style_hash"),
        "MESSAGE_CHANGED",
    )
    if proposal:
        check(messages[2]["content"].endswith("照抄id=" + canonical(proposal)), "WRONG_ID")
    else:
        check(messages[2]["content"].startswith(f"id={snapshot[:12]} "), "WRONG_ID")
    return "d-" + snapshot


def _reservation(profile, item, daily_limit, call_limit, now):
    request_id = _validate(item)
    # Do not assume another provider's local tokenizer is valid. Reserve by byte count,
    # including the full wire envelope plus a margin for server-side formatting.
    sample = adapters.build(
        profile.provider, profile.model, profile.thinking, item["messages"], profile.output_tokens
    )
    size = len(canonical(sample[2]).encode())
    check(size <= _BOUND, "INPUT_LIMIT")
    prices = profile.prices(now)
    return request_id, dict(
        provider=profile.provider,
        model=profile.model,
        thinking=profile.thinking,
        currency=profile.currency,
        daily_limit=daily_limit,
        call_limit=call_limit,
        input_tokens=size + 256,
        context_tokens=profile.context_tokens,
        output_tokens=profile.output_tokens,
        min_output_tokens=profile.min_output_tokens + profile.tolerance,
        input_price=prices.input,
        cached_price=prices.cached,
        output_price=prices.output,
        **({"attribution": item["attribution"]} if "attribution" in item else {}),
    )


def preview(profile: Profile, item, daily_limit=None, *, call_limit=None):
    """Fresh-budget simulation. No production database, environment lookup or network."""
    from tempfile import TemporaryDirectory
    from pathlib import Path
    from .budget import Budget

    now = utc_ms()
    request_id, params = _reservation(profile, item, daily_limit, call_limit, now)
    with TemporaryDirectory() as directory, Budget(Path(directory) / "estimate.sqlite") as temp:
        r = temp.reserve(request_id, now, **params)
    return dict(
        mode="PREVIEW_FRESH_DAY",
        request_id=request_id,
        **profile.describe(now),
        daily_limit=daily_limit,
        call_limit=call_limit,
        reserved_input_tokens=params["input_tokens"],
        body_tokens=item.get("body_tokens") if type(item.get("body_tokens")) is int else None,
        output_limit=max(0, r["limit"] - profile.tolerance),
        maximum=r["maximum"],
        allowed=r["allowed"],
        reason=r["reason"],
    )


def _sensitive(text, secrets):
    return bool(_SECRET.search(text)) or any(secret in text for secret in secrets)


def _isolated_format_error(code, item, choice, secrets):
    """Early errors can mask forbidden fields. Retry only bare syntax or simple WAITs."""
    text = choice["message"]["content"]
    if _sensitive(text, secrets):
        return False
    if code == "NOT_JSON":
        return re.fullmatch(r"[{}\[\],\s]+", text) is not None
    # These errors are raised only after decoding a valid object with a matching id.
    obj = reply_json(item, text)
    allowed = {"id", "action", "why", "review", "next_min"}
    if obj.get("style_use") in STYLE_USES:
        allowed.add("style_use")
    if item["held"]:
        allowed.add("plan_state")
    if obj["action"] != "WAIT" or not obj.keys() <= allowed:
        return False
    if type(obj.get("next_min", 0)) is not int or obj.get("plan_state", "unknown") not in (
        "valid",
        "invalid",
        "unknown",
    ):
        return False
    return all(
        isinstance(value, str)
        and len(value) <= 240
        and value.isprintable()
        and not _UNSAFE.search(value)
        and not _sensitive(value, secrets)
        for field, value in obj.items()
        if field != "next_min"
    )


class _FloatToken(str):
    """Tag rejected number literals for diagnostics without coercing a trade value."""


def _diagnose_rejection(error, text, secrets, issues, item):
    """Describe a rejected reply without repairing it, keeping it or allowing a retry."""
    code = str(error)
    if _sensitive(text, secrets) or _UNSAFE.search(text):
        return "INVALID_REPLY"
    try:
        obj = reply_json(item, text)
        raw = canonical(obj)
    except (ValueError, RecursionError) as error:
        # The strict loader also rejects unquoted decimals. Its exception
        # includes provider text, so never forward the exception itself.
        # On malformed input we cannot inspect decoded values. Do not
        # classify possible escaped ASCII credentials as a plain format error.
        if code != "NOT_JSON" or r"\u00" in text:
            return "INVALID_REPLY"
        if str(error).startswith("DECIMAL_STRING_REQUIRED:"):
            # The strict loader rejected this reply before wire field checks.
            # An unquoted decimal leverage is not a size/price mistake.
            if item.get("max_leverage") is not None:
                try:
                    rejected = json.loads(text, object_pairs_hook=_pairs, parse_float=_FloatToken)
                    decoded = canonical(rejected)
                except (ValueError, RecursionError):
                    return "REPLY_JSON"
                if _sensitive(decoded, secrets) or _UNSAFE.search(decoded):
                    return "INVALID_REPLY"
                if (isinstance(rejected, dict) and rejected.get("action") == "OPEN"
                        and isinstance(rejected.get("leverage"), _FloatToken)):
                    if issues is not None:
                        issues.append("OPEN:integer:leverage")
                    return "REPLY_FIELDS"
            return "REPLY_SIZE_PRICE"
        return "REPLY_JSON"
    if _sensitive(raw, secrets) or _UNSAFE.search(raw) or not isinstance(obj, dict):
        return "INVALID_REPLY"
    if issues is not None and (issue := diagnose(error, obj)):
        issues.append(issue)
    if code == "INVALID_TEXT" and any(
        isinstance(obj.get(k), str) and len(obj[k]) > 240 for k in ("why", "review", "invalid_if")
    ):
        return "REPLY_TEXT_LIMIT"
    if code == "MISSING_LEG":
        legs = obj.get("legs", [obj])
        if isinstance(legs, list) and any(
            isinstance(leg, dict) and k in leg and not isinstance(leg[k], str)
            for leg in legs
            for k in ("qty", "limit_px")
        ):
            return "REPLY_SIZE_PRICE"
    return _REPLY_ERRORS[code]


def _interpret(item, choice, usage, latency, secrets, *, issues=None, timer_note=None):
    if choice is None:
        return "INVALID_RESPONSE", None
    try:
        result = decode(choice, item)
    except ValueError as error:
        code = str(error)
        if code == "WRONG_ID" and usage is not None:
            # The provider returned JSON for this HTTP call. Record only the
            # shape of the failure, never guess, strip or replace a reply id.
            try:
                obj = reply_json(item, choice["message"]["content"])
                raw = canonical(obj)
            except (RecursionError, ValueError):
                return "INVALID_REPLY", None
            if _sensitive(raw, secrets) or _UNSAFE.search(raw):
                return "INVALID_REPLY", None
            if not isinstance(obj, dict):
                return "REPLY_NOT_OBJECT", None
            if "id" not in obj:
                return "REPLY_ID_MISSING", None
            if not isinstance(obj["id"], str) or not re.fullmatch("[a-f0-9]{12}", obj["id"]):
                return "REPLY_ID_INVALID", None
            return "REPLY_ID_MISMATCH", None
        if (
            code in FORMAT_ERRORS
            and usage is not None
            and _isolated_format_error(code, item, choice, secrets)
        ):
            return code, None
        if (
            code in _REPLY_ERRORS
            and usage is not None
            and item.get("strategy") in STRATEGIES
            and item.get("execution_plan") == 1
        ):
            return _diagnose_rejection(error, choice["message"]["content"], secrets, issues, item), None
        return (code if code in _ERRORS else "INVALID_REPLY"), None
    # Scan decoded content too, so an escaped credential cannot reach the paper ledger.
    try:
        # decode() may have dropped an invalid optional self-report. Inspect
        # the complete decoded original before passing a choice to the worker.
        if _sensitive(canonical(reply_json(item, choice["message"]["content"])), secrets):
            return "INVALID_REPLY", None
    except (RecursionError, ValueError):
        return "INVALID_REPLY", None
    if usage is None:
        return "INVALID_USAGE", None
    if timer_note is not None and "wait_timer" in result:
        timer_note.update(result["wait_timer"])
    if result["action"] != "WAIT" and result["ttl_ms"] <= latency:
        return "EXPIRED", None
    return "CANDIDATE", result["action"]


def call(profile: Profile, item, budget, *, daily_limit=None, call_limit=None, cancelled=None):
    """One real request. The caller must run this on a worker, never on the market loop."""
    now = utc_ms()
    start = monotonic_ns()
    item = deepcopy(item)
    request_id, params = _reservation(profile, item, daily_limit, call_limit, now)
    timeout = min(
        profile.timeout_ms, integer(item.get("timeout_ms", profile.timeout_ms), minimum=1)
    )
    key = os.environ.get(KEYS[profile.provider], "")
    check(
        key and key.isascii() and key.isprintable() and not any(c.isspace() for c in key),
        "MISSING_OR_INVALID_KEY",
    )
    secrets = tuple(value for name in KEYS.values() if len(value := os.environ.get(name, "")) >= 8)
    check(not any(_sensitive(m["content"], secrets) for m in item["messages"]), "SENSITIVE_MESSAGE")
    meta = dict(command_id=request_id, source=profile.provider, currency=profile.currency)
    reservation = budget.reserve(request_id, now, **params)
    if not reservation["allowed"]:
        diagnostics.emit("MODEL_BLOCKED", "WARNING", **meta, reason=reservation["reason"])
        return Result(budget.receipt(request_id))
    diagnostics.emit("MODEL_RESERVED", **meta, maximum=reservation["maximum"])
    usage = choice = action = None
    issues = []
    timer_note = {}
    status = "TRANSPORT_ERROR"
    try:
        limit = reservation["limit"] - profile.tolerance
        endpoint = adapters.build(
            profile.provider, profile.model, profile.thinking, item["messages"], limit
        )
        left = timeout - (monotonic_ns() - start) // 1_000_000
        if left <= 0 or (cancelled is not None and cancelled()):
            status = "NOT_SENT"
        else:
            status, data = transport.post(
                profile.provider, endpoint, key, left, cancelled=cancelled
            )
            if status == "OK":
                choice, usage = adapters.parse(profile.provider, data)
        latency = (monotonic_ns() - start) // 1_000_000
        if status != "NOT_SENT" and latency >= timeout:
            status = "REPLY_TIMEOUT"
        elif status == "OK":
            status, action = _interpret(item, choice, usage, latency, secrets,
                                        issues=issues, timer_note=timer_note)
            if status == "EMPTY":
                meta["code"] = adapters.empty_code(profile.provider, data)
    except BaseException:
        # Never release an unverified charge, even on Ctrl+C. A hard crash leaves it reserved.
        budget.settle(
            request_id,
            usage=usage,
            status="INTERRUPTED",
            latency_ms=(monotonic_ns() - start) // 1_000_000,
        )
        raise
    if status == "NOT_SENT":
        receipt = budget.release_unsent(request_id, latency_ms=latency)
        usage_kind = "NOT_SENT"
    else:
        receipt = budget.settle(request_id, usage=usage, status=status, latency_ms=latency)
        usage_kind = "UNKNOWN" if receipt["unknown"] else "ESTIMATED"
    status = receipt["status"]
    if status != "CANDIDATE":
        action = None
    issue = issues[0] if issues else None
    if item.get("strategy"):
        reply_archive.record(budget, request_id, now, status, issue, timer_note, choice,
                             lambda text: _sensitive(text, secrets))
    diagnostics.emit(
        "MODEL_RESULT",
        "INFO" if status == "CANDIDATE" else "WARNING",
        **meta,
        status=status,
        action=action,
        field_issue=issue,
        elapsed_ms=latency,
        usage_kind=usage_kind,
        amount=receipt["cost"],
        **(usage or {}),
    )
    if receipt["overrun"]:
        diagnostics.emit(
            "MODEL_COST_OVERRUN",
            "ERROR",
            **meta,
            maximum=receipt["maximum"],
            actual=receipt["cost"],
        )
    if status != "CANDIDATE" or receipt["overrun"] or receipt["unknown"]:
        return Result(receipt, field_issue=issue)
    return Result(receipt, action, choice)
