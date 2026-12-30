"""Bounded receipt-time book and public trade observations, independent of orders."""

from collections import deque
from dataclasses import dataclass, replace
from decimal import Decimal as D
from fly.matching import match_ioc
from fly.precision import ZERO, positive
from fly.model import check
from .model import WINDOWS, change, rounded


@dataclass
class Totals:
    buy: D = ZERO
    sell: D = ZERO
    qty: D = ZERO
    usd: D = ZERO
    buy_quote: D = ZERO
    count: int = 0
    max_print: D = ZERO

    def add(self, side, px, size):
        usd = px * size
        if side == "BUY":
            self.buy += size
            self.buy_quote += usd
        else:
            self.sell += size
        self.qty += size
        self.usd += usd
        self.count += 1
        self.max_print = max(self.max_print, usd)

    def merge(self, b, sign=1):
        self.buy += sign * b.buy
        self.sell += sign * b.sell
        self.qty += sign * b.qty
        self.usd += sign * b.usd
        self.buy_quote += sign * b.buy_quote
        self.count += sign * b.count

    def summary(self):
        return dict(
            buy_btc=self.buy,
            sell_btc=self.sell,
            cvd_btc=self.buy - self.sell,
            quote_volume=self.usd,
            buy_quote=self.buy_quote,
            sell_quote=self.usd - self.buy_quote,
            net_quote=self.buy_quote * 2 - self.usd,
            prints=self.count,
            vwap=rounded(self.usd / self.qty) if self.qty else None,
            buy_pct=rounded(100 * self.buy / self.qty) if self.qty else None,
        )


class Flow:
    """Last N second buckets including the current partial second. No synthetic fills."""

    def __init__(self):
        self.samples = {width: deque() for width in WINDOWS}
        self.total = {width: Totals() for width in WINDOWS}
        self.current = None
        self.started = None
        self.cvd = ZERO
        self.last = None

    def advance(self, now):
        sec = now // 1000
        for width, q in self.samples.items():
            while q and q[0][0] <= sec - width:
                self.total[width].merge(q.popleft()[1], -1)

    def observed(self, width, now):
        """Read a rolling bucket without shifting the last trade's evidence cutoff."""
        cutoff = now // 1000 - width
        result = replace(self.total[width])
        for sec, part in self.samples[width]:
            if sec > cutoff:
                break
            result.merge(part, -1)
        return result

    def add(self, now, px, qty, side):
        self.advance(now)
        if self.started is None:
            self.started = now
        sec = now // 1000
        if self.current is None or self.current[0] != sec:
            self.current = (sec, Totals())
            for q in self.samples.values():
                q.append(self.current)
        self.current[1].add(side, px, qty)
        for bucket in self.total.values():
            bucket.add(side, px, qty)
        self.cvd += qty if side == "BUY" else -qty
        self.last = px

    def relative_volume(self, now, totals=None):
        # Prior fourteen minutes exclude the observed minute.
        if self.started is None or now - self.started < 900000:
            return None
        total = self.total if totals is None else totals
        recent = total[60].usd
        prev = total[900].usd - recent
        return 14 * recent / prev if prev else None

    def snapshot(self, now):
        # Project against the requested cutoff without advancing live buckets.
        windows = {}
        totals = {}
        for w, q in self.samples.items():
            t = totals[w] = Totals()
            maximum = None
            for sec, part in reversed(q):
                if sec <= now // 1000 - w:
                    break
                t.merge(part)
                maximum = part.max_print if maximum is None else max(maximum, part.max_print)
            windows[str(w)] = {
                **t.summary(),
                "max_print_quote": maximum,
                "full_history": self.started is not None and now - self.started >= w * 1000,
            }
        return dict(
            since_ms=self.started,
            last_px=self.last,
            cvd_btc=self.cvd,
            volume_1m_vs_prev_14m=rounded(self.relative_volume(now, totals)),
            seconds=windows,
        )


