"""Render a frozen news.1 projection without exposing wire text or source metadata."""

from datetime import datetime, timezone

from fly.news.calendar import FIELDS
from fly.news.events import WINDOW
from fly.news.model import DAY, HOUR


_SOURCE = {
    "fed": "美联储",
    "bls": "BLS",
    "fred": "FRED",
    "bea": "BEA",
    "manual": "人工",
    "reuters": "路透",
    "ap": "美联社",
    "sec": "SEC",
    "official": "官方",
}
_HEALTH = {
    "ok": "正常",
    "stale": "过期",
    "down": "中断",
    "gap": "有缺口",
    "recovering": "恢复中",
    "partial": "不全",
    "unknown": "未知",
}
_TOPIC = {
    "CPI": "CPI",
    "NFP": "非农",
    "PPI": "PPI",
    "GDP": "GDP",
    "PCE": "PCE",
    "FOMC": "FOMC利率",
    "POWELL": "美联储发布会",
    "MINUTES": "会议纪要",
}
_FIELD = {
    "mom": "环比",
    "yoy": "同比",
    "core_mom": "核心环比",
    "core_yoy": "核心同比",
    "payrolls": "新增",
    "prior_revised": "上期修订至",
    "growth": "增长",
    "rate_lower": "下限",
    "rate_upper": "上限",
}
_SUBJECT = {
    "US": "美国",
    "CUBA": "古巴",
    "IRAN": "伊朗",
    "ISRAEL": "以色列",
    "RUSSIA": "俄罗斯",
    "UKRAINE": "乌克兰",
    "CHINA": "中国",
    "TAIWAN": "台湾",
    "HAMAS": "哈马斯",
    "LEBANON": "黎巴嫩",
    "HEZBOLLAH": "真主党",
    "INDIA": "印度",
    "PAKISTAN": "巴基斯坦",
    "NORTH_KOREA": "朝鲜",
    "SOUTH_KOREA": "韩国",
    "HORMUZ": "霍尔木兹海峡",
    "SUEZ": "苏伊士运河",
    "RED_SEA": "红海",
    "FED": "美联储",
    "BLACKROCK": "贝莱德",
    "STRATEGY": "Strategy",
    "HYPERLIQUID": "Hyperliquid",
    "BINANCE": "Binance",
    "COINBASE": "Coinbase",
    "BYBIT": "Bybit",
    "KRAKEN": "Kraken",
    "BITGO": "BitGo",
    "BITFINEX": "Bitfinex",
    "BITSTAMP": "Bitstamp",
    "OKX": "OKX",
    "BTC": "BTC网络",
    "SEC": "SEC",
    "CFTC": "CFTC",
}
_ACTION = {
    "ATTACK": "军事袭击",
    "NEGOTIATE": "停火磋商",
    "CEASEFIRE": "停火",
    "START": "停火生效",
    "AGREE": "达成停火",
    "BREAK": "停火破裂",
    "BLOCKED": "通航受阻",
    "REOPEN": "恢复通航",
    "THEFT_OR_BREACH": "失窃或遭入侵",
    "PAUSE": "暂停提现",
    "RESUME": "恢复提现",
    "DISRUPTION": "服务中断",
    "RESTORE": "服务恢复",
    "CUT": "降息",
    "HIKE": "加息",
    "HOLD": "利率不变",
    "STATEMENT": "发布议息声明",
    "APPROVE": "批准BTC相关事项",
    "RESTRICT": "限制BTC相关事项",
    "ACQUIRE": "增持BTC",
    "SELL": "减持BTC",
}


