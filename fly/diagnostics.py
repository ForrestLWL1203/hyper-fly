"""Bounded JSONL diagnostics. Never serialize a request, reply, exception message or raw feed."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time
from threading import Lock
from uuid import uuid4

from fly.decision.field_issue import describe

_current = ContextVar("diagnostics", default=None)
MAX_BYTES = 5_000_000
_FIELDS = frozenset(
    """
    reason reasons code error_type location field_issue source stream model currency action outcome status mode role
    command_id snapshot_id plan_id order_id batch cursor time_ms account_version config_version
    attempt retry_ms next_ms deadline_ms snapshot_ms response_ms delay_ms next_min qty filled
    prior_stop protection_version protected_profit_usd risk_usd adverse_adds
    mark_ms trigger_mark_ms trigger_mark book_ms book_age_ms best_px deviation_bps uncertain_quote
    breach_count breach_ms
    canceled fee px mark stop realized first_fill_px side maximum actual input_tokens output_tokens
    reasoning_tokens cache_hit_tokens body_tokens in_flight market news active level_count skipped
    elapsed_ms usage_kind amount uncertain net line written errno sqlite_errorcode free_mb paper_mb
""".split()
)
_IDS = ("command_id", "snapshot_id", "order_id", "plan_id")
_WARN = frozenset(
    """
    CONFLICT GAP BAD_BOOK OUT_OF_ORDER QUEUE_UNCERTAIN RECONCILING EXPIRY_SKIPPED TP_UNAVAILABLE
    TP_PENDING ENTRY_INVALIDATED STOP_TRIGGERED LIQUIDATION_TRIGGERED PROTECTION RESUME_BLOCKED
    MARK_GAP_PROTECTION MARK_GAP_STOP
    PROTECTION_LOST REJECTED AUTH_REVOKED EXIT_PENDING LIQUIDATION_UNRESOLVED
