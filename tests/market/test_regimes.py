"""Market-level scenarios. Triggering a review never implies a trade."""

from decimal import Decimal
import unittest

from fly.market.candles import HOUR, MINUTE
from fly.market.core import Market


def path(minutes, move, oscillation=0):
    """Bars with a known net change. Optional detours change only the path."""
    rows = []
    start = 50_000
    for i in range(1, minutes + 1):
        end = 50_000 + i * move
        if i < minutes:
            end += oscillation if (i // 5) % 2 else -oscillation
        rows.append(
            [(i - 1) * MINUTE, str(start), str(max(start, end)), str(min(start, end)), str(end), "1"]
        )
        start = end
    return rows


class MarketRegimes(unittest.TestCase):
    def setUp(self):
        self.market = Market()

    def step(self, t, kind, payload):
        row = {
            "kind": kind,
            "venue": "system" if kind == "clock" else "hl",
            "recv_ms": t,
            "payload": payload,
        }
        if kind in ("book", "trade"):
            row["exchange_ms"] = t
        reason, requests = self.market.step(row)
        self.assertIsNone(reason)
        return requests

    def trade(self, t, price, qty="0.01", side="BUY"):
        return self.step(t, "trade", dict(tid=str(t), side=side, px=str(price), qty=qty))

    def book(self, t, mid):
        return self.step(
            t, "book", dict(book_id=str(t), bids=[[str(mid - 1), "1"]], asks=[[str(mid + 1), "1"]])
        )

    def seed(self, t, rows):
        self.assertEqual(self.step(t, "seed", {"interval": "1m", "rows": rows}), [])

    def gradual(self, minutes, move):
        # Prewarm all but one minute. Connect books throughout the last
        # minute so a sparse sample can't masquerade as an abrupt move.
        rows = path(minutes, move)
        t, opening, _, _, closing, _ = rows[-1]
        self.seed(t, rows[:-1])
        self.assertEqual(self.trade(t, opening), [])
        for second in range(0, 60, 4):
            mid = int(opening) + move * second // 60
            self.assertEqual(self.book(t + second * 1000, mid), [])
        self.assertEqual(self.trade(t + MINUTE - 1, closing), [])
        before = self.market.snapshot()
        self.assertEqual(self.step(t + MINUTE, "clock", {}), [])
        # Only the next live trade evaluates the newly closed price path.
        [hit] = self.trade(t + MINUTE, closing)
        self.assertEqual(hit["efficiency"], "1.000000")
        self.assertEqual(hit["venue"], "hl")
        self.assertEqual(hit["recv_ms"], minutes * MINUTE)
        self.assertNotIn("action", hit)
        self.assertEqual(self.trade(t + MINUTE + 1, closing), [])
        self.assertEqual(self.trade(t + 2 * MINUTE, closing), [])
        self.assertEqual(before["through_cursor"], hit["seq"] - 2)
        return hit

    def test_hour_of_sustained_decline_without_shock(self):
        hit = self.gradual(60, -8)
        self.assertEqual(hit["reason"], "path_1h_bps")
        self.assertEqual(Decimal(hit["observed"]), -96)
        bar = self.market.snapshot()["venues"]["hl"]["candles"]["windows"]["1h"]["closed"]
        self.assertEqual(Decimal(bar["change_pct"]), Decimal("-0.96"))
        self.assertEqual((bar["open"], bar["close"]), ("50000", "49520"))

    def test_four_hour_rise_too_slow_for_one_hour_threshold(self):
        hit = self.gradual(240, 4)
        self.assertEqual(hit["reason"], "path_4h_bps")
        self.assertEqual(Decimal(hit["observed"]), 192)
        windows = self.market.snapshot()["venues"]["hl"]["candles"]["windows"]
        self.assertLess(Decimal(windows["1h"]["closed"]["change_pct"]), Decimal("0.75"))
        self.assertEqual(Decimal(windows["4h"]["closed"]["change_pct"]), Decimal("1.92"))

    def test_history_and_clock_alone_do_not_request_reviews(self):
        self.seed(HOUR, path(60, 8))
        self.assertEqual(self.step(HOUR + 1000, "clock", {}), [])
        self.assertEqual(self.step(HOUR + 2000, "clock", {}), [])
        snap = self.market.snapshot()["venues"]["hl"]
        self.assertIsNone(snap["flow"])
        self.assertEqual(snap["health"]["trade"]["status"], "unknown")
        self.assertEqual(snap["candles"]["windows"]["1h"]["closed"]["close"], "50480")

    def test_same_net_decline_with_large_oscillations(self):
        self.seed(HOUR, path(60, -8, oscillation=300))
        self.assertEqual(self.trade(HOUR, 49520), [])
        bar = self.market.snapshot()["venues"]["hl"]["candles"]["windows"]["1h"]["closed"]
        self.assertEqual(Decimal(bar["change_pct"]), Decimal("-0.96"))

    def test_interior_hole_blocks_both_paths_until_repaired(self):
        rows = path(240, -8)
        missing = rows.pop(207)
        self.seed(4 * HOUR, rows)
        self.assertEqual(self.trade(4 * HOUR, 48080), [])
        windows = self.market.snapshot()["venues"]["hl"]["candles"]["windows"]
        self.assertIsNone(windows["1h"]["closed"])
        self.assertIsNone(windows["4h"]["closed"])
        self.seed(4 * HOUR + 500, [missing])
        self.assertEqual(self.trade(4 * HOUR + 1000, 48080), [])
        hits = self.trade(4 * HOUR + MINUTE, 48080)
        self.assertEqual({h["reason"] for h in hits}, {"path_1h_bps", "path_4h_bps"})

    def test_fast_move_needs_neither_trades_nor_history(self):
        self.assertEqual(self.book(0, 50_000), [])
        [hit] = self.book(2000, 49_600)
        self.assertEqual(hit["reason"], "mid_10s_bps")
        self.assertEqual(Decimal(hit["observed"]), -80)
        self.assertEqual(hit["span_ms"], 2000)
        self.assertEqual(self.book(2200, 49_580), [])
        snap = self.market.snapshot()["venues"]["hl"]
        self.assertIsNone(snap["candles"]["windows"]["1h"]["closed"])
        self.assertEqual(Decimal(snap["mid_changes_pct"]["change_10s_pct"]), Decimal("-0.84"))

    def test_volume_surge_and_sell_imbalance_share_one_receipt(self):
        for second in range(900):
            self.assertEqual(
                self.trade(second * 1000, 50_000, side="BUY" if second % 2 else "SELL"), []
            )
        hits = self.trade(900000, 50_000, qty="5.41", side="SELL")
        values = {h["reason"]: Decimal(h["observed"]) for h in hits}
        self.assertEqual(values, {"volume_1m_multiple": 10, "flow_1m_imbalance_pct": -90})
        self.assertEqual({h["seq"] for h in hits}, {901})
        flow = self.market.snapshot()["venues"]["hl"]["flow"]
        self.assertEqual(Decimal(flow["volume_1m_vs_prev_14m"]), 10)
        self.assertEqual(Decimal(flow["seconds"]["60"]["quote_volume"]), 300_000)
        self.assertEqual(Decimal(flow["seconds"]["60"]["cvd_btc"]), Decimal("-5.4"))
        self.assertEqual(self.trade(900500, 50_000, side="SELL"), [])
