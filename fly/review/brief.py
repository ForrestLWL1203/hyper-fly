"""Rebuild a half-open window from committed inputs, never from a later account view."""

from collections import Counter, defaultdict
from dataclasses import asdict, replace
from decimal import localcontext
import json

from fly import diagnostics
from fly.decision import history_scope
from fly.decision.prompt import LEGACY_STYLE_HEADER, ROOT_PROMPT_HEADER
from fly.strategies import STRATEGIES
from fly.market.model import canonical, digest
from fly.market.paper import _observe, _Round
from fly.model import check, integer
from fly.precision import CONTEXT, ZERO
from . import waves
from .counterfactual import ExitProbe, funding_complete
from .evidence import activity_summary, adoption, comparison_issue, holding_cases, pair_summary
from .exit_horizons import ExitHorizons
from .opportunities import OpportunityProbe
from .proposals import PlanProbe, supplement
from .ranges import summarize_ranges
from .rounds import ledger_summary, summarize_rounds

HOUR = 3_600_000
DAY = 24 * HOUR
BEIJING = 8 * HOUR
_ORDER_LIMITS = frozenset(
    "ADVERSE_LIMIT ADVERSE_PACE ADD_LIMIT ADD_NOT_ALLOWED ADD_PATH_CHANGED EXPOSURE_LIMIT FIRST_LIMIT "
    "INCREASE_BLOCKED PLAN_INVALID PLAN_UNKNOWN MARGIN_SHORTFALL PROFIT_DILUTION PROFIT_FLOOR PROFIT_REQUIRED "
    "PROFIT_UNKNOWN REDUCE_LIMIT RISK_BUDGET RISK_CAP STOP_CONFLICT STOP_MARGIN".split()
)


def boundary(at_ms, hours=12):
    """Most recent Beijing wall-clock boundary, including one at exactly at_ms."""
    check(24 % integer(hours, minimum=1) == 0, "INVALID_REVIEW_PERIOD")
    return integer(at_ms) - (at_ms + BEIJING) % (hours * HOUR)


def _value(state, at):
    if state.account.qty and (not state.fresh("Mark") or at - state.mark_ms > state.config.stale_ms):
        return None
    return state.account.equity(state.mark)


def _period_returns(state, end, since):
    """UTC day-end ledger changes as of this cut. Never mix strategy epochs."""
    # The first recorded date can start mid-day. Require the preceding
    # valuation as well as every daily change. No new query or journal walk.
    stop = end // DAY
    returns = {}
    for days in (7, 30):
        start = stop - days
        if start * DAY < since or str(start - 1) not in state.daily:
            continue
        changes = [state.daily.get(str(i)) for i in range(start, stop)]
        if None not in changes:
            returns[f"{days}d"] = round(100 * sum(changes, ZERO) / state.account.initial_cash, 3)
    return returns


def _watch_evidence(header):
    """Only the handoff and hit visible in this request, even across review cuts."""
    data = {}
    if not header:
        return data
    wake = header[0].partition(" 唤醒=")[2]
    hits = [item for item in wake.split("、") if "条件命中" in item]
    if hits:
        data["triggered_by"] = hits[:2]
        # Only compare what the recheck actually saw. Never backfill the
        # baseline from a different WAIT, a later quote or a new reminder.
        baseline = next((line for line in header if line.startswith("上轮空仓快照（")), None)
        if baseline:
            data["prior_market"] = baseline
    contracts = [line for line in header if line.startswith("候选原约定 ")]
    if contracts:
        data["original_setup"] = contracts[:2]
    for line in header:
        if line.startswith("上次已处理 "):
            try:
                prior = json.loads(line.removeprefix("上次已处理 "))
            except ValueError:
                break  # No structured handoff in this historical frame.
            if (isinstance(prior, dict) and prior.get("action") == "WAIT"
                    and isinstance(prior.get("review"), str)):
                data["prior_review"] = prior["review"][:240]
            break
    return data


