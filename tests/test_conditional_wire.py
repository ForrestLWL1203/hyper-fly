"""A model must explicitly authorize one conditional OPEN on a fresh decision frame."""

from dataclasses import replace

from fly.decision.context import Frozen
from fly.decision.prompt import render
from fly.decision.protocol import Gate, permissions
from fly.decision.wire import decode
from fly.market.model import canonical
from fly.models.gateway import _interpret, _validate
from tests.market.test_paper import T, book, mark, trade
from tests.test_decision_order_plan import PLAN
from tests.test_decision_protocol import raw, reply
from tests.test_entry_attention import _EntrySession
from tests.test_model_adapters import COUNTS


PATH = dict(operator="<=", value="47900", then=["48000"], ttl_ms=900000)


class ConditionalWireTests(_EntrySession):
    strategy = "conservative"

    def start(self, *, fresh=True):
        self.feed(mark(0), book(0))
        if fresh:
            self.feed(trade(0, "start", "0.01", "48000"))
        self.actor.pulse(T + 1)
        self.frame = self.actor.pending.ticket.frame
        self.item, = self.worker.requests
        self.data = reply(0, "OPEN", id=self.item["id"], plan=PLAN, trigger=PATH)["reply"]
        self.addCleanup(self.actor.close, T + 2)

    def bind(self, *, market=None, frame=None, **changes):
        gate = Gate()
        state = self.actor.state
        return gate.receive(gate.issue(frame or self.frame), raw(dict(self.data, **changes)),
                            state=state, market=market or self.actor.market.snapshot(state.now))

    def test_registered_open_keeps_plan_and_independent_window(self):
        self.start()
        _validate(self.item)
        self.assertEqual(self.item["entry_trigger"], 1)
        body = self.item["messages"][-1]["content"]
        self.assertIn("OPEN单笔IOC", body)
        self.assertIn("trigger.ttl_ms", body)
        self.assertIn("不再询问", body)
        self.assertNotIn("CONDITIONAL", self.item["actions"])
        plan = dict(PLAN, take_profit=dict(limit_px="48500", rest_ttl_ms=90000))
        for path in (dict(operator=">=", value="48002", ttl_ms=60000), PATH,
                     dict(PATH, then=["48000", "47950"], ttl_ms=3600000)):
            with self.subTest(path=path):
                choice = raw(dict(self.data, trigger=path, plan=plan))
                self.assertEqual(_interpret(self.item, choice, COUNTS, 100, ()), ("CANDIDATE", "OPEN"))
                decision = self.bind(trigger=path, plan=plan)
                self.assertEqual(decision.command["trigger"], path)
                self.assertEqual(decision.command["valid_until_ms"], T + 5000)
                self.assertEqual(decision.command["plan"], plan)
                self.assertEqual(decision.watch, [])
                self.assertEqual(decision.next_min, 5)

    def test_reject_wrong_shape_or_mixed_orders_instead_of_sending_immediate_ioc(self):
        self.start()
        for trigger in (None, [], {}, dict(PATH, ttl_ms=True), dict(PATH, ttl_ms=59999),
                        dict(PATH, ttl_ms=3600001), dict(PATH, operator="<"), dict(PATH, value=47900),
                        dict(PATH, value="0"), dict(PATH, metric="price"), dict(PATH, then=[]),
                        dict(PATH, then=["47890"]), dict(PATH, then=["48000", "48001"]),
                        dict(PATH, then=["48000", "47900", "48000"])):
            with self.subTest(trigger=trigger):
                choice = raw(dict(self.data, trigger=trigger))
                self.assertEqual(_interpret(self.item, choice, COUNTS, 100, ()), ("REPLY_ORDER", None))
                with self.assertRaisesRegex(ValueError, "^INVALID_ENTRY_TRIGGER$"):
                    self.bind(trigger=trigger)
        for change in (dict(watch=[]), dict(replaces_order_id="o1"), dict(on_expiry={}),
                       dict(rest_ttl_ms=1000), dict(execution="GTC", rest_ttl_ms=50000),
                       dict(legs=[dict(qty="0.01", limit_px="48005", execution="IOC")]),
                       dict(plan=dict(PLAN, trigger=PATH)), dict(action="CONDITIONAL"),
                       dict(action="WAIT", review="确认后复核"), dict(next_min=30)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.bind(**change)
        self.assertFalse(self.actor.state.orders)

    def test_no_capability_on_unavailable_trade_stream(self):
        self.start(fresh=False)
        self.assertNotIn("entry_trigger", self.item)
        self.assertNotIn("trigger.ttl_ms", self.item["messages"][-1]["content"])
        with self.assertRaisesRegex(ValueError, "NOT_ALLOWED"):
            self.bind()
        immediate = self.data.copy()
        del immediate["trigger"]
        self.assertEqual(decode(raw(immediate), self.item), immediate)

    def test_registration_requires_permission_and_a_recent_print(self):
        self.start()
        state = self.actor.state
        stale = state.now - state.config.stale_ms - 1
        for owner, executable, actions in (
            (replace(state, gaps={"Trade"}), True, ["OPEN", "WAIT"]),
            (replace(state, trade_ms=stale), True, ["OPEN", "WAIT"]),
            (state, False, ["OPEN", "WAIT"]),
            (state, True, ["WAIT"]),
        ):
            p = permissions(owner, {}, [], actions, executable=executable, timeout_ms=30000)
            self.assertNotIn("entry_trigger", p)

    def test_archived_frame_and_wrong_permission_reject_trigger(self):
        self.start()
        facts = self.frame.facts
        del facts["protocol"]["entry_trigger"]
        facts["protocol"]["position_policy"] = 3
        old = Frozen(canonical(facts))
        self.assertNotIn("entry_trigger", render(old))
        with self.assertRaisesRegex(ValueError, "NOT_ALLOWED"):
            self.bind(frame=old, id=old.fingerprint[:12])
        for change in (dict(held=True), dict(strategy=None), dict(single_entry=False),
                       dict(execution_plan=None), dict(entry_trigger=None)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                decode(raw(self.data), dict(self.item, **change))

    def test_gate_uses_current_hl_trade_not_mid_or_mark(self):
        self.start()
        state = self.actor.state
        for price in ("47900", "47899"):
            market = self.actor.market.snapshot(state.now)
            market["venues"]["hl"]["flow"]["last_px"] = price
            with self.subTest(price=price), self.assertRaisesRegex(ValueError, "TRIGGER_ALREADY_MET"):
                self.bind(market=market)
        for update in (dict(status="stale"), dict(status="gap"), dict(exchange_ms=T - 1),
                       dict(age_ms=10000)):
            market = self.actor.market.snapshot(state.now)
            market["venues"]["hl"]["health"]["trade"].update(update)
            with self.subTest(update=update), self.assertRaisesRegex(ValueError, "STALE_EXECUTION"):
                self.bind(market=market)
        market = self.actor.market.snapshot(state.now)
        market["venues"]["hl"]["flow"] = None
        with self.assertRaisesRegex(ValueError, "STALE_EXECUTION"):
            self.bind(market=market)
        gate = Gate()
        with self.assertRaisesRegex(ValueError, "STALE_EXECUTION"):
            gate.receive(gate.issue(self.frame), raw(self.data), state=replace(state, gaps={"Trade"}),
                         market=self.actor.market.snapshot(state.now))
