"""Receipt-time BTC wave evidence. No clock, model, trading or storage access."""

from copy import copy, deepcopy
from decimal import Decimal, localcontext
import re
from sys import maxsize

from fly.model import check, integer, keys
from fly.precision import CONTEXT, ZERO, decimal, positive
from .candles import HOUR, RETENTION
from .model import digest, validate
from .wave_structure import analyze, compact

VERSION = "btc-waves.1"
_FOUR = 4 * HOUR
_FIELDS = ("open", "high", "low", "close", "volume")


def _number(value):
    return format(value.normalize(), "f") if value else "0"


def _values(raw):
    # Market may have already summed 60 valid minute volumes. The wire
    # length limit on one seed field cannot be applied to that sum.
    volume = raw[-1]
    check(isinstance(volume, str) and re.fullmatch(r"-?[0-9]{1,21}(?:\.[0-9]{1,38})?", volume)
          and Decimal(volume) >= ZERO, "INVALID_WAVE_VOLUME")
    with localcontext(CONTEXT) as ctx:
        ctx.prec = 60
        return [*(_number(positive(x)) for x in raw[:-1]), _number(Decimal(volume))]


def _bucket(start, values, seen, cursor, children=None):
    bar = dict(open_ms=start, available_ms=seen, cursor=cursor, **dict(zip(_FIELDS, values)))
    if children:
        bar["children"] = children
    return dict(bar, id=digest(bar))


def _aggregate(start, hours):
    parts = [hours.get(t) for t in range(start, start + _FOUR, HOUR)]
    if not all(parts):
        return None
    with localcontext(CONTEXT) as ctx:
        # Four hourly rollups can contain up to 240 minute volumes.
        ctx.prec = 60
        volume = _number(sum((Decimal(p["volume"]) for p in parts), ZERO))
    values = [parts[0]["open"], max((p["high"] for p in parts), key=decimal),
              min((p["low"] for p in parts), key=decimal), parts[-1]["close"], volume]
    return _bucket(start, values, max(p["available_ms"] for p in parts),
                   max(p["cursor"] for p in parts), [p["id"] for p in parts])


def may_change(row, rejected, book):
    if row["recv_ms"] // HOUR != book.as_of_ms // HOUR:
        return True
    if rejected or row["venue"] != "hl":
        return False
    # Late trades can change a closed hour. Current-hour trades cannot.
    return row["kind"] == "seed" or (
        row["kind"] == "trade" and row.get("exchange_ms") is not None and
        row["exchange_ms"] // HOUR < row["recv_ms"] // HOUR
    )


