"""Offline deployment tests with a real paper ledger, mailbox and synthetic keys."""

import asyncio
from contextlib import ExitStack
from decimal import Decimal
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from fly import control, deployed, model_access as access
from fly.dashboard import accounts
from fly.models import catalog
from fly.runtime import __main__ as cli, status
from fly.runtime.availability import Availability, PROTECTION_ONLY
from fly.runtime.settings import SessionSettings
from fly.strategies import payload
from tests import test_manual_controls as fixture
from tests.market.test_paper import T, book, gap, mark, stream, trade
from tests.test_runtime_session import Controlled


class ModelProtectionTests(TestCase):
    def setUp(self):
        x = self.x = fixture.ManualControls()
        x.setUp()
        self.addCleanup(x.doCleanups)
        self.root = x.root
        self.now = T + 500
        self.enterContext(patch.object(cli, "wall_ms", side_effect=lambda: self.now))
        self.enterContext(patch.object(cli, "_calendar_updates", return_value=None))
        self.enterContext(patch("fly.models.transport.post", side_effect=AssertionError))
        self.profile = catalog.load(catalog.DEFAULT)[1]["deepseek"]
        self.key = "local-test"
        access.write(self.root.parent / "runtime.json", dict(mode="api", provider="deepseek"))

    def stage(self, *, pending=False, paused=False, missing=False):
        x = self.x
        x.with_tp()
        if paused:
            x.submit("pause")
            x.advance(220)
            x.advance(221)
        if pending:
            x.submit("close", **x.target())
        x.actor.abort()
        x.lease.close()
        x.db.close()
        if not missing:
            accounts._model_result(self.root, self.profile, self.key, True, True)
            accounts._model_result(self.root, self.profile, self.key, False, False)

    def tick(self, source, at, *rows):
        self.now = T + at
        for row in stream(*rows):
            source.add(row)
        source.pulse(self.now)

    def serve(self, collect):
        self.assertTrue((self.root / "paper.sqlite").is_file())
        with (
            patch.object(cli, "collect", side_effect=collect),
            patch("fly.runtime.availability.Availability.run", return_value=None),
            patch("fly.models.balance.monitor", return_value=None),
        ):
            deployed.serve(self.root)

    def test_pending_close_survives_invalid_key_and_takes_only_new_liquidity(self):
        self.stage(pending=True)

        async def feed(run, **_):
            s = run.session
            self.assertEqual(control.view(self.root)["model"], PROTECTION_ONLY)
            self.assertTrue(s.protection_only)
            self.assertEqual(s.state.plan.exit_reason, "MANUAL")
            self.assertEqual(s.state.account.qty, Decimal("0.01"))
            self.tick(run, 601, mark(600), book(600, buy_qty="0.003"))
            self.tick(run, 702)
            self.assertEqual(s.state.account.qty, Decimal("0.007"))
            self.assertEqual(s.state.plan.stop, Decimal("47500"))
            self.tick(run, 801, mark(800), book(800))
            self.tick(run, 902)
            self.assertFalse(s.state.account.qty)
            self.assertIsNone(control.view(self.root)["pending"])
            self.assertEqual(s.state.rounds[-1]["reason"], "MANUAL")
            self.assertFalse(s.pending or s.worker.busy or s.settings.reviewer)
            self.assertTrue(s.store.verify())
            return {"stopped": "SIGTERM"}

        self.serve(feed)

    def test_existing_stopped_ledger_stays_in_standby_without_key_or_model_calls(self):
        x = self.x
        x.payload = payload("conservative")
        x.start()
        x.actor.control("stop", T)
        x.finish(10)
        x.db.close()
        shutdown = Event()

        def standby(_):
            row = control.view(self.root)
            self.assertTrue(row["online"])
            self.assertEqual((row["mode"], row["model"]), ("STOPPED", PROTECTION_ONLY))
            shutdown.set()

        with patch.object(shutdown, "wait", side_effect=standby), patch.object(cli, "execute") as run:
            deployed.serve(self.root, shutdown)
            run.assert_not_called()

    def test_paused_hand_close_after_missing_key_restart(self):
        self.stage(paused=True, missing=True)

        async def feed(run, **_):
            self.tick(run, 601, mark(600), book(600))
            s = run.session
            self.assertTrue(s.protection_only)
            self.assertEqual(s.state.mode, "PAUSED")
            with self.assertRaisesRegex(ValueError, control.MODEL_REQUIRED):
                control.submit(self.root, "resume", control.view(self.root)["revision"])
            control.submit(self.root, "close", control.view(self.root)["revision"],
                           plan_id=s.state.plan.plan_id, account_version=s.state.version)
            self.tick(run, 610)
            self.tick(run, 711)
            self.assertFalse(s.state.account.qty or s.pending)
            self.assertEqual(s.state.mode, "PAUSED")
            self.assertEqual(s.state.rounds[-1]["reason"], "MANUAL")
            self.assertIsNone(control.view(self.root)["pending"])
            return {"stopped": "SIGTERM"}

        self.serve(feed)

    def test_real_worker_commits_failed_receipt_then_manual_exit_without_second_call(self):
        self.stage(missing=True)
        accounts._model_result(self.root, self.profile, self.key, True, True)

        async def feed(run, **_):
            s = run.session
            self.tick(run, 601, mark(600), book(600))
            self.assertTrue(s.worker.busy)
            s.worker.close()  # Deterministically drain the injected HTTP failure.
            self.tick(run, 610)
            self.tick(run, 611)
            self.assertTrue(s.protection_only)
            self.assertEqual(s.state.plan.stop, Decimal("47500"))
            await run.availability.poll(s, cli.wall_ms)
            control.submit(self.root, "close", control.view(self.root)["revision"],
                           plan_id=s.state.plan.plan_id, account_version=s.state.version)
            self.tick(run, 620)
            self.tick(run, 721)
            self.assertFalse(s.state.account.qty or s.worker.busy or s.pending)
            self.assertEqual(s.state.rounds[-1]["reason"], "MANUAL")
            self.assertTrue(s.store.verify())
            return {"stopped": "SIGTERM"}

        with (
            patch("fly.models.gateway.utc_ms", side_effect=lambda: self.now),
            patch("fly.models.transport.post", return_value=("AUTH_ERROR", None)) as post,
        ):
            self.serve(feed)
            post.assert_called_once()

    def test_verified_handover_keeps_paused_position_and_original_protection(self):
        self.stage(paused=True)

        async def feed(run, **_):
            s, watch = run.session, run.availability
            self.tick(run, 601, mark(600), book(600))
            accounts._model_result(self.root, self.profile, self.key, False, True)
            worker = Controlled(s.store)
            with patch("fly.runtime.availability.Worker", return_value=worker):
                await watch.poll(s, cli.wall_ms)
            self.tick(run, 610)
            await watch.poll(s, cli.wall_ms)
            self.tick(run, 712, mark(711), book(711))
            self.assertEqual((s.state.mode, s.state.plan.stop), ("PAUSED", Decimal("47500")))
            self.assertFalse(s.protection_only)
            self.assertEqual(len(worker.requests), 1)
            self.assertTrue(worker.requests[0]["held"])
            self.assertNotIn("OPEN", worker.requests[0]["actions"])
            return {"stopped": "SIGTERM"}

        self.serve(feed)

    def test_active_key_rotation_and_provider_change_keep_protection_and_fence_old_reply(self):
        self.stage(paused=True, missing=True)
        accounts._model_result(self.root, self.profile, self.key, True, True)

        async def feed(run, **_):
            s, watch = run.session, run.availability
            old = s.worker
            old.close()
            s.worker = old = Controlled(s.store)
            self.tick(run, 601, mark(600), book(600))
            self.assertTrue(old.busy)
            previous = s.review_cancel
            for index, provider in enumerate(("deepseek", "qwen")):
                profile = catalog.load()[1][provider]
                secret = f"local-replacement-{index}"
                accounts._model_result(self.root, profile, secret, True, True)
                access.write(self.root.parent / "runtime.json", dict(mode="api", provider=provider))
                worker = Controlled(s.store)
                with patch("fly.runtime.availability.Worker", return_value=worker):
                    await watch.poll(s, cli.wall_ms)
                self.assertTrue(s.switching)
                self.assertTrue(old.cancelled)
                old.answer("CLOSE", execution="TAKER")
                t = 605 + index * 100
                self.tick(run, t)
                self.tick(run, t + 1)
                await watch.poll(s, cli.wall_ms)
                self.tick(run, t + 12, mark(t + 11), book(t + 11))
                self.assertTrue(old.closed)
                self.assertTrue(previous.is_set())
                self.assertFalse(s.review_cancel.is_set())
                self.assertIs(s.worker, worker)
                self.assertEqual(s.model, provider)
                self.assertEqual(s.binding["model_name"], profile.model)
                self.assertEqual(control.view(self.root)["model_ref"], access.identity(profile, secret))
                self.assertEqual((s.state.mode, s.state.plan.stop), ("PAUSED", Decimal("47500")))
                self.assertEqual(s.state.account.qty, Decimal("0.01"))
                self.assertTrue(worker.busy)
                old, previous = worker, s.review_cancel
            self.assertTrue(s.store.verify())
            return {"stopped": "SIGTERM"}

        self.serve(feed)

    def test_invalid_model_still_protects_and_only_verified_recovery_gets_handoff(self):
        self.stage()

        async def feed(run, **_):
            s, watch = run.session, run.availability
            await watch.poll(s, cli.wall_ms)
            self.assertFalse(s.switching)
            self.tick(run, 601, mark(600, "47450"), book(600, "47449", "47451"))
            self.tick(run, 702)
            self.assertEqual(s.state.rounds[-1]["reason"], "STOP")
            self.assertFalse(s.state.account.qty or s.worker.busy or s.pending)
            accounts._model_result(self.root, self.profile, "local-replacement", True, True)
            worker = Controlled(s.store)
            with patch("fly.runtime.availability.Worker", return_value=worker):
                await watch.poll(s, cli.wall_ms)
            self.tick(run, 704)
            await watch.poll(s, cli.wall_ms)
            self.tick(run, 805, mark(804), book(804))
            self.assertFalse(s.protection_only)
            self.assertEqual(control.view(self.root)["model"], self.profile.model)
            self.assertEqual(len(worker.requests), 1)
            self.assertIn("当前空仓", worker.requests[0]["messages"][-1]["content"])
            self.assertFalse(worker.requests[0]["held"])
            self.assertIsNone(status.snapshot(s, self.now).get("model_alert"))
            return {"stopped": "SIGTERM"}

        self.serve(feed)

    def test_runtime_auth_failure_revokes_remainder_preserves_stop_and_manual_channel(self):
        x = self.x
        x.with_tp()
        s = x.actor
        s.supervised_model = True
        s.settings = SessionSettings(s, self.root, controlled=True)
        s.suspend_model("MODEL_VERIFICATION_REQUIRED")
        x.advance(220)
        self.assertEqual(s.state.plan.stop, Decimal("47500"))
        self.assertTrue(s.state.live()[0].reduce_only)
        x.submit("close", **x.target())
        x.advance(230)
        x.advance(331)
        self.assertFalse(s.state.account.qty or s.pending)
        self.assertEqual(s.state.rounds[-1]["reason"], "MANUAL")
        self.assertEqual(len(x.worker.requests), 2)
        x.finish(340)

    def test_first_partial_fill_is_guarded_and_revocation_disarms_taker_topup(self):
        x = self.x
        order = x.maker()
        x.advance(201, trade(200, "first", "0.006"))
        s = x.actor
        self.assertEqual(s.state.account.qty, Decimal("0.004"))
        stop = s.state.plan.stop
        self.assertGreater(stop, 0)
        s.suspend_model("MODEL_VERIFICATION_REQUIRED")
        x.advance(245)
        current = s.state.orders[order.order_id]
        self.assertEqual(current.status, "CANCELED")
        self.assertFalse(current.fallback_px)
        self.assertEqual(s.state.plan.stop, stop)
        trigger = str(stop - 1)
        x.advance(401, mark(300, trigger), book(300, str(stop - 2), trigger))
        self.assertEqual(s.state.rounds[-1]["reason"], "STOP")
        self.assertFalse(s.state.account.qty or s.pending)
        self.assertEqual(len(x.worker.requests), 1)
        x.finish(410)

    def _manual_during_revocation(self, accepted):
        x = self.x
        x.with_tp()
        x.submit("close", **x.target())
        if accepted:
            x.advance(220)
        x.actor.suspend_model("MODEL_VERIFICATION_REQUIRED")
        x.advance(221)
        x.advance(333)
        self.assertFalse(x.actor.state.account.qty or x.view()["pending"] or x.view()["error"])
        self.assertEqual([r["reason"] for r in x.actor.state.rounds], ["MANUAL"])
        x.finish(340)

    def test_manual_close_pending_in_mailbox_when_key_fails(self):
        self._manual_during_revocation(False)

    def test_manual_close_accepted_in_same_cut_as_key_failure(self):
        self._manual_during_revocation(True)

    def test_already_returned_open_cannot_execute_after_revocation(self):
        x = self.x
        x.start()
        x.advance(1, mark(0), book(0))
        x.worker.answer("OPEN")
        x.advance(10)
        x.actor.suspend_model("MODEL_VERIFICATION_REQUIRED")
        x.advance(11)
        x.advance(111)
        self.assertFalse(x.actor.state.account.qty or x.actor.state.orders or x.actor.pending)
        self.assertEqual(len(x.worker.requests), 1)
        x.finish(120)

    def test_crash_before_receipt_update_cannot_reuse_rejected_credential(self):
        x = self.x
        x.payload = payload("conservative")
        x.start()
        with patch.object(accounts, "_now", return_value=T):
            accounts._model_result(self.root, self.profile, self.key, True, True)
        ref = access.identity(self.profile, self.key)
        x.actor.credential_ref = ref
        x.actor.supervised_model = True
        x.advance(1, mark(0), book(0))
        x.worker.answer(error="AUTH_ERROR")
        x.advance(10)
        x.advance(11)
        x.actor.abort()
        x.lease.close()
        x.db.close()
        self.assertTrue(access.verification(self.root, "deepseek", ref)["verified"])

        async def feed(run, **_):
            s = run.session
            self.assertTrue(s.protection_only)
            self.assertEqual(status.snapshot(s, self.now)["model_alert"]["code"], "AUTH_ERROR")
            await run.availability.poll(s, cli.wall_ms)
            self.assertFalse(s.switching or s.pending or s.worker.busy)
            self.assertFalse(access.verification(self.root, "deepseek", ref)["verified"])
            self.tick(run, 610, mark(600), book(600))
            return {"stopped": "SIGTERM"}

        self.serve(feed)
        with patch.object(accounts, "_now", return_value=T+700):
            accounts._model_result(self.root, self.profile, self.key, False, True)
        with patch.object(deployed, "_serve", return_value=None) as serve:
            deployed.serve(self.root)
            self.assertEqual(serve.call_args.kwargs["profile"], self.profile)

    def test_call_auth_error_is_not_a_network_error_and_cannot_retry_old_proof(self):
        x = self.x
        x.payload = payload("conservative")
        x.start()
        s = x.actor
        s.supervised_model = True
        s.settings = SessionSettings(s, self.root, controlled=True)
        with patch.object(accounts, "_now", return_value=T):
            accounts._model_result(self.root, self.profile, self.key, True, True)
        ref = access.identity(self.profile, self.key)
        watch = Availability(self.root, x.owner, self.enterContext(ExitStack()),
                             ref=ref, offline=False)
        x.advance(1, mark(0), book(0))
        x.worker.answer(error="AUTH_ERROR")
        x.advance(10)
        x.advance(11)
        self.assertEqual(status.snapshot(s, T+11)["model_alert"], {"code": "AUTH_ERROR"})
        asyncio.run(watch.poll(s, cli.wall_ms))
        self.assertFalse(access.verification(self.root, "deepseek", ref)["verified"])
        self.assertFalse(s.switching)
        x.advance(220)
        self.assertEqual(len(x.worker.requests), 1)
        x.finish(230)

    def test_bad_decision_stays_local_and_does_not_hide_a_balance_warning(self):
        for reason in ("EMPTY", "WRONG_ID", "TRUNCATED", "INVALID_REPLY", "NOT_JSON", "NOT_ALLOWED",
                       "REPLY_ID_MISMATCH", "REPLY_ID_MISSING", "REPLY_ID_INVALID", "REPLY_NOT_OBJECT"):
            with self.subTest(reason=reason), ExitStack() as stack:
                x = fixture.ManualControls()
                x.setUp()
                stack.callback(x.doCleanups)
                x.payload = payload("conservative")
                x.start()
                s = x.actor
                s.supervised_model = True
                s.call_alert = {"code": "TRANSPORT_ERROR"}
                s.balance_alert = {"code": "LOW_BALANCE", "amount": "0.10", "currency": "CNY"}
                x.advance(1, mark(0), book(0))
                x.worker.answer(error=reason)
                x.advance(10)
                x.advance(11)
                self.assertIsNone(s.call_alert)
                self.assertEqual(status.snapshot(s, T+11)["model_alert"], s.balance_alert)
                self.assertFalse(s.state.orders or s.protection_only)
                self.assertEqual(s.alarm[1], "RECOVERY" if reason in ("WRONG_ID", "INVALID_REPLY", "NOT_ALLOWED") else "RETRY")
                x.finish(20)

    def test_service_failure_still_raises_an_alert(self):
        x = self.x
        x.payload = payload("conservative")
        x.start()
        x.actor.supervised_model = True
        x.advance(1, mark(0), book(0))
        x.worker.answer(error="SERVER_ERROR")
        x.advance(10)
        x.advance(11)
        self.assertEqual(status.snapshot(x.actor, T+11)["model_alert"], {"code": "MODEL_ERROR"})
        x.finish(20)

    def test_insufficient_balance_keeps_verification_and_distinct_alert(self):
        x = self.x
        x.payload = payload("conservative")
        x.start()
        x.actor.supervised_model = True
        x.advance(1, mark(0), book(0))
        x.worker.answer(error="INSUFFICIENT_BALANCE")
        x.advance(10)
        x.advance(11)
        self.assertFalse(x.actor.protection_only)
        self.assertEqual(status.snapshot(x.actor, T+11)["model_alert"], {"code":"INSUFFICIENT_BALANCE"})
        x.finish(20)

    def test_warmup_ends_with_primary_history_without_binance(self):
        x = self.x
        x.payload = payload("conservative")
        x.start()
        x.actor.wait_for_history(T)
        x.advance(1, mark(0), book(0))
        self.assertFalse(x.worker.requests)
        x.advance(201, gap(200, "history", False))
        self.assertEqual(len(x.worker.requests), 1)
        x.finish(230)

    def test_warmup_times_out_without_history(self):
        x = self.x
        x.payload = payload("conservative")
        x.start()
        x.actor.wait_for_history(T)
        for t in (0, 2000, 4000):
            x.advance(t+1, mark(t), book(t))
        self.assertFalse(x.worker.requests)
        x.advance(5000)
        x.advance(5001)
        self.assertEqual(len(x.worker.requests), 1)
        x.finish(5100)
