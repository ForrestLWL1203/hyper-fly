"""Closed grammar for a flat BTC planning exercise. No gateway or command binding."""

from decimal import localcontext

from fly.conditional import admission_mode
from fly.model import ORDER_WORKSPACE, entry_leverage, keys, validate_entry_trigger
from fly.orders import stop_price
from fly.precision import CONTEXT, positive
from .entry_quotes import lock_entry_prices
from .field_issue import FieldError, field_name
from .ledger import trigger_path
from .legs import _price, _size
from .plan_evidence import STRUCTURE_TFS
from .protocol import _check_start
from .wave_evidence import validate_use

SCHEMA = "proposal.1"
FIXED_MANAGEMENT = ("A", "B", "C")
FUSION = ("B", "C", "D")
BASELINES = ("A", *FUSION)
METHODS = ("PULLBACK", "BREAKOUT", "RANGE")
BLOCKERS = {
    "EVIDENCE": "证据未齐", "EDGE": "扣费后优势不足", "RISK": "风险不合适",
    "MISSED": "机会已过", "DATA": "数据缺失",
}
BASIS_TFS = ("1h", "4h", "8h", "12h")
_BASE = "id action why"
_REQUIRED = (_BASE + " method direction basis_tf structure_tf anchor horizon_min on_horizon counter "
             "invalidation qty limit_px execution leverage ttl_ms stop_mark_px targets adds")
_OPTIONAL = ("opposite_anchor early_exit repeat_if supporting_methods trigger rest_ttl_ms "
             "no_add_reason management_event wave")


def _require(ok, path, reason, kind="invalid"):
    if not ok:
        raise FieldError(reason, kind, path)


def _fields(obj, required, optional="", path=""):
    try:
        keys(obj, required, optional)
    except ValueError as exc:
        reason, _, name = str(exc).partition(":")
        kind = "object"
        if name:
            kind = "missing" if reason == "MISSING_FIELD" else "extra"
            path = path + ("." if path else "") + (name if kind == "missing" else field_name(name))
        raise FieldError(reason, kind, path) from None


def _text(value, path):
    _require(type(value) is str and value.strip() and value.isprintable(), path, "TEXT_REQUIRED")


def _duration(value, path, start, scale=1):
    _require(type(value) is int and value > 0 and start + value * scale < 2**63,
             path, "POSITIVE_INTEGER_REQUIRED")
    return value


def _number(value, path, cfg, *, size=False, stop=False, mark=False):
    try:
        if size:
            return _size(value, cfg.sz_decimals)
        if stop:
            return stop_price(value, cfg)
        if mark:
            return positive(value)
        return _price(value, cfg.sz_decimals, is_buy=True)
    except ValueError as exc:
        raise FieldError(str(exc), "invalid", path) from None


