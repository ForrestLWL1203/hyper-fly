"""Compare dispatch, authorization and actual fills without sending a model request."""

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, localcontext

from fly.decision.context import Texts
from fly.market.model import digest
from fly.model import check
from fly.precision import CONTEXT, ZERO, decimal
from fly.runtime.totals import _text
from fly.strategies import payload

from .metrics import summarize
from .replay import ARMS, WAVE_ARMS, run


def _ratio(n, d):
    if n is None or not d:
        return None
    return _text(round(Decimal(n) / d, 6))


@dataclass(frozen=True)
class Meter:
    """Optional local text tokenizer. No provider wrapper, cache or reasoning estimate."""
    count: object
    name: str
    usd_per_million: tuple | None = None

    def __post_init__(self):
        check(callable(self.count) and self.name, "MISSING_TOKENIZER")
        rates = self.usd_per_million
        if rates is not None:
            check(len(rates) == 2 and all(decimal(r) >= 0 for r in rates), "INVALID_RATES")


def _cost(calls, closed, meter):
    plans = [r for r in calls if r["purpose"] in ("PLAN", "SUPPLEMENT") or "PLAN" in r["roles"]]
    n = sum(r["purpose"] != "SUPPLEMENT" for r in plans)
    received = [r for r in calls if r["returned"]]
    inputs = sum(r["input_tokens"] for r in calls) if meter else None
    outputs = sum(r["output_tokens"] for r in received) if meter else None
    total = inputs + outputs if meter and len(received) == len(calls) else None
    cost = None
    if total is not None and meter.usd_per_million:
        ir, out = map(decimal, meter.usd_per_million)
        cost = _text((ir * inputs + out * outputs) / 1_000_000)
    planning_tokens = (sum(r["input_tokens"] + r["output_tokens"] for r in plans)
                       if meter and all(r["returned"] for r in plans) else None)
    return dict(
        requests=len(calls), plans=n, purposes=dict(Counter(r["purpose"] for r in calls)),
        pending_or_interrupted=len(calls) - len(received),
        input_bytes=sum(r["input_bytes"] for r in calls),
        output_bytes=sum(r["output_bytes"] for r in received),
        input_text_tokens=inputs, returned_text_tokens=outputs,
        tokens_per_plan=_ratio(planning_tokens, n), tokens_per_closed_round=_ratio(total, closed),
        estimated_text_usd=cost, provider_charges_usd="0",
    )


def _entries(state, calls, unconfirmed):
    # Parent and its one bounded completion are one opening intent.
    orders = [o for o in state.orders.values() if o.action == "OPEN" and not o.parent]
    cases = []
    for order in orders:
        child = state.orders.get(order.order_id + "~ioc")
        if child and child.parent != order.order_id:
            child = None
        actual = order.filled + (child.filled if child else ZERO)
        final = child or order
        triggered = order.triggered_ms is not None
        if actual:
            result = "FILLED" if actual == order.qty else "PARTIAL"
        elif final.active:
            result = "AWAITING_TRIGGER" if final.awaiting_trigger else "WORKING"
        elif triggered:
            result = "TRIGGERED_UNFILLED"
        elif order.trigger:
            result = "NOT_TRIGGERED"
        else:
            result = "UNFILLED"
        cases.append(dict(
            command_id=order.command_id, at_ms=order.created_ms, result=result, reason=final.reason or None,
            direction="LONG" if order.side == 1 else "SHORT", limit_px=_text(order.limit_px),
            conditional=bool(order.trigger), triggered_ms=order.triggered_ms,
            confirmation_issues=unconfirmed.get(order.order_id, []),
            actual_btc=_text(actual), planned_btc=_text(order.qty),
        ))
    filled = sum(decimal(c["actual_btc"]) > 0 for c in cases)
    hit = [c for c in cases if c["triggered_ms"] is not None]
    triggered_fills = sum(decimal(c["actual_btc"]) > 0 for c in hit)
    conditional = sum(c["conditional"] for c in cases)
    attempts = sum(c["action"] == "OPEN" and c["returned"] for c in calls)
    return dict(
        requested=attempts, authorized=len(cases), conditional=conditional, triggered=len(hit),
        filled=filled, triggered_fills=triggered_fills, statuses=dict(Counter(c["result"] for c in cases)),
        authorization_rate=_ratio(len(cases), attempts), trigger_rate=_ratio(len(hit), conditional),
        fill_per_trigger=_ratio(triggered_fills, len(hit)), fill_per_authorization=_ratio(filled, len(cases)),
        cases=cases,
    )


def _terms(plan):
    """Ignore revisions of prose or identifiers when comparing executable proposals."""
    def normalized(value):
        if isinstance(value, dict):
            return {k: normalized(v) for k, v in value.items()}
        if isinstance(value, list):
            return [normalized(v) for v in value]
        if isinstance(value, str) and value.replace(".", "", 1).isdigit():
            return _text(decimal(value))
        return value

    return {name: digest({k: normalized(plan[k]) for k in keys if k in plan}) for name, keys in (
        ("ENTRY", ("action", "method", "direction", "basis_tf", "structure_tf", "anchor",
                   "opposite_anchor", "limit_px", "execution", "trigger", "ttl_ms", "rest_ttl_ms",
                   "await_close")),
        ("SIZE", ("qty", "leverage", "adds")),
        ("EXIT", ("invalidation", "stop_mark_px", "targets", "horizon_min", "on_horizon",
                  "management_event")),
    )}


