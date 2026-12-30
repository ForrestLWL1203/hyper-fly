"""A single running observation per paper account. Never input to orders or prompts.

Each completed interval is committed once with the decision journal. Its returns
use the equity known at the time. Closed trade statistics are computed separately
from the settled ledger, so a late funding receipt can still correct a past win.
"""

from collections import defaultdict
from decimal import Decimal, localcontext

from fly.precision import ZERO
from fly.review.counterfactual import funding_complete
from . import totals

_MODEL = ("trader", "provider", "model", "thinking")
_VERSION = (*_MODEL, "style_hash", "template_hash", "config_version")


def _identity(log):
    frame, labels = log["frame"], log["request_context"]
    return dict(
        trader=labels["trader"],
        provider=log["model"],
        model=labels["model"],
        thinking=labels["thinking"],
        style_hash=frame["style_hash"],
        template_hash=frame["template_hash"],
        config_version=frame["config_version"],
    )


def _percent(first, last):
    if first is not None and last is not None and Decimal(first) > 0:
        return (Decimal(last) - Decimal(first)) * 100 / Decimal(first)


def _display(value):
    return totals._text(round(value, 6)) if value is not None else None


def _delta(start, end, key):
    if start[key] is not None and end[key] is not None:
        return totals._text(Decimal(end[key]) - Decimal(start[key]))


def summary(period):
    """Only compare identical, positive-duration endpoints. BTC is a price index."""
    if not period:
        return None
    with localcontext(totals._MONEY):
        start, end = period["start"], period["end"]
        account = btc = difference = None
        if end["ms"] > start["ms"]:
            account = _percent(start["equity"], end["equity"])
            btc = _percent(start["mark"], end["mark"])
            if account is not None and btc is not None:
                difference = account - btc
        return dict(
            **period["version"],
            start_ms=start["ms"],
            end_ms=end["ms"],
            requests=period["requests"],
            interrupted=period["interrupted"],
            start_mark=start["mark"],
            end_mark=end["mark"],
            start_equity_usd=start["equity"],
            end_equity_usd=end["equity"],
            equity_change_usd=_delta(start, end, "equity"),
            fees_usd=_delta(start, end, "fees"),
            funding_usd=_delta(start, end, "funding"),
            observed_max_drawdown_pct=_display(Decimal(period["drawdown"])),
            account_return_pct=_display(account),
            btc_return_pct=_display(btc),
            difference_pp=_display(difference),
        )


def observe(previous, state, account, log):
    """Fold only the current committed cut. No history scans, writes or new timers."""
    current = previous
    version = _identity(log) if "request_id" in log else None
    if not current and not version:
        return None
    interrupted = log.get("transition", {}).get("kind") in ("RESUME", "STALL")
    if interrupted and current and not state.plan:
        # Do not charge an idle trader for BTC movement while the service was off.
        log["performance_closed"] = summary(current)
        current = None
    point = dict(
        ms=state.now,
        mark=totals._text(state.mark) if state.fresh("Mark") else None,
        equity=account["equity_usd"],
        fees=account["fees_usd"],
        funding=account["funding_usd"],
    )
    if current:
        current = dict(current, end=point)
        if interrupted or point["mark"] is None:
            current["interrupted"] = True
        if point["equity"] is not None:
            with localcontext(totals._MONEY):
                peak = current["peak"]
                if peak is None or Decimal(point["equity"]) > Decimal(peak):
                    current["peak"] = point["equity"]
                elif Decimal(peak) > 0:
                    dd = -_percent(peak, point["equity"])
                    if dd > Decimal(current["drawdown"]):
                        current["drawdown"] = totals._text(dd)
        idle = state.mode == "STOPPED" or (state.mode == "PAUSED" and not state.plan)
        if idle or (version and version != current["version"]):
            log["performance_closed"] = summary(current)
            current = None
    if version:
        if not current:
            current = dict(
                version=version, start=point, end=point, requests=0, peak=point["equity"],
                drawdown="0", interrupted=point["mark"] is None,
            )
        current["requests"] += 1
    return current


def _group():
    return dict(closed=totals._quality(), fees_usd="0", funding_usd="0", worst_drawdown=None)


def _closed(group):
    metrics = totals._metrics(group["closed"])
    fields = (
        "rounds", "wins", "losses", "flats", "net_usd", "win_rate_pct", "avg_net_usd",
        "payoff_ratio", "profit_factor", "net_without_best_win_usd",
    )
    return {k: metrics[k] for k in fields} | dict(
        fees_usd=group["fees_usd"], funding_usd=group["funding_usd"]
    )


def _summaries(groups):
    return [
        dict(key, closed=_closed(group), max_period_drawdown_pct=group["worst_drawdown"])
        for key, group in groups.items()
    ]


def report(state, periods, labels):
    """Group once on offline audit, including idle versions and older labelled trades."""
    versions, models = defaultdict(_group), defaultdict(_group)

    def groups(version):
        for index, keys in ((versions, _VERSION), (models, _MODEL)):
            yield index[tuple((k, version[k]) for k in keys)]

    for period in periods:
        for bucket in groups(period):
            # Never splice the equity peaks of disjoint uses of a prompt.
            value = period["observed_max_drawdown_pct"]
            prior = bucket["worst_drawdown"]
            if value is not None and (prior is None or Decimal(value) > Decimal(prior)):
                bucket["worst_drawdown"] = value
    separate = defaultdict(_group)
    fees, funding = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    roles, settled = {}, set()
    with localcontext(totals._MONEY):
        for fill in state.fills:
            pid = fill["plan_id"]
            roles.setdefault(pid, fill["role"])
            fees[pid] += fill["fee"]
        for receipt in state.funding:
            settled.add(receipt["settlement_ms"])
            funding[receipt["plan_id"]] += receipt["amount"]
        for row in state.rounds:
            pid = row["plan_id"]
            if pid == state.seed_plan:
                continue
            tag = labels[pid]
            if tag["mixed"]:
                reason = "mixed"
            elif tag["incomplete"] or not tag["entry"]:
                reason = "unknown"
            elif row["uncertain"]:
                reason = "uncertain"
            elif not funding_complete(row["opened_ms"], row["closed_ms"], roles.get(pid), settled):
                reason = "missing_funding"
            else:
                reason = None
            tag.update(net_usd=totals._text(row["net"]), excluded=reason)
            targets = (separate[reason],) if reason else groups(tag["entry"])
            for target in targets:
                totals._close(target["closed"], row)
                totals._add(target, "fees_usd", fees[pid])
                totals._add(target, "funding_usd", funding[pid])
        return dict(
            periods=periods,
            versions=_summaries(versions),
            models=_summaries(models),
            excluded={reason: _closed(data) for reason, data in separate.items()},
            rounds=labels,
        )
