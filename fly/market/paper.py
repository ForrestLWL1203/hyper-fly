"""Replay a BTC observation window into a new phase-one paper ledger.

Only explicit local scripts can submit commands. Snapshot time, response time,
engine admission and order arrival are separate. Never extend the observed
window to force an outstanding order to fill.
"""

import json
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import asdict, dataclass
from decimal import Decimal, localcontext
from itertools import chain, groupby
from pathlib import Path

from fly import conditional, diagnostics, engine, execution_plan
from fly.decision.field_issue import ExitCorrection
from fly.model import Event, check, identifier, integer, keys, validate_command
from fly.precision import CONTEXT, ZERO, decimal, lot
from fly.replay import load_json
from fly.report import summary
from fly.store import Store
from fly.valuation import quote_net
from fly.wake import WakePolicy, WakeScheduler
from fly.wake.scheduler import IDLE_WAIT, PRICE_METRICS, idle_account, target_reminder
from .binance_signal import BinanceSignal
from .core import Market
from .leadlag import LeadLag
from .model import canonical
from .reviews import Watch, idle_price, priority, validate_watch


@dataclass
class _Decision:
    at: int
    response: int
    command: dict
    next_min: int | None
    watch: list
    review_after_cancel: bool
    notes: dict
    outcome: str = "NOT_OBSERVED"
    reason: str | None = None
    fixture: dict | None = None
    ticket: object | None = None
    deadline: int | None = None
    price_cut: dict | None = None
    market_gap: bool = False
    book_wait_until: int | None = None
    timer_only: bool = False

    def bind(self, state, cursor, ticket=None, *, market=None):
        self.outcome = "IN_FLIGHT"
        if ticket:
            facts = ticket.frame.facts
            self.timer_only = bool(facts.get("idle_wait", {}).get("timer_only"))
        if not self.timer_only and idle_account(state) and market is not None:
            # A crossing during inference matters. A condition already true at
            # the original cut must first reset, even after a fresh WAIT.
            self.price_cut = {
                (venue, metric): source.metric(metric, state.now)
                for venue, source in market.venues.items() for metric in PRICE_METRICS
            }
        if self.fixture is not None:
            self.ticket = ticket
            self.deadline = facts["protocol"]["deadline_ms"]
            self.command.update(
                command_id=ticket.command_id,
                snapshot_id=ticket.snapshot_id,
                account_version=state.version,
            )
            return
        # Pin the version that was observed, never the version at response time.
        self.command.update(
            account_version=state.version,
            config_version=state.config_version,
            snapshot_id=f"market:{cursor}:{self.at}",
        )
        if execution_plan.increases(self.command, state):
            for stream in ("Book", "Mark"):
                if not state.fresh(stream):
                    self.reason = "STALE_SNAPSHOT_" + stream.upper()
                    break

    def observe_gap(self, state, records, batch):
        """A silent idle timer may preserve a WAIT, never stale entry authority."""
        if any(row["kind"] == "GAP" and row["stream"] in ("Book", "Mark", "Trade") for row in records):
            if idle_account(state) and not any(event.kind == "Gap" for event in batch):
                self.market_gap = True
            else:
                return "MARKET_GAP" if state.config.strategy else "STALE_REQUEST"

    def receive(self, gate, state, market, *, superseded, exit_only=False, idle_wait_only=False):
        # Only the offline fixture format expands $snapshot. Raw choices always
        # need the real echoed id, even in a local replay.
        if "reply" in self.fixture:
            reply = self.fixture["reply"]
            if isinstance(reply, dict) and reply.get("id") == "$snapshot":
                reply = dict(reply, id=self.ticket.snapshot_id[:12])
            choice = dict(finish_reason="stop", message=dict(content=canonical(reply)))
        else:
            choice = self.fixture["choice"]
        try:
            result = gate.receive(
                self.ticket, choice, state=state, market=market, superseded=superseded,
                exit_only=exit_only, idle_wait_only=idle_wait_only,
            )
        except ValueError as exc:
            self.reason = str(exc)
            if isinstance(exc, ExitCorrection):
                self.notes["field_issue"] = exc.issue
            return
        finally:
            self.ticket = None
        self.command, self.notes = result.command, result.notes
        self.next_min, self.watch = result.next_min, result.watch
        self.review_after_cancel = result.review_after_cancel

    def arm(self, state, scheduler, watch, market, cursor):
        idle = self.command["action"] == "WAIT" and idle_account(state)
        oid = self.command["order_id"] if self.review_after_cancel else None
        if idle:
            self.next_min = max(IDLE_WAIT.min_minutes, self.next_min)
            self.watch = [c for c in self.watch if idle_price(c) and decimal(c["value"]) > 0]
        else:
            self.watch = [c for c in self.watch if "then" not in c and "direction" not in c]
            if self.watch and state.account.qty:
                keep = [c for c in self.watch if not target_reminder(state, c)]
                if len(keep) < len(self.watch):
                    self.notes.setdefault("watch_skipped", {})["take_profit"] = len(self.watch) - len(keep)
                    self.watch = keep
        scheduler.arm(state.now, next_min=self.next_min, after_cancel=oid, idle_wait=idle)
        inherited = set()
        if idle and self.timer_only:
            # Do not carry an unreviewed opposite-side reminder across an
            # upgrade. Legacy reminders never become trading authority.
            self.watch = []
            watch.replace({"conditions": []}, cursor)
        elif idle and state.config.strategy and all("check" in c for c in self.watch):
            inherited = watch.renew(self.watch, cursor, self.at, self.notes)
            self.watch = watch.conditions
        else:
            watch.conclude(self.command, self.notes)
            watch.replace({"conditions": self.watch}, cursor)
        if not self.watch:
            return []
        if idle and self.price_cut:
            for c in self.watch:
                if c["id"] in inherited:
                    continue
                price = self.price_cut.get((c.get("venue", "hl"), c["metric"]))
                if price is not None:
                    level = decimal(c["value"])
                    if (price >= level if c["operator"] == ">=" else price <= level):
                        watch.edge.active[c["id"]] = 1
        return watch_hits(watch, market, state.now)

    def report(self, reviews):
        cid = self.command["command_id"]
        review = reviews.get(cid, {})
        result = dict(
            command_id=cid,
            action=self.command["action"],
            snapshot_ms=self.at,
            response_ms=self.response,
            valid_until_ms=self.command["valid_until_ms"],
            snapshot_id=self.command.get("snapshot_id"),
            account_version=self.command.get("account_version"),
            outcome=review.get("kind", self.outcome),
            reason=review.get("reason", self.reason),
        )
        if self.fixture is not None:
            if self.command["action"] == "REPLY":
                result["action"] = None
            if self.outcome in ("IN_FLIGHT", "NOT_OBSERVED") or self.reason == "REPLY_TIMEOUT":
                result["response_ms"] = None
            result.update(
                notes=self.notes,
                delay_ms=self.response - self.at,
                deadline_ms=self.deadline,
                next_min=self.next_min or None,
                watch=self.watch,
                review_after_cancel=self.review_after_cancel,
            )
        return result


