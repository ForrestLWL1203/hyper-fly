"""C adds optional evidence to B. D isolates one management choice per tape."""

from dataclasses import replace
from decimal import Decimal
from unittest import TestCase

from fly.baseline.examples import WaveScript, examples
from fly.baseline.replay import WAVE_ARMS
from fly.baseline.report import compare


class WaveComparisonTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tapes = {name: (tape, factory) for name, tape, factory in examples(waves=True)}

    def trial(self, name, factory=None, **changes):
        tape, default = self.tapes[name]
        return compare(replace(tape, **changes), factory=factory or default, model_id="test.1", waves=True)

    def test_real_wave_packet_and_unchanged_terms_are_reproducible(self):
        data = self.trial("wave_protect")
        self.assertEqual(data, self.trial("wave_protect"))
        self.assertTrue(data["manifest"]["wave"])
        self.assertEqual(tuple(data["groups"]), WAVE_ARMS)
        first = data["initial_snapshot"]
        self.assertEqual(len({x["market_id"] for x in first.values()}), 1)
        self.assertNotIn("wave", first["B"])
        c, d = first["C"]["wave"], first["D"]["wave"]
        self.assertEqual(c, d)
        self.assertTrue(c["packet_id"])
        self.assertEqual(c["timeframes"], ["1h", "4h"])
        ids = [d["command_id"] for g in data["groups"].values() for d in g["decisions"]]
        self.assertEqual(len(set(ids)), len(ids))
        b, c = (data["groups"][k] for k in ("B", "C"))
        self.assertEqual(b["account"], c["account"])
        self.assertEqual(b["cost"]["requests"], c["cost"]["requests"])
        self.assertGreater(c["cost"]["input_bytes"], b["cost"]["input_bytes"])
        self.assertEqual(c["cost"]["provider_charges_usd"], "0")
        self.assertNotIn("wave_use", b["decisions"][0])
        self.assertTrue(c["decisions"][0]["wave_use"]["ref"].startswith("w"))
        self.assertEqual(c["wave"]["reported_impacts"], {"ENTRY": 1})
        self.assertEqual(c["wave"]["available"], c["cost"]["plans"])
        # C cited the wave but did not change any executable term.
        self.assertEqual(data["effects"]["unchanged"], 2)
        self.assertEqual(data["effects"]["changes_with_reference"], {})
        self.assertEqual(data["deltas"]["C_minus_B"]["equity_change_usd"], "0")
        d = data["groups"]["D"]
        self.assertEqual(d["wave"]["management"]["reported_impacts"], {"PROTECT": 1})
        self.assertNotEqual(d["decisions"][0]["wave_use"]["ref"], d["decisions"][1]["wave_use"]["ref"])

    def test_conflict_keeps_no_trade_window_and_stops_matching_after_divergence(self):
        data = self.trial("wave_conflict")
        self.assertEqual(data["groups"]["B"]["entries"]["filled"], 1)
        for arm in ("C", "D"):
            group = data["groups"][arm]
            self.assertEqual(group["entries"]["authorized"], 0)
            self.assertEqual(group["wave"]["reported_impacts"], {"WAIT": 1})
            self.assertEqual(group["wave"]["reference_rate"], "1")
            self.assertIsNone(group["account"]["win_rate"])
        self.assertEqual(data["effects"]["changes_with_reference"], {"WAIT": 1})
        self.assertEqual(data["effects"]["unmatched_B"], 1)
        self.assertIsNone(data["effects"]["same_opening_fills_CD"])

    def test_same_entry_with_separate_management_and_real_fills(self):
        for name, event, fills, better in (
            ("protect", "PROTECTION_TIGHTENED", 2, False),
            ("reduce", "REDUCE", 3, False),
            ("trend", "TREND_ADD", 4, True),
            ("adverse", "ADVERSE_ADD", 4, True),
            ("continue", "CONTINUATION", 2, True),
        ):
            with self.subTest(case=name):
                data = self.trial("wave_" + name)
                c, d = (data["groups"][k] for k in ("C", "D"))
                self.assertTrue(data["effects"]["same_opening_fills_CD"])
                self.assertEqual(c["management_events"], {})
                self.assertEqual(d["management_events"][event], 1)
                self.assertEqual((c["account"]["fills"], d["account"]["fills"]), (2, fills))
                self.assertEqual(d["account"]["comparable"], 1)
                delta = data["deltas"]["D_minus_C"]
                self.assertEqual(Decimal(delta["equity_change_usd"]).compare(0), 1 if better else -1)
                if name == "adverse":
                    self.assertGreater(Decimal(delta["max_planned_loss_usd"]), 0)
                if name == "protect":
                    self.assertEqual(delta["win_rate"], "-1")

    def test_changed_size_without_reference_cannot_be_attributed_to_wave(self):
        class Resize(WaveScript):
            def __call__(self, item):
                reply = super().__call__(item)
                if "wave" in reply:
                    reply["qty"] = "0.035"
                    reply["limit_px"] = "49500.0"
                    if self.case == "cited":
                        reply["wave"].update(impact="SIZE", why="样例降低风险，若突破则重估")
                    else:
                        del reply["wave"]
                return reply

        changed = self.trial("wave_protect", lambda: Resize("cited"))["effects"]
        self.assertEqual(changed["changes_with_reference"], {"SIZE": 1})
        unknown = self.trial("wave_protect", lambda: Resize("uncited"))["effects"]
        self.assertEqual(unknown["changes_with_reference"], {})
        self.assertEqual(unknown["unattributed"], 1)

    def test_missing_wave_keeps_normal_two_round_sample_and_no_extra_calls(self):
        data = self.trial("two_rounds")
        b = data["groups"]["B"]
        for arm in ("C", "D"):
            group = data["groups"][arm]
            self.assertEqual(group["account"], b["account"])
            self.assertEqual(group["cost"]["requests"], b["cost"]["requests"])
            self.assertEqual(group["wave"]["statuses"], {"UNKNOWN": 3})
            self.assertEqual(group["wave"]["referenced"], 0)
            self.assertIsNone(group["wave"]["reference_rate"])

    def test_invalid_reference_is_not_counted_or_executed(self):
        class Stale(WaveScript):
            def __call__(self, item):
                reply = super().__call__(item)
                if "wave" in reply:
                    reply["wave"]["ref"] = "w" + "0" * 16
                return reply

        trial = self.trial("wave_protect", Stale)["groups"]["C"]
        self.assertEqual(trial["decisions"][0]["reason"], "WAVE_STALE_REF")
        self.assertEqual(trial["entries"]["authorized"], 0)
        self.assertEqual(trial["wave"]["reference_rate"], "0")

    def test_preview_supplement_counts_once_per_planning_session(self):
        class Preview(WaveScript):
            def __call__(self, item):
                if item.get("attribution", {}).get("purpose") == "SUPPLEMENT":
                    return self.final
                reply = super().__call__(item)
                if "wave" in reply:
                    self.final = reply
                    return dict(reply, action="PREVIEW")
                return reply

        trial = self.trial("wave_protect", Preview, latency_ms=500)["groups"]["C"]
        self.assertEqual(trial["cost"]["purposes"]["SUPPLEMENT"], 1)
        self.assertEqual(trial["entries"]["filled"], 1)
        self.assertEqual(trial["wave"]["referenced"], 1)
        self.assertEqual(trial["wave"]["plans"], trial["cost"]["plans"])
