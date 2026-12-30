import json
import unittest
from copy import deepcopy
from decimal import Decimal, Inexact, localcontext

from fly.decision.quality import closed_quality
from fly.replay import load_json


def sample(*pairs):
    return [
        dict(
            plan_id=str(i),
            opened_ms=i * 1000,
            closed_ms=i * 1000 + held,
            net=Decimal(net),
            uncertain=False,
        )
        for i, (net, held) in enumerate(pairs)
    ]


class ClosedQualityTests(unittest.TestCase):
    def test_complete_sample_keeps_gap_loss_and_flat(self):
        rows = sample(("2", 6), ("8", 4), ("-8", 800), ("0", 999), ("2", 5))
        rows[2]["uncertain"] = True
        original = deepcopy(rows)
        result = closed_quality(rows)
        self.assertEqual(original, rows)
        self.assertEqual(
            result,
            dict(
                scope="all_closed_including_uncertain",
                rounds=5,
                uncertain_rounds=1,
                wins=3,
                losses=1,
                flats=1,
                net_usd="4",
                win_rate_pct="60",
                avg_net_usd="0.8",
                avg_win_usd="4",
                avg_loss_usd="8",
                payoff_ratio="0.5",
                profit_factor="1.5",
                max_loss_usd="8",
                max_loss_to_avg_win="2",
                net_without_best_win_usd="-4",
                median_win_hold_ms="5",
                median_loss_hold_ms="800",
            ),
        )

    def test_empty_and_flat(self):
        for rows in ([], sample(("-0.00", 0))):
            result = closed_quality(rows)
            self.assertEqual(result["net_usd"], "0")
            self.assertEqual(result["flats"], len(rows))
            for key in ("win_rate_pct", "avg_net_usd"):
                self.assertEqual(result[key], "0" if rows else None)
            for key in (
                "profit_factor",
                "payoff_ratio",
                "max_loss_to_avg_win",
                "net_without_best_win_usd",
            ):
                self.assertIsNone(result[key])

    def test_missing_classes_and_tied_best(self):
        up = closed_quality(sample(("10", 10), ("10", 11)))
        self.assertEqual(up["median_win_hold_ms"], "10.5")
        self.assertEqual(up["net_without_best_win_usd"], "10")
        for key in (
            "avg_loss_usd",
            "max_loss_usd",
            "profit_factor",
            "payoff_ratio",
            "median_loss_hold_ms",
        ):
            self.assertIsNone(up[key])
        down = closed_quality(sample(("-2.5", 1), ("-1", 0)))
        self.assertEqual(down["median_loss_hold_ms"], "0.5")
        self.assertEqual(down["profit_factor"], "0")
        for key in ("max_loss_to_avg_win", "avg_win_usd", "median_win_hold_ms", "payoff_ratio"):
            self.assertIsNone(down[key])
        self.assertEqual(load_json(json.dumps([up, down])), [up, down])

    def test_updated_net_and_local_precision(self):
        rows = sample(("1000", 1), ("-1000", 2), ("0", 3))
        self.assertEqual(closed_quality(rows)["flats"], 1)
        rows[2]["net"] = Decimal("-1E-20")
        normal = closed_quality(rows)
        with localcontext() as ctx:
            ctx.prec = 2
            ctx.traps[Inexact] = True
            self.assertEqual(closed_quality(rows), normal)
        self.assertEqual(normal["losses"], 2)
        self.assertEqual(normal["net_usd"], "-0.00000000000000000001")
        self.assertEqual(normal["net_without_best_win_usd"], "-1000.00000000000000000001")