def _structure(p, frame, side, price, stop):
    anchors = frame["evidence"]["anchors"]
    resolved = {}

    def resolve(ref, path, tf=None):
        fact = anchors.get(ref) if isinstance(ref, str) else None
        _require(fact and (not tf or fact["tf"] == tf), path, "STRUCTURE_EVIDENCE_REQUIRED")
        resolved[ref] = fact
        return side * positive(fact["px"])

    method, tf = p["method"], p["structure_tf"]
    _require(method in METHODS, "method", "UNKNOWN_METHOD")
    _require(p["basis_tf"] in BASIS_TFS, "basis_tf", "INVALID_BASIS")
    _require(p["basis_tf"] + ".close" in anchors, "basis_tf", "BASIS_UNAVAILABLE")
    _require(tf in STRUCTURE_TFS, "structure_tf", "INVALID_STRUCTURE")
    # A higher-timeframe level and the bar used to invalidate the setup
    # need not be the same. A range still has two edges on one structure.
    allowed = (tf,) if method == "RANGE" else (tf, p["basis_tf"])

    def level(ref, path):
        value = resolve(ref, path)
        _require(resolved[ref]["tf"] in allowed, path, "STRUCTURE_EVIDENCE_REQUIRED")
        return value

    anchor = level(p["anchor"], "anchor")
    if method == "RANGE":
        other = resolve(p.get("opposite_anchor"), "opposite_anchor", tf)
        _require(other > anchor, "opposite_anchor", "RANGE_DIRECTION")
    else:
        _require("opposite_anchor" not in p, "opposite_anchor", "RANGE_ONLY")

    rule = p["invalidation"]
    _fields(rule, "ref confirm", path="invalidation")
    boundary = level(rule["ref"], "invalidation.ref")
    _require(rule["confirm"] in ("MARK", "CLOSE"), "invalidation.confirm", "INVALID_CONFIRMATION")
    _require(boundary < price, "invalidation.ref", "INVALIDATION_DIRECTION")
    earlier = stop > boundary or (stop == boundary and rule["confirm"] == "CLOSE")
    if earlier or "early_exit" in p:
        _text(p.get("early_exit"), "early_exit")

    if "management_event" in p:
        event = p["management_event"]
        _fields(event, "ref operator choice", path="management_event")
        level = resolve(event["ref"], "management_event.ref", p["basis_tf"])
        _require(event["operator"] in (">=", "<=") and event["choice"] in
                 ("PROTECT_OR_HOLD", "REDUCE_OR_HOLD"), "management_event", "INVALID_MANAGEMENT")
        prior = side * positive(anchors[p["basis_tf"] + ".close"]["px"])
        _require((level - prior) * side * (1 if event["operator"] == ">=" else -1) > 0,
                 "management_event.ref", "ALREADY_MET")
    supporting = p.get("supporting_methods", [])
    _require(type(supporting) is list and len(supporting) <= len(METHODS) - 1,
             "supporting_methods", "INVALID_SUPPORT")
    _require(not supporting or frame.get("baseline") != "A", "supporting_methods", "SINGLE_METHOD_ONLY")
    seen = {method}
    # A corroborating method cannot count the original structural level a
    # second time, even through another key for the same closed observation.
    def observation(fact):
        return fact["source"], fact["closed_ms"], positive(fact["px"])

    used = set()
    if supporting and frame.get("baseline") in FUSION:
        used = {observation(fact) for fact in resolved.values()}
        used.add(observation(anchors[p["basis_tf"] + ".close"]))
    for i, item in enumerate(supporting):
        path = f"supporting_methods.{i}"
        _fields(item, "method ref effect", path=path)
        name = item["method"]
        _require(name in METHODS and name not in seen, path + ".method", "INVALID_SUPPORT")
        seen.add(name)
        _text(item["effect"], path + ".effect")
        resolve(item["ref"], path + ".ref")
        if frame.get("baseline") in FUSION:
            fact = observation(resolved[item["ref"]])
            _require(fact not in used, path + ".ref", "DUPLICATE_SUPPORT")
            used.add(fact)
    return resolved, boundary


def _trigger_prices(trigger, cfg):
    try:
        validate_entry_trigger(trigger, mandate=True, diagnostics=True)
    except ValueError as exc:
        reason, _, key = str(exc).partition(":")
        path = "trigger" + ("." + field_name(key) if key else "")
        raise FieldError(reason, "invalid", path) from None
    if "value" in trigger:
        _number(trigger["value"], "trigger.value", cfg)
    for name in ("zone", "then"):
        for i, px in enumerate(trigger.get(name, ())):
            _number(px, f"trigger.{name}.{i}", cfg)


