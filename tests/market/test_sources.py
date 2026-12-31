"""Network-free public stream tests. All order books and prints are synthetic."""

import asyncio
from builtins import anext
from contextlib import aclosing
from importlib.util import find_spec
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import AsyncMock, MagicMock, patch

from fly.market.model import validate
from fly.market.sources import binance as bn
from fly.market.sources import hyperliquid as hl
from fly.market.sources import live, wire

T = 1_800_000_000_000


def trade(tid=1, side="A", time=T):
    return dict(
        coin="BTC", tid=tid, time=time, px="50100.0", sz="0.05000", side=side, users=["buyer", "seller"]
    )


def hl_book(ts=T):
    return {
        "channel": "l2Book",
        "data": {
            "coin": "BTC",
            "time": ts,
            "levels": [
                [{"px": "50100.0", "sz": "1.1"}, {"px": "50099", "sz": "2.000"}],
                [{"px": "50101", "sz": "0.1"}],
            ],
        },
    }


def initial():
    return dict(lastUpdateId=5, bids=[["100", "1"], ["99", "8"]], asks=[["101", "4"], ["102", "2"]])


def deep_book(anchor, bid, count=500):
    return dict(lastUpdateId=anchor, bids=[[str(bid - i), "1"] for i in range(count)],
                asks=[[str(1001 + i), "1"] for i in range(count)])


def diff(**updates):
    data = dict(e="depthUpdate", s="BTCUSDT", T=T, U=4, u=7, pu=3, b=[["100", "2"]], a=[])
    return {**data, **updates}


def aggregate(**updates):
    data = dict(e="aggTrade", s="BTCUSDT", a=5, T=T, p="50103.10", q="0.005", nq="0.003", m=True)
    return {"stream": "btcusdt@aggTrade", "data": {**data, **updates}}


def validate_output(venue, events):
    for kind, ts, payload in events:
        validate(dict(venue=venue, kind=kind, recv_ms=T, exchange_ms=ts, payload=payload))


class HyperliquidTests(TestCase):
    def test_public_subscriptions_and_no_addresses(self):
        self.assertEqual(
            [json.loads(s)["subscription"] for s in hl.SUBSCRIPTIONS],
            [
                dict(type="l2", c="BTC"),
                dict(type="trades", coin="BTC"),
                dict(type="activeAssetCtx", coin="BTC"),
            ],
        )
        decoder = hl.Decoder()
        self.assertEqual(decoder.decode({"channel": "pong"}), [])
        row = {"channel": "trades", "data": [trade(time=T + 1), trade(side="B"), trade(side="B")]}
        out = decoder.decode(row)
        self.assertEqual([p["side"] for _, _, p in out], ["BUY", "SELL"])
        self.assertNotIn("buyer", str(out))
        validate_output("hl", out)
        with self.assertRaisesRegex(ValueError, "TRADE_CONFLICT"):
            decoder.decode({"channel": "trades", "data": [trade(), trade(side="B")]})

    def test_hl_mark_has_no_exchange_clock(self):
        row = {
            "channel": "activeAssetCtx",
            "data": dict(
                coin="BTC",
                ctx=dict(markPx="50005", oraclePx="50000", openInterest="150.5", funding="-0.00001"),
            ),
        }
        out = hl.Decoder().decode(row)
        self.assertEqual(
            out, [("context", None, dict(mark="50005", index="50000", oi="150.5", funding="-0.00001"))]
        )
        validate_output("hl", out)

    def test_snapshot_duplicate_old_conflicting_or_malformed(self):
        d = hl.Decoder()
        out = d.decode(hl_book())
        validate_output("hl", out)
        self.assertEqual(out[0][2]["bids"], [["50100", "1.1"], ["50099", "2"]])
        self.assertEqual(d.decode(hl_book(T - 1)), [])
        self.assertEqual(d.decode(hl_book()), [])
        changed = hl_book()
        changed["data"]["levels"][0][0]["sz"] = "2"
        with self.assertRaisesRegex(ValueError, "BOOK_CONFLICT"):
            d.decode(changed)
        for px in ("50099", "50101", "0", "-1", "abc", 3.1):
            frame = hl_book(T + 1)
            frame["data"]["levels"][0][0]["px"] = px
            with self.subTest(px), self.assertRaises(ValueError):
                d.decode(frame)
        with self.assertRaisesRegex(ValueError, "INVALID_SYMBOL"):
            d.decode(dict(channel="trades", data=[dict(trade(), coin="ETH")]))


