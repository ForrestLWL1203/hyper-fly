"""Fixed, synthetic BTC workload for offline prompt comparisons across versions."""

from unittest import TestCase

from fly.decision.measurement import measure
from tests import test_decision_protection as protection
from tests.test_decision_protocol import reply
from tests.test_execution_plan import manage, price


def samples():
    for n in (0, 1, 5, 10, 17, -5):
        # Same account, strategy, market, clock and call count. Negative = irregular.
        case = protection.ProtectionContractTests()
        legs = [price(49000 + i * 10 + (i % 2 if n < 0 else 0), "0.0005")
                for i in range(abs(n))]
        request = manage(reduce=legs) if legs else reply(300, held=True)
        try:
            decisions = case.paper(
                reply(10, "OPEN", plan=protection.PLAN), request,
                reply(600, held=True), reply(900, held=True), strategy="aggressive",
            )
            if len(case.state.live()) != abs(n) or any(
                d["outcome"] not in ("APPROVED", "ACCEPTED") for d in decisions
            ):
                raise ValueError("INVALID_MEASUREMENT_SETUP")
            if not n:
                yield "flat", case.cuts[0][0], None
            yield str(n), case.cuts[-1][0], dict(request["reply"], id=case.cuts[1][1]["id"])
        finally:
            case.doCleanups()


class MeasurementTests(TestCase):
    def test_actual_frames_and_unknown_reasoning(self):
        results = {label: measure(frame, len, reply=out) for label, frame, out in samples()}
        self.assertEqual(set(results), {"flat", "0", "1", "5", "10", "17", "-5"})
        for key, result in results.items():
            self.assertEqual(result["input_text"], sum(result[x] for x in ("root", "system", "dynamic")))
            self.assertEqual(result["orders"] == 0, key in ("flat", "0"))
            self.assertGreater(result["market"], 0)
            self.assertIsNone(result["reasoning"])
            self.assertIsNone(result["non_reasoning"])
        frame = next(samples())[1]
        bill = dict(input_tokens=900, output_tokens=111, reasoning_tokens=33)
        self.assertEqual(measure(frame, len, usage=bill)["non_reasoning"], 78)
        del bill["reasoning_tokens"]
        self.assertIsNone(measure(frame, len, usage=bill)["non_reasoning"])