def resolve_entry(p, state, market):
    """Translate only explicit planner options, never expand a sealed command."""
    if not isinstance(p, dict) or p.get("action") not in ("OPEN", "PREVIEW"):
        return
    auto = p.get("limit_px") == "AUTO"
    path = p.get("trigger")
    if not auto and not (isinstance(path, dict) and "retest" in path):
        return
    _fields(p, _REQUIRED, _OPTIONAL)
    _require(p["direction"] in ("LONG", "SHORT"), "direction", "INVALID_DIRECTION")
    _require(p["execution"] == "IOC" or (p["execution"] == "GTC" and "trigger" not in p),
             "limit_px", "INVALID_PRICE")
    cfg = state.config
    with localcontext(CONTEXT):
        qty = _number(p["qty"], "qty", cfg, size=True)
        if not auto:
            _number(p["limit_px"], "limit_px", cfg)
        retest = auto
        if "trigger" in p:
            if isinstance(path, dict) and "retest" in path:
                mode = path.pop("retest")
                _require(mode in ("AUTO", "STRICT") and "zone" not in path,
                         "trigger.retest", "INVALID_ENTRY_TRIGGER")
                retest = mode == "AUTO"
            _trigger_prices(path, cfg)
            # The wider band must never rescue an invalid original price.
            stop = _number(p["stop_mark_px"], "stop_mark_px", cfg, stop=True)
            side = 1 if p["direction"] == "LONG" else -1
            for level in path.get("zone") or [path["value"], *path.get("then", [])]:
                _require(side * (positive(level) - stop) > 0, "trigger", "TRIGGER_INVALIDATED")
        return lock_entry_prices(state, market, p, qty, retest=retest)


def _entry(p, frame, state, market):
    cfg = state.config
    try:
        entry_leverage(p["leverage"], cfg.contract_leverage)
    except ValueError as exc:
        raise FieldError(str(exc), "range", "leverage") from None
    retry = frame.get("retry")
    if retry and p["direction"] == retry["direction"]:
        _require(p["leverage"] == retry["leverage"], "leverage", "RETRY_LEVERAGE_LOCKED")
    ttl = _duration(p["ttl_ms"], "ttl_ms", state.now)
    _require(cfg.order_latency_ms < ttl <= frame["max_ttl_ms"], "ttl_ms", "INVALID_TTL")
    _number(p["qty"], "qty", cfg, size=True)
    if p["execution"] != "IOC":
        _require(p["execution"] in ("GTC", "ALO"), "execution", "INVALID_EXECUTION")
        _require(frame["alo"], "execution", "TRADE_GAP")
        _duration(p.get("rest_ttl_ms"), "rest_ttl_ms", state.now + ttl + cfg.cancel_latency_ms)
        if p["execution"] == "ALO":
            bid = next((px for px, qty in state.book.bids if qty), None)
            ask = next((px for px, qty in state.book.asks if qty), None)
            _require(bid and ask, "execution", "BOOK_UNAVAILABLE")
            px = positive(p["limit_px"])
            _require(px < ask if p["direction"] == "LONG" else px > bid,
                     "limit_px", "POST_ONLY_WOULD_TAKE")
    else:
        _require("rest_ttl_ms" not in p, "rest_ttl_ms", "IOC_CANNOT_REST")
    if "trigger" in p:
        _require(frame["trigger"], "trigger", "TRIGGER_UNAVAILABLE")
        _require(p["execution"] == "IOC", "execution", "TRIGGER_REQUIRES_IOC")
        _trigger_prices(p["trigger"], cfg)
        try:
            _check_start(state, market, p["trigger"], at_admission=frame.get("check_price_now", True))
        except ValueError as exc:
            raise FieldError(str(exc), "invalid", "trigger") from None