def _health(sources, now):
    def status(feed):
        return _HEALTH.get(sources.get(feed, {}).get("status"), "未知")

    def group(name, feeds):
        issues = {}
        for feed, label in feeds.items():
            state = status(feed)
            if state != "正常":
                issues.setdefault(state, []).append(label)
        if not issues:
            return name + "正常"
        if len(issues) == 1 and len(next(iter(issues.values()))) == len(feeds):
            return name + next(iter(issues))
        return name + "、".join("/".join(labels) + s for s, labels in issues.items())

    calendar = {"fed.meetings": "Fed", "bls.calendar": "BLS"}
    releases = {"fed.rss": "Fed", "bls.cpi": "CPI", "bls.nfp": "非农"}
    for feed, parent, label in (
        ("fed.statement", "fed.rss", "利率声明"),
        ("bls.cpi_page", "bls.cpi", "CPI原表"),
    ):
        if feed in sources and status(feed) != status(parent):
            releases[feed] = label
    month = datetime.fromtimestamp(now // 1000, timezone.utc).strftime("%Y-%m")
    for key, name in (
        ("fed.calendar", "Fed月历"),
        ("fred.cpi", "FRED-CPI"),
        ("fred.nfp", "FRED-非农"),
    ):
        feed = f"{key}.{month}"
        if feed in sources:
            calendar[feed] = name
    wire = "路透" + status("reuters")
    gap = sources.get("reuters", {}).get("last_gap_ms")
    if gap is not None:
        wire += f"（{_clock(gap, now)}有缺口）"
    return f"{group('日历', calendar)} {group('公布源', releases)} {wire}"


def _clock(ms, now):
    fmt = "%H:%M:%S" if ms // DAY == now // DAY else "%Y-%m-%dT%H:%M:%S"
    text = datetime.fromtimestamp(ms // 1000, timezone.utc).strftime(fmt)
    return text + (f".{ms % 1000:03}" if ms % 1000 else "")


def _times(fact, published, now):
    first, current = fact["first_received_ms"], fact["received_ms"]
    if first == current:
        return f"发{_clock(published, now)} 首收{_clock(first, now)}"
    # A release shares its event ID with the earlier schedule.
    return f"发{_clock(published, now)} 事件首收{_clock(first, now)} 本版收{_clock(current, now)}"


def _remaining(ms):
    if ms < 60_000:
        return f"{ms / 1000:g}秒"
    if ms < HOUR:
        minutes, seconds = divmod((ms + 999) // 1000, 60)
        return f"{minutes}分" + (f"{seconds}秒" if seconds else "")
    hours, minutes = divmod((ms + 59_999) // 60_000, 60)
    return f"{hours}小时" + (f"{minutes}分" if minutes else "")


def _schedule(fact, now):
    sched = fact["schedule"]
    state = fact["state"]
    label = _TOPIC[fact["topic"]]
    source = _SOURCE[sched["source"]]
    if state == "COUNTDOWN":
        verb = "开始" if fact["topic"] == "POWELL" else "公布"
        info = f"距{verb}{_remaining(fact['remaining_ms'])}"
    elif state == "PENDING_RESULT":
        info = f"{_clock(sched['scheduled_ms'], now)}已到点 结果待核实"
    elif state == "DATE_ONLY":
        info = f"{sched['local_time']}当地时间未定"
    else:
        info = {"CONFLICT": "排期冲突待核实", "POSTPONED": "推迟", "CANCELED": "取消"}[state]
    return f"{source} {label} {info}"


def _release(fact, now):
    result = fact["result"]
    topic = fact["topic"]
    unit = "人" if topic == "NFP" else "%"
    values = result["values"]
    numbers = [f"{_FIELD[key]}{values[key]}{unit}" for key in FIELDS[topic] if values[key] is not None]
    if len(numbers) < len(values):
        numbers.append("其余待核实" if numbers else "数值待核实")
    status = "修订" if result["revision"] > 1 else "公布"
    prefix = f"{_SOURCE[result['source']]} {_TOPIC[topic]} {fact['period']}{status}"
    return " ".join([prefix, *numbers, _times(fact, result["published_ms"], now)])


def _story(fact, now):
    claim = fact["claim"]
    source = _SOURCE[fact["claim_source"]]
    action = _ACTION[claim["action"]]
    subject = "、".join(_SUBJECT[s] for s in claim["subjects"])
    if claim.get("actor") and claim.get("target"):
        subject = f"{_SUBJECT[claim['actor']]}对{_SUBJECT[claim['target']]}"
    elif claim["topic"] == "MILITARY" and subject:
        subject = f"涉及{subject}的"
    if claim["topic"] in {"SECURITY", "WITHDRAWAL"}:
        subject += {"BTC": " BTC", "PLATFORM": "全平台"}.get(claim["scope"], "")
    status = {
        "DENIED": "说法遭否认",
        "RETRACTED": "报道撤回",
        "ESCALATED": "升级",
        "PROPOSED": "仅提议",
        "REPORTED": "据称",
    }.get(claim["status"], "")
    if not fact["source_available"]:
        status = "原帖不可用" if fact["reason"] == "POST_UNAVAILABLE" else "原帖不再支持说法"
    elif fact["reason"] == "CORRECTION":
        status = "更正 " + status
    attribution = "未核实" if claim["attribution"] == "UNVERIFIED" else "官方发布"
    speaker = "特朗普称" if claim.get("attributed_to") == "TRUMP" else ""
    title = f"「{speaker}{subject}{action}」"
    return " ".join(
        filter(
            None,
            (source, attribution, status.strip(), title, _times(fact, fact["reported_ms"], now)),
        )
    )


def news_lines(snapshot: dict | None, *, compact=False) -> list[str]:
    """Keep critical events in both modes. Use the snapshot cutoff and UTC throughout."""
    if not snapshot or not snapshot["through_cursor"]:
        return ["日历/新闻未接入"]
    now = snapshot["as_of_ms"]
    lines = [_health(snapshot["sources"], now)]
    agenda = snapshot["agenda"]
    future = [f for f in agenda if f["state"] == "COUNTDOWN"]
    if future:
        # The agenda ranks S before A. Keep a nearer A and simultaneous releases too.
        nearest = min(f["remaining_ms"] for f in future)
        for f in future:
            if f is future[0] or f["remaining_ms"] <= max(nearest, 900_000):
                lines.append(_schedule(f, now))
    date_only = [f for f in agenda if f["state"] == "DATE_ONLY"]
    if date_only:
        lines.append(_schedule(min(date_only, key=lambda f: f["schedule"]["local_time"]), now))
    for f in agenda:
        if f["state"] in {"CONFLICT", "PENDING_RESULT", "POSTPONED"}:
            lines.append(_schedule(f, now))

    seen = set()
    ordinary = []
    for f in snapshot["changes"] + agenda + snapshot["unverified"]:
        if f["event_id"] in seen or f["disposition"] == "LOCAL":
            continue
        seen.add(f["event_id"])
        age = now - f["available_ms"]
        if f.get("result") and age <= DAY:
            lines.append(_release(f, now))
        elif f.get("state") == "CANCELED" and age <= DAY:
            lines.append(_schedule(f, now))
        elif f.get("claim"):
            if "claim_evidence" in f:
                f = {**f, **f["claim_evidence"]}
            if f["disposition"] == "LOCAL" or now - f["available_ms"] > WINDOW:
                continue
            # A live correction of a backfilled story can be NEXT, not URGENT.
            # It must survive both the ordinary-story limit and a tighter input cap.
            if (
                f["disposition"] == "URGENT"
                or f["claim"]["topic"] == "FOMC"
                or f["reason"] == "CORRECTION"
                or not f["source_available"]
                or f["claim"]["status"] in ("DENIED", "RETRACTED")
            ):
                lines.append(_story(f, now))
            else:
                ordinary.append(f)
    if not compact and ordinary:
        lines.append(_story(max(ordinary, key=lambda f: f["cursor"]), now))
    if any(snapshot["omitted"].values()):
        lines.append("新闻快照有省略")
    return lines
