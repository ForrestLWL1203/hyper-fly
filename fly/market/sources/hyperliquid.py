"""BTC-only public channels. Adapted sub_msg and activeAssetCtx from
Hyper-Echo hyper/market/ws.py. No user subscriptions or address fields.
"""

import base64
import json
import zlib

from fly.model import check, integer
from .wire import amount, packet, plain, price, quote, stamp

URL = "wss://api.hyperliquid.xyz/ws"


def sub_msg(subscription):
    return json.dumps({"method": "subscribe", "subscription": subscription})


SUBSCRIPTIONS = (
    sub_msg({"type": "l2", "c": "BTC"}),
    sub_msg({"type": "trades", "coin": "BTC"}),
    sub_msg({"type": "activeAssetCtx", "coin": "BTC"}),
)
MAX_DIFF = 32_768


def _inflate(encoded):
    check(isinstance(encoded, str) and len(encoded) <= 2 * MAX_DIFF, "INVALID_COMPRESSED_DIFF")
    try:
        inflater = zlib.decompressobj(wbits=-15)
        raw = inflater.decompress(base64.b64decode(encoded, validate=True), MAX_DIFF + 1)
    except (ValueError, zlib.error) as exc:
        raise ValueError("INVALID_COMPRESSED_DIFF") from exc
    check(
        len(raw) <= MAX_DIFF
        and inflater.eof
        and not inflater.unused_data
        and not inflater.unconsumed_tail,
        "INVALID_COMPRESSED_DIFF",
    )
    return packet(raw.decode("utf-8"))


def _diff_side(previous, removed, updates, bid):
    # r refers to positions in the previous snapshot, never to shifted positions.
    check(
        isinstance(removed, list) and isinstance(updates, list) and len(updates) <= 20, "INVALID_DIFF"
    )
    indexes = set()
    for i in removed:
        check(integer(i) < len(previous) and i not in indexes, "INVALID_REMOVAL_INDEX")
        indexes.add(i)
    levels = {amount(px): qty for i, (px, qty) in enumerate(previous) if i not in indexes}
    changed = set()
    for update in updates:
        px = amount(update["p"])
        check(px not in changed, "DUPLICATE_UPDATE")
        changed.add(px)
        levels[px] = price(update["s"])
    check(0 < len(levels) <= 20, "INVALID_RESULT_DEPTH")
    return [[plain(px), levels[px]] for px in sorted(levels, reverse=bid)]


def _levels(rows, bid):
    check(isinstance(rows, list) and 0 < len(rows) <= 20, "INVALID_DEPTH")
    prev = None
    out = []
    for level in rows:
        px = amount(level["px"])
        if prev is not None:
            check(px < prev if bid else px > prev, "UNSORTED_BOOK")
        out.append([plain(px), price(level["sz"])])
        prev = px
    return out


class Decoder:
    def __init__(self):
        self._last = None
        self._last_diff = None

    def _depth(self, data):
        check(isinstance(data, dict) and len(data) == 1, "INVALID_L2")
        if "s" in data:
            snapshot = data["s"]
            check(snapshot["coin"] == "BTC", "INVALID_SYMBOL")
            ts = stamp(snapshot["time"])
            bid_rows, ask_rows = snapshot["levels"]
            bids, asks = _levels(bid_rows, True), _levels(ask_rows, False)
            message = None
        else:
            check(self._last is not None, "L2_NEEDS_SNAPSHOT")
            check("c" in data or "u" in data, "INVALID_L2")
            message = _inflate(data["c"]) if "c" in data else data["u"]
            check(message["c"] == "BTC", "INVALID_SYMBOL")
            ts = stamp(message["t"])
            if message == self._last_diff:
                return []
            last_ts, previous = self._last
            check(ts > last_ts, "L2_CLOCK_REGRESSED")
            bid_removed, ask_removed = message["r"]
            bid_updates, ask_updates = message["l"]
            bids = _diff_side(previous["bids"], bid_removed, bid_updates, True)
            asks = _diff_side(previous["asks"], ask_removed, ask_updates, False)
        book = quote(bids, asks, f"hl:{ts}")
        if self._last and ts <= self._last[0]:
            check(ts == self._last[0] and book == self._last[1], "BOOK_CONFLICT")
            return []
        self._last = ts, book
        self._last_diff = message
        return [("book", ts, book)]

    def decode(self, message):
        channel = message["channel"]
        if channel in ("subscriptionResponse", "pong"):
            return []
        data = message.get("data")
        if channel == "l2":
            try:
                return self._depth(data)
            except (ValueError, TypeError, KeyError, IndexError, ArithmeticError, RecursionError):
                self._last = self._last_diff = None
                raise
        if channel == "trades":
            check(isinstance(data, list), "INVALID_TRADES")
            trades = {}
            for t in data:
                check(t["coin"] == "BTC", "INVALID_SYMBOL")
                ts = stamp(t["time"])
                tid = str(integer(t["tid"]))
                side = {"A": "SELL", "B": "BUY"}[t["side"]]
                trade = dict(tid=tid, side=side, px=price(t["px"]), qty=price(t["sz"]))
                check(trades.setdefault((ts, tid), trade) == trade, "TRADE_CONFLICT")
            # One frame is available at the same instant. Preserve original order for ties.
            return [("trade", ts, trades[ts, tid]) for ts, tid in sorted(trades, key=lambda x: x[0])]
        check(channel in ("l2Book", "activeAssetCtx"), "UNEXPECTED_CHANNEL")
        check(data["coin"] == "BTC", "INVALID_SYMBOL")
        if channel == "activeAssetCtx":
            ctx = data["ctx"]
            payload = dict(
                mark=price(ctx["markPx"]),
                index=price(ctx["oraclePx"]),
                oi=plain(amount(ctx["openInterest"], zero=True)),
                funding=plain(amount(ctx["funding"], signed=True)),
            )
            # The wire format has no exchange timestamp for asset context.
            return [("context", None, payload)]
        ts = stamp(data["time"])
        bids, asks = data["levels"]
        book = quote(_levels(bids, True), _levels(asks, False), f"hl:{ts}")
        if self._last:
            last_ts, last_book = self._last
            if ts <= last_ts:
                check(ts != last_ts or last_book == book, "BOOK_CONFLICT")
                return []
        self._last = ts, book
        return [("book", ts, book)]
