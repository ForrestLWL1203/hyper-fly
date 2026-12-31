"""Render only whitelisted observations from a frozen, full market.1 projection."""

from decimal import localcontext

from fly.market.candles import HOLDING_HOURS, HOLDING_MIN_N, MINUTE, REFERENCE_N, WINDOW_MS
from fly.precision import CONTEXT, decimal


def _number(value):
    try:
        return decimal(value)
    except ValueError:
        return None


def _fmt(value, places=None, *, signed=False, unit=""):
    n = _number(value)
    if n is None:
        return "缺"
    if places is not None and n:
        # Preserve the direction of small changes instead of printing signed zero.
        n = round(n, places) or n
    text = format(n.normalize(), "f") if n else "0"
    return ("+" if signed and n > 0 else "") + text + unit


def _usd(value):
    n = _number(value)
    if n is None:
        return "缺"
    if n >= 1_000_000:
        return _fmt(n / 1_000_000, 2, unit="M")
    if n >= 1000:
        return _fmt(n / 1000, 0 if n >= 100_000 else 1, unit="k")
    return _fmt(n, 2)


def _rate(value):
    n = _number(value)
    return _fmt(n * 100, 8, unit="%") if n is not None else "缺"


def _series(values, places=2, *, signed=True):
    items = [_fmt(value, places, signed=signed) for value in values]
    return "缺" if all(s == "缺" for s in items) else "/".join(items) + "%"


def _status(venue, field):
    status = venue.get("health", {}).get(field, {}).get("status")
    return {"ok": "", "stale": "过期", "gap": "断流"}.get(status, "未知")


def _age(venue, field):
    age = venue.get("health", {}).get(field, {}).get("age_ms")
    return age if type(age) is int and age >= 0 else None


def _timing(hl, compact):
    names = {"book": "盘口", "trade": "逐笔", "mark": "标记"}
    ages = {field: _age(hl, field) for field in names}
    if None not in ages.values() and not any(_status(hl, field) for field in names):
        label = "盘/逐笔/标" if compact else "盘口/逐笔/标记年龄"
        timing = label + "/".join(map(str, ages.values())) + "ms"
    else:
        parts = []
        for field, age in ages.items():
            status = _status(hl, field)
            detail = status + f"{age}ms" if age is not None else status or "缺"
            parts.append(names[field] + detail)
        timing = " ".join(parts)
    if not _status(hl, "mark") and hl["health"]["mark"].get("exchange_ms") is None:
        timing += " 标记按接收计"
    return timing