def _script(path, start, wake_policy):
    with Path(path).open(encoding="utf-8") as src:
        entries = [load_json(line) for line in src if line.strip()]
    check(entries, "EMPTY_SCRIPT")
    first = entries[0]
    keys(first, "kind payload")
    check(first["kind"] == "Init", "INIT_REQUIRED")
    replies = any(isinstance(row, dict) and row.get("kind") == "Reply" for row in entries[1:])
    if replies:
        check(isinstance(first["payload"], dict), "INVALID_PAYLOAD")
        check(first["payload"].get("execution_version", 2) == 2, "PROTOCOL_VERSION")
        first["payload"]["execution_version"] = 2
    initial = Event.parse(
        dict(event_id="paper-init", seq=1, recv_ms=start, kind="Init", payload=first["payload"])
    )
    decisions = []
    ids, returns = set(), set()
    metadata = {"snapshot_id", "decision_id", "account_version", "config_version", "valid_until_ms"}
    for row in entries[1:]:
        if replies:
            keys(row, "kind offset_ms delay_ms", "choice reply")
            check(row["kind"] == "Reply" and ("reply" in row) != ("choice" in row), "REPLY_REQUIRED")
            at = integer(start + integer(row["offset_ms"]))
            response = integer(at + integer(row["delay_ms"], minimum=1))
            check(at not in ids, "DUPLICATE_REQUEST")
            check(response not in returns, "AMBIGUOUS_RESPONSE_TIME")
            ids.add(at)
            returns.add(response)
            placeholder = dict(action="REPLY", command_id=None, valid_until_ms=None)
            decisions.append(_Decision(at, response, placeholder, 0, [], False, {}, fixture=row))
            continue
        keys(row, "kind offset_ms delay_ms ttl_ms payload", "next_min watch review_after_cancel notes")
        check(row["kind"] == "Command", "SCRIPT_COMMAND_REQUIRED")
        at = integer(start + integer(row["offset_ms"]))
        response = integer(at + integer(row["delay_ms"], minimum=1))
        expiry = integer(at + integer(row["ttl_ms"], minimum=1))
        payload = row["payload"]
        check(isinstance(payload, dict) and not metadata.intersection(payload), "RESERVED_METADATA")
        cid = payload.get("command_id")
        identifier(cid)
        check(cid not in ids, "DUPLICATE_COMMAND")
        # One response per paper clock tick. A multi-leg order uses phase one's legs.
        check(response not in returns, "AMBIGUOUS_RESPONSE_TIME")
        ids.add(cid)
        returns.add(response)
        cmd = dict(payload, decision_id=cid, valid_until_ms=expiry)
        validate_command(dict(cmd, snapshot_id="check", account_version=0, config_version=1))
        dynamic_wait = first["payload"].get("strategy") and cmd["action"] == "WAIT"
        minutes = row.get("next_min", None if dynamic_wait else wake_policy.default_minutes)
        if "next_min" in row or minutes is not None:
            if not (dynamic_wait and IDLE_WAIT.min_minutes <= integer(minutes) <= IDLE_WAIT.max_minutes):
                wake_policy.minutes(minutes)
            integer(response + minutes * 60_000)
        watch = row.get("watch", [])
        # Direct scripts replay admitted reminders, including legacy ones
        # without an evidence tag. Model replies go through wire.decode above.
        validate_watch(dict(conditions=watch), response, idle=dynamic_wait, allow_check=True)
        confirm = row.get("review_after_cancel", False)
        check(
            type(confirm) is bool and (not confirm or cmd["action"] == "CANCEL"), "INVALID_CANCEL_WATCH"
        )
        notes = row.get("notes", {})
        keys(notes, "", "why invalid_if review plan_state")
        for value in notes.values():
            check(isinstance(value, str) and 0 < len(value) <= 240 and value.isprintable(), "BAD_NOTE")
        check(notes.get("plan_state", "unknown") in ("valid", "invalid", "unknown"), "BAD_PLAN_STATE")
        decisions.append(_Decision(at, response, cmd, minutes, watch, confirm, notes))
    return initial, decisions


