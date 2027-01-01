"""Exercise the entry instructions in the actual paper worker requests."""

from fly.decision.context import Frozen
from fly.decision.prompt import render
from fly.market.model import canonical
from tests.market.test_paper import T, book
from tests.test_conditional_session import proposal, tick
from tests.test_entry_attention import _EntrySession


class EntryPriorityTests(_EntrySession):
    strategy = "aggressive"

    def test_execution_precedes_review_without_a_sample_trading_signal(self):
        self.feed(*tick(0, 48000))
        self.actor.pulse(T + 1)
        self.addCleanup(self.actor.close, T + 2)
        body = self.worker.requests[0]["messages"][-1]["content"]
        positions = [body.index(term) for term in (
            "现在入场用OPEN单笔IOC", "只差成交价用OPEN挂GTC或ALO",
            "只差HL成交价路径则预授权", "空仓无单WAIT只定时",
        )]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn("可选watch", body)
        self.assertIn("区间用zone", body)
        self.assertIn("min_flow_pct", body)
        self.assertIn("按推理和下单期间可能的位移", body)
        self.assertNotIn("5m主买占比高于15m且过半", body)
        self.assertNotIn('"value":"100"', body)
        # Re-rendering old frozen frames must retain their exact wire examples.
        facts = self.actor.pending.ticket.frame.facts
        self.assertEqual(facts.pop("entry_timing"), 1)
        legacy = render(Frozen(canonical(facts)))["messages"][-1]["content"]
        self.assertIn("5m主买占比高于15m且过半", legacy)
        self.assertIn('"value":"100"', legacy)

    def test_armed_entry_skips_routine_approval_and_notifies_only_after_fill(self):
        self.feed(*tick(0, 48000))
        self.actor.pulse(T + 1)
        self.worker.answer("OPEN", **proposal(
            trigger=dict(operator=">=", value="48060", ttl_ms=300000), next_min=3,
        ))
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        for at in range(3000, 180001, 3000):
            self.feed(*tick(at, 48000))
            self.actor.pulse(T + at + 1)
        self.actor.pulse(T + 180011)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 900010)
        self.assertEqual(self.actor.state.live()[0].valid_until_ms, T + 300010)
        self.feed(*tick(180050, 48060), book(180160, "48059", "48061"))
        self.actor.pulse(T + 180201)
        self.assertEqual(len(self.actor.state.fills), 1)
        self.assertEqual(self.actor.state.plan.stop, 47500)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["ENTRY_RESULT"])
        self.assertTrue(self.worker.requests[-1]["held"])
        self.actor.close(T + 180202)
        self.assertTrue(self.db.verify())