class BinanceTests(TestCase):
    def test_replacement_snapshot_must_have_overlap_and_identical_visible_book(self):
        old = bn.Depth(deep_book(5, 1000))
        self.assertFalse(old.low_reserve())
        first, second = diff(b=[]), diff(U=8, u=10, pu=7, b=[])
        old.decode(first)
        events = old.decode(second)
        self.assertTrue(bn.Depth(deep_book(6, 1000)).bridges(first, second, events))
        self.assertFalse(bn.Depth(deep_book(3, 1000)).bridges(first, second, events))
        self.assertFalse(bn.Depth(deep_book(8, 1000, 99)).bridges(first, second, events))
        with self.assertRaisesRegex(ValueError, "DEPTH_REFRESH_CONFLICT"):
            bn.Depth(deep_book(8, 999)).bridges(first, second, events)

    def test_bridge_and_update_absolute_quantities(self):
        book = bn.Depth(initial())
        self.assertEqual(book.decode(diff(u=4)), [])
        out = book.decode(diff())
        self.assertEqual(out[0][2]["bids"][0], ["100", "2"])
        self.assertEqual(book.decode(diff()), [])
        self.assertEqual(book.decode(diff(u=6)), [])
        out = book.decode(
            diff(U=8, u=15, pu=7, b=[["100", "0.000"], ["99.5", "3"], ["99.5", "4"], ["90", "100"]])
        )
        self.assertEqual(out[0][2]["bids"], [["99.5", "4"], ["99", "8"]])
        self.assertEqual(out[0][2]["asks"], initial()["asks"])
        validate_output("binance", out)

    def test_lost_depth_or_id_collision_invalidates_view(self):
        for args, error in [
            (dict(pu=6), "DEPTH_SEQUENCE_GAP"),
            (dict(U=12), "INVALID_DEPTH_RANGE"),
            (dict(T=T - 1), "DEPTH_CLOCK_REGRESSED"),
            (dict(s="BTCUSDC"), "INVALID_SYMBOL"),
            (dict(st=2), "INVALID_SYMBOL"),
            (dict(b=[["100", "0"]]), "DEPTH_EXHAUSTED"),
            (dict(b=[["101", "1"]]), "CROSSED_BOOK"),
            (dict(U=4, u=7, b=[]), "BOOK_CONFLICT"),
        ]:
            book = bn.Depth(initial())
            book.decode(diff())
            row = {"U": 8, "u": 10, "pu": 7, **args}
            with self.subTest(args), self.assertRaisesRegex(ValueError, error):
                book.decode(diff(**row))
        with self.assertRaisesRegex(ValueError, "MISSING_SNAPSHOT_OVERLAP"):
            bn.Depth(initial()).decode(diff(U=6))

    def test_limited_visible_depth_and_covered_liquidity_only(self):
        book = bn.Depth(
            dict(
                lastUpdateId=5,
                bids=[[str(i), "1"] for i in range(1000, 800, -1)],
                asks=[[str(i), "1"] for i in range(1001, 1201)],
            )
        )
        out = book.decode(diff(b=[]))[0][2]
        self.assertEqual(len(out["bids"]), 100)
        self.assertEqual(out["asks"][-1][0], "1100")
        exposed = book.decode(diff(U=8, u=10, pu=7, b=[["1000", "0"]]))[0][2]
        self.assertEqual(exposed["bids"][-1][0], "900")

    def test_aggregate_taker_and_id_jump(self):
        m = bn.Market()
        trade_out = m.decode(aggregate())
        self.assertEqual(
            trade_out, [("trade", T, dict(tid="5", side="SELL", px="50103.1", qty="0.005"))]
        )
        self.assertEqual(m.decode(aggregate()), [])
        with self.assertRaisesRegex(ValueError, "TRADE_CONFLICT"):
            m.decode(aggregate(q="1"))
        gap, buy = m.decode(aggregate(a=8, m=False))
        self.assertEqual(gap[0], "gap")
        self.assertTrue(gap[2]["active"])
        self.assertEqual(buy[2]["side"], "BUY")
        with self.assertRaisesRegex(ValueError, "INVALID_MAKER"):
            m.decode(aggregate(m="false"))
        validate_output("binance", [gap, buy])

    def test_mark_index_and_open_interest_independent_timestamps(self):
        m = bn.Market()
        data = dict(
            e="markPriceUpdate", s="BTCUSDT", E=T, p="50001.0", i="50000", r="0.00001000", T=T + 1000
        )
        out = m.decode(dict(stream="btcusdt@markPrice@1s", data=data))
        self.assertEqual(
            out[0],
            (
                "context",
                T,
                dict(mark="50001", index="50000", funding="0.00001", next_funding_ms=T + 1000),
            ),
        )
        out.append(bn.interest(dict(symbol="BTCUSDT", time=T + 1, openInterest="345.67")))
        self.assertEqual(out[1], ("context", T + 1, dict(oi="345.67")))
        validate_output("binance", out)