def _ordered(rows):
    previous, now = -1, 0
    for row in rows:
        cursor = integer(row["seq"])
        received = integer(row["recv_ms"])
        check(cursor > previous and received >= now, "OUT_OF_ORDER_MARKET_INPUT")
        previous, now = cursor, received
        yield row


_STREAMS = {"book": "Book", "trade": "Trade", "context": "Mark"}


def _execution_error(row, stale_ms, trade_lot):
    stamp, kind = row.get("exchange_ms"), row["kind"]
    if row.get("backfill") or row["payload"].get("backfill"):
        return "backfill"
    if stamp is None and kind != "context":
        return "missing_time"
    if stamp is not None:
        if integer(stamp) > row["recv_ms"]:
            return "future_time"
        if row["recv_ms"] - stamp > stale_ms:
            return "stale"
    if kind == "trade" and trade_lot is not None and decimal(row["payload"]["qty"]) % trade_lot:
        return "invalid_size"


def _facts(row, start, stale_ms, diagnostics, *, rejected, trade_lot):
    """Only accepted observations can supply prices or fills. Preserve loss of evidence."""
    if row["venue"] != "hl" or rejected in ("duplicate", "before_gap", "during_gap"):
        return
    kind, p = row["kind"], row["payload"]
    if kind == "gap":
        if p["stream"] == "settlement" and p["active"]:
            diagnostics["settlement_gap_count"] += 1
        streams = _STREAMS if p["stream"] == "all" else (p["stream"],)
        for stream in streams:
            if stream in _STREAMS:
                yield "Gap", dict(stream=_STREAMS[stream], active=p["active"]), None
        return
    if kind == "settlement":
        if p["settlement_ms"] < start:
            diagnostics["pre_window_settlement"] += 1
            return
        if rejected:
            diagnostics["settlement_" + rejected] += 1
            if rejected == "conflict":
                yield "Gap", dict(stream="FundingSettled", active=True, conflict=True), None
            return
        if "index_observed_ms" in p:
            p = p.copy()
            observed = integer(p.pop("index_observed_ms"))
            check(observed <= p["settlement_ms"], "FUTURE_SETTLEMENT_INDEX")
        yield "FundingSettled", p, None
        return
    if kind not in _STREAMS or (kind == "context" and "mark" not in p):
        return
    reason = rejected or _execution_error(row, stale_ms, trade_lot)
    if reason:
        # A rejected identity may never have reached the ledger. Never
        # replay its payload as a trade, even to signal a conflict.
        diagnostics[kind + "_" + reason] += 1
        gap = dict(stream=_STREAMS[kind], active=True)
        if reason == "conflict":
            gap["conflict"] = True
        yield "Gap", gap, None
        return
    stamp = row.get("exchange_ms")
    if kind == "context":
        if stamp is None:
            diagnostics["mark_receive_time_only"] += 1
        yield "Mark", dict(mark=p["mark"]), stamp
    elif kind == "book":
        yield "Book", dict(book_id=p["book_id"], bids=p["bids"], asks=p["asks"]), stamp
    else:
        yield (
            "Trade",
            dict(
                coin="BTC",
                block_time=stamp,
                tid=p["tid"],
                aggressor=p["side"],
                px=p["px"],
                qty=p["qty"],
            ),
            stamp,
        )


