"""Endpoint tests on a single, already observable run of closed bars.

POSSIBLE means these necessary conditions did not exclude the interpretation.
The local return from P2, the count, and any execution plan have separate lifetimes.
"""

from decimal import Decimal, localcontext

from fly.precision import CONTEXT, positive


_SCALES = ("0.382", "0.5", "0.618", "1", "1.618")


def _text(n):
    value = format(n, "f")
    return value.rstrip("0").rstrip(".") if "." in value else value


def _ratio(n, d):
    with localcontext(CONTEXT):
        return _text(n / d)


def _project(anchor, delta):
    levels = {}
    for scale in _SCALES:
        value = anchor + Decimal(scale) * delta
        if value > 0:
            levels[scale] = _text(value)
    return levels


def _inputs(points, bars):
    if not 3 <= len(points) <= 6 or len(bars) < len(points):
        raise ValueError("INVALID_WAVE_LENGTH")
    start = bars[0]["open_ms"]
    width = bars[1]["open_ms"] - start
    if width <= 0 or points[0]["open_ms"] != start:
        raise ValueError("INVALID_WAVE_START")
    for i, row in enumerate(bars):
        t = row["open_ms"]
        if type(t) is not int or t < 0 or t != start + width * i:
            raise ValueError("DISCONTINUOUS_WAVE")

    sign = 1 if points[0]["kind"] == "LOW" else -1
    indices, prices = [], []
    previous = -1
    for point in points:
        t, observed = point["open_ms"], point["confirmed_ms"]
        if (type(t) is not int or type(observed) is not int or t <= previous
                or (t - start) % width or t > bars[-1]["open_ms"] or observed < t + width):
            raise ValueError("INVALID_WAVE_TIME")
        index = (t - start) // width
        expected = "LOW" if sign > 0 else "HIGH"
        px = positive(point["px"])
        if point["kind"] != expected or px != positive(bars[index][expected.lower()]):
            raise ValueError("INVALID_WAVE_ANCHOR")
        if prices and sign * (prices[-1] - px) <= 0:
            raise ValueError("INVALID_WAVE_DIRECTION")
        indices.append(index)
        prices.append(px)
        previous = t
        sign = -sign
    return prices, indices


def _rank(third_vs_first, third_vs_fifth):
    worst = max(third_vs_first, third_vs_fifth)
    return "SHORTEST" if worst < 0 else "TIED_SHORTEST" if worst == 0 else "NOT_SHORTEST"


def _third_length(px):
    # The rank uses exact cross products. Rounded ratios are for inspection only.
    starts = px[::2]
    lengths = [abs(end - start) for start, end in zip(starts, px[1::2])]
    a, c, e = lengths
    x, y, z = starts
    return {
        "lengths_135": [_text(n) for n in lengths],
        "ratios_135": [_ratio(n, d) for n, d in zip(lengths, starts)],
        "relative": _rank(c * x - a * y, c * z - e * y),
        "absolute": _rank(c - a, c - e),
    }


def _impulse(px, s, length):
    conflicts, pending, disputes = [], [], []
    if s * (px[2] - px[0]) <= 0:
        conflicts.append("P2_FULL_RETRACE")
    for i, rule, failure in ((3, "P3_BEYOND_P1", "P3_NOT_BEYOND_P1"),
                             (4, "P4_CLEAR_OF_P1", "P4_OVERLAPS_P1")):
        if len(px) <= i:
            pending.append(rule)
        elif s * (px[i] - px[1]) <= 0:
            conflicts.append(failure)
    if length is None:
        pending.append("THIRD_LENGTH")
    else:
        relative, absolute = length["relative"], length["absolute"]
        if relative == "SHORTEST":
            conflicts.append("THIRD_SHORTEST_RELATIVE")
        if "TIED_SHORTEST" in (relative, absolute):
            disputes.append("THIRD_TIED_SHORTEST")
        if relative != absolute:
            disputes.append("LENGTH_METRIC_DISAGREEMENT")
        if s * (px[5] - px[3]) <= 0:
            disputes.append("P5_NOT_BEYOND_P3")
    return dict(code="IMPULSE", point_count=len(px), status="EXCLUDED" if conflicts else "POSSIBLE",
                conflicts=conflicts, pending=pending, disputes=disputes)


