"""One historical observation for a flat WAIT. No orders or scheduler state."""

from copy import deepcopy
from decimal import localcontext

from fly.market.reviews import WATCH_CHECKS, validate_watch
from fly.model import check, integer, keys
from fly.precision import CONTEXT, decimal
from .ledger import trigger_path
from .market import _age, _buy_pct, _fmt, _number, _prints, _status, _usd

_FIELDS = {
    "flow": ("buy15", "usd15", "buy5", "usd5"),
    "depth": ("bids", "asks"),
    "oi": ("oi",),
}
_PRICES = {"price": "成交", "mark": "标记", "mid": "中价"}
_SAMPLE = 2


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
    if fresh("trade"):
        flow = hl.get("flow") or {}
        put("price", flow.get("last_px"))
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


def comparison_line(reference, now, hits):
    elapsed = integer(now - reference["at_ms"])
    v = reference["values"]
    with localcontext(CONTEXT):
        parts = [f"上轮空仓快照（{elapsed // 1000}秒前，仅对照）",
                 f"HL买卖{_fmt(v.get('bid'))}/{_fmt(v.get('ask'))}"]
        # A current hit carries its own exact direction and path in the
        # wake header. Do not duplicate it or imply another path also hit.
        if not hits:
            count = reference["count"]
            parts.append(f"当时登记{count}条提醒" + ("，仅列前两条" if count > _SAMPLE else ""))
            for c in reference["paths"]:
                parts.append(f"{c['direction']} {c['metric']}{trigger_path(c)} {c['check']}")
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
