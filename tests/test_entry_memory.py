"""One prior observation for paper entry review, separate from authorization."""

from unittest import TestCase

from fly.decision.entry_memory import comparison_line, remember, snapshot, validate
from fly.decision.recorder import Recorder
from tests.market.test_paper import T
from tests.test_conditional_session import tick
from tests.test_entry_attention import _EntrySession, legacy_price_reviews
from tests.test_idle_wake import level


@legacy_price_reviews
class EntryMemoryTests(_EntrySession):
    strategy = "aggressive"

    def begin(self):
        self.feed(*tick(0, 48000))
        self.actor.pulse(T + 1)
        self.assertNotIn("上轮空仓快照", self.worker.requests[0]["messages"][-1]["content"])
        self.feed(*tick(5, 48010))  # Already moved by the time the reply arrives.
        self.worker.answer("WAIT", next_min=30, review="上破48500核对买盘",
                           watch=[level(check="depth"), level("48700", check="oi")])
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        self.assertEqual(self.actor.log["result"]["outcome"], "ACCEPTED")
        return self.db.decision_checkpoint()

    def hit(self):
        self.feed(*tick(1000, 48500))
        self.actor.pulse(T + 1001)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertFalse(self.actor.state.orders)
        return self.worker.requests[-1]["messages"][-1]["content"]

    def finish(self):
        self.actor.close(T + 1100)
        self.assertTrue(self.db.verify())

    def test_actual_trigger_gets_dispatch_price_and_only_its_comparison(self):
        cp = self.begin()
        self.assertEqual(cp["entry_reference"]["count"], 2)
        message = self.hit()
        history, = (s for s in message.splitlines() if s.startswith("上轮空仓快照"))
        for term in ("1秒前", "仅对照", "HL买卖47999/48001", "成交48000", "前5档买卖额"):
            self.assertIn(term, history)
        for term in ("48010", "48500", "48700", "OI", "主动成交"):
            self.assertNotIn(term, history)
        for term in ("上破48500核对买盘", "原候选做多", "当时48500", "买卖48499/48501"):
            self.assertIn(term, message)
        self.worker.answer("WAIT", next_min=30, review="缺少买盘", watch=[level("49000", check="oi")])
        self.actor.pulse(T + 1010)
        self.actor.pulse(T + 1011)
        # Same-side renewal was filtered. Do not present a discarded rule as registered.
        self.assertFalse(self.actor.watch.conditions)
        self.assertEqual(self.db.decision_checkpoint()["entry_reference"],
                         dict(at_ms=T + 1000, count=0, paths=[], values=dict(bid="48499", ask="48501")))
        self.finish()

    def test_failed_recheck_does_not_replace_last_accepted_wait(self):
        cp = self.begin()
        self.hit()
        self.worker.answer("WAIT", id="incorrect", why="未确认", next_min=30)
        self.actor.pulse(T + 1010)
        self.actor.pulse(T + 1011)
        after = self.db.decision_checkpoint()
        self.assertEqual(self.actor.log["result"]["outcome"], "REJECTED")
        self.assertEqual(after["entry_reference"], cp["entry_reference"])
        self.assertEqual(after["recorder"]["prior"], cp["recorder"]["prior"])
        self.finish()

    def test_new_comparison_legacy_checkpoint_and_bad_values(self):
        cp = self.begin()
        self.assertNotIn("entry_reference", cp["recorder"])  # Old readers accept these keys.
        rec = Recorder(None, session=cp["recorder"]["session"])
        rec.restore(cp["recorder"])
        self.assertNotIn("entry_reference", rec.to_dict())
        saved = self.actor.recorder.to_dict()
        rec.restore(saved)
        self.assertEqual(rec.to_dict(), saved)
        for bad in ({"extra": "text"}, {"ask": "buy now"}, {"buy5": "101"}, {"oi": "-1"}):
            with self.assertRaises(ValueError):
                rec.restore(dict(saved, entry_reference=dict(saved["entry_reference"], values=bad)))
        self.finish()


class EntryEvidenceTests(TestCase):
    def test_comparison_matches_fresh_complete_streams_and_keeps_sample_bounded(self):
        health = {k: dict(status="ok", age_ms=0) for k in ("book", "trade", "oi", "mark")}
        window = dict(full_history=True, prints=2, quote_volume="160000", buy_pct="42.1")
        hl = dict(health=health, context=dict(oi="10212", mark="48005"),
                  book=dict(mid="48001", bids=dict(top5_quote="200000")),
                  flow=dict(last_px="48000", seconds={"900": window, "300": dict(window, full_history=False)}))
        rules = [
            dict(level(metric="mid", check="flow"), id="w1"),
            dict(level(metric="mark", check="depth"), id="w2"),
            dict(level(check="oi"), id="w3"),
        ]
        market = dict(venues=dict(hl=hl))
        ref = remember(T, snapshot(market), rules)
        validate(ref)
        self.assertEqual(len(ref["paths"]), 2)
        line = comparison_line(ref, T + 1800000, [])
        for term in ("当时登记3条提醒", "仅列前两条", "中价48001", "标记48005", "15m成交160k USD 主买42.1%",
                     "5m主动成交未知", "前5档买卖额200k/缺"):
            self.assertIn(term, line)
        self.assertNotIn("OI", line)
        # All valid conditions still have data if an unsampled one actually fires.
        third = comparison_line(ref, T + 1800000, rules[2:])
        self.assertIn("成交48000 OI 10212 BTC", third)
        self.assertNotIn("前5档", third)
        health["trade"]["status"] = "gap"
        health["book"].pop("age_ms")
        health["oi"]["status"] = "stale"
        self.assertEqual(snapshot(market), {"mark": "48005"})
