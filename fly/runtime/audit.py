"""Replay a live paper session and reconcile its model receipts without credentials or network."""

import argparse
from contextlib import ExitStack, closing
from decimal import Decimal, localcontext
import json
from pathlib import Path
import re
import sqlite3
import sys

from fly.decision.quality import review
from fly.market.model import canonical
from fly.model import check
from fly.models.budget import Budget, _MONEY, _add, _finish, _stats, _usage
from fly.models.gateway import _validate
from fly.precision import positive
from fly.report import summary
from fly.review.history import _path as _review_path
from fly.store import Store
from . import attribution, performance
from .accounting import session_costs, usage_window, verify_receipts


def _reprice(receipt):
    """Recompute from the price card locked at reservation, never today's rates."""
    usage = _usage(receipt["usage"])
    check(usage is not None, "INVALID_USAGE")
    cached = usage["cache_hit_tokens"] or 0
    ordinary = usage["input_tokens"] - cached
    with localcontext(_MONEY):
        cost = (
            ordinary * Decimal(receipt["input_price"])
            + cached * Decimal(receipt["cached_price"])
            + usage["output_tokens"] * Decimal(receipt["output_price"])
        ) / 1_000_000
        check(cost == Decimal(receipt["cost"]), "BUDGET_PRICE_MISMATCH")


def _evidence(store, cp):
    permissions, results, seen = {}, [], set()
    timeline, dispatched = [], {}
    periods = []
    applied_reviews = set()
    blocked = 0
    for batch, entry in store.decision_log():
        if "performance_closed" in entry:
            periods.append(entry["performance_closed"])
        if sample := entry.get("cooldown_window"):
            timeline.append(dict(batch=batch, kind="cooldown_window", at_ms=sample["end_ms"], **sample))
        if transition := entry.get("cooldown_transition"):
            timeline.append(dict(batch=batch, kind="liquidation_cooldown", **transition))
        if "review_applied" in entry:
            applied_reviews.add("review-" + entry["review_applied"]["id"])
        check(
            ("wake" in entry) == ("frame" in entry) and ("request_id" not in entry or "frame" in entry),
            "FRAME_MISMATCH",
        )
        # A delayed wake and the later fresh snapshot are distinct observations.
        # Never claim an old wake authorized the next command after a restart.
        for kind in ("deferred", "suppressed", "wake"):
            if kind in entry:
                wake = entry[kind]
                timeline.append(
                    dict(
                        batch=batch,
                        kind=kind,
                        at_ms=wake["at_ms"],
                        triggers=wake["reasons"],
                        reason=entry.get("deferred_reason"),
                    )
                )
        if "frame" in entry:
            frame = entry["frame"]
            if calendar := frame.get("calendar"):
                timeline[-1]["calendar"] = dict(
                    revision=calendar["revision"],
                    phase=calendar["phase"],
                    coverage_missing=calendar["coverage_missing"],
                    events=[e["event_id"] for e in calendar["events"]],
                )
            timeline[-1].update(
                snapshot=frame["id"],
                provider=entry["model"],
                config_version=frame["config_version"],
                template=frame["template_hash"],
                style=frame["style_hash"],
                blocked=entry.get("blocked"),
            )
            blocked += "request_id" not in entry
        if "request_id" in entry:
            cid = entry["request_id"]
            check(cid == _validate(frame) and cid not in permissions, "REQUEST_MISMATCH")
            permissions[cid] = (frame["held"], frame["actions"])
            dispatched[cid] = timeline[-1]
            dispatched[cid].update(command_id=cid, orders=[], trader=frame.get("strategy"))
            if "proposal_id" in frame:
                dispatched[cid]["proposal_id"] = frame["proposal_id"]
            if labels := frame.get("attribution"):
                dispatched[cid].update(purpose=labels["purpose"], roles=labels.get("roles", []),
                                       attempt=labels.get("attempt", 1))
            if labels := entry.get("request_context"):
                dispatched[cid].update(
                    trader=labels["trader"], model=labels["model"],
                    thinking=labels["thinking"], plan_id=labels["plan_id"],
                )
        if "result" in entry:
            result = entry["result"]
            cid = result["command_id"]
            check(
                cid in permissions and cid not in seen and cid == "d-" + result["snapshot_id"],
                "DECISION_MISMATCH",
            )
            check(
                result["model"] == dispatched[cid]["provider"]
                and result["snapshot_ms"] == dispatched[cid]["at_ms"],
                "DECISION_MISMATCH",
            )
            dispatched[cid].update(
                {
                    k: result.get(k)
                    for k in ("outcome", "action", "reason", "response_ms", "delay_ms", "next_min")
                }
            )
            if "proposal_id" in dispatched[cid] and (status := (result.get("notes") or {}).get("planning_status")):
                dispatched[cid]["planning_status"] = status
            seen.add(cid)
            results.append(result)
    pending = cp["in_flight"]
    check(
        permissions.keys() - seen == ({pending["command_id"]} if pending else set()), "DECISION_MISSING"
    )
    quality = review(store.state, permissions, results, blocked, pending)
    if active := cp["runtime"].get("performance"):
        periods.append(performance.summary(active))
    return results, quality, timeline, dispatched, applied_reviews, periods


