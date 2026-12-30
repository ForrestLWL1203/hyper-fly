"""Two clock windows, a changing review model and the real decision renderer."""

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from fly.models.budget import Budget
from fly.models.catalog import KEYS, load
from fly.review import history
from fly.review.runtime import ReviewLoop
from fly.runtime.session import LiveSession
from fly.store import Store
from tests.market.test_paper import SCRIPT, T, mark, book, stream
from tests.test_model_adapters import reply
from tests.test_review_prompt import PRIOR
from tests.test_review_window import NOON, HOUR
from tests.test_runtime_session import Controlled


class LoopTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(Store(self.root / "paper.sqlite", compact=True))
        self.costs = self.enterContext(Budget(self.root / "costs.sqlite"))
        self.worker = Controlled(self.db)
        self.profile = load()[1]["deepseek"]
        self.worker.review_settings = (
            self.profile,
            self.root / "costs.sqlite",
            self.costs.identity,
            "1",
            "0.08",
        )
        self.enterContext(
            patch.dict(os.environ, {KEYS["deepseek"]: "offline-review-placeholder"}, clear=True)
        )
        self.payload = json.loads(SCRIPT.read_text().splitlines()[0])["payload"] | dict(
            execution_version=2
        )
        self.actor = LiveSession(
            self.db,
            self.worker,
            start_ms=NOON - 1000,
            payload=self.payload,
            binding=dict(budget_id=self.costs.identity),
        )
        self.base = self.actor.recorder.texts.style
        self.loop = ReviewLoop(self.root, 12)
        self.requests = []
        self.answer = PRIOR.copy()
        self.post = self.enterContext(patch("fly.models.transport.post", side_effect=self.respond))

    def respond(self, provider, endpoint, *args, **kwargs):
        data = json.loads(endpoint[2]["messages"][1]["content"])
        self.requests.append(data)
        return "OK", reply(provider, dict(self.answer, id=data["id"]))

    def feed(self, at, price=48000):
        offset = NOON + at - T
        for row in stream(mark(offset, str(price)), book(offset, str(price - 1), str(price + 1))):
            self.actor.add(row)
        self.actor.pulse(NOON + at + 1)

    def decide(self, at, action="WAIT", **kw):
        self.worker.answer(action, **kw)
        self.actor.pulse(NOON + at + 10)
        self.actor.pulse(NOON + at + 111)

    def poll(self, at):
        asyncio.run(self.loop.poll(self.actor, lambda: NOON + at))

    def cut(self, at, price=48000):
        self.actor.alarm = (NOON + at, "RECOVERY")
        self.feed(at, price)
        self.assertTrue(self.worker.busy)

    def first(self, action="WAIT"):
        self.feed(-1000)
        self.decide(-1000, action)
        self.cut(0, 48300 if action == "OPEN" else 48000)
        self.poll(4)

    def test_try_then_revert_changes_only_the_next_flat_prompt(self):
        self.first()
        self.assertIsNone(self.requests[0]["previous"])
        self.assertEqual(self.actor.recorder.texts.style, self.base)
        # A result arriving while the pre-review prompt is in flight cannot change it.
        self.decide(0)
        self.cut(500)
        frame = self.worker.requests[-1]
        self.assertEqual(
            frame["messages"][1]["content"], "root prompt（核心交易记忆）\n" + PRIOR["guidance"]
        )
        self.assertNotIn(PRIOR["evidence"], json.dumps(frame, ensure_ascii=False))
        self.assertEqual(frame["template_hash"], self.worker.requests[0]["template_hash"])
        self.decide(500)
        self.poll(700)
        mirror = self.root / "review/current.md"
        self.assertEqual(mirror.read_text().strip(), PRIOR["guidance"])
        self.assertEqual(self.post.call_count, 1)
        self.loop = ReviewLoop(self.root, 12)
        self.poll(750)
        self.assertEqual(self.post.call_count, 1)
        self.answer.update(action="REVERT", guidance=None)
        second = 12 * HOUR
        self.cut(second)
        self.poll(second + 4)
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(self.requests[1]["current_style"], PRIOR["guidance"])
        self.assertEqual(self.requests[1]["previous"]["check"], PRIOR["check"])
        self.assertEqual(self.requests[1]["previous"]["baseline"]["wait_flat"], 1)
        self.assertFalse(self.requests[1]["comparable"])
        self.decide(second)
        self.cut(second + 500)
        self.assertEqual(self.actor.recorder.texts.style, self.base)
        self.decide(second + 500)
        self.poll(second + 700)
        self.assertEqual(mirror.read_text().strip(), self.base)
        self.actor.close(NOON + second + 800)
        self.assertTrue(self.db.verify())
        rows = [r["review_applied"] for _, r in self.db.decision_log() if "review_applied" in r]
        self.assertEqual([r["action"] for r in rows], ["TRY", "REVERT"])
        self.assertEqual(rows[0]["before"], rows[1]["after"])

    def test_position_keeps_opening_prompt_and_locked_stop(self):
        self.first("OPEN")
        stop = self.actor.state.plan.stop
        self.decide(0, "WAIT", held=True)
        self.cut(500, 48300)
        self.assertEqual(self.actor.recorder.texts.style, self.base)
        self.assertEqual(self.actor.state.plan.stop, stop)
        self.assertIsNotNone(self.actor.pending_review)
        self.decide(500, "CLOSE", held=True)
        self.assertFalse(self.actor.state.account.qty)
        self.cut(1000, 48300)
        self.assertEqual(self.actor.recorder.texts.style, PRIOR["guidance"])

    def test_oversized_guidance_never_changes_the_live_prompt_or_retries(self):
        self.answer["guidance"] = "复核价格" + "变化" * 1365
        self.first()
        self.assertIsNone(self.actor.pending_review)
        self.decide(0)
        self.cut(500)
        self.assertEqual(self.actor.recorder.texts.style, self.base)
        self.loop = ReviewLoop(self.root, 12)
        self.poll(510)
        self.assertEqual(self.post.call_count, 1)
        self.assertIsNone(history.latest(self.root, self.actor.recorder.session))
        bill = self.costs.receipt("review-" + self.requests[0]["id"])
        self.assertEqual(bill["status"], "INVALID_REPLY")
        self.assertTrue(bill["cost"])

    def test_long_root_survives_mirror_failure_restart_and_revert(self):
        root = "先衡量潜在净收益与失效代价。核对盘口、主动成交及价格反应。" * 40
        self.assertGreater(len(root), 1000)
        self.answer["guidance"] = root
        with patch("fly.review.runtime._mirror", side_effect=OSError("mirror unavailable")):
            self.first()
        self.assertEqual(self.post.call_count, 1)
        self.assertIsNone(self.costs.receipt("review-" + self.requests[0]["id"])["daily_limit"])
        self.decide(0)
        self.cut(500)
        self.decide(500)
        self.poll(700)
        mirror = self.root / "review/current.md"
        self.assertEqual(mirror.read_text().strip(), root)
        self.actor.close(NOON + 800)
        settings = self.worker.review_settings
        self.db.close()
        self.db = self.enterContext(Store(self.root / "paper.sqlite", compact=True))
        self.worker = Controlled(self.db)
        self.worker.review_settings = settings
        self.actor = LiveSession(
            self.db,
            self.worker,
            start_ms=NOON + 1000,
            payload=self.payload,
            resume=True,
            binding=dict(budget_id=self.costs.identity),
        )
        self.loop = ReviewLoop(self.root, 12)
        self.feed(1000)
        messages = self.worker.requests[-1]["messages"]
        self.assertEqual(messages[1]["content"], "root prompt（核心交易记忆）\n" + root)
        self.assertEqual(sum(m["content"].count(root) for m in messages), 1)
        self.assertNotIn(self.base, str(messages))
        self.decide(1000)
        self.answer.update(action="REVERT", guidance=None)
        boundary = 12 * HOUR
        self.cut(boundary)
        self.poll(boundary + 4)
        self.assertEqual(self.requests[-1]["current_style"], root)
        self.assertNotIn("guidance", self.requests[-1]["previous"])
        self.decide(boundary)
        self.cut(boundary + 500)
        self.assertEqual(self.actor.recorder.texts.style, self.base)
        self.decide(boundary + 500)
        self.actor.close(NOON + boundary + 700)
        self.assertTrue(self.db.verify())

    def test_model_switch_during_review_discards_reply_but_retains_bill(self):
        def switch(*args, **kw):
            self.actor.revision += 1
            return self.respond(*args, **kw)

        self.post.side_effect = switch
        self.first()
        self.assertIsNone(self.actor.pending_review)
        self.assertIsNone(history.latest(self.root, self.actor.recorder.session))
        self.assertEqual(self.costs.receipt("review-" + self.requests[0]["id"])["status"], "CANDIDATE")

    def test_no_review_during_pause_or_stop_including_open_control_cut(self):
        self.feed(-1000)
        self.decide(-1000)
        self.cut(0)
        self.actor.control("pause", NOON + 5)
        self.poll(5)
        self.actor.pulse(NOON + 6)
        self.poll(7)
        self.actor.control("stop", NOON + 8)
        self.poll(8)
        self.actor.pulse(NOON + 9)
        self.poll(10)
        self.post.assert_not_called()
        self.assertIsNone(self.actor.pending_review)

    def test_in_flight_review_cannot_survive_pause_resume(self):
        sent, release = Event(), Event()

        def transport(*args, **kw):
            sent.set()
            self.assertTrue(release.wait(3))
            return self.respond(*args, **kw)

        async def race():
            task = asyncio.create_task(self.loop.poll(self.actor, lambda: NOON + 4))
            try:
                self.assertTrue(await asyncio.to_thread(sent.wait, 3))
                self.actor.control("pause", NOON + 5)
                self.actor.pulse(NOON + 6)
                self.actor.control("resume", NOON + 7)
                self.actor.pulse(NOON + 8)
                self.assertEqual(self.actor.state.mode, "RUNNING")
            finally:
                release.set()
                await task

        self.post.side_effect = transport
        self.feed(-1000)
        self.decide(-1000)
        self.cut(0)
        asyncio.run(race())
        self.assertIsNone(self.actor.pending_review)
        self.assertIsNone(history.latest(self.root, self.actor.recorder.session))
        self.assertEqual(self.costs.receipt("review-" + self.requests[0]["id"])["status"], "CANDIDATE")

    def test_preview_never_can_claim_a_billable_window(self):
        self.feed(-1000)
        self.decide(-1000)
        data = history.prepare(self.root, preview=True)
        with self.assertRaisesRegex(ValueError, "NO_REVIEW_AUTHORITY"):
            history.claim(self.root, data, applied_end=-1)
        self.assertFalse((self.root / "review/history.sqlite").exists())
        self.post.assert_not_called()

    def test_multiple_rules_replace_the_whole_style_no_concatenation(self):
        full = (
            "入场时先比较可实现空间与往返手续费和滑点。盘口厚度与主动成交冲突时，核对挂单能否持续吸收成交。"
            "持仓时对照原判断失效条件。浮盈回吐明显时，比较保护已有利润与继续持有的优势。"
            "逆向加仓前评估新增证据，价格更低本身不代表预期改善。币安缺失时，独立评估本地市场。"
        )
        self.answer["guidance"] = full
        self.first()
        self.decide(0)
        self.cut(500)
        self.assertEqual(
            self.worker.requests[-1]["messages"][1]["content"], "root prompt（核心交易记忆）\n" + full
        )
        self.assertNotIn(self.base, full)
        self.decide(500)
        self.poll(800)
        self.assertEqual((self.root / "review/current.md").read_text().strip(), full)

    def test_old_model_or_expired_suggestion_cannot_apply_or_block_the_next_window(self):
        self.first()
        self.decide(0)
        self.actor.revision += 1
        self.cut(500)
        self.assertEqual(self.actor.recorder.texts.style, self.base)
        self.assertEqual(self.actor.review["processed_end_ms"], NOON)
        self.assertNotIn("end_ms", self.actor.review)
        self.decide(500)
        self.cut(12 * HOUR)
        self.poll(12 * HOUR + 4)
        self.assertEqual(self.post.call_count, 2)