def _quotes(hl, execution, compact, *, current_only=False):
    timing = _timing(hl, compact)
    book = hl.get("book") if not _status(hl, "book") else None
    ctx = hl.get("context", {})
    mark = _status(hl, "mark") or _fmt(ctx.get("mark"))
    index = _status(hl, "index") or _fmt(ctx.get("index"))
    bid = _fmt(book.get("bid")) if book else "缺"
    ask = _fmt(book.get("ask")) if book else "缺"
    if execution.get("awaiting_new_book") is True:
        state = "待新盘口不可执行"
    elif (
        execution.get("fresh_book_and_mark") is True
        and execution.get("executable") is not False
        and not _status(hl, "mark")
        and _age(hl, "book") is not None
        and _age(hl, "mark") is not None
        and "缺" not in (mark, bid, ask)
    ):
        state = "可执行"
    else:
        state = "不可执行"
    prices = f" 买卖{bid}/{ask}" if book else ""
    if current_only:
        # AI price watches can follow different streams. An executable quote
        # is not evidence that the last trade or the mark crossed a threshold.
        if book and _age(hl, "book") is not None:
            prices += " 中价" + _fmt(book.get("mid"))
        if not _status(hl, "trade") and _age(hl, "trade") is not None:
            prices += " 最新成交" + _fmt((hl.get("flow") or {}).get("last_px"))
    if not _status(hl, "mark"):
        prices += f" 标记{mark}"
    if "paper_best" in execution:
        state = "公开盘口"
        prices += " 模拟剩余买一/卖一=" + "/".join(
            f"{_fmt(side[0])}×{_fmt(side[1])}BTC" if side else "已耗尽"
            for side in execution["paper_best"]
        )
    lines = [f"HL {state} {timing}{prices} 指数{index}"]
    if book:
        sides = (book.get("bids", {}), book.get("asks", {}))
        top = "/".join(_usd(side.get("top5_quote")) for side in sides)
        depth = f"前5档买卖额{top} USD"
        if current_only:
            return [*lines, depth + " 点差" + _fmt(book.get("spread_bps"), 2, unit="bp")]
        if not compact:
            changes = _series((side.get("top5_change_10s_pct") for side in sides), 0)
            depth += f" 挂单10s变化{changes}"
            longer = _series((side.get("top5_change_60s_pct") for side in sides), 0)
            if longer != "缺":
                depth += f" 60s变化{longer}"
            depth += " 点差" + _fmt(book.get("spread_bps"), 2, unit="bp")
        mid = hl.get("mid_changes_pct", {})
        moves = _series((mid.get("change_10s_pct"), mid.get("change_1m_pct")), 3)
        # Impulse can use the very first book as its base during warmup. A depth
        # reference proves coverage, but its absence doesn't prove a shorter span.
        coverage = (
            "（窗口或未满）" if any(side.get("top5_change_60s_pct") is None for side in sides) else ""
        )
        lines.append(f"{depth} 中价10/60s={moves}{coverage}")
    return lines


def _prints(window):
    count = window.get("prints")
    volume = _number(window.get("quote_volume"))
    return type(count) is int and count > 0 and volume is not None and volume > 0


def _buy_pct(window):
    # Flow measures the split in traded BTC. The dollar figure gives total turnover.
    buy = _number(window.get("buy_pct"))
    return buy if buy is not None and 0 <= buy <= 100 else None


def _flow_available(venue):
    # Older projections cannot establish coverage after the last price expires.
    status = venue.get("health", {}).get("trade", {}).get("status")
    return _age(venue, "trade") is not None and (
        status == "ok" or (status == "stale" and (venue.get("flow") or {}).get("stream_active") is True)
    )


def _pressure(window, label):
    if window.get("full_history") is not True:
        return label + "流量未满"
    if not _prints(window):
        return label + "成交缺"
    result = f"{label}成交{_usd(window['quote_volume'])} USD"
    buy = _buy_pct(window)
    if buy is not None:
        result += f" 主买/卖{_fmt(buy, 1)}/{_fmt(100 - buy, 1)}%"
    return result


def flow_evidence(snapshot, *, recheck=True):
    """Do not present a partial trade window as a completed buy/sell split."""
    prefix = "触价核对 " if recheck else "短线成交 "
    hl = snapshot.get("venues", {}).get("hl", {})
    if not _flow_available(hl):
        return prefix + "主动成交未知（逐笔不可用）" if recheck else None
    windows = (hl.get("flow") or {}).get("seconds", {})
    parts = []
    observed = False
    for key, label in (("900", "15m"), ("300", "5m")):
        window = windows.get(key) or {}
        if window.get("full_history") is True and _prints(window) and _buy_pct(window) is not None:
            parts.append(_pressure(window, label))
            observed = True
        else:
            parts.append(label + "主动成交未知")
    return prefix + " ".join(parts) if observed or recheck else None


