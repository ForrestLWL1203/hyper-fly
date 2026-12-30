"""Verify one catalog model/key pair with a bounded, non-trading inference."""

import re

from fly.models import adapters, transport
from fly.models.catalog import Profile
from fly.replay import load_json


_ERRORS = {
    "AUTH_ERROR": "PROBE_AUTH",
    "INSUFFICIENT_BALANCE": "PROBE_BALANCE",
    "RATE_LIMITED": "PROBE_LIMIT",
    "REPLY_TIMEOUT": "PROBE_TIMEOUT",
    "SERVER_ERROR": "PROBE_NETWORK",
    "TRANSPORT_ERROR": "PROBE_NETWORK",
    "HTTP_REDIRECT": "PROBE_NETWORK",
    "API_ERROR": "PROBE_MODEL",
}


def _check(profile, key):
    # Use the live adapter and reasoning mode, but never a trading frame,
    # conversation, ledger, environment key or privileged prompt.
    messages = [
        {"role": "system", "content": "Reply only with a JSON object."},
        {"role": "user", "content": 'Return exactly {"ok":true}.'},
    ]
    try:
        limit = min(512, profile.output_tokens) - profile.tolerance
        endpoint = adapters.build(
            profile.provider, profile.model, profile.thinking, messages, limit, review=True
        )
    except ValueError:
        return "PROBE_MODEL"
    try:
        status, envelope = transport.post(
            profile.provider, endpoint, key, min(profile.timeout_ms, 15_000)
        )
    except Exception:
        return "PROBE_NETWORK"
    if status != "OK":
        return _ERRORS.get(status, "PROBE_REPLY")

    # The decision gateway also requires metering. HTTP success alone,
    # truncation or reasoning without a visible answer must not authorize use.
    choice, usage = adapters.parse(profile.provider, envelope)
    if not choice or not usage or choice["finish_reason"] != "stop":
        return "PROBE_REPLY"
    echo = load_json(choice["message"]["content"])
    if type(echo) is not dict or echo.keys() != {"ok"} or echo["ok"] is not True:
        return "PROBE_REPLY"
    return None


def probe_model(profile: Profile, key: str) -> None:
    """One billable request. Only a fixed error code may cross the API boundary."""
    if type(key) is not str or not re.fullmatch(r"[!-~]{1,16384}", key):
        raise ValueError("PROBE_AUTH")
    try:
        error = _check(profile, key)
    except Exception:
        # Provider replies and parsing exceptions can contain the supplied key.
        error = "PROBE_REPLY"
    if error:
        raise ValueError(error)
