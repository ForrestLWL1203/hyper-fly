"""Bounded, optional wave evidence. No authorization, trigger or risk semantics."""
from decimal import Decimal, localcontext

from fly.market.candles import MINUTE, WINDOW_MS
from fly.market.model import digest
from fly.market.waves import VERSION
from fly.model import check, integer
from fly.precision import CONTEXT

_TFS = ("1h", "4h")
_IMPACTS = {
    "WAIT": ("WAIT",), "OPEN": ("ENTRY", "SIZE", "EXIT"),
    "PREVIEW": ("ENTRY", "SIZE", "EXIT"),
}
_MANAGED = {
    "WAIT": ("HOLD",), "PROTECT": ("PROTECT",), "REDUCE": ("REDUCE",),
    "CLOSE": ("EXIT",), "CANCEL": ("EXIT",), "MANAGE": ("PROTECT", "REDUCE", "EXIT"),
}


def _ref(card, tf, frame):
    # Bind even an unchanged candidate to this receipt cut and exact interpretation.
    return "w" + digest([card["id"], card["market_id"], tf, frame])[:16]


def packet(snapshot, market_id, now):
    """Create a detached card from the current book, never from model output."""
    check(snapshot["version"] == VERSION and snapshot["source"] == "hl" and
          snapshot["symbol"] == "BTC" and snapshot["as_of_ms"] == now and
          digest({k: v for k, v in snapshot.items() if k != "id"}) == snapshot["id"],
          "WAVE_SNAPSHOT_MISMATCH")
    card = {k: snapshot[k] for k in ("version", "id", "cursor", "as_of_ms", "width")}
    summary = snapshot["summary"]
    card.update(market_id=market_id, relation=summary["context"]["relation"], frames={})
    for tf in _TFS:
        item = summary[tf]
        if item["status"] == "UNKNOWN":
            continue
        raw = next(c for c in snapshot["frames"][tf]["candidates"] if c["id"] == item["id"])
        anchors = [[p["id"], p["kind"], p["px"], p["open_ms"], p["confirmed_ms"]]
                   for p in item["anchors"]]
        frame = dict(id=item["id"], anchors=anchors, confirmed_ms=item["confirmed_ms"],
                     direction=item["direction"], retracement=item["retracement"],
                     reclaim_level=item["reclaim_level"], reclaimed=item["reclaimed"],
                     revisited=item["revisited"], local_invalidated=item["local_invalidated"],
                     possible=[dict(code=a["code"], pending=a["pending"][:], disputes=a["disputes"][:])
                               for a in item["interpretations"]],
                     excluded=[dict(code=a["code"], conflicts=a["conflicts"][:]) for a in item["conflicts"]])
        # An old P2 projection is not a new objective after P1 has been revisited.
        if len(anchors) == 3 and frame["possible"] and not (item["local_invalidated"] or item["revisited"]):
            projected = raw["projections"]["a"].get("1")
            if projected:
                frame["equal_leg"] = projected
        frame["ref"] = _ref(card, tf, frame)
        card["frames"][tf] = frame
    if not card["frames"]:
        return None
    card["digest"] = digest(card)
    validate_packet(card, market_id, now)
    return card


def validate_packet(wave, market_id, now):
    """Revalidate the saved card without consulting current or future market data."""
    try:
        check(wave["version"] == VERSION and wave["market_id"] == market_id
              and integer(wave["as_of_ms"]) == now and integer(wave["cursor"], minimum=1)
              and integer(wave["width"], minimum=1)
              and wave["digest"] == digest({k: v for k, v in wave.items() if k != "digest"}),
              "WAVE_SNAPSHOT_MISMATCH")
        frames = wave["frames"]
        check(isinstance(frames, dict) and frames and set(frames) <= set(_TFS), "WAVE_FRAME_INVALID")
        for tf, frame in frames.items():
            values = {k: v for k, v in frame.items() if k != "ref"}
            check(frame["ref"] == _ref(wave, tf, values) and
                  3 <= len(frame["anchors"]) <= 6 and integer(frame["confirmed_ms"]) <= now
                  and all(integer(p[3]) < integer(p[4]) <= frame["confirmed_ms"]
                          for p in frame["anchors"]), "WAVE_FRAME_INVALID")
    except (TypeError, IndexError, KeyError, AttributeError, RecursionError):
        raise ValueError("WAVE_FRAME_INVALID") from None


def validate_use(use, wave, action):
    check(wave is not None, "WAVE_UNAVAILABLE")
    validate_note(use, [f["ref"] for f in wave["frames"].values()], _IMPACTS.get(action, ()))


def validate_management_use(use, refs, action):
    validate_note(use, refs, _MANAGED.get(action, ()))


