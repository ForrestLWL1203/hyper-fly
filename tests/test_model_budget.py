"""Paid call admission/settlement without model credentials or network access."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, Inexact, localcontext
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest

from fly.models.budget import Budget


DAY = 86_400_000
CONFIG = dict(
    provider="deepseek",
    model="flash",
    thinking="low",
    currency="CNY",
    daily_limit="0.01",
    input_tokens=1000,
    context_tokens=10000,
    output_tokens=2000,
    min_output_tokens=100,
    input_price="2",
    output_price="8",
    cached_price="0.2",
)
USAGE = dict(input_tokens=1000, output_tokens=500, cache_hit_tokens=500, reasoning_tokens=300)


def claim(db, key, now=0, **opts):
    return db.reserve(key, now, **(CONFIG | opts))


def bill(db, key, usage=USAGE, status="CANDIDATE", latency_ms=100):
    return db.settle(key, usage=usage, status=status, latency_ms=latency_ms)


class ModelBudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.tmp / "cost.sqlite"

    def test_dynamic_ceiling_and_cached_cost_survive_restart(self):
        with Budget(self.path) as db:
            initial = claim(db, "a")
            self.assertEqual(initial, dict(allowed=True, limit=1000, maximum="0.01", reason=None))
            self.assertEqual(claim(db, "b")["reason"], "BUDGET_EXHAUSTED")
        with Budget(self.path) as db:
            report = db.summary()["days"]["1970-01-01"]["CNY"]
            self.assertEqual(
                (report["reserved"], report["in_flight"], report["denied"]), ("0.01", 1, 1)
            )
            self.assertIsNone(db.receipt("missing"))
            for key in ("a", "b"):
                with self.assertRaisesRegex(ValueError, "DUPLICATE_REQUEST"):
                    claim(db, key, DAY)
            first = bill(db, "a")
            self.assertFalse(first["overrun"] or first["unknown"])
            # 500 hit + 500 miss + 500 output. Reasoning is already in output.
            self.assertEqual(first["cost"], "0.0051")
            self.assertEqual(db.receipt("a"), first)
            for key in ("missing", "a", "b"):
                with self.assertRaisesRegex(ValueError, "NOT_RESERVED"):
                    bill(db, key)
            self.assertEqual(claim(db, "c", provider="qwen", model="plus")["limit"], 362)
            second = bill(db, "c", None, "REPLY_TIMEOUT", latency_ms=2100)
            self.assertTrue(second["unknown"])
            self.assertEqual(second["cost"], "0.004896")
            report = db.summary()["days"]["1970-01-01"]["CNY"]
            self.assertEqual(report["remaining"], "0.000004")
            self.assertEqual(
                (report["timeouts"], report["avg_latency_ms"], report["timeout_pct"]), (1, 1100, "50")
            )
            self.assertEqual((report["spent"], report["reserved"]), ("0.009996", "0"))
            self.assertEqual(report["unknown"], 1)
            self.assertEqual(report["models"]["qwen/plus"]["timeouts"], 1)
            self.assertEqual(report["models"]["deepseek/flash"]["reasoning_tokens"], 300)
            self.assertEqual(report["input_tokens"], 1000)
            self.assertEqual(report["output_tokens"], 500)
            self.assertEqual(report["cache_hit_tokens"], 500)
            self.assertEqual(json.loads(json.dumps(report)), report)

    def test_prices_fixed_per_request_and_limit_pinned_per_currency_and_day(self):
        with Budget(self.path) as db:
            claim(db, "a", DAY - 1)
            claim(db, "b", DAY, daily_limit="0.02", input_price="3")
            with self.assertRaisesRegex(ValueError, "DAILY_LIMIT_CHANGED"):
                claim(db, "c", DAY, daily_limit="0.05")
            self.assertTrue(claim(db, "d", DAY, currency="USD", provider="gpt")["allowed"])
            self.assertEqual(bill(db, "a")["cost"], "0.0051")
            self.assertEqual(bill(db, "b")["cost"], "0.0056")
            self.assertTrue(claim(db, "e", DAY, daily_limit="0.0200")["allowed"])
            days = db.summary()["days"]
            self.assertEqual(days["1970-01-01"]["CNY"]["spent"], "0.0051")
            self.assertEqual(days["1970-01-02"]["CNY"]["daily_limit"], "0.02")
            self.assertEqual(days["1970-01-02"]["USD"]["reserved"], "0.01")

    def test_lost_receipt_can_only_consume_the_per_call_reservation(self):
        with Budget(self.path) as db:
            self.assertEqual(claim(db, "tiny", call_limit="0.0021")["reason"], "CALL_LIMIT_TOO_LOW")
            held = claim(db, "one", call_limit="0.004")
            self.assertEqual((held["limit"], held["maximum"]), (250, "0.004"))
            loss = bill(db, "one", None, "REPLY_TIMEOUT")
            self.assertEqual(loss["call_limit"], "0.004")
            self.assertEqual(claim(db, "two", call_limit="0.008")["limit"], 500)
            bill(db, "two")
            row = db.summary()["days"]["1970-01-01"]["CNY"]
            self.assertEqual(
                (row["spent"], row["usage_cost"], row["unknown_cost"]), ("0.0091", "0.0051", "0.004")
            )
            self.assertEqual(row["remaining"], "0.0009")
            with self.assertRaisesRegex(ValueError, "INVALID_CALL_LIMIT"):
                claim(db, "zero", call_limit="0")

    def test_unsent_releases_only_the_reserved_amount_and_preserves_identity(self):
        with Budget(self.path) as db:
            held = claim(db, "not-sent")
            receipt = db.release_unsent("not-sent", latency_ms=25)
            self.assertEqual(receipt["maximum"], held["maximum"])
            self.assertEqual((receipt["status"], receipt["cost"]), ("NOT_SENT", "0"))
            self.assertFalse(receipt["unknown"])
            self.assertIsNone(receipt["usage"])
        with Budget(self.path) as db:
            self.assertEqual(db.receipt("not-sent"), receipt)
            row = db.summary()["days"]["1970-01-01"]["CNY"]
            self.assertEqual((row["spent"], row["reserved"], row["remaining"]), ("0", "0", "0.01"))
            self.assertEqual((row["not_sent"], row["requests"], row["unknown"]), (1, 0, 0))
            self.assertEqual(row["models"]["deepseek/flash"]["not_sent"], 1)
            with self.assertRaisesRegex(ValueError, "DUPLICATE_REQUEST"):
                claim(db, "not-sent")
            self.assertEqual(claim(db, "next"), held)
            self.assertFalse(claim(db, "denied")["allowed"])
            # Even the literal status cannot waive a missing bill via normal settlement.
            ambiguous = bill(db, "next", None, "NOT_SENT")
            self.assertEqual(ambiguous["cost"], held["maximum"])
            self.assertTrue(ambiguous["unknown"])
            for key in ("missing", "not-sent", "next", "denied"):
                with self.assertRaisesRegex(ValueError, "NOT_RESERVED"):
                    db.release_unsent(key, latency_ms=30)

    def test_exhaustion_floor_context_and_missing_cache(self):
        with Budget(self.path) as db:
            self.assertEqual(claim(db, "a", context_tokens=1099)["reason"], "CONTEXT_EXHAUSTED")
            self.assertEqual(claim(db, "b", min_output_tokens=1001)["reason"], "BUDGET_EXHAUSTED")
            self.assertEqual(claim(db, "c", context_tokens=1500)["limit"], 500)
            charge = bill(
                db, "c", USAGE | dict(cache_hit_tokens=None, reasoning_tokens=None), "TRUNCATED"
            )
            self.assertEqual(charge["cost"], "0.006")
            self.assertFalse(charge["unknown"])
            report = db.summary()["days"]["1970-01-01"]["CNY"]
            self.assertEqual((report["missing_cache"], report["missing_reasoning"]), (1, 1))
            self.assertEqual(report["remaining"], "0.004")

    def test_larger_receipt_blocks_same_currency_not_another_day(self):
        with Budget(self.path) as db:
            claim(db, "a", output_tokens=500)
            paid = bill(db, "a", USAGE | dict(input_tokens=1600))
            self.assertTrue(paid["overrun"])
            self.assertEqual(paid["cost"], "0.0063")
        with Budget(self.path) as db:
            self.assertEqual(claim(db, "b", provider="qwen")["reason"], "COST_OVERRUN")
            self.assertTrue(claim(db, "c", currency="USD")["allowed"])
            self.assertTrue(claim(db, "d", DAY)["allowed"])
            self.assertEqual(db.summary()["days"]["1970-01-01"]["CNY"]["overruns"], 1)
            bill(db, "d", USAGE | dict(input_tokens=5000))
            self.assertEqual(db.summary()["days"]["1970-01-02"]["CNY"]["remaining"], "-0.0031")

    def test_racing_writers_cannot_spend_same_remaining_balance(self):
        barrier = Barrier(4)

        def acquire(i):
            with Budget(self.path) as db:
                barrier.wait(timeout=5)
                return claim(db, str(i))["allowed"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(acquire, range(4))), 1)
        with Budget(self.path) as db:
            report = db.summary()["days"]["1970-01-01"]["CNY"]
            self.assertEqual((report["requests"], report["denied"], report["reserved"]), (1, 3, "0.01"))

    def test_secret_and_bad_usage_are_never_persisted(self):
        secret = "sk-" + "x" * 24
        with Budget(self.path) as db:
            for kwargs in (
                dict(thinking=secret),
                dict(model=secret),
                dict(input_price="0"),
                dict(cached_price="2.1"),
                dict(input_tokens=True),
                dict(output_price=1),
                dict(daily_limit="0"),
            ):
                with self.assertRaises(ValueError):
                    claim(db, "bad", **kwargs)
            self.assertEqual(db.summary(), {"days": {}})
            for i, bad in enumerate(
                (
                    dict(note=secret),
                    dict(reasoning_tokens=True),
                    dict(cache_hit_tokens=1001),
                    dict(output_tokens=-1),
                    dict(reasoning_tokens=501),
                )
            ):
                claim(db, str(i), i * DAY)
                r = bill(db, str(i), USAGE | bad, secret)
                self.assertTrue(r["unknown"])
                self.assertEqual(r["status"], "INVALID_REPLY")
                self.assertEqual(r["cost"], r["maximum"])
                self.assertNotIn(secret, json.dumps(r))
            for path in self.tmp.glob("*"):
                self.assertNotIn(secret.encode(), path.read_bytes())

    def test_local_decimal_context_is_isolated(self):
        tiny = "0." + "0" * 37 + "1"
        with Budget(self.path) as db, localcontext() as ctx:
            ctx.prec = 2
            ctx.traps[Inexact] = True
            claim(db, "a", cached_price=tiny)
            r = bill(db, "a")
            self.assertEqual(Decimal(r["cost"]), Decimal("0.005" + "0" * 38 + "5"))
            self.assertEqual(db.summary()["days"]["1970-01-01"]["CNY"]["spent"], r["cost"])

    def test_refuses_an_unrelated_sqlite_file(self):
        db = sqlite3.connect(self.path)
        db.execute("CREATE TABLE unrelated(data TEXT)")
        db.close()
        with self.assertRaisesRegex(ValueError, "UNKNOWN_BUDGET_SCHEMA"):
            Budget(self.path)