def _increments(p, frame, cfg, side, price, stop, boundary):
    adds = p["adds"]
    _require(type(adds) is list and len(adds) <= ORDER_WORKSPACE, "adds", "INVALID_ADDS")
    if not adds:
        _text(p.get("no_add_reason"), "no_add_reason")
        return price
    _require("no_add_reason" not in p, "no_add_reason", "CONFLICTING_ADD_PLAN")
    prior = price
    for i, leg in enumerate(adds):
        path = f"adds.{i}"
        base = "kind qty limit_px execution targets"
        trend = isinstance(leg, dict) and leg.get("kind") == "TREND"
        _fields(leg, base + (" at_px stop_mark_px ttl_ms" if trend else " rest_ttl_ms"), path=path)
        _require(leg["kind"] in ("ADVERSE", "TREND") and leg["kind"] == adds[0]["kind"],
                 path + ".kind", "INVALID_ADD_KIND")
        px = side * _number(leg["limit_px"], path + ".limit_px", cfg)
        _number(leg["qty"], path + ".qty", cfg, size=True)
        if trend:
            _require(frame.get("baseline") not in FIXED_MANAGEMENT,
                     path + ".kind", "BASELINE_FIXED_MANAGEMENT")
            _require(leg["execution"] == "IOC", path + ".execution", "TREND_REQUIRES_IOC")
            at = side * _number(leg["at_px"], path + ".at_px", cfg, mark=True)
            tighter = side * _number(leg["stop_mark_px"], path + ".stop_mark_px", cfg, stop=True)
            _require(prior < at <= px, path + ".at_px", "INVALID_TREND_PATH")
            _require(stop < tighter < at, path + ".stop_mark_px", "PROTECTION_NOT_TIGHTENED")
            stop = tighter
            _duration(leg["ttl_ms"], path + ".ttl_ms", frame["now"] + cfg.order_latency_ms)
        else:
            _require(frame["alo"] and leg["execution"] in ("GTC", "ALO"),
                     path + ".execution", "INVALID_ADVERSE_EXECUTION")
            _require(stop < px < prior, path + ".limit_px", "INVALID_ADVERSE_PATH")
            if p["invalidation"]["confirm"] == "MARK":
                _require(boundary < px, path + ".limit_px", "ADD_BEYOND_INVALIDATION")
            _duration(leg["rest_ttl_ms"], path + ".rest_ttl_ms", frame["now"] + cfg.cancel_latency_ms)
        prior = px
    last = max(prior, price)
    for i, leg in enumerate(adds):
        if leg["targets"] != "SHARED":
            # A reduction stops later adds. A custom trend target cannot
            # precede a still-planned increase. A pullback tranche can exit
            # below the primary entry if above its own purchase price.
            basis = last if leg["kind"] == "TREND" else side * positive(leg["limit_px"])
            _targets(leg["targets"], frame, cfg, side, basis, f"adds.{i}.targets")
    return last


def _targets(targets, frame, cfg, side, prior, group="targets"):
    _require(type(targets) is list and 1 <= len(targets) <= ORDER_WORKSPACE,
             group, "TARGETS_REQUIRED")
    total = 0
    for i, leg in enumerate(targets):
        path = f"{group}.{i}"
        _fields(leg, "limit_px share_bps execution", path=path)
        bps = leg["share_bps"]
        _require(type(bps) is int and 0 < bps <= 10000, path + ".share_bps", "INVALID_TARGET_SHARES")
        _require(leg["execution"] == "IOC" or (frame["alo"] and leg["execution"] in ("GTC", "ALO")),
                 path + ".execution", "INVALID_EXECUTION")
        px = side * _number(leg["limit_px"], path + ".limit_px", cfg)
        _require(px > prior, path + ".limit_px", "INVALID_TAKE_PROFIT")
        prior, total = px, total + bps
    _require(total == 10000, group, "INVALID_TARGET_SHARES")


