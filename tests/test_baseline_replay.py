"""Receive order, intervention boundaries and cost accounting of the offline comparison."""

from dataclasses import replace
from decimal import Decimal
import json
from unittest import TestCase

from fly.baseline.examples import Script, T, examples
from fly.baseline.replay import ARMS, Window
from fly.baseline.report import Meter, compare
from fly.strategies import payload


class ComparisonTests(TestCase):
    def setUp(self):
        self.name, self.tape, self.factory = next(examples())

    def run_window(self, tape, **options):
        options.setdefault("factory", self.factory)
        return compare(tape, model_id="stub.1", **options)

    def test_two_real_rounds_reproduce_identically_with_separate_accounts(self):
        data = self.run_window(self.tape)
        self.assertEqual(data, self.run_window(self.tape))
        json.dumps(data, allow_nan=False)
        self.assertFalse(data["manifest"]["wave"])
        self.assertEqual(set(data["groups"]), set(ARMS))
        self.assertEqual(len({r["market_id"] for r in data["initial_snapshot"].values()}), 1)
        self.assertEqual(data["initial_snapshot"]["A"]["supporting"], [])
        self.assertEqual(data["initial_snapshot"]["B"]["supporting"], ["RANGE"])
        ids = set()
        for trial in data["groups"].values():
            a, e, c = trial["account"], trial["entries"], trial["cost"]
            self.assertEqual((a["closed"], a["fills"], a["wins"], a["losses"]), (2, 4, 1, 1))
            self.assertEqual((a["pf"], a["return_pct"]), ("0.898215", "-0.077168"))
            self.assertEqual(e["cases"][0]["triggered_ms"], T + 1900)
            self.assertEqual((e["authorized"], e["triggered"], e["filled"]), (2, 1, 2))
            self.assertEqual((c["requests"], c["plans"]), (5, 3))
            self.assertIsNone(c["input_text_tokens"])
            self.assertIsNone(c["estimated_text_usd"])
            for d in trial["decisions"]:
                self.assertNotIn(d["command_id"], ids)
                ids.add(d["command_id"])
        self.assertEqual(data["deltas"]["plan_minus_legacy"]["return_pct"], "0")

    def test_misses_are_separate_from_wait_and_only_one_triggered(self):
        for name, tape, factory in list(examples())[1:3]:
            result = self.run_window(tape, factory=factory)
            for trial in result["groups"].values():
                e = trial["entries"]
                self.assertEqual((e["authorized"], e["filled"]), (1, 0))
                self.assertEqual(e["statuses"], {
                    "TRIGGERED_UNFILLED" if name == "beyond_limit" else "NOT_TRIGGERED": 1})
                self.assertEqual(e["triggered"], int(name == "beyond_limit"))
                self.assertIsNone(trial["account"]["pf"])
            self.assertEqual(result["groups"]["plan"]["cost"]["requests"], 1)
            if name == "beyond_limit":
                self.assertEqual(result["groups"]["legacy"]["cost"]["requests"], 2)

    def test_a_secondary_conflict_can_leave_one_arm_flat_without_touching_another(self):
        class Conflict(Script):
            def __call__(self, item):
                self.wait = item.get("baseline") == "B"
                return super().__call__(item)

        data = self.run_window(self.tape, factory=Conflict)
        groups = data["groups"]
        self.assertEqual(groups["B"]["entries"]["authorized"], 0)
        self.assertEqual(groups["B"]["account"]["fees_usd"], "0")
        self.assertEqual(groups["A"]["account"]["opened"], 1)
        self.assertIsNone(data["deltas"]["B_minus_A"]["pf"])

    def test_exclusive_end_is_not_an_implicit_close_or_order_arrival(self):
        rows = self.tape.rows[:10]
        self.assertEqual(rows[-1]["recv_ms"], T + 1980)
        before = self.run_window(Window(rows, T + 2000))
        after = self.run_window(Window(rows, T + 2001))
        for arm in ARMS:
            left = before["groups"][arm]
            right = after["groups"][arm]
            self.assertEqual(left["entries"]["statuses"], {"WORKING": 1})
            self.assertEqual(left["account"]["opened"], 0)
            self.assertEqual(right["account"]["unclosed"], 1)
            self.assertEqual(right["account"]["closed"], 0)
            self.assertIsNone(right["account"]["pf"])
            self.assertLess(Decimal(right["account"]["return_pct"]), 0)
            self.assertEqual(left["decisions"][0], right["decisions"][0])

    def test_snapshot_and_admitted_reply_ignore_future_packets(self):
        a = self.run_window(Window(self.tape.rows[:4], T + 1800))
        b = self.run_window(self.tape)
        self.assertNotEqual(a["manifest"]["market_hash"], b["manifest"]["market_hash"])
        self.assertEqual(a["initial_snapshot"], b["initial_snapshot"])
        for arm in ARMS:
            self.assertEqual(a["groups"][arm]["decisions"][0], b["groups"][arm]["decisions"][0])

    def test_no_trigger_and_no_phantom_request_on_unusable_tape(self):
        rows = self.tape.rows
        data = self.run_window(Window([rows[0], rows[4]], T + 2200))
        for result in data["groups"].values():
            self.assertEqual(result["cost"]["requests"], 0)
            self.assertEqual(result["entries"]["authorized"], 0)

    def test_meter_counts_close_plus_plan_once_and_no_estimate_for_late_reply(self):
        # Deterministic stand-in tokenizer returning ten units per message.
        meter = Meter(lambda _: 10, "fixed-test", ("1", "2"))
        group = self.run_window(self.tape, meter=meter)["groups"]["A"]
        c = group["cost"]
        self.assertEqual(c["purposes"], {"PLAN": 1, "HOLD": 2, "CLOSE": 2})
        self.assertEqual(c["tokens_per_plan"], "40")
        self.assertEqual(c["tokens_per_closed_round"], "100")
        self.assertEqual(c["estimated_text_usd"], "0.00025")
        self.assertEqual(c["provider_charges_usd"], "0")
        later = self.run_window(replace(self.tape, latency_ms=12000), meter=meter)["groups"]["A"]
        self.assertIsNone(later["cost"]["estimated_text_usd"])
        self.assertIsNone(later["decisions"][0]["action"])
        self.assertEqual(later["decisions"][0]["outcome"], "IN_FLIGHT")
        self.assertEqual(later["entries"]["requested"], 0)

    def test_unsafe_or_nonreproducible_inputs(self):
        rows = self.tape.rows
        for bad in ([rows[4], rows[0]], [dict(rows[0], seq=1), dict(rows[1], seq=3)],
                    [dict(rows[0], recv_ms=T - 1)]):
            with self.assertRaises(ValueError):
                Window(bad, T + 6000)
        with self.assertRaisesRegex(ValueError, "INVALID_RECEIPT_WINDOW"):
            Window(rows, rows[-1]["recv_ms"])
        with self.assertRaisesRegex(ValueError, "INVALID_BASELINE_INIT"):
            self.run_window(self.tape, init=dict(payload("aggressive"), position={"qty": "1"}))
        shared = Script()
        with self.assertRaisesRegex(ValueError, "STUB_DRIFT"):
            self.run_window(self.tape, factory=lambda: shared)
