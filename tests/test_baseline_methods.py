"""The same frozen market and exit permissions, with only corroboration varied."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.decision.context import Texts
from fly.decision.planning import Inputs
from fly.market.model import canonical
from fly.models import gateway
from fly.runtime.session import LiveSession
from fly.runtime.worker import Completion
from fly.store import Store
from fly.strategies import payload
from tests import test_plan_schedule as schedule
from tests.market.test_paper import T
from tests.test_planning import decline, pullback
from tests.test_runtime_session import Controlled


def support(method="RANGE", ref="1h.high"):
    return dict(method=method, ref=ref, effect="区间上沿提供阻力反证")


class BaselineMethodTests(TestCase):
    def trial(self, group):
        # Reuse the schedule suite's controlled worker and closed windows.
        case = schedule.PlanSessionTests()
        self.addCleanup(case.doCleanups)
        path = Path(self.enterContext(TemporaryDirectory())) / "paper.sqlite"
        case.db = self.enterContext(Store(path, compact=True))
        case.start(0)
        case.actor.plan_run.set_baseline(group)
        case.tick(0)
        return case

    def inputs(self):
        case = self.trial("A")
        self.addCleanup(case.actor.close, T + 2)
        return Inputs(case.db, case.actor.market.snapshot(case.actor.state.now),
                      Texts.read(trader="aggressive"), "mock", "v1", baseline="A")

    @staticmethod
    def send(inputs, session=None, **changes):
        session = session or inputs.start()
        proposal = pullback(on_horizon="EXIT") | changes
        return session.submit(canonical(dict(id=session.id, **proposal)), inputs)

    def test_comparison_binds_group_but_keeps_risk_actions_and_quotes(self):
        one = self.inputs()
        two = replace(one, baseline="B")
        a, b = one.start(), two.start()
        self.assertNotEqual(a.id, b.id)
        left, right = a.audit["frame"], b.audit["frame"]
        for key in ("decision_cut", "actions", "evidence", "capacity", "root_version", "market_hash", "config"):
            self.assertEqual(left[key], right[key])
        self.assertIn("仅按主方法", a.request()[0]["content"])
        self.assertIn("可选supporting_methods", b.request()[0]["content"])
        for session in (a, b):
            for forbidden in ("management_event", "TREND", "波浪"):
                self.assertNotIn(forbidden, session.request()[0]["content"])
        pa = self.send(one, a)
        pb = self.send(two, b, supporting_methods=[support()])
        self.assertEqual((pa["status"], pb["status"]), ("PROPOSED", "PROPOSED"))
        self.assertEqual(pa["quote"], pb["quote"])
        self.assertEqual(pa["conditions"], pb["conditions"])
        self.assertEqual(self.send(two, one.start())["issue"]["reason"], "PLANNING_CONTEXT_CHANGED")
        self.assertEqual(self.send(one, supporting_methods=[support()])["issue"]["reason"],
                         "SINGLE_METHOD_ONLY")

    def test_duplicate_or_invented_evidence_cannot_count_as_support(self):
        two = replace(self.inputs(), baseline="B")
        for refs, reason in (
            ([support("PULLBACK")], "INVALID_SUPPORT"),
            ([support(), support(ref="5m.high")], "INVALID_SUPPORT"),
            ([support(ref="1h.low")], "DUPLICATE_SUPPORT"),
            ([support(ref="4h.close")], "DUPLICATE_SUPPORT"),
            ([support(), support("BREAKOUT")], "DUPLICATE_SUPPORT"),
            ([support(ref="wave.P2")], "STRUCTURE_EVIDENCE_REQUIRED"),
        ):
            with self.subTest(refs=refs):
                result = self.send(two, supporting_methods=refs)
                self.assertEqual(result["status"], "REJECTED")
                self.assertEqual(result["issue"]["reason"], reason)
        self.assertEqual(self.send(two, supporting_methods=[
            support(), support("BREAKOUT", "5m.high")])["status"], "PROPOSED")

    def test_dynamic_management_requires_a_separate_experiment(self):
        one = self.inputs()
        with self.assertRaisesRegex(ValueError, "INVALID_BASELINE"):
            replace(one, baseline="E").start()
        trend = dict(kind="TREND", at_px="49700", stop_mark_px="49500", qty="0.001",
                     limit_px="49720", execution="IOC", ttl_ms=300000, targets="SHARED")
        for group in ("A", "B", "C"):
            for change in (dict(on_horizon="REVIEW"), dict(adds=[trend]),
                           dict(management_event=dict(ref="4h.high", operator=">=", choice="PROTECT_OR_HOLD"))):
                with self.subTest(group=group, change=change):
                    result = self.send(replace(one, baseline=group), **change)
                    self.assertEqual(result["status"], "REJECTED")
                    self.assertEqual(result["issue"]["reason"], "BASELINE_FIXED_MANAGEMENT")

    def test_wait_after_preview_does_not_create_an_order_or_trigger(self):
        for group in ("A", "B"):
            case = self.trial(group)
            fields = dict(supporting_methods=[support()]) if group == "B" else {}
            case.answer(10, **pullback(action="PREVIEW", on_horizon="EXIT", **fields))
            case.answer(20, **decline("没有合适的入场"))
            case.tick(500, 49400)
            self.assertEqual([row["baseline"] for row in case.calls], [group, group])
            self.assertIsNone(case.actor.state.plan)
            self.assertFalse(case.actor.state.orders)
            self.assertFalse(case.actor.state.fills)
            case.actor.close(T + 505)
            self.assertTrue(case.db.verify())

    def test_both_groups_fill_without_wave_and_use_the_same_management_permissions(self):
        for group in ("A", "B", "C"):
            case = self.trial(group)
            fields = dict(supporting_methods=[support()]) if group in ("B", "C") else {}
            case.open(on_horizon="EXIT", **fields)
            self.assertEqual(case.actor.state.plan.mandate["context"]["baseline"], group)
            self.assertEqual(case.calls[-1]["baseline"], group)
            self.assertEqual(case.calls[-1]["actions"], ["WAIT", "CLOSE"])
            self.assertNotIn("range_plan", case.calls[-1])
            self.assertEqual(len(case.actor.state.fills), 1)
            case.actor.close(T + 1302)
            self.assertTrue(case.db.verify())

    def test_group_cannot_change_or_resume_with_a_paid_worker(self):
        case = self.trial("B")
        with self.assertRaisesRegex(ValueError, "BASELINE_LOCKED"):
            case.actor.plan_run.set_baseline("A")
        with self.assertRaisesRegex(ValueError, "BASELINE_LOCKED"):
            case.actor.handover(Controlled(case.db), model="other", timeout_ms=16000,
                                binding={}, revision=1, now=T + 2)
        case.actor.close(T + 5)
        before = case.db.last_batch
        with self.assertRaisesRegex(ValueError, "OFFLINE_BASELINE_ONLY"):
            LiveSession(case.db, Controlled(case.db), start_ms=T + 100, resume=True,
                        payload=payload("aggressive"), model="other")
        self.assertEqual(case.db.last_batch, before)
        case.start(150)
        self.assertEqual(case.actor.plan_run.clock.baseline, "B")
        case.actor.close(T + 155)

    def test_support_alone_cannot_unlock_an_immediate_repeat_entry(self):
        case = self.trial("B")
        case.open(on_horizon="EXIT")
        # Only the corroborating 5m candle will have closed since entry.
        for ms in range(3000, 300001, 3000):
            case.tick(ms)
        case.tick(300500, 50299)
        case.tp(300600)
        case.tick(300800, 50301)
        request = case.calls[-1]
        self.assertEqual(request["attribution"]["purpose"], "CLOSE")
        plan = pullback(on_horizon="EXIT", supporting_methods=[support(ref="5m.high")])
        body = canonical(dict(id=request["proposal_id"], **plan))
        choice = dict(finish_reason="stop", message=dict(role="assistant", content=body))
        case.worker.ready = Completion(gateway._validate(request), "CANDIDATE", choice)
        case.actor.pulse(T + 300900)
        case.actor.pulse(T + 300901)
        self.assertEqual(case.actor.log["result"]["reason"], "REENTRY_EVIDENCE_MISSING")
        self.assertIsNone(case.actor.state.plan)
        case.actor.close(T + 300910)
        self.assertTrue(case.db.verify())
