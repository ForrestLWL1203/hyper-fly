"""One metered review call. No decision ticket, order authority or automatic retry."""

from copy import deepcopy
from dataclasses import replace
import os
import re
from time import monotonic_ns

from fly import diagnostics
from fly.decision.wire import _UNSAFE
from fly.market.model import canonical, digest
from fly.model import check, integer
from fly.models import adapters, reply_archive, transport
from fly.models.budget import Budget
from fly.models.catalog import KEYS, Profile
from fly.models.gateway import _sensitive, utc_ms
from fly.replay import load_json
from . import prompt
from .protocol import InvalidNote, parse_reply


def review_profile(profile: Profile) -> Profile:
    """Review has its own deadline and completion space, including hidden reasoning."""
    mode = profile.with_modes().review_mode
    deep = profile.provider == "deepseek" and mode == "max"
    return replace(
        profile,
        thinking=mode,
        review_thinking=mode,
        timeout_ms=180_000 if deep else 90_000,
        min_output_tokens=max(2048, profile.min_output_tokens),
        output_tokens=min((16_384 if deep else 8192) + profile.tolerance, profile.output_tokens),
    )


def _endpoint(profile, messages, limit):
    return adapters.build(
        profile.provider, profile.model, profile.thinking, messages, limit, review=True
    )


def _validate(request, profile, secrets):
    check(
        type(request) is dict
        and request.keys()
        == {
            "id",
            "messages",
            "estimated_input",
            "omitted",
            "max_input",
            "max_output",
            "reserve",
            "binding",
            "template_hash",
            "message_hash",
        },
        "INVALID_REVIEW_REQUEST",
    )
    rid, messages, binding = request["id"], request["messages"], request["binding"]
    check(type(binding) is dict, "INVALID_REVIEW_BINDING")
    strategy = binding.get("strategy")
    wave = binding.get("wave") is True
    system = prompt.template(strategy, wave=wave)
    fields = {"schema", "brief", "previous", "template_hash"}
    if strategy is not None:
        fields.add("strategy")
    if wave:
        fields.add("wave")
    check(
        type(rid) is str
        and re.fullmatch("[0-9a-f]{64}", rid)
        and binding.keys() == fields
        and binding["schema"] == "review.prompt.1"
        and all(
            type(binding[k]) is str and re.fullmatch("[0-9a-f]{64}", binding[k])
            for k in ("brief", "previous")
        )
        and request["template_hash"] == binding["template_hash"] == digest(system),
        "INVALID_REVIEW_BINDING",
    )
    # The adapter checks the exact two roles and message fields before any use.
    sample = _endpoint(profile, messages, profile.output_tokens - profile.tolerance)
    size = prompt.RESERVE + sum(len(m["content"].encode()) for m in messages)
    check(
        integer(request["estimated_input"]) == size <= prompt.MAX_INPUT
        and integer(request["max_input"]) == prompt.MAX_INPUT
        and integer(request["reserve"]) == prompt.RESERVE
        and integer(request["max_output"]) == prompt.MAX_OUTPUT,
        "INVALID_REVIEW_LIMITS",
    )
    check(
        messages[0]["content"] == system.format(id=rid) and request["message_hash"] == digest(messages),
        "MESSAGE_CHANGED",
    )
    raw = messages[1]["content"]
    try:
        body = load_json(raw)
    except (ValueError, RecursionError):
        raise ValueError("INVALID_REVIEW_BODY") from None
    check(
        type(body) is dict
        and body.get("preview") is False
        and body.get("id") == rid
        and body.get("omitted") == request["omitted"],
        "INVALID_REVIEW_BODY",
    )
    try:
        decoded = canonical(body)
        del body["id"]
        bound_id = digest(dict(binding, selected=body))
    except (ValueError, RecursionError):
        raise ValueError("INVALID_REVIEW_BODY") from None
    check(
        bound_id == rid and raw == decoded.replace("<", "\\u003c").replace(">", "\\u003e"),
        "INVALID_REVIEW_BINDING",
    )
    check(
        not _UNSAFE.search(decoded)
        and not re.search(
            r'"(?:api[_-]?key|private[_-]?key|password|secret|access[_-]?token|authorization)":',
            decoded,
            re.I,
        )
        and not any(_sensitive(text, secrets) for text in (decoded, system, profile.model)),
        "SENSITIVE_MESSAGE",
    )
    return "review-" + rid, len(canonical(sample[2]).encode()) + 256


