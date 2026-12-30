"""No provider or wall clock. All costs below use a single simulated billing unit."""

import json
import unittest
from decimal import Decimal, localcontext

from fly.decision.limits import Limits


DAY = 86_400_000


class BudgetTests(unittest.TestCase):
    def test_in_flight_reservations_and_unknown_charges_share_the_same_cap(self):
        limits = Limits(daily_limit="1")
        self.assertTrue(limits.reserve("first", 1, "0.70"))
        self.assertTrue(limits.reserve("second", 2, "0.3"))
        self.assertFalse(limits.reserve("blocked", 3, "0.000001"))
        limits.settle("first", "0.2")
        self.assertTrue(limits.reserve("third", 4, "0.5"))
        limits.settle("second", None)
        self.assertEqual(
            limits.summary(),
            {
                "daily_limit": "1",
                "days": {
                    "1970-01-01": dict(
                        requests=3,
                        denied=1,
                        in_flight=1,
                        unknown=1,
                        reserved="0.5",
                        spent="0.5",
                        remaining="0",
                    )
                },
            },
        )
        limits.settle("third", "0")
        self.assertTrue(limits.reserve("fourth", 5, "0.5"))
        self.assertFalse(limits.reserve("overflow", 5, "0.01"))

    def test_request_day_not_response_day_and_midnight_reset(self):
        limits = Limits(daily_limit="1.00")
        self.assertTrue(limits.reserve("a", DAY - 1, "1"))
        self.assertTrue(limits.reserve("b", DAY, "1"))
        limits.settle("b", "0.7")
        limits.settle("a", "0.1")
        self.assertFalse(limits.reserve("c", DAY + 1, "0.4"))
        days = limits.summary()["days"]
        self.assertEqual(days["1970-01-01"]["remaining"], "0.9")
        self.assertEqual(days["1970-01-02"]["remaining"], "0.3")
        with self.assertRaisesRegex(ValueError, "DUPLICATE_REQUEST"):
            limits.reserve("a", 2 * DAY, "0.1")

    def test_zero_cap_is_distinct_from_unlimited(self):
        limited = Limits(daily_limit="0")
        self.assertFalse(limited.reserve("a", 0, "0.01"))
        self.assertTrue(limited.reserve("b", 0, "0"))
        limited.settle("b", "0")
        unlimited = Limits()
        self.assertTrue(unlimited.reserve("a", 0, "0.01"))
        unlimited.settle("a", None)
        self.assertEqual(unlimited.summary()["daily_limit"], None)
        self.assertIsNone(unlimited.summary()["days"]["1970-01-01"]["remaining"])
        self.assertEqual(unlimited.summary()["days"]["1970-01-01"]["spent"], "0.01")

    def test_repeat_ids_and_overcharges_cannot_release_or_double_debit(self):
        limits = Limits(daily_limit="1")
        limits.reserve("ok", 0, "0.4")
        limits.reserve("rejected", 0, "1")
        before = limits.to_dict()
        for key in ("ok", "rejected"):
            with self.assertRaisesRegex(ValueError, "DUPLICATE_REQUEST"):
                limits.reserve(key, 1, "0")
        for key in ("unknown", "rejected"):
            with self.assertRaisesRegex(ValueError, "NOT_RESERVED"):
                limits.settle(key, None)
        with self.assertRaisesRegex(ValueError, "COST_EXCEEDS_RESERVATION"):
            limits.settle("ok", "0.40000000000000001")
        self.assertEqual(limits.to_dict(), before)
        limits.settle("ok", "0.25")
        with self.assertRaisesRegex(ValueError, "NOT_RESERVED"):
            limits.settle("ok", "0")
        self.assertEqual(limits.summary()["days"]["1970-01-01"]["remaining"], "0.75")

    def test_amounts_stay_exact_even_when_caller_uses_low_decimal_precision(self):
        maximum = "9999999999999999999"
        tiny = "0." + "0" * 37 + "1"
        with localcontext() as ctx:
            ctx.prec = 2
            limits = Limits(daily_limit=maximum)
            limits.reserve("a", 0, maximum)
            self.assertFalse(limits.reserve("b", 1, tiny))
            limits.settle("a", tiny)
            self.assertFalse(limits.reserve("c", 2, maximum))
            self.assertEqual(
                limits.summary()["days"]["1970-01-01"]["remaining"],
                "9999999999999999998." + "9" * 38,
            )
            unlimited = Limits()
            for key, amount in enumerate([maximum, maximum, tiny]):
                unlimited.reserve(str(key), 0, amount)
                unlimited.settle(str(key), amount)
            self.assertEqual(
                unlimited.summary()["days"]["1970-01-01"]["spent"],
                "19999999999999999998." + "0" * 37 + "1",
            )

    def test_invalid_numbers_ids_and_times_cannot_mutate_the_budget(self):
        limits = Limits()
        limits.reserve("a", 0, "1")
        before = limits.to_dict()
        for invalid in (
            "",
            "-1",
            "-0",
            ".5",
            "01",
            " 1",
            "NaN",
            "Infinity",
            "1e800",
            "9" * 20,
            "1" * 10000,
            True,
            1,
            0.1,
            Decimal("1"),
        ):
            with self.subTest(value=str(invalid)[:24]):
                with self.assertRaises(ValueError):
                    Limits(daily_limit=invalid)
                with self.assertRaises(ValueError):
                    limits.reserve("b", 1, invalid)
                with self.assertRaises(ValueError):
                    limits.settle("a", invalid)
        for bad in ("", " ", 1, None, "bad\nkey", []):
            with self.assertRaises(ValueError):
                limits.reserve(bad, 0, "1")
            with self.assertRaises(ValueError):
                limits.settle(bad, None)
        for time in (-1, True, 1.0, 2**63 - 1, 2**63):
            with self.assertRaises(ValueError):
                limits.reserve("b", time, "1")
        with self.assertRaises(ValueError):
            limits.reserve("b", 1, None)
        self.assertEqual(limits.to_dict(), before)

    def test_restore_preserves_outstanding_and_settled_requests_and_admission_order(self):
        limits = Limits(daily_limit="0.99", retry_ms=25, max_retries=3)
        limits.reserve("x", 10, "0.99")
        self.assertFalse(limits.reserve("y", 11, "0.1"))
        limits.settle("x", "0.23")
        limits.reserve("z", 12, "0.1")
        limits.reserve("u", 13, "0.01")
        limits.settle("u", None)
        checkpoint = json.loads(json.dumps(limits.to_dict()))
        restored = Limits.from_dict(checkpoint)
        self.assertEqual(restored.to_dict(), checkpoint)
        self.assertEqual(restored.summary(), limits.summary())
        self.assertEqual(restored.retry_at("EMPTY", now=15, attempt=2), 115)
        checkpoint["history"].clear()
        self.assertEqual(restored.to_dict(), limits.to_dict())
        with self.assertRaises(ValueError):
            restored.reserve("y", 14, "0.1")
        with self.assertRaises(ValueError):
            restored.settle("x", "0")
        restored.settle("z", "0.02")
        self.assertEqual(restored.summary()["days"]["1970-01-01"]["remaining"], "0.73")
        self.assertEqual(limits.summary()["days"]["1970-01-01"]["remaining"], "0.65")

    def test_restore_rejects_noncanonical_or_impossible_history(self):
        limits = Limits(daily_limit="1")
        limits.reserve("a", 0, "1")
        limits.settle("a", None)
        state = limits.to_dict()
        first, second = state["history"]
        for bad in (
            [],
            {},
            dict(state, version=True),
            dict(state, version=2),
            dict(state, count=0),
            dict(state, history={}),
            dict(state, daily_limit="0.9"),
        ):
            with self.assertRaises(ValueError):
                Limits.from_dict(bad)
        for history in (
            [first, first],
            [second],
            [first, second, second],
            [None],
            [dict(first, accepted=1)],
            [dict(first, accepted=False)],
            [dict(first, extra=True)],
            [first, dict(second, actual=1)],
            [first, dict(second, actual="1.1")],
        ):
            with self.assertRaises(ValueError):
                Limits.from_dict(dict(state, history=history))
        data = limits.to_dict()
        data["history"][0]["maximum"] = "100"
        self.assertEqual(state, limits.to_dict())


