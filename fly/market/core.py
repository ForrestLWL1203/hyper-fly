"""Deterministic market projections. Only receipt order establishes visibility."""

from collections import Counter, deque
from copy import deepcopy
from dataclasses import dataclass
from decimal import localcontext

from fly.model import check, integer
from fly.precision import CONTEXT, ZERO, decimal
from .candles import Candles
from .micro import Depth, Flow
from .model import FRAME_TIMEOUT, Policy, SCHEMA, STREAMS, SYMBOLS, VENUES, change, digest, rounded, validate
from .reviews import Detector, Edge, Watch, sign


@dataclass(frozen=True)
class Stamp:
    recv: int
    exchange: int | None

    @property
    def at(self):
        return self.recv if self.exchange is None else min(self.exchange, self.recv)

    def describe(self, now, ttl):
        return {
            "status": "ok" if now - self.at <= ttl else "stale",
            "age_ms": now - self.at,
            "recv_ms": self.recv,
            "exchange_ms": self.exchange,
            "lag_ms": None if self.exchange is None else self.recv - self.exchange,
        }


class Venue:
    def __init__(self, name, policy):
        self.name = name
        self.policy = policy
        self.depth = Depth()
        self.book_used = False
        self.flow = Flow()
        self.last_flow_frame = None
        self.flow_reset_reason = "cold_start"
        # Only a paper session knows the configured execution lot.
        self.trade_lot = None
        self.candles = Candles()
        self.detector = Detector(policy)
        self.stamps = {}
        self.ctx = {}
        self.interest = deque()
        self.gaps = {}
        self.last_exchange = {}
        self.floor = {}
        self.seen = {}
        self.expiry = deque()
        self.settled = {}
        self.last_settlement = None

    def stream(self, field):
        if field in ("book", "trade", "oi", "history", "settlement"):
            return field
        return "context"

    def ttl(self, field):
        if field in ("history", "settlement"):
            return 2**63
        return getattr(self.policy, self.stream(field) + "_ms")

    def fresh(self, field, t):
        return (
            self.stream(field) not in self.gaps
            and field in self.stamps
            and t - self.stamps[field].at <= self.ttl(field)
        )

    def can_quote(self, t):
        return self.fresh("book", t) and not self.book_used

    def flow_connected(self, t):
        if self.policy.legacy_flow:
            return self.fresh("trade", t)
        return (self.last_flow_frame is not None and t - self.last_flow_frame <= FRAME_TIMEOUT * 1000
                and self.flow.started is not None and "trade" not in self.gaps)

    def flow_ready(self, t, seconds=300):
        """Same coverage and nonempty bucket test as the decision snapshot, in O(1)."""
        samples = self.flow.samples[seconds]
        return (self.flow_connected(t) and "trade" in self.stamps
                and t - self.flow.started >= seconds * 1000
                and bool(samples) and samples[-1][0] > t // 1000 - seconds)

    def _interrupt_flow(self, reason):
        # Keep observed partial totals. No complete window or relative-volume
        # baseline may span a missing print or unobserved transport interval.
        self.flow.started = None
        self.flow_reset_reason = reason
        for key in ("volume_1m_multiple", "flow_1m_imbalance_pct"):
            self.detector.edge.active.pop(key, None)

    def status(self, field, t):
        stream = self.stream(field)
        if stream in self.gaps:
            return {"status": "gap", **self.gaps[stream]}
        if field not in self.stamps:
            return {"status": "unknown"}
        return self.stamps[field].describe(t, self.ttl(field))

    def reset(self, stream, t):
        for field in list(self.stamps):
            if self.stream(field) == stream:
                del self.stamps[field]
                self.ctx.pop(field, None)
        if stream == "book":
            self.depth = Depth()
            self.detector.reset_book()
        elif stream == "trade":
            self.flow = Flow()
            self.last_flow_frame = None
            self.flow_reset_reason = "explicit_gap"
            self.candles.gap(t)
            self.detector.trends = {}
            self.detector.minute = None
            for key in ("volume_1m_multiple", "flow_1m_imbalance_pct", "path_1h_bps", "path_4h_bps"):
                self.detector.edge.active.pop(key, None)
        elif stream == "oi":
            self.interest.clear()
            self.detector.edge.active.pop("oi_5m_bps", None)

    def gap(self, p, t):
        stream = p["stream"]
        targets = STREAMS if stream == "all" else (stream,)
        if stream == "context" and self.name == "hl":
            targets = ("context", "oi")
        for key in targets:
            if p["active"]:
                self.gaps[key] = {"since_ms": t, "reason": p["reason"]}
                self.floor[key] = t
                self.reset(key, t)
            else:
                self.gaps.pop(key, None)

    def reject(self, row):
        kind, p, t, x = row["kind"], row["payload"], row["recv_ms"], row.get("exchange_ms")
        if kind == "gap" or kind == "seed":
            return None
        if kind == "settlement":
            key = p["settlement_ms"]
            if key in self.settled:
                return "duplicate" if self.settled[key] == p else "conflict"
            self.settled[key] = p
            return None
        streams = {self.stream(k) for k in p} if kind == "context" else {kind}
        if streams.intersection(self.gaps):
            return "during_gap"
        identity = None
        if kind == "trade":
            identity = (kind, x if self.name == "hl" else None, p["tid"])
        if kind == "book":
            identity = (kind, p["book_id"])
        if identity:
            # A known retransmission is not a new late/out-of-order print.
            while self.expiry and self.expiry[0][0] < t:
                self.seen.pop(self.expiry.popleft()[1], None)
            if identity in self.seen:
                return "duplicate" if self.seen[identity] == (x, p) else "conflict"
        if x is not None:
            if x > t + (0 if self.name == "hl" else self.policy.max_skew_ms):
                return "future_time"
            if t - x > min(self.ttl(s) for s in streams):
                return "late"
            if any(x < self.floor.get(s, 0) for s in streams):
                return "before_gap"
        fields = p.keys() if kind == "context" else (kind,)
        if x is not None:
            if any(x < self.last_exchange.get(k, 0) for k in fields):
                return "out_of_order"
            for key in fields:
                self.last_exchange[key] = x
        if identity:
            self.seen[identity] = (x, p)
            self.expiry.append(
                (t + max(self.policy.book_ms, self.policy.trade_ms) + self.policy.max_skew_ms, identity)
            )
        # Preserve the public identity even if the execution lot rejects
        # its quantity. A conflicting correction cannot become a fresh fill.
        if kind == "trade" and self.trade_lot is not None and decimal(p["qty"]) % self.trade_lot:
            return "invalid_size"
        return None

    def process(self, row, book):
        p, t, x, kind = row["payload"], row["recv_ms"], row.get("exchange_ms"), row["kind"]
        stamp = Stamp(t, x)
        hits = []
        # HL book, mark and trades share a socket. Binance depth and polled
        # open interest are independent and cannot prove trade-feed continuity.
        if not self.policy.legacy_flow and (
            kind == "trade" or (kind == "book" and self.name == "hl")
            or (kind == "context" and "mark" in p)
        ):
            if self.last_flow_frame is not None and t - self.last_flow_frame > FRAME_TIMEOUT * 1000:
                self._interrupt_flow("socket_timeout")
            self.last_flow_frame = t
        if kind == "gap":
            self.gap(p, t)
        elif kind == "seed":
            self.candles.seed(p, t)
            self.stamps["history"] = stamp
        elif kind == "settlement":
            if not self.last_settlement or p["settlement_ms"] > self.last_settlement["settlement_ms"]:
                self.last_settlement = p
                self.stamps["settlement"] = stamp
        elif kind == "book":
            if "book" in self.stamps and not self.fresh("book", t):
                self.reset("book", t)
            # A slower book can describe the venue while being unsafe for fills.
            # Mirror the paper engine's revalidation watermark after a crossing print.
            floor = self.last_exchange.get("trade", -1)
            self.book_used = self.name == "hl" and (
                x < floor or (self.book_used and x == floor and x < t)
            )
            self.stamps["book"] = stamp
            self.depth.add(book, t)
            hits = self.detector.on_book(self.depth, t)
        elif kind == "trade":
            if self.policy.legacy_flow and "trade" in self.stamps and not self.fresh("trade", t):
                self._interrupt_flow("legacy_silence")
            if self.flow.started is None:
                self.flow.cvd = ZERO
            self.stamps["trade"] = stamp
            px, qty = decimal(p["px"]), decimal(p["qty"])
            if self.name == "hl" and self.fresh("book", t) and x >= self.stamps["book"].at:
                levels = self.depth.book
                if (p["side"] == "BUY" and px >= levels.asks[0][0]) or (
                    p["side"] == "SELL" and px <= levels.bids[0][0]
                ):
                    self.book_used = True
            self.flow.add(t, px, qty, p["side"])
            self.candles.trade(stamp.at, px, qty)
            hits = self.detector.on_trade(self.flow, self.candles, t)
        elif kind == "context":
            if "oi" in p and "oi" in self.stamps and not self.fresh("oi", t):
                self.reset("oi", t)
            for field, v in p.items():
                self.stamps[field] = stamp
                self.ctx[field] = v if field == "next_funding_ms" else decimal(v)
            if "oi" in p:
                if not self.interest or t // 1000 != self.interest[-1][0] // 1000:
                    self.interest.append((t, self.ctx["oi"]))
                while self.interest and self.interest[0][0] < t - 3600000 - self.policy.oi_ms:
                    self.interest.popleft()
                hit = self.detector.on_oi(self.oi_change(t, 300000))
                if hit:
                    hits.append(hit)
        return hits

    def oi_change(self, t, span):
        if self.fresh("oi", t):
            for at, value in reversed(self.interest):
                if at <= t - span:
                    return change(self.ctx["oi"], value) if t - span - at <= self.policy.oi_ms else None

    def metric(self, name, t):
        if name == "oi_change_5m_pct":
            return self.oi_change(t, 300000)
        if name == "mark":
            return self.ctx["mark"] if self.fresh("mark", t) else None
        if name in ("mid", "spread_bps", "change_10s_pct", "change_1m_pct"):
            if not self.fresh("book", t):
                return None
            return {
                "mid": self.depth.mid,
                "spread_bps": self.depth.spread,
                "change_10s_pct": self.detector.fast.pct,
                "change_1m_pct": self.detector.slow.pct,
            }[name]
        if not self.fresh("trade", t):
            return None
        if name == "price":
            return self.flow.last
        if self.flow.started is None or t - self.flow.started < 60000:
            return None
        # A watch may run on a later clock/book, before the next trade.
        # Keep the actual trade cutoff intact for independent Binance alerts.
        window = self.flow.observed(60, t)
        return {
            "volume_1m": window.usd,
            "buy_quote_1m": window.buy_quote,
            "sell_quote_1m": window.usd - window.buy_quote,
            "cvd_1m": window.buy - window.sell,
        }[name]

    def snapshot(self, t):
        health = {
            k: self.status(k, t) for k in ("book", "trade", "mark", "index", "funding", "oi", "history")
        }
        if self.name == "hl":
            health["settlement"] = self.status("settlement", t)
        ctx = {k: v if self.fresh(k, t) else None for k, v in self.ctx.items()}
        if ctx.get("mark") and ctx.get("index"):
            ctx["basis_bps"] = rounded(change(ctx["mark"], ctx["index"]) * 100)
        ctx.update(
            oi_change_5m_pct=rounded(self.oi_change(t, 300000)),
            oi_change_1h_pct=rounded(self.oi_change(t, 3600000)),
        )
        # The first hour after a reconnect has no one-hour OI baseline. Show
        # only the actual span observed on this connection, without seeding
        # any indicator or watch from before the interruption.
        if (self.name == "hl" and not self.policy.legacy_flow and ctx.get("oi") is not None
                and ctx["oi_change_1h_pct"] is None and self.interest):
            at, prior = self.interest[0]
            span = self.stamps["oi"].recv - at
            if prior and 300_000 <= span < 3_600_000:
                ctx.update(oi_span_ms=span, oi_observed_pct=rounded(change(ctx["oi"], prior)))
        flow = self.flow.snapshot(t) if "trade" in self.stamps else None
        if flow and not self.fresh("trade", t):
            # A quiet market can have trusted rolling observations without
            # a current last price. Never make the old price executable.
            flow["last_px"] = None
            if self.flow_connected(t):
                flow["stream_active"] = True
        if flow and not self.flow_connected(t):
            flow["volume_1m_vs_prev_14m"] = None
            for window in flow["seconds"].values():
                window["full_history"] = False
        return dict(
            symbol=SYMBOLS[self.name],
            instrument="perpetual",
            size_unit="BTC",
            quote_unit="USD" if self.name == "hl" else "USDT",
            trade_unit="trade" if self.name == "hl" else "aggregate",
            health=health,
            book=self.depth.snapshot(t) if self.fresh("book", t) else None,
            flow=flow,
            context=ctx,
            settlement=self.last_settlement,
            mid_changes_pct={
                k: rounded(self.metric(k, t)) for k in ("change_10s_pct", "change_1m_pct")
            },
            rolling_paths=self.candles.trends(t),
            candles=self.candles.snapshot(t),
        )


class Market:
    def __init__(self, policy=None):
        self.policy = policy or Policy()
        self.venues = {name: Venue(name, self.policy) for name in VENUES}
        self.watch = Watch()
        self.cross = Edge()
        self.now = self.seq = 0
        self.counts = Counter()

    def spread(self, now=None):
        t = self.now if now is None else now
        hl, bn = self.venues["hl"], self.venues["binance"]
        if (
            hl.fresh("book", t)
            and bn.fresh("book", t)
            and abs(hl.stamps["book"].exchange - bn.stamps["book"].exchange) <= self.policy.pair_skew_ms
        ):
            return change(hl.depth.mid, bn.depth.mid) * 100

    def step(self, row):
        """Return rejection reason (None on success) and candidate review records."""
        with localcontext(CONTEXT):
            book = validate(row)
            check(row.get("seq", self.seq + 1) == self.seq + 1, "SEQUENCE_GAP")
            check(row["recv_ms"] >= self.now, "RECEIVE_TIME_REVERSED")
            self.now = row["recv_ms"]
            self.seq += 1
            v, kind, p = row["venue"], row["kind"], row["payload"]
            self.counts[f"{v}.{kind}"] += 1
            hits = []
            if kind == "watch":
                self.watch.replace(p, self.seq)
            elif v in self.venues:
                venue = self.venues[v]
                reason = venue.reject(row)
                if reason:
                    if (kind == "trade" and not self.policy.legacy_flow
                            and reason not in ("duplicate", "before_gap", "during_gap")):
                        venue._interrupt_flow("rejected_trade")
                    self.counts["ignored." + reason] += 1
                    return reason, []
                hits = venue.process(row, book)
                if kind == "book":
                    bps = self.spread()
                    if bps is not None:
                        level = decimal(self.policy.venue_spread_bps)
                        item = self.cross.hit(
                            "venue_spread_bps", sign(bps) if abs(bps) >= level else 0, bps, level
                        )
                        if item:
                            hits.append(item)
            hits.extend(self.watch.evaluate(self))
            return None, [
                dict(seq=self.seq, recv_ms=self.now, venue=v, **h)
                if "venue" not in h
                else dict(seq=self.seq, recv_ms=self.now, **h)
                for h in hits
            ]

    def quote(self, side, qty, limit_px=None, *, as_of=None):
        now = self.now if as_of is None else integer(as_of)
        check(now >= self.now, "REPLAY_REQUIRED_FOR_EARLIER_CUTOFF")
        check(self.venues["hl"].can_quote(now), "STALE_EXECUTION_BOOK")
        with localcontext(CONTEXT):
            return self.venues["hl"].depth.quote(side, qty, limit_px)

    def snapshot(self, as_of=None, compact=False):
        t = self.now if as_of is None else integer(as_of)
        check(t >= self.now, "REPLAY_REQUIRED_FOR_EARLIER_CUTOFF")
        with localcontext(CONTEXT):
            venues = {k: v.snapshot(t) for k, v in self.venues.items()}
            spread = self.spread(t)
            hl, bn = self.venues["hl"], self.venues["binance"]
            skew = (
                hl.stamps["book"].exchange - bn.stamps["book"].exchange
                if ("book" in hl.stamps and "book" in bn.stamps)
                else None
            )
            out = {
                "schema": SCHEMA,
                "as_of_ms": t,
                "through_cursor": self.seq,
                "venues": venues,
                "comparison": {
                    "hl_over_binance_bps": rounded(spread),
                    "exchange_time_delta_ms": skew,
                    "aligned": spread is not None,
                },
                "execution": {
                    "venue": "hl",
                    "fresh_book_and_mark": hl.can_quote(t) and hl.fresh("mark", t),
                    "awaiting_new_book": hl.book_used,
                },
                "watch": [dict(c) for c in self.watch.conditions] if self.watch.enabled(t) else [],
                "watch_until_ms": self.watch.until if self.watch.enabled(t) else None,
            }
            if compact:
                compact_venues(venues)
            out["snapshot_id"] = digest(out)
            # Cached closed bars and settlement evidence belong to the live reducer.
            return deepcopy(out)


def compact_venues(venues):
    """Reduce a detached market projection for inspection or model input."""
    for data in venues.values():
        data["age_ms"] = {
            k: v["age_ms"]
            for k, v in data["health"].items()
            if k in ("book", "mark", "trade") and "age_ms" in v
        }
        data["health"] = {k: v["status"] for k, v in data["health"].items()}
        if data["book"]:
            b = data["book"]
            data["book"] = {k: b[k] for k in ("bid", "ask", "mid", "spread_bps")}
            data["book"]["top5_quote"] = [b[k]["top5_quote"] for k in ("bids", "asks")]
        if data["flow"]:
            f = data["flow"]
            data["flow"] = {
                "last_px": f["last_px"],
                "volume_1m_vs_prev_14m": f["volume_1m_vs_prev_14m"],
                "seconds": {
                    k: {n: x[n] for n in ("cvd_btc", "quote_volume", "buy_pct", "full_history")}
                    for k, x in f["seconds"].items()
                    if k in ("60", "300")
                },
            }
        data["candles"] = {
            k: w.get("closed")
            and {key: w["closed"].get(key) for key in ("change_pct", "range_pct", "coverage")}
            for k, w in data["candles"]["windows"].items()
            if k in ("5m", "1h", "4h", "8h", "12h", "24h")
        }
