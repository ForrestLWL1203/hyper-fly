"""Opt-in BTC perp observer. stdout only. No connection to Market or paper execution.

Read-only adaptations from Hyper-Echo f0fb9c37 under hyper/:
* market/ws.py PING, user_fills, open_orders, unsub_msg (sub_msg already shared).
* execution/ws_verifier.py TestnetWebsocketVerifier.run/_collect for the two
  user channels and ACK barrier. No broker, test orders or signing code.
* execution/mirror/target_feed.py TargetFeed.sync/accept/watchdog/run for
  snapshot handling, heartbeats, timeouts and reconnects. No REST recovery.
"""

import argparse
import asyncio
from collections import OrderedDict
from contextlib import aclosing
import json
import os
import random
import re
import time

from fly.model import check, integer
from .hyperliquid import URL, sub_msg
from .wire import MAX_BYTES, amount, packet, plain, price, stamp

ADDRESS_ENV = "HYPER_FLY_HL_WALLET"
MAX_SEEN = 8192
PING = json.dumps({"method": "ping"})
HEARTBEAT_S = 20  # Hyper-Echo config.TARGET_WS_HEARTBEAT_S
TIMEOUT_S = 10  # config.TARGET_WS_TIMEOUT_S


def _unsub_msg(subscription):
    return json.dumps({"method": "unsubscribe", "subscription": subscription})


class _Expired(TimeoutError):
    """Fixed, safe watchdog reason."""


def _address():
    value = os.environ.get(ADDRESS_ENV, "").lower()
    check(re.fullmatch(r"0x[0-9a-f]{40}", value), f"Set {ADDRESS_ENV} to a public 0x address")
    return value


def _now():
    return time.time_ns() // 1_000_000


def _order(row):
    return dict(
        oid=str(integer(row["oid"])),
        side={"B": "BUY", "A": "SELL"}[row["side"]],
        limit_px=price(row["limitPx"]),
        remaining_qty=plain(amount(row["sz"], zero=True)),
    )


def _fill(row):
    result = dict(
        kind="fill",
        exchange_ms=stamp(row["time"]),
        oid=str(integer(row["oid"])),
        tid=str(integer(row["tid"])),
        side={"B": "BUY", "A": "SELL"}[row["side"]],
        px=price(row["px"]),
        qty=price(row["sz"]),
    )
    if "crossed" in row:
        check(type(row["crossed"]) is bool, "INVALID_CROSSED")
        result["liquidity"] = "TAKER" if row["crossed"] else "MAKER"
    if "startPosition" in row:
        result["start_position"] = plain(amount(row["startPosition"], signed=True))
    if "fee" in row and row.get("feeToken") == "USDC":
        result["fee_usdc"] = plain(amount(row["fee"], signed=True))
    return result


class _Decoder:
    """One wallet per socket. WsOrder[] may omit its user. Never infer a fill from status."""

    def __init__(self, address, opened_ms, seen, open_orders):
        self.address, self.opened_ms, self.seen = address, opened_ms, seen
        self.specs = {
            "userFills": dict(type="userFills", user=address, aggregateByTime=False),
            "orderUpdates": dict(type="orderUpdates", user=address),
        }
        if open_orders:
            self.specs["openOrders"] = dict(type="openOrders", user=address, dex="")
        self.pending = set(self.specs)
        self.history = self.ready = False
        self.orders = None
        self.buffer = []
        self.last_pong_ms = self.pong_due = 0
        self.ping_due = time.monotonic()
        self.deadline = self.ping_due + TIMEOUT_S

    def watchdog(self, clock):
        if self.pong_due and clock >= self.pong_due:
            raise _Expired("PONG_TIMEOUT")
        if not self.ready and clock >= self.deadline:
            raise _Expired("SUBSCRIPTION_TIMEOUT")

    def _user(self, data):
        check(isinstance(data, dict), "INVALID_OBJECT")
        check(str(data.get("user", "")).lower() == self.address, "WRONG_USER")

    def _ack(self, data):
        spec = data["subscription"]
        channel = spec["type"]
        self._user(spec)
        check(channel in self.specs, "WRONG_CHANNEL")
        check(
            spec.get("aggregateByTime", False) is False and spec.get("dex", "") == "",
            "WRONG_SCOPE",
        )
        if data["method"] == "unsubscribe":
            check(channel == "openOrders" and self.orders is not None, "UNEXPECTED_UNSUBSCRIBE")
            return
        check(data["method"] == "subscribe", "WRONG_METHOD")
        self.pending.discard(channel)

    def _fills(self, data):
        self._user(data)
        snapshot = data.get("isSnapshot", False)
        check(type(snapshot) is bool and isinstance(data["fills"], list), "INVALID_FILLS")
        if snapshot:
            check(not self.history, "REPEATED_SNAPSHOT")
        else:
            check(self.history, "MISSING_SNAPSHOT")
        self.history = True
        for row in data["fills"]:
            if row["coin"] == "BTC" and stamp(row["time"]) >= self.opened_ms:
                event = _fill(row)
                self.buffer.append((("fill", event["exchange_ms"], event["tid"]), event, snapshot))

    def _updates(self, data):
        check(isinstance(data, list), "INVALID_ORDERS")
        for item in data:
            row = item["order"]
            for obj in (item, row):
                if "user" in obj:
                    self._user(obj)
            if row["coin"] != "BTC":
                continue
            ts, status = stamp(item["statusTimestamp"]), item["status"]
            if ts < self.opened_ms:
                continue
            check(re.fullmatch(r"[a-zA-Z]{1,40}", status), "INVALID_STATUS")
            event = dict(kind="order", exchange_ms=ts, status=status, **_order(row))
            self.buffer.append((("order", ts, event["oid"], status), event, False))

    def decode(self, message):
        channel, data = message["channel"], message.get("data")
        if channel == "pong":
            if not self.pong_due:
                return []
            self.last_pong_ms, self.pong_due = _now(), 0
            if self.ready:
                return [dict(kind="heartbeat", last_pong_ms=self.last_pong_ms)]
        elif channel == "subscriptionResponse":
            self._ack(data)
        elif channel == "userFills":
            self._fills(data)
        elif channel == "orderUpdates":
            self._updates(data)
        elif channel == "openOrders" and channel in self.specs:
            self._user(data)
            check(data.get("dex", "") == "" and isinstance(data["orders"], list), "INVALID_ORDERS")
            if self.orders is None:
                self.orders = [_order(r) for r in data["orders"] if r["coin"] == "BTC"]
        else:
            raise ValueError("UNEXPECTED_CHANNEL")

        check(len(self.buffer) <= MAX_SEEN, "BUFFER_FULL")
        if self.pending or not self.history or not self.last_pong_ms:
            return []
        if "openOrders" in self.specs and self.orders is None:
            return []
        events = []
        if not self.ready:
            self.ready = True
            events.append(dict(kind="ready", last_pong_ms=self.last_pong_ms))
            if self.orders is not None:
                events.append(dict(kind="open_orders", orders=self.orders))
        # Keep distinct partial fills of the same order. Snapshot IDs also suppress
        # retransmissions when the snapshot overlaps the subscription time.
        staged = {}
        for key, event, historical in self.buffer:
            if key in self.seen or key in staged:
                check(self.seen.get(key, staged.get(key)) == event, "CONFLICT")
                continue
            staged[key] = event
            if not historical:
                events.append(event)
        self.seen.update(staged)
        while len(self.seen) > MAX_SEEN:
            self.seen.popitem(last=False)
        self.buffer.clear()
        return events


