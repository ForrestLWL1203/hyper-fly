"""Paper liquidation lock. Observe HL only, with no order or wake authority."""

from base64 import b64decode, b64encode
from collections import deque
from decimal import Decimal, ROUND_CEILING, localcontext
from struct import Struct
import zlib

from fly.model import CURRENT_POSITION_POLICY, check, integer
from fly.orders import Plan, build_orders
from fly.precision import CONTEXT, lot, quantize_perp_price
from fly.risk import assess


WINDOW_MS = 5 * 60_000
MIN_PAUSE_MS = 30 * 60_000
HISTORY_MS = 24 * 60 * 60_000
MAX_SAMPLES = HISTORY_MS // WINDOW_MS
MIN_SAMPLES = 12
PROBE_USD = Decimal(1000)
_STREAMS = ("book", "mark", "trade")
_SHOCKS = {"mid_10s_bps", "mid_1m_bps"}
_ROW = Struct(">Q4I")  # closed through (exclusive), four 0.00001 bp measurements
_SCALE = 100_000


def _encode(history):
    # Cache one string per completed interval. Repacking hundreds of rows on
    # every high-frequency ledger commit would dominate the cost of observation.
    raw = b"".join(_ROW.pack(*row) for row in history)
    return b64encode(zlib.compress(raw, 1)).decode("ascii") if raw else ""


def _decode(text):
    if not text:
        return []
    error = "INVALID_COOLDOWN_HISTORY"
    try:
        codec = zlib.decompressobj()
        size = MAX_SAMPLES * _ROW.size
        raw = codec.decompress(b64decode(text, validate=True), size + 1)
        check(
            codec.eof and not codec.unused_data and len(raw) <= size and len(raw) % _ROW.size == 0, error
        )
    except (ValueError, TypeError, zlib.error):
        raise ValueError(error) from None
    rows = list(_ROW.iter_unpack(raw))
    check(all(a[0] + WINDOW_MS <= b[0] for a, b in zip(rows, rows[1:])), error)
    return rows


def _scaled(bps):
    # Out-of-range observations cannot be certified healthy.
    return min(2**32, int(round(bps * _SCALE)))


def _metrics(values):
    if values is not None:
        fields = ("mark_range", "spread", "buy_impact", "sell_impact")
        with localcontext(CONTEXT):
            return {key: format(Decimal(n) / _SCALE, "f") for key, n in zip(fields, values)}


def _costs(depth):
    """Worst observable spread and both $1,000 taker impacts against the same mid."""
    size = PROBE_USD / depth.mid
    spread = _scaled(depth.spread)
    if min(depth.book.bids[0][1], depth.book.asks[0][1]) >= size:
        half = _scaled(depth.spread / 2)
        return spread, half, half
    impacts = []
    for side in ("BUY", "SELL"):
        quote = depth.quote(side, size)
        if quote["remaining_btc"]:
            return None
        impacts.append(_scaled(Decimal(quote["impact_bps"])))
    return spread, *impacts


def _can_open(state):
    """A read-only minimum-size trial, using the actual order, budget and tier rules."""
    if (
        state.mode != "RUNNING"
        or state.frozen
        or state.band != "NORMAL"
        or state.account.cash <= 0
        or not state.fresh("Book")
        or not state.fresh("Mark")
        or "Trade" in state.gaps
    ):
        return False
    cfg = state.config
    step = lot(cfg.sz_decimals)
    for direction, levels in (("LONG", state.book.asks), ("SHORT", state.book.bids)):
        best = next((p for p, q in levels if q), None)
        if not best:
            continue
        try:
            # Round an IOC limit outward, then let build_orders normalize it.
            price = quantize_perp_price(best, cfg.sz_decimals, is_buy=direction == "SHORT")
            units = (cfg.min_notional / price / step).to_integral_value(rounding=ROUND_CEILING)
            cmd = dict(
                action="OPEN",
                command_id="trial",
                decision_id="trial",
                direction=direction,
                execution="IOC",
                qty=units * step,
                limit_px=price,
                valid_until_ms=state.now + cfg.order_latency_ms + 1,
                plan=dict(allow_adverse_add=False, max_added_qty="0"),
            )
            if cfg.strategy:
                long = direction == "LONG"
                bound = min(best, state.mark) if long else max(best, state.mark)
                probe = bound - step if long else bound + step
                cmd.update(position_policy=CURRENT_POSITION_POLICY, leverage=cfg.contract_leverage)
                cmd["plan"] = dict(
                    stop_mark_px=quantize_perp_price(probe, cfg.sz_decimals, is_buy=long),
                )
            plan = Plan.open(cmd, cfg, state.account.cash)
            orders = build_orders(cmd, cfg, plan, state.now)
            if assess(state.account, cfg, plan, state.mark, orders).approved:
                return True
        except ValueError:
            continue
    return False