class RetryTests(unittest.TestCase):
    def test_retryable_errors_use_bounded_exponential_backoff(self):
        limits = Limits()
        for reason in (
            "EMPTY",
            "TRUNCATED",
            "NOT_JSON",
            "NOT_COMPLETE",
            "TRANSPORT_ERROR",
            "REPLY_TIMEOUT",
            "INVALID_MESSAGE",
            "INVALID_NEXT_MIN",
            "MISSING_TEXT",
            "INVALID_FIELDS",
            "INVALID_WATCH",
        ):
            with self.subTest(reason=reason):
                self.assertEqual(limits.retry_at(reason, now=17, attempt=0), 1017)
                self.assertEqual(limits.retry_at(reason, now=1017, attempt=1), 3017)
                self.assertIsNone(limits.retry_at(reason, now=3017, attempt=2))
        self.assertIsNone(Limits(max_retries=0).retry_at("EMPTY", now=10, attempt=0))

    def test_no_retries_for_stale_denied_or_unknown_outcomes(self):
        limits = Limits()
        for reason in (
            "EXPIRED",
            "WRONG_ID",
            "STALE_DECISION",
            "STALE_EXECUTION",
            "STALE_REQUEST",
            "INPUT_LIMIT",
            "ALREADY_PROCESSED",
            "RISK_BUDGET",
            "PRICE_PRECISION",
            "NOT_ALLOWED",
            "DUPLICATE_REQUEST",
            "INVALID_REPLACEMENT",
            "REDUCE_LIMIT",
            "EXIT_PENDING",
            "DAILY_LIMIT",
            "OK",
            "NEW_ERROR",
        ):
            self.assertIsNone(limits.retry_at(reason, now=0, attempt=0))

    def test_invalid_configuration_and_clock_overflow_do_not_schedule(self):
        for value in (-1, True, 0.5, "2", 64, 2**62):
            with self.assertRaises(ValueError):
                Limits(max_retries=value)
        for value in (0, -1, True, 1.5, "1000", 2**63):
            with self.assertRaises(ValueError):
                Limits(retry_ms=value)
        limits = Limits(max_retries=63, retry_ms=1)
        self.assertEqual(limits.retry_at("EMPTY", now=0, attempt=62), 2**62)
        self.assertIsNone(limits.retry_at("EMPTY", now=2**62, attempt=62))
        self.assertIsNone(limits.retry_at("EMPTY", now=0, attempt=2**62))
        self.assertIsNone(limits.retry_at("EMPTY", now=2**63 - 1, attempt=0))
        for value in (-1, 2**63, True, "0"):
            with self.assertRaises(ValueError):
                limits.retry_at("EMPTY", now=0, attempt=value)
            with self.assertRaises(ValueError):
                limits.retry_at("EMPTY", now=value, attempt=0)
