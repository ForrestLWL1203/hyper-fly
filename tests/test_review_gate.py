"""A review vote belongs to a single server-issued question and accepted trading reply."""

import json
import unittest

from fly.review import gate, history
from fly.review.cadence import Cadence
from fly.review.runtime import ReviewLoop
from tests import test_review_runtime as fixture
from tests.test_review_window import NOON, HOUR


def sample(session, end=NOON - 1000):
    rounds = [
        dict(
            closed_ms=end - 1000,
            net_usd=amount,
            seeded=False,
            uncertain=False,
            exit_reason=reason,
            cross_window=False,
        )
        for amount, reason in (("25", "AI_CLOSE"), ("75", "TP"), ("-20", "STOP"))
    ]
    rounds.extend(
        [
            dict(closed_ms=None, net_usd="-320", uncertain=False),
            dict(closed_ms=end - 1, seeded=True, net_usd="140", uncertain=False),
        ]
    )
    return dict(
        session=session,
        start_ms=end - 4 * HOUR,
        end_ms=end,
        stats=dict(
            closed=3,
            wins=2,
            losses=1,
            net_closed_usd="80",
            equity_change_usd="-240",
            fees_usd="1.03",
            max_drawdown_pct="6.1",
            uncertain=0,
        ),
        rounds=rounds,
        opportunities=dict(wait_entry_allowed=9),
    )


