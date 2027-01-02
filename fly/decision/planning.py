"""BTC proposal on a frozen paper cut. Authority is granted separately."""

from copy import deepcopy
from dataclasses import asdict, dataclass, field
from decimal import DecimalException, localcontext

from fly.margin import max_leverage
from fly.market.model import canonical, digest
from fly.model import MODEL_REQUEST_BYTES, check, identifier, integer
from fly.precision import CONTEXT, decimal, lot, quantize_size
from fly.replay import load_json
from fly.wake.scheduler import idle_account
from .context import Texts, freeze
from .field_issue import FieldError
from .ledger import _first_size
from .plan_cost import entry_capacity, fit_and_quote
from .plan_evidence import compact, evidence
from .plan_prompt import messages
from .plan_wait import lines as wait_lines
from .proposal import BASELINES, BASIS_TFS, SCHEMA, conditions, final_intent, resolve_entry, validate
from .wave_evidence import lines as wave_lines, validate_packet


def _capacity(state, anchors):
    """Illustrate both sides of the same book without assigning a trading signal."""
    cfg = state.config
    rows = []
    with localcontext(CONTEXT):
        for name, levels, mark_key, sign in (("LONG", state.book.asks, "low", 1),
                                             ("SHORT", state.book.bids, "high", -1)):
            px, allowed = _first_size(state, levels)
            if not px or allowed * px < cfg.min_notional:
                continue
            visible = sum(qty for price, qty in levels if price == px)
            if visible < lot(cfg.sz_decimals) or visible * px < cfg.min_notional:
                continue
            qty = quantize_size(min(allowed, visible), cfg.sz_decimals)
            ceiling = int(max_leverage(qty * max(px, state.mark), cfg.tiers))
            for tf in ("15m", "1h"):
                ref = tf + "." + mark_key
                if ref not in anchors:
                    continue
                stop = anchors[ref]["px"]
                if sign * (px - decimal(stop)) <= 0:
                    continue
                cap = entry_capacity(state, direction=name, price=px, size=qty,
                                     stop=stop, leverage=ceiling)
                if cap:
                    rows.append(dict(direction=name, price=format(px, "f"), ref=ref,
                                     qty=format(cap, "f"), leverage_ceiling=ceiling))
    return rows


# The execution cut may refresh last trade and funding, never the original
# account, market, permissions or model that received the wave evidence.
PLAN_CONTEXT = ("schema plan_version model model_version strategy root_version prompt_version "
                "market_id market_hash account_version config_version now deadline_ms max_ttl_ms "
                "alo trigger retry retry_plan_id").split()


def wave_proposal_id(frame):
    """Bind the optional card to a particular proposal even in a compact replay."""
    return "proposal-" + digest([frame["wave_basis"], frame["wave"]["digest"], frame.get("baseline"),
                                 {k: frame[k] for k in PLAN_CONTEXT}])[:24]


