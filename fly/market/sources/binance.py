"""Binance USD-M BTCUSDT perpetual. Depth entries are absolute quantities.

https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/How-to-manage-a-local-order-book-correctly
"""

from fly.model import check, integer
from .wire import amount, plain, price, quote, stamp

DEPTH = "wss://fstream.binance.com/public/ws/btcusdt@depth@100ms"
MARKET = "wss://fstream.binance.com/market/stream?streams=btcusdt@aggTrade/btcusdt@markPrice@1s"
SNAPSHOT = "https://fapi.binance.com/fapi/v1/depth?symbol=BTCUSDT&limit=500"
OI = "https://fapi.binance.com/fapi/v1/openInterest?symbol=BTCUSDT"
VISIBLE = 100
MAX_LEVELS = 2000


def _symbol(row):
    check(row["s"] == "BTCUSDT" and row.get("st", 1) == 1, "INVALID_SYMBOL")


def interest(row):
    check(row["symbol"] == "BTCUSDT", "INVALID_SYMBOL")
    return "context", stamp(row["time"]), {"oi": plain(amount(row["openInterest"], zero=True))}


def _levels(rows, *, update=False):
    check(isinstance(rows, list), "INVALID_DEPTH")
    result = {}
    for row in rows:
        check(isinstance(row, list) and len(row) == 2, "INVALID_LEVEL")
        px = amount(row[0])
        check(update or px not in result, "DUPLICATE_LEVEL")
        result[px] = amount(row[1], zero=update)
    return result


class _Side:
    def __init__(self, rows, bid):
        self.bid = bid
        self.levels = _levels(rows)
        check(self.levels, "EMPTY_BOOK")
        # The REST snapshot says nothing about previously unseen deeper levels.
        self.edge = min(self.levels) if bid else max(self.levels)
        self.required = min(VISIBLE, len(self.levels))

    def apply(self, rows):
        for px, qty in _levels(rows, update=True).items():
            if (self.bid and px < self.edge) or (not self.bid and px > self.edge):
                continue
            if qty:
                self.levels[px] = qty
            else:
                self.levels.pop(px, None)
        prices = sorted(self.levels, reverse=self.bid)
        check(len(prices) >= self.required, "DEPTH_EXHAUSTED")
        if len(prices) > MAX_LEVELS:
            self.edge = prices[MAX_LEVELS - 1]
            for px in prices[MAX_LEVELS:]:
                del self.levels[px]
        return [[plain(px), plain(self.levels[px])] for px in prices[:VISIBLE]]


class Depth:
    """Discard the entire instance on any error. Only bridged books are published."""

    def __init__(self, snapshot):
        self.anchor = integer(snapshot["lastUpdateId"])
        self.bids = _Side(snapshot["bids"], True)
        self.asks = _Side(snapshot["asks"], False)
        check(max(self.bids.levels) < min(self.asks.levels), "CROSSED_SNAPSHOT")
        self.last = None

    def low_reserve(self):
        # Get a new anchor before the known price range on either side runs out.
        return (self.bids.required == self.asks.required == VISIBLE
                and min(len(self.bids.levels), len(self.asks.levels)) <= 2 * VISIBLE)

    def bridges(self, previous, row, events):
        """Require exact agreement at the same websocket update before taking over."""
        if min(self.bids.required, self.asks.required) < VISIBLE:
            return False
        if self.anchor < row["U"]:
            if not previous or not previous["U"] <= self.anchor <= previous["u"]:
                return False  # REST arrived late. Never guess missing changes.
            self.decode(previous)
        check(self.decode(row) == events, "DEPTH_REFRESH_CONFLICT")
        return True

    def decode(self, row):
        _symbol(row)
        check(row["e"] == "depthUpdate", "NOT_DEPTH")
        start, end, previous = (integer(row[k]) for k in ("U", "u", "pu"))
        ts = stamp(row["T"])
        check(start <= end, "INVALID_DEPTH_RANGE")
        if self.last is None:
            if end < self.anchor:
                return []
            check(start <= self.anchor, "MISSING_SNAPSHOT_OVERLAP")
        elif end <= self.last["u"]:
            check(end != self.last["u"] or row == self.last, "BOOK_CONFLICT")
            return []
        else:
            check(previous == self.last["u"], "DEPTH_SEQUENCE_GAP")
            check(ts >= self.last["T"], "DEPTH_CLOCK_REGRESSED")
        bids = self.bids.apply(row["b"])
        asks = self.asks.apply(row["a"])
        book = quote(bids, asks, f"binance:{end}")
        self.last = row
        return [("book", ts, book)]


class Market:
    def __init__(self):
        self._last_trade = None
        self._last_mark = None

    def decode(self, message):
        row = message["data"]
        _symbol(row)
        if message["stream"] == "btcusdt@markPrice@1s":
            check(row["e"] == "markPriceUpdate", "NOT_MARK")
            ts = stamp(row["E"])
            payload = dict(
                mark=price(row["p"]),
                index=price(row["i"]),
                funding=plain(amount(row["r"], signed=True)),
                next_funding_ms=stamp(row["T"]),
            )
            if self._last_mark and ts <= self._last_mark[0]:
                check(ts != self._last_mark[0] or self._last_mark[1] == payload, "MARK_CONFLICT")
                return []
            self._last_mark = ts, payload
            return [("context", ts, payload)]
        check(message["stream"] == "btcusdt@aggTrade" and row["e"] == "aggTrade", "NOT_TRADE")
        check(type(row["m"]) is bool, "INVALID_MAKER")
        trade_id = integer(row["a"])
        ts = stamp(row["T"])
        # m=True means buyer is the maker. q is in BTC (including RPI fills).
        trade = dict(
            tid=str(trade_id),
            side="SELL" if row["m"] else "BUY",
            px=price(row["p"]),
            qty=price(row["q"]),
        )
        events = []
        if self._last_trade:
            prior, prior_ts, prior_trade = self._last_trade
            if trade_id <= prior:
                check(trade_id != prior or (ts == prior_ts and trade == prior_trade), "TRADE_CONFLICT")
                return []
            if trade_id != prior + 1:
                # Flag a possible gap, without inventing the missing prints.
                events.append(
                    ("gap", None, dict(stream="trade", active=True, reason="AGGTRADE_ID_JUMP"))
                )
        self._last_trade = trade_id, ts, trade
        events.append(("trade", ts, trade))
        return events