def _wave(decisions):
    # Count an optional supplement against the original proposal. Keep
    # management requests separate, with their own current references.
    plans, management = {}, []
    for d in decisions:
        if key := d.get("proposal_id"):
            plans[key] = d
        elif d["purpose"] == "HOLD":
            management.append(d)
    statuses, impacts = Counter(), Counter()
    for d in plans.values():
        statuses[d.get("wave", {}).get("status", "OFF")] += 1
        if "wave_use" in d:
            impacts[d["wave_use"]["impact"]] += 1
    n, available, referenced = len(plans), statuses["AVAILABLE"], sum(impacts.values())
    held = Counter(d["wave_use"]["impact"] for d in management if "wave_use" in d)
    ready = sum(d.get("wave", {}).get("status") == "AVAILABLE" for d in management)
    return dict(plans=n, statuses=dict(statuses), available=available, referenced=referenced,
                availability=_ratio(available, n), reference_rate=_ratio(referenced, available),
                reported_impacts=dict(impacts), management=dict(
                    requests=len(management), available=ready, referenced=sum(held.values()),
                    reference_rate=_ratio(sum(held.values()), ready), reported_impacts=dict(held)))


def _report(store, calls, tape, meter, waves):
    results, checks, blocked = {}, Counter(), Counter()
    plans = {}
    events = Counter()
    stress = {}
    for _, log in store.decision_log():
        checks.update(r["code"] for r in log.get("checks", ()))
        if log.get("blocked"):
            blocked[log["blocked"]] += 1
        if result := log.get("result"):
            results[result["command_id"]] = result
            if result["outcome"] == "ACCEPTED" and result.get("notes", {}).get("continuation"):
                events["CONTINUATION"] += 1
            planning = log.get("planning", {})
            if (planning.get("status") in ("PROPOSED", "WAIT") and
                    result["outcome"] in ("APPROVED", "ACCEPTED")):
                plans[result["command_id"]] = planning["proposal"]
                if waves and (cases := planning.get("quote", {}).get("scenarios")):
                    stress[result["command_id"]] = max(ZERO, -min(decimal(s["stress_net_usd"]) for s in cases))
    decisions = []
    for call in calls:
        result = results.get(call["command_id"], {})
        decisions.append(dict(
            command_id=call["command_id"], at_ms=call["at_ms"], market_id=call["market_id"],
            purpose=call["purpose"], roles=call["roles"], method=call["method"],
            supporting=call["supporting"], direction=call["direction"],
            action=call["action"] if call["returned"] else None,
            outcome=result.get("outcome", "IN_FLIGHT"), reason=result.get("reason"),
            prompt_hash=call["prompt_hash"], reply_hash=call["reply_hash"] if call["returned"] else None,
        ))
        if waves:
            decision = decisions[-1]
            if "proposal_id" in call:
                decision["proposal_id"] = call["proposal_id"]
            if "wave" in call:
                decision["wave"] = call["wave"]
            proposal = plans.get(call["command_id"])
            if proposal:
                decision["terms"] = _terms(proposal)
                if call["command_id"] in stress:
                    decision["max_planned_loss_usd"] = _text(stress[call["command_id"]])
            if result.get("outcome") in ("APPROVED", "ACCEPTED"):
                notes = proposal or result.get("notes", {})
                if "wave" in notes:
                    decision["wave_use"] = {k: notes["wave"][k] for k in ("impact", "ref")}
                if "wave_issue" in notes:
                    decision["wave_issue"] = notes["wave_issue"]
    issues = {}
    for row in store.records():
        if row["kind"] == "ENTRY_UNCONFIRMED":
            issues.setdefault(row["order_id"], []).append(row["reason"])
        if row["kind"] in ("PROTECTION_TIGHTENED", "PLAN_ADDS_ACTIVATED"):
            events[row["kind"]] += 1
    account = summarize(store, start_ms=tape.start_ms, end_ms=tape.end_ms)
    report = dict(account=account, cost=_cost(calls, account["closed"], meter),
                  entries=_entries(store.state, calls, issues), decisions=decisions,
                  program_events=dict(checks), blocked=dict(blocked), fill_hash=digest(store.state.fills))
    if waves:
        # Compare actual executions, not group-specific plan/command identifiers.
        entries, managed = [], set()
        for f in store.state.fills:
            order = store.state.orders[f["order_id"]]
            if order.action == "OPEN":
                entries.append(dict(time_ms=f["time_ms"], side=f["side"], qty=_text(f["qty"]), px=_text(f["px"])))
            elif order.origin == "AI" and order.action in ("REDUCE", "ADD") and order.order_id not in managed:
                managed.add(order.order_id)
                key = "TREND" if order.add_kind == "ROLL" else order.add_kind
                events["REDUCE" if order.action == "REDUCE" else key + "_ADD"] += 1
        account["win_rate"] = _ratio(account["wins"], account["comparable"])
        account["max_planned_loss_usd"] = _text(max(stress.values())) if stress else None
        report.update(wave=_wave(decisions), opening_fills=entries, management_events=dict(events))
    return report