def _interpret(rid, choice, usage, limit, secrets):
    if usage is None:
        return "INVALID_USAGE", None, None
    if choice is None:
        return "INVALID_RESPONSE", None, None
    if choice["finish_reason"] != "stop":
        return "TRUNCATED", None, None
    text = choice["message"]["content"]
    if not text.strip():
        return "EMPTY", None, None
    # Use the provider's visible count when available. Without a breakdown,
    # conservatively count UTF-8 bytes instead of charging thoughts to the JSON cap.
    total, reasoning = usage["output_tokens"], usage["reasoning_tokens"]
    visible = total - reasoning if reasoning is not None else len(text.encode())
    cap = prompt.MAX_OUTPUT if reasoning is not None else prompt.MAX_VISIBLE_BYTES
    if total > limit or visible > cap:
        return "OUTPUT_TOO_LARGE", None, None
    if not total or not visible:
        return "INVALID_USAGE", None, None
    try:
        result = parse_reply(text, review_id=rid)
    except InvalidNote as exc:
        diagnostics.emit("REVIEW_NOTE_REJECTED", "WARNING", snapshot_id=rid, reason=exc.reason)
        return "INVALID_REPLY", None, f"{exc.field.upper()}_{exc.reason}"
    except ValueError as exc:
        # Never surface untrusted payloads or arbitrary exception messages.
        code = str(exc)
        if code not in {
            "INVALID_REVIEW_JSON", "INVALID_REVIEW_FIELDS", "WRONG_REVIEW_ID",
            "INVALID_REVIEW_ASSESSMENT", "INVALID_REVIEW_ACTION", "INVALID_REVIEW_GUIDANCE",
            "INVALID_STYLE", "UNSAFE_STYLE", "STYLE_TOO_LONG",
        }:
            code = "REVIEW_VALIDATION_FAILED"
        return "INVALID_REPLY", None, code
    if _sensitive(text, secrets) or _sensitive(canonical(result), secrets):
        return "INVALID_REPLY", None, "SENSITIVE_REPLY"
    return "CANDIDATE", result, None


def call(
    profile: Profile,
    request,
    budget: Budget,
    *,
    daily_limit=None,
    call_limit=None,
    now_ms=None,
    cancelled=None,
    attribution=None,
) -> tuple[dict | None, dict]:
    """Send a finalized window once. The caller separately decides whether it can be applied."""
    now = utc_ms() if now_ms is None else integer(now_ms)
    start = monotonic_ns()
    profile = review_profile(profile)
    request = deepcopy(request)
    secrets = tuple(value for name in KEYS.values() if (value := os.environ.get(name)))
    request_id, input_tokens = _validate(request, profile, secrets)
    key = os.environ.get(KEYS[profile.provider], "")
    check(re.fullmatch(r"[!-~]+", key), "MISSING_OR_INVALID_KEY")
    prices = profile.prices(now)
    reservation = budget.reserve(
        request_id,
        now,
        provider=profile.provider,
        model=profile.model,
        thinking=profile.thinking,
        currency=profile.currency,
        daily_limit=daily_limit,
        call_limit=call_limit,
        input_tokens=input_tokens,
        context_tokens=profile.context_tokens,
        output_tokens=profile.output_tokens,
        min_output_tokens=profile.min_output_tokens + profile.tolerance,
        input_price=prices.input,
        cached_price=prices.cached,
        output_price=prices.output,
        **({"attribution": attribution} if attribution else {}),
    )
    meta = dict(snapshot_id=request["id"], source=profile.provider, currency=profile.currency)
    if not reservation["allowed"]:
        diagnostics.emit("REVIEW_MODEL_BLOCKED", "WARNING", **meta, reason=reservation["reason"])
        return None, budget.receipt(request_id)
    diagnostics.emit("REVIEW_MODEL_RESERVED", **meta, maximum=reservation["maximum"])
    result = usage = choice = issue = None
    try:
        limit = reservation["limit"]
        endpoint = _endpoint(profile, request["messages"], limit - profile.tolerance)
        elapsed = (monotonic_ns() - start) // 1_000_000
        if elapsed >= profile.timeout_ms or (cancelled is not None and cancelled()):
            return None, budget.release_unsent(request_id, latency_ms=elapsed)
        status, data = transport.post(profile.provider, endpoint, key, profile.timeout_ms - elapsed)
        if status == "OK":
            choice, usage = adapters.parse(profile.provider, data)
            status, result, issue = _interpret(request["id"], choice, usage, limit, secrets)
        elapsed = (monotonic_ns() - start) // 1_000_000
        if elapsed >= profile.timeout_ms:
            status = "REPLY_TIMEOUT"
        elif status == "EMPTY":
            meta["code"] = adapters.empty_code(profile.provider, data)
    except BaseException:
        budget.settle(
            request_id,
            usage=usage,
            status="INTERRUPTED",
            latency_ms=(monotonic_ns() - start) // 1_000_000,
        )
        raise
    receipt = budget.settle(request_id, usage=usage, status=status, latency_ms=elapsed)
    if issue:
        diagnostics.emit("REVIEW_REPLY_REJECTED", "WARNING", snapshot_id=request["id"], reason=issue)
    if choice and choice["finish_reason"] == "stop":
        reply_archive.record(
            budget, request_id, now, receipt["status"], issue, None, choice,
            lambda text: _sensitive(text, secrets),
        )
    valid = receipt["status"] == "CANDIDATE" and not receipt["unknown"] and not receipt["overrun"]
    diagnostics.emit(
        "REVIEW_MODEL_RESULT",
        "INFO" if valid else "WARNING",
        **meta,
        status=receipt["status"],
        elapsed_ms=elapsed,
        amount=receipt["cost"],
        **(usage or {}),
    )
    return result if valid else None, receipt