""".split()
)


def _safe(key, value):
    if key == "field_issue":
        return value if describe(value) else None
    if value is None or type(value) in (int, bool):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if key == "reasons" and isinstance(value, (tuple, list)):
        return [_safe("reason", item) for item in value[:32]]
    if not isinstance(value, str):
        return None
    if key in _IDS:
        if re.fullmatch(r"[a-f0-9]{64}" if key == "snapshot_id" else r"d-[a-f0-9]{64}", value):
            return value
        return "ref-" + sha256(value.encode()).hexdigest()[:16]
    if key == "location":
        return value
    if key in ("maximum", "actual", "qty", "fee", "px", "amount", "stop", "mark", "realized"):
        return value if re.fullmatch(r"-?[0-9.]{1,80}", value) else None
    if key == "reason" and value in ("watch", "mid_10s_bps", "mid_1m_bps", "binance_shock"):
        return value
    if key in ("code", "reason"):
        value = value.partition(":")[0]
        return value if re.fullmatch(r"[A-Z][A-Z_0-9]{0,63}", value) else None
    return value if re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.]{0,63}", value) else None


class _Sink:
    def __init__(self, target, component, command):
        self.path = Path(str(target) + ".log.jsonl")
        self.meta = dict(run_id=uuid4().hex, component=component, command=command)
        self.disabled = False
        self.last = {}
        self.lock = Lock()

    def write(self, row):
        # emit holds the sink lock across rotation and each write.
        line = (json.dumps(row, separators=(",", ":"), ensure_ascii=True) + "\n").encode()
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.lstat().st_size + len(line) > MAX_BYTES:
            old = Path(str(path) + ".1")
            if old.exists():
                old.replace(str(path) + ".2")
            path.replace(old)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise OSError("unsafe log target")
            if os.write(fd, line) != len(line):
                raise OSError("short write")
        finally:
            os.close(fd)


def emit(event, level="INFO", *, throttle=False, **fields):
    sink = _current.get()
    if sink is None or sink.disabled:
        return
    with sink.lock:
        if not sink.disabled:
            _emit(sink, event, level, throttle, fields)


def _emit(sink, event, level, throttle, fields):
    try:
        safe = {k: _safe(k, v) for k, v in fields.items() if k in _FIELDS}
        if throttle:
            group = (
                event,
                safe.get("source"),
                safe.get("stream"),
                safe.get("reason"),
                safe.get("plan_id"),
            )
            now = time.monotonic()
            last, skipped = sink.last.get(group, (None, 0))
            if last is not None and now - last < 30:
                sink.last[group] = (last, skipped + 1)
                return
            if skipped:
                safe["skipped"] = skipped
            sink.last[group] = (now, 0)
        sink.write(
            dict(
                **sink.meta,
                utc=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                level=level,
                event=event,
                **{k: v for k, v in safe.items() if v is not None},
            )
        )
    except Exception:
        # A full disk or read-only diagnostic directory cannot undo a ledger commit.
        sink.disabled = True
        try:
            print("diagnostics: LOG_WRITE_FAILED", file=sys.stderr)
        except (OSError, ValueError):
            pass


def failure(event, exc, **details):
    if isinstance(exc, BaseExceptionGroup):
        for nested in exc.exceptions[:3]:
            failure(event, nested, **details)
        return
    tb = exc.__traceback__
    frames = []
    while tb:
        code = tb.tb_frame.f_code
        if tb.tb_frame.f_globals.get("__name__", "").startswith("fly."):
            frames.append(f"{Path(code.co_filename).name}:{code.co_name}:{tb.tb_lineno}")
        tb = tb.tb_next
    code = exc.args[0] if isinstance(exc, (ValueError, RuntimeError)) and exc.args else None
    if isinstance(exc, OSError):
        details["errno"] = exc.errno
    if isinstance(exc, sqlite3.Error):
        code = getattr(exc, "sqlite_errorname", None)
        details["sqlite_errorcode"] = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, str):
        if match := re.fullmatch(r"mismatch at (\d{1,20})", code):
            details["cursor"] = int(match[1])
            code = "REPLAY_MISMATCH"
        elif match := re.match(r"line (\d{1,20}) — ", code):
            details["line"] = int(match[1])
            code = "INVALID_INPUT_LINE"
    emit(
        event,
        "ERROR",
        error_type=type(exc).__name__,
        code=code,
        location=" > ".join(frames[-5:]),
        **details,
    )


@contextmanager
def trace(target, component, command):
    if target is None:
        yield
        return
    token = _current.set(_Sink(target, component, command))
    start = time.monotonic()
    try:
        emit("START")
        yield
    except KeyboardInterrupt:
        emit("INTERRUPTED", "WARNING")
        raise
    except BaseException as exc:
        failure("FAILED", exc)
        raise
    else:
        emit("FINISH", elapsed_ms=int((time.monotonic() - start) * 1000))
    finally:
        _current.reset(token)


@contextmanager
def quiet():
    token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(token)


def ledger(batch, state, records, prior_gaps):
    if _current.get() is None:
        return
    for item in records:
        kind = item["kind"]
        if kind in ("WAIT", "DUPLICATE"):
            continue
        fields = {k: v for k, v in item.items() if k in _FIELDS}
        order = state.orders.get(item.get("order_id"))
        if order:
            fields.setdefault("command_id", order.command_id)
            fields.setdefault("plan_id", order.plan_id)
            fields.setdefault("action", order.usage)
        if state.plan and kind in ("EXIT_PENDING", "LIQUIDATION_UNRESOLVED"):
            fields["plan_id"] = state.plan.plan_id
            fields["qty"] = state.account.qty
        fields.update(batch=batch, account_version=state.version, config_version=state.config_version)
        emit(
            kind,
            "WARNING" if kind in _WARN else "INFO",
            throttle=kind
            in ("OUT_OF_ORDER", "BAD_BOOK", "EXIT_PENDING", "LIQUIDATION_UNRESOLVED", "TP_PENDING"),
            **fields,
        )
    for stream in sorted(
        (prior_gaps | {r["stream"] for r in records if r["kind"] == "GAP"}) - state.gaps
    ):
        emit("GAP_RECOVERED", stream=stream, batch=batch, time_ms=state.now)


def decision(row, batch=None, alarm=None):
    # Called only after the paper transaction commits. No prompt or news text.
    if transition := row.get("cooldown_transition"):
        emit(
            "LIQUIDATION_COOLDOWN",
            "WARNING" if transition["blocked"] else "INFO",
            batch=batch,
            time_ms=transition["at_ms"],
            reason=transition["reason"] or "CLEARED",
            active=transition["blocked"],
            source=transition["source"],
        )
    if "retired_news" in row:
        emit("NEWS_READER_RETIRED", batch=batch, cursor=row["retired_news"]["acknowledged"])
    if applied := row.get("review_applied"):
        emit(
            "ROOT_PROMPT_APPLIED",
            batch=batch,
            action=applied["action"],
            snapshot_id=applied["id"],
            time_ms=applied["at_ms"],
        )
    if skipped := row.get("review_skipped"):
        emit("ROOT_PROMPT_SKIPPED", "WARNING", batch=batch, reason=skipped)
    if deferred := row.get("deferred"):
        emit(
            "DECISION_DEFERRED",
            "WARNING",
            throttle=True,
            batch=batch,
            reason=row.get("deferred_reason"),
            reasons=deferred.get("reasons"),
            time_ms=deferred.get("at_ms"),
        )
    if "result" in row:
        result = row["result"]
        fields = {k: v for k, v in result.items() if k in _FIELDS}
        if isinstance(result.get("notes"), dict) and "field_issue" in result["notes"]:
            fields["field_issue"] = result["notes"]["field_issue"]
        fields.update(result.get("usage") or {})
        if "actual" in result:
            fields["usage_kind"] = "reported" if result["actual"] is not None else "unknown"
        fields["batch"] = batch
        emit("DECISION_RESULT", "WARNING" if result.get("outcome") == "REJECTED" else "INFO", **fields)
    if "frame" in row:
        frame = row["frame"]
        wake = row.get("wake", {})
        blocked = row.get("blocked") or frame.get("blocked")
        emit(
            "DECISION_BLOCKED" if blocked else "SNAPSHOT",
            "WARNING" if blocked else "INFO",
            time_ms=wake.get("at_ms"),
            reasons=wake.get("reasons"),
            attempt=row.get("attempt"),
            model=row.get("model"),
            account_version=frame["account_version"],
            body_tokens=frame["body_tokens"],
            snapshot_id=frame.get("snapshot_hash", frame["id"]),
            command_id=row.get("request_id"),
            reason=blocked,
            **frame["cut"],
        )
    if alarm:
        emit("SCHEDULED", batch=batch, next_ms=alarm[0], reason=alarm[1])
