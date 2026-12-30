"""Single bounded HTTPS calls. Credentials never follow a redirect or enter errors."""

from contextlib import closing
import http.client
import json
import math
from queue import Empty, Queue
import re
import socket
import ssl
import threading
import time


_MAX_BYTES = 8 * 1024 * 1024
_STATUS_BYTES = 8 * 1024
# Validate destinations a second time at the credential boundary. A URL, port,
# alternate path or query supplied by a model configuration is never accepted.
_CHAT = {
    "deepseek": ("api.deepseek.com", "/chat/completions"),
    "qwen": ("dashscope.aliyuncs.com", "/compatible-mode/v1/chat/completions"),
    "gpt": ("api.openai.com", "/v1/chat/completions"),
}


def _allowed(provider, host, path):
    if provider == "gemini":
        return host == "generativelanguage.googleapis.com" and re.fullmatch(
            r"/v1beta/models/[A-Za-z0-9][A-Za-z0-9_.-]{0,127}:generateContent", path
        )
    return _CHAT.get(provider) == (host, path)


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("DUPLICATE_FIELD")
    return obj


def _number(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("NONFINITE")
    return value


def _read(response, provider, bound):
    status = response.status
    if status != 200:
        if status in (401, 403):
            return "AUTH_ERROR", None
        if provider == "deepseek" and status == 402:
            return "INSUFFICIENT_BALANCE", None
        if status == 429:
            # OpenAI uses 429 for both throttling and exhausted credits.
            # Inspect only the bounded structured code. Never forward error text.
            if provider == "gpt":
                try:
                    _, body = _json(response, _STATUS_BYTES)
                    error = (body or {}).get("error")
                    code = (error.get("code") or error.get("type")) if type(error) is dict else None
                    if code in (
                        "insufficient_quota", "credit_balance_exhausted",
                        "organization_spend_limit_exceeded", "project_spend_limit_exceeded",
                        "api_key_spend_limit_exceeded", "organization_usage_limit_exceeded",
                    ):
                        return "INSUFFICIENT_BALANCE", None
                except (OSError, http.client.HTTPException):
                    pass
            return "RATE_LIMITED", None
        if 300 <= status < 400:
            return "HTTP_REDIRECT", None
        if 500 <= status < 600:
            return "SERVER_ERROR", None
        return "API_ERROR", None
    return _json(response, bound)


def _json(response, bound):
    length = response.length
    if length is not None and length > bound:
        return "OUTPUT_TOO_LARGE", None
    raw = response.read(bound + 1)
    if len(raw) > bound:
        return "OUTPUT_TOO_LARGE", None
    # HTTPResponse.read(n) can return a truncated entity without raising.
    if length is not None and length != len(raw):
        return "INVALID_RESPONSE", None
    try:
        data = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_number, parse_float=_number
        )
    except (ValueError, RecursionError):
        return "INVALID_RESPONSE", None
    return ("OK", data) if type(data) is dict else ("INVALID_RESPONSE", None)


def post(provider, endpoint, key, timeout_ms, *, cancelled=None):
    """Return (status, envelope or None). Only the adapter may consume the envelope."""
    return _request(provider, endpoint, key, timeout_ms, cancelled)


def deepseek_balance(key, *, cancelled=None):
    """Read-only, fixed route. Never accept a host or path from the caller."""
    return _request("deepseek", None, key, 5000, cancelled, balance=True)


def _request(provider, endpoint, key, timeout_ms, cancelled, *, balance=False):
    """Use the same connection and deadline policy for the chat and balance endpoints.

    A socket timeout is per operation and cannot bound DNS or a trickling peer.
    Use one wall deadline, and interrupt established sockets when the caller leaves.
    A resolver that returns after expiry cannot start the authenticated request.
    For cancellable calls, NOT_SENT proves that dispatch never began. Once it
    begins, keep reading even after cancellation to collect any billing evidence.
    """
    if type(timeout_ms) is not int or not 0 < timeout_ms <= threading.TIMEOUT_MAX * 1000:
        return "REPLY_TIMEOUT", None
    deadline = time.monotonic() + timeout_ms / 1000
    if type(key) is not str or not re.fullmatch(r"[!-~]+", key):
        return "AUTH_ERROR", None
    headers = {"Accept": "application/json"}
    if balance:
        if provider != "deepseek" or endpoint is not None:
            return "API_ERROR", None
        method, host, path = "GET", "api.deepseek.com", "/user/balance"
        payload, bound = None, _STATUS_BYTES
    else:
        if type(endpoint) is not tuple or len(endpoint) != 3:
            return "API_ERROR", None
        host, path, body = endpoint
        if (
            not all(type(v) is str for v in (host, path, provider))
            or not _allowed(provider, host, path)
            or type(body) is not dict
        ):
            return "API_ERROR", None
        try:
            payload = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        except (TypeError, ValueError, RecursionError):
            return "API_ERROR", None
        method, bound = "POST", _MAX_BYTES
        headers["Content-Type"] = "application/json"
    if provider == "gemini":
        headers["x-goog-api-key"] = key
    else:
        headers["Authorization"] = "Bearer " + key

    result = Queue(maxsize=1)
    stopped = threading.Event()
    dispatch = threading.Lock()
    started = False
    sock = None

    def remaining():
        seconds = deadline - time.monotonic()
        if stopped.is_set() or seconds <= 0:
            raise TimeoutError
        return seconds

    def exchange():
        nonlocal sock, started
        try:
            context = ssl.create_default_context()
            with closing(
                http.client.HTTPSConnection(host, timeout=remaining(), context=context)
            ) as conn:
                conn.set_debuglevel(0)
                conn.connect()
                sock = conn.sock
                sock.settimeout(remaining())
                if cancelled is not None and cancelled():
                    raise TimeoutError
                with dispatch:
                    remaining()
                    started = True
                conn.request(method, path, payload, headers)
                sock.settimeout(remaining())
                with closing(conn.getresponse()) as response:
                    outcome = _read(response, provider, bound)
        except TimeoutError:
            outcome = "REPLY_TIMEOUT", None
        except Exception:
            # Never return or print library exceptions (even on the worker).
            outcome = "TRANSPORT_ERROR", None
        finally:
            sock = None
        result.put(outcome)

    try:
        threading.Thread(target=exchange, daemon=True).start()
        outcome = result.get(timeout=remaining())
        if time.monotonic() >= deadline:
            outcome = "REPLY_TIMEOUT", None
    except (Empty, TimeoutError):
        outcome = "REPLY_TIMEOUT", None
    except RuntimeError:
        outcome = "TRANSPORT_ERROR", None
    finally:
        # Either dispatch won and the bill may be real, or a late resolver
        # will see stopped and can no longer send the authenticated request.
        with dispatch:
            stopped.set()
        active = sock
        if active is not None:
            try:
                active.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
    if cancelled is not None and not started:
        return "NOT_SENT", None
    return outcome