def _flow(hl, compact):
    flow = hl.get("flow") or {}
    windows = flow.get("seconds", {})
    minute = windows.get("60", {})
    if _status(hl, "trade") or _age(hl, "trade") is None or not _prints(minute):
        return "成交缺"
    span = "60s" if minute.get("full_history") is True else "60s未满"
    result = f"{span}成交{_usd(minute.get('quote_volume'))} USD 主买"
    result += _fmt(_buy_pct(minute), 1, unit="%")
    if not compact:
        result += " 净主动买" + _fmt(minute.get("cvd_btc"), 2, signed=True, unit=" BTC")
        result += " " + _pressure(windows.get("300", {}), "5m")
        result += " " + _pressure(windows.get("10", {}), "10s")
        if minute.get("full_history") is not True:
            result += f" 60s已见{minute['prints']}笔"
        else:
            multiple = _number(flow.get("volume_1m_vs_prev_14m"))
            if (
                windows.get("900", {}).get("full_history") is True
                and multiple is not None
                and multiple > 0
            ):
                result += f" 60s成交额为前14分钟均值{_fmt(multiple, 2)}倍"
    return result


def _costs(hl, now, compact, *, hourly=False):
    ctx = hl.get("context", {})
    oi = _status(hl, "oi") or _fmt(ctx.get("oi"), 0, unit=" BTC")
    if not _status(hl, "oi"):
        periods = ("1h",) if hourly else ("5m",) if compact else ("5m", "1h")
        moves = _series(ctx.get(f"oi_change_{p}_pct") for p in periods)
        oi += f" {'/'.join(periods)}变化{moves}"
        span = ctx.get("oi_span_ms")
        observed = _number(ctx.get("oi_observed_pct"))
        if (hourly and ctx.get("oi_change_1h_pct") is None and type(span) is int
                and 300_000 <= span < 3_600_000 and observed is not None):
            oi += f" 已观测{span // 60_000}分{span // 1000 % 60}秒变化{_fmt(observed, 2, signed=True, unit='%')}"
    funding = _status(hl, "funding") or _rate(ctx.get("funding"))
    last = hl.get("settlement") or {}
    at = last.get("settlement_ms")
    settled = _status(hl, "settlement")
    if not settled:
        if type(now) is int and type(at) is int and 0 <= at <= now:
            settled = f"{(now - at) // 1000}s前费率" + _rate(last.get("rate"))
        else:
            settled = "未知"
    return f"OI {oi} 预估资金费率{funding} 公开结算{settled}"


def _trends(hl, compact, *, hourly_at=None):
    candles = hl.get("candles", {})
    windows = candles.get("windows", {})
    periods = ("5m", "1h") if compact else ("5m", "15m", "1h", "4h", "12h")
    if hourly_at is not None:
        periods = ("1h", "4h", "8h", "12h")
    moves = []
    atr_values = []
    for p in periods:
        bar = windows.get(p, {}).get("closed") or {}
        if hourly_at is not None:
            bar = _latest_bar(windows, p, hourly_at)
        change = bar.get("change_pct") if bar.get("coverage") == "complete" else None
        moves.append(change)
        atr_values.append(windows.get(p, {}).get("atr14_pct") if bar or hourly_at is None else None)
    line = f"收盘{'/'.join(periods)}={_series(moves)}"
    if not compact:
        labels = periods if hourly_at is not None else periods[-3:]
        atr = _series(atr_values[-len(labels):], signed=False)
        paths = hl.get("rolling_paths", {})
        rolling = _series(paths.get(p, {}).get("change_pct") for p in ("1h", "4h"))
        line += f" ATR14占比{'/'.join(labels)}={atr} 滚动1h/4h={rolling}"
        if hourly_at is not None:
            # Candles.trends uses five-minute samples and omits an entire
            # rolling path if any of its closed constituents are missing.
            ratios = []
            for name in ("1h", "4h"):
                path = paths.get(name, {})
                ratio = _number(path.get("efficiency"))
                valid = (
                    _number(path.get("change_pct")) is not None
                    and ratio is not None and 0 <= ratio <= 1
                )
                ratios.append(ratio * 100 if valid else None)
            if any(r is not None for r in ratios):
                line += " 同窗5m采样净位移占路程(不动记0)=" + _series(ratios, 1, signed=False)
    if _status(hl, "history") in ("断流", "过期"):
        line += " 历史源" + _status(hl, "history")
    if candles.get("history_conflicts"):
        line += " 历史有冲突"
    return line