def depth(book, mid, bands=(1, 5, 10, 25, 50, 100)):
    out = {}
    for bps in bands:
        data = {}
        for name, sign in (("bids", -1), ("asks", 1)):
            levels = getattr(book, name)
            bound = mid * (1 + D(sign * bps) / 10000)
            covered = (levels[-1][0] - bound) * sign >= 0
            visible = sum((px * q for px, q in levels if (px - bound) * sign <= 0), ZERO)
            data[name] = {"visible_quote": visible, "complete": covered}
        bid, ask = data["bids"], data["asks"]
        data["bid_ask_ratio"] = (
            rounded(bid["visible_quote"] / ask["visible_quote"])
            if (bid["complete"] and ask["complete"] and ask["visible_quote"])
            else None
        )
        out[str(bps)] = data
    return out


class Depth:
    def __init__(self):
        self.book = None
        self.mid = None
        self.spread = None
        self.top = None
        self.history = deque()
        self.since = {}

    def add(self, book, now):
        self.book = book
        bid, ask = book.bids[0][0], book.asks[0][0]
        self.mid = (bid + ask) / 2
        self.spread = (ask - bid) * 10000 / self.mid
        self.since = {
            (side, px): self.since.get((side, px), now)
            for side in ("bids", "asks")
            for px, _ in getattr(book, side)
        }
        self.top = tuple(sum((px * q for px, q in rows[:5]), ZERO) for rows in (book.bids, book.asks))
        if len(book.bids) < 5 or len(book.asks) < 5:
            self.history.clear()
        elif not self.history or now // 1000 != self.history[-1][0] // 1000:
            self.history.append((now, self.top))
        while self.history and now - self.history[0][0] > 61000:
            self.history.popleft()

    def reference(self, now, span):
        if not self.history or now - self.history[0][0] < span:
            return None
        return next(
            (top for t, top in reversed(self.history) if t <= now - span and t >= now - span - 3000),
            None,
        )

    def losses(self, now):
        ref = self.reference(now, 10000)
        if ref:
            return [-change(cur, base) for cur, base in zip(self.top, ref)]

    def snapshot(self, now):
        book = self.book
        data = dict(
            book_id=book.book_id,
            bid=book.bids[0][0],
            ask=book.asks[0][0],
            mid=self.mid,
            spread_bps=rounded(self.spread),
            bands_bps=depth(book, self.mid),
        )
        for i, name in enumerate(("bids", "asks")):
            levels = getattr(book, name)
            px, q = max(levels, key=lambda level: level[0] * level[1])
            stats = {
                "levels": len(levels),
                "furthest_px": levels[-1][0],
                "largest_visible": {"px": px, "qty": q, "visible_since_ms": self.since[(name, px)]},
                "top5_quote": self.top[i] if len(levels) >= 5 else None,
            }
            for ms in (10000, 60000):
                ref = self.reference(now, ms)
                stats[f"top5_change_{ms // 1000}s_pct"] = (
                    rounded(change(self.top[i], ref[i])) if ref else None
                )
            if self.history:
                low = min(t[i] for _, t in self.history)
                stats["top5_low_quote"] = min(low, self.top[i])
                stats["top5_rebound_pct"] = rounded(change(self.top[i], stats["top5_low_quote"]))
            data[name] = stats
        return data

    def quote(self, side, qty, limit_px=None):
        check(self.book is not None and side in ("BUY", "SELL"), "QUOTE_UNAVAILABLE")
        size = positive(qty)
        sign = 1 if side == "BUY" else -1
        levels = self.book.asks if sign == 1 else self.book.bids
        limit = positive(limit_px) if limit_px is not None else levels[-1][0]
        fills = match_ioc(self.book, sign, size, limit, consume=False)
        done = sum((q for _, q in fills), ZERO)
        vwap = sum((p * q for p, q in fills), ZERO) / done if done else None
        return dict(
            book_id=self.book.book_id,
            side=side,
            qty=size,
            filled_btc=done,
            remaining_btc=size - done,
            average_px=rounded(vwap),
            levels=len(fills),
            mid=self.mid,
            impact_bps=rounded(sign * change(vwap, self.mid) * 100) if done else None,
        )
