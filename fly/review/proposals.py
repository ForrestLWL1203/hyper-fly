"""Attribution for proposal.1 using only the mandate and this cut's replay."""

from collections import Counter, defaultdict
from copy import copy

from fly.ledger import apply_fill
from fly.precision import ZERO
from . import waves


def supplement(row):
    """The internal WAIT envelope requests another draft, not a trading decision."""
    return (row.get("notes") or {}).get("planning_status") == "SUPPLEMENT"


def _status(order, remainder=ZERO):
    filled = order.filled + remainder
    if filled:
        return "FILLED" if filled == order.qty else "PARTIAL"
    if order.active:
        return "AWAITING_TRIGGER" if order.awaiting_trigger else "WORKING"
    if order.triggered_ms is not None:
        return "TRIGGERED_UNFILLED"
    if order.reason in ("EXPIRY", "EXPIRED", "TRIGGER_EXPIRED", "ENTRY_TIMEOUT"):
        return "EXPIRED"
    return "UNFILLED"


def _leg(spec, order, reason):
    leg = {k: spec[k] for k in ("kind", "qty", "at_px", "limit_px", "stop_mark_px",
                                "execution", "ttl_ms", "rest_ttl_ms") if k in spec}
    if not order:
        return dict(leg, status="NOT_SUBMITTED", reason=reason or "PENDING")
    return dict(leg, status=_status(order), filled_btc=order.filled, reason=order.reason or None)


def _exposure(account, stop):
    # Gross downside at the effective hard stop, not a prediction of slippage,
    # a fee-adjusted loss, or a new risk/admission decision.
    return dict(avg=account.entry_px, stop=stop, gross_to_stop_usd=max(ZERO, -account.unrealized(stop)))


def _by_method(cases):
    groups = defaultdict(list)
    for case in cases:
        minutes = case["horizon_min"]
        duration = "≤20m" if minutes <= 20 else "21–59m" if minutes < 60 else "≥1h"
        groups[case["method"] + "/" + duration].append(case)
    return groups


def _performance(groups, *, closed_ids=None):
    """Whole comparable rounds only. No loss denominator is not an infinite PF."""
    buckets = {}
    for key, samples in groups.items():
        versions = {(s["model"], s["model_version"], s["strategy"], s["root_version"], s["prompt_version"])
                    for s in samples}
        closed = [s for s in samples if "return_pct" in s] if len(versions) == 1 else []
        wins = sum((s["net_usd"] for s in closed if s["net_usd"] > 0), ZERO)
        loss = sum((-s["net_usd"] for s in closed if s["net_usd"] < 0), ZERO)
        buckets[key] = dict(
            mandates=len(samples),
            filled=sum(bool(s["filled_btc"]) for s in samples),
            comparable=len(closed),
            mixed_versions=len(versions) > 1,
            mean_return_pct=round(sum(s["return_pct"] for s in closed) / len(closed), 6) if closed else None,
            pf=round(wins / loss, 4) if loss else None,
        )
        if closed_ids is not None:
            buckets[key].update(
                carried=sum(s["carried"] for s in samples),
                closed=sum(s["command_id"] in closed_ids for s in samples),
                net_usd=wins - loss if closed else None,
            )
    return buckets