def _reconcile(results, costs, dispatched):
    missing = 0
    for result in results:
        if result["model"] == "mock":
            continue
        if result["outcome"] in ("APPROVED", "ACCEPTED"):
            check(
                result.get("billing_status") == "CANDIDATE" and result.get("usage"),
                "MISSING_CANDIDATE_RECEIPT",
            )
        if result.get("billing_status") in (None, "NO_RECEIPT"):
            missing += 1
            continue
        check(costs is not None, "BUDGET_REQUIRED")
        receipt = costs.receipt(result["command_id"])
        check(receipt is not None, "BUDGET_RECEIPT_MISMATCH")
        dispatched[result["command_id"]].update(
            reserved_ms=receipt["now_ms"] if receipt["allowed"] else None,
            model=receipt["model"],
            thinking=receipt["thinking"],
            billing=receipt["status"],
            currency=receipt["currency"],
            usage_cost=result["actual"] if receipt["usage"] else None,
        )
        if receipt["usage"] is not None:
            _reprice(receipt)
    return missing


def _review_ids(out, session):
    """Read claimed calls, including ones that never produced a usable proposal."""
    path = _review_path(out)
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='attempts_v1'"
        ).fetchone():
            return []
        return [
            rid
            for (rid,) in db.execute(
                "SELECT request_id FROM attempts_v1 WHERE session=? ORDER BY end_ms", (session,)
            )
        ]


def _review_budget(out, session, costs, applied_reviews):
    """Join only this session's review claims to the same pinned budget snapshot."""
    ids = _review_ids(out, session)
    # A truncated or absent review DB cannot erase fees for changes already
    # evidenced by this paper ledger. Count known receipts, but withhold net
    # P&L since additional failed or unapplied attempts may also be missing.
    unclaimed = applied_reviews.difference(ids)
    ids.extend(sorted(unclaimed))
    currencies = {}
    missing = 0
    with localcontext(_MONEY):
        for rid in ids:
            check(
                type(rid) is str and re.fullmatch(r"review-[0-9a-f]{64}", rid),
                "INVALID_REVIEW_BILLING_ID",
            )
            row = costs.receipt(rid) if costs is not None else None
            if row is None:
                missing += 1
                continue
            if row["usage"] is not None:
                _reprice(row)
            currency = row["currency"]
            check(currency in ("CNY", "USD"), "INVALID_CURRENCY")
            if currency not in currencies:
                currencies[currency] = _stats()
            _add(currencies[currency], row)
        for stats in currencies.values():
            _finish(stats)
            stats["billed"] = stats["requests"] - stats["in_flight"]
        totals = {
            key: sum(stats[key] for stats in currencies.values())
            for key in ("requests", "billed", "denied", "not_sent", "in_flight", "unknown", "overruns")
        }
    return dict(
        scope="session",
        attempts=len(ids),
        missing_receipts=missing,
        missing_claims=len(unclaimed),
        currencies=currencies,
        **totals,
    )


def _net(account, budgets, expenses, pending, rate):
    """Never turn a reservation, a stale valuation or a missing FX rate into a profit."""
    if pending or any(
        b["in_flight"] or b["unknown"] or b["missing_receipts"] or b.get("missing_claims")
        for b in budgets
    ):
        return dict(net_usd=None, reason="INCOMPLETE_BILLING")
    if account["trading_net_usd"] is None:
        return dict(net_usd=None, reason="STALE_MARK")
    with localcontext(_MONEY):

        def usage(currency):
            return sum(
                Decimal(b["currencies"].get(currency, {}).get("usage_cost", "0")) for b in budgets
            )

        usd, cny = usage("USD"), usage("CNY")
        if cny and rate is None:
            return dict(net_usd=None, reason="CNY_PER_USD_REQUIRED")
        model = usd + (cny / rate if cny else 0)
        net = Decimal(account["trading_net_usd"]) - expenses - model
        return dict(net_usd=net, model_usd=model, cny_per_usd=rate, reason=None)


