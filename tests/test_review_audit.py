"""Reconcile review attempts independently from model trading decisions, fully offline."""

from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from fly.market.model import digest
from fly.models.budget import Budget
from fly.review import history
from fly.runtime.audit import audit
from fly.runtime.session import LiveSession
from fly.store import Store
from tests.market.test_paper import T, SCRIPT, book, mark, stream
from tests.test_model_budget import bill, claim
from tests.test_runtime_session import Controlled


class ReviewAuditTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "costs.sqlite"
        self.costs = self.enterContext(Budget(self.path))

    def run_session(self, *, paid=False, bound=True):
        payload = json.loads(SCRIPT.read_text().splitlines()[0])["payload"] | dict(execution_version=2)
        binding = dict(budget_id=self.costs.identity) if bound else {}
        with Store(self.root / "paper.sqlite", compact=True) as store:
            worker = Controlled(store)
            actor = LiveSession(
                store,
                worker,
                payload=payload,
                start_ms=T,
                binding=binding,
                model="gpt" if paid else "mock",
            )
            self.session = actor.recorder.session
            for row in stream(mark(0), book(0)):
                actor.add(row)
            actor.pulse(T + 1)
            worker.answer()
            if paid:
                cid = worker.ready.request_id
                claim(self.costs, cid, now=T, provider="gpt", currency="USD", daily_limit="1")
                worker.ready = replace(worker.ready, receipt=bill(self.costs, cid))
            actor.pulse(T + 5)
            actor.close(T + 10)

    def attempt(self, index, *, session=None):
        sid = session or self.session
        rid = digest([sid, index])
        prepared = dict(brief=dict(session=sid, end_ms=T + index, preview=False), request=dict(id=rid))
        self.assertTrue(history.claim(self.root, prepared, applied_end=0))
        return "review-" + rid

    def test_existing_sessions_and_imports_have_no_review_charges(self):
        self.run_session(paid=True)
        path = history._path(self.root)
        first = audit(self.root, self.path)
        self.assertFalse(path.parent.exists())
        self.assertEqual(first["review_budget"]["attempts"], 0)
        self.assertEqual(first["combined"]["net_usd"], D("-0.0051"))
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as db:
            db.execute(history._SCHEMA)
            db.commit()
        initial = path.read_bytes()
        self.assertEqual(audit(self.root, self.path), first)
        self.assertEqual(initial, path.read_bytes())

    def test_decisions_and_review_calls_use_separate_totals_and_shared_fx(self):
        self.run_session(paid=True)
        baseline = audit(self.root, self.path)
        cny = self.attempt(1)
        usd = self.attempt(2)
        other = self.attempt(3, session="other")
        for key in (cny, other, "review-" + digest("unrelated")):
            claim(self.costs, key, now=T, daily_limit="1")
            bill(self.costs, key)
        claim(self.costs, usd, now=T, provider="gpt", currency="USD", daily_limit="1")
        # A billed reply counts even if no usable style was published.
        bill(self.costs, usd, status="INVALID_REPLY")
        self.assertEqual(audit(self.root, self.path)["combined"]["reason"], "CNY_PER_USD_REQUIRED")
        report = audit(self.root, self.path, cny_per_usd="8")
        self.assertEqual(report["budget"], baseline["budget"])
        self.assertEqual(report["timeline"], baseline["timeline"])
        reviews = report["review_budget"]
        self.assertEqual((reviews["attempts"], reviews["billed"]), (2, 2))
        for currency in ("USD", "CNY"):
            self.assertEqual(reviews["currencies"][currency]["usage_cost"], "0.0051")
        total = D("0.0051") * 2 + D("0.0051") / 8
        self.assertEqual(report["combined"]["model_usd"], total)
        self.assertEqual(report["combined"]["net_usd"], -total)
        self.assertEqual(report["equity_usd"], baseline["equity_usd"])

    def test_unsettled_unknown_and_missing_receipts_never_count_as_free(self):
        self.run_session()
        key = self.attempt(1)
        for field in ("missing_receipts", "in_flight", "unknown"):
            if field == "in_flight":
                claim(self.costs, key, now=T)
            if field == "unknown":
                bill(self.costs, key, usage=None, status="REPLY_TIMEOUT")
            out = audit(self.root, self.path, cny_per_usd="8")
            self.assertEqual(out["review_budget"][field], 1)
            self.assertEqual(out["combined"], dict(net_usd=None, reason="INCOMPLETE_BILLING"))

    def test_denied_and_proven_unsent_reviews_are_zero_cost(self):
        self.run_session()
        sent, blocked = self.attempt(1), self.attempt(2)
        claim(self.costs, sent, now=T)
        self.assertFalse(claim(self.costs, blocked, now=T)["allowed"])
        self.costs.release_unsent(sent, latency_ms=1)
        out = audit(self.root, self.path)
        data = out["review_budget"]
        self.assertEqual((data["denied"], data["not_sent"], data["requests"]), (1, 1, 0))
        self.assertEqual(out["combined"]["net_usd"], 0)

    def test_unbound_budget_cannot_be_substituted_for_a_review_claim(self):
        self.run_session(bound=False)
        key = self.attempt(1)
        claim(self.costs, key, now=T)
        bill(self.costs, key)
        out = audit(self.root, self.path)
        self.assertEqual(out["review_budget"]["missing_receipts"], 1)
        self.assertEqual(out["combined"]["reason"], "INCOMPLETE_BILLING")

    def test_review_rechecks_price_and_does_not_accept_decision_tickets(self):
        self.run_session(paid=True)
        key = self.attempt(1)
        claim(self.costs, key, now=T)
        bill(self.costs, key)
        self.costs.db.execute("UPDATE model_calls_v1 SET cached_price='2' WHERE request_id=?", (key,))
        with self.assertRaisesRegex(ValueError, "BUDGET_PRICE_MISMATCH"):
            audit(self.root, self.path)
        with closing(sqlite3.connect(history._path(self.root))) as db:
            db.execute("UPDATE attempts_v1 SET request_id=?", ("d-" + digest("decision"),))
            db.commit()
        with self.assertRaisesRegex(ValueError, "INVALID_REVIEW_BILLING_ID"):
            audit(self.root, self.path)
