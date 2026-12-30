"""One market clock, two paper accounts. All model transports and market feeds are local."""

import asyncio
from decimal import Decimal
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from fly.models.catalog import KEYS, load
from fly.review import history
from fly.review.brief import window
from fly.review.protocol import style_for
from fly.runtime import paired
from fly.runtime.comparison import compare
from fly.runtime.worker import Completion
from fly.store import Store
from tests.market.test_paper import T, book, mark, stream
from tests.test_decision_protocol import raw
from tests.test_model_adapters import reply
from tests.test_review_prompt import PRIOR
from tests.test_review_window import NOON
from tests.test_runtime_session import Controlled

SLOW, FAST = paired.STRATEGIES


def local(name, store):
    return Controlled(store)


def feed(pair, now):
    for row in stream(mark(now - T), book(now - T)):
        pair.add(row)
    pair.pulse(now + 1)


def wait(pair, now):
    for actor in pair.sessions.values():
        actor.worker.answer()
    pair.pulse(now + 10)
    pair.pulse(now + 11)


def recover(pair, now):
    for actor in pair.sessions.values():
        actor.alarm = (now, "RECOVERY")
    feed(pair, now)


class PairedTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "pair"

    def acknowledge_entry(self, pair, actor):
        # Only the filled account has an extra prompt before the recovery cut.
        self.assertIn("ENTRY_RESULT", actor.log["wake"]["reasons"])
        actor.worker.answer("WAIT", held=True)
        pair.pulse(T + 120)
        pair.pulse(T + 121)
        self.assertEqual(actor.log["result"]["outcome"], "ACCEPTED")

    def test_same_open_approval_depends_on_style_and_comparison_uses_settled_fills(self):
        with paired.open_pair(self.root, worker_factory=local, start_ms=T) as pair:
            feed(pair, T)
            left, right = pair.sessions.values()
            for actor in (left, right):
                actor.worker.answer(
                    "OPEN",
                    qty="0.03",
                    style_use="APPLIED",
                    plan=dict(
                        allow_adverse_add=False, max_added_qty="0", stop_mark_px="47500", risk_usd="20"
                    ),
                )
            pair.pulse(T + 10)
            pair.pulse(T + 111)
            self.assertFalse(left.state.account.qty)
            self.assertEqual(right.state.account.qty, Decimal("0.03"))
            self.acknowledge_entry(pair, right)
            for actor in (left, right):
                actor.alarm = (T + 500, "RECOVERY")
            for row in stream(mark(500, "48200"), book(500, "48199", "48201")):
                pair.add(row)
            pair.pulse(T + 501)
            left.worker.answer()
            right.worker.answer("CLOSE", qty="0.03", held=True, limit_px="48190", style_use="APPLIED")
            pair.pulse(T + 510)
            pair.pulse(T + 611)
            pair.close(T + 620)
        results = compare(self.root)
        a, b = (results["accounts"][key] for key in (SLOW, FAST))
        self.assertEqual(a["decisions"]["rejection_reasons"], {"FIRST_LIMIT": 1})
        self.assertEqual(a["closed"]["rounds"], 0)
        self.assertEqual(Decimal(a["equity_usd"]), 5000)
        self.assertEqual(b["closed"]["rounds"], 1)
        self.assertEqual(Decimal(b["closed"]["planned_risk_usd"]), 20)
        # Gross (48199 - 48001) * 0.03, taker fees 0.045% each way.
        net = Decimal("4.6413")
        self.assertEqual(Decimal(b["account"]["fees_usd"]), Decimal("1.2987"))
        self.assertEqual(Decimal(b["equity_usd"]), 5000 + net)
        self.assertEqual(Decimal(b["closed"]["net_per_planned_usd"]), net / 20)
        self.assertEqual(Decimal(b["after_costs"]["net_usd"]), net)
        for name in (SLOW, FAST):
            self.assertIn(name + ":MOCK", results["warnings"])
            self.assertEqual(results["accounts"][name]["model_costs"]["billed"], 0)

    def test_one_clock_distinct_prompts_accounts_and_protection(self):
        with paired.open_pair(self.root, worker_factory=local, start_ms=T) as pair:
            feed(pair, T)
            left, right = pair.sessions.values()
            self.assertIsNot(left.market, right.market)
            self.assertIsNot(left.worker, right.worker)
            a, b = (s.worker.requests[0] for s in (left, right))
            self.assertEqual(a["market_id"], b["market_id"])
            self.assertEqual(a["as_of"], b["as_of"])
            for key in ("session", "snapshot_hash", "style_hash", "template_hash"):
                self.assertNotEqual(a[key], b[key])
            for s, f, label, other in ((left, a, "保守型", "积极型"), (right, b, "积极型", "保守型")):
                self.assertEqual(s.state.account.initial_cash, 5000)
                self.assertIn(label, f["messages"][0]["content"])
                self.assertNotIn(other, json.dumps(f["messages"], ensure_ascii=False))
            left.worker.answer()
            right.worker.answer(
                "OPEN",
                qty="0.03",
                style_use="APPLIED",
                plan=dict(
                    allow_adverse_add=False, max_added_qty="0", stop_mark_px="47500", risk_usd="25"
                ),
            )
            pair.pulse(T + 10)
            pair.pulse(T + 111)
            self.assertEqual(right.state.account.qty, Decimal("0.03"))
            self.assertFalse(left.state.account.qty or left.state.fills or left.state.account.fees)
            self.acknowledge_entry(pair, right)
            recover(pair, T + 200)
            left.worker.answer()
            item = right.worker.requests[-1]
            self.assertIn("PROTECT", item["actions"])
            data = dict(
                id=item["id"],
                action="PROTECT",
                stop_mark_px="47700",
                why="保护已有仓位",
                next_min=5,
                ttl_ms=5000,
                plan_state="valid",
                style_use="APPLIED",
            )
            right.worker.ready = Completion("d-" + item["snapshot_hash"], "CANDIDATE", raw(data))
            pair.pulse(T + 210)
            pair.pulse(T + 311)
            self.assertEqual(right.state.plan.stop, Decimal("47700"))
            report = window(right.store, preview=True)
            usage = report["stats"]["adoption"]
            self.assertEqual(usage["applied_protect"], 1)
            self.assertEqual(usage["applied_unfilled"], 0)
            self.assertEqual(usage["applied_filled"], 1)
            self.assertFalse(report["stats"]["closed"])
            self.assertEqual(len(right.state.fills), 1)
            self.assertFalse(window(left.store, preview=True)["rounds"])
            pair.close(T + 320)
        with paired.open_pair(self.root, resume=True, worker_factory=local, start_ms=T + 500) as pair:
            feed(pair, T + 500)
            left, right = pair.sessions.values()
            self.assertFalse(left.state.plan)
            self.assertEqual(right.state.plan.stop, Decimal("47700"))
            self.assertEqual(right.state.account.qty, Decimal("0.03"))
            pair.close(T + 520)

    def test_worker_failure_is_local_and_restart_never_replays_an_old_reply(self):
        with paired.open_pair(self.root, worker_factory=local, start_ms=T) as pair:
            with patch.object(pair.sessions[SLOW].worker, "submit", side_effect=RuntimeError("private")):
                feed(pair, T)
            self.assertEqual(list(pair.sessions), [FAST])
            self.assertEqual(pair.failed, {SLOW: "RUNTIME_ERROR"})
            wait(pair, T)
            self.assertFalse(pair.sessions[FAST].pending)
            pair.close(T + 20)
            self.assertNotIn("private", json.dumps(pair.finalize("duration")))
        with paired.open_pair(self.root, resume=True, start_ms=T + 100) as pair:
            self.assertEqual(len(pair.sessions), 2)
            feed(pair, T + 100)
            self.assertFalse(pair.failed)
            self.assertEqual(len(pair.sessions[SLOW].state.fills), 0)
            results = [r["result"] for _, r in pair.sessions[SLOW].store.decision_log() if "result" in r]
            self.assertEqual(results[0]["reason"], "INTERRUPTED")
            pair.close(T + 120)

    def test_corrupt_side_is_never_reinitialized_or_mixed_into_the_other(self):
        with paired.open_pair(self.root, start_ms=T) as pair:
            with self.assertRaisesRegex(ValueError, "WRITER_ALREADY_ACTIVE"):
                with paired.open_pair(self.root, start_ms=T + 10, resume=True):
                    self.fail("second writer")
            feed(pair, T)
            pair.close(T + 10)
            retained = pair.sessions[SLOW].recorder.session
        broken = self.root / FAST / "paper.sqlite"
        broken.write_bytes(b"not a database")
        with paired.open_pair(self.root, start_ms=T + 100, resume=True) as pair:
            self.assertEqual(pair.failed, {FAST: "DATABASE_ERROR"})
            self.assertEqual(list(pair.sessions), [SLOW])
            self.assertEqual(pair.sessions[SLOW].recorder.session, retained)
            feed(pair, T + 100)
            pair.close(T + 110)
        self.assertEqual(broken.read_bytes(), b"not a database")
        report = compare(self.root)
        self.assertEqual(report["accounts"][FAST]["status"], "unavailable")
        self.assertEqual(report["accounts"][SLOW]["status"], "ok")
        self.assertIn("INCOMPLETE_PAIR", report["warnings"])
        self.assertEqual(broken.read_bytes(), b"not a database")

    def test_paid_worker_bills_only_its_side_with_no_real_transport(self):
        now = T + 1000
        frames = {}
        ready, release = Event(), Event()

        def transport(provider, endpoint, *args, **kwargs):
            system, _, data = endpoint[2]["messages"]
            rid = data["content"].split(" ", 1)[0].split("=")[-1]
            frames[rid] = system["content"]
            if "保守型" in system["content"]:
                ready.set()
                self.assertTrue(release.wait(timeout=5))
            return "OK", reply(
                provider, dict(id=rid, action="WAIT", next_min=5, why="等待", review="复核")
            )

        with (
            patch.dict(os.environ, {KEYS["deepseek"]: "offline-paired-placeholder"}, clear=True),
            patch("fly.models.transport.post", side_effect=transport),
            patch("fly.models.gateway.utc_ms", return_value=now),
            paired.open_pair(self.root, profile=load()[1]["deepseek"], start_ms=now) as pair,
        ):
            feed(pair, now)
            ids = {}
            for name, actor in pair.sessions.items():
                ids[name] = actor.pending.command["command_id"]
            left, right = pair.sessions.values()
            try:
                self.assertTrue(ready.wait(timeout=5))
                if right.worker.busy:
                    right.worker._pending[1].result(timeout=5)
                pair.pulse(now + 20)
                pair.pulse(now + 21)
                self.assertIsNone(right.pending)
                self.assertIsNotNone(left.pending)
            finally:
                release.set()
            left.worker._pending[1].result(timeout=5)
            pair.pulse(now + 50)
            pair.pulse(now + 51)
            self.assertEqual(len(frames), 2)
            self.assertNotEqual(pair.costs[SLOW].identity, pair.costs[FAST].identity)
            for name, other in ((SLOW, FAST), (FAST, SLOW)):
                receipt = pair.costs[name].receipt(ids[name])
                self.assertEqual(receipt["status"], "CANDIDATE")
                self.assertGreater(Decimal(receipt["cost"]), 0)
                self.assertIsNone(pair.costs[name].receipt(ids[other]))
            pair.close(now + 60)
        both = compare(self.root)["accounts"]
        priced = compare(self.root, cny_per_usd="7")["accounts"]
        for name in (SLOW, FAST):
            self.assertEqual(both[name]["model_costs"]["billed"], 1)
            self.assertEqual(both[name]["review_costs"]["billed"], 0)
            self.assertEqual(both[name]["after_costs"]["reason"], "CNY_PER_USD_REQUIRED")
            self.assertIsNone(both[name]["after_costs"]["net_usd"])
            price = Decimal(priced[name]["after_costs"]["model_usd"])
            self.assertGreater(price, 0)
            self.assertEqual(Decimal(priced[name]["after_costs"]["net_usd"]), price.copy_negate())
        with paired.open_pair(self.root, resume=True, allow_mock=True, start_ms=now + 100) as pair:
            self.assertEqual(len(pair.sessions), 2)
            for name, cid in ids.items():
                self.assertTrue(pair.costs[name].receipt(cid))
            pair.close(now + 110)

    def test_independent_review_scope_rollback_and_restart(self):
        profile = load()[1]["deepseek"]

        def settle(pair, now):
            for actor in pair.sessions.values():
                if actor.worker.busy:
                    actor.worker._pending[1].result(timeout=5)
            pair.pulse(now + 10)
            pair.pulse(now + 11)

        calls = {}

        def transport(provider, endpoint, *args, **kwargs):
            messages = endpoint[2]["messages"]
            if len(messages) == 3:
                rid = messages[2]["content"].split(" ", 1)[0].split("=")[-1]
                return "OK", reply(
                    provider, dict(id=rid, action="WAIT", next_min=5, why="等待", review="复核")
                )
            system, prompt = messages
            body = json.loads(prompt["content"])
            calls[body["id"]] = (system["content"], body["current_style"])
            return "OK", reply(provider, dict(PRIOR, id=body["id"]))

        with (
            patch.dict(os.environ, {KEYS["deepseek"]: "offline-paired-placeholder"}, clear=True),
            patch("fly.models.transport.post", side_effect=transport),
            patch("fly.models.gateway.utc_ms", return_value=NOON - 1000),
            paired.open_pair(self.root, start_ms=NOON - 1000, profile=profile) as pair,
        ):
            old = {}
            for name, actor in pair.sessions.items():
                old[name] = actor.recorder.texts
                asyncio.run(
                    actor.settings.update(
                        {"review": {"enabled": True, "mode": "fixed"}}, expected_revision=0
                    )
                )
            feed(pair, NOON - 1000)
            settle(pair, NOON - 1000)
            recover(pair, NOON)
            for name, actor in pair.sessions.items():
                asyncio.run(actor.settings.reviewer.poll(actor, lambda: NOON + 4))
                proposal = actor.pending_review
                self.assertIsNotNone(proposal)
                self.assertEqual(proposal["strategy"], name)
                self.assertEqual(calls[proposal["id"]][1], old[name].style)
                self.assertIn(old[name].system.splitlines()[-1], calls[proposal["id"]][0])
                self.assertIsNotNone(pair.costs[name].receipt("review-" + proposal["id"]))
            self.assertEqual(len(calls), 2)
            left, right = pair.sessions.values()
            # Even with otherwise correct session data, a proposal for a different
            # fixed identity cannot replace this account's root.
            right.pending_review["strategy"] = SLOW
            settle(pair, NOON)
            recover(pair, NOON + 500)
            self.assertEqual(left.recorder.texts.style, PRIOR["guidance"])
            self.assertEqual(left.review["rollback"], old[SLOW].style)
            self.assertEqual(right.recorder.texts, old[FAST])
            self.assertNotIn("rollback", right.review)
            self.assertEqual(left.recorder.texts.system, old[SLOW].system)
            left_id = left.review["id"]
            self.assertIsNone(history.latest(self.root / FAST, left.recorder.session))
            settle(pair, NOON + 500)
            pair.close(NOON + 530)
        reports = compare(self.root)["accounts"]
        for name in (SLOW, FAST):
            self.assertEqual(reports[name]["review_costs"]["billed"], 1)
            self.assertEqual(reports[name]["model_costs"]["billed"], 3)
            self.assertEqual(reports[name]["after_costs"]["reason"], "CNY_PER_USD_REQUIRED")
        with paired.open_pair(self.root, start_ms=NOON + 800, resume=True, allow_mock=True) as pair:
            left, right = pair.sessions.values()
            feed(pair, NOON + 800)
            self.assertEqual(left.review["id"], left_id)
            self.assertEqual(left.recorder.texts.style, PRIOR["guidance"])
            self.assertEqual(right.recorder.texts, old[FAST])
            pair.close(NOON + 825)
        for text in ("调整成积极型。", "改变风格。", "切换逐仓。"):
            with self.assertRaisesRegex(ValueError, "FIXED_REVIEW_STRATEGY"):
                style_for(text, strategy=SLOW)
        style_for("成交持续走强且失效条件明确时可更积极地寻找机会。", strategy=SLOW)

    def test_cli_collects_once_and_reports_both_without_a_billing_database(self):
        now = T

        async def source(archive, *, duration, with_history):
            nonlocal now
            self.assertFalse(with_history)
            self.assertEqual(duration, 1)
            feed(archive, now)
            archive.pulse(now + 2)
            now += 10
            return dict(archive.report(), stopped="duration")

        args = paired._args(["--out", str(self.root), "--mock", "--duration", "1", "--no-history"])
        with (
            patch.object(paired.cli, "collect", side_effect=source) as collector,
            patch.object(paired.cli, "wall_ms", side_effect=lambda: now),
            patch("fly.models.transport.post") as post,
        ):
            report = paired.execute(args)
            collector.assert_awaited_once()
            post.assert_not_called()
            self.assertEqual(report["failed"], {})
            for name in (SLOW, FAST):
                self.assertEqual(report["accounts"][name]["requests"], 1)
                self.assertEqual(report["comparison"]["accounts"][name]["status"], "ok")
                self.assertFalse((self.root / name / "costs.sqlite").exists())
                with Store(self.root / name / "paper.sqlite", readonly=True) as store:
                    self.assertTrue(store.verify())
            now += 100
            args.resume = True
            resumed = paired.execute(args)
            self.assertFalse(resumed["failed"])
            self.assertEqual(collector.await_count, 2)
            json.dumps(resumed, allow_nan=False)
            self.assertEqual(
                json.loads((self.root / "comparison.json").read_text()), resumed["comparison"]
            )
            for name in (SLOW, FAST):
                with Store(self.root / name / "paper.sqlite", readonly=True) as store:
                    last = [r["frame"] for _, r in store.decision_log() if "frame" in r][-1]
                    self.assertEqual(
                        resumed["comparison"]["accounts"][name]["style_hash"], last["style_hash"]
                    )
