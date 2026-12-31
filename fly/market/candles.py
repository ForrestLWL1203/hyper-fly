"""Per-venue UTC bars computed strictly from observations already received.

Adapted from Hyper-Echo hyper/market/price_path.py (bounded multi-resolution
cache and coverage) and volatility.py (closed-only high/low amplitude). No
wallet sizing logic or synthetic forward fills. Every interval is [start,end).
"""

from dataclasses import dataclass, replace
from decimal import Decimal
from statistics import median

from fly.precision import ZERO, decimal, positive

MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
SEED_MS = {"1m": MINUTE, "1h": HOUR}
WINDOW_MS = {
    "1m": MINUTE,
    "5m": 5 * MINUTE,
    "15m": 15 * MINUTE,
    "1h": HOUR,
    "4h": 4 * HOUR,
    "8h": 8 * HOUR,
    "12h": 12 * HOUR,
    "24h": DAY,
    "7d": 7 * DAY,
}
RETENTION = {MINUTE: 2 * DAY, HOUR: 35 * DAY}
ATR_N = 14
EMA_N = 20
REFERENCE_N = 30
HOLDING_HOURS = (1, 2, 3, 4)
HOLDING_MIN_N = 14


def _boundary(ms, width):
    # 1970-01-01 was Thursday. Weekly candles start Monday.
    offset = 3 * DAY if width == 7 * DAY else 0
    return (ms + offset) // width * width - offset