@dataclass(frozen=True)
class Inputs:
    """Supply the same paper snapshot and effective account texts as for decision.freeze.

    options carries the previous cut, wake request, risk/calendar restrictions etc.
    bars must be reusable, already sequenced historical HL seed events.
    wave, when present, is an assisted-planning packet for this exact market cut.
    """
    store: object
    market: dict
    texts: Texts
    model: str
    model_version: str
    bars: tuple = ()
    options: dict = field(default_factory=dict)
    baseline: str | None = None
    wave: dict | None = None

    def start(self):
        return Planning(self)

    def capture(self):
        state = self.store.state
        check(state.execution_version == 2 and idle_account(state), "ENTRY_UNAVAILABLE")
        check(type(self.bars) in (tuple, list), "REPLAYABLE_HISTORY_REQUIRED")
        identifier(self.model)
        identifier(self.model_version)
        frozen = freeze(self.store, self.market, texts=self.texts, **self.options)
        return self.from_frozen(frozen)

    def from_frozen(self, frozen, *, live=None, waits=()):
        """Use the actor's original gate cut without reading a second market or ledger."""
        state = self.store.state
        check(state.execution_version == 2 and idle_account(state), "ENTRY_UNAVAILABLE")
        identifier(self.model)
        identifier(self.model_version)
        f = frozen.facts
        check(self.baseline in (None, *BASELINES) and f.get("baseline", self.baseline) == self.baseline,
              "INVALID_BASELINE")
        check(f["system"] == self.texts.system, "STRATEGY_MISMATCH")
        check(state.seq == self.store.state.seq and f["cut"]["batch"] == self.store.last_batch,
              "LEDGER_MOVED")
        p, ledger = f["protocol"], f["ledger"]
        facts = evidence(self.market, bars=self.bars, live=live)
        lines = [*f["wake"], *ledger["lines"], *ledger["changes"], *wait_lines(waits, live, f["now"]),
                 *f["market"], compact(facts),
                 *f.get("calendar", {}).get("lines", []), *f["news"]]
        if gate := f.get("review_gate"):
            lines.append(gate["line"].removesuffix("WAIT仍须给review"))
        retry = f["idle_wait"].get("retry")
        if retry:
            lines.append(f"同轮重试{retry['direction']}锁定杠杆{retry['leverage']}×")
        hl = self.market["venues"]["hl"]
        rate = None
        if hl.get("health", {}).get("funding", {}).get("status") == "ok":
            rate = hl.get("context", {}).get("funding")
        actions = ["WAIT"]
        capacity = []
        if "OPEN" in ledger["actions"] and not state.frozen and state.band == "NORMAL":
            if any(f"{tf}.close" in facts["anchors"] for tf in BASIS_TFS):
                actions.extend(("OPEN", "PREVIEW"))
                capacity = _capacity(state, facts["anchors"])
            else:
                lines.append("缺已收小时方向锚点，当前无法核验方向依据。")
            if capacity:
                lines.append("仅测止损距离对首仓量的影响，按对手首档可见量与分档杠杆上限估算，"
                             "非推荐价位或杠杆，实际方案另算。BTC参考量 " + " ".join(
                                 f"{row['direction']}@{row['price']}止损取{row['ref']}≤{row['qty']}"
                                 for row in capacity))
        frame = dict(
            schema=SCHEMA, plan_version=1, model=self.model, model_version=self.model_version,
            root=f["style"], root_version=digest(f["style"]), strategy=p["strategy"],
            now=f["now"], account_version=f["account_version"], config_version=f["config_version"],
            config=asdict(state.config), market_id=f["market_id"], market_hash=digest(self.market),
            decision_cut=frozen.fingerprint, cut=f["cut"], gaps=sorted(state.gaps),
            mark=state.mark, mark_ms=state.mark_ms, book_ms=state.book_ms,
            last_trade=hl.get("flow", {}).get("last_px"), trade_ms=state.trade_ms,
            actions=actions, alo=f["alo"], trigger="OPEN" in actions and bool(p.get("entry_trigger")),
            retry=retry, retry_plan_id=p.get("retry_plan_id"),
            deadline_ms=p["deadline_ms"], max_ttl_ms=p["default_ttl_ms"], funding_rate=rate,
            evidence=facts, capacity=capacity, lines=lines,
        )
        # Include the actual planning policy, independent of the live wire version.
        if waits:
            frame["follow_up"] = True
        if gate:
            frame["review_gate"] = gate["id"]
        if self.baseline:
            frame["baseline"] = self.baseline
        if self.wave is not None:
            check(self.baseline not in ("A", "B"), "WAVE_UNAVAILABLE")
            wave = deepcopy(self.wave)
            validate_packet(wave, frame["market_id"], frame["now"])
            check(wave["cursor"] == self.market["through_cursor"] == frame["cut"]["market"],
                  "WAVE_CURSOR_MISMATCH")
            check(self.market["as_of_ms"] == frame["now"] and
                  frame["market_id"] == self.market["snapshot_id"] ==
                  digest({k: v for k, v in self.market.items() if k != "snapshot_id"}),
                  "WAVE_SNAPSHOT_MISMATCH")
            frame["wave"] = wave
            lines.extend(wave_lines(wave))
        frame["prompt_version"] = digest(messages(dict(frame, id=""))[0])
        if "wave" in frame:
            # Only the digest travels with the mandate, never the root or request.
            frame["wave_basis"] = digest(frame)
            frame["id"] = wave_proposal_id(frame)
        else:
            frame["id"] = "proposal-" + digest(frame)[:24]
        return frame, state