@dataclass
class _Round:
    """Open-leg excursions and whole-round PnL have different cost bases."""

    plan_id: str
    realized: Decimal = ZERO
    fees: Decimal = ZERO
    funding: Decimal = ZERO
    mark_low: Decimal | None = None
    mark_high: Decimal | None = None
    mfe_usd: Decimal = ZERO
    mae_usd: Decimal = ZERO
    mfe_ms: int | None = None
    mae_ms: int | None = None
    peak_net_usd: Decimal = ZERO
    peak_net_ms: int | None = None
    floating_usd: Decimal | None = None
    exit_reason: str | None = None
    closed_ms: int | None = None
    uncertain: bool = False
    peak_exit_usd: Decimal | None = None
    peak_exit_ms: int | None = None

    @property
    def booked(self):
        return self.realized - self.fees + self.funding

    def sample(self, account, mark, now):
        self.mark_low = min(self.mark_low, mark) if self.mark_low is not None else mark
        self.mark_high = max(self.mark_high, mark) if self.mark_high is not None else mark
        self.floating_usd = account.unrealized(mark)
        if self.floating_usd > self.mfe_usd:
            self.mfe_usd, self.mfe_ms = self.floating_usd, now
        if self.floating_usd < self.mae_usd:
            self.mae_usd, self.mae_ms = self.floating_usd, now
        self.peak(self.booked + self.floating_usd, now)

    def peak(self, net, now):
        if net > self.peak_net_usd:
            self.peak_net_usd = net
            self.peak_net_ms = now

    def report(self, state):
        peak = self.peak_net_usd
        net = None if self.floating_usd is None else self.booked + self.floating_usd
        giveback = None if net is None else max(ZERO, peak - net)
        result = dict(
            vars(self),
            net_usd=net,
            giveback_usd=giveback if peak else None,
            giveback_pct=giveback * 100 / peak if peak and giveback is not None else None,
        )
        if self.peak_exit_ms is None:
            result.pop("peak_exit_usd")
            result.pop("peak_exit_ms")
        account, plan = state.account, state.plan
        if plan and self.plan_id == plan.plan_id and account.qty:
            # Hypothetical fill exactly at the stop. Not a guaranteed exit price.
            estimated = self.booked + account.unrealized(plan.stop)
            estimated -= abs(account.qty) * plan.stop * state.config.taker_rate
            result["stop_estimate"] = dict(
                stop_px=plan.stop,
                distance_px=(state.mark - plan.stop) * plan.side if state.fresh("Mark") else None,
                net_at_trigger_usd=estimated,
                loss_at_trigger_usd=max(ZERO, -estimated),
            )
        return result