async def _send(conn, message):
    await asyncio.wait_for(conn.send(message), timeout=TIMEOUT_S)


async def _events(address, open_orders):
    from websockets.asyncio.client import connect
    from websockets.exceptions import InvalidStatus, WebSocketException

    failures = 0
    seen = OrderedDict()
    while True:
        started = None
        wait = 0
        try:
            async with connect(
                URL,
                ping_interval=None,
                open_timeout=TIMEOUT_S,
                close_timeout=2,
                max_size=MAX_BYTES,
                max_queue=16,
            ) as conn:
                started = time.monotonic()
                decoder = _Decoder(address, _now(), seen, open_orders)
                for spec in decoder.specs.values():
                    await _send(conn, sub_msg(spec))
                while True:
                    # TargetFeed.run checks the watchdog even under continuous fills.
                    clock = time.monotonic()
                    decoder.watchdog(clock)
                    if clock >= decoder.ping_due:
                        await _send(conn, PING)
                        decoder.pong_due = clock + TIMEOUT_S
                        decoder.ping_due = clock + HEARTBEAT_S
                    try:
                        raw = await asyncio.wait_for(conn.recv(), timeout=1)
                    except TimeoutError:
                        continue
                    decoder.watchdog(time.monotonic())
                    first = decoder.orders is None
                    events = decoder.decode(packet(raw))
                    if first and decoder.orders is not None:
                        await _send(conn, _unsub_msg(decoder.specs["openOrders"]))
                    for event in events:
                        yield event
        except _Expired as exc:
            reason = str(exc)
        except InvalidStatus as exc:
            reason = "HANDSHAKE_FAILED"
            if exc.response.status_code in (403, 429, 451):
                wait = 120
        except (WebSocketException, OSError, EOFError):
            reason = "DISCONNECTED"
        except (ValueError, TypeError, KeyError, ArithmeticError, IndexError, RecursionError):
            reason = "INVALID_FRAME"
        # Do not print service errors, echoed subscriptions, or wallet identifiers.
        yield dict(kind="gap", reason=reason)
        if started is not None and time.monotonic() - started >= 60:
            failures = 0
        await asyncio.sleep(max(wait, min(30, 2 ** min(failures, 5) * random.uniform(0.9, 1.1))))
        failures += 1


async def run(emit, *, open_orders=False) -> None:
    """Call emit(dict) synchronously until cancelled. A new ready ends a gap, without backfill."""
    async with aclosing(_events(_address(), open_orders)) as events:
        async for event in events:
            emit(dict(recv_ms=_now(), coin="BTC", **event))


def main(argv=None):
    parser = argparse.ArgumentParser(description=f"Read-only BTC perp observer via {ADDRESS_ENV}")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--duration", type=int, metavar="SECONDS")
    mode.add_argument("--follow", action="store_true")
    parser.add_argument("--open-orders", action="store_true", help="One snapshot per connection")
    args = parser.parse_args(argv)
    if args.duration is not None and args.duration <= 0:
        parser.error("duration must be positive")
    try:
        _address()
    except ValueError as exc:
        parser.error(str(exc))

    async def observe():
        def emit(event):
            print(json.dumps(event, separators=(",", ":")), flush=True)

        try:
            async with asyncio.timeout(args.duration):
                await run(emit, open_orders=args.open_orders)
        except TimeoutError:
            pass

    try:
        asyncio.run(observe())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
