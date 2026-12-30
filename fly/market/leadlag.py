"""Observe paired BTC book moves independently of model wakeups and execution."""

from dataclasses import dataclass
from decimal import Decimal, localcontext

from fly.precision import CONTEXT
from .model import VENUES, change, fmt, rounded


_WINDOWS = {"mid_10s_bps": 10_000, "mid_1m_bps": 60_000}
_MATCH_MS = 15_000
HORIZONS_MS = (5_000, 15_000, 60_000)


def _books(market, base=None):
    data = {}
    for name in VENUES:
        venue = market.venues[name]
        stamp, mid = venue.stamps["book"], venue.depth.mid
        data[name] = dict(recv_ms=stamp.recv, exchange_ms=stamp.exchange, mid=fmt(mid))
        if base is not None:
            data[name]["change_bps"] = rounded(100 * change(mid, base[name]))
    return data


@dataclass
class _Episode:
    event_id: str
    direction: int
    reason: str
    venue: str
    recv: int
    exchange: int
    full_window: bool
    base: dict
    paired: bool = False
    sample: int = 0

    def record(self, kind, market, **fields):
        return dict(
            kind=kind,
            event_id=self.event_id,
            seq=market.seq,
            recv_ms=market.now,
            direction=self.direction,
            reason=self.reason,
            **fields,
        )


class LeadLag:
    """Pass each accepted row immediately after Market.step, before filtering hits.

    One episode per direction per 15 seconds, including its endpoint. Only match
    the peer's first same-window, same-direction crossing. These are threshold
    times, not a claim about causality or synchronized exchange clocks.
    """

    def __init__(self):
        self._open = []
        self._until = {}
        self._expires = 0

    def observe(self, market, row, hits):
        now, kind = market.now, row["kind"]
        records = []
        if self._open:
            gap = (
                kind == "gap"
                and row["payload"]["active"]
                and row["payload"]["stream"] in ("all", "book")
            )
            # Inspect the prior expiry even on the first new quote after a silent gap.
            if gap or now > self._expires:
                missing = "book_gap" if gap else "book_stale"
                records.extend(e.record("gap", market, missing=missing) for e in self._open)
                self._open.clear()
        if kind not in ("book", "clock") or not (self._open or hits):
            return records
        with localcontext(CONTEXT):
            aligned = market.spread(now) is not None
            if aligned and kind == "book":
                # Prefer the fast edge if both windows cross on the same update.
                for reason in _WINDOWS:
                    for hit in hits:
                        if hit["reason"] == reason and hit["venue"] == row["venue"]:
                            self._edge(market, hit, records)
            if self._open:
                self._expires = min(
                    market.venues[v].stamps["book"].at + market.policy.book_ms for v in VENUES
                )
                self._samples(market, aligned, records)
        return records

    def _edge(self, market, hit, records):
        venue, reason = hit["venue"], hit["reason"]
        value = Decimal(hit["observed"])
        if not value:
            return
        direction = 1 if value > 0 else -1
        now = market.now
        exchange = market.venues[venue].stamps["book"].exchange
        # An old reference can stretch a nominal 10 s move far past 10 s
        # on a sparse connection. Keep it inspectable, out of timing averages.
        full = 0 <= hit["span_ms"] - _WINDOWS[reason] <= market.policy.pair_skew_ms
        fields = dict(
            venue=venue,
            exchange_ms=exchange,
            observed_bps=hit["observed"],
            threshold_bps=hit["threshold"],
            span_ms=hit["span_ms"],
        )
        if now <= self._until.get(direction, -1):
            for item in reversed(self._open):
                if item.direction != direction or now - item.recv > _MATCH_MS:
                    continue
                if not item.paired and venue != item.venue and reason == item.reason:
                    item.paired = True
                    sign = 1 if venue == "hl" else -1
                    records.append(
                        item.record(
                            "pair",
                            market,
                            **fields,
                            full_window=item.full_window and full,
                            hl_minus_binance_recv_ms=sign * (now - item.recv),
                            hl_minus_binance_exchange_ms=sign * (exchange - item.exchange),
                        )
                    )
                break
            return
        base = {v: market.venues[v].depth.mid for v in VENUES}
        item = _Episode(
            f"{market.seq}:{direction}", direction, reason, venue, now, exchange, full, base
        )
        self._open.append(item)
        self._until[direction] = now + _MATCH_MS
        records.append(item.record("start", market, **fields, full_window=full, **_books(market)))

    def _samples(self, market, aligned, records):
        # Use the first aligned pair *both received* at or after the target.
        # Bound lateness so a later recovery is never backdated to an earlier cut.
        slack = min(1500, market.policy.pair_skew_ms)
        oldest = min(market.venues[v].stamps["book"].recv for v in VENUES)
        active = []
        for item in self._open:
            while item.sample < len(HORIZONS_MS):
                horizon = HORIZONS_MS[item.sample]
                due = item.recv + horizon
                if market.now > due + slack:
                    data = {"missing": "no_aligned_books"}
                elif not aligned or oldest < due:
                    break
                else:
                    data = _books(market, item.base)
                records.append(
                    item.record(
                        "sample",
                        market,
                        horizon_ms=horizon,
                        elapsed_ms=market.now - item.recv,
                        paired=item.paired,
                        **data,
                    )
                )
                item.sample += 1
            if item.sample < len(HORIZONS_MS):
                active.append(item)
        self._open = active
