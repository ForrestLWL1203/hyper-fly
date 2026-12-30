"""Offline only. No real addresses, sockets or trading services."""

from collections import OrderedDict
from contextlib import aclosing, redirect_stderr, redirect_stdout
from importlib.util import find_spec
import io
import json
import os
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import AsyncMock, MagicMock, patch

from fly.market.sources import hyperliquid, wallet

ADDRESS = "0x" + "a" * 40
OTHER = "0x" + "b" * 40
T = 1_800_000_000_000
PONG = {"channel": "pong"}


def ack(channel, **extra):
    sub = dict(type=channel, user=ADDRESS, **extra)
    return dict(channel="subscriptionResponse", data=dict(method="subscribe", subscription=sub))


def fill(tid=1, **fields):
    row = dict(
        coin="BTC",
        oid=8,
        tid=tid,
        time=T,
        px="83000.0",
        sz="0.01000",
        side="B",
        startPosition="-0.1",
        crossed=False,
        fee="-0.001",
        feeToken="USDC",
    )
    return {**row, **fields}


def fills(*rows, snapshot=False, user=ADDRESS):
    return dict(channel="userFills", data=dict(user=user, fills=list(rows), isSnapshot=snapshot))


def order(**fields):
    row = dict(coin="BTC", oid=8, side="A", sz="0.02", limitPx="85000", cloid="hidden-id")
    return {**row, **fields}


def update(status="open", ts=T, **fields):
    return dict(order=order(**fields), status=status, statusTimestamp=ts)


def initial():
    return [ack("userFills"), ack("orderUpdates"), fills(snapshot=True), PONG]


def new_decoder(open_orders=False, seen=None, opened=T):
    decoder = wallet._Decoder(ADDRESS, opened, seen if seen is not None else OrderedDict(), open_orders)
    decoder.pong_due = decoder.deadline
    return decoder


def ready(decoder):
    return [event for msg in initial() for event in decoder.decode(msg)]