def _attach_orders(state, details, dispatched):
    planned = attribution.planned_adds(state)
    for oid, order in details.items():
        if order["origin"] not in ("AI", "REPLACE"):
            continue
        decision = dispatched.get(planned.get(oid, order["command_id"]))
        check(decision and decision.get("outcome") == "APPROVED", "ORDER_DECISION_MISMATCH")
        if oid in planned:
            # The original OPEN owns the whole contingent ladder. No new
            # model dispatch or bill exists for the program's ~add command.
            linked = decision["action"] == "OPEN" and decision.get("proposal_id") == order["decision_id"]
        elif decision["action"] == "MANAGE":
            linked = (order["action"] in ("ADD", "REDUCE")
                      and decision.get("plan_id", order["plan_id"]) == order["plan_id"])
        elif decision["action"] == "OPEN" and "proposal_id" in decision:
            linked = order["action"] == "OPEN" and decision["proposal_id"] == order["decision_id"]
        else:
            linked = decision["action"] == order["action"]
        check(linked, "ORDER_DECISION_MISMATCH")
        decision["orders"].append(
            dict(
                order_id=oid,
                status=order["status"],
                filled=order["filled"],
                fills=order["fill_count"],
                fee_usd=order["fee"],
                **({"action": "ADD", "planned": True} if oid in planned else {}),
            )
        )


def audit(out, db=None, *, cny_per_usd=None):
    rate = positive(cny_per_usd, "INVALID_FX") if cny_per_usd is not None else None
    with ExitStack() as stack:
        store = stack.enter_context(Store(Path(out) / "paper.sqlite", readonly=True))
        check(store.session_mode and store.state is not None, "NO_LIVE_SESSION")
        cp = store.decision_checkpoint()
        check(cp.get("sources") == "live" and "runtime" in cp, "NO_LIVE_SESSION")
        identity = cp["runtime"]["binding"].get("budget_id")
        costs = None
        if identity:
            check(db is not None, "BUDGET_REQUIRED")
            costs = stack.enter_context(Budget(db, expected_identity=identity, readonly=True))
        store.verify()
        verify_receipts(store, costs)
        results, quality, timeline, dispatched, applied_reviews, periods = _evidence(store, cp)
        budget = session_costs(results, costs, model=cp["model"])
        budget["missing_receipts"] = _reconcile(results, costs, dispatched)
        sid = cp["recorder"]["session"]
        review_budget = _review_budget(out, sid, costs, applied_reviews)
        # A breakdown of the same bills, never an extra term in net P&L. An
        # upgraded session may also have untagged legacy charges in the totals.
        tagged = usage_window(costs, session=sid, trader=None, start_ms=0, end_ms=None)
        paper = summary(store.state, store.records())
        _attach_orders(store.state, paper["order_details"], dispatched)
        account = store.state.account
        net = _net(quality["account"], (budget, review_budget), account.expenses, cp["in_flight"], rate)
        return dict(
            replay_verified=True,
            replay_boundary=store.replay_boundary(),
            through_batch=store.last_batch,
            through_ms=store.state.now,
            stopped=cp["runtime"]["closing"],
            in_flight=bool(cp["in_flight"]),
            cash_usd=account.cash,
            initial_cash_usd=account.initial_cash,
            expenses_usd=account.expenses,
            equity_usd=paper["account"]["equity"]
            if quality["account"]["unrealized_usd"] is not None
            else None,
            orders=paper["orders"],
            execution=paper["decisions"],
            fills=paper["fills"],
            exit_reasons=paper["exit_reasons"],
            timeline=timeline,
            performance=performance.report(store.state, periods, attribution.rounds(store.state, dispatched)),
            review=quality,
            budget=budget,
            review_budget=review_budget,
            **({"tagged_usage": tagged} if tagged is not None else {}),
            combined=net,
        )


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--out", type=Path, required=True, help="existing live paper session directory")
    cli.add_argument("--db", type=Path, help="original API budget database, required for paid sessions")
    cli.add_argument("--cny-per-usd", help="optional CNY per USD for combined net P&L")
    args = cli.parse_args(argv)
    try:
        data = audit(args.out, args.db, cny_per_usd=args.cny_per_usd)
        print(json.dumps(json.loads(canonical(data)), indent=2, ensure_ascii=False))
        return 0
    except (ArithmeticError, KeyError, OSError, ValueError, TypeError, sqlite3.Error) as exc:
        code = str(exc)
        print(
            "audit: "
            + (
                code
                if code.isascii()
                and code.replace("_", "").isalpha()
                and code.isupper()
                and len(code) < 64
                else "AUDIT_FAILED"
            ),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
