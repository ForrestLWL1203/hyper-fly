from decimal import Decimal
import unittest

from fly.runtime.attribution import rounds
from fly.runtime.performance import report
from tests.support import events
from tests.test_controls import send
from tests.test_ioc import drive


def decision(action, **fields):
    return dict(action=action, outcome="APPROVED", provider="mock") | fields


class RoundAttributionTests(unittest.TestCase):
    def test_mixed_managers_and_repeated_legs_do_not_reassign_entry(self):
        state, _ = drive(events("ladder_stop"))
        metadata = dict(provider="gpt", model="a", thinking="low", style="s1", template="t1",
                        config_version=1, trader="aggressive")
        dispatched = dict(
            open=decision("OPEN", **metadata),
            ladder=decision("REDUCE", **metadata),
            protect=decision("PROTECT", plan_id="long", **(metadata | dict(config_version=2))),
            wait=decision("WAIT", outcome="ACCEPTED", plan_id="long", provider="ds", model="b"),
            rejected=decision("CLOSE", outcome="REJECTED", plan_id="long"),
            flat=decision("WAIT"),
        )
        row = rounds(state, dispatched)["long"]
        self.assertEqual(row["entry"], dict(
            provider="gpt", model="a", thinking="low", style_hash="s1", template_hash="t1",
            config_version=1, trader="aggressive",
        ))
        self.assertEqual([(r["model"], r["config_version"]) for r in row["participants"]],
                         [("a", 1), ("a", 2), ("b", None)])
        self.assertTrue(row["mixed"])
        self.assertFalse(row["incomplete"])

    def test_expiry_inherits_last_open_authorization_only_after_a_fill(self):
        seq = [e for e in events("alo_expiry_ioc") if e.kind != "Trade"]
        pending, _ = drive(seq[:4])
        state, _ = drive(seq)
        dispatched = dict(original=decision("OPEN", provider="ds"), open=decision("OPEN"))
        self.assertEqual(rounds(pending, dispatched), {})
        # A replaced quote can itself expire. The original issuer never filled.
        state.orders["open"].origin = "REPLACE"
        state.orders["open"].parent = "original"
        row = rounds(state, dispatched)["open"]
        self.assertEqual(row["entry"]["provider"], "mock")
        self.assertIsNone(row["entry"]["model"])
        self.assertEqual(row["participants"], [row["entry"]])
        self.assertFalse(row["incomplete"] or row["mixed"])

    def test_no_assignment_from_current_settings_or_later_management(self):
        state, _ = drive(events())
        dispatched = dict(add=decision("ADD"), reduce=decision("REDUCE"))
        for extra in ({}, dict(outcome="REJECTED"), dict(at_ms=state.now + 1)):
            if extra:
                dispatched["open"] = decision("OPEN", provider="ds", **extra)
            row = rounds(state, dispatched)["open"]
            self.assertIsNone(row["entry"])
            self.assertTrue(row["incomplete"])
            self.assertFalse(row["mixed"])
            self.assertEqual([r["provider"] for r in row["participants"]], ["mock"])

    def test_missing_add_evidence_and_seed_position_stay_unknown(self):
        state, _ = drive(events())
        row = rounds(state, dict(open=decision("OPEN"), reduce=decision("REDUCE")))["open"]
        self.assertTrue(row["incomplete"])
        self.assertEqual(row["entry"]["provider"], "mock")
        seq = events()[:1]
        seq[0].payload["position"] = dict(qty="0.01", entry_px="85000")
        seed, _ = drive(seq)
        self.assertEqual(rounds(seed, {})["seed"],
                         dict(entry=None, participants=[], mixed=False, incomplete=True))

    def test_settled_funding_rerates_a_round_once_without_rewriting_the_benchmark(self):
        state, _ = drive(events("ladder_stop"))
        dispatched = dict(open=decision("OPEN"), ladder=decision("REDUCE"))

        def read(s):
            data = report(s, [], rounds(s, dispatched))
            self.assertEqual(data["periods"], [])
            self.assertIsNone(data["versions"][0]["max_period_drawdown_pct"])
            return data["versions"][0]["closed"]

        before = read(state)
        self.assertEqual(before["losses"], 1)
        state, _ = send(state, "FundingSettled", dict(
            settlement_ms=state.fills[0]["time_ms"] + 1, oracle_px="85000", rate="-0.01"
        ))
        after = read(state)
        self.assertEqual(after["wins"], 1)
        self.assertEqual(after["funding_usd"], "17")
        self.assertEqual(Decimal(after["net_usd"]), Decimal(before["net_usd"]) + 17)
        self.assertEqual(after["fees_usd"], before["fees_usd"])
        self.assertEqual(read(state), after)
