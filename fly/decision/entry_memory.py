"""One historical observation for a flat WAIT. No orders or scheduler state."""

from copy import deepcopy
from decimal import Decimal, localcontext

from fly.market.reviews import WATCH_CHECKS, validate_watch
from fly.model import check, integer, keys
from fly.precision import CONTEXT, decimal
from .ledger import trigger_path
from .market import _age, _buy_pct, _flow_available, _fmt, _latest_bar, _number, _prints, _status, _usd

_FIELDS = {
    "flow": ("buy15", "usd15", "buy5", "usd5"),
    "depth": ("bids", "asks"),
    "oi": ("oi",),
}
_PRICES = {"price": "成交", "mark": "标记", "mid": "中价"}
_SAMPLE = 2


def cadence(market, request, reference, extended):
    """Freeze scheduling evidence at dispatch. Never use the reply-time quote or prose."""
    hl = market["venues"]["hl"]
    windows = (hl.get("candles") or {}).get("windows", {})
    now = market["as_of_ms"]
    atr = (_number(windows["15m"].get("atr14"))
           if _latest_bar(windows, "15m", now) else None)
    facts = {"cadence": 1}
    current = snapshot(market)
    if atr and atr > 0:
        facts.update(atr15=format(atr, "f"), levels={k: current[k] for k in _PRICES if k in current})
    if not reference or not request or request.get("reasons") != ["SCHEDULED"]:
        return facts
    # Displacement is a timer hint only. A registered entry, a confirmed watch
    # or an account event can always act before the next ordinary reservation.
    old = reference["values"]
    if all(k in v for v in (old, current) for k in ("bid", "ask")):
        with localcontext(CONTEXT):
            move = abs(sum(decimal(current[k]) - decimal(old[k]) for k in ("bid", "ask"))) / 2
            if not move or (atr and move < atr):
                facts["repeat_floor"] = 60 if extended else 45
    return facts


def reservation(policy, watch, minutes):
    """Only a complete, accepted price candidate can justify a short idle timer."""
    if not policy or policy.get("cadence") != 1:
        return minutes
    if floor := policy.get("repeat_floor"):
        return max(minutes, floor)
    levels = policy.get("levels", {})
    with localcontext(CONTEXT):
        for w in watch:
            if "atr15" not in policy:
                return minutes
            price = levels.get(w["metric"])
            if price is not None and abs(decimal(w["value"]) - decimal(price)) <= decimal(policy["atr15"]):
                return minutes
    return max(minutes, policy["default_minutes"])


def snapshot(market):
    """Read only fresh HL facts at dispatch, never at reply time."""
    hl = market.get("venues", {}).get("hl", {})
    values = {}

    def fresh(stream):
        return not _status(hl, stream) and _age(hl, stream) is not None

    def put(name, raw):
        value = _number(raw)
        if value is not None and value >= 0 and len(format(value, "f")) <= 40:
            values[name] = format(value, "f")

    if fresh("book"):
        book = hl.get("book") or {}
        put("mid", book.get("mid"))
        for side in ("bid", "ask"):
            put(side, book.get(side))
            put(side + "s", (book.get(side + "s") or {}).get("top5_quote"))
    if fresh("mark"):
        put("mark", hl.get("context", {}).get("mark"))
    if fresh("oi"):
        put("oi", hl.get("context", {}).get("oi"))
    flow = hl.get("flow") or {}
    if fresh("trade"):
        put("price", flow.get("last_px"))
    if _flow_available(hl):
        windows = flow.get("seconds", {})
        for seconds, minutes in (("900", "15"), ("300", "5")):
            window = windows.get(seconds) or {}
            buy = _buy_pct(window)
            if window.get("full_history") is True and _prints(window) and buy is not None:
                put("buy" + minutes, buy)
                put("usd" + minutes, window["quote_volume"])
    return values


def remember(at_ms, values, watch):
    # The gateway already filtered rejected fields. Old paper scripts can
    # carry generic alerts without a direction or a non-price question.
    questions = [c for c in watch if c.get("check") in WATCH_CHECKS and "direction" in c]
    fields = {"bid", "ask"}
    for item in questions:
        fields.add(item["metric"])
        fields.update(_FIELDS[item["check"]])
    return dict(at_ms=at_ms, count=len(questions), paths=deepcopy(questions[:_SAMPLE]),
                values={k: v for k, v in values.items() if k in fields})


