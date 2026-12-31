"""Executable quotes, time-causal aggregates and independent observation requests."""

from decimal import Decimal as D
import unittest

from fly.market.core import Market
from fly.market.model import Policy, canonical

T = 1_800_000_000_000


def row(kind, at, payload, venue="hl", delay=0):
    return dict(
        recv_ms=T + at,
        exchange_ms=T + at - delay if kind in ("book", "trade", "context") else None,
        venue=venue,
        kind=kind,
        payload=payload,
    )


def book(at=0, mid=50000, venue="hl", qty="0.1", count=10, delay=0, identity=None):
    return row(
        "book",
        at,
        dict(
            book_id=identity or f"b{at}",
            bids=[[str(mid - i), qty] for i in range(1, count + 1)],
            asks=[[str(mid + i), qty] for i in range(1, count + 1)],
        ),
        venue,
        delay,
    )


def trade(at, side="BUY", qty="1", px="50000", tid=None, venue="hl", delay=0):
    return row("trade", at, dict(tid=tid or str(at), side=side, qty=qty, px=px), venue, delay)


def gap(at, stream, active=True, venue="hl"):
    return row("gap", at, dict(stream=stream, active=active, reason="test"), venue)


def watch(at=0, metric="mid", value="50000", expires=None):
    p = dict(conditions=[dict(metric=metric, id="condition", operator="<=", value=value)])
    if expires is not None:
        p["until_ms"] = T + expires
    return row("watch", at, p, "system")


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        self.market = Market()

    def step(self, *rows):
        hits = []
        for r in rows:
            reason, events = self.market.step(r)
            self.assertIsNone(reason)
            hits += events
        return hits

    def view(self, t=None):
        return self.market.snapshot(None if t is None else T + t)["venues"]["hl"]

    def test_visible_versus_covered_liquidity(self):
        self.step(book())
        levels = self.view()["book"]["bands_bps"]
        self.assertTrue(levels["1"]["bids"]["complete"])
        self.assertFalse(levels["5"]["asks"]["complete"])
        self.assertIsNone(levels["5"]["bid_ask_ratio"])
        self.assertGreater(levels["5"]["asks"]["visible_quote"], 0)
        self.assertEqual(levels["1"]["bids"]["visible_quote"], D("24998.5"))

    def test_nonconsuming_quotes_can_have_partial_fills(self):
        self.step(book(), book(1, 40000, "binance"))
        q = self.market.quote("BUY", "2")
        self.assertEqual(q["filled_btc"], 1)
        self.assertEqual(q["remaining_btc"], 1)
        self.assertEqual(D(q["average_px"]), D("50005.5"))
        self.assertEqual(self.market.quote("BUY", "2"), q)
        self.assertEqual(self.market.quote("SELL", "0.3", "49999")["filled_btc"], D("0.1"))
        self.assertEqual(self.market.quote("BUY", "0.3", "49999")["filled_btc"], 0)
        with self.assertRaises(ValueError):
            self.market.quote("BUY", "2", as_of=T + 5001)

    def test_trade_invalidates_old_book_for_preview(self):
        self.step(book(), row("context", 2, {"mark": "50000"}), trade(10, "SELL", px="49999"))
        self.assertFalse(self.market.snapshot()["execution"]["fresh_book_and_mark"])
        self.step(book(11, delay=3))
        with self.assertRaisesRegex(ValueError, "STALE_EXECUTION"):
            self.market.quote("SELL", "0.01")
        self.step(book(12))
        self.assertTrue(self.market.snapshot()["execution"]["fresh_book_and_mark"])

    def test_source_timestamps_and_multiple_fields_independent(self):
        data = row(
            "context", 0, {"mark": "50050", "index": "50000", "funding": "-0.00001", "oi": "123"}
        )
        data["exchange_ms"] = None
        self.step(data)
        s = self.view()
        self.assertIsNone(s["health"]["mark"]["lag_ms"])
        self.assertEqual(D(s["context"]["basis_bps"]), 10)
        self.step(row("context", 16000, {"oi": "124"}))
        s = self.view()
        self.assertIsNone(s["context"]["mark"])
        self.assertEqual(s["context"]["oi"], 124)

    def test_oi_alert_requires_history(self):
        for i in range(5):
            self.assertFalse(self.step(row("context", 60000 * i, {"oi": "100"})))
        [hit] = self.step(row("context", 300000, {"oi": "96"}))
        self.assertEqual(hit["reason"], "oi_5m_bps")
        self.assertEqual(D(hit["observed"]), -400)
        self.assertEqual(D(self.view()["context"]["oi_change_5m_pct"]), -4)

    def test_signed_flow_and_bucket_cutoff(self):
        self.step(trade(1, qty="0.1"), trade(2, "SELL", "0.3", "50010"), trade(59001, qty="0.05"))
        v = self.view()["flow"]["seconds"]["60"]
        self.assertEqual(v["cvd_btc"], D("-0.15"))
        self.assertEqual(v["buy_quote"], D("7500"))
        self.assertEqual(v["net_quote"], D("-7503"))
        self.assertEqual(v["prints"], 3)
        self.assertEqual(self.view(60000)["flow"]["seconds"]["60"]["prints"], 1)

    def test_future_virtual_clock_cannot_consume_live_flow(self):
        self.step(trade(0))
        start = canonical(self.market.snapshot())
        self.assertEqual(self.view(1200000)["flow"]["seconds"]["60"]["prints"], 0)
        self.assertEqual(canonical(self.market.snapshot()), start)
        self.step(trade(1))
        self.assertEqual(self.view()["flow"]["seconds"]["60"]["prints"], 2)

    def test_stream_gap_resets_flow_and_stale_print_cannot_recover_it(self):
        self.step(trade(0), gap(1000, "trade"))
        self.assertIsNone(self.view()["flow"])
        self.assertEqual(self.market.step(trade(1100))[0], "during_gap")
        self.step(gap(1200, "trade", False))
        self.assertEqual(self.market.step(trade(1300, delay=400))[0], "before_gap")
        self.step(trade(1500, "SELL", "2"))
        self.assertEqual(self.view()["flow"]["cvd_btc"], -2)
        self.assertFalse(self.view()["flow"]["seconds"]["60"]["full_history"])

    def test_sparse_prints_cover_full_windows_without_reviving_last_price(self):
        # Both actual inter-trade pauses and the exchange-to-receipt delay can
        # exceed the price TTL between observations on a healthy connection.
        self.step(trade(0), trade(1, "SELL"))
        for i in range(150):
            self.step(trade(i * 6000 + 1000, "BUY" if i % 2 else "SELL", delay=500))
        self.step(book(900000))
        hl = self.market.venues["hl"]
        data = self.view()
        self.assertEqual(data["health"]["trade"]["status"], "stale")
        self.assertIsNone(hl.metric("price", self.market.now))
        self.assertIsNone(data["flow"]["last_px"])
        self.assertEqual(data["flow"]["since_ms"], T)
        self.assertEqual(hl.flow_reset_reason, "cold_start")
        self.assertEqual(data["flow"]["cvd_btc"], 0)
        for width, prints in ((300, 50), (900, 150)):
            window = data["flow"]["seconds"][str(width)]
            self.assertTrue(hl.flow_ready(self.market.now, width))
            self.assertTrue(window["full_history"])
            self.assertEqual(window["prints"], prints)
            self.assertEqual(D(window["buy_pct"]), 50)
        self.step(gap(900001, "trade"), gap(900002, "trade", False), trade(900003))
        self.assertEqual(hl.flow_reset_reason, "explicit_gap")
        self.assertFalse(hl.flow_ready(self.market.now))
        self.assertFalse(self.view()["flow"]["seconds"]["300"]["full_history"])

    def test_only_shared_socket_frames_bridge_no_trade_periods(self):
        self.step(trade(0), trade(0, venue="binance"))
        for t in range(10000, 300001, 10000):
            self.step(book(t), book(t, venue="binance"), row("context", t, {"oi": "3"}, "binance"))
        hl, bn = (self.market.venues[v] for v in ("hl", "binance"))
        # No prints left in the window. A complete empty window is not a signal.
        self.assertFalse(hl.flow_ready(self.market.now))
        self.assertTrue(self.view()["flow"]["seconds"]["300"]["full_history"])
        self.step(trade(300001), trade(300001, venue="binance"))
        self.assertTrue(hl.flow_ready(self.market.now))
        self.assertFalse(bn.flow_ready(self.market.now))
        for t in range(310000, 600001, 10000):
            self.step(row("context", t, {"mark": "50000"}, "binance"))
        self.step(trade(600002, venue="binance"))
        self.assertTrue(bn.flow_ready(self.market.now))
        self.assertFalse(hl.flow_ready(self.market.now))
        self.step(book(600003), trade(600004))
        self.assertEqual(hl.flow_reset_reason, "socket_timeout")
        self.assertFalse(hl.flow_ready(self.market.now))

    def test_missing_trade_invalidates_coverage_but_duplicate_does_not(self):
        for t in range(0, 300001, 10000):
            self.step(trade(t))
        hl = self.market.venues["hl"]
        self.assertEqual(self.market.step(trade(300000))[0], "duplicate")
        self.assertTrue(hl.flow_ready(self.market.now))
        self.assertEqual(self.market.step(trade(300001, delay=6000))[0], "late")
        self.assertEqual(hl.flow_reset_reason, "rejected_trade")
        self.assertFalse(hl.flow_ready(self.market.now))
        self.assertIsNone(hl.metric("volume_1m", self.market.now))
        self.step(trade(300002))
        self.assertEqual(self.view()["flow"]["since_ms"], T + 300002)
        self.assertFalse(self.view()["flow"]["seconds"]["300"]["full_history"])

    def test_volume_watch_requires_continuous_history_after_silence(self):
        self.step(watch(metric="volume_1m", value="1000000"), trade(0))
        self.assertEqual(self.view(60000)["health"]["trade"]["status"], "stale")
        self.assertFalse(self.step(trade(61001, qty="0.01")))
        flow = self.view()["flow"]
        self.assertEqual(flow["seconds"]["60"]["prints"], 1)
        self.assertFalse(flow["seconds"]["60"]["full_history"])
        self.assertEqual(flow["since_ms"], T + 61001)
        for t in range(66001, 121001, 5000):
            self.assertFalse(self.step(trade(t, qty="0.01")))
        [hit] = self.step(trade(121001, qty="0.01"))
        self.assertEqual(hit["reason"], "watch")
        self.assertTrue(self.view()["flow"]["seconds"]["60"]["full_history"])

    def test_silence_does_not_count_as_relative_volume_baseline(self):
        self.step(trade(0), trade(55000))
        self.assertFalse(self.step(trade(900000, qty="100")))
        flow = self.view()["flow"]
        self.assertIsNone(flow["volume_1m_vs_prev_14m"])
        self.assertFalse(flow["seconds"]["900"]["full_history"])

    def test_late_duplicate_conflict_and_crossed_input(self):
        self.step(trade(6000))
        for updated, reason in [
            (trade(6000), "duplicate"),
            (trade(6000, qty="5"), "conflict"),
            (trade(6001, delay=2), "out_of_order"),
            (trade(6002, delay=6000), "late"),
            (trade(6003, delay=-1), "future_time"),
        ]:
            self.assertEqual(self.market.step(updated), (reason, []))
        self.assertEqual(self.view()["flow"]["cvd_btc"], 1)
        bad = book(6010)
        bad["payload"]["asks"][0][0] = "49990"
        with self.assertRaisesRegex(ValueError, "CROSSED_BOOK"):
            self.market.step(bad)
        self.assertEqual(self.market.seq, 6)

    def test_alignment_and_degraded_reference(self):
        self.step(book(), book(1600, 51000, "binance"))
        self.assertFalse(self.market.snapshot()["comparison"]["aligned"])
        [hit] = self.step(book(1610))
        self.assertEqual(hit["reason"], "venue_spread_bps")
        self.assertLess(D(hit["observed"]), 0)
        self.step(gap(1700, "book", venue="binance"))
        self.assertIsNone(self.market.snapshot()["comparison"]["hl_over_binance_bps"])
        self.assertEqual(self.market.quote("SELL", "1")["filled_btc"], 1)

    def test_watch_rearm_expire_replace_and_no_action(self):
        hits = self.step(watch(expires=50), book(0, 50001), book(1), book(2), book(3, 50002), book(4))
        self.assertEqual([x["reason"] for x in hits], ["watch", "watch"])
        self.assertFalse(self.step(book(5, 50001), book(50)))
        self.assertFalse(self.market.snapshot()["watch"])
        self.assertEqual(len(self.step(watch(55))), 1)
        self.assertTrue(all("action" not in x for x in hits))
        with self.assertRaises(ValueError):
            self.market.step(watch(56, metric="untrusted_code"))

    def test_sharp_and_depth_notices_are_symmetric_and_edge_triggered(self):
        for sign in (1, -1):
            self.market = Market()
            for i in range(10):
                self.step(book(i * 1000))
            hits = self.step(book(10000, 50000 + sign * 800, qty="0.01"))
            self.assertEqual(
                {h["reason"] for h in hits}, {"mid_10s_bps", "mid_1m_bps", "top5_loss_10s_pct"}
            )
            self.assertFalse(self.step(book(10100, 50000 + sign * 800, qty="0.01")))
            self.assertEqual(
                self.view()["book"]["bids"]["largest_visible"]["visible_since_ms"], T + 10000
            )

    def test_observation_config_is_typed(self):
        self.market = Market(Policy.parse({"jump_10s_bps": "1"}))
        self.assertEqual(len(self.step(book(), book(1, 50010))), 1)
        for opts in (
            {"allow_trade": True},
            {"book_ms": False},
            {"depth_loss_pct": "200"},
            {"volume_multiple": "NaN"},
        ):
            with self.assertRaises(ValueError):
                Policy.parse(opts)

    def test_fee_observation_does_not_create_cash_flow(self):
        self.step(row("context", 10, {"funding": "0.0001"}))
        self.assertIsNone(self.view()["settlement"])
        p = dict(settlement_ms=T, oracle_px="50000", rate="-0.0004")
        self.step(row("settlement", 1000, p))
        self.assertEqual(self.market.step(row("settlement", 1001, p))[0], "duplicate")
        self.assertEqual(self.view()["settlement"]["rate"], "-0.0004")
        with self.assertRaises(ValueError):
            self.market.step(row("settlement", 1100, dict(p, settlement_ms=T + 1101)))
