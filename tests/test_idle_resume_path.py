"""Live outages break price paths even when the first reconnect packet is a trade."""

from fly.runtime.session import LiveSession
from fly.strategies import payload
from tests.market.test_paper import T, book, mark, trade
from tests.test_entry_attention import _EntrySession, legacy_price_reviews
from tests.test_runtime_session import Controlled


@legacy_price_reviews
class IdleResumePathTests(_EntrySession):
    strategy = "aggressive"

    def begin_path(self):
        self.feed(mark(0, "48850"), book(0, "48849", "48851"), trade(0, "start", "0.01", "48850"))
        self.actor.pulse(T + 1)
        path = dict(metric="price", operator="<=", value="48750", then=["48900"],
                    direction="LONG", check="flow")
        self.worker.answer("WAIT", next_min=45, review="回踩收回后复核成交", watch=[path])
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        self.feed(trade(30, "dip", "0.01", "48750"))
        self.actor.pulse(T + 31)
        self.assertEqual(self.actor.watch.steps, {"w1": 1})
        self.assertEqual(len(self.worker.requests), 1)

    def check_recovery(self, at):
        before = len(self.worker.requests)
        self.feed(trade(at, "rebound", "0.01", "48900"), mark(at, "48900"), book(at, "48899", "48901"))
        self.actor.pulse(T + at + 1)
        self.assertEqual(len(self.worker.requests), before + 1)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["RECOVERY"])
        body = self.worker.requests[-1]["messages"][-1]["content"]
        self.assertNotIn("已依次触达48750→48900", body)
        self.assertIn("上轮空仓快照", body)
        self.assertIn("当时登记1条提醒 LONG price≤$48750→≥$48900 flow", body)
        self.assertNotIn("价格路径已完成", body)
        self.assertFalse(self.actor.state.orders)
        self.actor.close(T + at + 2)
        self.assertTrue(self.db.verify())

    def test_restart_cannot_complete_a_pre_shutdown_path(self):
        self.begin_path()
        self.actor.close(T + 40)
        self.assertEqual(self.db.decision_checkpoint()["watch"]["steps"], {"w1": 1})
        self.worker = Controlled(self.db)
        self.actor = LiveSession(self.db, self.worker, start_ms=T + 500,
                                 payload=payload(self.strategy), resume=True)
        self.check_recovery(550)

    def test_stalled_live_actor_cannot_complete_a_pre_stall_path(self):
        self.begin_path()
        self.actor._clock = lambda: T
        self.actor.pulse(T + 6000)
        self.assertEqual(self.actor.stalls, 1)
        self.check_recovery(6100)