def _observe(rounds, before, state, records):
    # Funding received late belongs to the position at settlement. Never use a
    # cash delta from another round as realized profit on today's position.
    for rec in records:
        pid = rec.get("plan_id")
        if not pid:
            continue
        if rec["kind"] == "FILL":
            item = rounds.setdefault(pid, _Round(pid))
            item.realized += rec["realized"]
            item.fees += rec["fee"]
        elif rec["kind"] == "FUNDING":
            item = rounds.setdefault(pid, _Round(pid))
            item.funding += rec["amount"]
        elif rec["kind"] in ("STOP_TRIGGERED", "LIQUIDATION_TRIGGERED"):
            # Zero-latency protection may already be flat at the end of this tick.
            if (
                before
                and before.plan
                and before.plan.plan_id == pid
                and before.account.qty == rec["qty"]
            ):
                rounds.setdefault(pid, _Round(pid)).sample(before.account, rec["mark"], rec["time_ms"])
        elif rec["kind"] == "ROUND_CLOSED":
            item = rounds.setdefault(pid, _Round(pid))
            item.closed_ms, item.exit_reason = rec["closed_ms"], rec["reason"]
            item.floating_usd = ZERO
            item.uncertain |= rec["uncertain"]
            item.peak(item.booked, rec["closed_ms"])
    if state.plan and state.plan.started_ms is not None:
        pid = state.plan.plan_id
        item = rounds.setdefault(pid, _Round(pid))
        item.uncertain |= state.plan.uncertain
        if not state.account.qty:
            item.floating_usd = ZERO
        elif state.fresh("Mark"):
            item.sample(state.account, state.mark, state.now)
        else:
            item.floating_usd = None
        if state.config.strategy and state.account.qty and state.fresh("Book"):
            # Keep full-depth quotes separate from mark excursions. A partial
            # quote cannot set a peak and the first valid quote can be negative.
            net = quote_net(state, item.booked)
            if net is not None and (item.peak_exit_usd is None or net > item.peak_exit_usd):
                item.peak_exit_usd, item.peak_exit_ms = net, state.now


def watch_hits(watch, market, now):
    return [dict(seq=market.seq, recv_ms=now, **hit) for hit in watch.evaluate(market, as_of=now)]


