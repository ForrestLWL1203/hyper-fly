"""Join session decisions to the shared API budget by their immutable ticket ids."""

from decimal import Decimal, localcontext

from fly.decision.limits import _amount
from fly.model import check
from fly.models.budget import _MONEY, _add, _finish, _stats, _usage
from fly.models.catalog import KEYS


def usage_window(costs, *, session, trader, start_ms, end_ms):
    """Count each dispatch once by its primary purpose, independent of the decision log.

    A merged notification's other roles are descriptive only. Unknown receipts
    consume a conservative budget amount, never counted as measured spending.
    No matching tags means no evidence, not a zero-cost session.
    """
    if costs is None:
        return None
    dimensions = ("trader", "purpose", "attempt", "provider", "model", "thinking", "currency")
    counts = ("requests", "billed", "in_flight", "denied", "not_sent", "unknown",
              "input_tokens", "output_tokens", "failed", "retries")
    charges = ("usage_cost", "unknown_cost", "reserved")
    groups, currencies = {}, {}
    with localcontext(_MONEY):
        for row in costs.attributed_calls(session=session, trader=trader, start_ms=start_ms, end_ms=end_ms):
            key = tuple(row[name] for name in dimensions)
            if key not in groups:
                groups[key] = dict(_stats(), failed=0, retries=0, roles={})
            group = groups[key]
            _add(group, row)
            if row["reason"] is not None or row["status"] == "NOT_SENT":
                continue
            group["failed"] += row["cost"] is not None and row["status"] != "CANDIDATE"
            group["retries"] += row["attempt"] > 1
            for role in row["roles"]:
                group["roles"][role] = group["roles"].get(role, 0) + 1
        if not groups:
            return None
        breakdown = []
        for key, stats in sorted(groups.items()):
            _finish(stats)
            stats["billed"] = stats["requests"] - stats["in_flight"]
            group = dict(zip(dimensions, key))
            group.update({name: stats[name] for name in (*counts, *charges, "roles")})
            breakdown.append(group)
            by_currency = currencies.setdefault(group["currency"], dict.fromkeys(charges, Decimal(0)))
            for name in charges:
                by_currency[name] += Decimal(group[name])
        return dict(
            {name: sum(row[name] for row in breakdown) for name in counts},
            groups=breakdown,
            currencies={unit: {k: _amount(v) for k, v in sums.items()} for unit, sums in currencies.items()},
        )


def billing_fields(receipt):
    """Only export billing metadata. The paper loop owns the decision and its timing."""
    if receipt is None:
        return dict(actual=None, maximum=None, usage=None, charged=None, billing_status="NO_RECEIPT")
    status = receipt["status"]
    # The budget conservatively charges the reservation when usage is missing.
    # Keep that amount distinct from a cost calculated from reported usage.
    charged = "0" if status in ("DENIED", "NOT_SENT") else receipt["cost"]
    return dict(
        provider=receipt["provider"],
        model_name=receipt["model"],
        thinking=receipt["thinking"],
        currency=receipt["currency"],
        billing_status=status,
        maximum=receipt["maximum"],
        actual=None if receipt["unknown"] else charged,
        charged=charged,
        unknown=receipt["unknown"],
        overrun=receipt["overrun"],
        usage=_usage(receipt["usage"]),
        latency_ms=receipt["latency_ms"],
    )


def _checked_receipt(row, costs):
    """A reservation can settle later, but an already settled bill cannot change."""
    if row.get("reason") == "DUPLICATE_REQUEST" or row.get("model") == "mock":
        return None
    status = row.get("billing_status")
    known = status not in (None, "NO_RECEIPT")
    receipt = costs.receipt(row["command_id"]) if costs is not None else None
    if receipt is None:
        check(not known, "BUDGET_RECEIPT_MISMATCH")
        return None
    if row.get("model") in KEYS:
        check(row["model"] == receipt["provider"], "BUDGET_RECEIPT_MISMATCH")
    if known:
        fields = billing_fields(receipt)
        if status == "RESERVED":
            check(receipt["allowed"], "BUDGET_RECEIPT_MISMATCH")
            fixed = ("provider", "model_name", "thinking", "currency", "maximum")
        else:
            fixed = fields
        check(all(row.get(k) == fields[k] for k in fixed), "BUDGET_RECEIPT_MISMATCH")
    return receipt


def verify_receipts(store, costs):
    """Check known paper evidence before resuming, including after a DB rollback.

    Each lookup uses the primary key. A crash before dispatch can legitimately
    leave no row, while a RESERVED row is still charged against available funds.
    No missing or interrupted call is recreated here.
    """
    for _, evidence in store.decision_log():
        for kind in ("result", "late_receipt"):
            if kind in evidence:
                _checked_receipt(evidence[kind], costs)


def session_costs(results, costs, *, model):
    """Refresh late receipts without changing any gate decision or reading other runs.

    Top-level timeouts and delay describe the decision loop, including expiry
    before dispatch. Currency subtotals use the budget's own provider timings.
    """
    modes = {"mock" if model == "mock" else "api"}
    currencies = {}
    seen = set()
    count = len(results)
    timeouts = sum(row.get("reason") == "REPLY_TIMEOUT" for row in results)
    delays = [row["delay_ms"] for row in results if row.get("delay_ms") is not None]
    with localcontext(_MONEY):
        for row in results:
            provider = row.get("model")
            # Old fixture rows can have non-provider labels. A runtime row
            # always carries the provider that owned the original request.
            if provider not in KEYS and provider != "mock":
                provider = model
            modes.add("mock" if provider == "mock" else "api")
            if provider == "mock":
                continue
            cid = row["command_id"]
            receipt = _checked_receipt(row, costs)
            if receipt is None:
                continue
            row.update(billing_fields(receipt))
            if cid in seen:
                continue
            seen.add(cid)
            currency = receipt["currency"]
            if currency not in currencies:
                currencies[currency] = _stats()
            _add(currencies[currency], receipt)
        for stats in currencies.values():
            _finish(stats)
            stats["billed"] = stats["requests"] - stats["in_flight"]
        totals = {
            k: sum(stats[k] for stats in currencies.values())
            for k in ("requests", "billed", "denied", "not_sent", "in_flight", "unknown", "overruns")
        }
        return dict(
            scope="session",
            mode="mixed" if len(modes) > 1 else next(iter(modes)),
            decisions=count,
            timeouts=timeouts,
            timeout_pct=_amount(round(Decimal(timeouts) * 100 / count, 2)) if count else None,
            avg_delay_ms=sum(delays) // len(delays) if delays else None,
            currencies=currencies,
            **totals,
        )