class PublicTransport(TestCase):
    def test_only_public_market_endpoints(self):
        url = "https://api.hyperliquid.xyz/info"
        for endpoint, body in [
            (url, dict(type="userFills")),
            ("https://other.invalid/", None),
            (bn.SNAPSHOT + "&symbol=OTHER", None),
            (bn.SNAPSHOT + "&wallet=x", None),
            (url, dict(type="fundingHistory", coin="ETH", startTime=T)),
        ]:
            with (
                self.subTest(endpoint),
                patch.object(wire.subprocess, "run") as launch,
                self.assertRaises(ValueError),
            ):
                wire.fetch(endpoint, body)
            launch.assert_not_called()

    def test_size_duplicate_and_rate_limit(self):
        with patch.object(wire.subprocess, "run") as get:
            get.return_value = SimpleNamespace(stdout=b'{"a":1,"a":2}200', returncode=0)
            with self.assertRaises(ValueError):
                wire.fetch(bn.OI)
            get.return_value.stdout = b"A" * (live.MAX_BYTES + 1) + b"200"
            with self.assertRaisesRegex(ValueError, "OVERSIZE_RESPONSE"):
                wire.fetch(bn.OI)
            get.return_value.stdout = b"no429"
            with self.assertRaises(live._Offline) as e:
                live._get(bn.SNAPSHOT)
            self.assertGreater(e.exception.minimum_wait, 60)
            get.return_value.stdout = b"[]200"
            for body in (
                dict(
                    type="candleSnapshot",
                    req=dict(coin="BTC", interval="1h", startTime=T, endTime=T + 1),
                ),
                dict(type="fundingHistory", coin="BTC", startTime=T),
            ):
                self.assertEqual(wire.fetch("https://api.hyperliquid.xyz/info", body), [])
            self.assertEqual(
                wire.fetch(
                    "https://fapi.binance.com/fapi/v1/klines?symbol=BTCUSDT&interval=1m&startTime=0&endTime=60000&limit=1"
                ),
                [],
            )
            self.assertNotIn("--location", get.call_args.args[0])