def _candidate_history(rows):
    """Persist every transition in the local brief, not in the model request.

    Keep the first terms of the window, then only changed versions. A candidate
    may span multiple review windows, and ids in a single reply can be reused.
    """
    history = {}
    for row in rows:
        notes = row.get("notes") or {}
        if not notes.get("candidates"):
            continue
        watches = {item["id"]: item for item in row.get("watch") or ()}
        for event in notes["candidates"]:
            root = event["root"]
            chain = history.setdefault(root, [])
            key, status = event["id"], event["status"]
            point = dict(at_ms=row["at_ms"], decision=row["command_id"],
                         rev=event["rev"], status=status)
            if "step" in event:
                point["step"] = event["step"]
            if status in ("NEW", "REVISE", "CARRY", "RENEW") and key in watches:
                if not chain or status in ("NEW", "REVISE"):
                    point["terms"] = watches[key]
                    if "setup" not in watches[key]:
                        point["review"] = event.get("review", notes.get("review"))
                    if estimate := notes.get("setup_estimates", {}).get(key):
                        point["estimate"] = estimate
            elif status in ("REVIEWED", "OPEN"):
                point["why"] = notes.get("change") or notes.get("why")
                if row.get("entry_watch"):
                    point["hit"] = row["entry_watch"]
            chain.append(point)
    return history


def _trace(log, batch, now, frames, results, state, start):
    dispatched = None
    if "request_id" in log:
        frame = log["frame"]
        message = frame["messages"][1]["content"]
        check(
            digest(message) == frame["style_hash"]
            and digest(frame["messages"]) == frame["message_hash"]
            and digest(frame["messages"][0]["content"]) == frame["template_hash"]
            and log["request_id"] == "d-" + frame["snapshot_hash"]
            and frame["cut"]["batch"] == batch,
            "REVIEW_FRAME_MISMATCH",
        )
        header = next(
            (h for h in (ROOT_PROMPT_HEADER, LEGACY_STYLE_HEADER) if message.startswith(h)), None
        )
        check(header is not None, "REVIEW_STYLE_MISMATCH")
        style = message[len(header) :]
        dispatched = frames[log["request_id"]] = dict(
            command_id=log["request_id"],
            style=style,
            held=frame["held"],
            actions=frame.get("actions", []),
            style_hash=frame["style_hash"],
            template_hash=frame["template_hash"],
            config_version=frame["config_version"],
            issued_ms=now,
            model=log["model"],
        )
        if frame.get("proposal_id"):
            dispatched["proposal_id"] = frame["proposal_id"]
        if visible := waves.visible(frame):
            dispatched["wave_view"] = visible
        if (now >= start and not frame["held"] and "OPEN" in dispatched["actions"]
                and "watch" in log.get("wake", {}).get("reasons", ())):
            dispatched["entry_watch"] = {}
        # The index refers to the actual dispatched text. Never reconstruct
        # missing flow from the ledger or from a later price observation.
        span = frame.get("market_span")
        # An entry can predate the window. Its dispatch is already pinned in
        # the review cut. A pre-cut holding, however, has no matching live state.
        if span is not None and (now >= start or not frame["held"]):
            lines = frame["messages"][2]["content"].split("\n")
            lo, hi = span
            check(0 <= integer(lo) < integer(hi) <= len(lines), "REVIEW_MARKET_SPAN")
            if frame["held"]:
                check(state.plan and state.account.qty, "REVIEW_POSITION_MISMATCH")
                dispatched["holding"] = dict(
                    plan_id=state.plan.plan_id,
                    qty_btc=state.account.qty,
                    entry=state.account.entry_px,
                    stop=state.plan.stop,
                    market=lines[lo:hi],
                    performance=next((s for s in lines[:lo] if s.startswith("浮盈亏")), None),
                )
                # Keep the actual remaining allowance, including reservations.
                # Recomputing it at the review cut would use later fills/cancels.
                for line in lines[:lo]:
                    if line.startswith(("保守型 初始", "积极型 初始")) and "逆势上限" in line:
                        dispatched["holding"]["adverse"] = line[line.index("逆势上限") :]
                        break
            else:
                dispatched["market"] = lines[lo:hi]
                if "entry_watch" in dispatched:
                    dispatched["entry_watch"] = _watch_evidence(lines[:lo])
                # Only quote fees from the ledger line the model actually saw.
                dispatched["fees"] = next(
                    (
                        token
                        for line in lines[:lo]
                        if line.startswith("增仓最小名义")
                        for token in line.split()
                        if token.startswith("maker/taker费")
                    ),
                    None,
                )
    if "result" in log:
        row = log["result"]
        cid = row["command_id"]
        frame = frames.pop(cid, None)
        check(
            frame and frame["issued_ms"] == row["snapshot_ms"] and frame["model"] == row["model"],
            "REVIEW_RESULT_MISMATCH",
        )
        opening = row["action"] == "OPEN" and row["outcome"] == "APPROVED"
        if now >= start or opening:
            result = dict(frame | row, at_ms=now, batch=batch)
            trial = log.get("planning") if frame.get("proposal_id") else None
            if trial:
                check(trial["id"] == frame["proposal_id"], "REVIEW_PROPOSAL_MISMATCH")
                result["planning_attempt"] = trial["attempt"]
                if trial.get("intent") and (
                    (row["outcome"] == "ACCEPTED" and row["action"] == "WAIT" and trial["status"] == "WAIT")
                    or (opening and trial["status"] == "PROPOSED")
                ):
                    result["intent"] = trial["intent"]
                    if trial["intent"] == "PASS":
                        result["declined"] = {k: trial["proposal"][k] for k in
                                              ("method", "direction", "blocker", "change")}
                if trial.get("issue"):
                    code = trial["issue"]["reason"]
                    if (isinstance(code, str) and code.isascii() and code.isupper()
                            and code.replace("_", "").isalnum() and len(code) <= 64):
                        result["planning_issue"] = code
            if (view := result.pop("wave_view", None)) and not supplement(result):
                result["wave"] = waves.decision(view, result, trial)
            if frame.get("holding") and (notes := row.get("notes")) and notes.get("continuation"):
                result["continuation"] = notes["continuation"]
            if opening and state.plan and state.config.strategy:
                # A cut may replay the approval from an already filled plan.
                # Its start equity and risk settings stay fixed until settlement
                # (only venue tiers can change). Never use the later cash balance.
                order = state.orders.get(cid)
                if not order and frame.get("proposal_id"):
                    order = state.orders.get("p1." + frame["proposal_id"])
                    if order:
                        result["entry_command_id"] = order.command_id
                if (order and order.opening and order.plan_id == state.plan.plan_id
                        and order.config_version == frame["config_version"]):
                    cfg = state.config
                    result["entry_terms"] = dict(
                        start_equity=state.plan.start_equity,
                        first_multiple=cfg.first_multiple,
                        stress_bps=cfg.stress_bps,
                        taker_rate=cfg.taker_rate,
                        funding_reserve=cfg.funding_reserve,
                    )
            results.append(result)
    return dispatched


