"""Offline DeepSeek balance polling. No real account, model or network."""

import asyncio
import os
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fly.models import balance
from fly.models.catalog import KEYS


KEY = "synthetic-model-key"


def body(*rows, available=True):
    return dict(
        is_available=available,
        balance_infos=[dict(currency=unit, total_balance=value) for unit, value in rows],
    )


class BalanceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = SimpleNamespace(
            model="deepseek", worker=object(), stopping=False, protection_only=False, balance_alert=None,
        )
        self.enterContext(patch.dict(os.environ, {KEYS["deepseek"]: KEY}, clear=True))
        self.query = self.enterContext(patch("fly.models.transport.deepseek_balance"))
        self.log = self.enterContext(patch("fly.models.balance.diagnostics.emit"))

    def test_provider_availability_and_currency_thresholds(self):
        self.assertEqual(
            balance._alert(body(("USD", "3"), available=False)), {"code": "INSUFFICIENT_BALANCE"}
        )
        for unit, value, shown in (
            ("CNY", "10", "10.00"), ("USD", "1.5000", "1.50"), ("USD", "0.30", "0.30"),
            ("CNY", "0.00", "0.00"),
        ):
            self.assertEqual(
                balance._alert(body((unit, value))),
                {"code": "LOW_BALANCE", "currency": unit, "amount": shown},
            )
        for info in (
            body(("CNY", "10.00001")), body(("USD", "1.50001")),
            body(("CNY", "0"), ("USD", "40")), body(("CNY", "500"), ("USD", "0.02")),
        ):
            self.assertIsNone(balance._alert(info))
        self.assertEqual(
            balance._alert(body(("USD", "0"), ("CNY", "0.30"))),
            {"code": "LOW_BALANCE", "currency": "CNY", "amount": "0.30"},
        )

    def test_malformed_or_ambiguous_data_is_not_fabricated_credit(self):
        for bad in (
            None, {}, body(available=0), body(), body(("CNY", 1)), body(("EUR", "1.2")),
            body(("USD", "2"), ("USD", "1")), body(("CNY", "NaN")), body(("USD", "1e-6")),
            body(("CNY", "0"), ("USD", KEYS["deepseek"])),
        ):
            with self.subTest(body=bad), self.assertRaisesRegex(ValueError, "^INVALID_BALANCE$"):
                balance._alert(bad)

    async def test_off_loop_and_not_more_than_once_per_interval(self):
        now = 0
        seen = []
        threads = []

        def query(secret, *, cancelled):
            threads.append(threading.get_ident())
            remaining = ("0.30", "500")[len(threads) - 1]
            return "OK", body(("CNY", remaining))

        async def advance(seconds):
            nonlocal now
            seen.append(self.session.balance_alert)
            if len(seen) == 3:
                self.session.stopping = True
            else:
                now = (899_999, 900_000)[len(seen) - 1]

        self.query.side_effect = query
        with patch("fly.models.balance.asyncio.sleep", advance):
            await balance.monitor(self.session, lambda: now)
        self.assertEqual(self.query.call_count, 2)
        self.assertEqual(self.query.call_args.args, (KEY,))
        self.assertNotIn(threading.get_ident(), threads)
        low = {"code": "LOW_BALANCE", "currency": "CNY", "amount": "0.30"}
        self.assertEqual(seen, [low, low, None])

    async def test_wrong_provider_protection_missing_key_and_shutdown_do_not_probe(self):
        for name, protection, stopping, key in (
            ("mock", False, False, KEY), ("gpt", False, False, KEY),
            ("deepseek", True, False, KEY), ("deepseek", False, True, KEY),
            ("deepseek", False, False, ""),
        ):
            s = self.session
            s.model, s.protection_only, s.stopping = name, protection, stopping
            os.environ[KEYS["deepseek"]] = key

            async def retire(seconds):
                s.stopping = True

            with patch("fly.models.balance.asyncio.sleep", retire):
                await balance.monitor(s, lambda: 0)
        self.query.assert_not_called()

    async def test_failure_does_not_clear_previous_alert_or_disclose_provider_exception(self):
        self.query.side_effect = [
            ("INSUFFICIENT_BALANCE", None), OSError(KEY), ("OK", body(("CNY", KEY))),
            ("TRANSPORT_ERROR", None), ("OK", body(("CNY", "12"))),
        ]
        seen = []

        async def advance(seconds):
            seen.append(self.session.balance_alert)
            self.session.stopping = len(seen) == 5

        with patch("fly.models.balance.asyncio.sleep", advance):
            await balance.monitor(self.session, lambda: len(seen) * 900_000)
        self.assertEqual(seen, [{"code": "INSUFFICIENT_BALANCE"}] * 4 + [None])
        self.assertNotIn(KEY, str(self.log.call_args_list))
        self.assertFalse(self.session.protection_only)

    async def test_handover_cannot_import_an_old_response(self):
        def check(secret, *, cancelled):
            self.session.worker = object()
            self.session.balance_alert = None
            return "OK", body(available=False)

        async def retire(seconds):
            self.session.stopping = True

        self.query.side_effect = check
        with patch("fly.models.balance.asyncio.sleep", retire):
            await balance.monitor(self.session, lambda: 0)
        self.assertIsNone(self.session.balance_alert)

    async def test_cancel_pending_probe_revokes_dispatch_permission(self):
        entered, release, done = threading.Event(), threading.Event(), threading.Event()
        revoked = []

        def pending(secret, *, cancelled):
            entered.set()
            release.wait(2)
            revoked.append(cancelled())
            done.set()
            return "OK", body(available=False)

        self.query.side_effect = pending
        task = asyncio.create_task(balance.monitor(self.session, lambda: 0))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        self.assertTrue(await asyncio.to_thread(done.wait, 1))
        self.assertEqual(revoked, [True])
        self.assertIsNone(self.session.balance_alert)