class PaperFeed:
    """The same observation filters and fill evidence serve both paper modes."""

    def __init__(self, initial, market):
        self.start = initial.recv_ms
        self.stale_ms = initial.payload["stale_ms"]
        self.trade_lot = lot(initial.payload["sz_decimals"])
        self.market = market
        if market is not None:
            # Invalid sizes cannot influence watches or later market snapshots.
            market.venues["hl"].trade_lot = self.trade_lot
        self.cursor = 0
        self.diagnostics = Counter(proxy_settlement_count=0, settlement_gap_count=0)
        self.settlements = set()
        self.print_gap = False
        self._disconnected = False
        self.last_rejection = None
        self.last_observations = []
        self._legacy_signals = not initial.payload.get("strategy")
        self.reset_reference()

    def reset_reference(self):
        self.signal = BinanceSignal() if self._legacy_signals else None
        self.leadlag = LeadLag()

    def project(self, row, samples=None):
        """Advance the accepted market exactly once, including during archive restore."""
        reason, observations = self.market.step(row)
        self.last_observations = observations
        if reason is not None:
            return reason, []
        # Keep venue observations for diagnostics and liquidation cooldown.
        # Only legacy scenarios derive a wake candidate from the reference feed.
        if samples is not None:
            try:
                samples.extend(self.leadlag.observe(self.market, row, observations))
            except Exception as exc:
                # Isolate optional analytics only. Never swallow journal, ledger
                # or primary market errors, or keep a broken pairing window.
                self.leadlag = LeadLag()
                diagnostics.emit(
                    "LEAD_LAG_FAILED", "WARNING", error_type=type(exc).__name__, throttle=True
                )
        hits = [h for h in observations if h["venue"] != "binance" or h["reason"] == "watch"]
        if row["venue"] == "binance" and self.signal is not None:
            try:
                signal = self.signal.observe(self.market, row)
            except Exception as exc:
                self.signal = BinanceSignal()
                diagnostics.emit(
                    "BINANCE_SIGNAL_FAILED", "WARNING", error_type=type(exc).__name__, throttle=True
                )
            else:
                if signal:
                    observations.append(signal)
                    hits.append(signal)
        return None, hits

    def ingest(self, group, watch, append, *, samples=None, state=None):
        hits, conditions = [], []
        for row in group:
            self.cursor = cursor = row["seq"]
            reason = None
            if self.market is not None:
                if row["venue"] == "hl" and row["kind"] == "trade":
                    watch.before_trade(self.market, row["recv_ms"])
                reason, observations = self.project(row, samples)
                hits.extend(observations)
                if reason is None and watch.tracking:
                    conditions.extend(watch_hits(watch, self.market, row["recv_ms"]))
            elif self._disconnected and row["kind"] == "trade":
                # Ledger-only fixtures have no Market to reject during_gap.
                continue
            self.last_rejection = reason
            for kind, payload, stamp in _facts(
                row,
                self.start,
                self.stale_ms,
                self.diagnostics,
                rejected=reason,
                trade_lot=self.trade_lot if self.market is None else None,
            ):
                if kind == "FundingSettled" and payload["settlement_ms"] not in self.settlements:
                    self.settlements.add(payload["settlement_ms"])
                    if "index_observed_ms" in row["payload"]:
                        self.diagnostics["proxy_settlement_count"] += 1
                if (kind == "Gap" and payload["active"] and row["kind"] == "gap"
                        and state and state.plan and state.plan.mandate
                        and row["payload"]["reason"] in ("CONNECTIONCLOSEDOK", "CONNECTIONCLOSEDERROR",
                                                        "PRECONNECT_TRADES")):
                    # Persist provenance. Old journal gaps, recovery fences and
                    # rejected market data remain hard failures on replay.
                    payload["transport"] = row["payload"]["reason"]
                if kind == "Gap" and payload["stream"] == "Trade":
                    if self.market is None and row["kind"] == "gap":
                        self._disconnected = payload["active"]
                    # RESUMED signals transport only. Wait for an accepted
                    # fresh print before admitting a new FIFO on this stream.
                    if not payload["active"]:
                        continue
                    self.print_gap = True
                elif kind == "Trade" and self.print_gap:
                    append(f"market:{cursor}", "Gap", dict(stream="Trade", active=False))
                    self.print_gap = False
                # Bind the exact rolling amounts after this accepted HL print,
                # before projecting any later print in the same receive batch.
                if kind == "Trade" and self.market is not None and conditional.needs_flow(state):
                    hl = self.market.venues["hl"]
                    if hl.flow_ready(row["recv_ms"]):
                        totals = hl.flow.total[300]
                        payload = dict(payload, flow5=[format(v, "f") for v in (totals.buy, totals.sell)])
                append(f"market:{cursor}", kind, payload, stamp)

        return hits, conditions