def _decisions(rows, current_hash):
    versions, rejected, waits = {}, Counter(), []
    previous = None
    for row in rows:
        k = ("model", "model_name", "thinking", "template_hash", "style_hash", "config_version")
        fields = {key: row.get(key) for key in k}
        segment = versions.setdefault(tuple(fields.values()), dict(fields, decisions=0, accepted=0))
        segment["decisions"] += 1
        if row["outcome"] not in ("ACCEPTED", "APPROVED"):
            rejected[row.get("reason") or "UNKNOWN"] += 1
            previous = None
            continue
        segment["accepted"] += 1
        if row["action"] != "WAIT" or supplement(row):
            previous = None
            continue
        held = row["held"]
        actions = row.get("actions") or None
        notes = row.get("notes", {})
        key = (
            tuple(fields.values()),
            held,
            frozenset(actions or ()),
            notes.get("why"),
            notes.get("review"),
            notes.get("style_use"),
            notes.get("plan_state"),
        )
        if key != previous:
            waits.append(
                dict(
                    first_ms=row["at_ms"],
                    held=held,
                    allowed=actions,
                    why=notes.get("why"),
                    review=notes.get("review"),
                    style_hash=row["style_hash"],
                    style_use=notes.get("style_use"),
                    plan_state=notes.get("plan_state"),
                    count=0,
                )
            )
        waits[-1]["count"] += 1
        waits[-1]["last_ms"] = row["at_ms"]
        previous = key
    stats = dict(
        decisions=len(rows),
        accepted=len(rows) - sum(rejected.values()),
        wait_flat=sum(w["count"] for w in waits if not w["held"]),
        wait_held=sum(w["count"] for w in waits if w["held"]),
        approved=sum(r["outcome"] == "APPROVED" for r in rows),
        rejected=dict(rejected),
        style_observations=sum(
            v["accepted"] for v in versions.values() if v["style_hash"] == current_hash
        ),
    )
    return stats, waits, list(versions.values())


