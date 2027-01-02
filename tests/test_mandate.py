"""End-to-end proposal.1 authority and deterministic paper executions."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.conditional import in_transit_until
from fly.decision.context import Texts
from fly.decision.planning import Inputs
from fly.market.core import Market
from fly.market.model import canonical, digest
from fly.model import Event
from fly.store import Store
from fly.strategies import payload as profile
from tests.market.test_paper import T, mark, book, trade, stream
from tests.test_live_store import stage
from tests.test_planning import breakout, pullback


def push(store, kind="Clock", payload=None, *, delta=1):
    state = store.state
    seq = state.seq + 1
    event = Event(f"e{seq}", seq, state.now + delta, kind, payload or {})
    return store.apply_group([event], stage=stage if store.compact else None)


def prepared(test, *, compact=False, depth="1", mid=49499, **config):
    root = Path(test.enterContext(TemporaryDirectory()))
    test.db_path = root / "paper.sqlite"
    store = test.enterContext(Store(test.db_path, compact=compact))
    initial = list(stream(mark(0, str(mid)), book(0, str(mid - 1), str(mid + 1), sell_qty=depth),
                          trade(0, "seed", "0.2", str(mid))))
    market = Market()
    for event in initial:
        market.step(event)
    store.apply_group([Event("init", 0, T, "Init", profile("aggressive") | config),
                       Event("mark", 1, T, "Mark", initial[0]["payload"]),
                       Event("book", 2, T, "Book", initial[1]["payload"]),
                       Event("trade", 3, T, "Trade", dict(coin="BTC", block_time=T, tid="seed",
                                                          aggressor="SELL", qty="0.2", px=str(mid)))],
                      stage=stage if compact else None)
    snapshot = market.snapshot(as_of=T)
    windows = snapshot["venues"]["hl"]["candles"]["windows"]
    for tf, minutes, low, high in (("5m", 5, "49300", "49490"), ("15m", 15, "49200", "49600"),
                                  ("1h", 60, "48300", "50300"), ("4h", 240, "47500", "51200")):
        span = minutes * 60_000
        windows[tf]["closed"] = dict(open_ms=(T // span - 1) * span, coverage="complete",
                                     open="49410", high=high, low=low, close="49450", volume="1")
    return Inputs(store, snapshot, Texts.read(trader="aggressive"), "paper-stub", "v1")


def admitted(test, *, compact=False, plan=None, depth="1", mid=49499):
    inputs = prepared(test, compact=compact, depth=depth, mid=mid)
    session = inputs.start()
    answer = session.submit(canonical(dict(plan or pullback(), id=session.id)), inputs)
    test.assertEqual(answer["status"], "PROPOSED", answer)
    from fly.decision.authorization import authorize
    return inputs.store, authorize(session, inputs, at_ms=T + 1)


class MandateTests(TestCase):
    def test_old_sealed_zone_still_waits_for_a_new_print(self):
        plan = breakout(trigger=dict(zone=["49400", "49500"], ttl_ms=60000))
        store, command = admitted(self, plan=plan)
        proof = command["plan"]["mandate"]
        del proof["conditions"]["entry"]["at_admission"]
        del proof["seal"]
        proof["seal"] = digest(proof)
        push(store, "Command", command)
        push(store, delta=150)
        self.assertTrue(store.state.live()[0].awaiting_trigger)
        self.assertTrue(store.verify())

    def test_already_in_zone_matches_once_and_preserves_partial_protection(self):
        plan = breakout(trigger=dict(zone=["49400", "49500"], ttl_ms=60000))
        store, command = admitted(self, plan=plan, depth="0.02")
        records = push(store, "Command", command)
        self.assertEqual([r["kind"] for r in records].count("ENTRY_TRIGGERED"), 1)
        push(store, delta=100)
        self.assertEqual(store.state.account.qty, D("0.02"))
        self.assertEqual(store.state.plan.stop, D("49300"))
        self.assertEqual(len(store.state.fills), 1)
        self.assertTrue(store.verify())

    def test_registration_counts_only_the_first_hit_and_requires_fresh_return(self):
        path = dict(operator=">=", value="49495", then=["49480"], ttl_ms=60000)
        store, command = admitted(self, plan=breakout(trigger=path))
        push(store, "Command", command)
        self.assertEqual(store.state.live()[0].trigger_step, 1)
        push(store, delta=105)
        self.assertFalse(store.state.fills)
        tick_trade(store, "49480")
        push(store, "Book", book(1, "49479", "49481")[2])
        push(store, delta=100)
        self.assertEqual(store.state.account.qty, D("0.04"))
        self.assertTrue(store.verify())

    def test_registration_cannot_guess_aggressor_flow(self):
        path = dict(operator=">=", value="49495", min_flow_pct=60, ttl_ms=60000)
        store, command = admitted(self, plan=breakout(trigger=path))
        push(store, "Command", command)
        self.assertTrue(store.state.live()[0].awaiting_trigger)
        tick_trade(store, "49499", flow=["59", "41"])
        self.assertTrue(store.state.live()[0].awaiting_trigger)
        tick_trade(store, "49499", flow=["60", "40"])
        self.assertFalse(store.state.live()[0].awaiting_trigger)
        self.assertTrue(store.verify())

    def test_immediate_hit_never_chases_a_price_outside_its_locked_cap(self):
        path = dict(operator=">=", value="49498", ttl_ms=60000)
        store, command = admitted(self, plan=breakout(trigger=path, limit_px="AUTO"))
        self.assertEqual(command["limit_px"], "49507")
        push(store, "Command", command)
        push(store, "Book", book(1, "49507", "49508")[2])
        push(store, delta=100)
        self.assertFalse(store.state.fills)
        self.assertFalse(store.state.live())
        self.assertTrue(store.verify())

    def test_partial_primary_remains_protected_but_cannot_post_the_group(self):
        store, command = admitted(self, depth="0.02")
        push(store, "Command", command)
        records = push(store, delta=100)
        s = store.state
        self.assertEqual(s.account.qty, D("0.02"), records)
        self.assertEqual(s.plan.stop, D("48300"))
        self.assertFalse(any(o.action == "ADD" for o in s.live()))
        self.assertTrue(s.plan.mandate["revoked"])
        self.assertEqual(sum(o.remaining for o in s.live() if o.reduce_only), D("0.02"))

    def test_condition_does_not_need_a_second_decision(self):
        store, command = admitted(self, plan=breakout())
        push(store, "Command", command)
        self.assertTrue(store.state.live()[0].awaiting_trigger)
        for i, px in enumerate(("49420", "49490", "49491")):
            at = store.state.now + 1
            row = dict(coin="BTC", block_time=at, tid=f"path{i}", aggressor="BUY", qty="0.1", px=px)
            if i == 2:
                row.update(flow5=["6", "4"])
            push(store, "Trade", row)
            self.assertEqual(store.state.live()[0].triggered_ms, at if i == 2 else None)
        push(store, "Book", book(1, "49498", "49500")[2])
        push(store, delta=100)
        self.assertEqual(store.state.account.qty, D("0.04"))
        self.assertEqual(len(store.state.fills), 1)
        self.assertTrue(store.verify())


def tick_trade(store, px, *, flow=None, delta=1, side="BUY", qty="0.1"):
    state = store.state
    row = dict(tid=f"tick{state.seq}", coin="BTC", block_time=state.now + delta,
               aggressor=side, px=px, qty=qty)
    if flow is not None:
        row.update(flow5=flow)
    return push(store, "Trade", row, delta=delta)


def liquid_until(store, until):
    """Maintain real fresh quotes without injecting a synthetic trade or candle."""
    while store.state.now + 3002 < until:
        push(store, "Mark", mark(0, "49499")[2], delta=3000)
        push(store, "Book", book(store.state.seq, "49498", "49500")[2])


def reasons(records):
    return [row.get("reason") for row in records]


def short():
    return pullback(direction="SHORT", anchor="1h.high", limit_px="49498", stop_mark_px="50700",
                    invalidation=dict(ref="1h.high", confirm="MARK"),
                    targets=[dict(limit_px="48600", share_bps=10000, execution="GTC")],
                    adds=[dict(leg, limit_px=px) for leg, px in
                          zip(pullback()["adds"], ("49700", "49900", "50100"))])


class DirectGtcTests(TestCase):
    def test_short_limit_is_a_floor_and_only_bids_can_fill_it(self):
        plan = short() | dict(method="BREAKOUT", anchor="1h.low", execution="GTC", rest_ttl_ms=60000,
            limit_px="46885", stop_mark_px="47100", early_exit="回升至保护价立即退出",
            targets=[dict(limit_px="46600", share_bps=10000, execution="GTC")],
            adds=[], no_add_reason="不扩大风险")
        for bid in ("46938", "46885", "46884"):
            with self.subTest(bid=bid):
                store, command = admitted(self, plan=plan, mid=46939)
                push(store, "Command", command)
                push(store, "Book", book(1, bid, "46940")[2], delta=100)
                s = store.state
                self.assertEqual(s.mark, 46939)
                if bid == "46884":
                    self.assertFalse(s.fills or s.account.qty)
                    self.assertEqual(s.live()[0].status, "RESTING")
                else:
                    fill, = s.fills
                    self.assertEqual((fill["px"], fill["role"]), (D(bid), "taker"))
                    self.assertEqual((s.account.qty, s.plan.stop), (D("-.04"), 47100))
                self.assertTrue(store.verify())

    def waiting(self, *, compact=False, ttl=30000):
        plan = short() | dict(execution="GTC", rest_ttl_ms=60000, ttl_ms=ttl)
        store, command = admitted(self, plan=plan, compact=compact)
        push(store, "Command", command)
        rows = tick_trade(store, "49498", side="SELL", delta=100)
        self.assertIn("CONSUMED_BOOK", reasons(rows))
        self.assertEqual(in_transit_until(store.state), T + min(ttl, 1601))
        self.assertFalse(store.state.fills or store.state.queues)
        return store

    def test_consumed_book_reopen_and_partial_fill_at_better_bid(self):
        store = self.waiting(compact=True)
        store.close()
        store = self.enterContext(Store(self.db_path, compact=True))
        self.assertEqual(in_transit_until(store.state), T + 1601)
        push(store, "Book", book(1, "49502", "49503", buy_qty="0.02")[2])
        fill, = store.state.fills
        self.assertEqual((fill["px"], fill["role"], fill["source"]), (49502, "taker", "b-1"))
        self.assertEqual((store.state.account.qty, store.state.plan.stop), (D("-.02"), 50700))
        entry, = [o for o in store.state.live() if o.opening]
        self.assertEqual((entry.remaining, entry.limit_px), (D(".02"), 49498))
        self.assertEqual(sum(o.remaining for o in store.state.live() if o.reduce_only), D(".02"))
        self.assertIsNone(in_transit_until(store.state))
        push(store, "Book", book(2, "49503", "49504")[2], delta=101)
        self.assertEqual(len(store.state.fills), 1)
        self.assertTrue(store.verify())

    def test_nonmarketable_price_rests_without_another_wait(self):
        for consumed in (False, True):
            with self.subTest(consumed=consumed):
                if consumed:
                    store = self.waiting()
                else:
                    store, command = admitted(self, plan=short() | dict(execution="GTC", rest_ttl_ms=60000))
                    push(store, "Command", command)
                rows = push(store, "Book", book(1, "49497", "49500")[2], delta=1 if consumed else 100)
                entry, = store.state.live()
                self.assertEqual((entry.status, entry.limit_px), ("RESTING", 49498))
                self.assertNotIn("ENTRY_QUOTE_WAIT", [r["kind"] for r in rows])
                self.assertFalse(store.state.fills)
                self.assertTrue(store.verify())

    def test_replacement_cannot_extend_deadlines_or_cross_protection(self):
        for ttl, delta, bid, reason in ((30000, 1500, 49502, "STALE_BOOK"),
                                        (501, 400, 49502, "EXPIRED"),
                                        (30000, 1, 50700, "PLAN_INVALID")):
            with self.subTest(reason=reason):
                store = self.waiting(ttl=ttl)
                order, = store.state.live()
                push(store, "Book", book(1, str(bid), str(bid + 1))[2], delta=delta)
                self.assertEqual(store.state.orders[order.order_id].reason, reason)
                self.assertFalse(store.state.live() or store.state.fills or store.state.plan)
                self.assertTrue(store.verify())

    def test_pause_gap_and_invalidation_preempt_a_replacement(self):
        for kind, payload in (("Control", dict(action="PAUSE")), ("Gap", dict(stream="Book", active=True)),
                              ("Mark", dict(mark="50300"))):
            with self.subTest(kind=kind):
                store = self.waiting()
                push(store, kind, payload)
                push(store, "Book", book(1, "49502", "49503")[2])
                self.assertFalse(store.state.live() or store.state.fills or store.state.plan)
                self.assertTrue(store.verify())

    def test_legacy_mandate_cannot_defer_arrival(self):
        store, command = admitted(self, plan=short() | dict(execution="GTC", rest_ttl_ms=60000))
        proof = command["plan"]["mandate"]
        del proof["conditions"]["entry"]["gtc_book_wait"]
        del proof["seal"]
        proof["seal"] = digest(proof)
        push(store, "Command", command)
        self.assertIn("STALE_BOOK", reasons(tick_trade(store, "49498", side="SELL", delta=100)))
        push(store, "Book", book(1, "49502", "49503")[2])
        self.assertFalse(store.state.live() or store.state.fills or store.state.plan)
        self.assertTrue(store.verify())


class AuthorizationTests(TestCase):
    def test_no_permission_from_preview_wait_or_an_incomplete_session(self):
        from fly.decision.authorization import authorize
        inputs = prepared(self)
        for answer in (None, pullback(action="PREVIEW"), dict(action="WAIT", intent="NO_SETUP", why="等有效收盘")):
            session = inputs.start()
            if answer:
                session.submit(canonical(dict(answer, id=session.id)), inputs)
            with self.assertRaisesRegex(ValueError, "NOT_PROPOSED"):
                authorize(session, inputs, at_ms=T + 1)
        self.assertFalse(inputs.store.state.live())

    def test_supplement_preserves_final_authority_and_detaches_copies(self):
        from fly.decision.authorization import authorize
        inputs = prepared(self)
        session = inputs.start()
        draft = dict(pullback(action="PREVIEW"), id=session.id)
        session.submit(canonical(draft), inputs)
        answer = session.submit(canonical(dict(draft, action="OPEN", qty="0.039")), inputs)
        self.assertEqual(answer["status"], "PROPOSED")
        answer["proposal"]["qty"] = "1"
        cmd = authorize(session, inputs, at_ms=T + 1)
        self.assertEqual(cmd["qty"], "0.039")
        self.assertEqual(cmd, authorize(session, inputs, at_ms=T + 2))
        self.assertNotIn("root", cmd["plan"]["mandate"]["context"])
        with self.assertRaisesRegex(ValueError, "SNAPSHOT_EXPIRED"):
            authorize(session, inputs, at_ms=T + 30000)
        with self.assertRaisesRegex(ValueError, "PLANNING_CONTEXT_CHANGED"):
            authorize(session, replace(inputs, model_version="v2"), at_ms=T + 2)

    def test_immutable_envelope_and_no_shadow_order(self):
        store, cmd = admitted(self)
        changed = deepcopy(cmd)
        changed["plan"]["mandate"]["proposal"]["adds"][0]["qty"] = "0.9"
        for other in (changed, dict(cmd, qty="0.05"), dict(cmd, position_policy=10),
                      dict(cmd, command_id="another"), dict(cmd, leverage=10)):
            with self.assertRaisesRegex(ValueError, "INVALID_MANDATE"):
                push(store, "Command", other)
        push(store, "Command", cmd)
        push(store, "Command", cmd)
        push(store, delta=100)
        self.assertEqual(len(store.state.fills), 1)
        self.assertEqual(store.state.account.qty, D("0.04"))
        self.assertTrue(store.verify())

    def test_gap_or_price_roundtrip_invalidates_undelivered_authority(self):
        for gap in (True, False):
            store, cmd = admitted(self)
            if gap:
                push(store, "Gap", dict(stream="Trade", active=True))
            else:
                push(store, "Mark", dict(mark="48299"))
                push(store, "Mark", dict(mark="49499"))
            self.assertEqual(store.state.version, cmd["account_version"])
            self.assertIn("PLANNING_CONTEXT_CHANGED", reasons(push(store, "Command", cmd)))
            self.assertFalse(store.state.live())

    def test_identical_versions_in_another_account_do_not_authorize_the_same_size(self):
        original, cmd = admitted(self)
        other = prepared(self, initial_cash="50000").store
        self.assertEqual(original.state.version, other.state.version)
        self.assertIn("PLANNING_CONTEXT_CHANGED", reasons(push(other, "Command", cmd)))
        self.assertFalse(other.state.live())

    def test_horizon_overflow_is_rejected_before_a_late_fill_can_roll_back(self):
        inputs = prepared(self)
        session = inputs.start()
        answer = session.submit(canonical(dict(pullback(execution="GTC", rest_ttl_ms=120000,
            horizon_min=(2**63 - 1 - T) // 60000), id=session.id)), inputs)
        self.assertEqual(answer["issue"]["path"], "horizon_min")
        self.assertNotEqual(answer["status"], "PROPOSED")

    def test_submission_and_venue_have_separate_deadlines(self):
        store, cmd = admitted(self, plan=pullback(ttl_ms=201))
        self.assertIn("PROPOSAL_EXPIRED", reasons(push(store, "Command", cmd, delta=101)))
        self.assertFalse(store.state.live())
        store, cmd = admitted(self, plan=breakout())
        push(store, "Command", cmd)
        order, = store.state.live()
        self.assertEqual(order.valid_until_ms, T + 1 + 1200000)
        self.assertLess(cmd["valid_until_ms"], order.valid_until_ms)


class MandateTimingTests(TestCase):
    def test_zone_jump_and_incomplete_flow_are_distinct_bounded_receipts(self):
        store, cmd = admitted(self, plan=breakout(trigger=dict(
            zone=["49400", "49450"], min_flow_pct=55, ttl_ms=60000)))
        push(store, "Command", cmd)
        self.assertIn("ZONE_SKIPPED", reasons(tick_trade(store, "49380")))
        self.assertIn("FLOW_UNAVAILABLE", reasons(tick_trade(store, "49400")))
        self.assertNotIn("FLOW_UNAVAILABLE", reasons(tick_trade(store, "49400")))
        self.assertIn("FLOW_BELOW_MIN", reasons(tick_trade(store, "49450", flow=["1", "9"])))
        self.assertTrue(store.state.live()[0].awaiting_trigger)
        tick_trade(store, "49450", flow=["55", "45"])
        push(store, "Book", book(1, "49501", "49502")[2])
        records = push(store, delta=100)
        self.assertIn("IOC_REMAINDER", reasons(records))
        self.assertIn("NO_FILL", reasons(records))
        terminal, = [row for row in records if row["kind"] == "MANDATE_ENDED"]
        self.assertEqual(terminal["entry_reason"], "IOC_REMAINDER")
        self.assertFalse(store.state.fills)
        self.assertFalse(store.state.live())
        self.assertIsNone(store.state.plan)

    def test_print_too_late_to_arrive_before_expiry_cannot_fire(self):
        store, cmd = admitted(self, plan=breakout(trigger=dict(zone=["49400", "49450"], ttl_ms=60000)))
        push(store, "Command", cmd)
        until = store.state.live()[0].valid_until_ms - store.state.config.order_latency_ms
        liquid_until(store, until)
        records = tick_trade(store, "49450", delta=until - store.state.now)
        self.assertIn("TRIGGER_EXPIRED", reasons(records))
        self.assertFalse(store.state.live())
        self.assertFalse(store.state.fills)

    def test_short_protection_and_invalidation_do_not_convert_to_a_forced_exit(self):
        store, cmd = admitted(self, plan=short())
        push(store, "Command", cmd)
        push(store, delta=201)
        self.assertEqual(store.state.account.qty, D("-0.04"))
        self.assertEqual(len(store.state.live()), 4)
        records = push(store, "Mark", dict(mark="50300"))
        self.assertIn("MARK", reasons(records))
        self.assertEqual([(r["parent_revision"], r["revision"]) for r in records if "revision" in r],
                         [(1, 2), (2, 3)])
        self.assertEqual(store.state.plan.mandate["revision"], 3)
        self.assertEqual(store.state.plan.validity, "invalid")
        push(store, "Mark", dict(mark="49500"), delta=31)
        target, = store.state.live()
        self.assertTrue(target.reduce_only)
        self.assertEqual(store.state.plan.stop, D("50700"))
        self.assertEqual(store.state.account.qty, D("-0.04"))
        self.assertTrue(store.verify())

    def test_only_the_closed_bar_invalidates_and_first_tick_of_next_bar_is_excluded(self):
        p = pullback(structure_tf="5m", anchor="5m.low", invalidation=dict(ref="5m.low", confirm="CLOSE"),
                     adds=[], no_add_reason="不增量")
        store, cmd = admitted(self, plan=p)
        push(store, "Command", cmd)
        push(store, delta=201)
        end = T + 300000
        liquid_until(store, end)
        tick_trade(store, "49299", delta=end - store.state.now - 1)
        self.assertEqual(store.state.plan.validity, "valid")
        records = tick_trade(store, "49401")
        self.assertIn("CLOSE", reasons(records))
        self.assertEqual(store.state.plan.validity, "invalid")
        self.assertEqual(store.state.account.qty, D("0.04"))
        self.assertNotIn("MANDATE_BAR/" + store.state.plan.plan_id, store.state.timers)
        self.assertTrue(store.verify())

    def test_review_on_first_fill_clock_is_once_and_keeps_protection(self):
        p = pullback(horizon_min=1, repeat_if="下一次回撤再独立评估")
        store, cmd = admitted(self, plan=p)
        push(store, "Command", cmd)
        push(store, delta=100)
        due = store.state.plan.started_ms + 60000
        self.assertEqual(store.state.plan.mandate["horizon_ms"], due)
        liquid_until(store, due)
        records = push(store, delta=due - store.state.now) + push(store)
        self.assertEqual(sum(r["kind"] == "MANDATE_REVIEW_DUE" for r in records), 1)
        self.assertTrue(any(o.reduce_only for o in store.state.live()))
        self.assertFalse(store.state.plan.exit_reason)

    def test_due_exit_waits_for_real_depth_and_settles_only_on_fill(self):
        p = pullback(horizon_min=1, on_horizon="EXIT", repeat_if="新一轮回撤")
        store, cmd = admitted(self, plan=p)
        push(store, "Command", cmd)
        push(store, delta=100)
        records = push(store, delta=60000)
        self.assertTrue(any(r["kind"] == "MANDATE_EXIT_DUE" for r in records))
        self.assertEqual(store.state.account.qty, D(".04"))
        self.assertEqual(store.state.plan.exit_reason, "HORIZON")
        self.assertFalse(store.state.rounds)
        push(store, "Mark", dict(mark="49498"))
        push(store, "Book", book(1, "49497", "49498")[2])
        push(store, delta=100)
        self.assertFalse(store.state.account.qty)
        self.assertEqual(store.state.rounds[0]["reason"], "HORIZON")
        self.assertIsNone(store.state.plan)
        self.assertTrue(store.verify())

    def test_completion_is_one_mandate_and_never_chases_the_book(self):
        for ask, total in (("49500", "0.04"), ("49501", "0.02")):
            with self.subTest(ask=ask):
                plan = pullback(execution="GTC", rest_ttl_ms=60000)
                store, cmd = admitted(self, plan=plan, depth="0.02")
                records = push(store, "Command", cmd)
                push(store, delta=201)
                first = store.state.plan.started_ms
                self.assertEqual(store.state.account.qty, D(".02"))
                self.assertEqual(sum(o.remaining for o in store.state.live() if o.reduce_only), D(".02"))
                self.assertFalse(any(o.action == "ADD" for o in store.state.live()))
                liquid_until(store, first + 30000)
                push(store, "Book", book(1010, "49499", ask)[2])
                records += push(store, delta=first + 30131 - store.state.now)
                self.assertEqual(sum(r["kind"] == "MANDATE_ACCEPTED" for r in records), 1)
                self.assertEqual(store.state.plan.mandate["horizon_ms"], first + 240 * 60000)
                self.assertEqual(store.state.account.qty, D(total))
                self.assertEqual(sum(o.remaining for o in store.state.live() if o.reduce_only), D(total))
                self.assertEqual(sum(o.action == "ADD" for o in store.state.live()), 3 if ask == "49500" else 0)
                self.assertTrue(store.verify())

    def test_stop_wins_against_explicit_exit_on_the_same_cut(self):
        p = pullback(horizon_min=1, on_horizon="EXIT", repeat_if="新一轮回撤")
        store, cmd = admitted(self, plan=p)
        push(store, "Command", cmd)
        push(store, delta=201)
        due = store.state.plan.mandate["horizon_ms"]
        liquid_until(store, due)
        records = push(store, "Mark", dict(mark="48300"), delta=due - store.state.now)
        self.assertEqual(store.state.plan.exit_reason, "STOP")
        self.assertNotIn("MANDATE_EXIT_DUE", [r["kind"] for r in records])
        push(store, delta=101)
        self.assertEqual(store.state.rounds[0]["reason"], "STOP")
        self.assertFalse(store.state.live())
        self.assertFalse(any(t.startswith("MANDATE_") for t in store.state.timers))

    def test_short_breakout_path_with_missing_window_reopen_and_duplicate_step(self):
        p = short() | dict(method="BREAKOUT", adds=[], no_add_reason="破位不加",
            trigger=dict(operator=">=", value="49600", then=["49500"], min_flow_pct=55, ttl_ms=60000))
        store, cmd = admitted(self, plan=p, compact=True)
        push(store, "Command", cmd)
        tick_trade(store, "49600", side="SELL")
        self.assertIn("FLOW_UNAVAILABLE", reasons(tick_trade(store, "49500", side="SELL")))
        store.close()
        store = self.enterContext(Store(self.db_path, compact=True))
        self.assertEqual(store.state.live()[0].trigger_step, 1)
        self.assertIn("DUPLICATE", [r["kind"] for r in push(store, "Command", cmd)])
        tick_trade(store, "49500", side="SELL", flow=["45", "55"])
        tick_trade(store, "49499", side="SELL", flow=["40", "60"])
        push(store, "Book", book(1, "49498", "49500")[2])
        push(store, delta=101)
        self.assertEqual(store.state.account.qty, D("-.04"))
        self.assertEqual(len(store.state.fills), 1)
        self.assertTrue(store.verify())

    def test_real_gap_or_pause_while_ioc_in_flight_is_terminal(self):
        for kind, data in (("Gap", dict(stream="Trade", active=True)),
                           ("Control", dict(action="MODEL_OFFLINE")),
                           ("Control", dict(action="PAUSE"))):
            store, cmd = admitted(self, plan=breakout())
            push(store, "Command", cmd)
            tick_trade(store, "49415")
            tick_trade(store, "49490", flow=["6", "4"])
            self.assertIsNotNone(store.state.live()[0].triggered_ms)
            push(store, kind, data)
            push(store, "Gap", dict(stream="Trade", active=False))
            push(store, "Book", book(1, "49498", "49500")[2])
            push(store, "Control", dict(action="RESUME"))
            tick_trade(store, "49490", flow=["6", "4"])
            push(store, delta=101)
            self.assertFalse(store.state.fills)
            self.assertIsNone(store.state.plan)
            self.assertFalse(store.state.live())

    def test_unknown_and_invalid_commands_revoke_even_when_add_cannot_be_admitted(self):
        for state in ("invalid", "unknown"):
            store, cmd = admitted(self)
            push(store, "Command", cmd)
            push(store, delta=201)
            s = store.state
            action = dict(command_id="update", decision_id="d2", snapshot_id="test", action="ADD",
                          plan_id=s.plan.plan_id, account_version=s.version, config_version=s.config_version,
                          valid_until_ms=s.now + 1000, position_policy=11, plan_state=state,
                          qty="0.001", limit_px="49300", execution="IOC")
            records = push(store, "Command", action)
            self.assertTrue(any(r["kind"] == "REJECTED" for r in records))
            self.assertEqual(store.state.plan.validity, state)
            push(store, delta=31)
            self.assertTrue(all(o.reduce_only for o in store.state.live()))
            self.assertEqual(store.state.account.qty, D(".04"))

    def test_three_adverse_maker_fills_and_all_targets_settle_one_round_on_both_sides(self):
        for sign, p, side in ((1, pullback(), "SELL"), (-1, short(), "BUY")):
            with self.subTest(direction=p["direction"]):
                store, cmd = admitted(self, plan=p)
                push(store, "Command", cmd)
                push(store, delta=201)
                for i, leg in enumerate(p["adds"], 1):
                    px = int(leg["limit_px"])
                    # The queue becomes observable before the through print.
                    push(store, "Book", book(store.state.seq, str(px - 1 + sign), str(px + 1 + sign))[2])
                    push(store, "Mark", dict(mark=str(px)))
                    tick_trade(store, str(px - sign), side=side)
                    push(store, "Book", book(store.state.seq, str(px - 1), str(px + 1))[2])
                    push(store, delta=101)
                    s = store.state
                    qty = D(".040") + D(".006") * i
                    self.assertEqual(s.account.qty, sign * qty)
                    self.assertEqual(sum(o.remaining for o in s.live() if o.reduce_only), qty)
                    self.assertEqual(len(s.plan.adverse_intents), i)
                    self.assertEqual(s.plan.stop, D(p["stop_mark_px"]))
                px = int(p["targets"][0]["limit_px"])
                push(store, "Book", book(store.state.seq, str(px - 1 - sign), str(px + 1 - sign))[2])
                records = tick_trade(store, str(px + sign), side="BUY" if sign == 1 else "SELL")
                s = store.state
                self.assertEqual(len(s.fills), 8)
                self.assertEqual(len(s.rounds), 1)
                self.assertFalse(s.live())
                self.assertFalse(s.account.qty)
                self.assertEqual(sum(r["kind"] == "MANDATE_ENDED" for r in records), 1)
                self.assertEqual(s.rounds[0]["net"], s.account.realized - s.account.fees)
                self.assertTrue(store.verify())

    def test_pause_and_disconnected_model_keep_stop_and_do_not_restore_adds(self):
        for action in ("MODEL_OFFLINE", "PAUSE"):
            store, cmd = admitted(self)
            push(store, "Command", cmd)
            push(store, delta=201)
            push(store, "Control", dict(action=action))
            push(store, delta=31)
            target, = store.state.live()
            self.assertTrue(target.reduce_only)
            push(store, "Book", book(1, "48299", "48300")[2])
            push(store, "Mark", dict(mark="48300"))
            push(store, delta=101)
            self.assertEqual(store.state.rounds[0]["reason"], "STOP")
            self.assertFalse(store.state.live())
            self.assertFalse(store.state.account.qty)

    def test_no_extra_add_authority_even_for_a_small_order(self):
        store, cmd = admitted(self, plan=pullback(adds=[], no_add_reason="不补仓"))
        push(store, "Command", cmd)
        push(store, delta=201)
        s = store.state
        add = dict(command_id="extra", decision_id="d2", snapshot_id="test", action="ADD",
                   plan_id=s.plan.plan_id, account_version=s.version, config_version=s.config_version,
                   valid_until_ms=s.now + 1000, position_policy=11, plan_state="valid",
                   qty="0.001", limit_px="49300", execution="IOC")
        self.assertIn("MANDATE_LOCKED", reasons(push(store, "Command", add)))
        self.assertTrue(all(o.reduce_only for o in store.state.live()))

    def test_invalidation_of_unfilled_plan_does_not_wait_for_hard_stop(self):
        p = short() | dict(trigger=dict(zone=["49520", "49540"], ttl_ms=60000))
        store, cmd = admitted(self, plan=p)
        push(store, "Command", cmd)
        records = push(store, "Mark", dict(mark="50300"))
        self.assertIn("PLAN_INVALID", reasons(records))
        self.assertFalse(store.state.live())
        self.assertIsNone(store.state.plan)
        tick_trade(store, "49525", side="SELL")
        self.assertFalse(store.state.fills)
        self.assertFalse(store.state.rounds)
