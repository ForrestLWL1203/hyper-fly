"""Offline planning against a paper ledger. No model, network or order submission."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

from fly.decision.context import Texts
from fly.market.model import canonical
from tests.market.test_paper import T, book, mark, trade
from tests.test_entry_attention import _EntrySession


def pullback(**changes):
    return dict(
        action="OPEN", method="PULLBACK", direction="LONG", basis_tf="4h",
        structure_tf="1h", anchor="1h.low", horizon_min=240, on_horizon="REVIEW",
        why="趋势中回撤至前低上方", counter="反弹成交减弱",
        invalidation=dict(ref="1h.low", confirm="MARK"),
        qty="0.040", limit_px="49500", leverage=5, execution="IOC", ttl_ms=30000,
        stop_mark_px="48300",
        targets=[dict(execution="GTC", limit_px="50300", share_bps=10000)],
        adds=[dict(kind="ADVERSE", limit_px=px, qty="0.006", execution="GTC", rest_ttl_ms=600000,
                   targets="SHARED")
              for px in ("49200", "48900", "48600")],
    ) | changes


def breakout(**changes):
    return pullback(
        method="BREAKOUT", horizon_min=15, basis_tf="1h", structure_tf="5m",
        anchor="5m.high", invalidation=dict(ref="5m.low", confirm="CLOSE"), early_exit="收盘前标记触线即保护",
        why="突破后回测并收回", repeat_if="下一次独立回测收回且同向主动成交充足",
        stop_mark_px="49300", adds=[], no_add_reason="短线回测不摊平",
        trigger=dict(operator="<=", value="49420", then=["49490"], min_flow_pct=55, ttl_ms=1200000),
    ) | changes


def decline(why="现价离结构止损太远", **changes):
    return dict(action="WAIT", intent="PASS", method="PULLBACK", direction="LONG",
                blocker="RISK", why=why, change="回撤形成更近的结构低点") | changes


class PlanningTests(_EntrySession):
    strategy = "aggressive"

    def setUp(self):
        super().setUp()
        self.feed(mark(0, "49499"), book(0, "49498", "49500"), trade(0, "seed", "0.2", "49499"))
        self.actor.pulse(T + 1)
        self.addCleanup(self.actor.close, T + 2)
        self.market = market = self.actor.market.snapshot(self.actor.state.now)
        windows = market["venues"]["hl"]["candles"]["windows"]
        for tf, minutes, low, high in (("5m", 5, "49300", "49490"), ("15m", 15, "49200", "49600"),
                                      ("1h", 60, "48300", "50300"), ("4h", 240, "47500", "51200")):
            span = minutes * 60000
            windows[tf]["closed"] = dict(open_ms=(T // span - 1) * span, coverage="complete",
                                         open="49410", high=high, low=low, close="49450", volume="1")
        from fly.decision.planning import Inputs
        self.inputs = Inputs(self.db, market, Texts.read(trader=self.strategy), "test-model", "rev1")

    def send(self, plan, session=None, current=None):
        session = session or self.inputs.start()
        return session.submit(canonical(dict(id=session.id, **plan)), current or self.inputs)

    def test_oversized_open_is_quoted_once_but_preview_still_needs_explicit_open(self):
        plan = breakout(qty="0.3")
        result = self.send(plan)
        self.assertEqual(result["status"], "PROPOSED")
        self.assertEqual(result["proposal"]["qty"], "0.10101")
        self.assertEqual(result["sizing"]["requested_qty"], "0.3")
        self.assertTrue(result["quote"]["approved"])
        session = self.inputs.start()
        draft = self.send(plan | dict(action="PREVIEW"), session)
        self.assertEqual(draft["status"], "SUPPLEMENT")
        self.assertEqual(self.send(plan, session)["issue"]["reason"], "SIZE_INCREASED")

    def test_fit_does_not_drop_an_untradable_add_or_fix_bad_precision(self):
        result = self.send(pullback(qty="20"))
        self.assertEqual(result["status"], "REJECTED")
        self.assertEqual(result["issue"]["path"], "adds.0.qty")
        self.assertEqual(result["issue"]["reason"], "MIN_NOTIONAL")
        self.assertEqual(self.send(breakout(qty="0.300001"))["issue"]["path"], "qty")

    def test_hourly_plan_cannot_explain_invalidation_with_atr_only(self):
        plan = pullback(horizon_min=180, invalidation=dict(ref="15m.atr14", confirm="CLOSE"))
        rejected = self.send(plan)
        self.assertEqual(rejected["status"], "SUPPLEMENT")
        self.assertEqual(rejected["issue"]["path"], "invalidation.ref")
        self.assertEqual(rejected["issue"]["reason"], "STRUCTURE_EVIDENCE_REQUIRED")
        self.assertFalse(rejected["authorized"])

    def test_first_alone_fits_but_whole_plan_exceeds_loss_budget(self):
        plan = pullback(stop_mark_px="47500", structure_tf="4h", anchor="4h.low",
                        invalidation=dict(ref="4h.low", confirm="MARK"))
        reply = self.send(plan)
        self.assertEqual(reply["status"], "SUPPLEMENT", reply)
        trial = reply["quote"]
        self.assertGreater(trial["failed_leg"], 0)
        self.assertLess(Decimal(trial["max_qty"]), Decimal("0.006"))
        self.assertEqual(self.send(plan | dict(adds=[], no_add_reason="压力限制"))["status"], "PROPOSED")
        self.assertFalse(self.actor.state.live())

    def test_day_trade_and_short_plan_share_one_market_cut_without_mutation(self):
        before, calls = self.db.last_batch, len(self.worker.requests)
        proposals = [pullback(), breakout(), pullback(adds=[], no_add_reason="支撑只有一档")]
        for p in proposals:
            with self.subTest(method=p["method"]):
                s = self.inputs.start()
                reply = self.send(p, s)
                self.assertEqual(reply["status"], "PROPOSED", reply)
                self.assertFalse(reply["authorized"])
                self.assertNotIn("command", reply)
                self.assertEqual(reply["proposal"], p | dict(id=s.id))
                self.assertEqual(reply["references"][p["anchor"]]["tf"], p["structure_tf"])
                self.assertEqual(reply["quote"]["assumptions"]["horizon_min"], p["horizon_min"])
                self.assertEqual(len(s.audit["attempts"]), 1)
                with self.assertRaisesRegex(ValueError, "PLANNING_CLOSED"):
                    s.request()
        self.assertEqual(self.db.last_batch, before)
        self.assertEqual(len(self.worker.requests), calls)
        self.assertFalse(self.actor.state.live())

    def test_symmetric_short_range_with_conflicting_evidence(self):
        plan = pullback(method="RANGE", direction="SHORT", anchor="1h.high", opposite_anchor="1h.low",
                        invalidation=dict(ref="1h.high", confirm="MARK"), stop_mark_px="50300",
                        why="上沿受阻", counter="上破延续", limit_px="49498",
                        targets=[dict(limit_px="48500", share_bps=10000, execution="IOC")],
                        adds=[], no_add_reason="突破会破坏区间",
                        supporting_methods=[dict(method="BREAKOUT", ref="5m.high", effect="削弱空头依据")])
        result = self.send(plan)
        self.assertEqual(result["status"], "PROPOSED", result)
        self.assertEqual(set(result["references"]), {"1h.high", "1h.low", "5m.high"})
        plain = self.send(plan | dict(supporting_methods=[]))
        self.assertEqual(result["quote"], plain["quote"])
        duplicate = self.send(plan | dict(supporting_methods=plan["supporting_methods"] * 2))
        self.assertEqual(duplicate["issue"]["reason"], "INVALID_SUPPORT")
        self.assertEqual(self.send(plan | dict(opposite_anchor="1h.high"))["issue"]["reason"],
                         "RANGE_DIRECTION")

    def test_tight_stop_must_explain_early_exit_even_if_equal_but_waiting_for_close(self):
        for stop, rule in (("49383", "MARK"), ("48300", "CLOSE")):
            p = pullback(stop_mark_px=stop, adds=[], no_add_reason="单档目标",
                         invalidation=dict(ref="1h.low", confirm=rule))
            session = self.inputs.start()
            first = self.send(p, session)
            self.assertEqual(first["issue"]["path"], "early_exit")
            result = self.send(p | dict(early_exit="保护短线利润，标记价先触发"), session)
            self.assertEqual(result["status"], "PROPOSED", result)

    def test_explanatory_repair_locks_original_price_quantity_and_ttl(self):
        p = pullback(invalidation=dict(ref="15m.atr14", confirm="MARK"))
        for changes in (dict(leverage=6), dict(qty="0.041"), dict(stop_mark_px="48100"),
                        dict(limit_px="49501"), dict(ttl_ms=30100), dict(method="BREAKOUT")):
            session = self.inputs.start()
            self.assertEqual(self.send(p, session)["status"], "SUPPLEMENT")
            rejected = self.send(pullback(**changes), session)
            self.assertEqual(rejected["status"], "REJECTED")
        session = self.inputs.start()
        self.send(p, session)
        self.assertIn("invalidation.ref", session.request()[-1]["content"])
        self.assertEqual(self.send(pullback(), session)["status"], "PROPOSED")

    def test_preview_and_repair_share_one_slot_and_cannot_widen_the_plan(self):
        for final in (pullback(action="PREVIEW"), pullback(horizon_min=0), breakout(),
                      pullback(adds=pullback()["adds"] + [dict(pullback()["adds"][-1], limit_px="48500")])):
            session = self.inputs.start()
            trial = self.send(pullback(action="PREVIEW"), session)
            self.assertEqual(trial["status"], "SUPPLEMENT")
            self.assertFalse(trial["authorized"])
            self.assertIn("risk_usd", session.request()[-1]["content"])
            self.assertEqual(self.send(final, session)["status"], "REJECTED")
            with self.assertRaisesRegex(ValueError, "PLANNING_CLOSED"):
                self.send(pullback(), session)
        session = self.inputs.start()
        first = self.send(pullback(action="PREVIEW"), session)
        first["proposal"]["qty"] = "10"
        session.audit["frame"]["evidence"]["anchors"].clear()
        self.assertEqual(self.send(pullback(qty="0.041"), session)["issue"]["reason"], "SIZE_INCREASED")
        self.assertEqual(session.audit["attempts"][0]["proposal"]["qty"], "0.040")

    def test_smaller_feasible_prefix_must_still_be_explicit_and_requoted(self):
        session = self.inputs.start()
        p = pullback(stop_mark_px="47500", structure_tf="4h", anchor="4h.low",
                     invalidation=dict(ref="4h.low", confirm="MARK"))
        trial = self.send(p, session)["quote"]
        self.assertEqual(trial["reason"], "RISK_BUDGET")
        self.assertEqual(trial["failed_leg"], 2)
        p["adds"] = p["adds"][:2]
        p["adds"][1]["qty"] = trial["max_qty"]
        fixed = self.send(p, session)
        self.assertEqual(fixed["status"], "PROPOSED", fixed)
        self.assertEqual(len(fixed["quote"]["scenarios"]), 3)
        self.assertEqual(fixed["proposal"]["stop_mark_px"], "47500")
        self.assertFalse(fixed["authorized"])

    def test_abandon_is_final_not_a_watch_or_plan(self):
        wait = decline("缺少成交证据，观察49500", blocker="EVIDENCE", change="成交量恢复后看回踩反应")
        self.assertEqual(self.send(wait)["status"], "WAIT")
        self.assertEqual(self.send(wait | dict(watch=[]))["status"], "REJECTED")
        session = self.inputs.start()
        self.send(pullback(action="PREVIEW"), session)
        last = self.send(wait, session)
        self.assertEqual(last["status"], "WAIT")
        self.assertNotIn("quote", last)
        self.assertFalse(last["authorized"])

    def test_execution_terms_are_the_only_entry_intent(self):
        for p, intent in ((pullback(), "IMMEDIATE"), (breakout(), "CONDITIONAL"),
                          (pullback(execution="GTC", rest_ttl_ms=60000), "CONDITIONAL"),
                          (pullback(execution="ALO", limit_px="49498", rest_ttl_ms=60000), "CONDITIONAL")):
            result = self.send(p)
            self.assertEqual(result["status"], "PROPOSED")
            self.assertEqual(result["intent"], intent)
            self.assertFalse(result["authorized"])
            self.assertNotIn("intent", self.send(dict(p, action="PREVIEW")))
            self.assertEqual(self.send(dict(p, intent="PASS"))["status"], "REJECTED")

    def test_no_candidate_decline_and_ambiguous_wait_are_distinct(self):
        no_setup = dict(action="WAIT", intent="NO_SETUP", why="双向均无独立结构")
        self.assertEqual(self.send(no_setup)["intent"], "NO_SETUP")
        self.assertEqual(self.send(decline())["intent"], "PASS")
        for bad in (dict(action="WAIT", why="等"), dict(no_setup, intent="IMMEDIATE"),
                    dict(no_setup, direction="SHORT"), dict(no_setup, await_close="5m"),
                    dict(no_setup, trigger=breakout()["trigger"]), decline(limit_px="48000"),
                    decline(method="WAIT"), decline(direction="NONE"), decline(blocker=[]),
                    decline(blocker="OTHER"), decline(await_close="5m"), decline(change=" "),
                    decline(change="a"*121), decline(why="再看看", change="再看看")):
            with self.subTest(bad=bad):
                result = self.send(bad)
                self.assertEqual(result["status"], "REJECTED")
                self.assertNotIn("intent", result)
                self.assertNotIn("conditions", result)
                self.assertFalse(result["authorized"])

    def test_trial_has_a_candidate_even_if_abandoned(self):
        for bad in (dict(action="WAIT", intent="NO_SETUP", why="无"),
                    decline(direction="SHORT"), decline(method="RANGE")):
            s = self.inputs.start()
            self.send(pullback(action="PREVIEW"), s)
            self.assertNotIn("NO_SETUP", s.request()[0]["content"])
            self.assertEqual(self.send(bad, s)["issue"]["reason"], "MANDATE_CHANGED")

    def test_strategy_and_snapshot_bind_every_reply(self):
        for current in (replace(self.inputs, model_version="updated"),
                        replace(self.inputs, texts=Texts.read(trader=self.strategy, saved_style="新准则")),
                        replace(self.inputs, options=dict(block_increase=True)),
                        replace(self.inputs, market=dict(self.market, through_cursor=101))):
            session = self.inputs.start()
            self.send(pullback(action="PREVIEW"), session)
            self.assertEqual(self.send(pullback(), session, current)["issue"]["reason"],
                             "PLANNING_CONTEXT_CHANGED")
        wrong = replace(self.inputs, texts=Texts.read(trader="conservative"))
        with self.assertRaisesRegex(ValueError, "STRATEGY_MISMATCH"):
            wrong.start()
        session = self.inputs.start()
        self.market["venues"]["hl"]["candles"]["windows"]["1h"]["closed"]["low"] = "48200"
        self.assertEqual(self.send(pullback(), session)["issue"]["reason"], "PLANNING_CONTEXT_CHANGED")

    def test_expired_frame_and_entry_deadline_cannot_restart_with_the_second_turn(self):
        for elapsed, reason in ((30000, "SNAPSHOT_EXPIRED"), (29900, "PROPOSAL_EXPIRED")):
            s = self.inputs.start()
            self.send(pullback(action="PREVIEW"), s)
            final = s.submit(canonical(dict(pullback(), id=s.id)), self.inputs, at_ms=T + elapsed)
            self.assertEqual(final["issue"]["reason"], reason)

    def test_no_new_risk_from_unknown_fields_invalid_numbers_or_crossed_protection(self):
        missing = pullback()
        del missing["horizon_min"]
        for proposal, path in [
            (missing, "horizon_min"), (pullback(horizon_min=True), "horizon_min"),
            (pullback(horizon_min="180"), "horizon_min"), (pullback(horizon_min=0), "horizon_min"),
            (pullback(direction="UP"), "direction"), (pullback(leverage=True), "leverage"),
            (pullback(qty=1), "qty"), (pullback(stop_mark_px="49500"), "stop_mark_px"),
            (pullback(limit_px="49500.1"), "limit_px"), (pullback(basis_tf="12h"), "basis_tf"),
            (pullback(anchor="15m.low"), "anchor"), (pullback(on_horizon="SCRIPT"), "on_horizon"),
            (pullback(targets=[dict(limit_px="49300", execution="GTC", share_bps=10000)]), "targets.0.limit_px"),
            (pullback(targets=[dict(limit_px="50300", execution="GTC", share_bps=5000)]), "targets"),
            (pullback(adds=[]), "no_add_reason"), (pullback(horizon_min=15), "repeat_if"),
            (pullback(execution="GTC"), "rest_ttl_ms"), (pullback(adds=[None]), "adds.0"),
            (pullback(adds=[dict(pullback()["adds"][0], limit_px="48200")]), "adds.0.limit_px"),
        ]:
            with self.subTest(path=path):
                result = self.send(proposal)
                self.assertEqual(result["issue"]["path"], path)
                self.assertNotIn("quote", result)
        for p in (pullback(risk_usd="100"), pullback(script="force"), pullback(wave_context={}),
                  pullback(horizon_min=0, adds=[{}]), pullback(horizon_min=0, adds=[None])):
            self.assertEqual(self.send(p)["status"], "REJECTED")

    def test_trigger_zone_paths_and_order_admission_are_distinct(self):
        self.assertEqual(self.send(breakout(trigger=dict(zone=["49400", "49500"], ttl_ms=60000)))
                         ["status"], "PROPOSED")
        hit = self.send(breakout(trigger=dict(operator=">=", value="49400", ttl_ms=60000)))
        self.assertEqual(hit["status"], "PROPOSED")
        for trigger, reason in ((dict(zone=["49400", "49501"], ttl_ms=60000), "TRIGGER_LIMIT"),
                                (dict(operator="<=", value="49400", ttl_ms=5), "INVALID_TRIGGER_WINDOW")):
            self.assertEqual(self.send(breakout(trigger=trigger))["issue"]["reason"], reason)

    def test_auto_prices_are_frozen_inward_and_numeric_limits_stay_exact(self):
        plan = pullback(limit_px="AUTO", qty="0.24", adds=[], no_add_reason="单档")
        result = self.send(plan)
        self.assertEqual(result["status"], "PROPOSED", result.get("issue"))
        self.assertEqual(result["proposal"]["limit_px"], "49509")
        self.assertEqual(result["sizing"]["reason"], "RISK_BUDGET")
        scenario = result["quote"]["scenarios"][0]
        self.assertEqual(Decimal(scenario["average_px"]), Decimal("49509"))
        self.assertGreater(Decimal(scenario["fees_usd"]), 0)
        self.assertGreater(Decimal(scenario["margin_usd"]), 0)
        self.assertLess(Decimal(scenario["stress_net_usd"]), 0)
        self.assertLess(Decimal(result["proposal"]["qty"]), Decimal("0.101"))
        strict = self.send(pullback(limit_px="49499"))
        self.assertEqual(strict["proposal"]["limit_px"], "49499")
        self.assertNotIn("entry_prices", strict)
        gtc = self.send(pullback(limit_px="AUTO", execution="GTC", rest_ttl_ms=60000))
        self.assertEqual(gtc["status"], "PROPOSED")
        self.assertEqual(gtc["proposal"]["limit_px"], "49509")
        self.assertEqual(gtc["proposal"]["execution"], "GTC")
        self.assertTrue(gtc["conditions"]["entry"]["gtc_book_wait"])
        self.assertEqual(self.send(pullback(limit_px="AUTO", execution="ALO",
                                            rest_ttl_ms=60000))["issue"]["path"], "limit_px")
        self.assertNotEqual(self.send(breakout(limit_px="AUTO", execution="GTC",
                                              rest_ttl_ms=60000))["status"], "PROPOSED")
        self.assertEqual(self.send(pullback(anchor={"ref": "1h.low", "bad": 1}))["issue"]["path"], "anchor")

    def test_two_timeframes_resolve_to_actual_closed_bars_in_one_reply(self):
        p = pullback(basis_tf="1h", structure_tf="15m", anchor="1h.high",
                     invalidation=dict(ref="15m.low", confirm="CLOSE"), adds=[], no_add_reason="不加仓")
        out = self.send(p)
        self.assertEqual(out["status"], "PROPOSED", out.get("issue"))
        self.assertEqual(out["references"]["1h.high"]["px"], "50300")
        self.assertEqual(out["conditions"]["invalidation"]["tf"], "15m")
        self.assertEqual(out["conditions"]["invalidation"]["value"], "49200")
        other = self.send(p | dict(anchor="15m.high", early_exit="硬止损先行",
                                   invalidation=dict(ref="1h.low", confirm="CLOSE")))
        self.assertEqual(other["conditions"]["invalidation"]["tf"], "1h")
        self.assertEqual(other["conditions"]["invalidation"]["value"], "48300")
        for bad in (dict(anchor="4h.high"), dict(anchor="1h.atr"),
                    dict(method="RANGE", opposite_anchor="15m.high")):
            self.assertEqual(self.send(p | bad)["issue"]["path"], "anchor")

    def test_response_format_echo_is_not_an_order_field(self):
        out = self.send(pullback(type="json_object"))
        self.assertEqual(out["status"], "PROPOSED")
        self.assertNotIn("type", out["proposal"])
        for extra in ({"type": "market"}, {"type": "json_object", "other": True}):
            self.assertEqual(self.send(pullback(**extra))["issue"]["reason"], "UNKNOWN_FIELD")

    def test_auto_scales_all_adds_at_the_worst_entry_without_moving_protection(self):
        plan = pullback(stop_mark_px="47500", structure_tf="4h", anchor="4h.low",
                        invalidation=dict(ref="4h.low", confirm="MARK"), limit_px="AUTO")
        result = self.send(plan)
        self.assertEqual(result["status"], "PROPOSED", result.get("issue"))
        self.assertEqual(result["sizing"]["reason"], "RISK_BUDGET")
        self.assertTrue(all(row["approved"] for row in result["quote"]["scenarios"]))
        effective = result["proposal"]
        self.assertEqual(effective["stop_mark_px"], "47500")
        self.assertEqual(effective["leverage"], plan["leverage"])
        self.assertLess(Decimal(effective["qty"]), Decimal(plan["qty"]))
        for old, new in zip(plan["adds"], effective["adds"], strict=True):
            self.assertLess(Decimal(new["qty"]), Decimal(old["qty"]))
            self.assertEqual(new["limit_px"], old["limit_px"])

    def test_retest_and_execution_options_are_independent_and_never_compound(self):
        path = dict(operator="<=", value="49420", ttl_ms=60000)
        plan = pullback(trigger=path, limit_px="AUTO")
        both = self.send(plan)["proposal"]
        self.assertEqual((both["trigger"]["value"], both["limit_px"]), ("49429", "49429"))
        only_limit = self.send(plan | dict(trigger=path | dict(retest="STRICT")))["proposal"]
        self.assertEqual((only_limit["trigger"]["value"], only_limit["limit_px"]), ("49420", "49429"))
        only_test = self.send(plan | dict(limit_px="49422", trigger=path | dict(retest="AUTO")))["proposal"]
        self.assertEqual((only_test["trigger"]["value"], only_test["limit_px"]), ("49422", "49422"))
        zone = dict(zone=["49420", "49460"], ttl_ms=60000)
        exact = self.send(plan | dict(trigger=zone))["proposal"]
        self.assertEqual((exact["trigger"], exact["limit_px"]), (zone, "49469"))
        for key, value in (("value", "49420.6"), ("retest", "ANY"), ("then", ["49000"])):
            self.assertEqual(self.send(plan | dict(trigger=path | {key: value}))["status"], "REJECTED")

    def test_auto_preview_cannot_expand_on_the_final_response(self):
        session = self.inputs.start()
        first = self.send(pullback(action="PREVIEW", limit_px="AUTO"), session)
        self.assertEqual(first["status"], "SUPPLEMENT")
        self.assertEqual(self.send(pullback(limit_px="49510"), session)["issue"]["reason"], "MANDATE_CHANGED")

    def test_only_integer_trigger_prices_are_translated_without_changing_the_path(self):
        for trigger in (dict(operator="<=", value=49420, then=[49490]),
                        dict(zone=[49400, 49450])):
            with self.subTest(trigger=trigger):
                reply = self.send(breakout(trigger=trigger | dict(ttl_ms=60000)))
                self.assertEqual(reply["status"], "PROPOSED")
                path = reply["proposal"]["trigger"]
                self.assertEqual(path, (dict(operator="<=", value="49420", then=["49490"])
                                        if "value" in trigger else dict(zone=["49400", "49450"]))
                                 | dict(ttl_ms=60000))
        base = dict(operator="<=", value="49420", ttl_ms=60000)
        for trigger, field in ((base | dict(value=True), "value"),
                               (base | dict(then=["49420"]), "then"),
                               (base | dict(then=["49421.5"]), "then.0"),
                               (base | dict(min_flow_pct=101), "min_flow_pct"),
                               (dict(zone=[49450, 49400], ttl_ms=60000), "zone")):
            with self.subTest(trigger=trigger):
                reply = self.send(breakout(trigger=trigger))
                self.assertEqual(reply["status"], "REJECTED")
                self.assertEqual(reply["issue"]["path"], "trigger." + field)
        self.assertEqual(self.send(pullback(execution="GTC", rest_ttl_ms=60000))["status"], "PROPOSED")
        alo = pullback(execution="ALO", rest_ttl_ms=60000)
        self.assertEqual(self.send(alo)["issue"]["reason"], "POST_ONLY_WOULD_TAKE")
        self.assertEqual(self.send(alo | dict(limit_px="49498"))["status"], "PROPOSED")
        crossed = pullback(qty="0.01", limit_px="50400", targets=[
            dict(execution="IOC", limit_px="51000", share_bps=10000)],
            invalidation=dict(ref="1h.high", confirm="MARK"), adds=[], no_add_reason="风险")
        self.assertEqual(self.send(crossed)["issue"]["reason"], "ALREADY_INVALID")

    def test_replay_has_identical_request_id_and_quote_and_keeps_the_active_root(self):
        inputs = replace(self.inputs, texts=Texts.read(trader=self.strategy, saved_style="测试版有效准则"))
        audits = []
        for _ in range(2):
            s = inputs.start()
            text = canonical(s.request())
            for word in ("测试版有效准则", "1h.low", "PULLBACK", "BREAKOUT", "RANGE", "PREVIEW"):
                self.assertIn(word, text)
            self.assertNotIn("next_min", text)
            self.assertNotIn("1m=", text)
            self.send(pullback(action="PREVIEW"), s, inputs)
            self.assertEqual(self.send(pullback(), s, inputs)["status"], "PROPOSED")
            audits.append(s.audit)
        self.assertEqual(audits[0], audits[1])
        self.assertEqual(audits[0]["frame"]["model_version"], "rev1")

    def test_stale_book_cannot_expose_entry_or_trigger(self):
        market = deepcopy(self.market)
        market["execution"]["executable"] = False
        inputs = replace(self.inputs, market=market)
        s = inputs.start()
        self.assertEqual(s.audit["frame"]["actions"], ["WAIT"])
        self.assertNotIn("trigger对象", s.request()[0]["content"])
        self.assertEqual(self.send(pullback(), s, inputs)["issue"]["reason"], "ACTION_UNAVAILABLE")

    def test_bad_wire_or_wrong_identity_is_terminal(self):
        for raw in ('{"action":"OPEN","action":"WAIT"}', '[]', '{"qty":0.1}', '{"id":"foreign"}',
                    '{"action":"OPEN","qty":NaN}', "not json"):
            s = self.inputs.start()
            self.assertEqual(s.submit(raw, self.inputs)["status"], "REJECTED")
            with self.assertRaisesRegex(ValueError, "PLANNING_CLOSED"):
                s.request()

    def test_capacity_examples_are_hypothetical_and_tied_to_current_anchors(self):
        s = self.inputs.start()
        examples = {r["ref"]: r for r in s.audit["frame"]["capacity"]}
        self.assertLess(Decimal(examples["1h.low"]["qty"]), Decimal(examples["15m.low"]["qty"]))
        self.assertEqual(examples["1h.low"]["direction"], "LONG")
        self.assertEqual(examples["1h.high"]["direction"], "SHORT")
        self.assertLessEqual(Decimal(examples["1h.high"]["qty"]) * 50300, 5000)
        self.assertIn("1h.low≤", s.request()[-1]["content"])
        self.assertEqual(self.send(pullback(leverage=7), s)["proposal"]["leverage"], 7)

    def test_guard_and_dedicated_exit_cover_only_their_own_amounts(self):
        p = pullback()
        p["adds"][0]["targets"] = [dict(limit_px="49400", share_bps=10000, execution="IOC")]
        result = self.send(p)
        self.assertEqual(result["status"], "PROPOSED", result)
        conditions = result["conditions"]
        self.assertEqual(conditions["invalidation"],
                         dict(metric="MARK", operator="<=", source="hl", value="48300"))
        self.assertEqual(conditions["horizon"]["from_event"], "FIRST_FILL")
        self.assertIn("REDUCTION", conditions["adds"][0]["cancel_on"])
        sizes = result["quote"]["scenarios"][-1]["target_qty"]
        self.assertEqual(list(map(Decimal, sizes)), [Decimal("0.052"), Decimal("0.006")])
        p["adds"][0]["targets"][0]["limit_px"] = "49100"
        self.assertEqual(self.send(p)["issue"]["path"], "adds.0.targets.0.limit_px")
        del p["adds"][0]["targets"]
        self.assertEqual(self.send(p)["issue"]["path"], "adds.0.targets")

    def test_trend_add_requires_confirmed_improvement_before_increasing(self):
        leg = dict(kind="TREND", at_px="50000", limit_px="50100", qty="0.006",
                   stop_mark_px="49800", execution="IOC", ttl_ms=600000, targets="SHARED")
        result = self.send(pullback(adds=[leg]))
        self.assertEqual(result["status"], "PROPOSED", result)
        guard, = result["conditions"]["adds"]
        self.assertEqual(guard["protection"], "TIGHTEN_CONFIRMED")
        self.assertEqual(guard["value"], "50000")
        for change in (dict(stop_mark_px="48300"), dict(at_px="50101"), dict(execution="GTC")):
            self.assertEqual(self.send(pullback(adds=[leg | change]))["status"], "REJECTED")
        self.assertEqual(self.send(pullback(adds=[leg, pullback()["adds"][0]]))["issue"]["reason"],
                         "INVALID_ADD_KIND")

    def test_bad_repair_cannot_gain_a_third_response(self):
        original = pullback()
        del original["invalidation"]["ref"]
        s = self.inputs.start()
        self.assertEqual(self.send(original, s)["status"], "SUPPLEMENT")
        self.assertEqual(self.send(original, s)["status"], "REJECTED")
        with self.assertRaisesRegex(ValueError, "PLANNING_CLOSED"):
            self.send(pullback(), s)

    def test_funding_known_and_unknown_are_separate_in_cost_and_audit(self):
        hl = self.market["venues"]["hl"]
        hl["context"]["funding"] = "0.0002"
        for status, expected in (("stale", None), ("ok", "0.0002")):
            hl["health"]["funding"]["status"] = status
            s = self.inputs.start()
            trial = self.send(pullback(), s)["quote"]
            self.assertEqual(trial["assumptions"]["funding_rate_hourly"], expected)
            self.assertEqual(trial["scenarios"][0]["funding_usd"] is None, expected is None)

    def test_legacy_same_side_retry_leverage_stays_bound(self):
        from fly.decision.proposal import validate
        frame = self.inputs.start().audit["frame"]
        frame["retry"] = dict(direction="LONG", leverage=5)
        plan = pullback(id=frame["id"])
        validate(plan, frame, self.db.state, self.market)
        with self.assertRaisesRegex(ValueError, "RETRY_LEVERAGE_LOCKED"):
            validate(plan | dict(leverage=10), frame, self.db.state, self.market)

    def test_no_fabricated_basis_during_warmup(self):
        cold = replace(self.inputs, market=self.actor.market.snapshot(self.actor.state.now))
        session = cold.start()
        self.assertEqual(session.audit["frame"]["actions"], ["WAIT"])
        self.assertFalse(session.audit["frame"]["capacity"])
        self.assertIn("缺已收小时方向锚点", session.request()[-1]["content"])
        answer = self.send(dict(action="WAIT", why="缺小时线"), session, cold)
        self.assertEqual((answer["status"], answer["intent"]), ("WAIT", "RESTRICTED"))
