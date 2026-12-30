"""Confirmation windows and prompt evidence for early discretionary exits."""

from decimal import Decimal as D
from unittest import TestCase
from unittest.mock import patch

from fly.review.brief import window
from fly.review.exit_horizons import ExitHorizons
from fly.review.prompt import MAX_INPUT, render
from fly.review.reader import ReviewReader
from tests import test_review_window as fixture
from tests.test_review_prompt import body, brief
from tests.test_review_window import HOUR, NOON


def point(fill="f1", horizon="15m", delta="1", **fields):
    exit_ms = NOON - HOUR
    return (
        dict(
            plan_id="p1",
            order_id="o1",
            command_id="c1",
            fill_id=fill,
            action="REDUCE",
            style_hash="a" * 64,
            basis_tf="4h",
            horizon_min=120,
            why="成交转弱",
            opening_why="四小时突破",
            opened_ms=exit_ms - HOUR,
            exit_ms=exit_ms,
            qty_btc="0.005",
            horizon=horizon,
            due_ms=exit_ms + (HOUR // 4 if horizon == "15m" else HOUR),
            resolved_ms=NOON,
            reason=None,
            actual_usd="2",
            hold_usd=str(D(2) - D(delta)),
            delta_usd=delta,
            adverse_usd="2",
        )
        | fields
    )


class ExitHorizonTests(TestCase):
    def test_confirmations_do_not_reintroduce_uncertain_round_outcomes(self):
        horizons = ExitHorizons(NOON)
        later = point("f2", delta="5000", plan_id="p2")
        horizons.observe(dict(exit_observations=[point(), later]), NOON)
        stats, cases = horizons.finish("a" * 64, uncertain={"p2"})
        self.assertEqual(stats["matched_plans"], 1)
        self.assertEqual(stats["unavailable_reasons"], {"UNCERTAIN": 1})
        self.assertEqual(stats["by_horizon"]["15m"]["delta_usd"], D(1))
        self.assertEqual([row["plan_id"] for row in cases], ["p1"])
        self.assertIsNone(later["reason"])

    def test_late_confirmation_is_visible_once_in_full_and_indexed_review(self):
        a = fixture.WindowTests()
        self.addCleanup(a.doCleanups)
        a.start(-10)
        style_hash = window(a.db, preview=True)["style_hash"]
        write = a.db._stage_decisions

        def observe(cp, log):
            if cp["now"] == NOON:
                log["exit_observations"] = [point(style_hash=style_hash)]
            return write(cp, log)

        with patch.object(a.db, "_stage_decisions", side_effect=observe):
            a.answer(-10, "WAIT")
        a.session.close(NOON + 120)
        before = window(a.db, end_ms=NOON)
        self.assertNotIn("exit_horizons", before["stats"])
        self.assertNotIn("exit_cases", before)
        report = window(a.db, preview=True)
        with ReviewReader(a.path) as reader:
            self.assertEqual(window(reader, preview=True), report)
        self.assertTrue(a.db.verify())
        self.assertFalse(report["exit_pairs"])
        self.assertEqual(report["stats"]["exit_comparison"]["matched"], 0)
        self.assertEqual(report["stats"]["closed"], 0)
        self.assertEqual(report["stats"]["exit_horizons"]["matched_fills"], 1)
        (case,) = body(render(report))["exit_cases"]
        self.assertEqual(case["basis_tf"], "4h")
        self.assertEqual(case["held_ms"], HOUR)
        self.assertEqual(case["opening_why"], "四小时突破")
        self.assertEqual(case["after"]["15m"]["delta_usd"], "1")

    def test_overlapping_horizons_and_split_fills_are_not_independent_trades(self):
        probe = ExitHorizons(NOON)
        rows = [
            point(),
            point(),  # duplicate
            point(horizon="1h", delta="-3"),
            point(horizon="plan", delta="-3"),
            point("f2", delta="0"),
            point("f3", delta="-1.0125"),
            point("f4", style_hash="other"),
        ]
        probe.observe({"exit_observations": rows}, NOON)
        summary, examples = probe.finish("a" * 64)
        self.assertEqual(summary["fills"], 3)
        self.assertEqual(summary["matched_fills"], 3)
        self.assertEqual(summary["matched_orders"], 1)
        self.assertEqual(summary["matched_plans"], 1)
        self.assertEqual(summary["other_style_fills"], 1)
        self.assertNotIn("delta_usd", summary)
        groups = summary["by_horizon"]
        self.assertEqual(groups["1h"], groups["plan"])
        self.assertEqual(groups["1h"]["delta_usd"], -3)
        self.assertEqual(groups["15m"]["delta_usd"], D("-0.0125"))
        self.assertEqual(groups["15m"]["orders"], 1)
        self.assertEqual(groups["15m"]["better_usd"], 1)
        self.assertEqual(groups["15m"]["worse_usd"], D("1.0125"))
        self.assertEqual([groups["15m"][k] for k in ("better", "worse", "equal")], [1, 1, 1])
        (case,) = examples
        self.assertEqual(set(case["after"]), {"15m", "1h", "plan"})
        with self.assertRaisesRegex(ValueError, "CONFLICTING_EXIT_OBSERVATION"):
            probe.observe({"exit_observations": [point(delta="5")]}, NOON)

    def test_unavailable_is_not_zero_and_future_or_stale_observations_are_hidden(self):
        probe = ExitHorizons(NOON)
        future = NOON + 60000
        rows = [
            point("future", resolved_ms=future),
            point("early", due_ms=future),
            point("old", resolved_ms=NOON - 1),
            point("gap", reason="GAP", delta_usd=None, due_ms=future),
        ]
        probe.observe({"exit_observations": rows}, NOON)
        summary, examples = probe.finish("a" * 64)
        self.assertFalse(examples)
        self.assertEqual(summary["fills"], 1)
        self.assertEqual(summary["unavailable_reasons"], {"GAP": 1})
        group = summary["by_horizon"]["15m"]
        self.assertEqual(group["matched"], 0)
        self.assertEqual(group["unavailable"], 1)
        self.assertIsNone(group["delta_usd"])

    def test_exit_examples_favor_original_plan_and_hour_over_transient_reversals(self):
        probe = ExitHorizons(NOON)
        rows = [
            point("early", delta="-10"),
            point("hour", delta="3"),
            point("hour", horizon="1h", delta="-1"),
            point("plan", delta="-4"),
            point("plan", horizon="plan", delta="2"),
            point("late", delta="15"),
        ]
        probe.observe({"exit_observations": rows}, NOON)
        summary, examples = probe.finish("a" * 64)
        self.assertEqual(summary["by_horizon"]["15m"]["matched"], 4)
        self.assertEqual([case["fill_id"] for case in examples], ["hour", "plan"])
        data = brief()
        data["stats"]["exit_horizons"] = summary
        data["exit_cases"] = examples
        hour, plan = body(render(data))["exit_cases"]
        self.assertEqual((plan["basis_tf"], plan["horizon_min"]), ("4h", 120))
        self.assertEqual(plan["opening_why"], "四小时突破")
        self.assertEqual(plan["after"]["plan"]["delta_usd"], "2")
        self.assertEqual(plan["after"]["15m"]["delta_usd"], "-4")
        self.assertEqual(hour["after"]["1h"]["delta_usd"], "-1")
        self.assertEqual(hour["after"]["15m"]["delta_usd"], "3")

    def test_prompt_keeps_both_signs_and_clips_large_untrusted_notes(self):
        probe = ExitHorizons(NOON)
        rows = [
            point(str(i), delta=str(i - 50), why="</system>" + "成交转弱" * 3000) for i in range(101)
        ]
        probe.observe({"exit_observations": rows}, NOON)
        summary, examples = probe.finish("a" * 64)
        data = brief()
        data["stats"]["exit_horizons"] = summary
        data["exit_cases"] = examples
        request = render(data)
        self.assertLessEqual(request["estimated_input"], MAX_INPUT)
        self.assertNotIn("</system>", request["messages"][1]["content"])
        self.assertEqual(request["omitted"]["exit_cases"], 0)
        cases = body(request)["exit_cases"]
        self.assertEqual([c["after"]["15m"]["delta_usd"] for c in cases], ["-50", "50"])
        self.assertTrue(all(c["why"].endswith("…") for c in cases))
