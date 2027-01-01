"""Synthetic confirmed endpoints. Pivot discovery is tested separately."""

import json
import unittest
from decimal import localcontext

from fly.market.candles import HOUR
from fly.market.wave_rules import evaluate


def bar(i, close, *, low=None, high=None):
    return dict(open_ms=i * HOUR, open=str(close), close=str(close),
                high=str(high if high is not None else close),
                low=str(low if low is not None else close))


def chain(prices, *, short=False):
    points, bars = [], []
    for i, px in enumerate(prices):
        points.append(dict(id=f"p{i}", open_ms=i * HOUR, confirmed_ms=(i + 1) * HOUR,
                           px=str(px), kind="HIGH" if i % 2 != short else "LOW"))
        bars.append(bar(i, px))
    return points, bars


class WaveRules(unittest.TestCase):
    def test_reclaim_strict_both_directions(self):
        for short, origin, end, edge, close, equal in (
            (False, 48000, 49000, 49300, 49301, "51000"),
            (True, 52000, 51000, 50700, 50699, "49000"),
        ):
            with self.subTest(short=short):
                points, bars = chain([origin, 50000, end], short=short)
                bars[2]["low" if short else "high"] = str(edge)
                bars.append(bar(3, edge))
                points[2]["confirmed_ms"] = 4 * HOUR + 700
                out = evaluate(points, bars)
                self.assertEqual(out["direction"], "SHORT" if short else "LONG")
                self.assertEqual((out["a"], out["b"], out["retracement"]), ("2000", "1000", "0.5"))
                self.assertEqual(out["projections"]["a"]["1"], equal)
                self.assertEqual(out["projections"]["b"]["1"], "50000")
                self.assertEqual(out["projection_anchor"], "p2")
                self.assertEqual(out["segment_ms"], [HOUR, HOUR])
                self.assertEqual(out["confirmation_delay_ms"][-1], HOUR * 2 + 700)
                self.assertEqual(out["reclaim_level"], str(edge))
                self.assertFalse(out["reclaimed"])
                self.assertIsNone(out["first_reclaim_open_ms"])
                self.assertEqual([r["status"] for r in out["interpretations"]], ["POSSIBLE"] * 2)
                self.assertEqual(out, json.loads(json.dumps(out)))
                bars.append(bar(4, close))
                self.assertTrue(evaluate(points, bars)["reclaimed"])
                bars.append(bar(5, edge))
                later = evaluate(points, bars)
                self.assertFalse(later["reclaimed"])
                self.assertEqual(later["first_reclaim_open_ms"], 4 * HOUR)
                self.assertIsNone(out["first_reclaim_open_ms"])

    def test_late_revisit_is_not_backdated_to_the_event_bucket(self):
        points, bars = chain([48000, 50000, 49000])
        bars.extend([bar(3, 49100, high=50000), bar(4, 49100, high=50000)])
        bars[3]["available_ms"] = 9 * HOUR + 123
        bars[4]["available_ms"] = 5 * HOUR
        out = evaluate(points, bars)
        self.assertEqual(out["first_revisit_open_ms"], 3 * HOUR)
        self.assertEqual(out["first_revisit_available_ms"], 9 * HOUR + 123)
        self.assertIsNone(out["first_invalidation_available_ms"])

    def test_local_breach_latches_separately_from_reclaim_and_revisit(self):
        for short, prices, touch, breach, rebound in (
            (False, [48000, 50000, 49000], 49000, 48999, 49500),
            (True, [52000, 50000, 51000], 51000, 51001, 50500),
        ):
            points, bars = chain(prices, short=short)
            bars.append(bar(3, touch))
            self.assertFalse(evaluate(points, bars)["local_invalidated"])
            bars.append(bar(4, breach))
            bars.append(bar(5, rebound))
            out = evaluate(points, bars)
            self.assertTrue(out["local_invalidated"])
            self.assertTrue(out["reclaimed"])
            self.assertFalse(out["revisited"])
            self.assertEqual(out["first_invalidation_open_ms"], 4 * HOUR)
            self.assertEqual(out["interpretations"][0]["status"], "POSSIBLE")
            bars.extend([bar(6, 50000), bar(7, rebound)])
            self.assertEqual(evaluate(points, bars)["first_revisit_open_ms"], 6 * HOUR)
            both = evaluate(points, bars[:3] + [bar(3, rebound, low=48000, high=52000)])
            self.assertEqual(both["first_revisit_open_ms"], both["first_invalidation_open_ms"])
            self.assertTrue(both["revisited"] and both["local_invalidated"])

    def test_origin_equality_and_b_path(self):
        for short, origin, breach, end in (
            (False, 48000, 47999, 49000), (True, 52000, 52001, 51000),
        ):
            points, bars = chain([origin, 50000, origin], short=short)
            impulse, ab = evaluate(points, bars)["interpretations"]
            self.assertEqual(impulse["status"], "EXCLUDED")
            self.assertEqual(ab["status"], "POSSIBLE")
            self.assertIn("B_TOUCHED_A_ORIGIN", ab["disputes"])
            points[2].update(open_ms=3 * HOUR, confirmed_ms=4 * HOUR, px=str(end))
            bars[2:] = [bar(2, breach), bar(3, end)]
            impulse, ab = evaluate(points, bars)["interpretations"]
            self.assertEqual(impulse["status"], "POSSIBLE")
            self.assertEqual(ab["status"], "EXCLUDED")
            self.assertEqual(ab["conflicts"], ["B_CROSSED_A_ORIGIN"])
            bars[1]["high" if short else "low"] = str(breach)
            bars[2] = bar(2, end)
            ab = evaluate(points, bars)["interpretations"][1]
            self.assertEqual(ab["status"], "POSSIBLE")
            self.assertIn("P1_INTRABAR_ORDER_UNKNOWN", ab["disputes"])

    def test_impulse_waits_for_each_endpoint(self):
        for short in (False, True):
            for prices, expected in (
                ([100, 140, 120, 140], "P3_NOT_BEYOND_P1"),
                ([100, 140, 120, 160, 140], "P4_OVERLAPS_P1"),
                ([100, 140, 120, 150, 145, 195], "THIRD_SHORTEST_RELATIVE"),
            ):
                if short:
                    prices = [300 - px for px in prices]
                points, bars = chain(prices, short=short)
                prior = evaluate(points[:-1], bars)
                self.assertIsNone(prior["third_length"])
                impulse = prior["interpretations"][0]
                self.assertIn("THIRD_LENGTH", impulse["pending"])
                self.assertEqual(impulse["status"], "POSSIBLE")
                impulse = evaluate(points, bars)["interpretations"][0]
                self.assertEqual(impulse["status"], "EXCLUDED")
                self.assertEqual(impulse["conflicts"], [expected])

    def test_percentages_primary_metric_tie_and_disagreement(self):
        for p3, rank, expected in (
            (131, "SHORTEST", "EXCLUDED"), (132, "TIED_SHORTEST", "POSSIBLE"),
            ("132.00000000000000000000000000001", "NOT_SHORTEST", "POSSIBLE"),
        ):
            with localcontext() as ctx:
                ctx.prec = 4
                out = evaluate(*chain([100, 120, 110, p3, 130, 170]))
            self.assertEqual(out["third_length"]["relative"], rank)
            self.assertEqual(out["third_length"]["absolute"], "NOT_SHORTEST")
            impulse = out["interpretations"][0]
            self.assertEqual(impulse["pending"], [])
            self.assertEqual(impulse["status"], expected)
            self.assertEqual("THIRD_TIED_SHORTEST" in impulse["disputes"], p3 == 132)
            self.assertEqual("LENGTH_METRIC_DISAGREEMENT" in impulse["disputes"], rank != "NOT_SHORTEST")

    def test_rounded_equal_ratios_cannot_hide_strict_counterexample(self):
        prices = [1, "1.500000000000000000000000000001", "1.000000000000000000000000000002",
                  "1.500000000000000000000000000004", "1.500000000000000000000000000003", 3]
        out = evaluate(*chain(prices))
        length = out["third_length"]
        self.assertEqual(length["ratios_135"][0], length["ratios_135"][1])
        self.assertEqual(length["relative"], "SHORTEST")
        self.assertEqual(length["absolute"], "NOT_SHORTEST")
        self.assertEqual(out["interpretations"][0]["status"], "EXCLUDED")

    def test_research_band_never_excludes_and_nonpositive_levels_absent(self):
        for px, inside in ((179, True), (180, True), (181, False), (130, True), (129, False)):
            out = evaluate(*chain([100, 200, px]))
            self.assertEqual(out["retracement_in_band"], inside)
            self.assertEqual([r["status"] for r in out["interpretations"]], ["POSSIBLE"] * 2)
        out = evaluate(*chain([300, 100, 200], short=True))
        self.assertNotIn("1", out["projections"]["a"])
        self.assertNotIn("1.618", out["projections"]["a"])
        self.assertEqual(out["projections"]["b"]["0.618"], "138.2")

    def test_malformed_chain_never_yields_structure(self):
        for prices in ([1, 2], [1, 1, 2], [1, 3, 3], [1, 3, 4], [0, 3, 2], [1, 3, 2, 4, 3, 5, 4]):
            with self.assertRaises(ValueError):
                evaluate(*chain(prices))
        for bad in (dict(confirmed_ms=0), dict(open_ms=HOUR), dict(kind="HIGH"), dict(px="4")):
            points, bars = chain([1, 3, 2])
            points[-1].update(bad)
            with self.assertRaises(ValueError):
                evaluate(points, bars)
        points, bars = chain([1, 3, 2])
        with self.assertRaisesRegex(ValueError, "DISCONTINUOUS"):
            evaluate(points, bars + [bar(4, 2)])
