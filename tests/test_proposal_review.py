"""End-to-end proposal evidence from verified paper history, no external calls."""

import json
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.decision.prompt import ROOT_PROMPT_HEADER
from fly.market.model import digest
from fly.model import Event
from fly.review.brief import window
from fly.review.history import prepare
from fly.review.prompt import render
from fly.store import Store
from tests.test_planning import decline
from tests.test_mandate import T, admitted, book, breakout, pullback


def dispatch(key, batch=1):
    root = ROOT_PROMPT_HEADER + "验证计划执行"
    messages = [dict(role="system", content="结构化计划"), dict(role="user", content=root)]
    snap = digest([key, batch])
    frame = dict(messages=messages, template_hash=digest(messages[0]["content"]),
                 style_hash=digest(root), message_hash=digest(messages), proposal_id=key,
                 snapshot_hash=snap, cut=dict(batch=batch), held=False, actions=["WAIT", "OPEN"],
                 config_version=1, session="test", account_version=0, body_tokens=1, id=snap)
    return dict(frame=frame, model="paper-stub", request_id="d-" + snap)


def answer(request, status, outcome, time=T):
    action = "WAIT" if status in ("SUPPLEMENT", "WAIT") else "OPEN"
    return dict(result=dict(command_id=request["request_id"], action=action, outcome=outcome,
                            snapshot_ms=time, model=request["model"],
                            notes=dict(why="核对入场条件", planning_status=status)))


def checkpoint(log):
    def capture(state, records):
        return dict(sources="live", recorder=dict(session="test"), runtime=dict(trader="aggressive"),
                    rounds={}, now=state.now), log
    return capture


