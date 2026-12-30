"""Real budget + v2 decision frames. The model transport is always a test double."""

from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
from threading import Event, get_ident
import unittest
from unittest.mock import patch

from fly import diagnostics
from fly.decision.wire import decode
from fly.models import gateway
from fly.models.budget import Budget
from fly.models.catalog import load
from fly.runtime.worker import IdleWorker, Worker
from tests.test_model_adapters import WAIT, reply
from tests.test_model_gateway import scenario, utc


NOW = utc("2026-12-29T02:00")
DEADLINE = NOW + 30_000


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / "billing.sqlite"
        self.item = scenario(self.root, "frame")[0]
        self.cid = "d-" + self.item["snapshot_hash"]
        self.profile = load()[1]["deepseek"]
        self.now = self.enterContext(patch("fly.models.gateway.utc_ms", return_value=NOW))
        self.enterContext(patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-placeholder-only"}))
        self.mock = self.enterContext(patch("fly.models.transport.post"))
        self.answer = "OK", reply("deepseek", dict(WAIT, id=self.item["id"]))
        self.mock.return_value = self.answer

    def worker(self, cap="0.05"):
        w = Worker(self.profile, self.db, daily_limit="1", call_limit=cap)
        self.addCleanup(w.close)
        return w

    def paused(self):
        arrived, proceed = Event(), Event()
        self.addCleanup(proceed.set)

        def block(*args, **kwargs):
            arrived.set()
            if not proceed.wait(4):
                raise RuntimeError("test transport blocked")
            return self.answer

        self.mock.side_effect = block
        return arrived, proceed

    def test_single_slot_nonblocking_poll_copy_and_context(self):
        w = self.worker()
        arrived, proceed = self.paused()
        before = deepcopy(self.item)
        log = self.root / "runtime"
        with diagnostics.trace(log, "test", "worker"):
            self.assertTrue(w.submit(self.item, deadline_ms=DEADLINE))
            self.assertTrue(arrived.wait(2))
            self.assertTrue(w.busy)
            self.assertIsNone(w.poll())
            self.assertFalse(w.submit(self.item, deadline_ms=DEADLINE))
            self.item["actions"].clear()
            self.item["messages"].clear()
            proceed.set()
            w.close()
        self.assertTrue(w.busy)
        result = w.poll()
        self.assertEqual((result.status, result.request_id), ("CANDIDATE", self.cid))
        self.assertEqual(decode(result.choice, before)["next_min"], 7)
        self.assertEqual(result.receipt["call_limit"], "0.05")
        self.assertEqual(result.receipt["request_id"], self.cid)
        self.assertNotIn(WAIT["why"], repr(result))
        self.assertNotIn("never-return-this", str(result.choice))
        self.assertFalse(w.busy)
        self.assertFalse(w.submit(before, deadline_ms=DEADLINE))
        self.assertIsNone(w.poll())
        self.mock.assert_called_once()
        with Budget(self.db) as ledger:
            self.assertEqual(result.receipt, ledger.receipt(self.cid))
        rows = [json.loads(x) for x in Path(str(log) + ".log.jsonl").read_text().splitlines()]
        self.assertEqual(
            [r["event"] for r in rows], ["START", "MODEL_RESERVED", "MODEL_RESULT", "FINISH"]
        )
        self.assertEqual(len({r["run_id"] for r in rows}), 1)

    def test_superseded_billed_answer_is_not_forwarded(self):
        w = self.worker()
        arrived, proceed = self.paused()
        self.assertTrue(w.submit(self.item, deadline_ms=DEADLINE))
        self.assertTrue(arrived.wait(2))
        w.supersede(self.cid)
        self.assertTrue(w.busy)
        proceed.set()
        w.close()
        reply = w.poll()
        self.assertEqual(reply.status, "STALE_REQUEST")
        self.assertIsNone(reply.choice)
        self.assertEqual(reply.receipt["status"], "CANDIDATE")
        self.assertEqual(reply.receipt["cost"], "0.006066")

    def test_expired_before_open_never_touches_db(self):
        w = self.worker()
        self.assertTrue(w.submit(self.item, deadline_ms=NOW))
        w.close()
        self.assertEqual(w.poll().status, "REPLY_TIMEOUT")
        self.assertFalse(self.db.exists())
        self.mock.assert_not_called()

    def test_expired_during_open_has_no_bill_and_does_not_block_caller(self):
        w = self.worker()
        owner = get_ident()
        workers = []

        def slow_open(path):
            workers.append(get_ident())
            self.now.return_value = DEADLINE
            return Budget(path)

        with patch("fly.runtime.worker.Budget", side_effect=slow_open):
            self.assertTrue(w.submit(self.item, deadline_ms=DEADLINE))
            w.close()
        self.assertNotEqual(workers, [owner])
        self.assertEqual(w.poll().status, "REPLY_TIMEOUT")
        with Budget(self.db) as ledger:
            self.assertIsNone(ledger.receipt(self.cid))
        self.mock.assert_not_called()

    def test_timeout_after_successful_response_preserves_actual_cost(self):
        w = self.worker()
        self.assertTrue(w.submit(self.item, deadline_ms=DEADLINE))
        w.close()
        self.now.return_value = DEADLINE
        result = w.poll()
        self.assertEqual(result.status, "REPLY_TIMEOUT")
        self.assertIsNone(result.choice)
        self.assertEqual(result.receipt["cost"], "0.006066")

    def test_clock_rollback_cannot_revive_an_expired_answer(self):
        w = self.worker()
        with patch("fly.runtime.worker.monotonic_ns", return_value=0) as elapsed:
            self.assertTrue(w.submit(self.item, deadline_ms=DEADLINE))
            w.close()
            elapsed.return_value = 30_000_000_000
            self.now.return_value = NOW - 500
            result = w.poll()
        self.assertEqual(result.status, "REPLY_TIMEOUT")
        self.assertIsNone(result.choice)
        self.assertEqual(result.receipt["cost"], "0.006066")

    def test_superseded_while_reserving_does_not_send(self):
        w = self.worker()
        original = Budget.reserve

        def reserve(*args, **kwargs):
            held = original(*args, **kwargs)
            w.supersede(self.cid)
            return held

        with patch.object(Budget, "reserve", reserve):
            w.submit(self.item, deadline_ms=DEADLINE)
            w.close()
        self.mock.assert_not_called()
        result = w.poll()
        self.assertEqual(result.status, "STALE_REQUEST")
        self.assertIsNone(result.choice)
        self.assertEqual(result.receipt["cost"], "0")
        self.assertFalse(result.receipt["unknown"])
        self.assertEqual(result.receipt["status"], "NOT_SENT")

    def test_denied_and_duplicate_never_retry(self):
        w = self.worker(cap="0.000001")
        w.submit(self.item, deadline_ms=DEADLINE)
        w.close()
        result = w.poll()
        self.assertEqual(result.status, "CALL_LIMIT_TOO_LOW")
        self.assertIsNone(result.choice)
        other = self.worker()
        other.submit(self.item, deadline_ms=DEADLINE)
        other.close()
        self.assertEqual(other.poll().status, "DUPLICATE_REQUEST")
        self.mock.assert_not_called()

    def test_unexpected_worker_failure_does_not_leak_raw_errors(self):
        w = self.worker()
        log = self.root / "log"
        with (
            diagnostics.trace(log, "test", "worker"),
            patch("fly.models.gateway.call", side_effect=ValueError("SECRET_TEXT")),
        ):
            self.assertTrue(w.submit(self.item, deadline_ms=DEADLINE))
            w.close()
        result = w.poll()
        self.assertEqual(result.status, "WORKER_ERROR")
        self.assertIsNone(result.choice)
        self.assertNotIn("SECRET_TEXT", Path(str(log) + ".log.jsonl").read_text())

    def test_malformed_choice_cannot_bypass_gateway(self):
        w = self.worker()
        original = gateway.call

        def invalid_reply(*args, **kwargs):
            valid = original(*args, **kwargs)
            return gateway.Result(
                valid.receipt, valid.action, dict(valid.choice, tool_calls=["hidden"])
            )

        with patch("fly.models.gateway.call", side_effect=invalid_reply):
            w.submit(self.item, deadline_ms=DEADLINE)
            w.close()
        result = w.poll()
        self.assertEqual(result.status, "WORKER_ERROR")
        self.assertIsNone(result.choice)
        self.assertEqual(result.receipt["cost"], "0.006066")

    def test_exception_after_dispatch_keeps_one_conservative_receipt(self):
        self.mock.side_effect = RuntimeError("raw transport data")
        w = self.worker()
        w.submit(self.item, deadline_ms=DEADLINE)
        w.close()
        result = w.poll()
        self.assertEqual(result.status, "WORKER_ERROR")
        self.assertIsNone(result.choice)
        self.assertEqual(result.receipt["status"], "INTERRUPTED")
        self.assertTrue(result.receipt["unknown"])
        self.assertEqual(result.receipt["cost"], result.receipt["maximum"])
        duplicate = self.worker()
        duplicate.submit(self.item, deadline_ms=DEADLINE)
        duplicate.close()
        repeated = duplicate.poll()
        self.assertEqual(repeated.status, "DUPLICATE_REQUEST")
        self.assertIsNone(repeated.receipt)
        self.mock.assert_called_once()

    def test_idle_never_bills_and_returns_a_legal_wait_for_held_and_flat(self):
        w = IdleWorker()
        for held in (True, False):
            frame = dict(self.item, held=held)
            self.assertTrue(w.submit(frame, deadline_ms=123))
            self.assertTrue(w.busy)
            self.assertFalse(w.submit(frame, deadline_ms=123))
            w.supersede("irrelevant")
            result = w.poll()
            self.assertEqual(result.status, "CANDIDATE")
            self.assertIsNone(result.receipt)
            parsed = decode(result.choice, frame)
            self.assertEqual((parsed["action"], parsed["next_min"]), ("WAIT", 7))
            self.assertEqual(parsed.get("plan_state"), "unknown" if held else None)
        w.submit(self.item, deadline_ms=123)
        w.supersede(self.cid)
        w.close()
        self.assertEqual(w.poll().status, "STALE_REQUEST")
        self.assertFalse(w.submit(self.item, deadline_ms=123))
        self.assertFalse(w.busy)
        self.mock.assert_not_called()
        self.assertFalse(self.db.exists())
