"""Confirm a Binance price shock from contemporaneous, independent observations.

Paper-only projection. Market.step and the public archive keep their original
raw observations, including jumps which are too weak to interrupt a decision.
"""

from decimal import localcontext

from fly.precision import CONTEXT, decimal
from .model import rounded
from .reviews import sign


def _swing(venue, stamp):
    # The ordinary price detector also reports warm-up edges. A reference
    # wake needs a full, continuous window and a reasonably close baseline.
    for move in (venue.detector.fast, venue.detector.slow):
        span = stamp.recv - move.samples[0][0]
        if not move.span <= span <= move.span + venue.policy.pair_skew_ms:
            continue
        bps = move.pct * 100
        if abs(bps) >= move.threshold:
            # If a sharp reversal and a longer, opposite move overlap, test
            # only the newest horizon. Never send both directions for one book.
            return sign(bps), move, span, bps


def _confirmation(venue, now, book, direction):
    policy = venue.policy
    # A falling midpoint must lose *bid* depth. Disappearing asks alone
    # cannot corroborate a sell-off. Depth.losses requires five levels.
    losses = venue.depth.losses(book.recv)
    depth = losses[0 if direction < 0 else 1] if losses else None
    details = {}
    if depth is not None and depth >= decimal(policy.depth_loss_pct):
        details["depth_loss_pct"] = rounded(depth)

    trade = venue.stamps.get("trade")
    if (
        trade
        and venue.fresh("trade", now)
        and 0 <= now - trade.exchange <= policy.pair_skew_ms
        and abs(book.exchange - trade.exchange) <= policy.pair_skew_ms
        and abs(book.recv - trade.recv) <= policy.pair_skew_ms
    ):
        # Use the latest observed trade cutoff. Do not advance the market's
        # shared rolling windows while testing a reference notification.
        multiple = venue.flow.relative_volume(trade.recv)
        minute = venue.flow.total[60]
        if multiple is not None and multiple >= decimal(policy.volume_multiple) and minute.qty:
            imbalance = 100 * (minute.buy - minute.sell) / minute.qty
            if direction * imbalance >= decimal(policy.flow_imbalance_pct):
                details.update(
                    volume_multiple=rounded(multiple),
                    flow_imbalance_pct=rounded(imbalance),
                    trade_exchange_ms=trade.exchange,
                    trade_recv_ms=trade.recv,
                )
    if details:
        depth_ok, flow_ok = "depth_loss_pct" in details, "volume_multiple" in details
        details["evidence"] = "both" if depth_ok and flow_ok else "depth" if depth_ok else "flow"
    return details


class BinanceSignal:
    """Observe accepted rows just after Market.step, including trade-first bursts."""

    def __init__(self):
        self._source = None
        self._active = None
        self._last = {}

    def observe(self, market, row):
        if row["venue"] != "binance" or row["kind"] not in ("book", "trade"):
            return None
        venue = market.venues["binance"]
        now = row["recv_ms"]
        # Venue.reset replaces the price detector on gaps and silent stalls.
        # The same identity check covers a cold market after runtime recovery.
        fast = venue.detector.fast
        if self._source is not fast:
            self._source = fast
            self._active = None
            self._last.clear()
        if not venue.fresh("book", now):
            return None
        book = venue.stamps["book"]
        if not 0 <= now - book.exchange <= venue.policy.pair_skew_ms:
            return None
        with localcontext(CONTEXT):
            swing = _swing(venue, book)
            if not swing:
                self._active = None
                return None
            side, move, span, bps = swing
            if self._active == side:
                return None
            self._active = None
            evidence = _confirmation(venue, now, book, side)
            if not evidence:
                return None
            # One alert for a sustained move across both windows. A brief
            # recrossing during the same 10s window cannot queue a later wake.
            self._active = side
            if side in self._last and now - self._last[side] < fast.span:
                return None
            self._last[side] = now
            return dict(
                reason="binance_shock",
                venue="binance",
                seq=market.seq,
                recv_ms=now,
                exchange_ms=book.exchange,
                book_recv_ms=book.recv,
                observed=rounded(bps),
                threshold=rounded(move.threshold),
                window_ms=move.span,
                span_ms=span,
                **evidence,
            )