class WaveBook:
    """One ordered stream of accepted 1h revisions or read-only Market projections.

    Use project for real tapes (the market reducer owns rejection and repair
    policy). ingest describes *already accepted* hourly observations, e.g.
    synthetic experiments. Never infer receipt time from the candle open.
    """

    def __init__(self, *, width=2):
        self.width = integer(width, minimum=1)
        check(width <= maxsize // 2, "INVALID_WAVE_PARAMETERS")
        self.cursor = self.as_of_ms = 0
        self._hours = {}
        self._parents = {}
        self._cache = {}
        self._visible = {"1h": {}, "4h": {}}

    def ingest(self, row):
        validate(row)
        check(row["venue"] == "hl" and row["kind"] == "seed" and
              row["payload"]["interval"] == "1h", "EXPECTED_HL_HOURS")
        return self._update(integer(row.get("seq"), minimum=1), row["recv_ms"],
                            row["payload"]["rows"], replace=False)

    def project(self, market):
        """Read a complete projection at this cursor, recording first visibility here."""
        check(market.seq > self.cursor, "WAVE_RECEIPT_ORDER")
        return self._project(market, market.now)

    def snapshot_at(self, market, as_of_ms):
        """Age an already projected cursor without inventing a receipt or rewriting state."""
        check(market.seq == self.cursor and self.as_of_ms == market.now and
              integer(as_of_ms) >= market.now, "WAVE_CUTOFF_MISMATCH")
        view = copy(self)
        view._parents = self._parents.copy()
        view._cache = self._cache.copy()
        view._visible = self._visible.copy()
        view._project(market, as_of_ms)
        return view.snapshot()

    def _project(self, market, now):
        start = max(0, now - now % HOUR - RETENTION[HOUR])
        with localcontext(CONTEXT):
            rows = market.venues["hl"].candles.closed_rows("1h", start, now)
            return self._update(market.seq, now, rows, replace=True)

    def _update(self, cursor, now, rows, *, replace):
        check((replace or cursor > self.cursor) and now >= self.as_of_ms, "WAVE_RECEIPT_ORDER")
        floor = now - now % HOUR - RETENTION[HOUR]
        with localcontext(CONTEXT):
            hours = {} if replace else {t: b for t, b in self._hours.items() if t >= floor}
            for t, *raw in rows:
                if t < floor:
                    continue
                values = _values(raw)
                old = self._hours.get(t)
                if old and all(old[k] == v for k, v in zip(_FIELDS, values)):
                    hours[t] = old
                else:
                    hours[t] = _bucket(t, values, now, cursor)
            changed = {t - t % _FOUR for t in hours.keys() | self._hours.keys()
                       if hours.get(t) is not self._hours.get(t)}
            parents = {t: _aggregate(t, hours) for t in changed}
        if changed:
            self._cache.pop("1h", None)
        for t, bar in parents.items():
            if self._parents.get(t) != bar:
                self._cache.pop("4h", None)
                if bar:
                    self._parents[t] = bar
                else:
                    self._parents.pop(t)
        # The first event past close can also reveal a missing trailing bucket.
        advanced = self.as_of_ms // HOUR != now // HOUR
        self._hours = hours
        self.cursor, self.as_of_ms = cursor, now
        if changed or advanced:
            # Record membership even if the caller never reads this particular cut.
            self._refresh()
        return bool(changed or advanced)

    def _refresh(self):
        self._frame("1h", HOUR, self._hours)
        self._frame("4h", _FOUR, self._parents)

    def _frame(self, tf, step, store):
        end = self.as_of_ms - self.as_of_ms % step
        cached = self._cache.get(tf)
        if cached is None or cached[0] != end:
            bars = [store[t] for t in sorted(store)]
            missing = end >= step and end - step not in store
            frame = analyze([] if missing else bars, tf=tf, width=self.width)
            # A revision BEFORE the anchor windows can remove a stronger pivot
            # and expose a previously suppressed chain. Never backdate that chain.
            current = {}
            for candidate in frame["candidates"]:
                key = candidate["id"]
                stamp = self._visible[tf].get(key, [self.as_of_ms, self.cursor])
                check(isinstance(stamp, list) and len(stamp) == 2 and
                      candidate["confirmed_ms"] <= integer(stamp[0]) <= self.as_of_ms and
                      integer(stamp[1], minimum=1) <= self.cursor, "INVALID_WAVE_VISIBILITY")
                current[key] = stamp
                candidate.update(window_ready_ms=candidate["confirmed_ms"], confirmed_ms=stamp[0],
                                 confirmed_cursor=stamp[1], id=digest([key, stamp])[:24])
            self._visible[tf] = current
            frame["diagnostics"].update(missing_latest=missing, count=len(bars),
                                        first_ms=bars[0]["open_ms"] if bars else None,
                                        end_ms=bars[-1]["open_ms"] + step if bars else None)
            self._cache[tf] = end, bars, frame

    def snapshot(self):
        self._refresh()
        bars = {tf: data[1] for tf, data in self._cache.items()}
        frames = {tf: data[2] for tf, data in self._cache.items()}
        data = dict(version=VERSION, source="hl", symbol="BTC", width=self.width,
                    as_of_ms=self.as_of_ms, cursor=self.cursor, bars=bars,
                    frames=frames, summary=compact(frames))
        return dict(deepcopy(data), id=digest(data))

    def checkpoint(self):
        """Derived parents, hypotheses and projection cache never need persistence."""
        body = dict(version=VERSION, width=self.width, as_of_ms=self.as_of_ms,
                    cursor=self.cursor, hours=[self._hours[t] for t in sorted(self._hours)],
                    visible=self._visible)
        return dict(deepcopy(body), id=digest(body))

    @classmethod
    def restore(cls, checkpoint):
        keys(checkpoint, "id version width as_of_ms cursor hours visible")
        check(checkpoint["version"] == VERSION and
              checkpoint["id"] == digest({k: v for k, v in checkpoint.items() if k != "id"}),
              "INVALID_WAVE_CHECKPOINT")
        result = cls(width=checkpoint["width"])
        now = result.as_of_ms = integer(checkpoint["as_of_ms"])
        cursor = result.cursor = integer(checkpoint["cursor"])
        bars = checkpoint["hours"]
        check(isinstance(bars, list) and len(bars) <= RETENTION[HOUR] // HOUR and
              (cursor or not now), "INVALID_WAVE_HISTORY")
        seen = {}
        previous = -1
        with localcontext(CONTEXT):
            for bar in bars:
                keys(bar, "id cursor available_ms open_ms open high low close volume")
                t = integer(bar["open_ms"])
                seq = integer(bar["cursor"], minimum=1)
                at = integer(bar["available_ms"])
                values = _values([bar[k] for k in _FIELDS])
                op, hi, lo, close = map(decimal, values[:4])
                check(lo <= min(op, close) <= max(op, close) <= hi and
                      t > previous and t % HOUR == 0 and t >= now - now % HOUR - RETENTION[HOUR] and
                      t + HOUR <= at <= now and seq <= cursor and
                      seen.setdefault(seq, at) == at and
                      _bucket(t, values, at, seq) == bar, "INVALID_WAVE_HISTORY")
                previous = t
                result._hours[t] = deepcopy(bar)
            times = [seen[s] for s in sorted(seen)]
            check(times == sorted(times) and seen.get(cursor, now) == now, "WAVE_RECEIPT_ORDER")
            for t in result._hours:
                if t % _FOUR == 0 and (bar := _aggregate(t, result._hours)):
                    result._parents[t] = bar
        keys(checkpoint["visible"], "1h 4h")
        check(all(isinstance(v, dict) for v in checkpoint["visible"].values()),
              "INVALID_WAVE_VISIBILITY")
        result._visible = deepcopy(checkpoint["visible"])
        result._refresh()
        check(result._visible == checkpoint["visible"], "INVALID_WAVE_VISIBILITY")
        return result