def window(store, *, hours=12, end_ms=None, preview=False, start_ms=None):
    """Preview ends with the last visible batch. Final reviews require a closed window."""
    check(store.session_mode and store.state is not None, "NO_DECISION_SESSION")
    cp = store.decision_checkpoint()
    latest = cp["now"]
    if start_ms is not None:
        check(not preview or end_ms is None, "INVALID_REVIEW_PREVIEW")
        start = integer(start_ms)
        end = latest + 1 if preview else integer(end_ms)
        check(start < end <= latest + int(preview), "INCOMPLETE_REVIEW_WINDOW")
    elif preview:
        check(end_ms is None, "INVALID_REVIEW_PREVIEW")
        start, end = boundary(latest, hours), latest + 1
    else:
        last = boundary(latest, hours)
        end = last if end_ms is None else integer(end_ms)
        check(end == boundary(end, hours) and end <= last, "INCOMPLETE_REVIEW_WINDOW")
        start = end - hours * HOUR
    session = cp["recorder"]["session"]
    trader = cp.get("runtime", {}).get("trader")
    # A switch retains the paper account and its sequence numbers. It cannot
    # let a fixed clock window or a restored review cut mix two traders.
    since = cp.get("runtime", {}).get("strategy_state", {}).get("since_ms", 0)
    _, retained = history_scope.for_store(store, session)
    since = max(since, retained)
    if since:
        start = max(start, since)
        check(start < end, "EMPTY_REVIEW_WINDOW")
    frames, results, excursions = {}, [], {}
    latest_frame = {}
    activation = None
    probe = ExitProbe(start_ms=start)
    horizons = ExitHorizons(start)
    opportunities = OpportunityProbe(start, end)
    plans = PlanProbe(start)
    rested = set()
    order_limits = Counter()
    aborted_plans = {}
    tp_failures, expiry_failures = defaultdict(Counter), {}
    watch_wakes = 0
    program_events = Counter()
    before = state = None
    first = through = None
    offset = 0
    if hasattr(store, "review_start"):
        loaded = store.review_start(start, session)
        if loaded:
            offset, seed = loaded
            state = before = seed["state"]
            first = state.now
            if seed["excursion"]:
                item = _Round(**seed["excursion"])
                excursions[item.plan_id] = item
            for number, stamp, fact in seed["facts"]:
                dispatched = _trace(fact, number, stamp, frames, results, state, start)
                if dispatched and stamp >= since:
                    latest_frame = dispatched
    logs = iter(store.decision_log(after_batch=offset))
    head = next(logs, None)
    deferred = blocked = suppressed = interruptions = 0
    drawdown = ZERO
    initial = high = None
    # Read the original compact index as of each batch, without rebuilding
    # another full journal on disk or retaining every historical WAIT.
    with localcontext(CONTEXT), diagnostics.quiet():
        for batch, group in enumerate(
            store.history(after_batch=offset, checked=bool(offset)), offset + 1
        ):
            now = group[0].recv_ms
            log = {}
            if head and head[0] == batch:
                log = head[1]
                head = next(logs, None)
            # A restart fences overdue fills at the first unobserved millisecond.
            # Its gap and interruption only become known at actual recovery.
            transition = log.get("transition", {})
            if transition.get("kind") in ("RESUME", "STALL"):
                now = max(now, transition["at_ms"])
            if now >= end:
                break
            if first is None:
                first = now
            through = batch
            old = state
            state, records = store.replay_committed(old, batch, group)
            _observe(excursions, old, state, records)
            dispatched = None
            if log:
                dispatched = _trace(log, batch, now, frames, results, state, start)
                if dispatched and now >= since:
                    latest_frame = dispatched
            if now < start:
                before = state
                continue
            opportunities.observe(state, group, dispatched)
            program_events.update(item["code"] for item in log.get("checks", ()))
            plans.observe(old, state, records)
            if "strategy_changed" not in log:
                horizons.observe(log, now)
            rested.update(r["order_id"] for r in records if r["kind"] == "RESTING")
            # Accepted batches can still lose individual legs at simulated arrival.
            # Do not mix those order counts with rejected decision counts.
            order_limits.update(
                r["reason"]
                for r in records
                if r["kind"] == "ORDER_END" and r["canceled"] and r["reason"] in _ORDER_LIMITS
            )
            for event in records:
                if event["kind"] == "PLAN_ABORTED":
                    aborted_plans[event["command_id"]] = event["reason"]
                elif event["kind"] == "TP_UNAVAILABLE" and "plan_id" in event:
                    tp_failures[event["plan_id"]][event["reason"]] += 1
                elif event["kind"] == "EXPIRY_SKIPPED":
                    expiry_failures[event["order_id"]] = event["reason"]
            if dispatched and "entry_watch" in dispatched:
                watch_wakes += 1
            if "review_applied" in log:
                activation = log["review_applied"]
                check(
                    activation["at_ms"] == now and log["frame"]["style_hash"] == activation["after"],
                    "REVIEW_ACTIVATION_MISMATCH",
                )
            probe.observe(old, state, group, records, results[-1] if "result" in log else None)
            if old is before:
                initial = high = _value(before, start - 1) if before else state.account.initial_cash
            equity = _value(state, now)
            if equity is not None:
                high = max(high, equity) if high is not None else equity
                if high > 0:
                    drawdown = max(drawdown, (high - equity) * 100 / high)
            deferred += "deferred" in log
            blocked += bool(log.get("blocked"))
            suppressed += "suppressed" in log
            interruptions += log.get("transition", {}).get("kind") in ("RESUME", "STALL")
        check(state is not None and state.now >= start, "EMPTY_REVIEW_WINDOW")
        store.check_replay_cut(through, state)
        # Evaluate freshness at the cut. Never advance a timer or synthesize a fill.
        state = replace(state, now=end - 1)
        equity = _value(state, end - 1)
        a = state.account
        style = latest_frame.get("style")
        style_hash = latest_frame.get("style_hash")
        rows = [row for row in results if start <= row["at_ms"] < end]
        stats, waits, versions = _decisions(rows, style_hash)
        if order_limits:
            stats["order_limits"] = dict(order_limits)
        if aborted_plans:
            stats["plan_aborted"] = dict(Counter(aborted_plans.values()))
        evidence = opportunities.finish(rows, orders=state.orders, rested=rested)
        evidence["summary"]["entry_watch_wakes"] = watch_wakes
        rounds = summarize_rounds(
            state,
            results,
            start_ms=start,
            end_ms=end,
            excursions={pid: asdict(item) for pid, item in excursions.items()},
        )
        stats["adoption"], uses = adoption(
            state, rows, rounds, style_hash, start=start, aborted=aborted_plans
        )
        ranges = summarize_ranges(
            state, rows, rounds, start=start, aborted=aborted_plans,
            tp_failures=tp_failures, expiry_failures=expiry_failures,
        )
        pairs = probe.finish(state)
        stats["exit_comparison"] = pair_summary(pairs, style_hash)
        # Late exit-horizon confirmations can refer to a round that ended
        # before this window. Use its recorded confidence at this exact cut.
        uncertain = {r["plan_id"] for r in rounds if r["uncertain"]}
        if horizons.rows:
            uncertain.update(r["plan_id"] for r in state.rounds if r["uncertain"])
        comparison, exit_cases = horizons.finish(style_hash, uncertain=uncertain)
        if comparison:
            stats["exit_horizons"] = comparison
        closed = [
            r for r in state.rounds if start <= r["closed_ms"] < end and r["plan_id"] != state.seed_plan
        ]
        missing = set()
        if closed:
            known = {r["settlement_ms"] for r in state.funding}
            opening_role = {}
            for f in state.fills:
                opening_role.setdefault(f["plan_id"], f["role"])
            missing = {
                r["plan_id"] for r in closed if not funding_complete(
                    r["opened_ms"], r["closed_ms"], opening_role.get(r["plan_id"]), known
                )
            }
            if missing:
                stats["missing_funding_rounds"] = len(missing)
        # Distinguish decisions, orders, fill fragments and completed rounds.
        # Include fills from earlier authorizations but never from a later cut.
        window_fills = [f for f in state.fills if start <= f["time_ms"] < end]
        opened = {r["command_id"] for r in rows
                  if r["action"] == "OPEN" and r["outcome"] in ("APPROVED", "ACCEPTED")}
        filled = {o.decision_id for f in window_fills
                  if (o := state.orders[f["order_id"]]).opening or o.action == "OPEN"}
        filled.update(r["command_id"] for r in rows if r["action"] == "OPEN" and r.get("proposal_id") in filled)
        open_rejected = sum(r["action"] == "OPEN" and r["outcome"] == "REJECTED" for r in rows)
        stats["activity"] = dict(
            orders=sum(o.created_ms >= start for o in state.orders.values()),
            open_approved=len(opened), open_filled=len(opened & filled), open_rejected=open_rejected,
            fills=len(window_fills), filled_orders=len({f["order_id"] for f in window_fills}),
            volume_btc=sum((f["qty"] for f in window_fills), ZERO),
            opened=sum(not r["seeded"] and start <= r["opened_ms"] < end for r in rounds),
            ledger_closed=len(closed),
            excluded_closed=sum(r["uncertain"] and not r["seeded"] and r["closed_ms"] is not None
                                for r in rounds),
        )
        plan_cases = plans.finish(state, rows, rounds, stats, missing_funding=missing)
        if program_events:
            stats.setdefault("planning", {})["program_events"] = dict(program_events)
        if closed:
            stats["ledger"] = ledger_summary(rounds)
        stats.update(
            partial=first > start or bool(interruptions),
            interruptions=interruptions,
            blocked=blocked,
            deferred=deferred,
            suppressed=suppressed,
            orders_unfilled=sum(
                o.created_ms >= start and not o.filled and o.origin in ("AI", "REPLACE")
                for o in state.orders.values()
            ),
            closed=len(closed),
            wins=sum(r["net"] > 0 for r in closed),
            losses=sum(r["net"] < 0 for r in closed),
            uncertain=sum(r["uncertain"] for r in rounds),
            net_closed_usd=sum((r["net"] for r in closed), ZERO),
            equity_change_usd=equity - initial if equity is not None and initial is not None else None,
            max_drawdown_pct=drawdown if equity is not None and initial is not None else None,
            fees_usd=a.fees - (before.account.fees if before else ZERO),
            funding_usd=a.funding - (before.account.funding if before else ZERO),
            open_qty_btc=a.qty,
        )
        if (trader == "aggressive" and not stats["uncertain"] and not stats.get("missing_funding_rounds")
                and (returns := _period_returns(state, end, since))):
            stats["equity_pct_initial"] = returns
        return json.loads(
            canonical(
                dict(
                    session=session,
                    **({"strategy": trader} if trader in STRATEGIES else {}),
                    start_ms=start,
                    end_ms=end,
                    preview=preview,
                    through_batch=through,
                    stats=stats,
                    opportunities=evidence["summary"],
                    **({"activity_summary": activity_summary(stats, evidence["summary"])}
                       if trader in STRATEGIES else {}),
                    entry_cases=evidence["cases"],
                    **({"plan_cases": plan_cases} if plan_cases else {}),
                    **({"candidate_history": chains} if (chains := _candidate_history(rows)) else {}),
                    rounds=rounds,
                    waits=waits,
                    versions=versions,
                    activation=activation,
                    holding_cases=holding_cases(rows, style_hash, pairs),
                    **({"range_cases": ranges} if ranges else {}),
                    uses=uses,
                    exit_pairs=pairs,
                    **({"exit_cases": exit_cases} if exit_cases else {}),
                    current_style=style,
                    style_hash=style_hash,
                )
            )
        )


def is_comparable(brief, previous):
    """A clean, activated style with execution evidence permits descriptive comparisons."""
    return comparison_issue(brief, previous) is None