def _latest_bar(windows, name, now):
    """Only the immediately preceding UTC interval can supply the closed bar."""
    bar = windows.get(name, {}).get("closed") or {}
    width = WINDOW_MS[name]
    if bar.get("coverage") == "complete" and bar.get("open_ms") == (now // width - 1) * width:
        return bar
    return {}


def _noise(hl, now, *, strategy=False):
    windows = hl.get("candles", {}).get("windows", {})
    periods = ("5m", "15m", "1h") if strategy else ("1m", "5m", "15m", "1h")
    if type(now) is not int or "atr14" not in windows.get(periods[0], {}):
        return []
    values = []
    for period in periods:
        value = None
        if _latest_bar(windows, period, now):
            value = _number(windows[period].get("atr14"))
        values.append(_fmt(value if value is not None and value >= 0 else None, 2))
    return ["已收ATR14美元 " + "/".join(periods) + "=" + "/".join(values)]


def _holding_ranges(hl, now):
    """Use the same as-of cutoff for stop sizing and for later review."""
    windows = hl.get("candles", {}).get("windows", {})
    if not _latest_bar(windows, "1h", now):
        return []
    scale = windows["1h"].get("holding_ranges") or {}
    n, values = scale.get("n"), scale.get("median_usd")
    if type(n) is not int or not HOLDING_MIN_N <= n <= REFERENCE_N or not isinstance(values, dict):
        return ["持有波幅USD 连续样本不足"] if scale else []
    labels = [f"{h}h" for h in HOLDING_HOURS]
    ranges = [_number(values.get(key)) for key in labels]
    if any(v is None or v < 0 for v in ranges):
        return []
    typical = "/".join(_fmt(v, 2) for v in ranges)
    atr = "/".join(_fmt(windows[name].get("atr14"), 2)
                   if _latest_bar(windows, name, now) else "缺" for name in ("1h", "4h"))
    return [f"持有波幅USD {'/'.join(labels)}高低差中位数={typical}({n}个已收滚动窗口) ATR14 1h/4h={atr}"]


def _volumes(pair, now):
    if not isinstance(pair, dict) or pair.get("end_ms") != now // MINUTE * MINUTE:
        return "滚动15m量缺"
    recent, prior = (_number(pair.get(key)) for key in ("recent_btc", "previous_btc"))
    if recent is not None and recent < 0:
        recent = None
    if prior is not None and prior < 0:
        prior = None
    if recent is None and prior is None:
        return "滚动15m量缺"
    ratio = recent / prior if recent is not None and prior else None
    return f"截至整分近/前15m量{_fmt(recent, 3)}/{_fmt(prior, 3)}BTC 倍数{_fmt(ratio, 3)}"


def _mark_position(hl, low, high):
    mark = _number(hl.get("context", {}).get("mark"))
    if (
        not _status(hl, "mark")
        and _age(hl, "mark") is not None
        and mark is not None
        and mark > 0
        and low is not None
        and high is not None
        and 0 < low < high
    ):
        # Keep values outside [0,100] to show breaks beyond the closed range.
        return (mark - low) * 100 / (high - low)


def _structure(hl, now, *, focus=None):
    windows = hl.get("candles", {}).get("windows", {})
    pair = windows.get("15m", {}).get("rolling_volume")
    # Keep the rendering of historical, already frozen projections unchanged.
    if pair is None or type(now) is not int:
        return []
    short = ["已收量价"]
    for name in (() if focus == "entry" else ("5m", "15m")):
        bar = _latest_bar(windows, name, now)
        if not bar:
            short.append(name + "缺")
            continue
        short.append(
            f"{name}低/高{_fmt(bar.get('low'))}/{_fmt(bar.get('high'))}"
            f" 振幅{_fmt(bar.get('range_pct'), 3, unit='%')} 量{_fmt(bar.get('volume'), 3)}BTC"
        )
    short.append(_volumes(pair, now))

    hour = _latest_bar(windows, "1h", now)
    background = ["已收背景", "1h振幅" + _fmt(hour.get("range_pct"), 3, unit="%")]
    if hour:
        history = windows["1h"].get("range_pct_history") or {}
        n, rank = history.get("n"), _number(history.get("percentile"))
        if type(n) is int and n >= 0:
            if n < 3 or rank is None or not 0 <= rank <= 100:
                rank = None
            background.append(f"分位{_fmt(rank, 1, unit='%')}(前{n}根)")

    for name in (("1h", "4h", "8h", "12h") if focus else ("4h", "12h")):
        bar = _latest_bar(windows, name, now)
        if bar:
            low, high = _number(bar.get("low")), _number(bar.get("high"))
            background.append(f"{name}低/高{_fmt(low)}/{_fmt(high)}")
            if focus and name == "4h":
                position = _mark_position(hl, low, high)
                background.append(f"标记位置(低0高100){_fmt(position, 1, unit='%')}")
    day = _latest_bar(windows, "24h", now)
    if not day:
        background.append("UTC昨日日线缺")
    else:
        low, high = _number(day.get("low")), _number(day.get("high"))
        position = _mark_position(hl, low, high)
        background.append(
            f"UTC昨收{_fmt(day.get('close'))} 涨跌{_fmt(day.get('change_pct'), 2, signed=True, unit='%')}"
            f" 低/高{_fmt(low)}/{_fmt(high)} 标记位置(低0高100){_fmt(position, 1, unit='%')}"
        )
        if focus and windows["24h"].get("atr14_pct") is not None:
            background.append("日ATR14占比" + _fmt(windows["24h"]["atr14_pct"], 2, unit="%"))
    return [" ".join(short), " ".join(background)]


def _comparison(hl, bn, comparison):
    status = _status(bn, "book")
    if status:
        return "Binance盘口" + status
    delta = comparison.get("exchange_time_delta_ms")
    spread = _number(comparison.get("hl_over_binance_bps"))
    if (
        comparison.get("aligned") is not True
        or _status(hl, "book")
        or _age(hl, "book") is None
        or _age(bn, "book") is None
        or not hl.get("book")
        or not bn.get("book")
        or type(delta) is not int
        or spread is None
    ):
        return "Binance未对齐"
    return f"HL对Binance名义中价差{_fmt(spread, 2, signed=True)}bp 时间差{delta:+d}ms"


def _reference(hl, bn, comparison):
    # Only the cross-venue spread needs aligned books. The public aggregate
    # trades, book and open interest each have independent freshness clocks.
    parts = []
    book = bn.get("book")
    if book and not _status(bn, "book") and _age(bn, "book") is not None:
        mid = bn.get("mid_changes_pct", {})
        moves = _series((mid.get("change_10s_pct"), mid.get("change_1m_pct")), 3)
        sides = (book.get("bids", {}), book.get("asks", {}))
        warming = any(side.get("top5_change_60s_pct") is None for side in sides)
        parts.append(f"中价10/60s={moves}" + ("（窗口或未满）" if warming else ""))
        changes = _series((side.get("top5_change_10s_pct") for side in sides), 0)
        if changes != "缺":
            parts.append("前5档买卖额10s=" + changes)

    flow = bn.get("flow") or {}
    windows = flow.get("seconds", {})
    minute = windows.get("60", {})
    trade_status = _status(bn, "trade")
    if not trade_status and _age(bn, "trade") is not None:
        if minute.get("full_history") is True:
            buy = _number(minute.get("buy_pct"))
            if buy is not None and 0 <= buy <= 100:
                buy = round(buy, 1)
                parts.append(f"60s主买/卖{_fmt(buy)}/{_fmt(100 - buy)}%")
            multiple = _number(flow.get("volume_1m_vs_prev_14m"))
            if (
                windows.get("900", {}).get("full_history") is True
                and multiple is not None
                and multiple >= 0
            ):
                parts.append(f"60s成交额为前14分钟均值{_fmt(multiple, 2)}倍")
        else:
            parts.append("60s成交未满")
    elif trade_status in ("断流", "过期"):
        parts.append("逐笔" + trade_status)

    if not _status(bn, "oi") and _age(bn, "oi") is not None:
        move = _number(bn.get("context", {}).get("oi_change_5m_pct"))
        if move is not None:
            parts.append("OI5m=" + _fmt(move, 2, signed=True, unit="%"))
    comparison_line = _comparison(hl, bn, comparison)
    if comparison_line.startswith("Binance"):
        return " ".join([comparison_line, *parts])
    return " ".join(["Binance", *parts, comparison_line]) if parts else comparison_line


def _close_path(hl, now, periods, label):
    """A single green bar cannot distinguish a rebound from a sustained move."""
    windows = hl.get("candles", {}).get("windows", {})
    paths = []
    for name in periods:
        bar = _latest_bar(windows, name, now)
        if not bar:
            continue
        closes = windows[name].get("recent_closes")
        if isinstance(closes, list) and len(closes) >= 2:
            prices = [_number(px) for px in closes[-4:]]
            if all(px is not None and px > 0 for px in prices) and prices[-1] == _number(bar.get("close")):
                paths.append(name + "=" + "→".join(_fmt(px) for px in prices))
    return [label + " 已收由旧到新 " + " ".join(paths)] if paths else []


def _focused_market(snapshot, hl, bn, focus, flow_check):
    now = snapshot["as_of_ms"]
    quotes = _quotes(hl, snapshot.get("execution", {}), False, current_only=True)
    structure = _structure(hl, now, focus=focus)
    flows = (hl.get("flow") or {}).get("seconds", {})
    fresh = _flow_available(hl)
    hour = flows.get("3600", {})
    lines = [
        quotes[0],
        _trends(hl, False, hourly_at=now),
        *structure[1:],
        *_close_path(hl, now, ("1h", "4h", "8h", "12h"), "小时路径"),
        *_holding_ranges(hl, now),
        _costs(hl, now, False, hourly=True),
    ]
    if fresh and hour.get("full_history") is True and _prints(hour):
        lines.append("滚动" + _pressure(hour, "1h"))
    # Hourly structure first. Short execution evidence is never a wake signal.
    lines += [
        "执行与风控",
        *quotes[1:],
        *_noise(hl, now, strategy=True),
        *structure[:1],
    ]
    if focus == "entry":
        lines.extend(_close_path(hl, now, ("15m", "5m"), "短线结构"))
        evidence = flow_evidence(snapshot, recheck=flow_check)
        if evidence:
            lines.append(evidence)
    elif focus == "manage":
        lines.append(" ".join(
            _pressure(flows.get(k, {}), label) for k, label in (("900", "15m"), ("300", "5m"))
        ) if fresh else "成交缺")
    comparison = snapshot.get("comparison", {})
    lines.append(_comparison(hl, bn, comparison))
    return lines


def market_lines(snapshot: dict, *, compact=False, focus=None, flow_check=False) -> list[str]:
    """The source supplies freshness and alignment under its own replay policy."""
    if snapshot.get("source") == "cached_observation":
        return ["行情仅有旧缓存 HL不可执行 Binance未知"]
    venues = snapshot.get("venues", {})
    hl, bn = venues.get("hl", {}), venues.get("binance", {})
    with localcontext(CONTEXT):
        if focus is not None:
            return _focused_market(snapshot, hl, bn, focus, flow_check)
        return [
            *_quotes(hl, snapshot.get("execution", {}), compact),
            _flow(hl, compact),
            _costs(hl, snapshot.get("as_of_ms"), compact),
            _trends(hl, compact),
            *_noise(hl, snapshot.get("as_of_ms")),
            *(_structure(hl, snapshot.get("as_of_ms")) if not compact else []),
            _reference(hl, bn, snapshot.get("comparison", {})),
        ]