def _wait(p, frame):
    # A permission-only wait must not be attributed to a trading choice.
    if "OPEN" not in frame["actions"]:
        _fields(p, _BASE, "wave")
        return
    _require(p.get("intent") in ("PASS", "NO_SETUP"), "intent", "WAIT_INTENT_REQUIRED")
    if p["intent"] == "NO_SETUP":
        _fields(p, _BASE + " intent", "wave")
        return
    _fields(p, _BASE + " intent method direction blocker change", "await_close wave")
    _require(p["method"] in METHODS, "method", "UNKNOWN_METHOD")
    _require(p["direction"] in ("LONG", "SHORT"), "direction", "INVALID_DIRECTION")
    _require(type(p["blocker"]) is str and p["blocker"] in BLOCKERS, "blocker", "INVALID_BLOCKER")
    _text(p["change"], "change")
    _require(len(p["change"]) <= 120 and p["change"].strip() != p["why"].strip(),
             "change", "INVALID_REASSESSMENT")
    if "await_close" in p:
        _require(p["blocker"] == "EVIDENCE" and p["await_close"] in STRUCTURE_TFS,
                 "await_close", "INVALID_EVIDENCE")


def final_intent(p):
    """Classify a validated final proposal, never a draft, fill or execution permission."""
    if p["action"] == "WAIT":
        return p.get("intent", "RESTRICTED")
    if p.get("trigger") or p["execution"] != "IOC":
        return "CONDITIONAL"
    return "IMMEDIATE"


def decision_reason(p, intent):
    """Fit the existing 240-character summary. The proposal retains the unabridged evidence."""
    suffix = ""
    if intent == "PASS":
        method = {"PULLBACK": "回撤", "BREAKOUT": "突破", "RANGE": "区间"}[p["method"]]
        side = "做多" if p["direction"] == "LONG" else "做空"
        label = f'放弃{method}{side}·{BLOCKERS[p["blocker"]]}'
        suffix = "｜重评条件 " + p["change"]
    elif intent == "CONDITIONAL":
        if p.get("trigger"):
            label = "触发要求 " + trigger_path(p["trigger"])
        else:
            label = p["execution"] + " 限价委托"
    else:
        label = {"IMMEDIATE": "立即委托", "NO_SETUP": "无候选", "RESTRICTED": "开仓受限"}[intent]
    room = 240 - len(label) - len(suffix) - 1
    why = p["why"]
    if len(why) > room:
        why = why[:room-1] + "…"
    return label + "｜" + why + suffix


def validate(p, frame, state, market):
    """Resolve structure once. Signed prices increase towards profit for either side."""
    _require(isinstance(p, dict), "", "OBJECT_REQUIRED")
    _require(p.get("id") == frame["id"], "id", "PLANNING_ID_MISMATCH")
    _require(p.get("action") in frame["actions"], "action", "ACTION_UNAVAILABLE")
    # Auxiliary facts never participate in _structure, re-entry or triggers.
    if "wave" in p:
        _require("wave" in frame, "wave", "WAVE_UNAVAILABLE")
        try:
            validate_use(p["wave"], frame["wave"], p["action"])
        except ValueError as exc:
            raise FieldError(str(exc).split(":")[0], "invalid", "wave") from None
    _text(p.get("why"), "why")
    if p["action"] == "WAIT":
        _wait(p, frame)
        return {}
    _fields(p, _REQUIRED, _OPTIONAL)
    _require(p["direction"] in ("LONG", "SHORT"), "direction", "INVALID_DIRECTION")
    _text(p["counter"], "counter")
    _duration(p["horizon_min"], "horizon_min", frame["now"], 60000)
    _require(p["on_horizon"] in ("EXIT", "REVIEW"), "on_horizon", "INVALID_HORIZON_ACTION")
    if frame.get("baseline") in FIXED_MANAGEMENT:
        _require(p["on_horizon"] == "EXIT", "on_horizon", "BASELINE_FIXED_MANAGEMENT")
        _require("management_event" not in p, "management_event", "BASELINE_FIXED_MANAGEMENT")
    if p["horizon_min"] < 60 or "repeat_if" in p:
        _text(p.get("repeat_if"), "repeat_if")
    with localcontext(CONTEXT):
        side = 1 if p["direction"] == "LONG" else -1
        price = side * _number(p["limit_px"], "limit_px", state.config)
        stop = side * _number(p["stop_mark_px"], "stop_mark_px", state.config, stop=True)
        _require(stop < price, "stop_mark_px", "INVALID_STOP")
        resolved, boundary = _structure(p, frame, side, price, stop)
        if p["invalidation"]["confirm"] == "MARK":
            _require(side * state.mark > boundary, "invalidation.ref", "ALREADY_INVALID")
        _entry(p, frame, state, market)
        last = _increments(p, frame, state.config, side, price, stop, boundary)
        _targets(p["targets"], frame, state.config, side, last)
        # A resting maker can still fill during cancellation. Check all derived
        # timestamps before authorization so a late fill cannot break settlement.
        cfg = state.config
        latest = frame["now"] + p["ttl_ms"] + p.get("trigger", {}).get("ttl_ms", 0)
        if "rest_ttl_ms" in p:
            latest += p["rest_ttl_ms"] + cfg.cancel_latency_ms
        _duration(p["horizon_min"], "horizon_min", latest, 60000)
        for index, leg in enumerate(p["adds"]):
            if leg["kind"] == "TREND":
                _duration(leg["ttl_ms"], f"adds.{index}.ttl_ms", latest)
            else:
                _duration(leg["rest_ttl_ms"], f"adds.{index}.rest_ttl_ms",
                          latest + 2 * cfg.order_latency_ms + cfg.cancel_latency_ms)
    return resolved