class GateTests(unittest.TestCase):
    def setUp(self):
        self.a = a = fixture.LoopTests()
        self.addCleanup(a.doCleanups)
        a.setUp()
        self.rec = a.actor.recorder
        self.summary = gate.summary(sample(self.rec.session))
        self.question = gate.question(self.summary)

    def result(self):
        return [log["result"] for _, log in self.a.db.decision_log() if "result" in log][-1]

    def test_uncertain_exit_cannot_drive_the_review_vote_or_paid_revision(self):
        data = sample(self.rec.session)
        data["stats"]["uncertain"] = 1
        data["rounds"][1]["uncertain"] = True
        summary = gate.summary(data)
        self.assertEqual((summary["closed"], summary["wins"], summary["net_closed_usd"]), (2, 1, "5"))
        self.assertEqual(summary["top_win_pct"], "100.00")
        self.assertTrue(summary["incomplete"])
        self.assertIsNone(summary["equity_change_usd"])

        from tests.test_review_prompt import brief, case

        only = brief(case(1, "-100", uncertain=True))
        only["stats"].update(uncertain=1, losses=1, wins=0, net_closed_usd="-100")
        skipped = history._prepare_brief(self.a.root, only)
        self.assertEqual(skipped["skip"], "NO_OBSERVATIONS")
        self.assertIsNone(skipped["request"])
        only["opportunities"] = dict(wait_entry_allowed=4)
        prepared = history._prepare_brief(self.a.root, only)
        self.assertIsNone(prepared["skip"])
        view = json.loads(prepared["request"]["messages"][-1]["content"])
        self.assertFalse(view["rounds"])
        self.assertIsNone(view["stats"]["net_closed_usd"])
        self.assertEqual(view["opportunities"]["wait_entry_allowed"], 4)

    def test_excludes_seed_and_open_from_concentration_but_shows_equity_risk(self):
        self.assertEqual(self.summary["top_win_pct"], "75.00")
        self.assertEqual(self.summary["forced"], 1)
        self.assertEqual(json.loads(json.dumps(self.summary)), self.summary)
        self.assertEqual(self.question["rows"], ["4 2/1/0 80 -240 6.1 1.03 75 1 9"])
        self.a.feed(-1000)
        self.a.decide(-1000, "OPEN")
        self.rec.review_gate = self.question
        self.a.cut(0, 47700)
        item = self.a.worker.requests[-1]
        self.assertEqual(item["review_gate"], self.question["id"])
        self.assertNotIn("review_vote", str(item["messages"][:2]))
        dynamic = item["messages"][2]["content"]
        self.assertIn("当前浮盈亏-3.01 持仓名义/权益0.095倍", dynamic)
        self.assertIn(self.question["rows"][0], dynamic)
        self.assertIn("review_vote=SKIP或REVIEW", dynamic)
        self.a.decide(0, held=True, review_vote="REVIEW")
        self.assertEqual(gate.vote(self.result(), self.question), "REVIEW")
        self.a.post.assert_not_called()

    def test_three_recent_contiguous_windows_only_and_unknown_is_not_zero(self):
        end = self.summary["end_ms"]
        prior = [gate.summary(sample(self.rec.session, end - i * 4 * HOUR)) for i in (4, 3, 2, 1)]
        for i, row in enumerate(prior):
            row["wait_entry_allowed"] = i
        current = dict(self.summary, equity_change_usd=None, incomplete=True, cross_window=True)
        q = gate.question(current, prior)
        self.assertEqual(len(q["rows"]), 3)
        self.assertTrue(q["rows"][0].endswith(" 2"))
        self.assertTrue(q["rows"][1].endswith(" 3"))
        self.assertIn("未知", q["rows"][2])
        self.assertIn("跨窗整单", q["rows"][2])
        self.assertIn("数据不全", q["rows"][2])
        self.assertEqual(self.question, gate.question(self.summary, prior[:-1]))
        prior[-1]["session"] = "other"
        self.assertEqual(self.question, gate.question(self.summary, prior))

    def test_vote_bound_to_successful_open_and_omitted_from_memory_and_order(self):
        self.rec.review_gate = self.question
        self.a.feed(-1000)
        self.a.decide(-1000, "OPEN", review_vote="SKIP")
        row = self.result()
        self.assertEqual(row["outcome"], "APPROVED")
        self.assertEqual(gate.vote(row, self.question), "SKIP")
        self.assertIsNone(gate.vote(row, None))
        self.assertIsNone(gate.vote(row, gate.question(self.summary, nonce="new")))
        self.assertIsNone(gate.vote(dict(row, outcome="REJECTED"), self.question))
        self.assertIsNone(gate.vote(dict(row, command_id="d-other"), self.question))
        self.assertIsNone(gate.vote(dict(row, snapshot_ms=NOON - 2000), self.question))
        self.assertNotIn("review_vote", str(self.rec.to_dict()))
        self.assertNotIn("review_window", str(self.rec.to_dict()))
        self.assertNotIn("review_vote", str(list(self.a.db.history())))
        self.rec.review_gate = None
        self.a.cut(0)
        self.assertNotIn("review_vote", str(self.a.worker.requests[-1]))
        self.assertTrue(self.a.db.verify())

    def test_expired_vote_does_not_cancel_the_admitted_trade(self):
        question = gate.question(self.summary, expires_ms=NOON - 990)
        self.rec.review_gate = question
        self.a.feed(-1000)
        self.a.decide(-1000, "OPEN", review_vote="SKIP")
        self.assertEqual(self.result()["outcome"], "APPROVED")
        self.assertIsNone(gate.vote(self.result(), question))
        self.assertIsNone(self.a.actor.review_vote)
        self.a.cut(0)
        self.assertNotIn("review_gate", self.a.worker.requests[-1])

    def test_lag_mixed_versions_and_too_old_start_are_visible(self):
        old = sample(self.rec.session, NOON - 1000 - 4 * HOUR)
        old["versions"] = [dict(model="old")]
        current = sample(self.rec.session)
        current["versions"] = [dict(model="old"), dict(model="new")]
        current["schedule"] = dict(omitted_before_ms=NOON - 1000 - 4 * HOUR)
        q = gate.question(gate.summary(current), [gate.summary(old)])
        self.assertIn("版本不同", q["rows"][0])
        self.assertIn("多版本", q["rows"][1])
        self.assertIn("数据不全", q["rows"][1])
        self.a.feed(-1000)
        self.a.decide(-1000)
        self.rec.review_gate = q
        self.a.cut(60_000)
        self.assertIn("截至1分钟前", self.a.worker.requests[-1]["messages"][2]["content"])

    def test_unsolicited_vote_is_not_reused(self):
        self.a.feed(-1000)
        self.rec.review_gate = self.question
        self.a.decide(-1000, review_vote="SKIP")
        self.assertIsNone(gate.vote(self.result(), self.question))
        self.assertNotIn("review_vote", self.result()["notes"])
        self.assertEqual(self.result()["outcome"], "ACCEPTED")

    def test_malformed_or_missing_vote_does_not_block_trade_or_skip_review(self):
        for i, extra in enumerate(({}, dict(review_vote=["SKIP"]), dict(review_vote="skip"))):
            when = -1000 + 500 * i
            self.rec.review_gate = self.question
            self.a.cut(when)
            self.a.decide(when, **extra)
            result = self.result()
            self.assertEqual(result["outcome"], "ACCEPTED")
            self.assertEqual(gate.vote(result, self.question), "REVIEW")
            self.assertNotIn("review_vote", result["notes"])
            self.assertNotIn("review_window", str(self.rec.to_dict()))

    def test_model_cannot_set_server_window_or_omit_required_trade_field(self):
        self.rec.review_gate = self.question
        self.a.feed(-1000)
        self.a.decide(-1000, review_vote="SKIP", review_window=self.question["id"])
        self.assertEqual(self.result()["reason"], "INVALID_FIELDS")
        self.assertIsNone(gate.vote(self.result(), self.question))
        self.a.cut(0)
        self.a.decide(0, review_vote="SKIP", review="")
        self.assertEqual(self.result()["reason"], "MISSING_TEXT")
        self.assertIsNone(gate.vote(self.result(), self.question))

    def test_offer_never_displaces_decision_evidence_or_prompts_a_future_window(self):
        self.rec.count = len
        self.rec.review_gate = dict(self.question, end_ms=NOON + 1000)
        self.a.feed(-1000)
        base = self.a.worker.requests[-1]
        self.assertNotIn("review_gate", base)
        self.a.decide(-1000)
        self.rec.review_gate = gate.question(self.summary)
        self.rec.max_input = base["body_tokens"] + base["reserve"] + 120
        self.a.cut(0)
        second = self.a.worker.requests[-1]
        self.assertNotIn("review_gate", second)
        self.assertIsNone(second["blocked"])
        self.assertEqual(len(self.a.worker.requests), 2)
        self.a.decide(0, review_vote="SKIP")
        self.assertIsNone(gate.vote(self.result(), self.question))

    def stage(self, at):
        a = self.a
        a.cut(at)
        outstanding = a.actor.pending
        a.poll(at + 10)
        self.assertIs(a.actor.pending, outstanding)
        self.assertNotIn("review_gate", a.worker.requests[-1])
        question = self.rec.review_gate
        self.assertIsNotNone(question)
        a.post.assert_not_called()
        # This reply belongs to the snapshot dispatched before the window was ready.
        a.decide(at, review_vote="SKIP")
        self.assertIsNone(a.actor.review_vote)
        self.assertEqual(self.rec.review_gate, question)
        a.cut(at + 500)
        self.assertEqual(a.worker.requests[-1]["review_gate"], question["id"])
        return question

    def test_skipped_windows_advance_without_model_post_or_changing_ledger_claims(self):
        a = self.a
        a.feed(-1000)
        a.decide(-1000)
        for i in range(1, 5):
            a.loop = ReviewLoop(a.root, 12, cadence=Cadence(), ask_ai=True)
            at = i * 12 * HOUR
            question = self.stage(at)
            self.assertEqual(len(question["rows"]), min(i, 3))
            if i > 1:
                self.assertEqual(question["summary"]["start_ms"], NOON + at - 12 * HOUR)
            a.decide(at + 500, review_vote="SKIP")
            a.poll(at + 800)
            self.assertIsNone(self.rec.review_gate)
            saved = a.db.decision_checkpoint()["runtime"]["observations"]
            self.assertEqual(saved["skipped_ms"], NOON + at)
            self.assertLessEqual(len(saved["recent"]), 2)
            self.assertEqual(history.last_attempt(a.root, self.rec.session), (0, 0))
            self.assertEqual(self.rec.texts.style, a.base)
            a.post.assert_not_called()

    def test_long_pause_preserves_only_last_day_and_marks_the_gap(self):
        a = self.a
        a.loop = ReviewLoop(a.root, 12, cadence=Cadence(), ask_ai=True)
        a.feed(-1000)
        a.decide(-1000)
        a.cut(47 * HOUR)
        a.decide(47 * HOUR)
        q = self.stage(48 * HOUR)
        self.assertEqual(q["summary"]["start_ms"], NOON + 24 * HOUR)
        self.assertTrue(q["summary"]["incomplete"])
        prepared = a.loop.waiting[1]
        self.assertEqual(prepared["brief"]["stats"]["accepted"], 1)
        self.assertFalse(prepared["comparable"])
        preview = history.hybrid_preview(a.root)
        self.assertEqual(preview["brief"]["schedule"]["omitted_before_ms"], NOON + 24 * HOUR + 500)
        self.assertTrue(preview["brief"]["stats"]["partial"])
        a.post.assert_not_called()

    def test_first_tick_after_empty_day_never_backfills_old_decisions(self):
        a = self.a
        a.loop = ReviewLoop(a.root, 12, cadence=Cadence(), ask_ai=True)
        a.feed(-1000)
        a.decide(-1000)
        a.cut(48 * HOUR)
        a.poll(48 * HOUR + 4)
        self.assertIsNone(a.loop.waiting)
        self.assertIsNotNone(a.loop.empty_at)
        self.assertIsNone(self.rec.review_gate)
        a.post.assert_not_called()

    def test_missing_vote_resumes_original_review_with_frozen_window(self):
        a = self.a
        a.loop = ReviewLoop(a.root, 12, cadence=Cadence(), ask_ai=True)
        a.feed(-1000)
        a.decide(-1000)
        at = 12 * HOUR
        question = self.stage(at)
        a.decide(at + 500)
        self.assertEqual(a.actor.review_vote, (question["id"], "REVIEW"))
        a.poll(at + 800)
        (submitted,) = a.requests
        self.assertEqual(submitted["end_ms"], question["end_ms"])
        self.assertEqual(submitted["stats"]["accepted"], 1)
        self.assertNotIn("skipped_ms", a.actor.observations)
        self.assertIsNone(self.rec.review_gate)
        self.assertTrue(a.actor.pending_review)