# Only explanatory or missing evidence fields can be repaired. Never infer a
# missing price, direction, mandate, trigger or loss cap from an invalid draft.
_REPAIR = {"why", "counter", "anchor", "opposite_anchor", "invalidation.ref", "invalidation.confirm",
           "horizon_min", "repeat_if", "on_horizon", "no_add_reason", "early_exit", "basis_tf",
           "structure_tf", "invalidation"}


def _can_repair(p, issue):
    # A missing explanation must not turn a malformed trading envelope into a
    # fresh mandate in the second reply.
    if issue.path not in _REPAIR or issue.kind == "extra" or str(issue) in (
            "ALREADY_INVALID", "INVALIDATION_DIRECTION", "BASIS_UNAVAILABLE", "BASELINE_FIXED_MANAGEMENT"):
        return False
    if not isinstance(p, dict) or p.get("action") not in ("OPEN", "PREVIEW"):
        return False
    adds = p.get("adds")
    return (isinstance(adds, list) and all(isinstance(leg, dict) and type(leg.get("qty")) is str
                                           for leg in [p, *adds]))


def _narrowed(previous, final, issue):
    """Retain all limits and dependencies. Amounts may fall and a suffix may be dropped."""
    before, after = (load_json(canonical(row)) for row in (previous, final))
    repair = issue.get("path")
    if repair in _REPAIR:
        for row in (before, after):
            if "." in repair:
                row["invalidation"].pop(repair.split(".")[1], None)
            else:
                row.pop(repair, None)
    for row in (before, after):
        row.pop("action")
    original = before.pop("adds")
    revised = after.pop("adds")
    check(len(revised) <= len(original), "ADD_SCOPE_EXPANDED")
    if original and not revised:
        after.pop("no_add_reason", None)
    for new, old in [(after, before), *zip(revised, original)]:
        check(decimal(new.pop("qty")) <= decimal(old.pop("qty")), "SIZE_INCREASED")
        check(canonical(new) == canonical(old), "MANDATE_CHANGED")


def _normalize_fields(p):
    """Accept unambiguous reference wrappers and JSON integers in trigger price slots.

    Never infer missing levels, change their order or round to a price tick.
    The engine and its sealed commands continue to use decimal strings.
    """
    if not isinstance(p, dict) or p.get("action") not in ("OPEN", "PREVIEW"):
        return
    for name in ("anchor", "opposite_anchor"):
        wrapper = p.get(name)
        if isinstance(wrapper, dict) and set(wrapper) == {"ref"} and type(wrapper["ref"]) is str:
            p[name] = wrapper["ref"]
    trigger = p.get("trigger")
    if not isinstance(trigger, dict):
        return
    if type(trigger.get("value")) is int:
        trigger["value"] = str(trigger["value"])
    for name in ("zone", "then"):
        if isinstance(trigger.get(name), list):
            trigger[name] = [str(px) if type(px) is int else px for px in trigger[name]]


def _quote_issue(trial):
    index = trial.get("failed_leg")
    if index is not None:
        path = "qty" if index == 0 else f"adds.{index-1}.qty"
    elif trial["reason"].startswith("TRIGGER"):
        path = "trigger"
    elif trial["reason"].startswith("TARGET"):
        path = "targets"
    else:
        path = "plan"
    return dict(path=trial.get("path", path), reason=trial["reason"])


def _feedback(result):
    """The full cost table stays in the audit. Send at most three distinct prefixes."""
    data = dict(previous=result["proposal"])
    if "sizing" in result:
        data["sizing"] = result["sizing"]
    if "issue" in result:
        data["issue"] = result["issue"]
    if "quote" in result:
        trial = result["quote"].copy()
        rows = trial["scenarios"]
        trial["scenarios"] = [dict(leg=i, **row) for i, row in enumerate(rows)
                              if i in (0, trial.get("failed_leg"), len(rows) - 1)]
        data["quote"] = trial
    return data


