"""Plan validity is a round-scoped risk permission, independent of order status."""

from decimal import Decimal as D
from unittest import TestCase
from unittest.mock import patch

from fly.decision.ledger import order_refs, project
from fly.decision.protocol import permissions
from fly.execution_plan import increases
from fly.model import validate_command
from fly.store import _pack, _unpack
from tests import test_execution_plan, test_full_exit_protocol
from tests.test_ai_exit import request
from tests.test_controls import send
from tests.test_decision_protocol import reply
from tests.test_dynamic_add import open_round
from tests.test_execution_plan import manage, price, replace, targets


class PlanValidityTests(TestCase):
    def simulate(self, *rows, **kwargs):
        case = test_execution_plan.ManagementTests()
        self.addCleanup(case.doCleanups)
        state = case.run_plan(*rows, **kwargs)
        self.results, self.cuts = case.results, case.cuts
        return state

    def test_explicit_conflict_rejects_risk_and_revokes_older_increases(self):
        ladder = dict(lo="47600", hi="47800", count=3, qty="0.003", execution="GTC",
                      rest_ttl_ms=5000, mode="APPEND")
        for validity in ("invalid", "unknown"):
            for conflict in (
                reply(600, "ADD", held=True, plan_state=validity, **price(47800)),
                reply(600, "ADD", held=True, plan_state=validity, legs=ladder),
                manage(600, plan_state=validity, add=dict(ladder, mode="REPLACE", targets=["o2"])),
                manage(600, plan_state=validity, add=[price(47800)]),
                manage(600, plan_state=validity, replace=[replace("o2", 47800)]),
            ):
                with self.subTest(conflict=conflict):
                    state = self.simulate(manage(add=[price(47900)]), conflict)
                    self.assertEqual(self.results[1]["outcome"], "APPROVED")
                    self.assertEqual(self.results[-1]["reason"], "PLAN_" + validity.upper())
                    self.assertFalse(state.live())
                    self.assertEqual(state.plan.validity, validity)
                    self.assertEqual(state.account.qty, D("0.01"))
                    self.assertEqual(state.plan.stop, 47500)
                    self.assertEqual(state.plan.validity_command_id, self.results[-1]["command_id"])

    def test_invalid_or_stale_safety_command_cannot_affect_a_different_cut(self):
        s = open_round()
        cmd = dict(command_id="guard", decision_id="d", snapshot_id="s", plan_id=s.plan.plan_id,
                   plan_state="invalid", action="ADD", revoke_only=True,
                   account_version=s.version, config_version=s.config_version, valid_until_ms=s.now + 200)
        self.assertFalse(increases(cmd, s))
        for change in (dict(plan_state="valid"), dict(action="REDUCE"), dict(qty="1"),
                       dict(revoke_only=1), dict(plan_state="unrecognized")):
            with self.assertRaises(ValueError):
                validate_command(cmd | change)
        for change, reason in ((dict(plan_id="older"), "PLAN_MISMATCH"),
                               (dict(account_version=s.version - 1), "STALE_DECISION"),
                               (dict(config_version=0), "STALE_DECISION"),
                               (dict(valid_until_ms=s.now), "EXPIRED")):
            after, log = send(s, "Command", cmd | change)
            self.assertEqual(log[-1]["reason"], reason)
            self.assertEqual(after.plan, s.plan)

    def test_live_session_keeps_refusal_and_freeze_in_same_commit(self):
        case = test_full_exit_protocol.FullExitTests()
        self.addCleanup(case.doCleanups)
        case.start()
        case.model.answer("ADD", held=True, plan_state="invalid", **price(47800))
        case.at(120)
        case.at(121)
        result = case.actor.log["result"]
        self.assertEqual((result["action"], result["outcome"], result["reason"]),
                         ("ADD", "REJECTED", "PLAN_INVALID"))
        self.assertEqual(case.db.state.plan.validity, "invalid")
        self.assertEqual(case.db.state.plan.validity_command_id, result["command_id"])
        self.assertFalse(case.db.state.live())
        case.finish(125)

    def test_inferred_unknown_on_full_exit_is_not_an_explicit_revocation(self):
        case = test_full_exit_protocol.FullExitTests()
        self.addCleanup(case.doCleanups)
        case.start()
        result = case.submit(120, plan_state=None, execution="IOC", qty="0.01", limit_px="48010")
        self.assertEqual(result["outcome"], "APPROVED")
        self.assertIn("plan_state", result["notes"]["exit_defaults"])
        case.at(221)
        self.assertEqual(case.db.state.plan.validity, "valid")
        case.finish(225)

    def test_invalid_wait_preserves_targets_but_no_new_increase_permissions(self):
        s = self.simulate(manage(add=[price(47900)]), reply(600, held=True, plan_state="invalid"),
                          reply(900, held=True), plan=targets())
        self.assertEqual([o.limit_px for o in s.live()], [49000, 49200])
        self.assertEqual(s.plan.validity, "invalid")
        frame, item = self.cuts[-1]
        self.assertNotIn("ADD", item["actions"])
        self.assertNotIn("can_increase", frame.facts["protocol"])
        self.assertIn("CLOSE", item["actions"])
        self.assertIn("本回合禁止再增仓", item["messages"][-1]["content"])
        self.assertNotIn("仅记录判断", item["messages"][-1]["content"])
        self.assertNotIn("可新增≤", item["messages"][-1]["content"])
        self.assertNotIn("逐次核算加仓", item["messages"][-1]["content"])

    def test_valid_wait_cannot_unlock_and_new_increase_must_pass_risk(self):
        s = self.simulate(reply(300, held=True, plan_state="unknown"), reply(600, held=True))
        s = _unpack(_pack(s))
        self.assertEqual(s.plan.validity, "unknown")
        self.assertIn("冻结", self.cuts[-1][1]["messages"][-1]["content"])
        s, log = request(s, "ADD", position_policy=10, qty="0.001", execution="IOC", limit_px="48202")
        self.assertEqual(log[-1]["reason"], "PLAN_UNKNOWN")
        s = self.simulate(reply(300, held=True, plan_state="unknown"),
                          reply(600, "ADD", held=True, **price(47800, "0.1")))
        self.assertEqual(self.results[-1]["outcome"], "REJECTED")
        self.assertEqual(s.plan.validity, "unknown")
        for fresh in (manage(600, add=[price(47800)]), reply(600, "ADD", held=True, **price(47800))):
            with self.subTest(fresh=fresh):
                s = self.simulate(manage(add=[price(47900)]), reply(470, held=True, plan_state="unknown"), fresh)
                self.assertEqual(self.results[-1]["outcome"], "APPROVED")
                self.assertEqual(s.plan.validity, "valid")
                self.assertEqual([o.limit_px for o in s.live()], [47800])

    def test_old_frame_and_bad_reply_do_not_revoke(self):
        with patch("fly.decision.protocol.CURRENT_POSITION_POLICY", 10):
            s = self.simulate(manage(add=[price(47900)]), reply(600, held=True, plan_state="invalid"))
            self.assertNotIn("plan_guard", self.cuts[-1][0].facts["protocol"])
            self.assertEqual(len(s.live()), 1)
        for row in (reply(600, held=True, plan_state="wrong"),
                    reply(600, held=True, plan_state="invalid", qty="0.1")):
            s = self.simulate(manage(add=[price(47900)]), row)
            self.assertEqual(self.results[-1]["outcome"], "REJECTED")
            self.assertEqual(len(s.live()), 1)
            self.assertEqual(s.plan.validity, "valid")

    def test_terminal_invalid_cannot_be_downgraded_or_bypassed(self):
        for short in (False, True):
            s = open_round(short)
            pid = s.plan.plan_id
            for value in ("invalid", "unknown", "valid"):
                s, _ = request(s, "WAIT", plan_id=pid, plan_state=value)
                self.assertEqual(s.plan.validity, "invalid")
            a = project(s, [])["actions"]
            self.assertNotIn("ADD", a)
            p = permissions(s, order_refs(s), [], a, executable=True, timeout_ms=30000)
            self.assertNotIn("can_increase", p)
            order = dict(qty="0.001", execution="IOC", limit_px=str(s.mark))
            for name, fields in (("ADD", order), ("MANAGE", dict(add=[order]))):
                s, log = request(s, name, plan_id=pid, position_policy=11, plan_state="valid", **fields)
                self.assertEqual(log[-1]["reason"], "PLAN_INVALID")
            s, _ = request(s, "CLOSE", plan_id=pid, plan_state="invalid", qty="0.05", execution="IOC",
                           limit_px="100501" if short else "99499")
            self.assertFalse(s.account.qty)