def _run(store, rows, initial, decisions, policy, wake_policy, recorder):
    scheduler = WakeScheduler(wake_policy)
    wakeups = []
    # The CLI passes the archive policy. Low-level ledger fixtures may lack
    # validated market rows and need only the order/timer path.
    market = Market(policy) if policy is not None else None
    watch = Watch()
    starts = defaultdict(list)
    responses = {}
    timeouts = {}
    outstanding = {}
    for decision in decisions:
        starts[decision.at].append(decision)
        if decision.fixture is not None:
            deadline = integer(decision.at + integer(recorder.timeout_ms, minimum=1))
            if decision.response >= deadline:
                timeouts[deadline] = decision
                continue
        responses[decision.response] = decision
    schedule = iter(sorted(starts.keys() | responses.keys() | timeouts.keys()))
    scheduled = next(schedule, None)
    feed = PaperFeed(initial, market)
    rounds = {}
    state, cursor, seq = None, 0, initial.seq
    alerts = None
    if recorder and recorder.news and initial.payload.get("execution_version") == 2:
        from fly.decision.alerts import Alerts

        alerts = Alerts(recorder.news, start_ms=initial.recv_ms)

    def capture(request):
        # Freeze after commit, before any later observation or script result.
        current = rounds.get(state.plan.plan_id) if state.plan else None
        return recorder.capture(
            store,
            market.snapshot(state.now),
            [current.report(state)] if current else [],
            request,
            wake_policy,
            pending=[d.command["command_id"] for d in starts.get(state.now, ())],
        )

    def tick(now, group, force=False):
        nonlocal state, seq, cursor, scheduled
        batch = [initial] if state is None else []

        def append(source, kind, payload, stamp=None):
            nonlocal seq
            seq += 1
            batch.append(Event(f"{source}:{seq}", seq, now, kind, payload, stamp))

        hits, conditions = feed.ingest(group, watch, append, state=state)
        cursor = feed.cursor
        external = alerts.poll(now) if alerts else []

        if not batch:
            due_now = state and any(t[0] == now for t in state.timers.values())
            if not (
                force
                or now == scheduled
                or due_now
                or now == scheduler.next_due_ms
                or conditions
                or scheduler.idle_watch_changed(market, now, feed.stale_ms)
                or external
                or priority(hits, state=state) != "context"
            ):
                return
            append("tick", "Clock", {})

        if now in responses:
            outstanding.pop(now, None)
            decision = responses[now]
            observed, changes = engine.step_group(state, batch)
            if state.config.strategy and not decision.reason:
                decision.reason = decision.observe_gap(observed, changes, batch)
            if decision.fixture is not None and decision.reason:
                recorder.gate.discard(decision.ticket)
                decision.ticket = None
            elif decision.fixture is not None:
                # Preview the same timers, merge policy, and order lifecycle as
                # the post-commit scheduler. An old reply must not erase a wake
                # due on this very tick by canceling the order or rearming.
                wake = deepcopy(scheduler).observe(
                    observed, changes, hits, conditions=conditions, external=external, market=market
                )
                decision.receive(
                    recorder.gate,
                    observed,
                    market.snapshot(now),
                    superseded=bool(wake) or now in starts,
                )
            cmd = decision.command
            # Phase one advances account_version at group commit. A change in
            # the same millisecond as the response must also invalidate it.
            if decision.reason:
                decision.outcome = "REJECTED"
            elif decision.market_gap and cmd["action"] != "WAIT":
                decision.outcome, decision.reason = "REJECTED", "MARKET_GAP"
            elif (
                decision.fixture is None
                and state.version == cmd["account_version"]
                and observed.version != state.version
            ):
                decision.outcome, decision.reason = "REJECTED", "STALE_DECISION"
            else:
                append("response", "Command", cmd)
                decision.outcome = "SUBMITTED"

        records = store.apply_group(batch)
        before, state = state, store.state
        _observe(rounds, before, state, records)
        # Only requests already in flight at this cut can cross the gap. A
        # fresh request captured below must not inherit the old outage.
        if outstanding and any(r["kind"] == "GAP" for r in records):
            for d in outstanding.values():
                d.reason = d.reason or d.observe_gap(state, records, batch)
        if now in timeouts:
            # Expire even when the provider never returns inside this archive.
            # Never parse its late content or consume a newer request.
            late = timeouts[now]
            late.reason = recorder.gate.expire(late.ticket, now=now)
            late.outcome, late.ticket = "REJECTED", None
            recorder.resolve(
                late.at, late.command, {}, False, batch=store.last_batch, precheck=late.reason
            )
        if now in responses:
            decision = responses[now]
            rejected = any(
                r["kind"] == "REJECTED" and r.get("command_id") == decision.command["command_id"]
                for r in records
            )
            accepted = decision.outcome == "SUBMITTED" and not rejected
            if accepted and decision.fixture is not None:
                decision.outcome = "ACCEPTED"
            if accepted:
                conditions[:] = decision.arm(state, scheduler, watch, market, cursor)
            if recorder is not None:
                recorder.resolve(
                    decision.at,
                    decision.command,
                    decision.notes,
                    accepted,
                    batch=store.last_batch,
                    precheck=decision.reason,
                    watch=decision.watch,
                )
        request = scheduler.observe(
            state, records, hits, conditions=conditions, external=external, market=market
        )
        if request:
            wakeups.append(dict(request, through_cursor=cursor, through_batch=store.last_batch))
            watch.begin_review(request, cursor)
        ticket = capture(request) if recorder is not None and (request or now in starts) else None
        for decision in starts.get(now, ()):
            decision.bind(state, cursor, ticket, market=market)
            if state.config.strategy and decision.response in responses:
                outstanding[decision.response] = decision
            if decision.fixture is None and decision.command["action"] == "WAIT":
                timer = IDLE_WAIT if idle_account(state) else wake_policy
                if decision.next_min is None:
                    decision.next_min = timer.default_minutes
                if timer is IDLE_WAIT:
                    decision.next_min = max(timer.min_minutes, decision.next_min)
                if not timer.min_minutes <= decision.next_min <= timer.max_minutes:
                    decision.reason = "INVALID_NEXT_MIN"
                integer(decision.response + decision.next_min * 60_000)
        if now == scheduled:
            scheduled = next(schedule, None)

    for at, group in groupby(rows, key=lambda r: r["recv_ms"]):
        # Respect the reducer's facts-before-arrivals rule at equal timestamps.
        while state is not None:
            timers = [task[0] for task in state.timers.values()]
            timers.extend(t for t in (scheduled, scheduler.next_due_ms) if t is not None)
            if alerts and alerts.next_due_ms is not None:
                timers.append(alerts.next_due_ms)
            due = min(timers, default=at)
            if due >= at:
                break
            tick(due, ())
        tick(at, group)

    if state.now < at:
        tick(at, (), force=True)
    if recorder is not None and recorder.last_cut != (store.last_batch, cursor):
        capture(None)

    status = summary(state, store.records())
    return json.loads(
        canonical(
            dict(
                through_cursor=cursor,
                through_batch=store.last_batch,
                start_ms=initial.recv_ms,
                end_ms=state.now,
                status=status,
                wake_policy=asdict(wake_policy),
                wakeups=wakeups,
                next_check_ms=scheduler.next_due_ms,
                decisions=[d.report(status["reviews"]) for d in decisions],
                excursions=[r.report(state) for r in rounds.values()],
                diagnostics=dict(feed.diagnostics),
                funding_settlements=len(state.funding),
            )
        )
    )


