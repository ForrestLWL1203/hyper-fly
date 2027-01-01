"""Replay the real paper actor with a receive-time clock and an isolated model stub."""

from copy import deepcopy
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory

from fly.market.model import canonical, digest, validate
from fly.model import check, integer
from fly.models import gateway
from fly.runtime.session import LiveSession
from fly.runtime.worker import Completion
from fly.store import Store

ARMS = ("legacy", "plan", "A", "B")
WAVE_ARMS = (*ARMS, "C", "D")


@dataclass(frozen=True)
class Window:
    """No implicit sorting, forward filling, hindsight warm-up or end liquidation."""

    rows: tuple
    end_ms: int
    latency_ms: int = 1000

    def __post_init__(self):
        rows = tuple(deepcopy(row) for row in self.rows)
        object.__setattr__(self, "rows", rows)
        check(rows, "EMPTY_TAPE")
        integer(self.end_ms)
        integer(self.latency_ms, minimum=1)
        first = rows[0].get("seq")
        previous = -1
        for i, row in enumerate(rows):
            validate(row)
            check(previous <= row["recv_ms"] < self.end_ms, "INVALID_RECEIPT_WINDOW")
            check((first is None and "seq" not in row)
                  or (first is not None and row.get("seq") == first + i), "TAPE_SEQUENCE_GAP")
            previous = row["recv_ms"]

    @property
    def start_ms(self):
        return self.rows[0]["recv_ms"]


class Stub:
    """One reply per committed dispatch. A policy sees only its own current request."""

    def __init__(self, policy, latency_ms, counter):
        self.policy = policy
        self.latency_ms = latency_ms
        self.counter = counter
        self.calls = []
        self.due = self.answer = None
        self.now = 0

    @property
    def busy(self):
        return self.due is not None

    def submit(self, item, *, deadline_ms):
        check(not self.busy, "SIMULTANEOUS_RESPONSES")
        request_id = gateway._validate(item)
        reply = self.policy(deepcopy(item))
        check(isinstance(reply, dict) and "id" not in reply, "INVALID_STUB_OUTPUT")
        body = canonical(dict(id=item.get("proposal_id", item["id"]), **reply))
        choice = dict(finish_reason="stop", message=dict(role="assistant", content=body))
        status, _ = gateway._interpret(item, choice, {}, self.latency_ms, ())
        self.due = self.now + self.latency_ms
        self.answer = Completion(request_id, status, choice if status == "CANDIDATE" else None)
        attr = item.get("attribution", {})
        inputs = [msg["content"] for msg in item["messages"]]
        self.calls.append(dict(
            command_id=request_id, at_ms=self.now, market_id=item["market_id"], cut=item["cut"],
            purpose=attr.get("purpose", "HOLD" if item["held"] else "PLAN"),
            roles=attr.get("roles", []), action=reply.get("action"), method=reply.get("method"),
            direction=reply.get("direction"), held=item["held"], actions=item["actions"],
            supporting=[s["method"] for s in reply.get("supporting_methods", ())],
            template_hash=item["template_hash"], prompt_hash=item["message_hash"],
            reply_hash=digest(body), input_bytes=sum(len(t.encode()) for t in inputs),
            output_bytes=len(body.encode()), status=status, returned=False,
            input_tokens=sum(self.counter(t) for t in inputs) if self.counter else None,
            output_tokens=self.counter(body) if self.counter else None,
        ))
        if item.get("proposal_id"):
            self.calls[-1]["proposal_id"] = item["proposal_id"]
        if wave := item.get("wave"):
            packet = wave.get("packet", {})
            self.calls[-1]["wave"] = dict(status=wave["status"], version=wave.get("version"),
                                          packet_id=packet.get("id"),
                                          timeframes=sorted(packet.get("frames", {})))
        return True

    def poll(self):
        if self.busy and self.now >= self.due:
            answer, self.due, self.answer = self.answer, None, None
            self.calls[-1]["returned"] = True
            return answer

    def supersede(self, cid):
        if self.busy:
            check(self.answer.request_id == cid, "WRONG_CANCELLATION")
            self.calls[-1]["superseded"] = True
            self.due = self.answer = None

    def close(self):
        pass


def _advance(actor, worker, tape, first_only):
    # Step to the next *cause*, including off-feed timer and response cuts.
    # Commit t on pulse(t+1), after all t packets. No future row is visible
    # to a request on t, including a row stamped at t+1.
    groups = groupby(tape.rows, key=lambda row: row["recv_ms"])
    incoming, packets = next(groups)
    while True:
        timer = actor._timer() if actor.state else None
        at = min(t for t in (incoming, worker.due, timer, tape.end_ms) if t is not None)
        if at == tape.end_ms:
            break
        check(not actor.state or at > actor.state.now, "BASELINE_TIMER_STALLED")
        worker.now = at
        actor.pulse(at)
        if at == incoming:
            for packet in packets:
                rejected, _ = actor.add(packet)
                check(not rejected, "REJECTED_TAPE_RECORD")
            incoming, packets = next(groups, (None, ()))
        actor.pulse(at + 1)
        if first_only and worker.calls:
            break


def run(tape, group, *, init, texts, factory, inspect, count=None, first_only=False):
    check(group in WAVE_ARMS, "UNKNOWN_BASELINE")
    key = digest(dict(start_ms=tape.start_ms, strategy=init["strategy"], group=group))[:32]
    worker = Stub(factory(), tape.latency_ms, count)
    with TemporaryDirectory(prefix="fly-baseline-") as temp:
        with Store(Path(temp) / "paper.sqlite", compact=True) as store:
            actor = LiveSession(store, worker, start_ms=tape.start_ms, payload=deepcopy(init),
                                texts=deepcopy(texts), plan_mode=group != "legacy")
            # A fresh offline ledger has no pre-existing tickets. Give each arm
            # a reproducible namespace independent of any future observation.
            actor.recorder.session = key
            if group not in ("legacy", "plan"):
                actor.plan_run.set_baseline(group)
            _advance(actor, worker, tape, first_only)
            # Take the cut before close() could process fills at the exclusive end.
            if first_only:
                result = deepcopy(worker.calls[0]) if worker.calls else None
            else:
                result = inspect(store, worker.calls)
            actor.close(worker.now + 1 if first_only else tape.end_ms)
            check(store.verify(), "BASELINE_REPLAY_FAILED")
            check(actor.recorder.texts == texts, "STYLE_CHANGED_DURING_COMPARISON")
            return result
