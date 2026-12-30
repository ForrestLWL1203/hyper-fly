"""Synthetic BTC and DeepSeek replies through the live paper and billing paths."""

from decimal import Decimal as D
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch

from fly.decision.session import export
from fly.models.budget import Budget
from fly.models.catalog import KEYS, load
from fly.runtime.accounting import verify_receipts
from fly.runtime.audit import audit
from fly.runtime.session import LiveSession
from fly.runtime.worker import Worker
from fly.store import Store
from tests.market.test_core import gap
from tests.market.test_paper import SCRIPT, T, book, mark, stream
from tests.test_decision_protocol import reply
from tests.test_model_adapters import COUNTS, reply as envelope


class PaperAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = self.enterContext(Store(self.root / "paper.sqlite", compact=True))
        billing = self.root / "costs.sqlite"
        self.costs = self.enterContext(Budget(billing))
        self.profile = load()[1]["deepseek"]
        self.allow_add = False
        self.enterContext(patch("os.environ", {KEYS["deepseek"]: "offline-placeholder"}))
        self.enterContext(patch("fly.models.gateway.utc_ms", return_value=T))
        self.post = self.enterContext(patch("fly.models.transport.post", side_effect=self.respond))
        self.worker = Worker(
            self.profile,
            billing,
            daily_limit="1",
            call_limit="0.1",
            expected_identity=self.costs.identity,
        )
        self.addCleanup(self.worker.close)
        self.session = LiveSession(
            self.store,
            self.worker,
            start_ms=T,
            model="deepseek",
            payload=json.loads(SCRIPT.read_text().splitlines()[0])["payload"]
            | dict(execution_version=2),
            binding=dict(
                budget_id=self.costs.identity,
                model_name=self.profile.model,
                currency=self.profile.currency,
                thinking=self.profile.thinking,
            ),
        )

    def respond(self, provider, endpoint, *args, **kwargs):
        # Reply to the snapshot actually delivered to the adapter. The paper engine
        # receives no scripted commands and dispatches solely on its own wakeups.
        if not self.release.wait(5):
            raise RuntimeError("missing simulated response time")
        frame = endpoint[2]["messages"][-1]["content"]
        snapshot = frame.split()[0].removeprefix("id=")
        action, qty = next(self.answers)
        if action == "EMPTY":
            result = envelope(provider)
            result["choices"][0]["message"]["content"] = ""
            result["usage"]["completion_tokens_details"]["reasoning_tokens"] = 550
            return "OK", result
        if action == "WAIT":
            return "OK", envelope(provider, reply(0, "WAIT", id=snapshot)["reply"])
        data = reply(0, action, id=snapshot, held=action != "OPEN", qty=qty)["reply"]
        if action == "OPEN" and self.allow_add:
            data["plan"] = dict(allow_adverse_add=True, max_added_qty="0.005")
        return "OK", envelope(provider, data)

    def feed(self, *items):
        for row in stream(*items):
            self.session.add(row)

    def decide(self, at, mid):
        self.release = Event()
        self.feed(mark(at, str(mid)), book(at, str(mid - 1), str(mid + 1)))
        self.session.pulse(T + at + 1)
        self.release.set()
        self.assertIsNotNone(self.session.pending)
        # Wait on the real worker with a frozen receipt time. Thread scheduling
        # cannot affect simulated response latency or price.
        deadline = time.monotonic() + 5
        while self.worker.busy:
            self.session.pulse(T + at + 20)
            if self.worker.busy:
                self.assertLess(time.monotonic(), deadline, "offline worker did not return")
                time.sleep(0.001)
        self.session.pulse(T + at + 121)

    def trade(self, close_qty):
        self.answers = iter([("OPEN", "0.01"), ("REDUCE", "0.004"), ("CLOSE", close_qty)])
        self.feed(gap(0, "all", venue="binance"))
        self.decide(0, 48000)
        self.assertEqual(self.store.state.account.qty, D("0.01"))
        self.assertEqual(self.store.state.plan.stop, D("47501"))
        self.decide(1000, 48300)
        self.assertEqual(self.store.state.account.qty, D("0.006"))
        self.assertEqual(self.store.state.plan.stop, D("47501"))
        # Keep HL fresh until the 10-second reference shifts to the higher price.
        for at in range(3000, 11000, 2000):
            self.feed(mark(at, "48300"), book(at, "48299", "48301"))
        self.decide(11000, 48050)

    def check_report(self, exit_px):
        self.session.close(T + 11600)
        self.assertEqual(self.post.call_count, 3)
        self.assertTrue(self.store.verify())
        verify_receipts(self.store, self.costs)
        export(self.store, self.root, trader="proactive", costs=self.costs)
        report = json.loads((self.root / "decisions.json").read_text())
        state = self.store.state
        self.assertFalse(state.account.qty)
        self.assertFalse(state.live())
        self.assertEqual([f["px"] for f in state.fills], [D("48001"), D("48299"), exit_px])
        gross = D("0.004") * (48299 - 48001) + D("0.006") * (exit_px - 48001)
        fees = D("0.00045") * (D("0.01") * 48001 + D("0.004") * 48299 + D("0.006") * exit_px)
        self.assertEqual(state.account.fees, fees)
        self.assertEqual(state.account.realized, gross)
        self.assertEqual(state.account.cash, 5000 + gross - fees)
        self.assertEqual(D(report["review"]["closed"]["net_usd"]), gross - fees)
        self.assertEqual(D(report["review"]["account"]["trading_net_usd"]), gross - fees)
        self.assertEqual(len(state.rounds), 1)
        # Bill all three calls including any action rejected by the local gate.
        rates = self.profile.prices(T)
        unit = (830 * D(rates.input) + 150 * D(rates.cached) + 550 * D(rates.output)) / 1_000_000
        totals = report["budget"]["currencies"]["CNY"]
        self.assertEqual((totals["billed"], totals["unknown"], totals["in_flight"]), (3, 0, 0))
        self.assertEqual(D(totals["spent"]), 3 * unit)
        audit_report = audit(self.root, self.root / "costs.sqlite", cny_per_usd="8")
        self.assertEqual(audit_report["equity_usd"], state.account.cash)
        self.assertEqual(audit_report["budget"]["currencies"]["CNY"], totals)
        self.assertEqual(audit_report["review"], report["review"])
        self.assertEqual(audit_report["combined"]["net_usd"], gross - fees - 3 * unit / 8)
        self.assertEqual(audit_report["fills"]["count"], 3)
        self.assertEqual(audit_report["timeline"][0]["orders"][0]["filled"], D("0.01"))
        self.assertEqual(audit_report["timeline"][1]["orders"][0]["filled"], D("0.004"))
        self.assertTrue(audit_report["stopped"])
        for field, count in COUNTS.items():
            self.assertEqual(totals[field], 3 * count)
        self.assertEqual(len({d["command_id"] for d in report["decisions"]}), 3)
        for decision in report["decisions"]:
            self.assertEqual(decision["billing_status"], "CANDIDATE")
            self.assertEqual(decision["delay_ms"], 20)
            self.assertEqual(D(decision["actual"]), unit)
        return report

    def test_open_reduce_close_and_reconcile(self):
        self.trade("0.006")
        report = self.check_report(D("48049"))
        self.assertEqual([d["action"] for d in report["decisions"]], ["OPEN", "REDUCE", "CLOSE"])
        self.assertEqual([d["outcome"] for d in report["decisions"]], ["APPROVED"] * 3)
        self.assertEqual(report["excursions"][0]["exit_reason"], "FLAT")

    def check_add(self, qty):
        self.allow_add = True
        self.answers = iter([("OPEN", "0.01"), ("ADD", qty)])
        self.decide(0, 48000)
        self.decide(1000, 47700)
        self.session.close(T + 1300)
        result = audit(self.root, self.root / "costs.sqlite")
        self.assertEqual(result["budget"]["billed"], 2)
        self.assertEqual(self.store.state.plan.stop, D("47501"))
        return result

    def test_authorized_adverse_add_uses_unchanged_stop(self):
        result = self.check_add("0.005")
        self.assertEqual(result["timeline"][-1]["outcome"], "APPROVED")
        self.assertEqual(result["review"]["account"]["qty_btc"], "0.015")
        self.assertEqual(result["fills"]["count"], 2)

    def test_excess_adverse_add_is_rejected_without_partial_authorization(self):
        result = self.check_add("0.006")
        self.assertEqual(result["timeline"][-1]["outcome"], "REJECTED")
        self.assertEqual(result["timeline"][-1]["reason"], "ADD_LIMIT")
        self.assertEqual(result["review"]["account"]["qty_btc"], "0.01")
        self.assertEqual(result["fills"]["count"], 1)

    def test_empty_is_billable_and_retry_uses_a_new_frame(self):
        self.answers = iter([("EMPTY", None), ("WAIT", None)])
        self.decide(0, 48000)
        self.decide(1020, 48001)
        self.session.close(T + 1300)
        result = audit(self.root, self.root / "costs.sqlite")
        first, retry = result["timeline"]
        self.assertEqual((first["billing"], first["action"]), ("EMPTY", None))
        self.assertEqual((retry["triggers"], retry["action"]), (["RETRY"], "WAIT"))
        self.assertNotEqual(first["command_id"], retry["command_id"])
        self.assertEqual(retry["at_ms"] - first["response_ms"], 1000)
        self.assertEqual(result["budget"]["billed"], 2)
        self.assertEqual(result["review"]["decisions"]["wait_entry_allowed"], 1)
        self.assertFalse(result["fills"]["count"])

    def test_pending_call_never_looks_like_free_inference(self):
        self.release = Event()
        self.answers = iter([("WAIT", None)])
        try:
            self.feed(mark(0), book(0))
            self.session.pulse(T + 1)
            result = audit(self.root, self.root / "costs.sqlite", cny_per_usd="8")
            self.assertTrue(result["in_flight"])
            self.assertIsNone(result["combined"]["net_usd"])
            self.assertEqual(result["combined"]["reason"], "INCOMPLETE_BILLING")
        finally:
            self.release.set()
            self.session.close(T + 2)

    def test_audit_never_assumes_fx_or_recreates_an_unbound_budget(self):
        self.trade("0.006")
        self.session.close(T + 11600)
        missing = self.root / "missing.sqlite"
        with self.assertRaisesRegex(ValueError, "BUDGET_IDENTITY_MISMATCH"):
            audit(self.root, missing)
        self.assertFalse(missing.exists())
        with Budget(missing), self.assertRaisesRegex(ValueError, "BUDGET_IDENTITY_MISMATCH"):
            audit(self.root, missing)
        with self.assertRaisesRegex(ValueError, "INVALID_FX"):
            audit(self.root, self.root / "costs.sqlite", cny_per_usd="0")
        result = audit(self.root, self.root / "costs.sqlite")
        self.assertEqual(result["combined"], dict(net_usd=None, reason="CNY_PER_USD_REQUIRED"))
        self.assertEqual(self.post.call_count, 3)

    def test_audit_checks_receipt_price_card_in_addition_to_stored_cost(self):
        self.trade("0.006")
        self.session.close(T + 11600)
        self.costs.db.execute("UPDATE model_calls_v1 SET output_price='999'")
        with self.assertRaisesRegex(ValueError, "BUDGET_PRICE_MISMATCH"):
            audit(self.root, self.root / "costs.sqlite")

    def test_bad_close_size_remains_billable_and_stop_protects_remainder(self):
        self.trade("0.01")
        self.assertEqual(self.store.state.account.qty, D("0.006"))
        self.feed(mark(11300, "47300"), book(11300, "47299", "47301"))
        self.session.pulse(T + 11450)
        report = self.check_report(D("47299"))
        self.assertEqual(report["decisions"][-1]["reason"], "CLOSE_SIZE")
        self.assertEqual(report["excursions"][0]["exit_reason"], "STOP")