class AsyncTransport(IsolatedAsyncioTestCase):
    @skipUnless(find_spec("websockets"), "optional live dependency")
    async def test_depth_refresh_is_bounded_and_honors_rate_limits(self):
        for wait, refresh in ((0, {}), (0, live._Offline("HTTP_ERROR")), (120, live._Offline("HTTP_ERROR", 120))):
            client = MagicMock()
            ws = client.return_value.__aenter__.return_value
            ws.recv = AsyncMock(side_effect=[json.dumps(diff(b=[])),
                                            json.dumps(diff(U=8, u=10, pu=7, b=[]))])
            with (
                self.subTest(wait=wait),
                patch("websockets.asyncio.client.connect", client),
                patch.object(live.asyncio, "to_thread", new_callable=AsyncMock,
                             side_effect=[deep_book(5, 1000, 150), refresh]) as get,
            ):
                async with aclosing(live._watch(bn.DEPTH)) as reader:
                    self.assertEqual((await anext(reader))[2]["book_id"], "binance:7")
                    await asyncio.sleep(0)
                    if wait:
                        with self.assertRaises(live._Offline) as problem:
                            await anext(reader)
                        self.assertEqual(problem.exception.minimum_wait, wait)
                    else:
                        self.assertEqual((await anext(reader))[2]["book_id"], "binance:10")
                    await asyncio.sleep(0)
                    self.assertEqual(get.await_count, 2)

    @skipUnless(find_spec("websockets"), "optional live dependency")
    async def test_depth_refresh_rolls_over_without_gap_or_duplicate(self):
        client = MagicMock()
        ws = client.return_value.__aenter__.return_value
        rows = [
            diff(b=[["1000", "0"], ["999", "0"]]),
            diff(U=8, u=10, pu=7, b=[["998", "0"]]),
            diff(U=11, u=13, pu=10, b=[[str(p), "0"] for p in range(997, 897, -1)]),
        ]
        ws.recv = AsyncMock(side_effect=list(map(json.dumps, rows)))
        # Without re-anchoring, the third update consumes the original safety margin.
        original = deep_book(5, 1000, 201)
        old = bn.Depth(original)
        old.decode(rows[0])
        self.assertTrue(old.low_reserve())
        old.decode(rows[1])
        with self.assertRaisesRegex(ValueError, "DEPTH_EXHAUSTED"):
            old.decode(rows[2])
        with (
            patch("websockets.asyncio.client.connect", client),
            patch.object(live.asyncio, "to_thread", new_callable=AsyncMock,
                         side_effect=[original, deep_book(8, 998)]) as get,
        ):
            seen = []
            async with aclosing(live._watch(bn.DEPTH)) as reader:
                for _ in rows:
                    _, _, book = await anext(reader)
                    self.assertEqual(len(book["bids"]), bn.VISIBLE)
                    seen.append(book["book_id"])
                    await asyncio.sleep(0)
            self.assertEqual(seen, ["binance:7", "binance:10", "binance:13"])
            self.assertEqual(book["bids"][-1], ["798", "1"])
            self.assertEqual(get.await_count, 2)

    async def test_invalid_stream_reconnect_gap_then_resume_but_journal_errors_propagate(self):
        received = []

        async def broken():
            raise ValueError("DEPTH_SEQUENCE_GAP")
            yield

        async def recovered():
            yield from_list[0]

        from_list = bn.Depth(initial()).decode(diff())

        def emit(*args):
            received.append(args)
            if args[1] == "book":
                raise OSError("bad disk")

        factory = MagicMock(side_effect=[broken(), recovered()])
        with (
            patch.object(live.asyncio, "sleep", new_callable=AsyncMock) as delay,
            self.assertRaisesRegex(OSError, "bad disk"),
        ):
            await live._consume("binance", ("book",), factory, emit)
        self.assertEqual([k for _, k, _, _ in received], ["gap", "gap", "book"])
        self.assertEqual([p["active"] for *_, p in received[:2]], [True, False])
        delay.assert_awaited_once()

    @skipUnless(find_spec("websockets"), "optional live dependency")
    async def test_hl_subscribe_and_discard_preconnect_prints(self):
        client = MagicMock()
        ws = client.return_value.__aenter__.return_value
        ws.send = AsyncMock()
        ws.recv = AsyncMock(
            return_value=json.dumps(dict(channel="trades", data=[trade(tid=0, time=T - 1), trade()]))
        )
        with (
            patch("websockets.asyncio.client.connect", client),
            patch.object(live.time, "time_ns", return_value=T * 1_000_000),
        ):
            async with aclosing(live._watch(hl.URL)) as reader:
                self.assertEqual((await anext(reader))[2]["reason"], "PRECONNECT_TRADES")
                self.assertEqual((await anext(reader))[2]["tid"], "1")
        self.assertEqual(ws.send.await_count, 3)
        client.return_value.__aexit__.assert_awaited_once()

    @skipUnless(find_spec("websockets"), "optional live dependency")
    async def test_binance_bridges_and_requires_new_snapshot_on_disconnect(self):
        client = MagicMock()
        ws = client.return_value.__aenter__.return_value
        ws.recv = AsyncMock(
            side_effect=[
                json.dumps(diff(u=4)),
                json.dumps(diff()),
                json.dumps(diff(U=8, u=9, pu=6)),
                json.dumps(diff()),
            ]
        )
        with (
            patch("websockets.asyncio.client.connect", client),
            patch.object(live, "_get", return_value=initial()) as get,
        ):
            async with aclosing(live._watch(bn.DEPTH)) as reader:
                first = await anext(reader)
                with self.assertRaisesRegex(ValueError, "DEPTH_SEQUENCE_GAP"):
                    await anext(reader)
            async with aclosing(live._watch(bn.DEPTH)) as reader:
                self.assertEqual(await anext(reader), first)
            self.assertEqual(get.call_count, 2)

    async def test_cancellation_stops_all_feeds(self):
        active = set()

        async def idle(url=bn.OI):
            active.add(url)
            try:
                await asyncio.Event().wait()
                yield
            finally:
                active.remove(url)

        with patch.object(live, "_watch", idle), patch.object(live, "_interest", idle):
            task = asyncio.create_task(live.run(lambda *a: None))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(len(active), 4)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(active)