class WalletTests(TestCase):
    def test_cli_json_lines(self):
        async def observe(emit, *, open_orders):
            self.assertTrue(open_orders)
            emit(dict(kind="ready", last_pong_ms=T))
            emit(dict(kind="open_orders", orders=[]))

        out = io.StringIO()
        with (
            patch.object(wallet, "run", observe),
            patch.dict(os.environ, {wallet.ADDRESS_ENV: ADDRESS}),
            redirect_stdout(out),
        ):
            wallet.main(["--duration", "30", "--open-orders"])
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([event["kind"] for event in events], ["ready", "open_orders"])

    def test_requires_explicit_env_and_mode(self):
        for args, value in [
            ([], ADDRESS),
            (["--duration", "0"], ADDRESS),
            (["--follow", "--duration", "1"], ADDRESS),
            (["--follow"], ""),
            (["--duration", "30"], "0x" + "f" * 64),
        ]:
            out = io.StringIO()
            with patch.dict(os.environ, {wallet.ADDRESS_ENV: value}), redirect_stderr(out):
                with self.assertRaises(SystemExit) as err:
                    wallet.main(args)
            self.assertEqual(err.exception.code, 2)
            if value:
                self.assertNotIn(value, out.getvalue())
        with patch.dict(os.environ, {wallet.ADDRESS_ENV: ADDRESS.upper()}):
            self.assertEqual(wallet._address(), ADDRESS)

    def test_ack_history_and_pong_barrier_buffer_then_emit_distinct_fills(self):
        decoder = new_decoder()
        historical = fill(1)
        for message in [
            ack("userFills"),
            fills(historical, snapshot=True),
            fills(historical, fill(2, hash="hidden-id"), fill(3), fill(2)),
            PONG,
        ]:
            self.assertEqual(decoder.decode(message), [])
        events = decoder.decode(ack("orderUpdates"))
        self.assertEqual([e["kind"] for e in events], ["ready", "fill", "fill"])
        self.assertEqual([e["tid"] for e in events[1:]], ["2", "3"])
        self.assertEqual(
            events[1],
            dict(
                kind="fill",
                exchange_ms=T,
                oid="8",
                tid="2",
                side="BUY",
                px="83000",
                qty="0.01",
                start_position="-0.1",
                liquidity="MAKER",
                fee_usdc="-0.001",
            ),
        )
        self.assertNotIn("hidden-id", str(events))
        self.assertNotIn(ADDRESS, str(events))
        self.assertEqual(decoder.decode(fills(fill(2), fill(time=T - 1), fill(coin="ETH"))), [])
        with self.assertRaisesRegex(ValueError, "CONFLICT"):
            decoder.decode(fills(fill(2, sz="0.4")))

    def test_missing_snapshot_and_wrong_user_or_scope_rejected(self):
        for message in [
            fills(fill()),
            fills(snapshot=True, user=OTHER),
            ack("userFills", aggregateByTime=True),
            ack("openOrders", dex="xyz"),
            ack("allMids"),
            dict(channel="orderUpdates", data=[update(user=OTHER)]),
            dict(channel="openOrders", data=dict(user=ADDRESS, dex="xyz", orders=[])),
        ]:
            with self.assertRaises(ValueError):
                new_decoder(True).decode(message)

    def test_orders_never_count_as_fills(self):
        decoder = new_decoder()
        self.assertEqual(ready(decoder)[0]["kind"], "ready")
        message = dict(
            channel="orderUpdates",
            data=[
                update(ts=T - 1),
                update(),
                update(),
                update(coin="@4"),
                update(coin="xyz:BTC"),
                update("filled", sz="0.0"),
            ],
        )
        events = decoder.decode(message)
        self.assertEqual(
            [(e["kind"], e["status"]) for e in events], [("order", "open"), ("order", "filled")]
        )
        self.assertEqual(events[-1]["remaining_qty"], "0")
        self.assertNotIn("hidden-id", str(events))
        self.assertEqual(decoder.decode(message), [])
        self.assertEqual(decoder.decode(fills(fill()))[0]["kind"], "fill")

    def test_reconnect_start_time_history_and_bounded_dedup(self):
        seen = OrderedDict()
        decoder = new_decoder(seen=seen)
        ready(decoder)
        with patch.object(wallet, "MAX_SEEN", 2):
            for i in range(5):
                self.assertEqual(decoder.decode(fills(fill(i)))[0]["tid"], str(i))
            self.assertEqual(len(seen), 2)
        again = new_decoder(seen=seen)
        self.assertEqual(len(ready(again)), 1)
        self.assertEqual(again.decode(fills(fill(4))), [])
        later = new_decoder(seen=seen, opened=T + 100)
        self.assertEqual(len(ready(later)), 1)
        self.assertEqual(later.decode(fills(fill(5, time=T + 99))), [])
        self.assertEqual(later.decode(fills(fill(6, time=T + 101)))[0]["tid"], "6")

    def test_timeouts_independent_of_traffic(self):
        decoder = new_decoder()
        decoder.decode(PONG)
        with self.assertRaisesRegex(TimeoutError, "SUBSCRIPTION_TIMEOUT"):
            decoder.watchdog(decoder.deadline)
        decoder = new_decoder()
        ready(decoder)
        decoder.pong_due = decoder.deadline + 20
        decoder.decode(fills(fill()))
        with self.assertRaisesRegex(TimeoutError, "PONG_TIMEOUT"):
            decoder.watchdog(decoder.pong_due)
        decoder.decode(PONG)
        decoder.watchdog(decoder.deadline + 60)


def socket(*frames):
    conn = MagicMock()
    conn.__aenter__.return_value = conn
    conn.send = AsyncMock()
    conn.recv = AsyncMock(side_effect=[json.dumps(f) if isinstance(f, dict) else f for f in frames])
    return conn