class ProposalReviewTests(TestCase):
    def start(self, plan=None, *, depth="1", authorized=True):
        original, command = admitted(self, compact=True, plan=plan or pullback(), depth=depth)
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(Store(self.root / "paper.sqlite", compact=True))
        self.key = command["decision_id"]
        self.request = dispatch(self.key)
        self.db.apply_group(next(original.history()), stage=checkpoint(self.request))
        if authorized:
            self.step("Command", command, log=answer(self.request, "PROPOSED", "APPROVED"))

    def step(self, kind="Clock", payload=None, *, delta=1, log=None):
        n = self.db.state.seq + 1
        event = Event("e" + str(n), n, self.db.state.now + delta, kind, payload or {})
        return self.db.apply_group([event], stage=checkpoint(log or {}))

    def trade(self, price, flow=None):
        payload = dict(coin="BTC", tid=f"tick{self.db.state.seq}", block_time=self.db.state.now + 1,
                       aggressor="BUY", qty="0.1", px=price)
        if flow:
            payload["flow5"] = flow
        self.step("Trade", payload)

    def brief(self, start=T):
        return window(self.db, preview=True, start_ms=start)

    def test_supplement_does_not_count_as_a_wait_or_order(self):
        self.start(authorized=False)
        second = dispatch(self.key, 2)
        self.step(log=second | answer(self.request, "SUPPLEMENT", "ACCEPTED"))
        self.step(log=answer(second, "WAIT", "ACCEPTED", T + 1))
        report = self.brief()
        stats = report["stats"]
        self.assertEqual(stats["planning"]["requests"], 2)
        self.assertEqual(stats["planning"]["supplements"], 1)
        self.assertEqual(stats["wait_flat"], 1)
        self.assertEqual(report["opportunities"]["wait_entry_allowed"], 1)
        self.assertEqual(stats["activity"]["orders"], 0)
        self.assertIn("实际成交0笔", report["activity_summary"])
        self.step()
        prepared = prepare(self.root, start_ms=T, end_ms=self.db.state.now)
        self.assertIsNone(prepared["skip"])
        self.assertIn("零或少成交", prepared["request"]["messages"][0]["content"])

    def test_full_window_survives_a_hundred_row_display_limit(self):
        self.start(authorized=False)
        current = self.request
        for i in range(110):
            response = answer(current, "WAIT", "ACCEPTED", T + i)
            response["result"]["notes"]["why"] = f"第{i}次未达到条件"
            if i < 109:
                current = dispatch("proposal-" + digest(i)[:24], i + 2)
                response.update(current)
            self.step(log=response)
        report = self.brief()
        request = render(report)
        body = json.loads(request["messages"][1]["content"])
        self.assertEqual(body["stats"]["planning"]["waits"], 110)
        self.assertEqual(body["stats"]["activity"]["fills"], 0)
        self.assertEqual(body["omitted"]["waits"] + len(body["waits"]), 110)
        self.assertGreater(body["omitted"]["waits"], 0)

    def test_provider_and_paper_command_ids_are_distinct_and_only_real_fills_count(self):
        self.start(depth="0.02")
        self.assertEqual(self.brief()["stats"]["activity"]["open_filled"], 0)
        self.step(delta=101)
        report = self.brief()
        row, = report["rounds"]
        plan, = report["plan_cases"]
        self.assertEqual(plan["status"], "PARTIAL")
        self.assertEqual(report["stats"]["activity"]["open_filled"], 1)
        self.assertEqual(plan["revision"], 2)
        self.assertTrue(plan["revoked"])
        self.assertTrue(all(leg["status"] == "NOT_SUBMITTED" for leg in plan["adds"]))
        self.assertEqual(D(row["entry_context"]["entry_btc"]), D(".02"))
        self.assertEqual(row["entry_context"]["horizon_min"], 240)
        self.assertEqual(row["style_hash"], report["style_hash"])
        self.assertEqual(row["entry_why"], pullback()["why"])
        body = json.loads(render(report)["messages"][1]["content"])
        self.assertEqual(body["plan_cases"][0]["method"], "PULLBACK")

    def test_waiting_for_confirmation_then_triggered_does_not_require_another_decision(self):
        self.start(breakout())
        self.trade("49420")
        self.trade("49490")
        before = self.brief()
        case, = before["plan_cases"]
        self.assertEqual(case["status"], "AWAITING_TRIGGER")
        self.assertEqual(case["missed"], ["FLOW_UNAVAILABLE"])
        self.trade("49491", ["6", "4"])
        self.step("Book", book(1, "49498", "49500")[2])
        self.step(delta=101)
        stats = self.brief()["stats"]
        self.assertEqual(stats["planning"]["entry_status"], {"FILLED": 1})
        self.assertEqual(stats["planning"]["triggered"], 1)
        self.assertEqual(stats["decisions"], 1)
        self.assertEqual(stats["activity"]["fills"], 1)
        self.assertEqual(before["stats"], window(self.db, start_ms=T, end_ms=T + 4)["stats"])
        carry = self.brief(T + 5)["stats"]["planning"]
        self.assertEqual(carry["carried"], 1)
        self.assertEqual(carry["triggered"], 0)
        self.assertEqual(carry["missed"], {})

    def test_cross_window_exit_keeps_its_entry_without_claiming_a_second_open(self):
        self.start()
        self.step(delta=201)
        at = self.db.state.now + 1
        self.step("Control", dict(action="PAUSE"))
        self.step(delta=31)
        self.step("Book", book(1, "48299", "48300")[2])
        self.step("Mark", dict(mark="48300"))
        self.step(delta=101)
        report = self.brief(at)
        row, = report["rounds"]
        self.assertTrue(row["cross_window"])
        self.assertEqual(row["entry_context"]["method"], "PULLBACK")
        stats = report["stats"]
        self.assertEqual(stats["activity"]["opened"], 0)
        self.assertEqual(stats["activity"]["ledger_closed"], 1)
        self.assertEqual(stats["planning"]["carried"], 1)
        self.assertEqual(stats["planning"]["new"], 0)
        self.assertEqual(stats["planning"]["by_method"]["PULLBACK/≥1h"]["comparable"], 0)
        self.assertEqual(stats["ledger"]["closed"], 1)
        self.assertTrue(self.db.verify())

    def test_gap_preserves_execution_and_excludes_return(self):
        self.start()
        self.step(delta=201)
        self.step("Gap", dict(stream="Mark", active=True))
        self.step("Gap", dict(stream="Mark", active=False))
        self.step("Book", book(1, "48299", "48300")[2])
        self.step("Mark", dict(mark="48300"))
        self.step(delta=101)
        report = self.brief()
        body = json.loads(render(report)["messages"][1]["content"])
        stats = body["stats"]
        self.assertEqual(stats["activity"]["fills"], 2)
        self.assertEqual(stats["activity"]["filled_orders"], 2)
        self.assertEqual(stats["activity"]["excluded_closed"], 1)
        self.assertEqual(stats["ledger"]["closed"], 1)
        self.assertEqual(stats["closed"], 0)
        self.assertEqual(stats["planning"]["by_method"]["PULLBACK/≥1h"]["comparable"], 0)
        self.assertIn("实际成交2笔", body["activity_summary"])
        self.assertNotIn("return_pct", report["plan_cases"][0])

    def test_leg_effects_use_the_stop_and_cost_at_fill_time(self):
        self.start()
        self.step(delta=201)
        self.step("Book", book(2, "49200", "49202")[2])
        self.step("Mark", dict(mark="49200"))
        self.step("Trade", dict(tid="sell", coin="BTC", block_time=self.db.state.now + 1,
                                aggressor="SELL", qty="0.1", px="49199"))
        self.step("Book", book(3, "49199", "49201")[2])
        self.step(delta=101)
        report = self.brief()
        case, = report["plan_cases"]
        self.assertEqual(case["protection_delay_ms"], 0)
        self.assertEqual(report["stats"]["planning"]["max_protection_delay_ms"], 0)
        change = case["adds"][0]["window_effect"]
        self.assertEqual(D(change["before"]["avg"]), 49500)
        self.assertEqual(D(change["after"]["avg"]), self.db.state.account.entry_px)
        self.assertEqual(D(change["before"]["gross_to_stop_usd"]), 48)
        self.assertEqual(D(change["after"]["gross_to_stop_usd"]), D("53.4"))
        self.assertEqual(report["stats"]["planning"]["adds"], {"FILLED": 1, "WORKING": 2})
        self.assertEqual(report["stats"]["activity"]["open_filled"], 1)

    def test_gtc_remainder_finishes_as_one_entry_and_two_filled_orders(self):
        self.start(pullback(execution="GTC", rest_ttl_ms=60000), depth="0.02")
        self.step(delta=201)
        due = self.db.state.plan.started_ms + 30000
        while self.db.state.now + 3002 < due:
            self.step("Mark", dict(mark="49499"), delta=3000)
            self.step("Book", book(self.db.state.seq, "49498", "49500")[2])
        self.step("Book", book(1010, "49499", "49500")[2])
        self.step(delta=due + 131 - self.db.state.now)
        report = self.brief()
        case, = report["plan_cases"]
        self.assertEqual(case["status"], "FILLED")
        self.assertEqual(D(case["filled_btc"]), D(".04"))
        self.assertEqual(D(case["completion"]["filled_btc"]), D(".02"))
        self.assertEqual(report["stats"]["activity"]["filled_orders"], 2)
        self.assertEqual(report["stats"]["activity"]["opened"], 1)
        self.assertEqual(report["stats"]["activity"]["open_filled"], 1)

    def test_triggered_without_liquidity_and_expiry_are_different(self):
        self.start(breakout())
        self.trade("49420")
        self.trade("49491", ["8", "2"])
        self.step("Book", book(1, "49579", "49580")[2])
        self.step(delta=1200)
        case, = self.brief()["plan_cases"]
        self.assertEqual((case["status"], case["reason"]), ("TRIGGERED_UNFILLED", "IOC_REMAINDER"))
        self.start(pullback(execution="GTC", limit_px="49450", rest_ttl_ms=1000))
        self.step(delta=1101)
        self.step(delta=32)
        self.step()
        # Authorisation precedes the cut. The failed execution still deserves review.
        prepared = prepare(self.root, start_ms=T + 10, end_ms=self.db.state.now)
        self.assertIsNone(prepared["skip"])
        self.assertEqual(prepared["brief"]["stats"]["activity"]["fills"], 0)
        body = json.loads(prepared["request"]["messages"][1]["content"])
        self.assertEqual(body["plan_cases"][0]["status"], "EXPIRED")

    def test_supplement_and_failed_review_costs_are_not_assigned_to_another_style(self):
        from fly.models.budget import Budget
        from tests.test_model_budget import claim, bill

        self.start()
        self.step(delta=101)
        db = self.root / "costs.sqlite"
        with Budget(db) as costs:
            for i, purpose in enumerate(("PLAN", "SUPPLEMENT", "REVIEW", "PLAN", "REVIEW")):
                label = dict(session="test", trader="conservative" if i == 3 else "aggressive",
                             purpose=purpose, attempt=2 if i == 1 else 1)
                claim(costs, str(i), now=T + (i if i < 4 else 102), daily_limit=None, attribution=label)
                bill(costs, str(i), status="INVALID_REPLY" if i == 2 else "CANDIDATE")
            billing = db, costs.identity
        prepared = prepare(self.root, start_ms=T, end_ms=T + 102, billing=billing)
        usage = prepared["brief"]["model_usage"]
        self.assertEqual(usage["requests"], 3)
        self.assertEqual(usage["failed"], 1)
        self.assertEqual(usage["retries"], 1)
        self.assertEqual(usage["input_tokens"], 3000)
        body = json.loads(prepared["request"]["messages"][1]["content"])
        self.assertEqual(body["model_usage"]["currencies"], usage["currencies"])


