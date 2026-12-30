"""Protect model availability at account reservation and UTC boundaries."""

from dataclasses import replace
from decimal import Decimal
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fly.decision.prompt import style_message
from fly.decision.session import DAY
from fly.market.model import digest
from fly.models.budget import Budget
from fly.models.catalog import load
from fly.review.runtime import _owner
from fly.runtime.audit import audit
from fly.runtime.session import LiveSession
from fly.runtime.worker import Worker
from fly.store import Store
from tests.market.test_paper import T, SCRIPT, book, mark, stream
from tests.test_model_adapters import OPEN, reply
from tests.test_model_budget import bill, claim
from tests.test_runtime_session import Controlled


class RuntimeBudgetEdges(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.costs = self.enterContext(Budget(self.root / "billing.sqlite"))
        self.store = self.enterContext(Store(self.root / "paper.sqlite", compact=True))
        self.worker = Controlled(self.store)
        self.enterContext(
            patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-placeholder-only"}, clear=True)
        )
        self.post = self.enterContext(patch("fly.models.transport.post"))
        self.profile = load()[1]["deepseek"]

    def start(self, now):
        init = json.loads(SCRIPT.read_text().splitlines()[0])["payload"] | dict(execution_version=2)
        self.session = LiveSession(
            self.store,
            self.worker,
            start_ms=now,
            payload=init,
            model="deepseek",
            binding=dict(budget_id=self.costs.identity, currency="CNY"),
        )
        self.addCleanup(self.session.abort)
        self.tick(now)

    def tick(self, now):
        for r in stream(mark(now - T), book(now - T)):
            self.session.add(r)
        self.session.pulse(now + 1)

    def deliver(self, when):
        self.session.pulse(when)
        self.session.pulse(when + 1)

    def call(self, frame, now, cap):
        with patch("fly.models.gateway.utc_ms", return_value=now):
            worker = Worker(self.profile, self.root / "billing.sqlite", daily_limit=cap)
            try:
                self.assertTrue(worker.submit(frame, deadline_ms=now + 10000))
            finally:
                worker.close()
            return worker.poll()

    def test_pre_midnight_denial_delivered_after_reset_does_not_freeze_another_day(self):
        midnight = (T // DAY + 1) * DAY
        self.start(midnight - 100)
        self.worker.answer(error="BUDGET_EXHAUSTED")
        cid = self.worker.ready.request_id
        claim(self.costs, "earlier", now=midnight - 200)
        bill(self.costs, "earlier", usage=None, status="REPLY_TIMEOUT")
        self.assertEqual(claim(self.costs, cid, now=midnight - 90)["reason"], "BUDGET_EXHAUSTED")
        self.worker.ready = replace(self.worker.ready, receipt=self.costs.receipt(cid))
        self.deliver(midnight + 1)
        self.assertEqual(self.session.paused_until, 0)
        self.tick(midnight + 300001)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertNotEqual(self.worker.requests[0]["id"], self.worker.requests[1]["id"])
        self.assertTrue(self.store.verify())

    def test_concurrent_review_old_spending_and_overrun_never_freeze_a_live_decision(self):
        self.start(T)
        cap = "0.05"
        rid = "review-" + "a" * 64
        claim(self.costs, rid, now=T, daily_limit=cap, output_tokens=8000)
        item = self.worker.requests[0]
        self.post.return_value = "OK", reply("deepseek", dict(OPEN, id=item["id"]))
        result = self.call(item, T + 1, "0.000001")
        self.assertEqual(result.status, "CANDIDATE")
        self.assertIsNone(result.receipt["daily_limit"])
        self.assertEqual(result.receipt["limit"], self.profile.output_tokens)
        self.post.assert_called_once()
        # The old reservation remains real. A later bill may even exceed it.
        self.assertEqual(self.costs.receipt(rid)["status"], "RESERVED")
        over = bill(
            self.costs,
            rid,
            usage=dict(input_tokens=1000, output_tokens=8000, cache_hit_tokens=0, reasoning_tokens=100),
        )
        self.assertTrue(over["overrun"])
        claim(self.costs, "next", now=T + 5, daily_limit=None)
        self.assertTrue(self.costs.receipt("next")["allowed"])
        day = self.costs.summary()["days"][over["day"]]["CNY"]
        self.assertEqual((day["daily_limit"], day["remaining"]), (None, None))
        self.assertEqual(day["requests"], 3)
        self.assertEqual(day["overruns"], 1)
        self.assertEqual(Decimal(day["spent"]), Decimal(over["cost"]) + Decimal(result.receipt["cost"]))
        self.assertEqual(day["reserved"], self.costs.receipt("next")["maximum"])
        self.assertEqual(self.costs.receipt(rid)["daily_limit"], cap)
        self.assertTrue(self.store.verify())

    def test_uncapped_day_preserves_single_call_floor_and_currency_totals(self):
        first = claim(self.costs, "a", now=T, daily_limit=None, call_limit="0.004")
        self.assertEqual((first["limit"], first["maximum"]), (250, "0.004"))
        self.costs.release_unsent("a", latency_ms=1)
        denied = claim(self.costs, "tiny", now=T, daily_limit=None, call_limit="0.0001")
        self.assertEqual(denied["reason"], "CALL_LIMIT_TOO_LOW")
        claim(self.costs, "usd", now=T, daily_limit=None, provider="gpt", currency="USD")
        bill(self.costs, "usd")
        summary = self.costs.summary()["days"][self.costs.receipt("usd")["day"]]
        self.assertEqual(summary["CNY"]["not_sent"], 1)
        self.assertEqual(summary["CNY"]["denied"], 1)
        self.assertEqual(summary["CNY"]["spent"], "0")
        self.assertEqual(summary["USD"]["spent"], "0.0051")
        for total in summary.values():
            self.assertIsNone(total["daily_limit"])
            self.assertIsNone(total["remaining"])
        with self.assertRaisesRegex(ValueError, "DUPLICATE_REQUEST"):
            claim(self.costs, "usd", now=T + 1, daily_limit=None)

    def test_resume_discards_a_legacy_pending_budget_alarm(self):
        self.start(T)
        self.worker.answer()
        self.deliver(T + 10)
        # Simulate a committed legacy checkpoint with a day-long pause.
        expires = (T // DAY + 1) * DAY
        self.session.paused_until = expires
        self.session.alarm = (expires, "BUDGET_RESET")
        self.session.close(T + 30)
        self.assertEqual(self.store.decision_checkpoint()["runtime"]["paused_until"], expires)
        self.worker = Controlled(self.store)
        self.session = LiveSession(
            self.store,
            self.worker,
            start_ms=T + 100,
            payload=self.session.scenario.initial.payload,
            model="deepseek",
            binding=self.session.binding,
            resume=True,
        )
        self.addCleanup(self.session.abort)
        self.assertEqual(self.session.paused_until, 0)
        self.assertIsNone(self.session.alarm)
        self.tick(T + 110)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertIsNone(self.store.decision_checkpoint()["runtime"]["paused_until"])
        self.assertTrue(self.store.verify())

    def test_nonempty_trade_with_zero_visible_usage_is_not_dispatched(self):
        self.start(T)
        frame = self.worker.requests[0]
        for tokens in (0, 550):
            with self.subTest(tokens=tokens):
                # Each variant gets its own isolated ledger for the same snapshot.
                data = reply("deepseek", dict(OPEN, id=frame["id"]))
                data["usage"].update(
                    completion_tokens=tokens,
                    total_tokens=980 + tokens,
                    completion_tokens_details={"reasoning_tokens": tokens},
                )
                self.post.return_value = "OK", data
                worker = Worker(self.profile, self.root / f"invalid-{tokens}.sqlite", daily_limit="1")
                with patch("fly.models.gateway.utc_ms", return_value=T):
                    try:
                        self.assertTrue(worker.submit(frame, deadline_ms=T + 10000))
                    finally:
                        worker.close()
                    invalid = worker.poll()
                self.assertEqual(invalid.status, "INVALID_USAGE")
                self.assertIsNone(invalid.choice)
                self.assertTrue(invalid.receipt["unknown"])
                self.assertEqual(invalid.receipt["cost"], invalid.receipt["maximum"])

    def test_applied_review_does_not_become_free_if_history_is_lost(self):
        init = json.loads(SCRIPT.read_text().splitlines()[0])["payload"] | dict(execution_version=2)
        self.session = LiveSession(
            self.store,
            self.worker,
            start_ms=T,
            payload=init,
            binding=dict(budget_id=self.costs.identity),
        )
        rid = digest("prior review")
        self.session.pending_review = dict(
            id=rid,
            end_ms=T,
            expires_ms=T + DAY,
            recorded_ms=T,
            session=self.session.recorder.session,
            action="KEEP",
            owner=_owner(self.session),
            from_hash=digest(style_message(self.session.recorder.texts.style, None)[0]),
        )
        claim(self.costs, "review-" + rid, now=T)
        bill(self.costs, "review-" + rid)
        self.tick(T)
        self.worker.answer()
        self.deliver(T + 10)
        self.session.close(T + 20)
        self.assertEqual(self.store.decision_checkpoint()["runtime"]["review"]["id"], rid)
        data = audit(self.root, self.root / "billing.sqlite", cny_per_usd="8")
        self.assertEqual(data["combined"], dict(net_usd=None, reason="INCOMPLETE_BILLING"))
        self.assertEqual(data["review_budget"]["missing_claims"], 1)
        self.assertEqual(data["review_budget"]["billed"], 1)