def conditions(p, resolved, *, legacy_close=False, check_price_now=True, gtc_book_wait=True,
               sequenced_close=True):
    """Spell out the proposal.1 dependencies for auditing, never as a command."""
    long = p["direction"] == "LONG"
    against = "<=" if long else ">="
    rule = p["invalidation"]
    invalidation = dict(source="hl", metric=rule["confirm"], operator=against,
                        value=resolved[rule["ref"]]["px"])
    if rule["confirm"] == "CLOSE":
        invalidation["tf"] = resolved[rule["ref"]]["tf"]
        if sequenced_close:
            invalidation["sequenced_close"] = True
    entry = dict(source="hl", mode="IMMEDIATE")
    if gtc_book_wait and p["execution"] == "GTC":
        entry["gtc_book_wait"] = True
    if "trigger" in p:
        mode = "CLOSE_THEN_TRADE" if "close_tf" in p["trigger"] else "TRADE"
        entry.update(mode=mode, path=p["trigger"], cancel_on=["GAP", "EXPIRY", "INVALID"])
        if check_price_now:
            entry["at_admission"] = admission_mode(p["trigger"])
        if mode == "CLOSE_THEN_TRADE" and not legacy_close:
            path = p["trigger"]
            if path.get("on_close"):
                entry["mode"] = "CLOSE"
            entry["pause_before_first_close"] = "WS_RECONNECT"
            if (rule["confirm"] == "CLOSE" and path["close_tf"] == invalidation["tf"]
                    and path["operator"] == against):
                first, boundary = positive(path["value"]), positive(invalidation["value"])
                _require(first > boundary if long else first < boundary,
                         "trigger.close_tf", "ENTRY_CLOSE_CONFLICT")
    adds = []
    for index, leg in enumerate(p["adds"]):
        gate = dict(leg=index + 1, after="ENTRY_COMPLETE_WITH_FILLS", protection="CURRENT",
                    cancel_on=["INVALID", "UNKNOWN", "REDUCTION", "EXPIRY"])
        if leg["kind"] == "TREND":
            gate.update(after=f"ADD_{index}_FILLED" if index else gate["after"],
                        source="hl", metric="MARK", operator=">=" if long else "<=",
                        value=leg["at_px"], protection="TIGHTEN_CONFIRMED")
        adds.append(gate)
    return dict(entry=entry, invalidation=invalidation, adds=adds,
                stop=dict(source="hl", metric="MARK", operator=against, value=p["stop_mark_px"]),
                horizon=dict(from_event="FIRST_FILL", minutes=p["horizon_min"], action=p["on_horizon"]))