@skipUnless(find_spec("websockets"), "optional market dependency")
class WalletSocketTests(IsolatedAsyncioTestCase):
    async def test_subscriptions_one_shot_snapshot_and_callback_failure(self):
        snapshot = dict(
            channel="openOrders", data=dict(user=ADDRESS, dex="", orders=[order(), order(coin="ETH")])
        )
        conn = socket(*initial(), ack("openOrders"), snapshot, snapshot, fills(fill()))
        events = []

        def emit(event):
            events.append(event)
            if event["kind"] == "fill":
                raise ValueError("sink")

        with (
            patch("websockets.asyncio.client.connect", return_value=conn) as connect,
            patch.dict(os.environ, {wallet.ADDRESS_ENV: ADDRESS}),
            patch.object(wallet, "_now", return_value=T),
        ):
            with self.assertRaisesRegex(ValueError, "sink"):
                await wallet.run(emit, open_orders=True)
        self.assertEqual(connect.call_args.args, (hyperliquid.URL,))
        self.assertIsNone(connect.call_args.kwargs["ping_interval"])
        self.assertEqual([e["kind"] for e in events], ["ready", "open_orders", "fill"])
        self.assertEqual(len(events[1]["orders"]), 1)
        self.assertTrue(all(e["recv_ms"] == T and e["coin"] == "BTC" for e in events))
        self.assertNotIn(ADDRESS, str(events))
        sent = [json.loads(call.args[0]) for call in conn.send.await_args_list]
        self.assertEqual([s["method"] for s in sent], ["subscribe"] * 3 + ["ping", "unsubscribe"])
        self.assertEqual(
            sent[0]["subscription"], dict(type="userFills", user=ADDRESS, aggregateByTime=False)
        )
        self.assertEqual(sent[1]["subscription"], dict(type="orderUpdates", user=ADDRESS))
        self.assertEqual(sent[2]["subscription"], dict(type="openOrders", user=ADDRESS, dex=""))
        self.assertEqual(sent[-1]["subscription"], sent[2]["subscription"])
        conn.__aexit__.assert_awaited_once()

    async def test_periodic_ping_and_pong_timeout_during_fills(self):
        conn = socket(*initial(), fills(fill()), PONG, fills(fill(2)), fills(fill(3)))
        with (
            patch("websockets.asyncio.client.connect", return_value=conn),
            patch.object(wallet, "_now", return_value=T),
            patch.object(wallet, "time") as clock,
        ):
            clock.monotonic.return_value = 0
            async with aclosing(wallet._events(ADDRESS, False)) as events:
                self.assertEqual((await anext(events))["kind"], "ready")
                clock.monotonic.return_value = 20
                self.assertEqual((await anext(events))["kind"], "fill")
                self.assertEqual(await anext(events), dict(kind="heartbeat", last_pong_ms=T))
                clock.monotonic.return_value = 40
                self.assertEqual((await anext(events))["kind"], "fill")
                clock.monotonic.return_value = 50
                self.assertEqual(await anext(events), dict(kind="gap", reason="PONG_TIMEOUT"))
        sent = [json.loads(call.args[0]) for call in conn.send.await_args_list]
        self.assertEqual([s["method"] for s in sent], ["subscribe"] * 2 + ["ping"] * 3)

    async def test_disconnect_reconnect_and_sanitized_gap_no_replay(self):
        first = socket(*initial(), fills(fill()), OSError(ADDRESS))
        second = socket(
            ack("userFills"),
            ack("orderUpdates"),
            fills(fill(), fill(2), snapshot=True),
            PONG,
            fills(fill(2), fill(3)),
            dict(channel="error", data=ADDRESS),
        )
        with (
            patch("websockets.asyncio.client.connect", side_effect=[first, second]),
            patch.object(wallet, "_now", return_value=T),
            patch("asyncio.sleep", new_callable=AsyncMock) as sleep,
        ):
            async with aclosing(wallet._events(ADDRESS, False)) as events:
                rows = [await anext(events) for _ in range(6)]
        self.assertEqual([r["kind"] for r in rows], ["ready", "fill", "gap", "ready", "fill", "gap"])
        self.assertEqual([r["tid"] for r in rows if r["kind"] == "fill"], ["1", "3"])
        self.assertNotIn(ADDRESS, str(rows))
        sleep.assert_awaited_once()