def _effects(trials):
    """Only compare a common cut. Once executions diverge, later contexts may differ."""
    def proposals(arm):
        return [d for d in trials[arm]["decisions"] if "terms" in d]

    b, c = proposals("B"), proposals("C")
    matched = unchanged = unattributed = 0
    changes = Counter()
    for before, after in zip(b, c):
        if (before["at_ms"], before["market_id"]) != (after["at_ms"], after["market_id"]):
            break
        matched += 1
        if before["terms"] == after["terms"]:
            unchanged += 1
            continue
        if "wave_use" not in after:
            unattributed += 1
        elif before["action"] != after["action"]:
            changes[after["action"]] += 1
        else:
            changes.update(k for k in after["terms"] if before["terms"][k] != after["terms"][k])
        break
    left, right = (trials[k]["opening_fills"] for k in ("C", "D"))
    return dict(common_plans=matched, unchanged=unchanged, changes_with_reference=dict(changes),
                unattributed=unattributed, unmatched_B=len(b)-matched, unmatched_C=len(c)-matched,
                same_opening_fills_CD=left == right if left or right else None)


def _delta(a, b):
    result = {}
    metrics = ("return_pct", "pf", "max_drawdown_pct", "fees_usd")
    if "wave" in a:
        metrics += ("equity_change_usd", "win_rate", "mean_return_pct", "max_planned_loss_usd")
    for section, keys in (("account", metrics),
                          ("entries", ("authorized", "triggered", "filled")),
                          ("cost", ("requests", "input_bytes", "output_bytes", "estimated_text_usd"))):
        for key in keys:
            x, y = a[section][key], b[section][key]
            result[key] = _text(Decimal(y) - Decimal(x)) if x is not None and y is not None else None
    return result


def compare(tape, *, factory, model_id, init=None, meter=None, waves=False):
    """factory() must return a fresh deterministic policy, isolated from the tape."""
    init = payload("aggressive") if init is None else init
    check(init.get("strategy") and "position" not in init and model_id, "INVALID_BASELINE_INIT")
    texts = Texts.read(trader=init["strategy"])
    check(type(waves) is bool, "INVALID_WAVE_EXPERIMENT")
    arms = WAVE_ARMS if waves else ARMS
    manifest = dict(
        model_id=model_id, start_ms=tape.start_ms, end_ms=tape.end_ms, rows=len(tape.rows),
        market_hash=digest(tape.rows), model_latency_ms=tape.latency_ms, init=init,
        root_hash=digest(texts.style), auto_review=False, wave=waves,
        tokenizer=meter.name if meter else None,
        text_usd_per_million=meter.usd_per_million if meter else None,
    )
    options = dict(init=init, texts=texts, factory=factory, count=meter.count if meter else None,
                   inspect=lambda s, calls: _report(s, calls, tape, meter, waves))
    with localcontext(CONTEXT):
        # A new stub and a new ledger per prefix and per trajectory. Prefix
        # checks do not contribute to the trajectories' dispatch counters.
        first = {arm: run(tape, arm, first_only=True, **options) for arm in arms}
        cuts = {(r["market_id"], r["at_ms"], r["cut"]["market"]) if r else None for r in first.values()}
        check(len(cuts) == 1, "DIFFERENT_STARTING_SNAPSHOT")
        if first["A"]:
            check(all(first["A"]["actions"] == first[group]["actions"] for group in arms[3:]),
                  "DIFFERENT_BASELINE_ACTIONS")
            if waves:
                check(first["C"].get("wave") == first["D"].get("wave"), "DIFFERENT_WAVE_SNAPSHOT")
        trials = {arm: run(tape, arm, **options) for arm in arms}
        for arm, report in trials.items():
            check(bool(first[arm]) == bool(report["decisions"]), "DISPATCH_DRIFT")
            if first[arm]:
                item, observed = first[arm], report["decisions"][0]
                check(item["prompt_hash"] == observed["prompt_hash"]
                      and (not observed["reply_hash"] or item["reply_hash"] == observed["reply_hash"]),
                      "STUB_DRIFT")
        snapshot = {arm: {k: r[k] for k in ("at_ms", "market_id", "action", "method", "direction",
                                            "supporting", "template_hash")} if r else None
                    for arm, r in first.items()}
        report = dict(manifest=manifest, initial_snapshot=snapshot, groups=trials, deltas=dict(
            plan_minus_legacy=_delta(trials["legacy"], trials["plan"]),
            B_minus_A=_delta(trials["A"], trials["B"])))
        if waves:
            for group in ("C", "D"):
                if first[group]:
                    snapshot[group]["wave"] = first[group].get("wave")
            report["deltas"].update(C_minus_B=_delta(trials["B"], trials["C"]),
                                    D_minus_C=_delta(trials["C"], trials["D"]))
            report["effects"] = _effects(trials)
        return report
