"""Manual position controls through the Dashboard HTTP parser and paper mailbox."""

import json
from unittest import TestCase

from fly import control
from tests import test_dashboard_control as http_fixture


class DashboardManualAPI(TestCase):
    setUp = http_fixture.DashboardControl.setUp
    request = http_fixture.DashboardControl.request

    close = dict(action="close", revision=5, confirmed=True, planId="round-07", accountVersion=17)
    cancel = dict(close, action="cancel", orderId="~tp/round-07/1")

    def test_scoped_requests_reach_mailbox_once_and_only_acknowledge_pending(self):
        self.ctl.submit.side_effect = control.submit
        for mode, body in (("RUNNING", self.close), ("PAUSED", self.cancel)):
            with (
                self.subTest(action=body["action"]),
                control.owner(self.root, mode=mode, strategy="conservative", model="本地模拟") as owner,
            ):
                revision = owner.read()["revision"]
                command = dict(body, revision=revision)
                params = dict(plan_id=body["planId"], account_version=17)
                if "orderId" in body:
                    params["order_id"] = body["orderId"]
                reply = self.request(command, expected=202)
                self.ctl.submit.assert_called_with(self.root, body["action"], revision, **params)
                ack = reply["control"]
                self.assertTrue(reply["ok"])
                self.assertEqual(set(ack), {"token", "revision", "mode", "pending"})
                self.assertEqual((ack["mode"], ack["pending"]), (mode, body["action"]))
                self.assertEqual(ack["revision"], revision + 1)
                self.assertNotIn("manual", ack)
                self.assertNotIn(body["planId"], json.dumps(reply))
                stored = json.loads(owner.read()["manual"])
                self.assertEqual(stored, dict(action="MANUAL_" + body["action"].upper(), **params))
                for duplicate in (command, dict(command, revision=ack["revision"])):
                    self.assertFalse(self.request(duplicate, expected=409)["ok"])
                owner.publish(ack["revision"], mode)
                self.assertFalse(self.request(command, expected=409)["ok"])
                self.assertIsNone(owner.read()["pending"])

    def test_malformed_or_unconfirmed_targets_cannot_reach_mailbox(self):
        for body in (self.close, self.cancel):
            for field in body:
                with self.subTest(action=body["action"], missing=field):
                    self.request({k: v for k, v in body.items() if k != field}, expected=400)
            for change in (
                dict(confirmed=1),
                dict(confirmed=False),
                dict(planId=[]),
                dict(planId=""),
                dict(planId="a/b"),
                dict(accountVersion=True),
                dict(accountVersion=-1),
                dict(accountVersion="17"),
                dict(revision=True),
                dict(strategy="aggressive"),
                dict(qty="1"),
                dict(action="stop"),
            ):
                with self.subTest(action=body["action"], change=change):
                    self.request(dict(body, **change), expected=400)
        self.request(dict(self.close, orderId="other"), expected=400)
        for bad in (None, True, "", "broken id", "a" * 322):
            self.request(dict(self.cancel, orderId=bad), expected=400)
        self.ctl.submit.assert_not_called()

    def test_missing_invalid_or_duplicate_token_is_forbidden(self):
        for body in (self.close, self.cancel):
            for token in (None, "stale"):
                self.request(body, headers={"X-HyperFly-Token": token}, expected=403)
            self.request(
                body,
                extra=[f"X-HyperFly-Token: {self.server.control_token}"],
                expected=403,
            )
        self.ctl.submit.assert_not_called()

    def test_stopped_and_offline_engine_refuse_both_actions(self):
        self.ctl.submit.side_effect = control.submit
        for body in (self.close, self.cancel):
            with control.owner(
                self.root, mode="STOPPED", strategy="conservative", model="本地模拟"
            ) as owner:
                cmd = dict(body, revision=owner.read()["revision"])
                self.request(cmd, expected=409)
                self.assertIsNone(owner.read()["pending"])
            self.request(cmd, expected=409)
