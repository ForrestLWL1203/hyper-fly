"""Only held WAIT scheduling tolerates model formatting mistakes."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fly.decision.wire import decode
from fly.models import gateway, reply_archive
from fly.models.budget import Budget
from fly.models.catalog import KEYS, load
from fly.runtime.worker import _completion
from tests import test_full_exit_protocol as fixture
from tests.test_decision_wire import WATCH, choice
from tests.test_model_adapters import COUNTS, reply


class HeldWaitTests(TestCase):
    def setUp(self):
        self.s = fixture.FullExitTests()
        self.addCleanup(self.s.doCleanups)
        self.s.start()
        self.item = self.s.model.requests[-1]
        self.wait = dict(id=self.item["id"], action="WAIT", plan_state="valid", why="维持原判",
                         review="检查结构", next_min=15)

    def test_held_and_idle_instructions_are_separate(self):
        idle, held = (" ".join(m["content"] for m in i["messages"])
                      for i in (self.s.opening, self.item))
        self.assertIn("通常30分钟", idle)
        self.assertIn("WAIT的next_min=15..60", idle)
        self.assertNotIn("通常30分钟", held)
        self.assertIn("next_min=3..15", held)
        self.assertIn('"next_min":15', held)
        self.assertNotIn("held_wait_timer", self.s.opening)
        self.assertEqual(self.item["template_hash"], self.s.opening["template_hash"])

    def test_repair_survives_gateway_gate_and_ledger_audit(self):
        for value, minutes, reason in (
            (" 12 ", 12, "converted"), (15.0, 15, "converted"), ("12.0", 12, "converted"),
            (30, 15, "clamped"), ("60", 15, "clamped"), (1, 3, "clamped"),
            (None, 5, "default"), ("", 5, "default"), ("tomorrow", 5, "default"),
            (False, 5, "default"), (0, 5, "default"), (-1, 5, "default"), (3.5, 5, "default"),
        ):
            with self.subTest(value=value):
                obj = choice(dict(self.wait, next_min=value, watch=[WATCH]))
                status, action = gateway._interpret(self.item, obj, COUNTS, 1, ())
                self.assertEqual((status, action), ("CANDIDATE", "WAIT"))
                data = decode(obj, self.item)
                self.assertEqual(data["next_min"], minutes)
                self.assertEqual(data["wait_timer"]["reason"], reason)
                self.assertEqual(len(data["watch"]), 1)
        self.assertNotIn("wait_timer", decode(choice(self.wait), self.item))
        missing = self.wait.copy()
        del missing["next_min"]
        self.assertEqual(decode(choice(missing), self.item)["wait_timer"]["reason"], "missing")
        stop, qty = self.s.db.state.plan.stop, self.s.db.state.account.qty
        result = self.s.submit(120, action="WAIT", execution=None, plan_state="valid",
                               next_min=30.0, review="检查结构")
        self.assertEqual((result["outcome"], result["next_min"]), ("ACCEPTED", 15))
        self.assertEqual(result["notes"]["wait_timer"],
                         dict(reason="clamped", minutes=15, received="decimal"))
        self.assertEqual((stop, qty), (self.s.db.state.plan.stop, self.s.db.state.account.qty))
        self.assertEqual(len(self.s.model.requests), 2)
        self.s.finish(150)

    def test_never_repair_orders_nested_fields_or_older_frames(self):
        old = self.item.copy()
        del old["held_wait_timer"]
        bad = dict(self.wait, next_min="30")
        for fields in (
            dict(next_min=[]), dict(next_min={"action": "REDUCE"}), dict(id="wrong"),
            dict(plan_state=None), dict(review=""), dict(qty="1"), dict(wait_timer={}),
            dict(next_min=15.0, qty=1.1), dict(style_use=1.0), dict(next_min=float("nan")),
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                decode(choice(bad | fields), self.item)
        for item, obj in ((old, bad), (old, dict(bad, next_min=15.0)),
                          (self.s.opening, dict(bad, id=self.s.opening["id"])),
                          (self.item, dict(bad, action="REDUCE", qty="0.001",
                                           limit_px="48000", execution="IOC")),
                          (self.item, json.dumps(self.wait)[:-1] + ',"next_min":15.0}')):
            with self.subTest(obj=obj), self.assertRaises(ValueError):
                decode(choice(obj), item)

    def send(self, root, obj):
        provider = "deepseek"
        payload = reply(provider, obj)
        body = payload["choices"][0]["message"]["content"]
        with patch.dict(os.environ, {KEYS[provider]: "dummy-local-key"}), \
                patch("fly.models.transport.post", return_value=("OK", payload)) as post, \
                patch("fly.models.gateway.diagnostics.emit") as log, \
                Budget(root / "costs.sqlite") as db:
            result = gateway.call(load()[1][provider], self.item, db)
            cid = "d-" + self.item["snapshot_hash"]
            completion = _completion(cid, self.item, result, db.receipt(cid))
            post.assert_called_once()
            self.assertNotIn(obj["why"], repr((log.call_args_list, result.report())))
        return body, completion, log

    def test_private_evidence_preserves_exact_rejected_and_corrected_final_only(self):
        for extra, status in ((dict(next_min="30"), "CANDIDATE"),
                              (dict(next_min={}), "REPLY_SCHEDULE"),
                              (dict(direction="LONG"), "REPLY_FIELDS")):
            root = Path(self.enterContext(TemporaryDirectory()))
            body, result, _ = self.send(root, self.wait | extra)
            path = root / reply_archive.FILE
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with closing(sqlite3.connect(path)) as db:
                row, = db.execute("SELECT request_id,status,content,field_issue,wait_timer FROM replies")
            self.assertEqual(row[:3], ("d-" + self.item["snapshot_hash"], status, body))
            self.assertEqual(result.status, status)
            self.assertNotIn("never-return-this", repr(row))
            if status == "CANDIDATE":
                self.assertEqual(json.loads(row[4])["minutes"], 15)
            else:
                self.assertTrue(row[3])
                self.assertIsNone(result.choice)

    def test_sensitive_or_unwritable_archive_does_not_change_billing_or_reply(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / reply_archive.FILE
        _, result, log = self.send(root, dict(self.wait, why="dummy-local-key"))
        self.assertEqual(result.status, "INVALID_REPLY")
        self.assertFalse(path.exists())
        self.assertIn("REPLY_ARCHIVE_SKIPPED", repr(log.call_args_list))
        self.assertEqual(reply_archive._skip(r'{"why":"dummy-local-\u006bey"}',
                                             lambda s: "dummy-local-key" in s), "SENSITIVE")
        self.assertEqual(reply_archive._skip(r'{"\u0073ecret":"abc"}', lambda s: False), "SENSITIVE")
        target = root / "private"
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / reply_archive.FILE).symlink_to(target)
        _, result, log = self.send(root, self.wait)
        self.assertEqual(result.status, "CANDIDATE")
        self.assertFalse(target.exists())
        self.assertIn("REPLY_ARCHIVE_FAILED", repr(log.call_args_list))

    def test_original_is_immutable_and_retention_is_bounded(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        with patch.object(reply_archive, "MAX_ROWS", 2), patch.object(reply_archive, "MAX_AGE_MS", 10):
            for when, key in ((1, "a"), (2, "b"), (3, "b"), (4, "c"), (5, "d")):
                reply_archive._write(root, ("account", key, when, "CANDIDATE", None, None, "{}"))
                if when == 4:
                    with closing(sqlite3.connect(root / reply_archive.FILE)) as db:
                        self.assertEqual(db.execute("SELECT now_ms FROM replies ORDER BY 1").fetchall(),
                                         [(2,), (4,)])
            reply_archive._write(root, ("account", "e", 15, "REPLY_JSON", None, None, "{"))
            with closing(sqlite3.connect(root / reply_archive.FILE)) as db:
                self.assertEqual(db.execute("SELECT now_ms FROM replies ORDER BY 1").fetchall(),
                                 [(5,), (15,)])
