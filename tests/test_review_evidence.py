"""An observed version, a self-report and a filled trade are separate facts."""

from copy import deepcopy
from decimal import Decimal as D
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fly.market.model import canonical
from fly.review import history
from fly.review.brief import window
from fly.review.evidence import adoption, comparison_issue, window_issue
from fly.review.prompt import render
from fly.review.runtime import _owner
from fly.runtime.session import LiveSession
from fly.store import Store
from tests.market.test_paper import SCRIPT, T, book, mark, stream
from tests.support import events
from tests.test_ioc import drive
from tests.test_review_prompt import PRIOR, body
from tests.test_review_window import NOON, HOUR
from tests.test_runtime_session import Controlled


class ReviewEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(Store(self.root / "paper.sqlite", compact=True))
        self.worker = Controlled(self.db)
        payload = json.loads(SCRIPT.read_text().splitlines()[0])["payload"] | dict(execution_version=2)
        self.actor = LiveSession(self.db, self.worker, start_ms=NOON, payload=payload)

    def send(self, offset, action, use=None, *, mid=48000, depth="1", **fields):
        now = NOON + offset
        self.actor.alarm = (now, "RECOVERY")
        for row in stream(
            mark(now - T, str(mid)), book(now - T, str(mid - 1), str(mid + 1), sell_qty=depth)
        ):
            self.actor.add(row)
        self.actor.pulse(now + 1)
        self.assertTrue(self.worker.busy)
        if use is not None:
            fields["style_use"] = use
        self.worker.answer(action, held=bool(self.actor.state.account.qty), **fields)
        self.actor.pulse(now + 10)
        self.actor.pulse(now + 111)

    def test_declined_wait_unknown_and_rejected_never_become_applied_trades(self):
        for i, use in enumerate(("APPLIED", "APPLIED", "SKIPPED", "NA", None)):
            self.send(i * 500, "WAIT", use)
        self.send(2600, "OPEN", "APPLIED", qty="0")
        self.actor.close(NOON + 2800)
        w = window(self.db, preview=True)
        self.assertEqual([r["count"] for r in w["waits"]], [2, 1, 1, 1])
        self.assertEqual(w["stats"]["style_observations"], 5)
        use = w["stats"]["adoption"]
        self.assertEqual((use["applicable"], use["applied"], use["skipped"]), (3, 2, 1))
        self.assertEqual((use["unknown"], use["not_applicable"]), (1, 1))
        self.assertEqual((use["applied_wait"], use["applied_filled"]), (2, 0))
        self.assertEqual(w["stats"]["rejected"], {"MUST_BE_POSITIVE": 1})
        self.assertNotIn("uses", body(render(w)))
        self.assertEqual(body(render(w))["waits"][0]["style_use"], "APPLIED")

    def test_same_reason_across_entry_order_expiry_keeps_wait_permissions_separate(self):
        self.send(0, "OPEN", execution="ALO", limit_px="47999", rest_ttl_ms=1000)
        self.send(200, "WAIT")
        self.send(1500, "WAIT")
        self.send(2000, "WAIT")
        self.actor.close(NOON + 3000)
        w = window(self.db, preview=True)
        before, after = w["waits"]
        self.assertEqual(before["why"], after["why"])
        self.assertEqual(before["review"], after["review"])
        self.assertEqual(w["stats"]["wait_flat"], 3)
        self.assertEqual(w["opportunities"]["wait_flat_cancelable"], 1)
        self.assertEqual(w["opportunities"]["wait_entry_allowed"], 2)
        view = body(render(w))
        self.assertEqual(
            [(r["allowed"], r["count"]) for r in view["waits"]],
            [(["WAIT", "OPEN"], 2), (["WAIT", "CANCEL"], 1)],
        )
        self.assertTrue(all(c["watch_sample"] == [] for c in view["entry_cases"]))

    def test_holding_review_keeps_the_sent_market_and_never_uses_later_quotes(self):
        self.send(0, "OPEN")
        self.send(250, "WAIT", mid=48270, plan_state="unknown", why="逐笔缺失，尚不能确认承接")
        frame = self.worker.requests[-1]
        start, stop = frame["market_span"]
        sent = frame["messages"][2]["content"].split("\n")
        self.assertIn("区分挂单深度与实际成交", sent[-1])
        self.assertIn("why点明关键数据和反证", sent[-1])
        self.send(500, "CLOSE", "APPLIED", mid=48300)
        self.actor.close(NOON + 750)
        w = window(self.db, preview=True)
        candidate = next(c for c in w["holding_cases"] if c["action"] == "WAIT")
        self.assertEqual(candidate["market"], sent[start:stop])
        self.assertIn("成交缺", candidate["market"])
        self.assertIn("标记48270", candidate["market"][0])
        self.assertNotIn("48300", str(candidate["market"]))
        self.assertEqual(D(candidate["entry"]), D(48001))
        self.assertEqual(candidate["plan_state"], "unknown")
        self.assertIsNone(candidate["style_use"])
        packet = body(render(w))
        self.assertEqual(packet["holding_cases"][0]["market"], candidate["market"])
        self.assertNotIn("仅一动作", str(packet["holding_cases"]))
        self.assertEqual(w["stats"]["exit_comparison"]["unavailable"], 1)

    def test_unfilled_and_partial_are_not_two_closed_trades(self):
        self.send(0, "OPEN", "APPLIED", limit_px="47999")
        self.send(300, "OPEN", "APPLIED", depth="0.004")
        self.actor.close(NOON + 450)
        w = window(self.db, preview=True)
        unfilled, partial = w["uses"]
        self.assertEqual(unfilled["status"], "UNFILLED")
        self.assertEqual((partial["status"], D(partial["filled_btc"])), ("PARTIAL", D("0.004")))
        use = w["stats"]["adoption"]
        self.assertEqual(
            (use["applied_unfilled"], use["applied_filled"], use["applied_partial"]), (1, 1, 1)
        )
        self.assertFalse(use["applied_closed_rounds"])

    def test_only_a_finished_resting_plan_can_be_used_as_an_unfilled_entry_example(self):
        self.send(0, "OPEN", execution="ALO", limit_px="47999", rest_ttl_ms=10000, why="等待回踩")
        self.assertNotIn("last_unfilled_alo", window(self.db, preview=True)["opportunities"])
        self.send(200, "CANCEL", order_id="o1")
        self.actor.close(NOON + 410)
        view = body(render(window(self.db, preview=True)))["opportunities"]
        self.assertEqual(view["unfilled_alo_plans"], 1)
        example = view["last_unfilled_alo"]
        self.assertEqual(example["why"], "等待回踩")
        self.assertEqual(example["limit_px"], "47999")
        self.assertEqual(example["mark"], "48000")
        self.assertIsNone(example["after_15m_bps"])

    def test_replacement_and_cancellation_are_owned_by_their_own_decisions(self):
        self.send(
            0,
            "OPEN",
            "APPLIED",
            execution="ALO",
            limit_px="47999",
            rest_ttl_ms=10000,
            why="原挂单依据",
            invalid_if="原条件",
        )
        self.send(200, "CANCEL", "APPLIED", order_id="o1")
        self.send(400, "OPEN", "SKIPPED", replaces_order_id="o1", why="改价后入场", invalid_if="新条件")
        self.actor.close(NOON + 560)
        w = window(self.db, preview=True)
        self.assertEqual([r["status"] for r in w["uses"]], ["UNFILLED", "CANCEL", "FILLED"])
        use = w["stats"]["adoption"]
        self.assertEqual((use["applied_cancel"], use["applied_filled"], use["skipped"]), (1, 0, 1))
        self.assertNotIn("last_unfilled_alo", w["opportunities"])
        entry = w["rounds"][0]
        self.assertEqual((entry["entry_why"], entry["invalid_if"]), ("改价后入场", "新条件"))
        self.assertEqual(entry["entry_command_id"], w["uses"][-1]["command_id"])
        self.assertEqual(entry["plan_id"], w["uses"][0]["plan_id"])

    def test_repriced_close_that_fills_as_a_reduction_is_counted_once(self):
        self.send(0, "OPEN")
        self.send(200, "CLOSE", execution="ALO", limit_px="48100", rest_ttl_ms=10000)
        self.send(400, "CANCEL", order_id="o2")
        self.send(600, "REDUCE", replaces_order_id="o2", qty="0.005")
        self.send(800, "CLOSE", qty="0.005")
        self.actor.close(NOON + 960)
        trade = window(self.db, preview=True)["rounds"][0]
        self.assertEqual(trade["exit_reason"], "AI_CLOSE")
        self.assertEqual(trade["reduce_count"], 1)

    def test_expiry_and_partial_maker_prints_are_one_filled_decision(self):
        state, _ = drive(events("alo_expiry_ioc"))
        original, child = state.orders.values()
        self.assertEqual(original.decision_id, child.decision_id)
        self.assertGreater(len(state.fills), 1)
        row = dict(
            command_id=original.decision_id,
            action="OPEN",
            outcome="APPROVED",
            style_hash="s",
            notes=dict(style_use="APPLIED"),
            issued_ms=0,
            at_ms=1,
        )
        counts, (example,) = adoption(state, [row], [], "s", start=0)
        self.assertEqual((counts["applied_filled"], counts["applied_partial"]), (1, 0))
        self.assertEqual((example["status"], example["filled_btc"]), ("FILLED", original.qty))

    def test_first_fill_in_new_window_cannot_relabel_an_earlier_decision(self):
        self.send(HOUR - 110, "OPEN", "APPLIED")
        self.send(HOUR + 200, "CLOSE", "APPLIED", mid=48300)
        self.actor.close(NOON + 2 * HOUR)
        w = window(self.db, hours=1)
        self.assertFalse(w["rounds"][0]["cross_window"])
        self.assertEqual(w["stats"]["adoption"]["foreign_rounds"], 1)
        self.assertEqual(w["stats"]["adoption"]["applied_closed_rounds"], 0)
        self.assertEqual(window_issue(w), "INCOMPLETE_ROUNDS")

    def adjacent(self, use, *, baseline=1, extra=()):
        # No synthetic transition or new request at the boundary. A v2 proposal
        # is committed, then picked up in the next real flat decision capture.
        for i in range(baseline):
            self.send(i * 1000, "OPEN")
            self.send(i * 1000 + 500, "CLOSE", mid=48300)
        self.actor.alarm = (NOON + HOUR, "RECOVERY")
        self.actor.pulse(NOON + HOUR + 1)
        first = history.prepare(self.root, hours=1)
        self.assertTrue(history.claim(self.root, first, applied_end=-1))
        reply = dict(PRIOR, id=first["request"]["id"])
        history.commit(
            self.root, first, canonical(reply), now_ms=NOON + HOUR + 2, owner=_owner(self.actor)
        )
        self.actor.pending_review = history.latest(self.root, self.actor.recorder.session)
        self.send(HOUR + 100, "OPEN", "NA")
        self.send(HOUR + 500, "WAIT", "APPLIED", plan_state="unknown")
        self.send(HOUR + 1000, "REDUCE", use, mid=48300, qty="0.005", why="买盘转弱")
        self.send(HOUR + 1400, "WAIT", "NA", mid=47400)
        for i, status in enumerate(extra, start=2):
            self.send(HOUR + i * 1000, "OPEN", status)
            self.send(HOUR + i * 1000 + 500, "CLOSE", status, mid=48300)
        self.actor.close(NOON + 2 * HOUR)
        self.assertTrue(self.db.verify())
        self.assertEqual(history.prepare(self.root, hours=1, end_ms=NOON + HOUR), first)
        return history.prepare(self.root, hours=1)

    def test_activated_revision_joins_real_fills_and_exit_example_to_second_prompt(self):
        prepared = self.adjacent("APPLIED")
        w = prepared["brief"]
        content = body(prepared["request"])
        self.assertFalse(prepared["comparable"])
        self.assertFalse(content["comparable"])
        self.assertEqual(prepared["comparison_issue"], "TOO_FEW_CLOSED_ROUNDS")
        self.assertEqual(content["comparison_issue"], prepared["comparison_issue"])
        self.assertEqual(w["activation"]["id"], prepared["previous"]["id"])
        self.assertEqual(w["current_style"], PRIOR["guidance"])
        self.assertEqual(w["stats"]["adoption"]["applied_closed_rounds"], 1)
        self.assertEqual(content["stats"]["exit_comparison"]["better"], 1)
        (row,) = content["uses"]
        observed = dict(zip(content["use_fields"].split(), row, strict=True))
        self.assertEqual(observed["action"], "REDUCE")
        self.assertEqual(observed["why"], "买盘转弱")
        self.assertEqual(D(observed["delta_usd"]), D("4.497975"))
        self.assertEqual(prepared["request"]["messages"][1]["content"].count(PRIOR["guidance"]), 1)

    def test_two_rounds_allow_an_unverified_trial_but_no_performance_verdict(self):
        p = self.adjacent("APPLIED", baseline=5, extra=("APPLIED",))
        self.assertEqual(p["comparison_issue"], "TOO_FEW_CLOSED_ROUNDS")
        trial = dict(PRIOR, id=p["request"]["id"], guidance="复核承接是否持续。")
        history.validate(p, canonical(trial))
        for verdict in ("IMPROVED", "MIXED", "WORSE"):
            with (
                self.subTest(verdict=verdict),
                self.assertRaisesRegex(ValueError, "REVIEW_NOT_COMPARABLE"),
            ):
                history.validate(p, canonical(dict(trial, assessment=verdict)))

    def test_flat_waits_support_review_but_never_count_as_closed_rounds(self):
        for i in range(6):
            self.send(i * 500, "WAIT", "APPLIED")
        self.actor.close(NOON + HOUR)
        p = history.prepare(self.root, hours=1)
        self.assertEqual(p["comparison_issue"], "NO_CLOSED_ROUNDS")
        self.assertFalse(body(p["request"])["comparable"])
        history.validate(p, canonical(dict(PRIOR, id=p["request"]["id"])))

    def test_three_applied_fills_on_two_positions_are_insufficient(self):
        p = self.adjacent("APPLIED", baseline=5, extra=("APPLIED", "NA", "NA", "NA"))
        stats = p["brief"]["stats"]
        self.assertEqual(stats["closed"], 5)
        self.assertEqual(stats["adoption"]["applied_filled"], 3)
        self.assertEqual(stats["adoption"]["applied_closed_rounds"], 2)
        self.assertEqual(p["comparison_issue"], "TOO_FEW_APPLIED_ROUNDS")

    def test_four_baseline_rounds_are_insufficient_even_after_five_adoptions(self):
        p = self.adjacent("APPLIED", baseline=4, extra=("APPLIED",) * 4)
        self.assertEqual(p["comparison_issue"], "BASELINE_TOO_FEW_CLOSED_ROUNDS")

    def test_five_rounds_each_and_three_adoptions_allow_descriptive_comparison(self):
        p = self.adjacent("APPLIED", baseline=5, extra=("APPLIED", "APPLIED", "NA", "NA"))
        self.assertEqual(p["brief"]["stats"]["adoption"]["applied_closed_rounds"], 3)
        self.assertTrue(p["comparable"], p["comparison_issue"])
        self.assertTrue(body(p["request"])["comparable"])
        reply = dict(PRIOR, id=p["request"]["id"], assessment="MIXED", action="KEEP", guidance=None)
        history.validate(p, canonical(reply))

        current, prior = p["brief"], p["previous"]
        hybrid = dict(current, schedule={"mode": "hybrid"})
        self.assertEqual(comparison_issue(hybrid, prior), "PERIOD_CHANGED")
        self.assertEqual(comparison_issue(current, dict(prior, mode="hybrid")), "PERIOD_CHANGED")
        longer = dict(prior, mode="hybrid", duration_ms=2 * HOUR)
        self.assertIsNone(comparison_issue(hybrid, longer))
        normalized = body(render(hybrid, longer))["per_round"]
        for name, stats in [("current", current["stats"]), ("previous", prior["baseline"])]:
            self.assertEqual(
                D(normalized[name]["mean_net_usd"]), round(D(stats["net_closed_usd"]) / 5, 6)
            )
            self.assertEqual(D(normalized[name]["win_pct"]), 20 * stats["wins"])
        invalid = dict(longer, duration_ms=None)
        self.assertEqual(comparison_issue(hybrid, invalid), "PERIOD_CHANGED")
        shorter_sample = dict(longer, baseline=dict(longer["baseline"], closed=4))
        self.assertEqual(comparison_issue(hybrid, shorter_sample), "BASELINE_TOO_FEW_CLOSED_ROUNDS")

    def test_wait_claim_alone_cannot_support_an_improvement(self):
        p = self.adjacent("SKIPPED")
        self.assertEqual(p["comparison_issue"], "NO_APPLIED_TRADE")
        self.assertFalse(body(p["request"])["comparable"])
        self.assertFalse(p["brief"]["exit_pairs"])
        improved = dict(
            PRIOR, id=p["request"]["id"], guidance=None, assessment="IMPROVED", action="KEEP"
        )
        with self.assertRaisesRegex(ValueError, "REVIEW_NOT_COMPARABLE"):
            history.validate(p, canonical(improved))
        history.validate(p, canonical(dict(improved, assessment="UNVERIFIED")))

    def test_missing_evidence_or_changed_versions_block_descriptive_assessment(self):
        p = self.adjacent("APPLIED")
        for key, value, expected in (
            ("duration_ms", 12 * HOUR, "PERIOD_CHANGED"),
            ("baseline_issue", "INCOMPLETE_ROUNDS", "BASELINE_INCOMPLETE_ROUNDS"),
            ("id", "committed-but-not-applied", "REVIEW_NOT_ACTIVATED"),
            ("action", "REVERT", "REVIEW_NOT_ACTIVATED"),
        ):
            with self.subTest(key=key):
                previous = p["previous"] | {key: value}
                self.assertEqual(comparison_issue(p["brief"], previous), expected)
        for key, value in (("style_hash", "x"), ("thinking", "other"), ("config_version", 2)):
            w = deepcopy(p["brief"])
            w["versions"][0][key] = value
            self.assertIsNotNone(comparison_issue(w, p["previous"]))
        for key, value in (
            ("missing_funding_rounds", 1),
            ("uncertain", 1),
            ("equity_change_usd", "191"),
        ):
            w = deepcopy(p["brief"])
            w["stats"][key] = value
            self.assertIsNotNone(window_issue(w))
        del w["stats"]["adoption"]
        self.assertEqual(window_issue(w), "NO_EVIDENCE")