class Cooldown:
    """At most one live window and 288 completed, nonoverlapping HL windows.

    Only update() after a ledger commit can establish settlement or lift the
    lock. A process restart never carries forward partial or passing windows.
    """

    def __init__(self, saved=None, *, stale_ms=None):
        self.stale_ms = stale_ms
        self._history = deque(maxlen=MAX_SAMPLES)
        self._packed = ""
        self.triggered_ms = self.settled_ms = None
        self.baseline = self.source = self.reason = None
        self.dirty = False
        self._last = None
        self._last_book = self._cost = None
        self.observation = None
        self.passed = 0
        self.interrupt()
        if saved is not None:
            check(saved["version"] == 1, "INVALID_COOLDOWN_VERSION")
            self._packed = saved["history"]
            self._history.extend(_decode(self._packed))
            self.triggered_ms = saved["triggered_ms"]
            self.settled_ms = saved["settled_ms"]
            self.reason = saved["reason"]
            self.source = saved["source"]
            if self.blocked:
                integer(self.triggered_ms)
                if self.settled_ms is not None:
                    integer(self.settled_ms, minimum=self.triggered_ms)
            if saved["baseline"] is not None:
                self.baseline = tuple(integer(x) for x in saved["baseline"])
                check(
                    self.blocked
                    and len(self.baseline) == 4
                    and self.source in ("prior", "supplemented"),
                    "INVALID_COOLDOWN_BASELINE",
                )

    @property
    def blocked(self):
        return self.triggered_ms is not None

    @property
    def baseline_bps(self):
        return _metrics(self.baseline)

    def script_checkpoint(self):
        # A split of one immutable replay is not an outage. No book or
        # authorization is persisted. Live sessions must always interrupt().
        if self._start is not None:
            return dict(
                start=self._start,
                low=self._low,
                high=self._high,
                worst=self._worst,
                sample=self._sample,
                valid_until=self._valid_until,
                quoted_until=self._quoted_until,
                passed=self.passed,
            )

    def restore_script(self, saved):
        self._start = saved["start"]
        self._low, self._high = saved["low"], saved["high"]
        self._worst = saved["worst"]
        self._sample = saved["sample"]
        self._cost = self._sample[1]
        self._valid_until, self._quoted_until = saved["valid_until"], saved["quoted_until"]
        self.passed = saved["passed"]

    def checkpoint(self):
        self.dirty = False
        return dict(
            version=1,
            history=self._packed,
            triggered_ms=self.triggered_ms,
            settled_ms=self.settled_ms,
            baseline=list(self.baseline) if self.baseline is not None else None,
            source=self.source,
            reason=self.reason,
        )

    def interrupt(self):
        """Forget all continuity evidence. Keep the independent lock and frozen reference."""
        if self.passed:
            self.dirty = True
        self.passed = 0
        self._start = self._valid_until = self._sample = None
        self._quoted_until = None
        self._ready = False

    def _prune(self, now):
        while self._history and self._history[0][0] - WINDOW_MS < now - HISTORY_MS:
            self._history.popleft()

    def _freeze(self, source):
        if len(self._history) >= MIN_SAMPLES:
            # Nearest-rank P90 of each measure, never adapted during recovery.
            idx = (9 * len(self._history) - 1) // 10
            self.baseline = tuple(sorted(c)[idx] for c in list(zip(*self._history))[1:])
            self.source = source

    def _complete(self, end):
        row = (_scaled((self._high - self._low) * 10000 / self._low), *self._worst)
        threshold = self.baseline
        self.dirty = True
        if max(row) >= 2**32:
            self.passed = 0
        elif self.baseline is not None:
            good = all(x <= limit for x, limit in zip(row, self.baseline))
            self.passed = min(2, self.passed + 1) if good else 0
        else:
            self._prune(end)
            self._history.append((end, *row))
            self._packed = _encode(self._history)
            if self.blocked:
                self._freeze("supplemented")
        if self.blocked:
            self.observation = dict(
                end_ms=end,
                metrics_bps=_metrics(row),
                threshold_bps=_metrics(threshold),
                reference_windows=len(self._history),
                passed=self.passed,
            )

    def _begin(self, now, sample):
        self._start = now
        self._low = self._high = sample[0]
        self._worst = sample[1]

    def observe(self, market, now, *, hits=(), facts=()):
        """Sample the existing live view, before the flat-account feed is thinned."""
        self.observation = None
        self._last = now
        self._ready = False
        hl = market.venues["hl"]
        if (
            any(h.get("venue", "hl") == "hl" and h["reason"] in _SHOCKS for h in hits)
            or _SHOCKS.intersection(hl.detector.edge.active)
            or any(
                k == "Gap" and p["active"] and p["stream"] in ("Book", "Mark", "Trade")
                for _, k, p, _ in facts
            )
            or not all(hl.fresh(field, now) for field in _STREAMS)
        ):
            self.interrupt()
            return

        def deadline(field):
            ttl = hl.ttl(field)
            # A long replay TTL cannot certify a whole empty five-minute bin.
            return hl.stamps[field].at + min(ttl, self.stale_ms or ttl, WINDOW_MS - 1)

        book_expiry = deadline("book")
        expiry = min(book_expiry, deadline("trade"), deadline("mark"))
        if expiry < now or (self._valid_until is not None and self._valid_until < now):
            self.interrupt()
            if expiry < now:
                return
        # A crossing trade invalidates the execution book until its replacement.
        # Never sample its consumed liquidity or use it to extend the previous TTL.
        with localcontext(CONTEXT):
            mark = hl.ctx["mark"]
            if hl.can_quote(now):
                if hl.depth.book is not self._last_book:
                    self._last_book = hl.depth.book
                    self._cost = _costs(hl.depth)
                if self._cost is None or max(self._cost) >= 2**32:
                    self.interrupt()
                    return
                self._quoted_until = book_expiry
                self._ready = True
            elif self._start is None:
                return
            self._valid_until = min(expiry, self._quoted_until)
            sample = mark, self._cost
            if self.blocked and self.settled_ms is None:
                self._sample = sample
                return
            if self._start is None:
                self._begin(now, sample)
            elif now >= self._start + WINDOW_MS:
                end = self._start + WINDOW_MS
                self._complete(end)
                self._begin(end, self._sample if now > end else sample)
            self._sample = sample
            self._low, self._high = min(self._low, mark), max(self._high, mark)
            self._worst = tuple(max(a, b) for a, b in zip(self._worst, self._cost))
            if self.passed:
                current = (_scaled((self._high - self._low) * 10000 / self._low), *self._worst)
                if any(x > limit for x, limit in zip(current, self.baseline)):
                    self.dirty = True
                    self.passed = 0
                elif self._ready and self._last_check_due(now):
                    self.dirty = True

    def _last_check_due(self, now):
        return (
            self.passed == 2
            and self.reason in ("COOLDOWN", "OBSERVING")
            and now >= self.settled_ms + MIN_PAUSE_MS
        )

    def update(self, state, records):
        """Process authoritative ledger transitions. True only on a new release."""
        now = state.now
        self.stale_ms = state.config.stale_ms
        triggered = any(r["kind"] == "LIQUIDATION_TRIGGERED" for r in records)
        if triggered and self.settled_ms is not None:
            # Even if a late fill was liquidated within this same batch, the
            # previous settlement cannot authorize an immediate reopening.
            self.interrupt()
            self.triggered_ms = now
            self.settled_ms = None
            self.dirty = True
        if not self.blocked and (triggered or (state.plan and state.plan.exit_reason == "LIQUIDATION")):
            self.triggered_ms = now
            self._prune(now)
            self._packed = _encode(self._history)
            self._freeze("prior")
            self._start = None
            self.dirty = True
        if not self.blocked:
            return False
        if state.account.qty or state.plan or state.receipts or state.live():
            if self.settled_ms is not None:
                self.interrupt()
                self.settled_ms = None
            self.reason = "SETTLING"
            return False
        if self.settled_ms is None:
            self.settled_ms = now
            self.dirty = True
            if self._ready and self._last == now:
                self._begin(now, self._sample)
        if now < self.settled_ms + MIN_PAUSE_MS:
            self.reason = "COOLDOWN"
        elif self.baseline is None:
            self.reason = "BASELINE_WARMUP"
        elif self.passed < 2 or self._last != now or not self._ready:
            self.reason = "OBSERVING"
        else:
            with localcontext(CONTEXT):
                if not _can_open(state):
                    self.reason = "ACCOUNT_LIMIT"
                    return False
            self.triggered_ms = self.settled_ms = self.baseline = self.source = self.reason = None
            self._start = None
            self.passed = 0
            self.dirty = True
            return True
        return False

    def note(self, now):
        if not self.blocked:
            return None
        if self.settled_ms is None:
            detail = "等待仓位、委托和回执结清"
        elif now < self.settled_ms + MIN_PAUSE_MS:
            seconds = (self.settled_ms + MIN_PAUSE_MS - now + 999) // 1000
            detail = f"最少还需观察{seconds}秒"
        elif self.baseline is None:
            detail = f"补充健康盘口基线{len(self._history)}/{MIN_SAMPLES}"
        elif self.reason == "ACCOUNT_LIMIT":
            detail = "账户状态、保证金或最小仓位条件未通过"
        else:
            detail = f"连续健康5分钟窗口{self.passed}/2"
        return f"强平后禁止增险，{detail}。仅在允许范围内保护、减仓或退出。"
