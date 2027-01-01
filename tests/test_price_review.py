"""The AI must receive the registered price path and its own quote source."""

from fly.decision.context import Frozen, _trigger
from fly.decision.prompt import render
from fly.decision.wire import decode
from fly.market.model import canonical
from tests.market.test_paper import T, book, mark, trade
from tests.test_decision_protocol import raw, reply
from tests.test_entry_attention import _EntrySession, legacy_price_reviews
from tests.test_idle_wake import level


@legacy_price_reviews
class PriceReviewTests(_EntrySession):
    strategy = "aggressive"

    def tick(self, at, px, *, bid=None):
        self.feed(mark(at, str(px - 2)), book(at, str(px - 1 if bid is None else bid), str(px + 1)),
                  trade(at, str(at), "0.01", str(px)))
        self.actor.pulse(T + at + 1)

    def test_reclaim_has_no_first_leg_alert_and_rechecks_trade_not_midpoint(self):
        self.tick(0, 50960)
        item = self.worker.requests[0]
        prompt = item["messages"][-1]["content"]
        self.assertIn("回踩收回必须<=再用then接更高价", prompt)
        self.assertIn("突破回测反之", prompt)
        system = item["messages"][0]["content"]
        self.assertNotIn('"next_min":15', system)
        self.assertNotIn("45、60分钟", system)
        self.assertIn("45、60分钟", prompt)
        self.assertIn("10～20分钟短线", system)
        down = level("50950", operator="<=", check="depth")
        path = dict(down, value="50950.0", then=["50980"])
        self.worker.answer("WAIT", next_min=30, review="回踩后成交收回50980核对买盘", watch=[down, path])
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        self.assertEqual(self.actor.log["result"]["notes"]["watch_skipped"], {"split": 1})
        self.assertEqual(self.actor.watch.conditions, [dict(path, id="w2")])
        self.tick(20, 50949)
        self.tick(30, 50979)
        self.assertEqual(len(self.worker.requests), 1)
        self.tick(40, 50980, bid=50978)
        self.assertEqual(len(self.worker.requests), 2)
        body = self.worker.requests[-1]["messages"][-1]["content"]
        for part in ("price>=50980", "当时50980", "50950.0→50980", "现price=50980",
                     "中价50979.5", "标记50978", "勿换价源否认命中", "回踩后成交收回50980核对买盘"):
            self.assertIn(part, body)
        self.assertFalse(self.actor.state.orders)
        self.actor.close(T + 42)
        self.assertTrue(self.db.verify())

    def test_only_strict_prefixes_of_the_same_question_are_skipped_in_new_frames(self):
        self.tick(0, 50960)
        self.addCleanup(self.actor.close, T + 2)
        item = self.worker.requests[0]
        first = level("50980", check="depth")
        second = dict(first, then=["50970"])
        third = dict(first, then=["50970.00", "50990"])
        independent = [dict(first, metric="mid"), dict(first, direction="SHORT"),
                       dict(first, check="oi"), level("51000", check="depth")]
        watches = [third, second, first, *independent]
        data = raw(reply(0, id=item["id"], next_min=45, watch=watches)["reply"])
        current = decode(data, item)
        self.assertEqual(current["watch_skipped"], {"split": 2})
        self.assertEqual([x["id"] for x in current["watch"]], ["w1", "w4", "w5", "w6", "w7"])
        facts = self.actor.pending.ticket.frame.facts
        facts["idle_wait"].pop("path_rules")
        old = render(Frozen(canonical(facts)))
        self.assertIn("任一路径完成即复核", old["messages"][-1]["content"])
        legacy = decode(data, dict(item, idle_wait=old["idle_wait"]))
        self.assertEqual(len(legacy["watch"]), len(watches))

    def test_frozen_repeat_floor_only_changes_idle_wait_guidance(self):
        self.tick(0, 50960)
        self.addCleanup(self.actor.close, T + 2)
        facts = self.actor.pending.ticket.frame.facts
        for minutes in (45, 60):
            facts["idle_wait"]["repeat_floor"] = minutes
            prompt = render(Frozen(canonical(facts)))["messages"][-1]["content"]
            self.assertIn(f"本轮若仍等待，定时至少{minutes}分钟，已登记路径仍可提前触发", prompt)
            self.assertIn("其他动作next_min=3..15", prompt)

    def test_delayed_hits_compare_current_quote_on_same_feed_only(self):
        hit = dict(reason="watch", venue="hl", metric="mid", operator="<=", threshold="50950",
                   observed="50949", recv_ms=T, direction="LONG", check="depth")
        request = dict(at_ms=T + 900000, observations=[hit], unconfirmed=[dict(hit, count=1)])
        for prices, expected in (({"price": "50890", "mid": "50889.5"}, "50889.5"),
                                 ({"price": "50890"}, "未知")):
            live, old = _trigger(request, {}, T + 900000, entry_prices=prices)
            self.assertIn("当时50949", live)
            self.assertIn("现mid=" + expected, live)
            self.assertNotIn("现mid=", old)
