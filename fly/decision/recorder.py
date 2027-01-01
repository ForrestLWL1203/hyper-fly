"""Freeze paper inputs, issue reply handles and acknowledge only after commit."""

from copy import deepcopy
from dataclasses import asdict

from fly.market.model import canonical
from fly.market.reviews import WATCH_SKIP_REASONS
from fly.model import check, identifier, integer, keys
from fly.review.gate import offer
from . import entry_memory
from .context import Cut, Frozen, Texts, freeze
from .field_issue import describe
from .prompt import render
from .protocol import DEFAULT_TIMEOUT_MS, Gate
from .wire import ENTRY_NOTES, ENTRY_REFERENCES, valid_entry_reference


class Recorder:
    def __init__(
        self,
        sink,
        *,
        news=None,
        texts=None,
        count=None,
        max_input=None,
        session="paper",
        timeout_ms=DEFAULT_TIMEOUT_MS,
    ):
        self.sink = sink
        self.news = news
        self.texts = texts or Texts.read()
        self._use_defaults = texts is None
        self.count = count
        self.max_input = max_input
        self.session = session
        self.timeout_ms = timeout_ms
        self.gate = Gate()
        self.previous = Cut()
        self.last_cut = None
        self._pending = {}
        self._intercepted = []
        self._prior = self._opening = None
        self._entry_reference = None
        self._idle_extended = False
        self.review_gate = None

    def to_dict(self):
        """Persist committed memory, never a live ticket or its pending acknowledgement."""
        return dict(
            version=1,
            session=self.session,
            previous=asdict(self.previous),
            last_cut=list(self.last_cut) if self.last_cut is not None else None,
            prior=deepcopy(self._prior),
            opening=deepcopy(self._opening),
            **({"entry_reference": deepcopy(self._entry_reference)} if self._entry_reference else {}),
            **({"idle_extended": True} if self._idle_extended else {}),
            intercepted=[[batch, action, code] for batch, (action, code) in self._intercepted],
        )

    def restore(self, data):
        """Resume only this session. A captured but unanswered cut is not a read cursor."""
        keys(data, "version session previous last_cut prior opening intercepted", "entry_reference idle_extended")
        check(integer(data["version"]) == 1, "INVALID_RECORDER_VERSION")
        check(data["session"] == self.session, "SESSION_MISMATCH")
        keys(data["previous"], "batch market news")
        previous = Cut(**{key: integer(value) for key, value in data["previous"].items()})
        last = data["last_cut"]
        if last is not None:
            check(isinstance(last, list) and len(last) == 2, "INVALID_LAST_CUT")
            last = (
                integer(last[0], minimum=previous.batch),
                integer(last[1], minimum=previous.market),
            )
        prior, opening = data["prior"], data["opening"]
        reference = data.get("entry_reference")
        if "idle_extended" in data:
            check(data["idle_extended"] is True and reference is not None, "INVALID_ENTRY_REFERENCE")
        if "entry_reference" in data:
            entry_memory.validate(reference)
            check(isinstance(prior, dict) and prior.get("action") == "WAIT", "INVALID_ENTRY_REFERENCE")
        if prior is not None:
            keys(prior, "action", "why invalid_if review plan_state")
            check(
                all(isinstance(v, str) and v.isprintable() for v in prior.values()), "INVALID_PRIOR"
            )
        if opening is not None:
            keys(opening, "plan_id notes")
            identifier(opening["plan_id"])
            keys(opening["notes"], "", " ".join(ENTRY_NOTES))
            check(
                all(
                    valid_entry_reference(k, v)
                    if k in ENTRY_REFERENCES
                    else isinstance(v, str) and v.isprintable()
                    for k, v in opening["notes"].items()
                ),
                "INVALID_OPENING",
            )
        intercepted = []
        check(isinstance(data["intercepted"], list), "INVALID_INTERCEPTED")
        for entry in data["intercepted"]:
            check(isinstance(entry, list) and len(entry) == 3, "INVALID_INTERCEPTED")
            batch, action, code = entry
            identifier(action)
            identifier(code)
            intercepted.append((integer(batch), (action, code)))

        self.previous, self.last_cut = previous, last
        self._prior, self._opening = deepcopy(prior), deepcopy(opening)
        self._entry_reference = deepcopy(reference)
        self._idle_extended = data.get("idle_extended", False)
        self._intercepted = intercepted
        self._pending.clear()
        self.gate = Gate()
        self.review_gate = None
        self._use_defaults = False

    def capture(
        self,
        store,
        market,
        excursions,
        request,
        policy,
        *,
        pending=(),
        news_view=None,
        calendar_view=None,
        risk_note=None,
        block_increase=False,
        strategy_since=0,
    ):
        # Standalone paper replays can construct the recorder before reading Init.
        # Bind its default root once. Never reread a reviewed or restored style.
        if self._use_defaults:
            if store.state.config.strategy:
                self.texts = Texts.read(trader=store.state.config.strategy)
            self._use_defaults = False
        frame = freeze(
            store,
            market,
            texts=self.texts,
            news=self.news,
            news_view=news_view,
            calendar_view=calendar_view,
            risk_note=risk_note,
            block_increase=block_increase,
            strategy_since=strategy_since,
            previous=self.previous,
            intercepted=(v for _, v in self._intercepted),
            request=request,
            excursions=excursions,
            prior=self._prior,
            entry_reference=self._entry_reference,
            idle_extended=self._idle_extended,
            opening=self._opening,
            policy=policy,
            session=self.session,
            timeout_ms=self.timeout_ms,
        )
        result = render(frame, count=self.count, max_input=self.max_input)
        values = frame.facts
        if self.review_gate is not None and "protocol" in values and not result["blocked"]:
            gate = offer(self.review_gate, store.state, self.session)
            if gate:
                asked = Frozen(canonical(dict(values, review_gate=gate)))
                candidate = render(asked, count=self.count, max_input=self.max_input)
                # A vote must never block trading or displace otherwise visible news.
                if not candidate["blocked"] and candidate["mode"] == result["mode"]:
                    frame, result = asked, candidate
        current = Cut(**values["cut"])
        self.last_cut = (current.batch, current.market)
        ticket = None
        if "protocol" in values:
            ticket = self.gate.issue(frame, blocked=bool(result["blocked"]))
            self._pending.clear()
            pending = [ticket.command_id, *(key for key in pending if key is not None)]
        if not result["blocked"]:
            baseline = (entry_memory.snapshot(market)
                        if values.get("idle_wait") and "OPEN" in values["ledger"]["actions"] else None)
            for command_id in pending:
                repeated = "repeat_floor" in values.get("idle_wait", {})
                self._pending[command_id] = (values["now"], current, baseline, repeated)
        self.sink(frame, result)
        return ticket

    def resolve(self, at, command, notes, accepted, *, batch, precheck=None, watch=()):
        # A scripted acknowledgement covers the original snapshot only. Never
        # consume fills since then, rejected responses or an older response.
        pending = self._pending.pop(command["command_id"], None)
        # Rejections before engine admission are absent from Store.records().
        if precheck:
            issue = notes.get("field_issue")
            feedback = precheck
            if command["action"] == "REPLY" and describe(issue):
                # Keep every rejection in the journal but only the latest
                # field correction in the prompt and recovery checkpoint.
                self._intercepted = [(b, v) for b, v in self._intercepted if not v[1].startswith("FIELD:")]
                feedback = "FIELD:" + issue
            self._intercepted.append((batch, (command["action"], feedback)))
        if (
            not accepted
            or not pending
            or pending[0] != at
            or pending[1].batch <= self.previous.batch
        ):
            return
        cut = pending[1]
        self.previous = cut
        self._intercepted = [(b, v) for b, v in self._intercepted if b > cut.batch]
        action = command["action"]
        self._entry_reference = (
            entry_memory.remember(at, pending[2], watch)
            if action == "WAIT" and pending[2] is not None else None
        )
        self._idle_extended = self._entry_reference is not None and pending[3]
        self._prior = {"action": action, **notes}
        self._prior.pop("requested_minutes", None)
        # Keep the self-report in the decision log only. The next decision can
        # have a different style and must evaluate its relevance independently.
        self._prior.pop("style_use", None)
        self._prior.pop("review_vote", None)
        self._prior.pop("review_window", None)
        self._prior.pop("ranges", None)
        for field in ("exit_defaults", "wait_timer", "market_close", "change", "cancel_other", "wave", "wave_issue",
                      "setup_estimates", "candidates", "planning_status", "continuation", "continuation_issue"):
            self._prior.pop(field, None)
        # Annotate only the one-turn handoff, never edit the model's logged
        # review. Do not echo a rejected field name or value into a prompt.
        skipped = self._prior.pop("watch_skipped", None)
        if skipped and action == "WAIT":
            labels = [label for key, label in WATCH_SKIP_REASONS if key in skipped]
            if labels:
                self._prior["review"] += "【程序未登记提醒的原因：" + "、".join(labels) + "】"
        if action == "OPEN":
            entry = {k: notes[k] for k in ENTRY_NOTES if k in notes}
            self._opening = (
                dict(plan_id=command.get("plan_id", command["command_id"]), notes=entry)
                if entry
                else None
            )
            self._prior = {"action": action}
        self._pending = {k: v for k, v in self._pending.items() if v[1].batch > cut.batch}
