"""Read-only facts for offline proposals. No order or signal generation."""

from decimal import localcontext
from statistics import median

from fly.market.candles import Candles, HOUR, MINUTE, REFERENCE_N, WINDOW_MS
from fly.market.model import SCHEMA
from fly.precision import CONTEXT, positive

from .market import _latest_bar


STRUCTURE_TFS = ("5m", "15m", "1h", "4h", "8h", "12h")
_HORIZONS = (5, 10, 15, 20, 30, 60, 120, 180, 240, 480, 720)
_PRICES = ("high", "low", "close")
_METRICS = ("range", "long_adverse", "short_adverse")


def _closed(windows, tf, now):
    if not isinstance(windows.get(tf), dict) or not isinstance(windows[tf].get("closed"), dict):
        return None
    bar = _latest_bar(windows, tf, now)
    start = bar.get("open_ms")
    if type(start) is not int or start < 0:
        return None
    try:
        o, h, l, c = (positive(bar[key]) for key in ("open", *_PRICES))
    except (KeyError, ValueError):
        return None
    return (o, h, l, c) if l <= min(o, c) <= max(o, c) <= h else None


def _history(events, now, cursor):
    """Accept a subsequence of received market events, never a timeless bar cache."""
    candles = Candles()
    last_seq, last_recv = 0, 0
    for event in events:
        if event.get("venue") != "hl" or event.get("kind") != "seed":
            continue
        seq, recv = event.get("seq"), event.get("recv_ms")
        if type(seq) is not int or type(recv) is not int or type(cursor) is not int:
            raise ValueError("MISSING_HISTORY_CURSOR")
        if seq > cursor or recv > now:
            continue
        if seq <= last_seq or recv < last_recv:
            raise ValueError("HISTORY_OUT_OF_ORDER")
        candles.seed(event["payload"], recv)
        last_seq, last_recv = seq, recv

    return _rows(candles, now)


def _rows(candles, now):
    def rows(interval, lookback):
        return {
            start: (positive(o), positive(h), positive(l))
            for start, o, h, l, _, _ in candles.closed_rows(interval, max(0, now - lookback), now)
        }

    # Allow one additional period for the unaligned interval at the right edge.
    return {
        MINUTE: rows("1m", (REFERENCE_N + 1) * 30 * MINUTE),
        HOUR: rows("1h", (REFERENCE_N + 1) * 12 * HOUR),
    }


def _summary(history, width, now, closed):
    """Each bucket is complete. Missing hours or minutes invalidate the whole bucket."""
    step = HOUR if width >= HOUR else MINUTE
    rows = history[step]
    end = now // width * width
    expected = min(REFERENCE_N, end // width)
    samples = []
    for i in range(expected):
        start = end - (i + 1) * width
        if i == 0 and closed:
            # The frozen reducer also observed live trades. Do not count the
            # same interval from the historical seed batch a second time.
            o, h, l, _ = closed
        else:
            try:
                parts = [rows[t] for t in range(start, start + width, step)]
            except KeyError:
                continue
            o = parts[0][0]
            h = max(row[1] for row in parts)
            l = min(row[2] for row in parts)
        samples.append((h - l, o - l, h - o))
    values = {
        key: format(median(column), "f")
        for key, column in zip(_METRICS, zip(*samples))
    }
    return dict(end_ms=end, n=len(samples), missing=expected - len(samples),
                median_usd=values or None)


def evidence(market, *, bars=(), live=None):
    """Project full market.1. Optional bars are sequenced HL seed events in receipt order.

    The snapshot identifies a closed UTC interval but not its first receipt.
    confirmed_ms is the visibility bound of this snapshot, never a backdated
    assumption that a delayed candle was known at the close.
    """
    now = market.get("as_of_ms")
    if market.get("schema") != SCHEMA or type(now) is not int or not 0 <= now < 2**63:
        raise ValueError("INVALID_EVIDENCE_SNAPSHOT")
    if market.get("source") == "cached_observation":
        raise ValueError("CACHED_MARKET")
    windows = (market["venues"]["hl"].get("candles") or {}).get("windows") or {}
    with localcontext(CONTEXT):
        if live is None:
            history = _history(bars, now, market.get("through_cursor"))
        else:
            if bars or live.seq != market.get("through_cursor"):
                raise ValueError("HISTORY_CURSOR_CHANGED")
            history = _rows(live.venues["hl"].candles, now)
        anchors, holding = {}, {}
        for minutes in _HORIZONS:
            tf = f"{minutes}m" if minutes < 60 else f"{minutes // 60}h"
            closed = _closed(windows, tf, now) if tf in STRUCTURE_TFS else None
            holding[tf] = _summary(history, minutes * MINUTE, now, closed)
            if closed:
                start = windows[tf]["closed"]["open_ms"]
                for key, px in zip(_PRICES, closed[1:]):
                    anchors[f"{tf}.{key}"] = dict(
                        source="hl", tf=tf, px=format(px, "f"), open_ms=start,
                        closed_ms=start + WINDOW_MS[tf], confirmed_ms=now,
                    )
    return dict(anchors=anchors, holding=holding)


def compact(facts):
    """Send named reference groups and coverage without the raw candles."""
    prices, samples = [], []
    anchors = facts["anchors"]
    for tf in STRUCTURE_TFS:
        if f"{tf}.close" in anchors:
            values = "/".join(anchors[f"{tf}.{key}"]["px"] for key in _PRICES)
            prices.append(f"{tf}={values}")
    for tf, window in facts["holding"].items():
        if window["n"]:
            n = window["n"]
            values = "/".join(window["median_usd"][k] for k in _METRICS)
            samples.append(f"{tf}[{n}/{n + window['missing']}]={values}")
    return (
        "HL 最近已收锚点 周期.high/low/close（如1h.low） " + (" ".join(prices) or "缺")
        + "\nHL 各周期最近已收UTC窗口[有效/应有] 高低差/开到低/高到开中位USD "
        + (" ".join(samples) or "缺")
        + "。同周期不重叠，跨周期可重叠，未列为缺测，小样本仅供观察。"
    )
