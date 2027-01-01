"""A model must explicitly authorize one conditional OPEN on a fresh decision frame."""

from dataclasses import replace
from decimal import Decimal

from fly.decision.context import Frozen
from fly.decision.field_issue import describe
from fly.decision.prompt import render
from fly.decision.protocol import Gate, permissions
from fly.decision.wire import decode
from fly.market.model import canonical
from fly.models.gateway import _interpret, _validate
from fly.orders import Order
from tests.market.test_paper import T, book, mark, trade
from tests.test_decision_order_plan import PLAN, V9_PLAN
from tests.test_decision_protocol import raw, reply
from tests.test_decision_wire import BASE, CANCEL, HELD, LEG, WAIT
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
        self.data = reply(0, "OPEN", id=self.item["id"], plan=PLAN, leverage=3, trigger=PATH)["reply"]
        self.addCleanup(self.actor.close, T + 2)

    def bind(self, *, market=None, frame=None, **changes):
        gate = Gate()
        state = self.actor.state
        return gate.receive(gate.issue(frame or self.frame), raw(dict(self.data, **changes)),
                            state=state, market=market or self.actor.market.snapshot(state.now))

    def test_lifetime_targets_are_versioned_and_never_extend_a_timed_mandate(self):
        self.start()
        self.assertEqual(self.item["position_targets"], 1)
        text = self.item["messages"][-1]["content"]
        self.assertIn("plan.take_profit{limit_px}", text)
        self.assertNotIn("take_profit{limit_px,rest_ttl_ms}", text)
        old = dict(self.item)
        old.pop("position_targets")
        for key, value in (("take_profit", dict(limit_px="48500")),
                           ("take_profits", [dict(qty="0.01", limit_px="48500")]),
                           ("take_profits", dict(lo="48500", hi="48600", count=2, qty="0.01"))):
            with self.subTest(target=value):
                plan = dict(PLAN, **{key: value})
                self.assertEqual(self.bind(plan=plan, basis_tf="12h", horizon_min=180).notes["basis_tf"], "12h")
                target = value[0] if isinstance(value, list) else value
                target["rest_ttl_ms"] = 1800000
                with self.assertRaisesRegex(ValueError, "INVALID_FIELDS"):
                    self.bind(plan=plan)
                order = raw(dict(self.data, plan=plan))
                self.assertEqual(_interpret(old, order, COUNTS, 100, ()), ("CANDIDATE", "OPEN"))

    def test_zone_needs_two_ordered_prices_and_cannot_mix_in_a_path_or_a_watch(self):
        self.start()
        zone = dict(zone=["47990", "48001"], ttl_ms=60000)
        self.assertEqual(self.bind(trigger=zone).command["trigger"], zone)
        for extra in [dict(zone=bounds) for bounds in (
            ["48000"], ["48000", "48000"], ["48001", "48000"], [48000, 48001],
            ["0", "48000"], "48000", None,
        )] + [PATH, {"then": ["48000"]}, {"min_flow_pct": 0}]:
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.bind(trigger=zone | extra)
        with self.assertRaises(ValueError):
            self.bind(trigger=zone, watch=[])
        immediate = dict(self.data, watch=[dict(metric="price", value="48001", operator=">=")])
        del immediate["trigger"]
        with self.assertRaises(ValueError):
            decode(raw(immediate), self.item)
        old = dict(self.item, idle_wait={k: v for k, v in self.item["idle_wait"].items() if k != "timer_only"})
        with self.assertRaises(ValueError):
            decode(raw(dict(self.data, trigger=zone)), old)

    def test_registered_open_keeps_plan_and_independent_window(self):
        self.start()
        _validate(self.item)
        self.assertEqual(self.item["max_leverage"], self.actor.state.config.contract_leverage)
        self.assertEqual(self.item["program_budget"], 1)
        self.assertEqual(self.item["entry_trigger"], 1)
        body = self.item["messages"][-1]["content"]
        self.assertIn("OPEN单笔IOC", body)
        self.assertIn("trigger.ttl_ms", body)
        self.assertIn("不再询问", body)
        self.assertNotIn("CONDITIONAL", self.item["actions"])
        plan = dict(PLAN, take_profit=dict(limit_px="48500"))
        for path in (dict(operator=">=", value="48002", ttl_ms=60000), PATH,
                     dict(PATH, then=["48000", "47950"], ttl_ms=3600000)):
            with self.subTest(path=path):
                choice = raw(dict(self.data, trigger=path, plan=plan))
                self.assertEqual(_interpret(self.item, choice, COUNTS, 100, ()), ("CANDIDATE", "OPEN"))
                decision = self.bind(trigger=path, plan=plan)
                self.assertEqual(decision.command["leverage"], 3)
                self.assertEqual(decision.command["trigger"], path)
                self.assertEqual(decision.command["valid_until_ms"], T + 5000)
                self.assertEqual(decision.command["plan"], plan)
                self.assertEqual(decision.watch, [])
                self.assertEqual(decision.next_min, 15)
                self.assertEqual(decision.notes["requested_minutes"], 5)

    def test_conditional_budget_is_implicit_only_on_new_frames(self):
        self.start()
        for risk in ("1", "25", "250", None):
            with self.subTest(risk=risk):
                plan = dict(PLAN, risk_usd=risk)
                issues = []
                self.assertEqual(_interpret(self.item, raw(dict(self.data, plan=plan)),
                                            COUNTS, 100, (), issues=issues), ("REPLY_FIELDS", None))
                self.assertEqual(issues, ["OPEN:extra:plan.risk_usd"])
                with self.assertRaisesRegex(ValueError, "INVALID_FIELDS"):
                    self.bind(plan=plan)
        facts = self.frame.facts
        del facts["protocol"]["program_budget"]
        del facts["protocol"]["max_leverage"]
        del self.data["leverage"]
        facts["protocol"]["position_policy"] = 4
        old = Frozen(canonical(facts))
        self.assertNotIn("program_budget", render(old))
        self.assertIn("risk_usd", render(old)["messages"][-1]["content"])
        with self.assertRaisesRegex(ValueError, "MISSING_RISK"):
            self.bind(frame=old, id=old.fingerprint[:12])
        legacy = dict(V9_PLAN, risk_usd="12")
        result = self.bind(frame=old, id=old.fingerprint[:12], plan=legacy)
        self.assertEqual(result.command["plan"]["risk_usd"], "12")

    def test_leverage_is_selected_at_open_within_the_frozen_contract_limit(self):
        self.start()
        facts = self.frame.facts
        self.assertEqual(facts["protocol"]["max_leverage"], self.item["max_leverage"])
        self.assertIs(type(self.item["max_leverage"]), int)
        text = self.item["messages"][-1]["content"]
        self.assertIn("顶层必填leverage", text)
        self.assertIn("勿默认取上限", text)
        self.assertIn("OPEN另填direction,leverage,", text)
        for conditional in (True, False):
            if not conditional:
                del self.data["trigger"]
            for lev in (1, 3, self.item["max_leverage"]):
                with self.subTest(conditional=conditional, leverage=lev):
                    command = self.bind(leverage=lev).command
                    self.assertEqual(command["leverage"], lev)
                    self.assertEqual(command["qty"], self.data["qty"])
                    self.assertEqual(command["plan"], PLAN)

    def test_leverage_diagnostics_never_repair_an_ambiguous_open(self):
        self.start()
        del self.data["leverage"]
        for changes, issue in (
            ({}, "missing:leverage"), ({"leverage": None}, "integer:leverage"),
            ({"leverage": True}, "integer:leverage"), ({"leverage": "3"}, "integer:leverage"),
            ({"leverage": 3.0}, "integer:leverage"), ({"leverage": 2.5}, "integer:leverage"),
            ({"leverage": 0}, "range:leverage"),
            ({"leverage": self.item["max_leverage"] + 1}, "range:leverage"),
            ({"leverage": 3, "plan": dict(PLAN, leverage=3)}, "extra:plan.leverage"),
        ):
            with self.subTest(changes=changes):
                issues = []
                result = _interpret(self.item, raw(dict(self.data, **changes)), COUNTS, 100, (), issues=issues)
                self.assertEqual(result, ("REPLY_FIELDS", None))
                self.assertEqual(issues, ["OPEN:" + issue])
                self.assertIn("leverage", describe(issues[0]))
                with self.assertRaises(ValueError):
                    self.bind(**changes)
        self.assertFalse(self.actor.state.orders)

    def test_decimal_diagnostic_cannot_hide_duplicates_or_sensitive_content(self):
        self.start()
        sample = raw(dict(self.data, leverage=3.5))
        sample["message"]["content"] = sample["message"]["content"][:-1] + ', "leverage": 3}'
        for choice, expected in (
            (sample, "REPLY_JSON"),
            (raw(dict(self.data, leverage=3.5, why="sensitive-data")), "INVALID_REPLY"),
            (raw(dict(self.data, qty=0.01)), "REPLY_SIZE_PRICE"),
        ):
            with self.subTest(expected=expected):
                issues = []
                self.assertEqual(_interpret(self.item, choice, COUNTS, 100, ("sensitive-data",), issues=issues),
                                 (expected, None))
                self.assertEqual(issues, [])

    def test_changed_contract_limit_is_read_from_the_market_tier(self):
        self.start()
        state = self.actor.state
        tiers = [dict(lowerBound="0", maxLeverage="17")]
        owner = replace(state, config=replace(state.config, tiers=tiers))
        protocol = permissions(owner, {}, [], ["OPEN", "WAIT"], executable=True, timeout_ms=30000)
        self.assertEqual(protocol["max_leverage"], 17)
        facts = self.frame.facts
        facts["protocol"] = protocol
        item = render(Frozen(canonical(facts)))
        self.assertEqual(item["max_leverage"], 17)
        self.assertIn("整数1～17", item["messages"][-1]["content"])
        sample = dict(self.data, id=item["id"], leverage=17)
        self.assertEqual(decode(raw(sample), item)["leverage"], 17)
        with self.assertRaisesRegex(ValueError, "INVALID_FIELDS"):
            decode(raw(dict(sample, leverage=18)), item)

    def test_pre_v6_immediate_and_conditional_opens_have_no_leverage_field(self):
        self.start()
        facts = self.frame.facts
        del facts["protocol"]["max_leverage"]
        facts["protocol"]["position_policy"] = 5
        old = Frozen(canonical(facts))
        archived = render(old)
        self.assertNotIn("max_leverage", archived)
        self.assertNotIn("leverage", archived["messages"][-1]["content"])
        del self.data["leverage"]
        self.data["plan"] = V9_PLAN
        for conditional in (True, False):
            if not conditional:
                del self.data["trigger"]
            decision = self.bind(frame=old, id=archived["id"])
            self.assertNotIn("leverage", decision.command)
            with self.assertRaisesRegex(ValueError, "INVALID_FIELDS"):
                self.bind(frame=old, id=archived["id"], leverage=1)

    def test_no_other_action_can_reassign_leverage(self):
        frame = dict(HELD, strategy=self.strategy, execution_plan=1,
                     actions=[*HELD["actions"], "MANAGE", "PROTECT"])
        for obj in (WAIT, CANCEL, dict(BASE, action="PROTECT", ttl_ms=30000, stop_mark_px="47500"),
                    dict(BASE, action="MANAGE", ttl_ms=30000, cancel=["o1"]),
                    *(dict(BASE, action=a, ttl_ms=30000, **LEG) for a in ("ADD", "REDUCE", "CLOSE"))):
            with self.subTest(action=obj["action"]):
                data = dict(obj, plan_state="valid")
                self.assertEqual(decode(raw(data), frame)["action"], obj["action"])
                issues = []
                result = _interpret(frame, raw(dict(data, leverage=3)), COUNTS, 100, (), issues=issues)
                self.assertEqual(result, ("REPLY_FIELDS", None))
                self.assertEqual(issues, [obj["action"] + ":extra:leverage"])

    def test_replacement_keeps_the_original_round_leverage(self):
        self.start()
        del self.data["trigger"]
        facts = self.frame.facts
        old = Order(
            order_id="old", plan_id="entry", intent_id="intent", command_id="c", decision_id="d",
            side=1, qty=Decimal("0.01"), limit_px=Decimal("47990"), action="OPEN", execution="GTC",
            valid_until_ms=T, created_ms=T - 1000, status="CANCELED", reason="USER", canceled=Decimal("0.01"),
            entry_stop=Decimal(PLAN["stop_mark_px"]), entry_risk=Decimal("20"), leverage=3,
        )

        def offer(order):
            state = replace(self.actor.state, orders={"old": order})
            records = [dict(kind="ORDER_END", order_id="old", reason="USER")]
            return permissions(state, {"old": "o1"}, records, ["OPEN", "WAIT"],
                               executable=True, timeout_ms=30000)

        cfg = self.actor.state.config
        self.assertFalse(offer(replace(old, leverage=cfg.contract_leverage + 1))["replacements"])
        legacy = offer(replace(old, leverage=None))
        self.assertEqual(legacy["replacements"]["o1"]["leverage"], cfg.leverage)
        facts["protocol"] = offer(old)
        frame = Frozen(canonical(facts))
        item = render(frame)
        self.assertIn("leverage须沿用3", item["messages"][-1]["content"])
        args = dict(frame=frame, id=item["id"], replaces_order_id="o1")
        with self.assertRaisesRegex(ValueError, "LEVERAGE_MISMATCH"):
            self.bind(**args, leverage=4)
        command = self.bind(**args, leverage=3).command
        self.assertEqual(command["leverage"], 3)
        self.assertEqual(command["plan_id"], "entry")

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
        del facts["protocol"]["max_leverage"]
        del self.data["leverage"]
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
