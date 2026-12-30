"""A price path is one idle review, never an order or an independent alert per leg."""

from decimal import Decimal

from fly.decision.wire import decode
from fly.market.reviews import Watch
from fly.review.opportunities import _watch_sample
from tests.market.test_paper import T, book, gap, mark, trade
from tests.test_decision_order_plan import PLAN
from tests.test_decision_protocol import raw, reply
from tests.test_entry_attention import _EntrySession

SHORT = dict(metric="price", operator=">=", value="49100", then=["49000"], direction="SHORT")


class PathTests(_EntrySession):
    strategy = "aggressive"

    def quote(self, at, price):
        self.feed(mark(at, str(price)), book(at, str(price - 1), str(price + 1)),
                  trade(at, str(at), "0.01", str(price)))
        self.actor.pulse(T + at + 1)

    def arm(self, *conditions):
        self.quote(0, 49013)
        self.worker.answer("WAIT", review="上冲后跌破49000评估短空", next_min=45, watch=list(conditions))
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        self.assertEqual(self.actor.log["result"]["outcome"], "ACCEPTED")

    def test_rejection_needs_both_prices_then_ai_can_short_with_protection(self):
        self.arm(SHORT)
        self.quote(20, 48999)  # Wrong order.
        self.quote(30, 49100)
        self.quote(40, 49060)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertFalse(self.actor.state.live())
        self.quote(50, 48979)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertFalse(self.actor.state.orders)
        event, = self.actor.log["wake"]["observations"]
        self.assertEqual((event["operator"], event["threshold"], event["path"], event["direction"]),
                         ("<=", "49000", ["49100", "49000"], "SHORT"))
        body = self.worker.requests[-1]["messages"][-1]["content"]
        for term in ("上冲后跌破49000评估短空", "原候选做空", "49100→49000", "当时48979", "反证"):
            self.assertIn(term, body)
        self.worker.answer("OPEN", direction="SHORT", limit_px="48970", plan=dict(PLAN, stop_mark_px="49300"))
        self.actor.pulse(T + 60)
        self.actor.pulse(T + 161)
        self.assertEqual(self.actor.state.account.qty, Decimal("-0.01"))
        self.assertEqual(self.actor.state.plan.stop, Decimal("49300"))
        self.actor.close(T + 162)
        self.assertTrue(self.db.verify())

    def test_checkpoint_partial_path_and_multiple_candidates(self):
        long = dict(SHORT, direction="LONG", then=["49060", "49100"])
        self.arm(long, SHORT)
        self.quote(30, 49100)
        self.quote(40, 49060)
        watch = self.actor.watch.to_dict()
        self.assertEqual(watch["steps"], {"w1": 2, "w2": 1})
        self.actor.watch = Watch.from_dict(watch)
        self.assertEqual(self.actor.watch.to_dict(), watch)
        with self.assertRaises(ValueError):
            Watch.from_dict(dict(watch, steps={"w1": 3}))
        self.assertEqual(len(self.worker.requests), 1)
        self.quote(50, 49102)
        self.assertEqual(len(self.worker.requests), 2)
        event, = self.actor.log["wake"]["observations"]
        self.assertEqual(event["path"], ["49100", "49060", "49100"])
        self.assertEqual(event["direction"], "LONG")
        self.assertEqual(_watch_sample([long]), ["hl.price>=49100→49060→49100 LONG"])
        self.assertFalse(self.actor.state.orders)
        self.actor.close(T + 52)
        self.assertTrue(self.db.verify())

    def test_no_confirmation_across_trade_gap(self):
        self.arm(SHORT)
        self.quote(30, 49100)
        self.feed(gap(40, "trade"), gap(45, "trade", False))
        self.quote(50, 48999)
        self.assertFalse(self.actor.watch.steps)
        self.assertEqual(len(self.worker.requests), 1)
        self.actor.close(T + 52)
        self.assertTrue(self.db.verify())

    def test_optional_confirmation_is_bounded_and_never_flattened(self):
        self.quote(0, 49013)
        item, = self.worker.requests
        def read(w, **overrides):
            data = reply(0, id=item["id"], watch=[w])["reply"]
            return decode(raw(data), dict(item, **overrides))["watch"]
        for path in ([], ["49100"], ["49101"], ["49060", "49020"], ["49060", "49100", "49000"],
                     ["0"], [49060], "49060"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "INVALID_WATCH"):
                read(dict(SHORT, then=path))
        with self.assertRaisesRegex(ValueError, "INVALID_WATCH"):
            read(dict(SHORT, direction="SELL"))
        with self.assertRaisesRegex(ValueError, "INVALID_WATCH"):
            read(SHORT, idle_wait=None)
        self.assertEqual(read(dict(metric="spread_bps", operator=">=", value="1")), [])
        self.assertEqual(read(dict(metric="price", operator=">=", value="49999", venue="binance")), [])
        self.actor.close(T + 2)
