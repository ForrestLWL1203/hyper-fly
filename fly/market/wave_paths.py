"""Offline P2 reclaim experiments. A price observation is never an order or a fill."""

from dataclasses import dataclass
from decimal import Decimal

from fly.model import check, integer, keys
from fly.precision import positive

from .core import Venue
from .model import Policy, digest, fmt, validate
from .waves import VERSION


@dataclass(frozen=True, slots=True)
class Probe:
    """Scalar evidence copied from one version. No references to mutable frames."""

    snapshot_id: str
    tf: str
    candidate_id: str
    interpretation: str
    direction: str
    action: str
    as_of_ms: int
    cursor: int
    expires_ms: int
    prior_px: Decimal
    invalid_px: Decimal
    trigger_px: Decimal
    last_px: Decimal | None
    limit_px: Decimal | None
    target_px: Decimal | None

    def beyond(self, px, boundary):
        return px > boundary if self.direction == "LONG" else px < boundary


def lock(snapshot, *, snapshot_id, tf, candidate_id, interpretation, direction, action,
         expires_ms, last_px=None, limit_px=None, target_px=None):
    """Bind to an independently retained snapshot ID and an explicit observation.

    OBSERVE tests only the three-point example. last_px is the trade price at
    the receipt cutoff, not a candle close. WAIT needs no prices.
    """
    check(snapshot.get("id") == snapshot_id, "STALE_WAVE_REFERENCE")
    check(snapshot_id == digest({k: v for k, v in snapshot.items() if k != "id"}),
          "WAVE_SNAPSHOT_CHANGED")
    check(snapshot.get("version") == VERSION, "UNKNOWN_WAVE_VERSION")
    check(snapshot["source"] == "hl" and snapshot["symbol"] == "BTC", "WRONG_WAVE_SOURCE")
    now, cursor = integer(snapshot["as_of_ms"]), integer(snapshot["cursor"])
    check(integer(expires_ms) > now, "WAVE_WINDOW_EXPIRED")
    check(action in ("WAIT", "OBSERVE"), "INVALID_WAVE_ACTION")
    check(tf in ("1h", "4h"), "INVALID_WAVE_FRAME")
    frame = snapshot["frames"][tf]
    check(frame["status"] == "READY" and frame["tf"] == tf, "WAVE_FRAME_UNAVAILABLE")
    candidates = [c for c in frame["candidates"] if c["id"] == candidate_id]
    check(len(candidates) == 1, "UNKNOWN_WAVE_CANDIDATE")
    candidate = candidates[0]
    check(direction in ("LONG", "SHORT") and candidate["direction"] == direction,
          "WAVE_DIRECTION_MISMATCH")
    anchors = candidate["anchors"]
    points = frame["pivots"][-len(anchors):]
    check(3 <= len(anchors) <= 6 and [p["id"] for p in points] == anchors,
          "WAVE_ANCHOR_MISMATCH")
    check(integer(candidate["confirmed_ms"]) <= now and
          all(integer(p["confirmed_ms"]) <= now for p in points), "WAVE_NOT_CONFIRMED")
    labels = [i for i in candidate["interpretations"] if i["code"] == interpretation]
    check(len(labels) == 1, "UNKNOWN_WAVE_INTERPRETATION")
    prior, invalid = positive(points[1]["px"]), positive(points[2]["px"])
    trigger = positive(candidate["reclaim_level"])
    if action == "OBSERVE":
        check(len(anchors) == 3 and labels[0]["status"] == "POSSIBLE",
              "UNSUPPORTED_WAVE_PATH")
        check(not candidate["local_invalidated"] and not candidate["revisited"],
              "WAVE_PATH_ALREADY_PASSED")
        last_px, limit_px, target_px = map(positive, (last_px, limit_px, target_px))
        check(invalid <= last_px <= trigger < limit_px < target_px if direction == "LONG"
              else invalid >= last_px >= trigger > limit_px > target_px, "INVALID_WAVE_LEVELS")
    else:
        check(last_px is limit_px is target_px is None, "UNEXPECTED_WAIT_LEVELS")
    return Probe(snapshot_id, tf, candidate_id, interpretation, direction, action,
                 now, cursor, expires_ms, prior, invalid, trigger, last_px, limit_px, target_px)