def validate(reference):
    keys(reference, "at_ms count paths values")
    integer(reference["at_ms"])
    count = integer(reference["count"])
    paths = reference["paths"]
    check(count <= 64 and type(paths) is list and len(paths) == min(count, _SAMPLE), "INVALID_ENTRY_REFERENCE")
    validate_watch({"conditions": paths}, 0, idle=True, allow_check=True)
    check(all("check" in c for c in paths), "INVALID_ENTRY_REFERENCE")
    values = reference["values"]
    keys(values, optional="bid ask price mark mid " + " ".join(key for fields in _FIELDS.values() for key in fields))
    for name, value in values.items():
        check(type(value) is str and decimal(value) >= 0, "INVALID_ENTRY_REFERENCE")
        if name.startswith("buy"):
            check(decimal(value) <= 100, "INVALID_ENTRY_REFERENCE")


def comparison_line(reference, now, hits, progress=None, *, plan=False):
    elapsed = integer(now - reference["at_ms"])
    v = reference["values"]
    with localcontext(CONTEXT):
        parts = [f"上轮空仓快照（{elapsed // 1000}秒前，仅对照）",
                 f"HL买卖{_fmt(v.get('bid'))}/{_fmt(v.get('ask'))}"]
        # A current hit carries its own exact direction and path in the
        # wake header. Do not duplicate it or imply another path also hit.
        if not hits and not plan:
            count = reference["count"]
            parts.append(f"当时登记{count}条提醒" + ("，仅列前两条" if count > _SAMPLE else ""))
            for c in reference["paths"]:
                path = f"{c['direction']} {c['metric']}{trigger_path(c)} {c['check']}"
                if status := (progress or {}).get(c["id"]):
                    suffix = "末价已到，待复核" if status["pending"] else f"已完成{status['step']}步"
                    path += f" v{status['rev']} {suffix}"
                parts.append(path)
        compared = hits or reference["paths"]
        for key, label in _PRICES.items():
            if any(c.get("metric") == key for c in compared):
                parts.append(label + _fmt(v.get(key)))
        checks = {c.get("check") for c in compared}
        if "flow" in checks:
            for m in ("15", "5"):
                buy, volume = v.get("buy" + m), v.get("usd" + m)
                if buy is None or volume is None:
                    parts.append(f"{m}m主动成交未知")
                else:
                    parts.append(f"{m}m成交{_usd(volume)} USD 主买{_fmt(buy, 1)}%")
        if "depth" in checks:
            parts.append(f"前5档买卖额{_usd(v.get('bids'))}/{_usd(v.get('asks'))} USD")
        if "oi" in checks:
            parts.append("OI " + _fmt(v.get("oi"), 0, unit=" BTC"))
        return " ".join(parts)


def economics(candidate, cfg, entry=None):
    """USD per BTC, taker on both legs. Only stress the stop, just as admission does."""
    setup = candidate["setup"]
    with localcontext(CONTEXT):
        side = 1 if candidate["direction"] == "LONG" else -1
        price = decimal(setup["limit_px"] if entry is None else entry)
        target = decimal(setup["target_px"])
        exit_px = decimal(setup["stop_mark_px"]) * (1 - side * cfg.stress_bps / 10000)
        fees = (price + target) * cfg.taker_rate
        stop_fees = (price + exit_px) * cfg.taker_rate
        return {k: format(v, "f") for k, v in dict(
            fees=fees, net=side * (target - price) - fees,
            stop_fees=stop_fees, loss=side * (price - exit_px) + stop_fees,
        ).items()}


def setup_line(candidate, cfg, current):
    setup = candidate["setup"]
    side = candidate["direction"]
    entry = setup["limit_px"]

    def estimate(price):
        values = economics(candidate, cfg, price)
        return "/".join(format(Decimal(values[key]), ".2f") for key in ("fees", "net", "loss"))

    line = (f"候选原约定 {side} 最差入场{entry} 目标{setup['target_px']} 止损{setup['stop_mark_px']} "
            f"通过={setup['confirm']} 失效={setup['invalid_if']} "
            f"双边费/目标净利/压力损失USD每BTC={estimate(entry)}")
    if current is not None:
        price = current.get("ask" if side == "LONG" else "bid")
        if price is None:
            return line + " 现价未知"
        outside = decimal(price) > decimal(entry) if side == "LONG" else decimal(price) < decimal(entry)
        line += f" 当前一档{price}={estimate(price)}" + (" 超出原限价" if outside else " 限内")
    return line + " 双边Taker，仅止损加压，未计资金费及目标滑点"
