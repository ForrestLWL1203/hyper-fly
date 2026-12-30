"""Runtime exports use settled local receipts, even when replies were discarded."""

from decimal import Inexact, localcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fly.models.budget import Budget
from fly.runtime.accounting import billing_fields, session_costs
from tests.test_model_budget import DAY, USAGE, bill, claim


def result(cid, reason=None, delay=120):
    return dict(
        command_id=cid,
        reason=reason,
        outcome="REJECTED" if reason else "ACCEPTED",
        delay_ms=delay,
        response_ms=None if reason else 120,
        model="profile",
        attempt=0,
    )


class RuntimeAccountingTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(Budget(root / "cost.sqlite"))

    def test_late_bill_refresh_preserves_invalidated_decision_and_does_not_double_count(self):
        claim(self.db, "late")
        original = result("late", "STALE_REQUEST", 43)
        rows = [original.copy()]
        before = session_costs(rows, self.db, model="deepseek")
        self.assertEqual((before["in_flight"], before["billed"]), (1, 0))
        self.assertEqual(before["currencies"]["CNY"]["reserved"], "0.01")
        self.assertIsNone(rows[0]["actual"])
        self.assertIsNone(rows[0]["charged"])
        self.assertEqual(rows[0]["billing_status"], "RESERVED")
        bill(self.db, "late", latency_ms=950)
        after = session_costs(rows, self.db, model="deepseek")
        row = rows[0]
        self.assertEqual({k: row[k] for k in original}, original)
        self.assertEqual(
            (row["provider"], row["model_name"], row["thinking"]), ("deepseek", "flash", "low")
        )
        self.assertEqual((row["billing_status"], row["latency_ms"]), ("CANDIDATE", 950))
        self.assertEqual((row["actual"], row["maximum"], row["charged"]), ("0.0051", "0.01", "0.0051"))
        self.assertEqual((row["usage"], row["unknown"], row["overrun"]), (USAGE, False, False))
        self.assertEqual((after["billed"], after["avg_delay_ms"]), (1, 43))
        self.assertEqual(after["currencies"]["CNY"]["avg_latency_ms"], 950)
        self.assertEqual(session_costs(rows, self.db, model="deepseek"), after)
        repeated = session_costs([row, row.copy()], self.db, model="deepseek")
        self.assertEqual(repeated["billed"], 1)
        self.assertEqual(repeated["currencies"]["CNY"]["spent"], "0.0051")

    def test_multiple_currencies_days_unknown_usage_and_local_timeouts(self):
        claim(self.db, "first")
        bill(self.db, "first")
        claim(self.db, "second", DAY, provider="qwen")
        bill(self.db, "second", None, "REPLY_TIMEOUT", 3000)
        claim(self.db, "other", currency="USD", provider="gpt")
        bill(self.db, "other", status="INVALID_REPLY")
        claim(self.db, "unrelated", DAY * 2)
        bill(self.db, "unrelated")
        rows = [
            result("first"),
            result("second", "STALE_REQUEST"),
            result("other", "INVALID_REPLY"),
            result("local", "REPLY_TIMEOUT"),
        ]
        with localcontext() as ctx:
            ctx.prec = 2
            ctx.traps[Inexact] = True
            totals = session_costs(rows, self.db, model="gpt")
        self.assertEqual((totals["mode"], totals["scope"]), ("api", "session"))
        self.assertEqual((totals["decisions"], totals["timeouts"], totals["timeout_pct"]), (4, 1, "25"))
        self.assertEqual((totals["billed"], totals["unknown"]), (3, 1))
        self.assertEqual(
            (rows[1]["actual"], rows[1]["charged"], rows[1]["unknown"]), (None, "0.01", True)
        )
        self.assertIsNone(rows[1]["usage"])
        cny, usd = (totals["currencies"][name] for name in ("CNY", "USD"))
        self.assertEqual(
            (cny["spent"], cny["usage_cost"], cny["unknown_cost"]), ("0.0151", "0.0051", "0.01")
        )
        self.assertEqual((cny["timeouts"], cny["timeout_pct"]), (1, "50"))
        self.assertEqual((usd["spent"], usd["billed"], usd["input_tokens"]), ("0.0051", 1, 1000))
        self.assertEqual(json.loads(json.dumps(totals)), totals)

    def test_denied_and_cancelled_before_post_never_billed(self):
        claim(self.db, "cancelled")
        self.assertFalse(claim(self.db, "denied")["allowed"])
        self.db.release_unsent("cancelled", latency_ms=1)
        rows = [result("cancelled", "STALE_REQUEST"), result("denied", "BUDGET_EXHAUSTED")]
        totals = session_costs(rows, self.db, model="deepseek")
        self.assertEqual((totals["denied"], totals["not_sent"], totals["billed"]), (1, 1, 0))
        self.assertEqual((totals["requests"], totals["in_flight"], totals["unknown"]), (0, 0, 0))
        self.assertEqual([r["billing_status"] for r in rows], ["NOT_SENT", "DENIED"])
        self.assertEqual(totals["currencies"]["CNY"]["spent"], "0")
        self.assertEqual(totals["currencies"]["CNY"]["reserved"], "0")

    def test_mock_empty_duplicate_and_no_receipt(self):
        claim(self.db, "already")
        bill(self.db, "already")
        rows = [result("already")]
        dry = session_costs(rows, self.db, model="mock")
        self.assertEqual((dry["mode"], dry["billed"], dry["currencies"]), ("mock", 0, {}))
        self.assertEqual(rows, [result("already")])
        dup = session_costs([result("already", "DUPLICATE_REQUEST")], self.db, model="deepseek")
        self.assertEqual(dup["billed"], 0)
        empty = session_costs([], None, model="deepseek")
        self.assertEqual(
            (empty["mode"], empty["timeout_pct"], empty["avg_delay_ms"]), ("api", None, None)
        )
        missing = session_costs([result("local", "REPLY_TIMEOUT")], None, model="deepseek")
        self.assertEqual((missing["timeout_pct"], missing["billed"]), ("100", 0))
        self.assertIsNone(billing_fields(None)["actual"])

    def test_billing_fields_allowlist_isolated_from_provider_envelope(self):
        claim(self.db, "a")
        receipt = bill(self.db, "a")
        receipt.update(raw="private", choice={"message": "private"}, **result("a"))
        receipt["usage"]["body"] = "private"
        view = billing_fields(receipt)
        self.assertFalse(view.keys() & result("a").keys())
        self.assertNotIn("private", json.dumps(view))
        self.assertNotIn("request_id", view)