def validate_note(use, refs, impacts):
    from .wire import _UNSAFE

    check(isinstance(use, dict) and set(use) == {"ref", "impact", "why"}, "WAVE_FIELDS")
    check(isinstance(use["ref"], str) and use["ref"] in refs, "WAVE_STALE_REF")
    check(use["impact"] in impacts, "WAVE_IMPACT")
    why = use["why"]
    check(type(why) is str and why.strip() and why.isprintable() and len(why) <= 120
          and not _UNSAFE.search(why), "WAVE_REASON")


_LABELS = {
    "IMPULSE": "推动", "ZIGZAG_AB": "锯齿AB",
    "P2_FULL_RETRACE": "P2完全回撤", "P3_BEYOND_P1": "P3越P1",
    "P3_NOT_BEYOND_P1": "P3未越P1", "P4_CLEAR_OF_P1": "P4不入一浪",
    "P4_OVERLAPS_P1": "P4进入一浪", "THIRD_LENGTH": "三浪长度",
    "THIRD_SHORTEST_RELATIVE": "三浪相对最短", "THIRD_TIED_SHORTEST": "三浪并列最短",
    "LENGTH_METRIC_DISAGREEMENT": "绝对与相对长度冲突", "P5_NOT_BEYOND_P3": "P5未越P3",
    "B_CROSSED_A_ORIGIN": "B越A起点", "B_TOUCHED_A_ORIGIN": "B触A起点",
    "P1_INTRABAR_ORDER_UNKNOWN": "P1同根时序未知",
    "CONTAINED": "包含", "OVERLAP": "交叠", "DISJOINT": "分离", "UNKNOWN": "未知",
}


def _labels(items):
    return "/".join(_LABELS.get(key, key) for key in items)


def _describe(tf, frame, now):
    with localcontext(CONTEXT):
        pct = Decimal(frame["retracement"]) * 100
    # Percent is displayed only. The reference binds the unrounded calculation.
    age = (now - frame["confirmed_ms"]) // MINUTE
    last = (now - frame["anchors"][-1][3] - WINDOW_MS[tf]) // MINUTE
    parts = [tf, frame["ref"], "起段" + ("上行" if frame["direction"] == "LONG" else "下行"),
             "→".join(p[2] for p in frame["anchors"]), f"末点收盘距今{last}分，整组可见{age}分",
             f"P2回撤{pct:.2f}%",
             ("已收回" if frame["reclaimed"] else "未收回") + frame["reclaim_level"]]
    if frame["revisited"]:
        parts.append("已重访P1")
    if frame["local_invalidated"]:
        parts.append("已越P2局部失效")
    if frame.get("equal_leg"):
        parts.append("P2等长投射" + frame["equal_leg"])
    for alt in frame["possible"]:
        text = "可能" + _LABELS.get(alt["code"], alt["code"])
        if alt["pending"]:
            text += "待验" + _labels(alt["pending"])
        if alt["disputes"]:
            text += "争议" + _labels(alt["disputes"])
        parts.append(text)
    for alt in frame["excluded"]:
        parts.append("排除" + _LABELS.get(alt["code"], alt["code"]) + "(" + _labels(alt["conflicts"]) + ")")
    return " ".join(parts)


def lines(wave):
    header = "HL已收波浪，锚点从P0起，起段方向不预测后市。未验子浪、楔形或复杂调整"
    if len(wave["frames"]) > 1:
        header += "，1h与4h仅时间" + _LABELS.get(wave["relation"], "未知")
    else:
        header += "，另一周期未知"
    return [header, *(_describe(tf, wave["frames"][tf], wave["as_of_ms"])
                      for tf in _TFS if tf in wave["frames"])]


def management_lines(mandate, audit, market_id, now):
    """Keep the actual plan rationale separate from a newly calculated label."""
    old = mandate["context"]["wave"]
    use = mandate["proposal"].get("wave")
    result = []
    if use:
        tf, frame = next((k, f) for k, f in old["frames"].items() if f["ref"] == use["ref"])
        prices = "→".join(p[2] for p in frame["anchors"])
        result.append(f"原波浪佐证 {tf} {prices} {use['impact']} {use['why']}（已锁定，不重画）")
    else:
        result.append("开仓未引用波浪，仍按原方法管理")
    result.append("浪标变化或局部越界不能单独撤权、解冻、放宽止损或代替续持证据")
    wave = audit.get("packet")
    if not wave:
        return [*result, "当前波浪缺测，依据原计划与其他事实判断"], []
    validate_packet(wave, market_id, now)
    refs = []
    for tf in _TFS:
        current, before = wave["frames"].get(tf), old["frames"].get(tf)
        if not current:
            if before:
                result.append(f"{tf}波浪当前缺测")
            continue
        refs.append(current["ref"])
        # A fresh reference does not by itself mean the structure has changed.
        if before and all(current[k] == before.get(k) for k in current if k != "ref"):
            prices = "→".join(p[2] for p in current["anchors"])
            result.append(f"{tf} {current['ref']} 较开仓结构未变 " +
                          ("" if use and before["ref"] == use["ref"] else prices))
        else:
            result.append("当前波浪 " + _describe(tf, current, now))
    return result, refs
