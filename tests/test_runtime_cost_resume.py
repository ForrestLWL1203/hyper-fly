"""Restart safety for the independent API ledger. Uses only temporary local files."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fly.models.budget import Budget
from fly.models.catalog import load
from fly.runtime.accounting import billing_fields, session_costs, verify_receipts
from fly.runtime.worker import Worker
from tests.test_model_budget import DAY, bill, claim


class Evidence:
    def __init__(self, *entries):
        self.entries = entries

    def decision_log(self):
        return enumerate(self.entries, 1)


class ResumeBudgetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "costs.sqlite"

    def test_migration_pins_once_and_keeps_legacy_claims_across_concurrent_opens(self):
        with Budget(self.path) as ledger:
            claim(ledger, "lost")
            # Prior to 5.4 the only table was model_calls_v1.
            ledger.db.execute("DROP TABLE model_budget_identity_v1")
        with self.assertRaisesRegex(ValueError, "BUDGET_IDENTITY_MISMATCH"):
            Budget(self.path, expected_identity="a" * 32)

        def migrate(_):
            with Budget(self.path) as ledger:
                return ledger.identity

        with ThreadPoolExecutor(max_workers=4) as pool:
            identities = set(pool.map(migrate, range(4)))
        self.assertEqual(len(identities), 1)
        identity = identities.pop()
        self.assertRegex(identity, "^[a-f0-9]{32}$")
        with Budget(self.path, expected_identity=identity) as ledger:
            self.assertEqual(ledger.identity, identity)
            self.assertEqual(ledger.receipt("lost")["status"], "RESERVED")
            self.assertEqual(claim(ledger, "new", provider="qwen")["reason"], "BUDGET_EXHAUSTED")
            with self.assertRaisesRegex(ValueError, "DUPLICATE_REQUEST"):
                claim(ledger, "lost", now=DAY)

    def test_missing_empty_or_replaced_database_is_never_initialized_by_resume(self):
        with Budget(self.path) as original:
            identity = original.identity
        self.path.rename(self.root / "history.sqlite")
        with self.assertRaisesRegex(ValueError, "BUDGET_IDENTITY_MISMATCH"):
            Budget(self.path, expected_identity=identity)
        self.assertFalse(self.path.exists())
        self.path.touch()
        with self.assertRaisesRegex(ValueError, "BUDGET_IDENTITY_MISMATCH"):
            Budget(self.path, expected_identity=identity)
        self.assertEqual(self.path.stat().st_size, 0)
        with Budget(self.path) as replacement:
            self.assertNotEqual(replacement.identity, identity)
        with self.assertRaisesRegex(ValueError, "BUDGET_IDENTITY_MISMATCH"):
            Budget(self.path, expected_identity=identity)

    def test_identity_change_after_open_blocks_reservation(self):
        with Budget(self.path) as ledger:
            ledger.db.execute("UPDATE model_budget_identity_v1 SET id=?", ("f" * 32,))
            with self.assertRaisesRegex(ValueError, "BUDGET_IDENTITY_MISMATCH"):
                claim(ledger, "replaced")
            self.assertEqual(ledger.summary(), {"days": {}})

    def test_worker_checks_identity_before_calling_gateway(self):
        with Budget(self.path) as ledger:
            original_identity = ledger.identity
        self.path.rename(self.root / "history.sqlite")
        with Budget(self.path):
            pass
        worker = Worker(
            load()[1]["deepseek"], self.path, daily_limit="1", expected_identity=original_identity
        )
        frame = dict(snapshot_hash="b" * 64, id="b" * 12, timeout_ms=30_000)
        with (
            patch("fly.models.gateway.call") as call,
            patch("fly.models.gateway.utc_ms", return_value=DAY),
        ):
            self.assertTrue(worker.submit(frame, deadline_ms=DAY + 30_000))
            worker.close()
            self.assertEqual(worker.poll().status, "BUDGET_IDENTITY_MISMATCH")
        call.assert_not_called()
        with Budget(self.path) as replacement:
            self.assertEqual(replacement.summary(), {"days": {}})

    def test_historical_mock_and_paid_runs_keep_separate_providers_and_unsettled_costs(self):
        with Budget(self.path) as ledger:
            claim(ledger, "unrelated")
            bill(ledger, "unrelated")
            claim(ledger, "paid", now=DAY)
            bill(ledger, "paid")
            claim(ledger, "lost", now=DAY, provider="gpt", currency="USD")
            rows = [
                dict(model="mock", command_id="unrelated"),
                dict(model="deepseek", command_id="paid"),
                dict(model="gpt", command_id="lost", reason="INTERRUPTED"),
                dict(model="gpt", command_id="lost", reason="DUPLICATE_REQUEST"),
                dict(model="gpt", command_id="interrupted_before_reservation", reason="INTERRUPTED"),
            ]
            first = session_costs(rows, ledger, model="mock")
            self.assertEqual(
                (first["mode"], first["requests"], first["billed"], first["in_flight"]),
                ("mixed", 2, 1, 1),
            )
            self.assertEqual(first["currencies"]["CNY"]["spent"], "0.0051")
            self.assertEqual(first["currencies"]["USD"]["reserved"], "0.01")
            self.assertNotIn("billing_status", rows[0])
            self.assertNotIn("billing_status", rows[3])
            self.assertEqual(rows[2]["billing_status"], "RESERVED")
            self.assertIsNone(ledger.receipt("interrupted_before_reservation"))
            self.assertEqual(session_costs(rows, ledger, model="qwen"), first)
            self.assertEqual(session_costs(rows[1:], ledger, model="gpt")["mode"], "api")
            verify_receipts(Evidence(*(dict(result=row) for row in rows)), ledger)

    def test_authoritative_bills_are_immutable_and_same_identity_rollback_is_detected(self):
        with Budget(self.path) as ledger:
            claim(ledger, "sent")
            held = dict(model="deepseek", command_id="sent", **billing_fields(ledger.receipt("sent")))
            settlement = bill(ledger, "sent")
            verify_receipts(Evidence(dict(result=held)), ledger)
            final = dict(held, **billing_fields(settlement))
            history = Evidence(dict(result=final))
            verify_receipts(history, ledger)
            with self.assertRaisesRegex(ValueError, "BUDGET_RECEIPT_MISMATCH"):
                verify_receipts(history, None)
            with self.assertRaisesRegex(ValueError, "BUDGET_RECEIPT_MISMATCH"):
                session_costs([dict(final, model="gpt")], ledger, model="gpt")
            ledger.db.execute("UPDATE model_calls_v1 SET cost='0' WHERE request_id='sent'")
            with self.assertRaisesRegex(ValueError, "BUDGET_RECEIPT_MISMATCH"):
                verify_receipts(history, ledger)
            ledger.db.execute("DELETE FROM model_calls_v1")
            with self.assertRaisesRegex(ValueError, "BUDGET_RECEIPT_MISMATCH"):
                verify_receipts(history, ledger)

    def test_late_receipts_are_verified_even_if_actor_preempted_the_call(self):
        row = dict(model="qwen", command_id="late", reason="STALE_REQUEST", **billing_fields(None))
        with Budget(self.path) as ledger:
            claim(ledger, "late", provider="qwen")
            paid = bill(ledger, "late", status="REPLY_TIMEOUT", usage=None)
            late = dict(command_id="late", **billing_fields(paid))
            evidence = Evidence(dict(result=row), dict(late_request_id="late", late_receipt=late))
            verify_receipts(evidence, ledger)
            totals = session_costs([row.copy()], ledger, model="mock")
            self.assertEqual((totals["unknown"], totals["billed"]), (1, 1))
            ledger.db.execute("DELETE FROM model_calls_v1")
            with self.assertRaisesRegex(ValueError, "BUDGET_RECEIPT_MISMATCH"):
                verify_receipts(evidence, ledger)

    def test_mock_only_and_unissued_api_request_need_no_synthetic_receipt(self):
        history = Evidence(
            dict(result=dict(model="mock", command_id="m")),
            dict(
                result=dict(
                    model="deepseek", command_id="unknown", reason="INTERRUPTED", **billing_fields(None)
                )
            ),
        )
        verify_receipts(history, None)