def _ms(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError("INVALID_CANDLE_MS")
    return value


def _string(value):
    if value is None:
        return None
    s = format(value, ".8f")
    s = s.rstrip("0").rstrip(".")
    return "0" if s == "-0" else s


@dataclass(frozen=True, slots=True)
class _Bar:
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    turnover: Decimal | None
    complete: bool
    seeded: bool = False

    @property
    def amplitude(self):
        return (self.high - self.low) * 100 / self.low

    def as_dict(self, start):
        return dict(
            open_ms=start,
            open=format(self.open, "f"),
            high=format(self.high, "f"),
            low=format(self.low, "f"),
            close=format(self.close, "f"),
            volume=format(self.volume, "f"),
            change_pct=_string((self.close - self.open) * 100 / self.open),
            range_pct=_string(self.amplitude),
            vwap=_string(
                self.turnover / self.volume if self.turnover is not None and self.volume else None
            ),
            coverage="complete" if self.complete else "partial",
        )


def _parse(payload, recv_ms):
    _ms(recv_ms)
    if not isinstance(payload, dict) or set(payload) != {"interval", "rows"}:
        raise ValueError("INVALID_SEED_FIELDS")
    interval = payload["interval"]
    if not isinstance(interval, str) or interval not in SEED_MS:
        raise ValueError("INVALID_SEED_INTERVAL")
    step = SEED_MS[interval]
    rows = payload["rows"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 5000:
        raise ValueError("INVALID_SEED_SIZE")
    bars = {}
    previous = -1
    for row in rows:
        if not isinstance(row, list) or len(row) != 6 or not all(isinstance(v, str) for v in row[1:]):
            raise ValueError("INVALID_SEED_ROW")
        timestamp = _ms(row[0])
        if timestamp <= previous or timestamp % step:
            raise ValueError("INVALID_SEED_ORDER")
        if timestamp + step > recv_ms:
            raise ValueError("UNFINISHED_SEED")
        open, high, low, close = (positive(v) for v in row[1:5])
        volume = decimal(row[5])
        if not (low <= min(open, close) <= max(open, close) <= high and volume >= 0):
            raise ValueError("INVALID_SEED_OHLCV")
        # Base volume alone cannot recover traded notional or a genuine VWAP.
        bars[timestamp] = _Bar(open, high, low, close, volume, None, True, True)
        previous = timestamp
    return step, bars


def validate_seed(payload, recv_ms):
    _parse(payload, recv_ms)


def _merge(rows, expected):
    if not rows:
        return None
    turnover = (
        sum((b.turnover for b in rows), ZERO) if all(b.turnover is not None for b in rows) else None
    )
    return _Bar(
        rows[0].open,
        max(b.high for b in rows),
        min(b.low for b in rows),
        rows[-1].close,
        sum((b.volume for b in rows), ZERO),
        turnover,
        len(rows) == expected and all(b.complete for b in rows),
    )


def _summary(current, history):
    # Reference statistics never include the candle being ranked.
    history = history[-REFERENCE_N:]
    if current is None or len(history) < 3:
        return {"n": len(history), "mean": None, "percentile": None}
    rank = sum(2 if v < current else 1 if v == current else 0 for v in history)
    return {
        "n": len(history),
        "mean": _string(sum(history) / len(history)),
        "percentile": _string(Decimal(rank) * 50 / len(history)),
    }


def _volatility(bars):
    ranges = [b.amplitude for b in bars]
    tr = [max(b.high, prev.close) - min(b.low, prev.close) for prev, b in zip(bars, bars[1:])]
    atr = [sum(tr[i - ATR_N : i]) / ATR_N for i in range(ATR_N, len(tr) + 1)]
    atr_pct = [v * 100 / b.close for v, b in zip(atr, bars[ATR_N:])]
    return {
        "range_pct_history": _summary(ranges[-1] if ranges else None, ranges[:-1]),
        "atr14": _string(atr[-1] if atr else None),
        "atr14_pct": _string(atr_pct[-1] if atr_pct else None),
        "atr14_pct_history": _summary(atr_pct[-1] if atr_pct else None, atr_pct[:-1]),
    }


def _holding_ranges(hours):
    """Median high minus low for overlapping, fully closed hourly windows.

    All durations use the same end times. _tail stops at the first missing
    hour, so no estimate can span a gap. These are two-sided ranges, not
    expected adverse excursions from an entry price.
    """
    n = min(REFERENCE_N, max(0, len(hours) - max(HOLDING_HOURS) + 1))
    values = {}
    for duration in HOLDING_HOURS:
        value = None
        if n >= HOLDING_MIN_N:
            windows = (
                hours[end - duration : end] for end in range(len(hours) - n + 1, len(hours) + 1)
            )
            value = median(max(b.high for b in w) - min(b.low for b in w) for w in windows)
        values[f"{duration}h"] = _string(value)
    return {"n": n, "median_usd": values}


def _ema20(bars):
    if len(bars) < EMA_N:
        return None
    value = sum(b.close for b in bars[:EMA_N]) / EMA_N
    for b in bars[EMA_N:]:
        value += (b.close - value) * 2 / (EMA_N + 1)
    return _string(value)


def _streak(bars):
    count = 0
    for b in reversed(bars):
        if b.open == b.close or (count > 0 and b.close < b.open) or (count < 0 and b.close > b.open):
            break
        count += 1 if b.close > b.open else -1
    return count


class Candles:
    """Use one instance per venue. The owner deduplicates trades in receive order.

    Snapshot is a projection at the current replay cursor. To query an older
    cursor the owner must replay only its visible events into a fresh instance.
    """

    def __init__(self):
        self._minutes = {}
        self._hours = {}
        self._dirty_hours = set()
        self._last_trade = None
        self._first_after_gap = True
        self._closed_at = None
        self._past = {}
        self._prefix = {}
        self._pruned_at = None
        self._conflicts = 0
        self._last_conflict = None

    def _prune(self, now_ms):
        hour = _boundary(now_ms, HOUR)
        if hour == self._pruned_at:
            return
        # A stream can run for days between snapshot queries. Preserve the
        # roll-up before its minute constituents age out of the cache.
        self._roll_hours(hour)
        for data, step in ((self._minutes, MINUTE), (self._hours, HOUR)):
            cutoff = hour - RETENTION[step]
            for t in [t for t in data if t < cutoff]:
                del data[t]
        self._pruned_at = hour

    def seed(self, payload, recv_ms):
        step, bars = _parse(payload, recv_ms)
        if step == HOUR:
            # Compare with any prior live roll-up even if nobody read a
            # snapshot between the last live minute and this REST receipt.
            self._roll_hours(recv_ms)
        data = self._minutes if step == MINUTE else self._hours
        for start, bar in bars.items():
            old = data.get(start)
            if old is not None and old.complete:
                diff = [
                    k
                    for k in ("open", "high", "low", "close", "volume")
                    if getattr(old, k) != getattr(bar, k)
                ]
                if not diff:
                    # Same observed OHLCV. Preserve exact live trade turnover
                    # while freezing this minute against late live packets.
                    data[start] = replace(old, seeded=True)
                    continue
                self._conflicts += 1
                self._last_conflict = {
                    "recv_ms": recv_ms,
                    "interval": payload["interval"],
                    "open_ms": start,
                    "fields": diff,
                    "resolution": "kept_first_seed" if old.seeded else "used_first_seed",
                }
                if old.seeded:
                    continue
            data[start] = bar
        if step == MINUTE:
            self._dirty_hours.update(_boundary(t, HOUR) for t in bars)
        self._closed_at = None
        self._pruned_at = None
        self._prune(recv_ms)

    def trade(self, exchange_ms, px, qty):
        _ms(exchange_ms)
        px, qty = positive(px), positive(qty)
        start = _boundary(exchange_ms, MINUTE)
        hour = _boundary(start, HOUR)
        bar = self._minutes.get(start)
        # Never add a late live packet to REST coverage of the same bucket.
        if bar and bar.seeded:
            return
        if self._last_trade is not None and exchange_ms < self._last_trade:
            raise ValueError("LATE_CANDLE_TRADE")
        self._prune(exchange_ms)
        if bar:
            next_bar = _Bar(
                bar.open,
                max(bar.high, px),
                min(bar.low, px),
                px,
                bar.volume + qty,
                bar.turnover + px * qty,
                bar.complete and not self._first_after_gap,
            )
        else:
            next_bar = _Bar(
                px, px, px, px, qty, px * qty, not self._first_after_gap or exchange_ms == start
            )
        self._minutes[start] = next_bar
        self._last_trade = exchange_ms
        self._first_after_gap = False
        self._dirty_hours.add(hour)
        if self._closed_at is not None and start < self._closed_at:
            self._closed_at = None

    def gap(self, now_ms):
        start = _boundary(_ms(now_ms), MINUTE)
        bar = self._minutes.get(start)
        if bar and not bar.seeded:
            self._minutes[start] = replace(bar, complete=False)
            self._dirty_hours.add(_boundary(start, HOUR))
        self._first_after_gap = True
        self._closed_at = None

    def _roll_hours(self, cut):
        for start in tuple(self._dirty_hours):
            if start + HOUR > cut:
                continue
            self._dirty_hours.remove(start)
            if start in self._hours and self._hours[start].seeded:
                continue
            rows = [self._minutes[t] for t in range(start, start + HOUR, MINUTE) if t in self._minutes]
            if rows:
                self._hours[start] = _merge(rows, 60)

    def closed_rows(self, interval, start_ms, now_ms):
        """Yield complete OHLCV with no mutations, including unrolled full hours."""
        step = SEED_MS[interval]
        first = ((_ms(start_ms) + step - 1) // step) * step
        end = _boundary(_ms(now_ms), step)
        data = self._minutes if step == MINUTE else self._hours
        dirty = self._dirty_hours if step == HOUR else set()
        starts = range(first, end, step)
        if len(starts) > len(data) + len(dirty) + 2:
            # A long retention window can far exceed the live memory cache.
            starts = sorted(t for t in data.keys() | dirty if first <= t < end)
        for start in starts:
            bar = data.get(start)
            if start in dirty and not (bar and bar.seeded):
                parts = [
                    self._minutes[t] for t in range(start, start + HOUR, MINUTE) if t in self._minutes
                ]
                bar = _merge(parts, 60)
            if bar and bar.complete:
                yield (
                    start,
                    *(format(v, "f") for v in (bar.open, bar.high, bar.low, bar.close, bar.volume)),
                )

    def _tail(self, width, end):
        step = MINUTE if width < HOUR else HOUR
        data = self._minutes if step == MINUTE else self._hours
        bars = []
        for _ in range(ATR_N + REFERENCE_N + 1):
            start = end - width
            rows = [data[t] for t in range(start, end, step) if t in data]
            bar = _merge(rows, width // step)
            if not bar or not bar.complete:
                break
            bars.append(bar)
            end = start
        return bars[::-1]

    def _quarter_volume(self, end):
        """BTC over 15 contiguous closed minutes, independent of UTC bar boundaries."""
        volume = ZERO
        for start in range(end - WINDOW_MS["15m"], end, MINUTE):
            bar = self._minutes.get(start)
            if bar is None or not bar.complete:
                return None
            volume += bar.volume
        return format(volume, "f")

    def _refresh(self, cut):
        self._roll_hours(cut)
        # Retention is driven by observed inputs. Never expire bars merely
        # because a reader asked to inspect a much later virtual time.
        self._past = {}
        self._prefix = {}
        for name, width in WINDOW_MS.items():
            start = _boundary(cut, width)
            bars = self._tail(width, start)
            complete = bars[-1].as_dict(start - width) if bars else None
            fields = {
                "closed": complete,
                "samples": len(bars),
                "streak": _streak(bars),
                "ema20": _ema20(bars),
                "recent_closes": [format(b.close, "f") for b in bars[-6:]],
            }
            if HOUR <= width <= DAY:
                fields.update(_volatility(bars))
            elif name in {"1m", "5m", "15m"}:
                # These values use contiguous closed bars, refreshed once per
                # minute, not another subscription or a per-tick history.
                fields["atr14"] = _volatility(bars)["atr14"]
            if name == "1h":
                fields["holding_ranges"] = _holding_ranges(bars)
            if name == "15m":
                # Use the same minute cut as the rolling paths. Neither the
                # currently forming minute nor a pre-gap substitute is valid.
                fields["rolling_volume"] = {
                    "end_ms": cut,
                    "recent_btc": self._quarter_volume(cut),
                    "previous_btc": self._quarter_volume(cut - width),
                }
            self._past[name] = fields
            # Forming windows use disjoint closed hours and minutes. Keep
            # their aggregate cached until another minute becomes visible.
            hour = max(start, _boundary(cut, HOUR))
            rows = [self._hours[t] for t in range(start, hour, HOUR) if t in self._hours]
            rows.extend(self._minutes[t] for t in range(hour, cut, MINUTE) if t in self._minutes)
            expected = (hour - start) // HOUR + (cut - hour) // MINUTE
            self._prefix[name] = _merge(rows, expected)
        self._closed_at = cut

    def snapshot(self, now_ms):
        cut = _boundary(_ms(now_ms), MINUTE)
        if self._closed_at != cut:
            self._refresh(cut)
        live = self._minutes.get(cut)
        windows = {}
        for name, width in WINDOW_MS.items():
            start = _boundary(cut, width)
            prefix = self._prefix[name]
            rows = [b for b in (prefix, live) if b]
            forming = _merge(rows, 1 + int(cut != start))
            windows[name] = {**self._past[name], "forming": forming.as_dict(start) if forming else None}
        return {
            "windows": windows,
            "history_conflicts": self._conflicts,
            "last_conflict": self._last_conflict,
        }

    def trends(self, now_ms):
        """Return path efficiency over contiguous, fully closed minute bars.

        Sample every five minutes from each rolling window's start, not from a
        calendar-aligned hour. Missing minutes must never imply flat prices.
        """
        cut = _boundary(_ms(now_ms), MINUTE)
        out = {}
        for name, minutes in (("1h", 60), ("4h", 240)):
            start = cut - minutes * MINUTE
            rows = [self._minutes.get(t) for t in range(start, cut, MINUTE)]
            if not all(bar and bar.complete for bar in rows):
                continue
            points = [rows[0].open, *(bar.close for bar in rows[4::5])]
            net = points[-1] - points[0]
            travel = sum(abs(a - b) for a, b in zip(points, points[1:]))
            out[name] = {
                "change_pct": _string(net * 100 / points[0]),
                "efficiency": _string(abs(net) / travel if travel else ZERO),
            }
        return out
