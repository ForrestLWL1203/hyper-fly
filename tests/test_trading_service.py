"""Offline service test using a real ledger, feed adapter and operator mailbox."""

import asyncio
from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from fly import control, deployed, model_access as access
from fly.models import catalog
from fly.dashboard.accounts import _model_result
from fly.dashboard.reader import account_snapshot
from fly.runtime import __main__ as cli
from fly.runtime.session import LiveSession
from fly.store import Store
from tests.market.test_paper import T, stream, book, mark, gap
from tests.test_runtime_session import Controlled


class ServiceTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "account"
        self.now = T
        self.enterContext(patch.object(deployed, "_initialize", side_effect=self.initialize))
        self.enterContext(patch.object(cli, "wall_ms", side_effect=lambda: self.now))
        self.enterContext(patch.object(cli, "_calendar_updates", return_value=None))
        self.post = self.enterContext(patch("fly.models.transport.post", side_effect=AssertionError))

    _seed = staticmethod(deployed._initialize)

    def initialize(self, root, strategy):
        with patch.object(cli, "wall_ms", return_value=self.now - 3):
            self._seed(root, strategy)

    def tearDown(self):
        self.post.assert_not_called()

    def state(self):
        return control.view(self.root)

    def issue(self, action):
        row = self.state()
        ack = control.submit(self.root, action, row["revision"])
        self.assertEqual(ack["pending"], action)
        self.assertEqual(ack["mode"], row["mode"])
        with self.assertRaises(ValueError):
            control.submit(self.root, action, row["revision"])

    def owner(self, mode="STOPPED"):
        profile = catalog.load()[1]["deepseek"]
        return control.owner(self.root, mode=mode, strategy="aggressive", model=profile.model,
                             model_ref=access.identity(profile, "test-only"))

    def test_only_one_owner_pending_intent_survives_exit_but_stale_actions_cannot(self):
        with self.assertRaises(ValueError):
            self.issue("start")
        with self.owner():
            with (
                self.assertRaisesRegex(ValueError, "WRITER_ALREADY_ACTIVE"),
                self.owner(),
            ):
                pass
            self.issue("start")
            self.assertTrue(self.state()["online"])
        self.assertFalse(self.state()["online"])
        with self.owner() as mailbox:
            self.assertEqual(self.state()["pending"], "start")
            mailbox.publish(self.state()["revision"], "RUNNING")
            with self.assertRaises(ValueError):
                self.issue("stop")
            self.issue("pause")
        with self.owner("PAUSED"):
            self.assertIsNone(self.state()["pending"])
            self.issue("stop")
        with self.owner("STOPPING"):
            self.assertIsNone(self.state()["pending"])
            with self.assertRaises(ValueError):
                self.issue("resume")
        with self.owner():
            self.assertEqual(self.state()["mode"], "STOPPED")

    def test_changed_model_or_strategy_requires_new_consent_but_cannot_cancel_stop(
        self,
    ):
        with self.owner():
            self.issue("start")
        with control.owner(self.root, mode="STOPPED", strategy="conservative", model="本地模拟"):
            self.assertIsNone(self.state()["pending"])
            self.assertIn("重新确认", self.state()["error"])
        with self.owner("PAUSED"):
            self.issue("resume")
        with control.owner(self.root, mode="PAUSED", strategy="aggressive", model="api-test"):
            self.assertIsNone(self.state()["pending"])
            self.assertIn("重新确认", self.state()["error"])
            self.issue("stop")
        with self.owner("PAUSED"):
            self.assertEqual(self.state()["pending"], "stop")

    def test_first_start_without_prices_never_advertises_running(self):
        async def collect(source, **kwargs):
            self.now += 10
            source.pulse(self.now)
            self.assertEqual(self.state()["pending"], "start")
            self.assertEqual(self.state()["mode"], "STOPPED")
            self.now += 20_000
            source.pulse(self.now)
            self.assertFalse(source.session.index)
            await asyncio.Future()

        shutdown = Event()
        with (
            self.owner() as mailbox,
            patch.object(cli, "collect", side_effect=collect),
            patch.object(shutdown, "wait", side_effect=lambda _: shutdown.set()),
        ):
            self.issue("start")
            deployed._serve(self.root, mailbox, "aggressive", ["--mock"], shutdown)
            self.assertEqual(self.state()["mode"], "STOPPED")
            self.assertIsNone(self.state()["pending"])
            self.assertIn("主行情", self.state()["error"])
        self.assertEqual(deployed._committed(self.root), ("aggressive", "STOPPED"))

    def test_failed_seed_never_exposes_an_empty_or_partially_committed_database(self):
        with (
            patch.object(LiveSession, "close", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            deployed._initialize(self.root, "aggressive")
        self.assertFalse(self.root.exists())
        self.assertEqual(deployed._committed(self.root), (None, "STOPPED"))

    def test_two_rounds_share_one_account_controlled_from_standby(self):
        sessions = []

        async def collect(source, **kwargs):
            sessions.append(source.session)
            self.assertIsNone(kwargs["duration"])

            def pulse(delta=12):
                self.now += delta
                source.pulse(self.now)

            def prices():
                for row in stream(mark(self.now - T), book(self.now - T)):
                    source.add(row)
                pulse()

            prices()
            self.assertEqual(self.state()["mode"], "RUNNING")
            self.issue("pause")
            pulse()
            pulse()
            self.assertEqual(self.state()["mode"], "PAUSED")
            count = source.session.index
            prices()
            self.assertEqual(source.session.index, count)
            self.issue("resume")
            prices()
            self.assertEqual(self.state()["mode"], "RUNNING")
            self.assertGreater(source.session.index, count)
            self.issue("pause")
            pulse()
            pulse()
            self.issue("stop")
            pulse()
            pulse()
            self.assertEqual(self.state()["mode"], "STOPPING")
            await asyncio.Future()

        with self.owner() as mailbox, patch.object(cli, "collect", side_effect=collect):
            inodes = []
            for _ in range(2):
                shutdown = Event()
                self.issue("start")
                # Stop the standby loop after the actor has returned and been reconciled.
                with patch.object(shutdown, "wait", side_effect=lambda _: shutdown.set()):
                    deployed._serve(self.root, mailbox, "aggressive", ["--mock"], shutdown)
                self.assertEqual(self.state()["mode"], "STOPPED")
                self.assertEqual(
                    account_snapshot(self.root, self.state())["summary"]["equity"],
                    "5000",
                )
                inodes.append((self.root / "paper.sqlite").stat().st_ino)
                self.now += 100
            self.assertEqual(*inodes)
            self.assertEqual(len(sessions), 2)
            self.assertTrue(all(s.closing and s.worker._closed for s in sessions))
            self.assertEqual(list(self.root.rglob("paper.sqlite")), [self.root / "paper.sqlite"])
            self.assertEqual(deployed._committed(self.root), ("aggressive", "STOPPED"))

    def switch(self, target="conservative"):
        row = self.state()
        ack = control.submit(self.root, "switch", row["revision"], strategy=target)
        self.assertEqual((ack["pending"], ack["target"], ack["origin"]), ("switch", target, row["mode"]))
        with self.assertRaises(ValueError):
            control.submit(self.root, "switch", ack["revision"], strategy=target)

    def test_switch_before_start_and_after_crash_between_ledger_and_mailbox_commits(self):
        with self.owner() as owner, patch.object(cli, "collect") as feed:
            for bad in ("aggressive", "both", None):
                with self.assertRaises(ValueError):
                    self.switch(bad)
            self.switch()
            shutdown = Event()
            with patch.object(shutdown, "wait", side_effect=lambda _: shutdown.set()):
                deployed._serve(self.root, owner, "aggressive", ["--mock"], shutdown)
            self.assertEqual(self.state()["strategy"], "conservative")
            self.assertEqual(deployed._committed(self.root), ("conservative", "STOPPED"))
            self.now += 100
            self.switch("aggressive")
            with (
                patch.object(owner, "switched", side_effect=RuntimeError("crash")),
                self.assertRaisesRegex(RuntimeError, "crash"),
            ):
                deployed._serve(self.root, owner, "conservative", ["--mock"], Event())
            self.assertEqual(deployed._committed(self.root), ("aggressive", "STOPPED"))
            self.assertEqual(self.state()["pending"], "switch")
            feed.assert_not_called()
        self.now += 100
        shutdown = Event()
        with (
            patch.object(shutdown, "wait", side_effect=lambda _: shutdown.set()),
            patch.object(cli, "collect") as feed,
        ):
            deployed.serve(self.root, shutdown)
            feed.assert_not_called()
        self.assertIsNone(self.state()["pending"])
        self.assertEqual(self.state()["strategy"], "aggressive")
        with Store(self.root / "paper.sqlite", readonly=True) as store:
            self.assertEqual(store.state.mode, "STOPPED")
            self.assertEqual(
                sum(e.kind == "StrategyChanged" for group in store.history() for e in group), 2
            )
            self.assertTrue(store.verify())

    def test_stop_is_procedural_across_disconnect_partial_fill_and_restart(self):
        self.run_exit("stop")

    def test_running_switch_recovers_partial_close_then_starts_only_the_new_strategy(self):
        self.run_exit("running")

    def test_paused_switch_recovers_partial_close_and_keeps_pause(self):
        self.run_exit("paused")

    def run_exit(self, case):
        workers = []

        def make_session(store, worker, **opts):
            actor = LiveSession(store, Controlled(store), **opts)
            workers.append(actor.worker)
            return actor

        def tick(source, offset, *items):
            self.now = T + offset
            for row in stream(*items):
                source.add(row)
            self.now += 1
            source.pulse(self.now)

        async def first(source, **_):
            tick(source, 0, mark(0), book(0))
            worker = source.session.worker
            worker.answer(
                "OPEN",
                qty="0.03",
                style_use="APPLIED",
                plan=dict(
                    allow_adverse_add=False,
                    max_added_qty="0",
                    stop_mark_px="47500",
                    risk_usd="20",
                ),
            )
            tick(source, 10)
            tick(source, 120)
            self.assertEqual(source.session.state.account.qty, Decimal("0.03"))
            if case != "running":
                self.issue("pause")
                tick(source, 130)
                tick(source, 132)
                self.assertEqual(self.state()["mode"], "PAUSED")
            calls = len(worker.requests)
            if case == "stop":
                self.issue("stop")
            else:
                self.switch()
            tick(source, 135, gap(135, "book"))
            self.assertEqual(self.state()["mode"], "STOPPING")
            tick(source, 500)
            self.assertEqual(source.session.state.account.qty, Decimal("0.03"))
            tick(
                source,
                600,
                gap(599, "book", False),
                mark(600),
                book(600, buy_qty="0.01"),
            )
            tick(source, 709)
            self.assertEqual(source.session.state.account.qty, Decimal("0.02"))
            self.assertEqual(self.state()["mode"], "STOPPING")
            self.assertEqual(len(worker.requests), calls)
            self.assertEqual(self.state()["strategy"], "aggressive")
            if case != "stop":
                self.assertEqual(self.state()["pending"], "switch")
                self.assertEqual(self.state()["origin"], case.upper())
            self.now += 3
            return {"stopped": "SIGTERM"}

        async def second(source, **_):
            if len(workers) == 3:
                self.assertNotEqual(case, "stop")
                self.assertTrue(workers[0].closed and workers[1].closed)
                tick(source, 1500, mark(1500), book(1500))
                self.assertEqual(self.state()["mode"], case.upper())
                self.assertEqual(self.state()["strategy"], "conservative")
                self.assertEqual(source.session.trader, "conservative")
                self.assertFalse(source.session.state.account.qty)
                self.assertFalse(source.session.state.live())
                self.assertEqual(len(source.session.worker.requests), int(case == "running"))
                if case == "running":
                    self.assertIn("保守", str(source.session.worker.requests[0]["messages"]))
                    self.assertIn("旧仓已平", str(source.session.worker.requests[0]["messages"]))
                    self.assertIn("新盘口", str(source.session.worker.requests[0]["messages"]))
                return {"stopped": "SIGTERM"}
            self.assertEqual(len(workers), 2)
            tick(source, 1000, mark(1000), book(1000))
            tick(source, 1200)
            self.assertEqual(source.session.state.account.qty, 0)
            self.assertFalse(source.session.state.live())
            self.assertEqual(source.session.worker.requests, [])
            await asyncio.Future()

        _model_result(self.root, catalog.load()[1]["deepseek"], "test-only", True, True)
        access.write(self.root.parent / "runtime.json", dict(mode="api", provider="deepseek"))
        with patch.object(cli, "LiveSession", side_effect=make_session):
            with (
                self.owner() as mailbox,
                patch.object(cli, "collect", side_effect=first),
            ):
                self.issue("start")
                deployed._serve(self.root, mailbox, "aggressive", ["--mock"], Event())
            self.assertEqual(deployed._committed(self.root), ("aggressive", "STOPPING"))
            self.now = T + 900
            shutdown = Event()
            with ExitStack() as stack:
                stack.enter_context(patch.object(cli, "collect", side_effect=second))
                stack.enter_context(patch.object(cli, "Worker"))
                stack.enter_context(patch.object(LiveSession, "wait_for_history"))
                stack.enter_context(patch("fly.models.balance.monitor", return_value=None))
                stack.enter_context(patch("fly.runtime.availability.Availability.run", return_value=None))
                stack.enter_context(patch.object(shutdown, "wait", side_effect=lambda _: shutdown.set()))

                # Advance the deterministic clock on the handoff to a new actor.
                def sleep(seconds):
                    self.now += round(seconds * 1000)

                stack.enter_context(patch.object(deployed.time, "sleep", side_effect=sleep))
                deployed.serve(self.root, shutdown)
            mode = "STOPPED" if case == "stop" else case.upper()
            self.assertIsNone(self.state()["pending"])
            self.assertEqual(self.state()["mode"], mode)
            self.assertEqual(len(workers), 2 if case == "stop" else 3)
            view = account_snapshot(self.root, self.state(), now_ms=self.now)
            self.assertEqual(view["summary"]["closed"], 1)
            self.assertLess(Decimal(view["summary"]["equity"]), 5000)
            if case != "stop":
                self.assertEqual(view["positions"][0]["reason"], "切换风格清仓")
            with Store(self.root / "paper.sqlite", readonly=True) as store:
                self.assertEqual(store.state.mode, mode)
                self.assertEqual(len(store.state.rounds), 1)
                self.assertEqual(
                    store.state.rounds[0]["reason"], "MANUAL" if case == "stop" else "STYLE_SWITCH"
                )
                self.assertTrue(store.verify())