class Planning:
    """One planning session. All external views are detached JSON, including retries."""

    def __init__(self, inputs):
        frame, _ = inputs.capture()
        self._body = canonical(frame)
        self._history = []
        self._update = ""

    def supplement_facts(self, lines):
        """Pin the actual follow-up message, including its latest execution context."""
        check(len(self._history) == 1 and not self._update
              and load_json(self._history[0])["status"] == "SUPPLEMENT", "PLANNING_CLOSED")
        self._update = "\n".join(lines) + "\n"

    @property
    def id(self):
        return load_json(self._body)["id"]

    @property
    def audit(self):
        return dict(frame=load_json(self._body), attempts=[load_json(r) for r in self._history])

    def request(self):
        previous = load_json(self._history[-1]) if self._history else None
        check(not previous or previous["status"] == "SUPPLEMENT", "PLANNING_CLOSED")
        content = messages(load_json(self._body), feedback=_feedback(previous) if previous else None)
        if self._update:
            content[-1]["content"] = self._update + content[-1]["content"]
        check(len(canonical(content).encode()) <= MODEL_REQUEST_BYTES, "PROMPT_TOO_LARGE")
        return content

    def submit(self, text, current, *, at_ms=None):
        """Consume one model stub response; receipt time is an explicit replay event."""
        request = self.request()
        frame = load_json(self._body)
        previous = load_json(self._history[0]) if self._history else None
        start = previous["received_ms"] if previous else frame["now"]
        now = start if at_ms is None else at_ms
        integer(now, minimum=start)
        result = dict(id=frame["id"], schema=SCHEMA, plan_version=frame["plan_version"],
                      attempt=len(self._history) + 1, received_ms=now, request_hash=digest(request),
                      authorized=False, status="REJECTED")
        proposed = None
        try:
            check(now < frame["deadline_ms"], "SNAPSHOT_EXPIRED")
            fresh, state = current.capture()
            check(canonical(fresh) == self._body, "PLANNING_CONTEXT_CHANGED")
            if "wave" in frame:
                check(frame["market_hash"] == digest(current.market), "PLANNING_CONTEXT_CHANGED")
            check(type(text) is str and len(text.encode()) <= MODEL_REQUEST_BYTES, "INVALID_ENVELOPE")
            try:
                proposed = load_json(text)
                canonical(proposed).encode()
            except (ValueError, RecursionError):
                raise ValueError("INVALID_JSON") from None
            if frame.get("review_gate") and isinstance(proposed, dict):
                vote = proposed.pop("review_vote", None)
                result["review_window"] = frame["review_gate"]
                if vote in ("SKIP", "REVIEW"):
                    result["review_vote"] = vote
            _normalize_fields(proposed)
            if prices := resolve_entry(proposed, state, current.market):
                result["entry_prices"] = prices
            resolved = validate(proposed, frame, state, current.market)
            if proposed["action"] == "WAIT":
                if previous:
                    draft = previous["proposal"]
                    check(proposed.get("intent") == "PASS" and all(
                        proposed[key] == draft[key] for key in ("method", "direction") if key in draft
                    ), "MANDATE_CHANGED")
                if previous and "wave" in proposed:
                    check(proposed["wave"]["ref"] == previous["proposal"].get("wave", {}).get("ref"),
                          "MANDATE_CHANGED")
                result.update(status="WAIT", proposal=proposed)
            else:
                if previous:
                    check(proposed["action"] == "OPEN", "SUPPLEMENT_EXHAUSTED")
                    _narrowed(previous["proposal"], proposed, previous.get("issue", {}))
                check(now + state.config.order_latency_ms < frame["now"] + proposed["ttl_ms"],
                      "PROPOSAL_EXPIRED")
                proposed, sizing, trial = fit_and_quote(
                    state, proposed, frame["funding_rate"], auto_limit=bool(prices and prices["auto_limit"]))
                if sizing:
                    result["sizing"] = sizing
                result.update(proposal=proposed, references=resolved,
                              conditions=conditions(proposed, resolved), quote=trial)
                if not trial["approved"]:
                    result["issue"] = _quote_issue(trial)
                    if trial.get("failed_leg") is not None and not previous:
                        result["status"] = "SUPPLEMENT"
                elif proposed["action"] == "PREVIEW":
                    result["status"] = "SUPPLEMENT"
                else:
                    result["status"] = "PROPOSED"
            if result["status"] in ("PROPOSED", "WAIT"):
                result["intent"] = final_intent(proposed)
        except FieldError as exc:
            result["issue"] = dict(path=exc.path, reason=str(exc), kind=exc.kind)
            if not previous and _can_repair(proposed, exc):
                result.update(status="SUPPLEMENT", proposal=proposed)
        except (ValueError, DecimalException) as exc:
            result["issue"] = dict(path="plan", reason=str(exc).split(":")[0])
        self._history.append(canonical(result))
        return load_json(self._history[-1])
