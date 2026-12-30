"""Offline model call costs and bounded retry times. No clock or scheduling side effects."""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Context, Decimal, localcontext

from fly.model import check, integer
from fly.precision import ZERO, decimal


_EPOCH = date(1970, 1, 1)
_DAY_MS = 86_400_000
# decimal() accepts up to 19 whole digits and 38 fractional places. Even
# summing 2**63 calls needs at most 76 places, including the smallest charges.
_COSTS = Context(prec=80)
# These are provider response errors before a decision reaches the gate.
# A stale ticket or a failed local binding (WRONG_ID) is never retried.
REPLY_ID_ERRORS = frozenset({
    "REPLY_NOT_OBJECT", "REPLY_ID_MISSING", "REPLY_ID_INVALID", "REPLY_ID_MISMATCH",
})
_RETRYABLE = frozenset(
    {
        "EMPTY",
        "TRUNCATED",
        "NOT_JSON",
        "NOT_COMPLETE",
        "TRANSPORT_ERROR",
        "REPLY_TIMEOUT",
        "INVALID_MESSAGE",
        "INVALID_NEXT_MIN",
        "INVALID_FIELDS",
        "INVALID_TEXT",
        "INVALID_WATCH",
        "MISSING_TEXT",
        "MISSING_TTL",
        "MISSING_ORDER",
        "MISSING_OPEN",
        "MISSING_LEG",
        "MISSING_PLAN_STATE",
        "MISSING_FIELD",
        "MISSING_LEG_FIELDS",
    }
)


def _cost(value):
    check(type(value) is str and not value.startswith("-"), "INVALID_COST")
    return decimal(value, "INVALID_COST")


def _amount(value):
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _day(now):
    days = integer(now) // _DAY_MS
    check(days <= (date.max - _EPOCH).days, "INVALID_DAY")
    return (_EPOCH + timedelta(days=days)).isoformat()


def _request_id(key):
    check(type(key) is str and key.strip() and key.isprintable(), "INVALID_REQUEST_ID")


@dataclass
class _Day:
    requests: int = 0
    denied: int = 0
    in_flight: int = 0
    unknown: int = 0
    reserved: Decimal = ZERO
    spent: Decimal = ZERO


class Limits:
    """Owned by the serial paper loop. All amounts use one caller-selected unit."""

    def __init__(self, *, daily_limit=None, max_retries=2, retry_ms=1000):
        self._limit = None if daily_limit is None else _cost(daily_limit)
        self._max_retries = integer(max_retries)
        # After 63 doublings even a 1 ms delay is outside the paper clock.
        check(self.max_retries <= 63, "INVALID_MAX_RETRIES")
        self._retry_ms = integer(retry_ms, minimum=1)
        self._days = {}
        self._requests = {}
        self._history = []

    @property
    def daily_limit(self):
        return None if self._limit is None else format(self._limit, "f")

    @property
    def max_retries(self):
        return self._max_retries

    @property
    def retry_ms(self):
        return self._retry_ms

    def reserve(self, request_id: str, now: int, maximum: str) -> bool:
        """Claim a unique ID even when denied. Only admitted calls hold funds."""
        _request_id(request_id)
        check(request_id not in self._requests, "DUPLICATE_REQUEST")
        name, cost = _day(now), _cost(maximum)
        day = self._days.setdefault(name, _Day())
        with localcontext(_COSTS):
            accepted = self._limit is None or day.spent + day.reserved + cost <= self._limit
            if accepted:
                day.requests += 1
                day.in_flight += 1
                day.reserved += cost
            else:
                day.denied += 1
        self._requests[request_id] = (day, cost) if accepted else None
        self._history.append(dict(request_id=request_id, now=now, maximum=maximum, accepted=accepted))
        return accepted

    def settle(self, request_id: str, actual: str | None) -> None:
        """Release the original day's reservation, charging the maximum on missing evidence."""
        _request_id(request_id)
        pending = self._requests.get(request_id)
        check(pending is not None, "NOT_RESERVED")
        day, maximum = pending
        cost = maximum if actual is None else _cost(actual)
        check(cost <= maximum, "COST_EXCEEDS_RESERVATION")
        with localcontext(_COSTS):
            day.reserved -= maximum
            day.spent += cost
        day.in_flight -= 1
        day.unknown += int(actual is None)
        self._requests[request_id] = None
        self._history.append(dict(request_id=request_id, actual=actual))

    def retry_at(self, reason: str, *, now: int, attempt: int) -> int | None:
        """First failure is attempt zero. Never retry a rejected order or stale decision."""
        integer(now)
        integer(attempt)
        if attempt >= self.max_retries or not isinstance(reason, str):
            return None
        if reason in REPLY_ID_ERRORS:
            # Allow one new snapshot, never reuse the mismatched answer.
            if attempt:
                return None
        elif reason not in _RETRYABLE:
            return None
        when = now + (self.retry_ms << attempt)
        return when if when < 2**63 else None

    def summary(self) -> dict:
        days = {}
        with localcontext(_COSTS):
            for name, day in sorted(self._days.items()):
                remaining = None
                if self._limit is not None:
                    remaining = _amount(self._limit - day.spent - day.reserved)
                days[name] = dict(
                    requests=day.requests,
                    denied=day.denied,
                    in_flight=day.in_flight,
                    unknown=day.unknown,
                    reserved=_amount(day.reserved),
                    spent=_amount(day.spent),
                    remaining=remaining,
                )
        return dict(daily_limit=self.daily_limit, days=days)

    def to_dict(self) -> dict:
        return dict(
            version=1,
            daily_limit=self.daily_limit,
            max_retries=self.max_retries,
            retry_ms=self.retry_ms,
            history=[entry.copy() for entry in self._history],
        )

    @classmethod
    def from_dict(cls, data):
        """Replay reservations in order, verifying original admissions without trusting totals."""
        check(
            type(data) is dict
            and set(data) == {"version", "daily_limit", "max_retries", "retry_ms", "history"}
            and type(data["version"]) is int
            and data["version"] == 1
            and type(data["history"]) is list,
            "INVALID_LIMITS_STATE",
        )
        result = cls(
            daily_limit=data["daily_limit"], max_retries=data["max_retries"], retry_ms=data["retry_ms"]
        )
        for row in data["history"]:
            check(type(row) is dict, "INVALID_LIMITS_STATE")
            if set(row) == {"request_id", "actual"}:
                result.settle(row["request_id"], row["actual"])
            else:
                check(set(row) == {"request_id", "now", "maximum", "accepted"}, "INVALID_LIMITS_STATE")
                allowed = result.reserve(row["request_id"], row["now"], row["maximum"])
                check(allowed is row["accepted"], "INVALID_LIMITS_STATE")
        return result
