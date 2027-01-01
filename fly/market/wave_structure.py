"""Strict, receipt-timed pivots and contiguous endpoint groups. No trading signals."""

from collections import deque
from copy import deepcopy
from sys import maxsize

from fly.model import check
from fly.precision import positive

from .candles import HOUR
from .model import digest
from .wave_rules import evaluate

_STEP = {"1h": HOUR, "4h": 4 * HOUR}


class _Pivots:
    """A single forward scan. Drop the chain on any gap or unknown ordering."""

    def __init__(self, tf, width):
        check(isinstance(tf, str) and tf in _STEP and
              type(width) is int and 0 < width <= maxsize // 2, "INVALID_WAVE_PARAMETERS")
        self.step, self.width = _STEP[tf], width
        self.previous = None
        self.ids = set()
        self.extremes = deque(maxlen=2 * width + 1)
        self.chain = []
        self.diagnostics = dict(gaps=0, dual_extremes=0, tied_highs=0, tied_lows=0,
                                invalid_legs=0, replaced=0, ignored=0, continuous_count=0)

    def push(self, i, bar):
        """Return true only for a new confirmed endpoint or a stronger replacement."""
        t, seen = bar["open_ms"], bar["available_ms"]
        check(type(t) is int and t >= 0 and t % self.step == 0 and
              (self.previous is None or t > self.previous), "INVALID_WAVE_BUCKET")
        check(type(seen) is int and seen >= t + self.step, "INCOMPLETE_WAVE_BUCKET")
        check(isinstance(bar["id"], str) and bar["id"] and bar["id"] not in self.ids,
              "INVALID_WAVE_BUCKET_ID")
        self.ids.add(bar["id"])
        info = self.diagnostics
        if self.previous is not None and t != self.previous + self.step:
            info["gaps"] += 1
            info["continuous_count"] = 0
            self.chain.clear()
            self.extremes.clear()
        self.previous = t
        high, low = positive(bar["high"]), positive(bar["low"])
        check(low <= positive(bar["open"]) <= high and low <= positive(bar["close"]) <= high,
              "INVALID_WAVE_RANGE")
        info["continuous_count"] += 1
        self.extremes.append((high, low))
        if len(self.extremes) < self.extremes.maxlen:
            return False

        neighbors = list(self.extremes)
        high, low = neighbors.pop(self.width)
        ceiling = max(h for h, _ in neighbors)
        floor = min(l for _, l in neighbors)
        info["tied_highs"] += high == ceiling
        info["tied_lows"] += low == floor
        if high > ceiling and low < floor:
            info["dual_extremes"] += 1
            self.chain.clear()
            return False
        if high > ceiling:
            kind, price = "HIGH", high
        elif low < floor:
            kind, price = "LOW", low
        else:
            return False

        if self.chain:
            _, last_kind, last_price = self.chain[-1]
            stronger = price > last_price if kind == "HIGH" else price < last_price
            if kind == last_kind:
                if not stronger:
                    info["ignored"] += 1
                    return False
                info["replaced"] += 1
                self.chain.pop()
            elif not stronger:
                # A gapping market can put a new low above the preceding
                # high. Do not skip that point or infer an opposite leg.
                info["invalid_legs"] += 1
                self.chain.clear()
        self.chain.append((i - self.width, kind, price))
        return True


def _point(bars, i, kind, tf, width):
    bar = bars[i]
    required = bars[i - width:i + width + 1]
    seen = max(item["available_ms"] for item in required)
    key = [tf, width, kind, bar["open_ms"], bar[kind.lower()], seen, [item["id"] for item in required]]
    return {
        "id": digest(key)[:24], "bar_id": bar["id"], "kind": kind,
        "open_ms": bar["open_ms"], "px": bar[kind.lower()],
        "right_close_ms": required[-1]["open_ms"] + _STEP[tf],
        "confirmed_ms": seen,
    }


def confirmed_triples(bars, *, tf, width=2):
    """Yield (right index, three points) on each change in a close-time archive.

    Only for research with ideal observations. Late receipts and revisions
    require separate snapshots at their real arrival times.
    """
    scan = _Pivots(tf, width)
    for i, bar in enumerate(bars):
        changed = scan.push(i, bar)
        check(bar["available_ms"] == bar["open_ms"] + scan.step, "LATE_WAVE_ARCHIVE_BUCKET")
        if changed and len(scan.chain) >= 3:
            yield i, [_point(bars, j, kind, tf, width) for j, kind, _ in scan.chain[-3:]]


def analyze(bars, *, tf, width=2):
    """Build a fresh frame from all complete bars received by the caller's cutoff."""
    scan = _Pivots(tf, width)
    for i, bar in enumerate(bars):
        scan.push(i, bar)
    chain = scan.chain
    pivots = [_point(bars, i, kind, tf, width) for i, kind, _ in chain]
    candidates = []
    # Every group must end at the most recent pivot. Bars between the pivot
    # windows prove that no intervening point was skipped, so include their
    # arrival times too. Later bars only update the evidence on this group.
    for size in range(min(len(chain), 6), 2, -1):
        first = chain[-size][0]
        required = bars[first - width:chain[-1][0] + width + 1]
        points = pivots[-size:]
        anchors = [point["id"] for point in points]
        seen = max(item["available_ms"] for item in required)
        key = [anchors, seen, [item["id"] for item in required]]
        candidates.append({
            "id": digest(key)[:24], "anchors": anchors, "confirmed_ms": seen,
            **evaluate(points, bars[first:]),
        })
    return {
        "tf": tf, "width": width, "status": "READY" if candidates else "UNKNOWN",
        "pivots": pivots, "candidates": candidates, "diagnostics": scan.diagnostics,
    }


def _summary(frame):
    """Project one endpoint set. A rejected count must not suppress a valid suffix."""
    selected = None
    for candidate in frame["candidates"]:
        size = len(candidate["anchors"])
        # A partial A-B explanation only covers the initial three points.
        interpretations = [item for item in candidate["interpretations"]
                           if item.get("point_count", size) == size]
        possible = sorted((item for item in interpretations if item["status"] == "POSSIBLE"),
                          key=lambda item: item["code"])
        if selected is None or possible:
            selected = candidate, interpretations, possible
        if possible:
            break
    if selected is None:
        return {"status": "UNKNOWN", "anchors": [], "interpretations": []}
    candidate, interpretations, possible = selected
    points = frame["pivots"][-len(candidate["anchors"]):]
    return {
        "status": "READY" if possible else "EXCLUDED",
        **{key: candidate[key] for key in (
            "id", "confirmed_ms", "direction", "retracement", "reclaim_level",
            "reclaimed", "revisited", "local_invalidated",
        )},
        "anchors": [{key: point[key] for key in ("id", "kind", "px", "open_ms", "confirmed_ms")}
                    for point in points],
        "interpretations": deepcopy(possible[:2]),
        "conflicts": [{"code": item["code"], "conflicts": list(item["conflicts"])}
                      for item in interpretations if item["status"] == "EXCLUDED"],
    }


def compact(frames):
    """Relate UTC bucket spans only. Overlap never implies a parent wave count."""
    out = {tf: _summary(frames[tf]) for tf in _STEP}
    child, parent = out["1h"]["anchors"], out["4h"]["anchors"]
    relation = "UNKNOWN"
    if child and parent:
        start, end = child[0]["open_ms"], child[-1]["open_ms"] + HOUR
        left, right = parent[0]["open_ms"], parent[-1]["open_ms"] + 4 * HOUR
        if left <= start and end <= right:
            relation = "CONTAINED"
        elif start < right and end > left:
            relation = "OVERLAP"
        else:
            relation = "DISJOINT"
    out["context"] = {
        "relation": relation,
        "uncovered": ["DIAGONALS", "INTERNAL_SUBWAVES", "COMPLEX_CORRECTIONS"],
    }
    return out
