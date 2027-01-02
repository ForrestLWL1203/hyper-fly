"""Cheap closed-bar checks between flat planning requests. No trading authority."""

from dataclasses import dataclass, field

from fly.market.candles import HOUR, MINUTE, WINDOW_MS
from fly.market.model import canonical
from fly.precision import decimal, positive


HALF = HOUR // 2
QUARTER = HOUR // 4
MERGE = 5 * MINUTE


def following(now, width):
    return (now // width + 1) * width


def regular(at, quiet=False):
    # An intervening call covers a nearby slot, without moving the grid.
    return following(at + MERGE, HOUR if quiet else HALF)


def _bar(snapshot, tf):
    from fly.decision.plan_evidence import _closed

    now = snapshot["as_of_ms"]
    windows = snapshot["venues"]["hl"].get("candles", {}).get("windows", {})
    prices = _closed(windows, tf, now)
    if prices:
        _, high, low, close = prices
        width = WINDOW_MS[tf]
        result = dict(end=now // width * width, high=format(high, "f"),
                      low=format(low, "f"), close=format(close, "f"))
        try:
            result["volume"] = format(positive(windows[tf]["closed"]["volume"]), "f")
        except (KeyError, ValueError):
            pass
        return result


def _inside(bar, box):
    return bool(bar and box and decimal(box["low"]) <= decimal(bar["low"])
                <= decimal(bar["high"]) <= decimal(box["high"]))


@dataclass
class FlatCadence:
    """Bounded checkpoint. Freeze the comparison range at planning time."""
    last: int | None = None
    quiet: int = 0
    answered_end: int | None = None
    box: dict | None = None
    previous: dict | None = None
    probe: int | None = None
    pending: dict | None = None
    extra_slot: int | None = None
    seen: dict = field(default_factory=dict)

    def issued(self, request):
        self.last = request["at_ms"]
        self.probe = self.pending = None
        if "SCHEDULED" not in request["reasons"] and {"PLAN_STRUCTURE", "PLAN_REASSESS"} & set(request["reasons"]):
            self.extra_slot = self.last // HALF

    def settled(self, snapshot, intent, now):
        """Only final accepted replies can arm checks or qualify as no setup."""
        box = _bar(snapshot, "1h") if snapshot else None
        bar = _bar(snapshot, "15m") if snapshot else None
        stable = (self.quiet and _inside(bar, self.box) and self.answered_end is not None
                  and self.answered_end < bar["end"] <= self.answered_end + HOUR)
        self.quiet = (2 if stable else 1) if intent == "NO_SETUP" and _inside(bar, box) else 0
        self.answered_end = bar["end"] if bar else None
        if box:
            self.seen = {k: value for k, value in self.seen.items() if box[k] == value}
        self.box, self.previous = box, bar
        if intent in ("PASS", "NO_SETUP") and box and bar:
            self.probe = following(now, QUARTER)
        else:
            self.probe = None

    def missed(self, reason, market, now):
        # Never turn an outage, cancellation by the user or an unfilled IOC
        # into an instruction to chase the same price.
        if reason in ("PLAN_INVALID", "STOP", "TRIGGER_INVALIDATED"):
            self._queue("PLAN_REASSESS", now, "原入场依据失效，旧委托已结束")
        elif reason in ("TRIGGER_EXPIRED", "EXPIRY") and self.box and self.previous:
            self.inspect(market.snapshot(now), now)

    def _queue(self, reason, now, detail):
        if self.extra_slot != now // HALF and not self.pending:
            self.pending = dict(reason=reason, at_ms=now, detail=detail)

    def inspect(self, snapshot, now):
        """Assess the new HL close, never the forming candle or a live tick."""
        self.probe = following(now, QUARTER)
        bar, prev = _bar(snapshot, "15m"), self.previous
        if not _inside(bar, self.box):
            self.quiet = 0
        if not bar or not self.box or (prev and bar["end"] <= prev["end"]):
            if not bar:
                self.previous = None
            return
        self.previous = bar
        if not prev or bar["end"] - prev["end"] != QUARTER or not bar.get("volume") or not prev.get("volume"):
            return
        if decimal(bar["volume"]) <= decimal(prev["volume"]):
            return
        close, old = decimal(bar["close"]), decimal(prev["close"])
        for key, crossed in (("low", close < decimal(self.box["low"]) <= old),
                             ("high", old <= decimal(self.box["high"]) < close)):
            level = self.box[key]
            if crossed and self.seen.get(key) != level:
                self.seen[key] = level
                self._queue("PLAN_STRUCTURE", now, canonical(dict(
                    ref="1h." + key, level=level, end=bar["end"], close=bar["close"],
                    volume=bar["volume"], prior_volume=prev["volume"])))
                break

    def extra(self, scan):
        if not self.pending:
            return None
        at = max(self.pending["at_ms"], (self.last or 0) + MERGE)
        return at if at + MERGE < scan else None