class ActorReviewTests(TestCase):
    def setUp(self):
        # Reuse the live actor's isolated fixture. Request ids, proposal seals
        # and stored outcomes are all generated by the actual dispatch path.
        from tests.test_plan_schedule import PlanSessionTests

        self.session = app = PlanSessionTests()
        self.addCleanup(app.doCleanups)
        app.setUp()
        self.root = Path(app.db.db.execute("PRAGMA database_list").fetchone()[2]).parent

    def report(self, end):
        from fly.models.catalog import load
        from fly.review.model import _validate, review_profile

        app = self.session
        app.actor.close(T + end)
        prepared = prepare(self.root, start_ms=T, end_ms=T + end)
        self.assertIsNone(prepared["skip"])
        request = prepared["request"]
        profile = review_profile(load()[1]["deepseek"])
        self.assertEqual(_validate(request, profile, ())[0], "review-" + request["id"])
        self.assertTrue(app.db.verify())
        return prepared["brief"], json.loads(request["messages"][1]["content"])

    def test_real_actor_entry_and_first_hold_match_supplement_and_actual_order(self):
        app = self.session
        app.answer(10, **pullback(action="PREVIEW"))
        app.answer(20, **pullback())
        app.actor.pulse(T + 2000)
        app.worker.answer("WAIT", why="结构仍成立", review="观察放量", plan_state="valid")
        app.actor.pulse(T + 2020)
        app.actor.pulse(T + 2021)
        brief, body = self.report(2022)
        self.assertEqual([c["attribution"]["purpose"] for c in app.calls], ["PLAN", "SUPPLEMENT", "HOLD"])
        case, = brief["plan_cases"]
        row, = brief["rounds"]
        self.assertEqual(case["command_id"], "d-" + app.calls[1]["snapshot_hash"])
        self.assertEqual(row["entry_command_id"], case["command_id"])
        self.assertIn("first_used_pct", row["entry_context"])
        self.assertEqual(row["style_hash"], brief["style_hash"])
        self.assertEqual(body["stats"]["activity"]["open_filled"], 1)
        self.assertEqual(body["stats"]["planning"]["supplements"], 1)
        self.assertEqual(body["stats"]["planning"]["entry_status"], {"FILLED": 1})
        self.assertEqual(body["stats"]["planning"]["intents"], {"IMMEDIATE": 1})
        self.assertEqual(body["stats"]["wait_flat"], 0)
        self.assertEqual(body["stats"]["wait_held"], 1)
        self.assertEqual(body["stats"]["adoption"]["foreign_rounds"], 0)

    def test_real_actor_declines_after_trial_without_paper_command(self):
        app = self.session
        app.answer(10, **pullback(qty="0.5"))
        app.answer(20, **decline("首仓风险过高"))
        brief, body = self.report(21)
        self.assertEqual(len(app.calls), 2)
        self.assertFalse(any(e.kind == "Command" for group in app.db.history() for e in group))
        self.assertNotIn("plan_cases", brief)
        counts = body["stats"]["planning"]
        # Auto-fitting the first notional must not bypass the full-plan loss check.
        self.assertEqual(counts["draft_issues"], {"RISK_BUDGET": 1})
        self.assertEqual(counts["declined_after_trial"], 1)
        self.assertEqual(counts["intents"], {"PASS": 1})
        self.assertEqual(counts["blockers"], {"RISK": 1})
        self.assertEqual(body["entry_cases"][0]["declined"]["change"], decline()["change"])
        self.assertEqual(body["stats"]["wait_flat"], 1)
        self.assertEqual(body["stats"]["activity"]["fills"], 0)
        self.assertIn("实际成交0笔", body["activity_summary"])

    def test_revoked_conditional_is_not_a_pass_or_a_fill(self):
        app = self.session
        app.answer(10, **breakout())
        app.tick(300, 49420)
        app.tick(60_000, 49425)
        self.assertEqual(len(app.calls), 1)
        _, body = self.report(60_010)
        stats = body["stats"]["planning"]
        self.assertEqual(stats["intents"], {"CONDITIONAL": 1})
        self.assertEqual(stats["waits"], 0)
        case, = body["plan_cases"]
        self.assertEqual(case["trigger_step"], 1)
        self.assertIn("Book", case["gap_streams"])
        self.assertEqual(D(case["filled_btc"]), 0)

    def test_real_close_uses_net_round_return_and_does_not_duplicate_a_merged_wait(self):
        app = self.session
        app.open()
        app.tick(1500, 50299)
        app.tp(1600)
        app.tick(1800, 50301)
        app.answer(1900, action="WAIT", intent="NO_SETUP", why="尚无独立回踩")
        brief, body = self.report(2100)
        self.assertEqual([c["attribution"]["purpose"] for c in app.calls], ["PLAN", "HOLD", "CLOSE"])
        case, = brief["plan_cases"]
        self.assertEqual(case["exit_reason"], "TP")
        self.assertEqual(body["stats"]["ledger"]["closed"], 1)
        self.assertEqual(body["stats"]["wait_flat"], 1)
        bucket = body["stats"]["planning"]["by_method"]["PULLBACK/≥1h"]
        self.assertEqual(bucket["comparable"], 1)
        self.assertIsNone(bucket["pf"])
        self.assertEqual(D(bucket["mean_return_pct"]), D("0.616144"))

    def test_continuation_is_linked_to_the_original_horizon(self):
        app = self.session
        proposal = breakout(horizon_min=5)
        proposal.pop("trigger")
        app.open(**proposal)
        for i in range(3000, 300001, 3000):
            app.tick(i)
        app.actor.pulse(T + 300200)
        app.worker.answer("WAIT", plan_state="valid", why="收盘守住支撑", continuation=dict(
            evidence="5m.close", invalidation="5m.low", minutes=1))
        app.actor.pulse(T + 300250)
        app.actor.pulse(T + 300251)
        brief, body = self.report(300252)
        self.assertEqual(brief["stats"]["planning"]["continuations"], 1)
        case, = body["plan_cases"]
        self.assertEqual(case["horizon_min"], 5)
        self.assertEqual(case["last_continuation"]["evidence"], "5m.close")
        self.assertEqual(case["last_continuation"]["minutes"], 1)
