"""A handover never creates an order, reuses an old authorization or resets a budget."""

import asyncio
from contextlib import redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from fly.decision.session import export
from fly.models.budget import Budget
from fly.models.catalog import KEYS, load
from fly.runtime.accounting import verify_receipts
from fly.runtime.session import LiveSession
from fly.runtime.switch import SwitchFile
from fly.runtime.worker import Worker
from fly.store import Store
from tests.market.test_paper import T, SCRIPT, book, mark, stream, trade
from tests.test_decision_protocol import reply
from tests.test_model_adapters import reply as envelope
from tests.test_runtime_session import Controlled


class SwitchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(Store(self.root / "paper.sqlite", compact=True))
        self.prices = self.enterContext(Budget(self.root / "costs.sqlite"))
        self.ledger = self.root / "costs.sqlite"
        self.binding = dict(
            budget_id=self.prices.identity, currency="CNY", model_name="first", thinking="low"
        )
        self.payload = json.loads(SCRIPT.read_text().splitlines()[0])["payload"] | dict(
            execution_version=2
        )
        self.before, self.after = Controlled(self.db), Controlled(self.db)
        self.env = self.enterContext(
            patch.dict(os.environ, {var: "fake-secret-test" for var in KEYS.values()})
        )
        self.file = self.root / "control.json"
        self.switch = SwitchFile(self.file, config=None, db=self.ledger, budget_id=self.prices.identity)
        self.post = self.enterContext(
            patch("fly.models.transport.post", side_effect=AssertionError("unexpected POST"))
        )
        self.enterContext(patch("fly.models.gateway.utc_ms", return_value=T))

    def setup_actor(self):
        self.a = LiveSession(
            self.db,
            self.before,
            start_ms=T,
            payload=self.payload,
            model="deepseek",
            binding=self.binding,
        )
        self.addCleanup(self.a.abort)
        self.feed(mark(0), book(0))

    def feed(self, *items):
        for r in stream(*items):
            self.a.add(r)

    def change(self, t):
        self.a.handover(
            self.after,
            model="qwen",
            binding=self.binding | dict(model_name="next"),
            revision=1,
            timeout_ms=10000,
            now=T + t,
        )

    def finish(self, t):
        self.a.close(T + t)
        self.assertTrue(self.db.verify())
        verify_receipts(self.db, self.prices)
        export(self.db, self.root, trader="proactive", costs=self.prices)
        return json.loads((self.root / "decisions.json").read_text())

    def select(self, **fields):
        data = dict(
            session=self.a.recorder.session,
            provider="gpt",
            daily_limit="1",
            call_limit="0.1",
            revision=1,
        )
        self.file.write_text(json.dumps(data | fields))

    def test_first_wake_cannot_submit_old_model_during_change(self):
        self.setup_actor()
        self.change(1)
        self.a.pulse(T + 2)
        self.assertFalse(self.before.requests)
        self.assertTrue(self.before.closed)
        self.assertEqual(len(self.after.requests), 1)
        self.assertEqual(self.a.recorder.timeout_ms, 10000)
        self.assertIn("HANDOVER", self.finish(20)["wakeups"][0]["reasons"])

    def test_already_polled_but_uncommitted_reply_cannot_be_admitted(self):
        self.setup_actor()
        self.a.pulse(T + 1)
        self.before.answer("OPEN")
        self.a.pulse(T + 2)
        self.change(3)
        self.a.pulse(T + 220)
        self.assertFalse(self.db.state.orders)
        self.assertEqual(len(self.after.requests), 1)
        self.assertEqual(self.a.recorder.previous.batch, 0)
        self.after.answer()
        self.a.pulse(T + 221)
        self.a.pulse(T + 222)
        report = self.finish(240)
        self.assertEqual([row["reason"] for row in report["decisions"]], ["STALE_REQUEST", None])
        self.assertEqual([row["model"] for row in report["decisions"]], ["deepseek", "qwen"])
        self.assertEqual(report["transitions"][0]["kind"], "HANDOVER")

    def test_committed_maker_survives_hot_change_and_pending_cancel_does_not(self):
        self.setup_actor()
        self.a.pulse(T + 1)
        self.before.answer("OPEN", execution="ALO", limit_px="47999", rest_ttl_ms=180000)
        self.a.pulse(T + 10)
        self.a.pulse(T + 111)
        self.a.alarm = (T + 120, "RECOVERY")
        self.a.pulse(T + 121)
        self.change(130)
        self.feed(trade(160, "part", "1.002"), book(170))
        self.a.pulse(T + 200)
        self.assertEqual(len(self.db.state.fills), 1)
        self.assertEqual(len(self.db.state.live()), 1)
        self.assertFalse(self.after.requests)
        self.assertTrue(self.a.switching)
        self.before.answer("CANCEL", order_id="o1")
        self.a.pulse(T + 220)
        self.a.pulse(T + 221)
        self.assertTrue(self.before.closed)
        self.assertEqual(len(self.after.requests), 1)
        self.assertTrue(self.after.requests[0]["held"])
        self.assertFalse(self.a.switching)
        self.assertFalse(self.db.state.gaps)
        self.assertEqual(len(self.db.state.live()), 1)
        self.finish(240)

    def test_rollback_of_switch_never_dispatches_new_authority(self):
        self.setup_actor()
        self.change(1)
        with patch.object(self.db, "_stage_decisions", side_effect=OSError("write error")):
            with self.assertRaises(OSError):
                self.a.pulse(T + 2)
        self.a.abort()
        self.assertEqual(self.db.decision_checkpoint()["model"], "deepseek")
        self.assertFalse(self.after.requests)
        self.assertTrue(self.after.closed)

    def test_invalid_stale_wrong_session_and_unsafe_config_keep_same_worker(self):
        self.setup_actor()
        self.a.pulse(T + 1)

        def read():
            asyncio.run(self.switch.poll(self.a, lambda: T + 10))
            self.assertIs(self.a.worker, self.before)
            self.assertFalse(self.a.switching)

        read()
        for fields in (
            {"session": "wrong"},
            {"revision": 0},
            {"provider": "unknown"},
            {"daily_limit": "0"},
            {"call_limit": "-1"},
            {"endpoint": "not-allowed"},
            {"revision": True},
            {"api_key": "invalid"},
        ):
            self.select(**fields)
            read()
        self.select()
        self.file.chmod(0o666)
        read()
        self.file.chmod(0o600)
        self.env["OPENAI_API_KEY"] = ""
        read()
        self.assertFalse(self.before.cancelled)
        self.post.assert_not_called()

    def test_switch_accepts_current_and_deprecated_forms_without_a_daily_cap(self):
        self.setup_actor()
        self.select()
        cfg = json.loads(self.file.read_text())
        del cfg["daily_limit"]
        self.file.write_text(json.dumps(cfg))
        with redirect_stderr(StringIO()) as err:
            asyncio.run(self.switch.poll(self.a, lambda: T + 1))
            self.assertEqual(err.getvalue(), "")
        self.assertTrue(self.a.switching)
        self.assertEqual(self.a._next_worker.review_settings[-2:], (None, "0.1"))
        self.post.assert_not_called()

    def test_in_flight_paid_change_drains_late_bill_then_issues_only_latest_snapshot(self):
        arrived, release = Event(), Event()

        def send(provider, endpoint, *a, **kw):
            frame = endpoint[2]["messages"][-1]["content"]
            sid = frame.split()[0].split("=")[1]
            if provider == "deepseek":
                arrived.set()
                if not release.wait(3):
                    raise RuntimeError("test stalled")
            data = reply(0, "OPEN" if provider == "deepseek" else "WAIT", id=sid)["reply"]
            return "OK", envelope(provider, data)

        self.post.side_effect = send
        self.before = Worker(
            load()[1]["deepseek"], self.ledger, daily_limit="1", expected_identity=self.prices.identity
        )
        self.setup_actor()
        self.addCleanup(release.set)
        self.a.pulse(T + 1)
        self.assertTrue(arrived.wait(2))
        self.select(daily_limit="0.000001")
        with redirect_stderr(StringIO()) as err:
            asyncio.run(self.switch.poll(self.a, lambda: T + 10))
            self.assertIn("daily_limit is deprecated and ignored", err.getvalue())
        self.a.pulse(T + 11)
        self.assertEqual(self.db.decision_checkpoint()["model"], "gpt")
        self.assertEqual(self.post.call_count, 1)
        self.assertTrue(self.a.switching)
        self.feed(book(20))
        release.set()
        self.before.close()
        self.a.pulse(T + 21)
        self.a.pulse(T + 22)
        self.a.worker.close()
        self.a.pulse(T + 24)
        self.a.pulse(T + 25)
        self.assertEqual(self.post.call_count, 2)
        asyncio.run(self.switch.poll(self.a, lambda: T + 30))
        self.assertFalse(self.a.switching)
        self.assertFalse(self.db.state.orders)
        r = self.finish(300)
        first, last = r["decisions"]
        self.assertEqual((first["reason"], last["outcome"]), ("STALE_REQUEST", "ACCEPTED"))
        self.assertEqual([a["provider"] for a in r["decisions"]], ["deepseek", "gpt"])
        self.assertEqual(r["budget"]["billed"], 2)
        self.assertEqual(set(r["budget"]["currencies"]), {"CNY", "USD"})
        self.assertEqual(r["previous"]["market"], 3)
        self.assertEqual(r["runtime"]["revision"], 1)
        self.assertNotIn("fake-secret-test", json.dumps(r))
