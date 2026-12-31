"""Single close authorization through the gateway, live paper loop and audit log."""

from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.models import gateway
from fly.runtime.session import LiveSession
from fly.runtime.worker import Completion
from fly.store import Store
from fly.strategies import payload
from tests.market.test_paper import T, book, mark, stream, trade
from tests.test_decision_order_plan import PLAN
from tests.test_decision_protocol import raw
from tests.test_model_adapters import COUNTS
from tests.test_runtime_session import Controlled


class FullExitTests(TestCase):
    def start(self, *, short=False, slip="30"):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(Store(root / "ledger.sqlite", compact=True))
        self.model = Controlled(self.db)
        self.actor = LiveSession(self.db, self.model, start_ms=T,
                                 payload=dict(payload("conservative"), exit_slippage_bps=slip))
        self.quote(0, 48000)
        self.opening = self.model.requests[-1]
        if short:
            self.model.answer("OPEN", plan=dict(PLAN, stop_mark_px="48500"),
                              limit_px="47995", direction="SHORT")
        else:
            self.model.answer("OPEN", plan=PLAN)
        self.at(10)
        self.at(111)
        self.assertEqual(self.db.state.account.qty, D("-0.01" if short else "0.01"))
        self.assertEqual(len(self.model.requests), 2)

    def at(self, ms):
        self.actor.pulse(T + ms)

    def quote(self, ms, price):
        for row in stream(mark(ms, str(price)), book(ms, str(price - 1), str(price + 1))):
            self.actor.add(row)
        self.at(ms + 1)

    def interpret(self, *, item=None, **kw):
        item = item or self.model.requests[-1]
        data = dict(id=item["id"], action="CLOSE", execution="MARKET", why="结构失效",
                    next_min=5, plan_state="invalid") | kw
        obj = raw({k: v for k, v in data.items() if v is not None})
        status, _ = gateway._interpret(item, obj, COUNTS, 10, ())
        return status, obj

    def submit(self, ms, **kw):
        status, obj = self.interpret(**kw)
        self.assertEqual(status, "CANDIDATE")
        self.model.ready = Completion("d-" + self.model.requests[-1]["snapshot_hash"], status, obj)
        self.at(ms)
        self.at(ms + 1)
        return self.actor.log["result"]

    def finish(self, ms):
        self.actor.close(T + ms)
        self.assertTrue(self.db.verify())

    def test_immediate_exit_reprices_at_admission_in_both_directions(self):
        for short in (False, True):
            with self.subTest(short=short):
                self.start(short=short)
                self.assertIn("execution=MARKET", self.model.requests[-1]["messages"][-1]["content"])
                for i in range(1, 16):
                    self.quote(1000 * i, 48000 + (5 if short else -5) * i)
                result = self.submit(15010)
                self.assertEqual(result["outcome"], "APPROVED")
                order, = self.db.state.live()
                self.assertEqual(order.limit_px, D("48220" if short else "47781"))
                self.assertTrue(order.reduce_only)
                self.at(15111)
                self.assertEqual(self.db.state.account.qty, 0)
                self.assertEqual(self.db.state.fills[-1]["px"], D("48076" if short else "47924"))
                self.finish(15120)

    def test_no_chasing_a_jump_after_approval_or_crossing_explicit_limit(self):
        for fields in ({}, dict(execution="IOC", qty="0.01", limit_px="48010")):
            with self.subTest(fields=fields):
                self.start()
                self.assertEqual(self.submit(120, **fields)["outcome"], "APPROVED")
                self.quote(160, 47800 if not fields else 48000)
                self.at(221)
                self.assertEqual(self.db.state.account.qty, D("0.01"))
                self.assertEqual(self.db.state.plan.stop, D("47500"))
                self.finish(240)

    def test_trade_consumed_quote_waits_for_one_fresh_book_without_a_new_model_call(self):
        self.start()
        for row in stream(trade(140, "consumed", "0.1")):
            self.actor.add(row)
        item = self.model.requests[-1]
        _, obj = self.interpret()
        self.model.ready = Completion("d-" + item["snapshot_hash"], "CANDIDATE", obj)
        self.at(150)
        self.at(151)
        self.assertIsNotNone(self.actor.pending)
        self.quote(315, 47900)
        self.at(416)
        self.assertEqual(self.db.state.account.qty, 0)
        self.assertEqual(self.db.state.fills[-1]["px"], D("47899"))
        self.assertEqual(len(self.model.requests), 2)
        self.finish(450)

    def test_inflight_quantity_must_equal_original_or_exact_remaining_position(self):
        for qty, accepted in (("0.006", True), ("0.00999", False), ("0.00599", False)):
            with self.subTest(qty=qty):
                root = Path(self.enterContext(TemporaryDirectory()))
                self.db = self.enterContext(Store(root / "ledger.sqlite", compact=True))
                self.model = Controlled(self.db)
                self.actor = LiveSession(self.db, self.model, start_ms=T, payload=payload("aggressive"))
                self.quote(0, 48000)
                self.model.answer("OPEN", plan=dict(PLAN, take_profit=dict(limit_px="48400")))
                self.at(10)
                self.at(211)
                depth = book(260)
                depth[2]["asks"].append(["48400", "1"])
                fill = 350, "trade", dict(tid="sell", px="48501", side="BUY", qty="0.004")
                for row in stream(depth, fill, book(350)):
                    self.actor.add(row)
                self.at(351)
                self.assertEqual(self.db.state.account.qty, D("0.006"))
                result = self.submit(400, execution="IOC", qty=qty, limit_px="47990")
                self.assertEqual(result["outcome"], "APPROVED" if accepted else "REJECTED")
                self.at(501)
                self.assertEqual(self.db.state.account.qty, 0 if accepted else D("0.006"))
                self.finish(550)

    def test_explicit_authorization_only(self):
        self.start()
        for extra in (dict(action="REDUCE"), dict(action="ADD"), dict(execution="IOC"),
                      dict(limit_px="47980"), dict(qty="0.01"), dict(rest_ttl_ms=1),
                      dict(direction="SHORT"), dict(legs=[]), dict(replaces_order_id="o1"),
                      dict(on_expiry={}), dict(id="bad"), dict(why="sk-" + "a"*230),
                      dict(review="sk-" + "a"*230), dict(ttl_ms=5), dict(watch=[{}])):
            with self.subTest(extra=extra):
                self.assertNotEqual(self.interpret(**extra)[0], "CANDIDATE")
        self.assertNotEqual(self.interpret(item=self.opening)[0], "CANDIDATE")
        self.assertNotEqual(self.interpret(item=dict(self.model.requests[-1], market_close=None))[0],
                            "CANDIDATE")
        self.finish(120)

    def test_auxiliary_fields_cannot_block_valid_single_exit(self):
        for extra in (dict(next_min=30), dict(review="仍有风险"), dict(why="测"*241),
                      dict(plan_state=None), dict(next_min=None, plan_state=None)):
            with self.subTest(extra=extra):
                self.start()
                result = self.submit(130, execution="IOC", qty="0.01", limit_px="47990", **extra)
                self.assertEqual(result["outcome"], "APPROVED")
                self.assertTrue(result["notes"]["exit_defaults"])
                self.assertLessEqual(len(result["notes"]["why"]), 240)
                self.at(231)
                self.assertFalse(self.db.state.account.qty)
                self.finish(260)

    def test_price_or_size_conflict_only_reasks_once_with_fresh_input(self):
        for qty, limit, reason in (("0.00999", "47990", "CLOSE_SIZE"),
                                   ("0.01", "47990.55", "PRICE_PRECISION")):
            with self.subTest(reason=reason):
                self.start()
                fields = dict(execution="IOC", qty=qty, limit_px=limit)
                first = self.model.requests[-1]["id"]
                result = self.submit(120, **fields)
                self.assertEqual(result["reason"], reason)
                self.assertEqual(self.actor.alarm, (T + 1120, "RETRY"))
                self.quote(1000, 47995)
                self.at(1121)
                self.assertNotEqual(self.model.requests[-1]["id"], first)
                self.assertIn("CLOSE.", self.model.requests[-1]["messages"][-1]["content"])
                self.submit(1140, **fields)
                self.assertEqual(self.actor.alarm, (T + 301140, "RECOVERY"))
                self.assertEqual(self.db.state.account.qty, D("0.01"))
                self.finish(1200)

    def test_stop_on_exact_retry_cut_preempts_the_correction(self):
        self.start()
        self.submit(120, execution="IOC", qty="0.00999", limit_px="47990")
        self.assertEqual(self.actor.alarm, (T + 1120, "RETRY"))
        self.quote(1120, 47490)
        self.at(1221)
        self.assertEqual(self.db.state.rounds[-1]["reason"], "STOP")
        self.assertEqual(len(self.model.requests), 3)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["STOP_RESULT"])
        self.assertIsNone(self.actor.alarm)
        self.finish(1250)

    def test_bounded_completion_and_exit_costs_in_prompt_use_current_config(self):
        self.start(slip="17")
        prompt = self.opening["messages"][-1]["content"]
        for text in ("0.17%", "原限价", "taker", "90%", "30秒"):
            self.assertIn(text, prompt)
        self.assertIn("0.17%", self.model.requests[-1]["messages"][-1]["content"])
        self.finish(120)