def common_segment(left, right, *, as_of_ms):
    """Intersect two alternatives before P1. Only identical exits are comparable."""
    now = integer(as_of_ms)
    end = min(left.expires_ms, right.expires_ms)
    if (left.action != "OBSERVE" or right.action != "OBSERVE"
            or left.snapshot_id != right.snapshot_id
            or (left.candidate_id, left.interpretation) == (right.candidate_id, right.interpretation)
            or left.direction != right.direction or left.last_px != right.last_px
            or left.invalid_px != right.invalid_px or left.target_px != right.target_px
            or not max(left.as_of_ms, right.as_of_ms) <= now < end
            or not all(p.beyond(p.prior_px, p.target_px) for p in (left, right))):
        return None
    farther, nearer = (max, min) if left.direction == "LONG" else (min, max)
    trigger = farther(left.trigger_px, right.trigger_px)
    limit = nearer(left.limit_px, right.limit_px)
    if not left.beyond(limit, trigger):
        return None
    return dict(direction=left.direction, trigger_px=fmt(trigger), limit_px=fmt(limit),
                invalid_px=fmt(left.invalid_px), target_px=fmt(left.target_px), expires_ms=end)


def _bar(probe, row, previous_end):
    """Closed high/low ranges can disprove a premise but cannot prove a print price."""
    bar = row["payload"]
    keys(bar, "open_ms close_ms high low")
    start, end = integer(bar["open_ms"]), integer(bar["close_ms"])
    low, high = positive(bar["low"]), positive(bar["high"])
    check(start < end <= row["recv_ms"] and low <= high, "INVALID_WAVE_BAR")
    if start != previous_end:
        return "DATA_GAP" if start > previous_end else "OVERLAP"
    adverse, forward = (low, high) if probe.direction == "LONG" else (high, low)
    broken = probe.beyond(probe.invalid_px, adverse)
    if probe.beyond(forward, probe.trigger_px):
        return "ORDER_UNKNOWN" if broken else "BAR_CROSSED"
    return "INVALIDATED_FIRST" if broken else None


def observe(probe, rows, *, as_of_ms, policy=Policy()):
    """Replay a receipt-ordered suffix and stop on its first decisive observation.

    Provide the same stream prefix on each call. Sequence numbers may be sparse.
    Explicit HL trade gaps end the experiment. Alternatively supply contiguous HL
    bar rows [open_ms, close_ms) from the cutoff instead of individual trades.
    """
    check(integer(as_of_ms) >= probe.as_of_ms, "BEFORE_WAVE_PROBE")
    cursor, now = probe.cursor, probe.as_of_ms

    def result(status, **details):
        return dict(status=status, snapshot_id=probe.snapshot_id, candidate_id=probe.candidate_id,
                    interpretation=probe.interpretation, cursor=cursor, recv_ms=now, **details)

    if probe.action == "WAIT":
        return result("WAIT")
    check(probe.action == "OBSERVE", "INVALID_WAVE_ACTION")
    venue = Venue("hl", policy)
    bar_end, mode = probe.as_of_ms, None
    for row in rows:
        recv = integer(row["recv_ms"])
        if recv > as_of_ms or recv >= probe.expires_ms:
            break
        seq = integer(row["seq"], minimum=1)
        check(seq > cursor and recv >= now, "UNORDERED_WAVE_SUFFIX")
        cursor, now = seq, recv
        if row["venue"] != "hl":
            continue
        kind, payload = row["kind"], row["payload"]
        if kind in ("bar", "trade"):
            check(mode is None or mode == kind, "MIXED_WAVE_PATH_SOURCES")
            mode = kind
        if kind == "bar":
            status = _bar(probe, row, bar_end)
            if status:
                return result(status)
            bar_end = payload["close_ms"]
            continue
        if kind not in ("trade", "book", "gap"):
            continue
        book = validate(row)
        if kind == "gap" and payload["stream"] in ("trade", "all") and payload["active"]:
            return result("DATA_GAP")
        # A later receipt sequence cannot prove that an exchange event from
        # the cutoff millisecond happened after the lock.
        if kind != "gap" and row["exchange_ms"] <= probe.as_of_ms:
            return result("LATE", reason="at_or_before_cutoff")
        reason = venue.reject(row)
        if reason == "duplicate":
            continue
        if reason:
            return result("LATE" if reason in ("late", "out_of_order") else "DATA_GAP",
                          reason=reason)
        venue.process(row, book)
        if kind != "trade":
            continue
        price = positive(payload["px"])
        if probe.beyond(probe.invalid_px, price):
            return result("INVALIDATED_FIRST", trade_px=fmt(price))
        if not probe.beyond(price, probe.trigger_px):
            continue
        if probe.beyond(price, probe.limit_px):
            return result("JUMP", trade_px=fmt(price))
        if not venue.can_quote(now):
            return result("TRIGGER_FIRST", trade_px=fmt(price), quote="UNAVAILABLE")
        book = venue.depth.book
        quote = (book.asks if probe.direction == "LONG" else book.bids)[0][0]
        label = "OUT_OF_RANGE" if probe.beyond(quote, probe.limit_px) else "WITHIN_LIMIT"
        return result("TRIGGER_FIRST", trade_px=fmt(price), quote=label, quote_px=fmt(quote))
    return result("EXPIRED" if as_of_ms >= probe.expires_ms else "PENDING")