class PlanProbe:
    """A retry can reuse a plan id. Each new entry mandate has its own proposal id."""

    def __init__(self, start):
        self.start = start
        self._plans = {}
        self._effects = {}
        self._missed = Counter()
        self._begun = False

    def _remember(self, state):
        if not state or not state.plan or not state.plan.mandate:
            return
        plan = state.plan
        m = plan.mandate
        p, f = m["proposal"], m["context"]
        key = p["id"]
        if key in self._plans:
            return
        self._plans[key] = dict(
            proposal_id=key, command_id=m.get("delivery_id", "p1." + key),
            plan_id=plan.plan_id, revision=m["revision"], changes=[],
            revoked=m["revoked"], missed=list(m.get("misses", [])),
            entry=m["conditions"]["entry"], invalidation=m["conditions"]["invalidation"],
            start_equity=plan.start_equity, targets=p["targets"], adds=p["adds"],
            **{k: p[k] for k in ("direction", "method", "basis_tf", "structure_tf", "horizon_min",
                                  "on_horizon", "limit_px", "stop_mark_px", "qty", "why", "no_add_reason",
                                  "trigger", "ttl_ms", "anchor", "early_exit", "execution",
                                  "rest_ttl_ms", "counter", "repeat_if") if k in p},
            **{k: f[k] for k in ("model", "model_version", "strategy", "root_version", "prompt_version")},
        )
        if packet := f.get("wave"):
            # An entry may predate the window. Only its frozen mandate survives.
            self._plans[key]["wave"] = waves.attribution(waves.view(packet), p.get("wave"))

    def _fills(self, old, state, records):
        # A swept book may change multiple legs in one batch. Use the ledger's
        # own fill arithmetic and a detached account in recorded order.
        account = copy(old.account)
        stop = old.plan.stop
        case = self._plans[old.plan.mandate["proposal"]["id"]]
        for event in records:
            if event["kind"] in ("PROTECTION_TIGHTENED", "STOP_LOCKED"):
                stop = event["stop"]
                if event["kind"] == "STOP_LOCKED":
                    case["protected_ms"] = event["time_ms"]
            if event["kind"] != "FILL":
                continue
            order = state.orders[event["order_id"]]
            if order.opening and "protected_ms" in case:
                case.setdefault("protection_delay_ms", case["protected_ms"] - event["time_ms"])
            if order.action == "ADD":
                effect = self._effects.setdefault(order.order_id, dict(before=_exposure(account, stop)))
            apply_fill(account, event["side"] * event["qty"], event["px"], event["fee"])
            if order.action == "ADD":
                effect["after"] = _exposure(account, stop)

    def observe(self, old, state, records):
        # The verified start includes the surviving mandate even when its
        # request or earlier market observations have already been archived.
        if not self._begun:
            self._remember(old)
            self._begun = True
        if old and old.plan and old.plan.mandate and any(e["kind"] == "FILL" for e in records):
            self._fills(old, state, records)
        for event in records:
            kind = event["kind"]
            if kind == "MANDATE_ACCEPTED":
                self._remember(state)
            case = self._plans.get(event.get("proposal_id") or event.get("decision_id"))
            if not case:
                continue
            if "parent_revision" in event and event["parent_revision"] is not None:
                case["revision"] = event["revision"]
                case["changes"].append({k: event[k] for k in (
                    "revision", "kind", "time_ms", "reason", "prior_stop", "stop", "validity", "evidence_seq"
                ) if k in event})
            if kind == "ENTRY_CLOSE_CHECK":
                case["last_entry_close"] = {k: event[k] for k in ("end_ms", "observed", "matched")}
            elif kind == "ENTRY_UNCONFIRMED":
                case["missed"].append(event["reason"])
                self._missed[event["reason"]] += 1
            elif kind == "MANDATE_BOUNDARY":
                case["boundary"] = event["reason"]
            elif kind == "MANDATE_REVOKED":
                case["revoked"] = event["reason"]
                if event["reason"] == "PLAN_UNKNOWN":
                    gaps = sorted({e["stream"] for e in records if e["kind"] == "GAP"})
                    if gaps:
                        case["gap_streams"] = gaps
            elif kind == "MANDATE_ENDED":
                case["end_reason"] = event["reason"]
            elif kind in ("MANDATE_EXIT_DUE", "MANDATE_REVIEW_DUE"):
                case["due_ms"] = event["time_ms"]

    def finish(self, state, rows, rounds, stats, *, missing_funding=()):
        requests = [r for r in rows if r.get("proposal_id")]
        if not self._plans and not requests and not any("wave" in r for r in rows):
            return []
        entries = {r["entry_command_id"]: r for r in rounds}
        continued = defaultdict(list)
        for row in rows:
            if row.get("continuation") and row["outcome"] == "ACCEPTED":
                continued[row["holding"]["plan_id"]].append(
                    dict(at_ms=row["at_ms"], why=row["notes"].get("why"), **row["continuation"])
                )
        legs = {(o.decision_id, o.intent_id): o for o in state.orders.values()
                if o.action == "ADD" and o.decision_id in self._plans}
        for key, case in self._plans.items():
            order = state.orders[case["command_id"]]
            # A bounded IOC completion is a second order within the same
            # entry intent. Count its fills once and preserve the parent limit.
            child = state.orders.get(order.order_id + "~ioc")
            remainder = child.filled if child and child.parent == order.order_id else ZERO
            case.update(status=_status(order, remainder), reason=order.reason or None,
                        carried=order.created_ms < self.start, created_ms=order.created_ms,
                        triggered_ms=order.triggered_ms, filled_btc=order.filled + remainder)
            if order.trigger:
                case["trigger_step"] = order.trigger_step
            if child and child.parent == order.order_id:
                case["completion"] = dict(status=_status(child), filled_btc=remainder, reason=child.reason)
            reason = case["revoked"] or case.get("end_reason")
            additions = []
            for i, spec in enumerate(case["adds"], 1):
                leg = legs.get((key, f"~a{i}"))
                item = _leg(spec, leg, reason)
                if leg and leg.order_id in self._effects:
                    item["window_effect"] = self._effects[leg.order_id]
                additions.append(item)
            case["adds"] = additions
            row = entries.get(order.command_id)
            if not row:
                continue
            context = row.setdefault("entry_context", {})
            context.update({k: case[k] for k in ("method", "basis_tf", "structure_tf", "horizon_min")})
            row["entry_why"] = case["why"]
            row["model"] = row["model"] or case["model"]
            case.update(held_ms=row["held_ms"], exit_reason=row["exit_reason"],
                        cross_window=row["cross_window"], uncertain=row["uncertain"])
            if case["plan_id"] in continued:
                case["continuations"] = continued[case["plan_id"]]
            if row["plan_id"] in missing_funding:
                case["missing_funding"] = True
            elif (row["closed_ms"] is not None and not row["uncertain"] and not row["cross_window"]
                    and case["start_equity"] > 0):
                case["net_usd"] = row["net_usd"]
                case["return_pct"] = row["net_usd"] * 100 / case["start_equity"]

        cases = list(self._plans.values())
        stats["planning"] = dict(
            requests=len(requests), supplements=sum(supplement(r) for r in requests),
            draft_issues=dict(Counter(r["planning_issue"] for r in requests if r.get("planning_issue"))),
            declined_after_trial=sum(r.get("planning_attempt") == 2 and r["action"] == "WAIT"
                                     and r["outcome"] == "ACCEPTED" for r in requests),
            waits=sum(r["action"] == "WAIT" and r["outcome"] in ("ACCEPTED", "APPROVED")
                      and not supplement(r) for r in requests),
            rejected=sum(r["outcome"] == "REJECTED" for r in requests),
            new=sum(not s["carried"] for s in cases), carried=sum(s["carried"] for s in cases),
            entry_status=dict(Counter(s["status"] for s in cases)),
            missed=dict(self._missed),
            triggered=sum(s["triggered_ms"] is not None and s["triggered_ms"] >= self.start for s in cases),
            revisions=sum(len(s["changes"]) for s in cases),
            max_protection_delay_ms=max((s["protection_delay_ms"] for s in cases
                                         if "protection_delay_ms" in s), default=None),
            adds=dict(Counter(leg["status"] for s in cases for leg in s["adds"])),
            exits=dict(Counter(s["exit_reason"] for s in cases if s.get("exit_reason"))),
            continuations=sum(len(s.get("continuations", ())) for s in cases),
            by_method=_performance(_by_method(cases)),
        )
        if intents := Counter(r["intent"] for r in requests if r.get("intent")):
            stats["planning"]["intents"] = dict(intents)
            stats["planning"]["blockers"] = dict(Counter(
                r["declined"]["blocker"] for r in requests if "declined" in r))
        if summary := waves.summarize(rows, cases):
            wave, groups = summary
            closed_ids = {cid for cid, row in entries.items() if row["closed_ms"] is not None}
            stats["planning"]["wave"] = dict(wave, by_entry=_performance(groups, closed_ids=closed_ids))
        return cases
