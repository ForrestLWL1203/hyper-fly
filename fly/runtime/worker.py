"""One committed snapshot in flight. Only the paper loop may consume a reply."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from copy import deepcopy
from dataclasses import dataclass, field
import re
import sqlite3
from threading import Event, Lock
from time import monotonic_ns

from fly import diagnostics
from fly.decision.field_issue import describe
from fly.decision.wire import decode
from fly.market.model import canonical
from fly.model import check, integer
from fly.models import gateway
from fly.models.budget import Budget, REPLY_DIAGNOSTICS
from fly.precision import positive


@dataclass(frozen=True)
class Completion:
    request_id: str
    status: str
    choice: dict | None = field(default=None, repr=False)
    receipt: dict | None = field(default=None, repr=False)
    field_issue: str | None = None


def _request_id(item):
    snapshot = item.get("snapshot_hash")
    check(
        type(snapshot) is str
        and re.fullmatch("[a-f0-9]{64}", snapshot)
        and snapshot[:12] == item.get("id"),
        "INVALID_SNAPSHOT",
    )
    check(item.get("blocked") is None, "BLOCKED_FRAME")
    return "d-" + snapshot


@dataclass(frozen=True)
class _Flight:
    request_id: str
    deadline_ms: int
    end_ns: int
    stale: Event = field(default_factory=Event)

    def remaining(self):
        # A wall-clock step backward must not grant extra inference time.
        return min(self.deadline_ms - gateway.utc_ms(), (self.end_ns - monotonic_ns()) // 1_000_000)

    def cancelled(self):
        return self.stale.is_set() or self.remaining() <= 0

    def rejection(self):
        if self.stale.is_set():
            return "STALE_REQUEST"
        if self.remaining() <= 0:
            return "REPLY_TIMEOUT"
        return None


_KNOWN_ERRORS = {
    "MISSING_OR_INVALID_KEY",
    "DUPLICATE_REQUEST",
    "DAILY_LIMIT_CHANGED",
    "SENSITIVE_MESSAGE",
    "INVALID_COST",
    "INVALID_CALL_LIMIT",
    "INVALID_OUTPUT_LIMIT",
    "UNKNOWN_BUDGET_SCHEMA",
    "BUDGET_IDENTITY_MISMATCH",
    "MESSAGE_CHANGED",
    "INVALID_FRAME",
    "INPUT_LIMIT",
    "PROTOCOL_VERSION",
}


def _completion(cid, item, result, receipt):
    # Only the locally committed receipt identifies this bill. Never forward a
    # provider envelope, extra fields, or an unbilled decision to the actor.
    check(type(result) is gateway.Result and receipt and receipt == result.receipt, "INVALID_RECEIPT")
    status = receipt["reason"] or receipt["status"]
    choice = result.choice
    if status == "CANDIDATE":
        check(
            receipt["allowed"]
            and not receipt["unknown"]
            and not receipt["overrun"]
            and type(choice) is dict
            and choice.keys() == {"finish_reason", "message"}
            and type(choice["message"]) is dict
            and choice["message"].keys() == {"role", "content"}
            and decode(choice, item)["action"] == result.action,
            "INVALID_RESULT",
        )
    else:
        check(choice is None and result.action is None, "INVALID_RESULT")
    issue = result.field_issue
    if issue is not None:
        check(status in REPLY_DIAGNOSTICS and describe(issue), "INVALID_RESULT")
    return Completion(cid, status, choice, receipt, issue)


class Worker:
    """Non-blocking handoff with no backlog. Even a finished reply occupies the slot until polled."""

    def __init__(self, profile, db_path, *, daily_limit=None, call_limit=None, expected_identity=None):
        self._profile = profile
        self._db_path = db_path
        # Legacy callers may still supply a cap. No daily cap is passed
        # to the decision or review gateway, including after a handover.
        if daily_limit is not None:
            positive(daily_limit, "INVALID_DAILY_LIMIT")
            diagnostics.emit("DAILY_LIMIT_IGNORED", "WARNING", currency=profile.currency)
        self._call_limit = call_limit
        self._identity = expected_identity
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fly-model")
        self._lock = Lock()
        self._pending = None
        self._closed = False

    @property
    def review_settings(self):
        """Immutable target and budget selected for this particular worker."""
        return self._profile, self._db_path, self._identity, None, self._call_limit

    @property
    def busy(self):
        with self._lock:
            return self._pending is not None

    def submit(self, item, *, deadline_ms):
        with self._lock:
            if self._closed or self._pending is not None:
                return False
            issued = monotonic_ns()
            left = min(
                integer(deadline_ms) - gateway.utc_ms(),
                self._profile.timeout_ms,
                integer(item.get("timeout_ms", self._profile.timeout_ms), minimum=1),
            )
            flight = _Flight(_request_id(item), deadline_ms, issued + left * 1_000_000)
            try:
                task = self._pool.submit(copy_context().run, self._execute, flight, deepcopy(item))
            except BaseException:
                # An executor may enqueue before failing to start its thread.
                flight.stale.set()
                raise
            self._pending = flight, task
            return True

    def _execute(self, flight, item):
        cid = flight.request_id
        receipt = None
        try:
            if reason := flight.rejection():
                return Completion(cid, reason)
            # Create and close this connection on the background thread, never
            # share the paper writer's connection or hold its transaction open.
            # A caller that opens the worker directly gets pinned on first
            # use. The runtime CLI passes the ID checked before starting.
            binding = {"expected_identity": self._identity} if self._identity is not None else {}
            with Budget(self._db_path, **binding) as ledger:
                self._identity = ledger.identity
                remaining = flight.remaining()
                if remaining <= 0 or flight.stale.is_set():
                    return Completion(
                        cid, "STALE_REQUEST" if flight.stale.is_set() else "REPLY_TIMEOUT"
                    )
                item["timeout_ms"] = remaining
                try:
                    result = gateway.call(
                        self._profile,
                        item,
                        ledger,
                        daily_limit=None,
                        call_limit=self._call_limit,
                        cancelled=flight.cancelled,
                    )
                except BaseException as exc:
                    # The gateway settles interruptions before propagating the
                    # exception. A duplicate belongs to the original attempt.
                    if type(exc) is not ValueError or exc.args != ("DUPLICATE_REQUEST",):
                        evidence = ledger.receipt(cid)
                        if evidence and evidence["status"] == "INTERRUPTED":
                            receipt = evidence
                    raise
                receipt = ledger.receipt(cid)
                return _completion(cid, item, result, receipt)
        except BaseException as exc:
            # Model exceptions may include headers, secrets or raw payloads.
            code = exc.args[0] if type(exc) is ValueError and exc.args else None
            if isinstance(exc, (sqlite3.Error, OSError)):
                code = "BUDGET_ERROR"
            elif type(code) is not str or code not in _KNOWN_ERRORS:
                code = "WORKER_ERROR"
            diagnostics.emit("MODEL_WORKER_FAILED", "ERROR", command_id=cid, reason=code)
            return Completion(cid, code, receipt=receipt)

    def supersede(self, request_id):
        with self._lock:
            if self._pending and self._pending[0].request_id == request_id:
                self._pending[0].stale.set()

    def poll(self):
        with self._lock:
            if self._pending is None or not self._pending[1].done():
                return None
            flight, task = self._pending
            self._pending = None
            result = task.result()
            # Cancellation can race a successful response. Retain billing evidence,
            # but never deliver its contents to the decision gate.
            if reason := flight.rejection():
                return Completion(flight.request_id, reason, receipt=result.receipt)
            return result

    def close(self):
        """Stop admission, drain the bounded call and leave its receipt available to poll."""
        with self._lock:
            self._closed = True
        self._pool.shutdown(wait=True)


class IdleWorker:
    """An explicit dry-run model. No threads, secrets, wall clock, network or billing."""

    def __init__(self):
        self._pending = None
        self._closed = False

    @property
    def busy(self):
        return self._pending is not None

    def submit(self, item, *, deadline_ms):
        if self._closed or self.busy:
            return False
        cid = _request_id(item)
        reply = dict(
            id=item["id"],
            action="WAIT",
            why="本地模拟等待",
            review="定时复核",
            next_min=item.get("default_minutes", 5),
        )
        if item.get("proposal_id"):
            reply = dict(id=item["proposal_id"], action="WAIT", why="本地模拟等待")
            if "OPEN" in item["actions"]:
                reply["intent"] = "NO_SETUP"
        if item.get("held"):
            reply["plan_state"] = "unknown"
        choice = dict(finish_reason="stop", message=dict(role="assistant", content=canonical(reply)))
        self._pending = Completion(cid, "CANDIDATE", choice)
        return True

    def supersede(self, request_id):
        if self._pending and self._pending.request_id == request_id:
            self._pending = Completion(request_id, "STALE_REQUEST")

    def poll(self):
        item, self._pending = self._pending, None
        return item

    def close(self):
        self._closed = True
