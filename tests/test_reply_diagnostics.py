"""Safe, non-retryable validation diagnostics for managed model calls."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fly import diagnostics
from fly.dashboard.decisions import _REASON, _reply_error
from fly.decision.field_issue import describe
from fly.decision.limits import Limits
from fly.models import gateway
from fly.models.budget import Budget, REPLY_DIAGNOSTICS
from fly.models.catalog import KEYS, load
from fly.runtime.session import _CALL_ALERTS
from fly.runtime.worker import _completion
from tests.test_decision_order_plan import PLAN
from tests.test_decision_wire import BASE, HELD, ITEM, LEG, OPEN, WAIT, WATCH, choice
from tests.test_model_adapters import COUNTS, reply
from tests.test_model_gateway import scenario


MANAGED = dict(HELD, strategy="aggressive", execution_plan=1,
               actions=[*HELD["actions"], "MANAGE", "PROTECT"],
               range_plan={"v": 1, "kinds": ["ADD", "REDUCE"]})
FLAT = dict(ITEM, strategy="conservative", execution_plan=1)
HELD_WAIT = dict(WAIT, plan_state="valid")
REDUCE = dict(BASE, action="REDUCE", plan_state="valid", ttl_ms=30000, **LEG)
MANAGE = dict(BASE, action="MANAGE", plan_state="valid", ttl_ms=30000)


class ReplyDiagnosticsTests(TestCase):
    def test_specific_paths_and_first_rejected_field_without_approving_any_leg(self):
        tp = dict(qty="0.001", limit_px="52000", rest_ttl_ms=900000)
        trigger = dict(operator=">=", value="49990", ttl_ms=900000)
        entry = dict(FLAT, entry_trigger=1, single_entry=True, range_plan=dict(v=1, kinds=["TP"]))
        opened = dict(OPEN, plan=PLAN)
        for frame, obj, expected, issue in (
            (entry, dict(WAIT, direction="SHORT"), "REPLY_FIELDS", "WAIT:extra:direction"),
            (entry, dict(opened, review="不适用"), "REPLY_FIELDS", "OPEN:extra:review"),
            (entry, dict(opened, plan=dict(PLAN, take_profit=tp)), "REPLY_FIELDS", "OPEN:extra:plan.take_profit.qty"),
            (entry, dict(opened, plan=dict(PLAN, take_profits=[tp, dict(tp, execution="GTC")])),
             "REPLY_FIELDS", "OPEN:extra:plan.take_profits.1.execution"),
            (entry, dict(opened, plan=dict(PLAN, take_profits=dict(lo="52000", hi="53000",
                    qty="0.002", rest_ttl_ms=60000))), "REPLY_FIELDS", "OPEN:missing:plan.take_profits.count"),
            (entry, dict(opened, execution="GTC"), "REPLY_ORDER", "OPEN:missing:rest_ttl_ms"),
            (entry, dict(opened, trigger=trigger, watch=[WATCH]), "REPLY_ORDER", "OPEN:conflict:watch"),
            (entry, dict(opened, trigger=dict(trigger, direction="LONG")),
             "REPLY_ORDER", "OPEN:extra:trigger.direction"),
            (MANAGED, dict(MANAGE, reduce=[LEG, dict(LEG, trigger=trigger)]),
             "REPLY_FIELDS", "MANAGE:extra:reduce.1.trigger"),
            (MANAGED, dict(MANAGE, reduce=[{"execution": "IOC"}]),
             "REPLY_ORDER", "MANAGE:missing:reduce.0.limit_px"),
            (MANAGED, dict(REDUCE, qty=42), "REPLY_SIZE_PRICE", "REDUCE:text:qty"),
        ):
            with self.subTest(issue=issue):
                found = []
                self.assertEqual(gateway._interpret(frame, choice(obj), COUNTS, 1, (), issues=found),
                                 (expected, None))
                self.assertEqual(found, [issue])
        self.assertEqual(describe("MANAGE:extra:reduce.1.trigger"), "多余字段 MANAGE.reduce[1].trigger")

    def test_unknown_field_is_stable_opaque_and_not_echoed_to_the_next_prompt(self):
        issues = []
        for value in ("untrusted-data", "other-data"):
            obj = dict(WAIT, **{"inject private instructions": value})
            self.assertEqual(gateway._interpret(FLAT, choice(obj), COUNTS, 1, (), issues=issues),
                             ("REPLY_FIELDS", None))
        self.assertEqual(issues[0], issues[1])
        self.assertRegex(issues[0], r"^WAIT:extra:other_[0-9a-f]{12}$")
        self.assertEqual(describe(issues[0], feedback=True), "多余字段 WAIT.未知字段")
        for issue in ("OPEN:extra:untrusted", "WAIT:extra:qty\n", "OPEN:extra:plan." + "0" * 150, {}):
            self.assertIsNone(describe(issue))
            self.assertIsNone(diagnostics._safe("field_issue", issue))
            label, _ = _reply_error(dict(outcome="REJECTED", reason="REPLY_FIELDS", notes=dict(field_issue=issue)))
            self.assertEqual(label, _REASON["REPLY_FIELDS"])

    def test_field_issue_reaches_both_diagnostic_events_without_reply_content(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        frame, _, _ = scenario(root, "synthetic")
        item = frame | dict(FLAT, id=frame["id"])
        bad = dict(OPEN, id=item["id"], plan=PLAN, review="never-log")
        provider = "deepseek"
        self.enterContext(patch.dict(os.environ, {KEYS[provider]: "synthetic-credential"}))
        send = self.enterContext(patch("fly.models.transport.post", return_value=("OK", reply(provider, bad))))
        with diagnostics.trace(root / "offline", "paper", "test"), Budget(root / "cost.sqlite") as db:
            result = gateway.call(load()[1][provider], item, db)
            cid = "d-" + item["snapshot_hash"]
            done = _completion(cid, item, result, db.receipt(cid))
            self.assertEqual((done.status, done.choice, done.field_issue),
                             ("REPLY_FIELDS", None, "OPEN:extra:review"))
            diagnostics.decision({"result": dict(reason=done.status, outcome="REJECTED",
                                                 notes=dict(field_issue=done.field_issue, why="never-log"))})
        send.assert_called_once()
        log = (root / "offline.log.jsonl").read_text()
        rows = [json.loads(line) for line in log.splitlines()]
        self.assertEqual([(r["event"], r["field_issue"]) for r in rows if "field_issue" in r],
                         [("MODEL_RESULT", done.field_issue), ("DECISION_RESULT", done.field_issue)])
        for secret in ("never-log", "never-return-this", "synthetic-credential", "stop_mark_px"):
            self.assertNotIn(secret, log + repr(result.report()))

    def test_managed_rejections_never_retry_or_raise_a_service_alert(self):
        rows = (
            ("REPLY_JSON", '{"id":"f690","action":"REDUCE",'),
            ("REPLY_FIELDS", dict(REDUCE, review="不适用于减仓")),
            ("REPLY_FIELDS", dict(MANAGE, reduce=[dict(LEG, unexpected="hidden")])),
            ("REPLY_PLAN_STATE", {k: v for k, v in REDUCE.items() if k != "plan_state"}),
            ("REPLY_PLAN_STATE", dict(HELD_WAIT, plan_state="hold")),
            ("REPLY_SCHEDULE", dict(REDUCE, next_min=1)),
            ("REPLY_TEXT", dict(REDUCE, why=None)),
            ("REPLY_TEXT", dict(HELD_WAIT, why="第一行\n第二行")),
            ("REPLY_TEXT_LIMIT", dict(HELD_WAIT, review="字" * 241)),
            ("REPLY_TTL", dict(REDUCE, ttl_ms="30000")),
            ("REPLY_ORDER", dict(REDUCE, execution="GTC")),
            ("REPLY_ORDER", dict(MANAGE, reduce=[{"execution": "IOC"}])),
            ("REPLY_SIZE_PRICE", dict(REDUCE, qty=0.1)),
            ("REPLY_SIZE_PRICE", dict(REDUCE, limit_px=48000)),
            ("REPLY_WATCH", dict(HELD_WAIT, watch=[dict(WATCH, id="bad")])),
            ("REPLY_STOP", dict(MANAGE, action="PROTECT")),
            ("REPLY_RISK", dict(OPEN, plan=dict(OPEN["plan"], stop_mark_px="47000"))),
            ("REPLY_MANAGE", MANAGE),
            ("REPLY_RANGE", dict(MANAGE, add={"mode": "invalid"})),
        )
        self.assertEqual({r[0] for r in rows}, REPLY_DIAGNOSTICS)
        for expected, obj in rows:
            with self.subTest(status=expected):
                item = FLAT if expected == "REPLY_RISK" else MANAGED
                status, action = gateway._interpret(item, choice(obj), COUNTS, 10, ())
                self.assertEqual((status, action), (expected, None))
                self.assertIn(status, _REASON)
                self.assertNotIn(status, _CALL_ALERTS)
                self.assertIsNone(Limits().retry_at(status, now=100, attempt=0))

    def test_safe_wait_retries_and_valid_commands_are_unchanged(self):
        for expected, obj in (
            ("NOT_JSON", "{"),
            ("MISSING_TEXT", dict(HELD_WAIT, review="")),
            ("MISSING_PLAN_STATE", WAIT),
            ("INVALID_NEXT_MIN", dict(HELD_WAIT, next_min=1)),
        ):
            status, action = gateway._interpret(MANAGED, choice(obj), COUNTS, 1, ())
            self.assertEqual((status, action), (expected, None))
            self.assertIn(status, _REASON)
            self.assertEqual(Limits().retry_at(status, now=0, attempt=0), 1000)
        self.assertEqual(gateway._interpret(MANAGED, choice(REDUCE), COUNTS, 1, ()),
                         ("CANDIDATE", "REDUCE"))
        self.assertEqual(gateway._interpret(MANAGED, choice(REDUCE), COUNTS, 30000, ()),
                         ("EXPIRED", None))
        self.assertIn("指令有效期", _REASON["EXPIRED"])
        self.assertIn("模型回复超时", _REASON["REPLY_TIMEOUT"])

    def test_legacy_unmetered_and_sensitive_rejections_remain_opaque(self):
        secret = "hidden-credential"
        bad = dict(REDUCE, extra="private")
        escaped = json.dumps(dict(bad, why=secret)).replace(secret, r"\u0068" + secret[1:])
        for item, obj, usage in (
            (HELD, bad, COUNTS),
            (dict(MANAGED, execution_plan=None), bad, COUNTS),
            (MANAGED, bad, None),
            (MANAGED, dict(bad, why=secret), COUNTS),
            (MANAGED, escaped, COUNTS),
            (MANAGED, dict(bad, why="password=hidden"), COUNTS),
            (MANAGED, escaped[:-1], COUNTS),
        ):
            issues = []
            self.assertEqual(gateway._interpret(item, choice(obj), usage, 1, (secret,), issues=issues),
                             ("INVALID_REPLY", None))
            self.assertEqual(issues, [])

    def test_failed_held_command_billed_once_without_provider_content(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        frame, _, _ = scenario(root, "synthetic")
        item = frame | dict(MANAGED, id=frame["id"])
        provider = "deepseek"
        payload = reply(provider, dict(REDUCE, id=item["id"], plan_state=None, why="never-log"))
        self.enterContext(patch.dict(os.environ, {KEYS[provider]: "synthetic-credential"}))
        send = self.enterContext(patch("fly.models.transport.post", return_value=("OK", payload)))
        log = self.enterContext(patch("fly.models.gateway.diagnostics.emit"))
        with Budget(root / "cost.sqlite") as db:
            result = gateway.call(load()[1][provider], item, db)
        send.assert_called_once()
        cid = "d-" + item["snapshot_hash"]
        with Budget(root / "cost.sqlite") as reopened:
            stored = reopened.receipt(cid)
        self.assertEqual(stored["usage"], COUNTS)
        completion = _completion(cid, item, result, stored)
        self.assertEqual(completion.status, "REPLY_PLAN_STATE")
        self.assertIsNone(completion.choice)
        self.assertIsNone(result.action)
        self.assertNotIn("never-log", repr((log.call_args_list, result.report())))
