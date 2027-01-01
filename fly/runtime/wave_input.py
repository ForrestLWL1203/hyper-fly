"""Optional receipt-time projection for existing plan requests. Never schedules work."""

from fly import diagnostics
from fly.decision.wave_evidence import packet
from fly.market.candles import HOUR
from fly.market.waves import VERSION, WaveBook, may_change
from fly.model import check


class WaveInput:
    """A cold feed rebuilds facts from new receipts. Locked cards live in the mandate."""

    def __init__(self):
        self.book = WaveBook()
        self.error = False
        self._failed_hour = None

    def _failed(self, exc, now):
        # Do not keep a partial revision, expose exception text, or request a retry.
        self.book = WaveBook()
        self.error = True
        self._failed_hour = now // HOUR
        diagnostics.failure("WAVE_PROJECTION_GAP", exc, throttle=True)

    def observe(self, market, row, rejection):
        try:
            # A broken projection must not rebuild hundreds of candles for
            # every book tick. Retry at a new hour or on a fresh history seed.
            if (self.error and self._failed_hour == market.now // HOUR and
                    (rejection or row["venue"] != "hl" or row["kind"] != "seed")):
                return
            if may_change(row, rejection, self.book):
                self.book.project(market)
                self.error = False
        except Exception as exc:
            self._failed(exc, market.now)

    def capture(self, mode, market, cut):
        now = cut["as_of_ms"]
        audit = dict(mode=mode, status="ERROR", version=VERSION, as_of_ms=now, cursor=market.seq)
        try:
            check(market.seq == cut["through_cursor"], "WAVE_CURSOR_MISMATCH")
            if self.error:
                return audit
            if self.book.cursor < market.seq:
                self.book.project(market)
            snapshot = (self.book.snapshot() if market.now == now
                        else self.book.snapshot_at(market, now))
            card = packet(snapshot, cut["snapshot_id"], now)
            audit["coverage"] = {tf: {"count": f["diagnostics"]["continuous_count"],
                                      "missing_latest": f["diagnostics"]["missing_latest"]}
                                 for tf, f in snapshot["frames"].items()}
            audit.update(snapshot_id=snapshot["id"], status="AVAILABLE" if card else "UNKNOWN")
            if card:
                audit["packet"] = card
        except Exception as exc:
            self._failed(exc, now)
        return audit