def _zigzag(bars, indices, p0, s):
    # B starts after the P1 extreme. The opposite wick in the P1 bucket has
    # unknown ordering relative to that extreme, so cannot prove a breach.
    i, j = indices[1:3]
    field = "low" if s > 0 else "high"
    edge = min(s * positive(row[field]) for row in bars[i + 1:j + 1])
    conflicts, disputes = [], []
    if edge < s * p0:
        conflicts.append("B_CROSSED_A_ORIGIN")
    elif edge == s * p0:
        disputes.append("B_TOUCHED_A_ORIGIN")
    if s * positive(bars[i][field]) < s * p0:
        disputes.append("P1_INTRABAR_ORDER_UNKNOWN")
    return dict(code="ZIGZAG_AB", point_count=3, status="EXCLUDED" if conflicts else "POSSIBLE",
                conflicts=conflicts, pending=[], disputes=disputes)


def _path(bars, index, s, p1, p2):
    # A high/low touching P1 is a revisit. A touch at P2 alone is not a
    # breach. Keep both facts even when the two first occur in the same bar.
    forward, adverse = ("high", "low") if s > 0 else ("low", "high")
    level = positive(bars[index][forward])
    reclaim = revisit = invalid = None
    for row in bars[index + 1:]:
        if reclaim is None and s * (positive(row["close"]) - level) > 0:
            reclaim = row
        if revisit is None and s * (positive(row[forward]) - p1) >= 0:
            revisit = row
        if invalid is None and s * (positive(row[adverse]) - p2) < 0:
            invalid = row
        if reclaim is not None and revisit is not None and invalid is not None:
            break
    facts = {
        "reclaim_level": _text(level),
        "reclaimed": s * (positive(bars[-1]["close"]) - level) > 0,
        "revisited": revisit is not None,
        "local_invalidated": invalid is not None,
    }
    # First in market time. A repaired bucket may only have arrived much later.
    for event, row in (("reclaim", reclaim), ("revisit", revisit), ("invalidation", invalid)):
        facts[f"first_{event}_open_ms"] = row["open_ms"] if row else None
        facts[f"first_{event}_available_ms"] = row.get("available_ms") if row else None
    return facts


def evaluate(points, bars):
    """Evaluate a contiguous 3–6 pivot chain against its closed OHLC prefix.

    The caller validates OHLC, receipt times, and pivot confirmation. Pass bars
    from P0 through the desired cutoff only. Recorded event times identify the
    containing bucket, never an intrabar timestamp or a trigger.
    """
    # A positive wire price may span 19 whole and 38 fractional places. Allow
    # exact products of two such differences, even for near-equal wave lengths.
    with localcontext(CONTEXT) as ctx:
        ctx.prec = 120
        px, indices = _inputs(points, bars)
        p0, p1, p2 = px[:3]
        s = 1 if p1 > p0 else -1
        a, b = s * (p1 - p0), s * (p1 - p2)
        length = _third_length(px) if len(px) == 6 else None
        return {
            "direction": "LONG" if s > 0 else "SHORT",
            "a": _text(a),
            "b": _text(b),
            "retracement": _ratio(b, a),
            "retracement_in_band": 2 * a <= 10 * b <= 7 * a,
            "projection_anchor": points[2]["id"],
            "projections": {"a": _project(p2, s * a), "b": _project(p2, s * b)},
            "segment_ms": [v["open_ms"] - u["open_ms"] for u, v in zip(points, points[1:])],
            "confirmation_delay_ms": [p["confirmed_ms"] - p["open_ms"] for p in points],
            "third_length": length,
            "interpretations": [_impulse(px, s, length), _zigzag(bars, indices, p0, s)],
            **_path(bars, indices[2], s, p1, p2),
        }
