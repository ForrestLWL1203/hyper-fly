"""Dashboard confirmations exercised against a real paper ledger and mailbox."""

from concurrent.futures import Future
from contextlib import ExitStack
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fly import control
from fly.model import Event
from fly.runtime.control import TradingRun
from fly.runtime.session import LiveSession
from fly.store import Store
from fly.strategies import payload
from tests.market.test_paper import SCRIPT, T, book, gap, mark, stream, trade
from tests.test_runtime_session import Controlled


class ManualControls(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "account"
        self.root.mkdir()
        self.db = self.enterContext(Store(self.root / "paper.sqlite", compact=True))
        self.payload = json.loads(SCRIPT.read_text().splitlines()[0])["payload"] | dict(
            execution_version=2
        )
        self.lease = self.enterContext(ExitStack())

    def start(self, *, at=0, qty=None):
        if qty:
            self.payload["position"] = dict(qty=qty, entry_px="48000")
        mode = self.db.state.mode if at else "RUNNING"
        self.owner = self.lease.enter_context(
            control.owner(self.root, mode=mode, strategy="conservative", model="本地模拟")
        )
        self.worker = Controlled(self.db)
        self.actor = LiveSession(
            self.db, self.worker, start_ms=T + at, payload=self.payload, resume=bool(at)
        )
        self.run = TradingRun(self.owner, None, None).attach(self.actor, Future(), T + at)

    def advance(self, at, *items):
        for row in stream(*items):
            self.run.add(row)
        self.run.pulse(T + at)

    def view(self):
        return control.view(self.root)

    def submit(self, action, **target):
        revision = self.view()["revision"]
        control.submit(self.root, action, revision, **target)
        with self.assertRaises(ValueError):
            control.submit(self.root, action, revision, **target)
        self.assertEqual(self.view()["pending"], action)

    def target(self, order=None):
        state = self.db.state
        args = dict(plan_id=state.plan.plan_id, account_version=state.version)
        if order:
            args["order_id"] = order.order_id
        return args

    def finish(self, at):
        self.actor.close(T + at)
        self.assertTrue(self.db.verify())
        self.lease.close()

    def maker(self):
        self.start()
        self.advance(1, mark(0), book(0, buy_qty="0.002"))
        self.worker.answer(
            "OPEN",
            execution="ALO",
            limit_px="47999",
            rest_ttl_ms=5000,
            on_expiry=dict(action="IOC_REMAINDER", limit_px="48001", until_ms=T + 10000),
        )
        self.advance(10)
        self.advance(111)
        (order,) = self.db.state.live()
        self.assertTrue(order.fallback_px)
        return order

    def test_partial_cancel_keeps_fills_stop_and_mode_without_fallback(self):
        order = self.maker()
        self.advance(201, trade(200, "fill", "0.006"))
        stop = self.db.state.plan.stop
        self.submit("cancel", **self.target(order))
        self.advance(210)
        self.advance(211)
        self.assertEqual(self.view()["pending"], "cancel")
        self.assertEqual(self.db.state.orders[order.order_id].status, "CANCEL_PENDING")
        self.advance(241)
        self.assertIsNone(self.view()["pending"])
        self.assertIsNone(self.view()["error"])
        current = self.db.state
        self.assertEqual(current.mode, "RUNNING")
        self.assertEqual(current.plan.stop, stop)
        self.assertEqual(current.account.qty, Decimal("0.004"))
        (settled,) = current.orders.values()
        self.assertEqual(settled.canceled, Decimal("0.006"))
        self.assertEqual(settled.reason, "MANUAL_CANCEL")
        self.assertIsNone(settled.fallback_px)
        self.advance(401, mark(300, "47400"), book(300, "47399", "47401"))
        self.assertEqual(self.db.state.rounds[-1]["reason"], "STOP")
        self.finish(420)

    def test_empty_cancel_never_opens_a_round(self):
        order = self.maker()
        self.submit("cancel", **self.target(order))
        self.advance(120)
        self.advance(151)
        self.assertFalse(self.db.state.live() or self.db.state.plan or self.db.state.rounds)
        self.assertEqual(self.db.state.account.cash, Decimal(5000))
        self.finish(160)

    def test_late_fill_can_beat_cancellation_without_fabricating_success(self):
        order = self.maker()
        self.submit("cancel", **self.target(order))
        self.advance(120)
        self.advance(151, trade(125, "late", "0.012"))
        self.assertIn("全部成交", self.view()["error"])
        self.assertEqual(self.db.state.account.qty, Decimal("0.01"))
        self.assertTrue(self.db.state.plan.stop)
        self.assertEqual(self.db.state.orders[order.order_id].status, "FILLED")
        self.finish(160)

    def test_click_cannot_cancel_changed_order_or_a_fill_from_the_same_millisecond(self):
        order = self.maker()
        original = self.target(order)
        self.submit("cancel", **original)
        self.advance(121, trade(120, "partial", "0.006"))
        self.assertIn("变化", self.view()["error"])
        self.assertEqual(self.db.state.orders[order.order_id].status, "PARTIAL")
        self.assertTrue(any(r["kind"] == "MANUAL_REJECTED" for r in self.db.records()))
        for action, target in (
            ("cancel", original),
            ("cancel", dict(self.target(order), order_id="wrong")),
            ("close", dict(self.target(), plan_id="wrong")),
            ("cancel", dict(self.target(), order_id="~guard/1")),
        ):
            self.submit(action, **target)
            self.advance(130)
            self.assertIn("变化", self.view()["error"])
        self.assertEqual(self.db.state.account.qty, Decimal("0.004"))
        self.assertFalse(self.db.state.plan.exit_reason)
        self.finish(140)

    def with_tp(self):
        self.payload = payload("conservative")
        self.start()
        self.advance(1, mark(0), book(0))
        self.worker.answer(
            "OPEN",
            style_use="APPLIED",
            plan=dict(
                allow_adverse_add=False,
                max_added_qty="0",
                stop_mark_px="47500",
                risk_usd="12",
                take_profit=dict(limit_px="48400", rest_ttl_ms=60000),
            ),
        )
        self.advance(10)
        self.advance(111)
        self.assertEqual(len(self.worker.requests), 1)
        self.advance(211)
        self.assertIn("ENTRY_RESULT", self.actor.log["wake"]["reasons"])
        self.worker.answer("WAIT", held=True)
        self.advance(215)
        self.advance(216)
        self.assertEqual(self.actor.log["result"]["outcome"], "ACCEPTED")
        (tp,) = self.db.state.live()
        self.assertEqual(tp.origin, "TP")
        return tp

    def test_paused_close_cancels_other_orders_and_never_applies_the_prior_reply(self):
        tp = self.with_tp()
        self.submit("pause")
        self.advance(220)
        self.advance(221)
        self.assertEqual(self.view()["mode"], "PAUSED")
        self.worker.answer("CLOSE", held=True)
        self.advance(230)
        count = len(self.worker.requests)
        self.submit("close", **self.target())
        self.advance(230)
        self.advance(231)
        self.assertEqual(self.actor.log["result"]["reason"], "STALE_REQUEST")
        self.assertEqual(self.view()["pending"], "close")
        self.advance(331)
        self.assertIsNone(self.view()["pending"])
        self.assertIsNone(self.view()["error"])
        self.assertEqual(self.view()["mode"], "PAUSED")
        state = self.db.state
        self.assertEqual(state.orders[tp.order_id].reason, "MANUAL")
        self.assertFalse(state.account.qty or state.live() or state.plan)
        self.assertEqual(state.orders[state.fills[-1]["order_id"]].usage, "MANUAL")
        self.assertEqual(state.rounds[-1]["reason"], "MANUAL")
        self.assertEqual(len(self.worker.requests), count)
        self.finish(340)

    def test_target_can_be_cancelled_but_automatic_stop_is_not_an_order(self):
        tp = self.with_tp()
        self.submit("cancel", **self.target(tp))
        self.advance(220)
        self.advance(251)
        self.assertFalse(self.db.state.live())
        self.assertIsNone(self.db.state.plan.tp)
        self.assertTrue(self.db.state.plan.stop)
        self.assertIsNone(self.view()["error"])
        self.finish(260)

    def test_legacy_service_on_new_schema_cannot_accept_manual_requests(self):
        self.start(qty="0.01")
        self.advance(1, mark(0), book(0))
        self.assertTrue(self.view()["manual"])
        # Legacy INSERT OR REPLACE omitted this column.
        self.owner.db.execute("UPDATE control SET manual=NULL")
        self.assertNotIn("manual", self.view())
        with self.assertRaisesRegex(ValueError, "更新交易引擎"):
            control.submit(self.root, "close", self.view()["revision"], **self.target())
        self.finish(20)

    def test_partial_close_uses_fresh_liquidity_and_resumes_once_after_restart(self):
        self.start(qty="0.01")
        self.advance(1, mark(0), book(0))
        self.submit("close", **self.target())
        self.advance(21, gap(20, "book"))
        self.advance(150)
        self.assertEqual(self.view()["pending"], "close")
        self.assertEqual(self.db.state.account.qty, Decimal("0.01"))
        self.advance(301, gap(199, "book", False), mark(200), book(200, buy_qty="0.003"))
        self.assertEqual(self.db.state.account.qty, Decimal("0.007"))
        self.assertEqual(len(self.worker.requests), 1)
        self.finish(320)
        self.start(at=500)
        self.advance(511, mark(510), book(510))
        self.assertFalse(self.worker.requests)
        self.advance(611)
        self.assertEqual(self.view()["mode"], "RUNNING")
        self.assertIsNone(self.view()["pending"])
        self.assertIsNone(self.view()["error"])
        self.assertEqual(len(self.db.state.rounds), 1)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertIn("人工退出", self.worker.requests[0]["messages"][-1]["content"])
        self.finish(620)

    def test_crash_after_manual_exit_before_ack_does_not_repeat_command(self):
        self.start(qty="-0.01")
        self.advance(1, mark(0), book(0))
        self.submit("close", **self.target())
        self.advance(10)
        with patch.object(self.owner, "publish", side_effect=RuntimeError("crash")):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                self.advance(111)
        self.assertEqual(self.view()["pending"], "close")
        self.assertFalse(self.db.state.account.qty)
        self.actor.abort()
        self.lease.close()
        self.start(at=200)
        self.advance(201)
        self.assertIsNone(self.view()["pending"])
        self.assertIsNone(self.view()["error"])
        self.assertEqual(len(self.db.state.fills), 1)
        self.assertEqual(sum(r.get("action") == "MANUAL_CLOSE" for r in self.db.records()), 1)
        self.finish(210)

    def test_manual_payload_validation_and_modes(self):
        target = dict(plan_id="seed", account_version=0)
        msg = dict(kind="Control", event_id="click", seq=1, recv_ms=T)
        for action, values in (
            ("close", {}),
            ("close", dict(target, order_id="bad")),
            ("cancel", target),
            ("cancel", dict(target, order_id="")),
            ("close", dict(target, account_version=True)),
            ("close", dict(target, account_version=-1)),
            ("close", dict(target, plan_id=None)),
        ):
            with self.assertRaises(ValueError):
                Event.parse(dict(msg, payload=dict(values, action="MANUAL_" + action.upper())))
            with self.assertRaisesRegex(ValueError, "参数"):
                control.submit(self.root, action, 1, **values)
        for mode in ("STOPPED", "STOPPING"):
            with control.owner(self.root, mode=mode, strategy="conservative", model="本地模拟"):
                with self.assertRaisesRegex(ValueError, "当前状态"):
                    control.submit(self.root, "close", self.view()["revision"], **target)