def simulate(rows, script_path, db_path, *, policy=None, wake_policy=None, recorder=None):
    """Replay an ordered set of accepted observations into a new paper DB.

    JSONL starts with {"kind":"Init","payload":<phase-one config>}.
    Commands have offset_ms (from first receive), delay_ms (>=1), ttl_ms
    (from snapshot) and a phase-one payload minus the version/clock metadata.
    Pass the archive policy for market edges and script watches. Without it,
    low-level ledger replay still handles reservations and order observations.
    """
    ordered = _ordered(rows)
    first = next(ordered, None)
    check(first is not None, "EMPTY_MARKET_WINDOW")
    wake_policy = wake_policy or WakePolicy()
    initial, decisions = _script(script_path, first["recv_ms"], wake_policy)
    check(
        recorder is not None or not any(d.fixture is not None for d in decisions),
        "REPLY_REQUIRES_RECORDER",
    )
    check(policy is not None or not any(d.watch for d in decisions), "WATCH_REQUIRES_MARKET_POLICY")
    check(policy is not None or recorder is None, "PROMPT_REQUIRES_MARKET_POLICY")
    if policy is not None:
        # Do not permit the script to reauthorize prices already stale in the source policy.
        check(
            initial.payload["stale_ms"] <= min(policy.book_ms, policy.context_ms, policy.trade_ms),
            "SCRIPT_STALENESS_EXCEEDS_MARKET_POLICY",
        )
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=False)
    with Store(path) as store, localcontext(CONTEXT):
        return _run(store, chain([first], ordered), initial, decisions, policy, wake_policy, recorder)
