"""Durable per-currency cost accounting for externally billed model calls.

Commit a unique reservation before doing I/O. Settle it against the original
price card and UTC day. A caller dying mid-request leaves the claim intact.
"""

import json
from decimal import Context, Decimal, localcontext
from pathlib import Path
import re
import sqlite3
import sys
import time
from uuid import uuid4

from fly import diagnostics
from fly.decision.limits import REPLY_ID_ERRORS, _amount, _cost, _day
from fly.decision.response import output_limit
from fly.model import check, integer
from fly.models import token_totals
from fly.precision import ZERO
from fly.sqlite_tx import configure_connection, immediate
from fly.strategies import STRATEGIES


# Keep 38 fractional price digits plus the million divisor and enough integer
# headroom for 64-bit token counts and up to 64-bit many receipts.
_MONEY = Context(prec=110)
# V1 uses a NOT NULL text column. A non-numeric marker avoids inventing a
# huge finite spending limit, and leaves older numeric receipts untouched.
_UNLIMITED = "UNLIMITED"
FORMAT_ERRORS = frozenset(("NOT_JSON", "MISSING_TEXT", "INVALID_NEXT_MIN", "MISSING_PLAN_STATE"))
# Rejected managed replies. Keep these separate from the retryable format errors.
REPLY_DIAGNOSTICS = frozenset(
    "REPLY_JSON REPLY_FIELDS REPLY_PLAN_STATE REPLY_SCHEDULE REPLY_TEXT REPLY_TEXT_LIMIT "
    "REPLY_TTL REPLY_ORDER REPLY_SIZE_PRICE REPLY_WATCH REPLY_STOP REPLY_RISK "
    "REPLY_MANAGE REPLY_RANGE".split()
)
_STATUSES = (
    frozenset(
        "CANDIDATE REPLY_TIMEOUT TRANSPORT_ERROR AUTH_ERROR RATE_LIMITED INSUFFICIENT_BALANCE "
        "API_ERROR HTTP_REDIRECT "
        "SERVER_ERROR INVALID_RESPONSE OUTPUT_TOO_LARGE INVALID_USAGE INVALID_REPLY EMPTY TRUNCATED "
        "WRONG_ID NOT_ALLOWED NOT_COMPLETE SINGLE_ENTRY_REQUIRED EXPIRED INTERRUPTED".split()
    )
    | FORMAT_ERRORS
    | REPLY_DIAGNOSTICS
    | REPLY_ID_ERRORS
)
_TOKENS = ("input_tokens", "output_tokens", "cache_hit_tokens", "reasoning_tokens")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS model_calls_v1 (
    request_id TEXT PRIMARY KEY, now_ms INTEGER NOT NULL, day TEXT NOT NULL,
    provider TEXT NOT NULL, model TEXT NOT NULL, thinking TEXT NOT NULL,
    currency TEXT NOT NULL, daily_limit TEXT NOT NULL, call_limit TEXT,
    input_price TEXT NOT NULL, output_price TEXT NOT NULL, cached_price TEXT NOT NULL,
    input_estimate INTEGER NOT NULL, context_tokens INTEGER NOT NULL,
    output_cap INTEGER NOT NULL, min_output_tokens INTEGER NOT NULL,
    "limit" INTEGER NOT NULL, maximum TEXT NOT NULL,
    reason TEXT, status TEXT NOT NULL, usage TEXT, latency_ms INTEGER, cost TEXT,
    overrun INTEGER NOT NULL DEFAULT 0
)
"""
_TABLES = {"model_calls_v1", "model_budget_identity_v1"}
_PURPOSES = ("PLAN", "SUPPLEMENT", "HOLD", "CLOSE", "REVIEW")
_CALL_SCOPE = ("call_session", "call_trader", "call_purpose", "call_roles", "call_attempt")


def warn_daily_limit(option, currency):
    """Make legacy config changes visible before any new paid operation."""
    diagnostics.emit("DAILY_LIMIT_IGNORED", "WARNING", currency=currency)
    try:
        print(
            f"WARNING {option} is deprecated and ignored. API calls have no daily spending limit.",
            file=sys.stderr,
        )
    except (OSError, ValueError):
        # A closed operator terminal must not stop the running paper actor.
        pass


def _tables(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _identity(db, expected):
    rows = db.execute("SELECT id FROM model_budget_identity_v1").fetchmany(2)
    check(
        len(rows) == 1
        and type(rows[0][0]) is str
        and re.fullmatch("[a-f0-9]{32}", rows[0][0])
        and (expected is None or expected == rows[0][0]),
        "BUDGET_IDENTITY_MISMATCH",
    )
    return rows[0][0]


def _identifier(value):
    check(
        type(value) is str
        and re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", value)
        and not re.search(r"(?:^|[.:_-])(?:sk-[\w-]{12,}|AIza[\w-]{20,})", value, re.I),
        "INVALID_BILLING_ID",
    )


def _attribution(labels):
    """Dispatch metadata only. Do not record arbitrary frame or model content."""
    check(type(labels) is dict and {"session", "trader", "purpose"} <= labels.keys()
          <= {"session", "trader", "purpose", "roles", "attempt"}, "INVALID_CALL_ATTRIBUTION")
    _identifier(labels["session"])
    roles = labels.get("roles", [])
    attempt = labels.get("attempt", 1)
    check(labels["trader"] in (*STRATEGIES, "baseline") and labels["purpose"] in _PURPOSES
          and type(attempt) is int and attempt in (1, 2)
          and type(roles) is list and len(roles) <= len(_PURPOSES)
          and all(role in _PURPOSES for role in roles), "INVALID_CALL_ATTRIBUTION")
    roles = sorted(set(roles) - {labels["purpose"]})
    check("REVIEW" not in roles and (labels["purpose"] != "REVIEW" or not roles),
          "INVALID_CALL_ATTRIBUTION")
    return labels["session"], labels["trader"], labels["purpose"], json.dumps(roles), attempt


def _has_scope(db):
    return any(row[1] == "call_session" for row in db.execute("PRAGMA table_info(model_calls_v1)"))


def _usage(usage):
    """Invalid or missing billing evidence cannot release a reservation for free."""
    if type(usage) is not dict or usage.keys() != set(_TOKENS):
        return None
    try:
        prompt = integer(usage["input_tokens"], minimum=1)
        completion = integer(usage["output_tokens"])
        cache, reasoning = usage["cache_hit_tokens"], usage["reasoning_tokens"]
        if cache is not None and integer(cache) > prompt:
            return None
        if reasoning is not None and integer(reasoning) > completion:
            return None
    except ValueError:
        return None
    return {key: usage[key] for key in _TOKENS}


def _charge(prompt, completion, hit, input_price, output_price, cached_price):
    # Reasoning is already part of completion. Missing cache evidence earns no discount.
    return ((prompt - hit) * input_price + hit * cached_price + completion * output_price) / 1_000_000


def _stats():
    return dict(
        requests=0,
        denied=0,
        not_sent=0,
        in_flight=0,
        unknown=0,
        overruns=0,
        timeouts=0,
        latency_ms=0,
        input_tokens=0,
        output_tokens=0,
        cache_hit_tokens=0,
        reasoning_tokens=0,
        missing_cache=0,
        missing_reasoning=0,
        spent=ZERO,
        unknown_cost=ZERO,
        reserved=ZERO,
    )


def _add(stats, row):
    if row["reason"] is not None:
        stats["denied"] += 1
        return
    if row["status"] == "NOT_SENT":
        stats["not_sent"] += 1
        return
    stats["requests"] += 1
    if row["cost"] is None:
        stats["in_flight"] += 1
        stats["reserved"] += Decimal(row["maximum"])
        return
    stats["spent"] += Decimal(row["cost"])
    stats["overruns"] += row["overrun"]
    stats["timeouts"] += row["status"] == "REPLY_TIMEOUT"
    stats["latency_ms"] += row["latency_ms"]
    usage = row["usage"]
    if usage is None:
        stats["unknown"] += 1
        stats["unknown_cost"] += Decimal(row["cost"])
        return
    for key in _TOKENS:
        stats[key] += usage[key] or 0
    stats["missing_cache"] += usage["cache_hit_tokens"] is None
    stats["missing_reasoning"] += usage["reasoning_tokens"] is None


def _finish(stats):
    count = stats["requests"] - stats["in_flight"]
    stats["avg_latency_ms"] = stats["latency_ms"] // count if count else None
    stats["timeout_pct"] = (
        _amount(round(Decimal(stats["timeouts"]) * 100 / count, 2)) if count else None
    )
    stats["usage_cost"] = _amount(stats["spent"] - stats["unknown_cost"])
    stats["unknown_cost"] = _amount(stats["unknown_cost"])
    stats["spent"] = _amount(stats["spent"])
    stats["reserved"] = _amount(stats["reserved"])


class Budget:
    """Open one connection per worker. No network calls inside a transaction.

    A first unbound open creates an ID for a new or legacy ledger in the same
    transaction as its schema. Bound opens never create or migrate a ledger.
    A path alone cannot distinguish a resumed budget from an empty replacement.
    """

    def __init__(self, path, *, expected_identity=None, readonly=False):
        path = Path(path).resolve()
        check(not readonly or expected_identity is not None, "BUDGET_IDENTITY_MISMATCH")
        if expected_identity is None:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                path.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                pass
        else:
            check(type(expected_identity) is str and path.is_file(), "BUDGET_IDENTITY_MISMATCH")
        mode = "ro" if readonly else "rw"
        self.account_dir = path.parent if path.name == "costs.sqlite" and not readonly else None
        self.db = sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            if readonly:
                # Pin receipts for the whole audit, including any late settlements.
                self.db.execute("BEGIN")
            tables = _tables(self.db)
            if expected_identity is not None:
                check(tables == _TABLES, "BUDGET_IDENTITY_MISMATCH")
                self.identity = _identity(self.db, expected_identity)
                if readonly:
                    return
            else:
                check(tables in (set(), {"model_calls_v1"}, _TABLES), "UNKNOWN_BUDGET_SCHEMA")
            # Simultaneous first opens can race during WAL promotion. SQLite
            # can return BUSY for this pragma without applying busy_timeout.
            for attempt in range(4):
                try:
                    configure_connection(self.db, busy_timeout_ms=3000)
                    break
                except sqlite3.OperationalError as exc:
                    code = getattr(exc, "sqlite_errorcode", 0) & 255
                    if attempt == 3 or code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise
                    time.sleep(0.01 * 2**attempt)
            if expected_identity is None:
                with immediate(self.db):
                    # Another opener may have initialized the file while we
                    # waited for the write lock. Never overwrite its identity.
                    current = _tables(self.db)
                    check(current in (set(), {"model_calls_v1"}, _TABLES), "UNKNOWN_BUDGET_SCHEMA")
                    self.db.execute(_SCHEMA)
                    self.db.execute(
                        "CREATE INDEX IF NOT EXISTS model_billing_day ON model_calls_v1(day,currency)"
                    )
                    if current != _TABLES:
                        self.db.execute(
                            "CREATE TABLE model_budget_identity_v1 ("
                            "slot INTEGER PRIMARY KEY CHECK(slot=1), id TEXT NOT NULL)"
                        )
                        self.db.execute(
                            "INSERT INTO model_budget_identity_v1 VALUES(1,?)", (uuid4().hex,)
                        )
                    self.identity = _identity(self.db, None)
            self._sync_totals()
        except BaseException:
            self.close()
            raise

    def _sync_totals(self):
        # Never turn a successful settlement into a retry if the projection is busy.
        if self.account_dir is not None:
            try:
                token_totals.sync(self.account_dir, self)
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, OverflowError) as exc:
                diagnostics.emit("TOKEN_TOTALS_PENDING", "WARNING", error_type=type(exc).__name__, throttle=True)

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def reserve(
        self,
        request_id,
        now_ms,
        *,
        provider,
        model,
        thinking,
        currency,
        daily_limit=None,
        call_limit=None,
        input_tokens,
        context_tokens,
        output_tokens,
        min_output_tokens,
        input_price,
        output_price,
        cached_price,
        attribution=None,
    ):
        """Atomically reserve worst case cost or durably record one denied request."""
        day = _day(now_ms)
        scope = _attribution(attribution) if attribution is not None else None
        for value in (request_id, model, thinking):
            _identifier(value)
        check(provider in ("deepseek", "qwen", "gpt", "gemini"), "INVALID_PROVIDER")
        check(currency in ("CNY", "USD"), "INVALID_CURRENCY")
        for number in (input_tokens, context_tokens, output_tokens, min_output_tokens):
            integer(number, minimum=1)
        check(min_output_tokens <= output_tokens, "INVALID_OUTPUT_LIMIT")
        cap = None if daily_limit is None else _cost(daily_limit)
        pin, pout, cached = map(_cost, (input_price, output_price, cached_price))
        single = None if call_limit is None else _cost(call_limit)
        check(single is None or single > 0, "INVALID_CALL_LIMIT")
        check((cap is None or cap > 0) and pin > 0 and pout > 0 and cached <= pin, "INVALID_COST")

        with immediate(self.db), localcontext(_MONEY):
            _identity(self.db, self.identity)
            existing = self.db.execute("SELECT 1 FROM model_calls_v1 WHERE request_id=?", (request_id,))
            check(existing.fetchone() is None, "DUPLICATE_REQUEST")
            remaining, overrun = cap, False
            if cap is not None:
                # Compatibility for explicit capped offline simulations. Live
                # decisions/reviews no longer read or inherit a daily cap.
                for row in self.db.execute(
                    "SELECT daily_limit,COALESCE(cost,maximum),overrun FROM model_calls_v1 "
                    "WHERE day=? AND currency=?",
                    (day, currency),
                ):
                    check(row[0] == _UNLIMITED or Decimal(row[0]) == cap, "DAILY_LIMIT_CHANGED")
                    remaining -= Decimal(row[1])
                    overrun |= bool(row[2])
                remaining = max(ZERO, remaining)
            per_call_binds = single is not None and (remaining is None or single < remaining)
            limit = output_limit(
                input_tokens,
                context_tokens=context_tokens,
                output_tokens=output_tokens,
                remaining=single if per_call_binds else remaining,
                input_per_million=pin,
                output_per_million=pout,
            )
            reason = None
            if overrun:
                reason = "COST_OVERRUN"
            elif context_tokens - input_tokens < min_output_tokens:
                reason = "CONTEXT_EXHAUSTED"
            elif limit < min_output_tokens:
                reason = "CALL_LIMIT_TOO_LOW" if per_call_binds else "BUDGET_EXHAUSTED"
            if reason:
                limit, maximum = 0, "0"
            else:
                maximum = _amount(_charge(input_tokens, limit, 0, pin, pout, cached))
            self.db.execute(
                "INSERT INTO model_calls_v1 (request_id,now_ms,day,provider,model,thinking,currency,call_limit,"
                "daily_limit,input_price,output_price,cached_price,input_estimate,context_tokens,"
                'output_cap,min_output_tokens,"limit",maximum,reason,status) '
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    request_id,
                    now_ms,
                    day,
                    provider,
                    model,
                    thinking,
                    currency,
                    call_limit,
                    _UNLIMITED if cap is None else _amount(cap),
                    input_price,
                    output_price,
                    cached_price,
                    input_tokens,
                    context_tokens,
                    output_tokens,
                    min_output_tokens,
                    limit,
                    maximum,
                    reason,
                    "DENIED" if reason else "RESERVED",
                ),
            )
            if scope is not None:
                # Upgrade only on an actual tagged claim, inside the reservation's
                # write lock. A failed migration rolls back the claim as well.
                if not _has_scope(self.db):
                    for field in _CALL_SCOPE:
                        kind = "INTEGER" if field == "call_attempt" else "TEXT"
                        self.db.execute(f"ALTER TABLE model_calls_v1 ADD COLUMN {field} {kind}")
                    self.db.execute(
                        "CREATE INDEX model_call_window ON model_calls_v1(call_session,call_trader,now_ms)"
                    )
                self.db.execute(
                    "UPDATE model_calls_v1 SET call_session=?,call_trader=?,call_purpose=?,"
                    "call_roles=?,call_attempt=? WHERE request_id=?", (*scope, request_id),
                )
            return dict(allowed=reason is None, limit=limit, maximum=maximum, reason=reason)

    def attributed_calls(self, *, session, trader, start_ms, end_ms):
        """Stream tagged claims by dispatch time. Never guess a style for a legacy receipt."""
        _identifier(session)
        if not _has_scope(self.db):
            return
        sql = ("SELECT request_id,now_ms,call_trader AS trader,call_purpose AS purpose,call_roles AS roles,"
               "call_attempt AS attempt,provider,model,thinking,currency,reason,status,usage,"
               "cost,maximum,overrun,latency_ms FROM model_calls_v1 WHERE call_session=?")
        args = [session]
        if trader is not None:
            sql += " AND call_trader=?"
            args.append(trader)
        sql += " AND now_ms>=?"
        args.append(integer(start_ms))
        if end_ms is not None:
            sql += " AND now_ms<?"
            args.append(integer(end_ms))
        for row in self.db.execute(sql, args):
            yield dict(row, roles=json.loads(row["roles"]),
                       usage=json.loads(row["usage"]) if row["usage"] else None)

    def receipt(self, request_id):
        _identifier(request_id)
        row = self.db.execute(
            "SELECT * FROM model_calls_v1 WHERE request_id=?", (request_id,)
        ).fetchone()
        if row is None:
            return None
        return dict(
            {key: row[key] for key in row.keys() if key not in _CALL_SCOPE},
            daily_limit=None if row["daily_limit"] == _UNLIMITED else row["daily_limit"],
            allowed=row["reason"] is None,
            overrun=bool(row["overrun"]),
            unknown=row["status"] != "NOT_SENT" and row["cost"] is not None and row["usage"] is None,
            usage=json.loads(row["usage"]) if row["usage"] else None,
        )

    def release_unsent(self, request_id, *, latency_ms):
        """Only for proven pre-POST cancellation. Preserve the id to prevent retries.

        Never infer this from a timeout, a missing bill or a model-supplied status.
        """
        _identifier(request_id)
        integer(latency_ms)
        with immediate(self.db):
            changed = self.db.execute(
                "UPDATE model_calls_v1 SET status='NOT_SENT',cost='0',latency_ms=? "
                "WHERE request_id=? AND status='RESERVED'",
                (latency_ms, request_id),
            )
            check(changed.rowcount == 1, "NOT_RESERVED")
            receipt = self.receipt(request_id)
        self._sync_totals()
        return receipt

    def settle(self, request_id, *, usage, status, latency_ms):
        """Book received usage even on invalid replies. Count a missing bill at maximum."""
        integer(latency_ms)
        usage = _usage(usage)
        if type(status) is not str or status not in _STATUSES:
            status = "INVALID_REPLY"
        with immediate(self.db), localcontext(_MONEY):
            r = self.receipt(request_id)
            check(r is not None and r["status"] == "RESERVED", "NOT_RESERVED")
            maximum = cost = Decimal(r["maximum"])
            if usage is not None:
                cost = _charge(
                    usage["input_tokens"],
                    usage["output_tokens"],
                    usage["cache_hit_tokens"] or 0,
                    Decimal(r["input_price"]),
                    Decimal(r["output_price"]),
                    Decimal(r["cached_price"]),
                )
            if cost > maximum and status == "CANDIDATE":
                status = "COST_OVERRUN"
            self.db.execute(
                "UPDATE model_calls_v1 SET usage=?,status=?,latency_ms=?,cost=?,overrun=? WHERE request_id=?",
                (
                    json.dumps(usage) if usage else None,
                    status,
                    latency_ms,
                    _amount(cost),
                    int(cost > maximum),
                    request_id,
                ),
            )
            receipt = self.receipt(request_id)
        self._sync_totals()
        return receipt

    def summary(self):
        """One consistent read. Unknown charges are included in spent, outstanding in reserved."""
        days = {}
        with localcontext(_MONEY):
            for row in self.db.execute(
                "SELECT * FROM model_calls_v1 ORDER BY day,currency,provider,model"
            ):
                day = days.setdefault(row["day"], {})
                currency = row["currency"]
                if currency not in day:
                    day[currency] = dict(_stats(), daily_limit=row["daily_limit"], models={})
                total = day[currency]
                # A day spanning the migration includes every charge, but
                # the old cap no longer defines an available balance.
                if row["daily_limit"] == _UNLIMITED:
                    total["daily_limit"] = None
                key = row["provider"] + "/" + row["model"]
                if key not in total["models"]:
                    total["models"][key] = _stats()
                info = dict(row)
                info["usage"] = json.loads(row["usage"]) if row["usage"] else None
                _add(total, info)
                _add(total["models"][key], info)
            for day in days.values():
                for total in day.values():
                    cap = total["daily_limit"]
                    total["remaining"] = (
                        None
                        if cap is None
                        else _amount(Decimal(cap) - total["spent"] - total["reserved"])
                    )
                    _finish(total)
                    for model in total["models"].values():
                        _finish(model)
        return {"days": days}
