"""A new authorization cannot compound itself by splitting, reloading or repricing."""

from dataclasses import replace
from decimal import Decimal as D
from unittest import TestCase

from fly.add_guard import allowance, WINDOW_MS
from fly.decision.ledger import project
from fly.decision.prompt import render
from fly.decision.wire import decode
from fly.store import _pack, _unpack
from tests import test_execution_plan as ep
from tests.test_ai_exit import request
from tests.test_controls import send
from tests.test_decision_protocol import raw, reply
from tests.test_gtc_matching import leg
from tests.test_managed_protection import enter, flat, market, up


def held(short=False):
    s, _ = enter(flat(short), short, qty="0.02")
    return market(s, 100500 if short else 99500, short=short)


def add(s, qty):
    return request(s, "ADD", position_policy=1, execution="IOC", qty=qty, limit_px=str(s.mark))


class PaceTests(TestCase):
    def test_single_and_split_increases_use_a_non_compounding_base(self):
        for short in (True, False):
            with self.subTest(short=short):
                s = held(short)
                s, rows = add(s, "0.015")  # 75% of the position
                self.assertEqual(rows[0]["reason"], "ADVERSE_PACE")
                self.assertEqual(abs(s.account.qty), D("0.02"))
                s, rows = add(s, "0.008")
                self.assertEqual(rows[0]["kind"], "APPROVED")
                self.assertEqual(allowance(s).remaining, D("0.002"))
                s, rows = add(_unpack(_pack(s)), "0.004")
                self.assertEqual(rows[0]["reason"], "ADVERSE_PACE")
                s, _ = add(s, "0.002")
                self.assertEqual(abs(s.account.qty), D("0.030"))
                self.assertEqual(len(s.plan.adverse_intents), 2)
                self.assertFalse(allowance(s).remaining)
                view = project(s, [])
                self.assertNotIn("ADD", view["actions"])
                self.assertTrue({"REDUCE", "CLOSE"}.issubset(view["actions"]))
                self.assertNotIn(" 可逆势", " ".join(view["lines"]))
                a, b = [r["time_ms"] for r in s.fills[1:]]
                self.assertEqual(allowance(replace(s, now=a+WINDOW_MS-1)).remaining, 0)
                self.assertEqual(allowance(replace(s, now=a+WINDOW_MS)).remaining, D("0.012"))
                self.assertEqual(allowance(replace(s, now=b+WINDOW_MS)).remaining, D("0.015"))

    def test_aggressive_roll_is_not_subject_to_an_adverse_size_limit(self):
        s = up()
        s, rows = request(s, "ADD", position_policy=1, execution="IOC", limit_px="104000",
                          qty="0.03", stop_mark_px="103500")
        self.assertEqual(rows[0]["kind"], "APPROVED")
        self.assertEqual(s.account.qty, D("0.08"))
        self.assertEqual(allowance(s).filled, 0)

    def test_partial_gtc_and_cancel_ack_keep_exact_reservation(self):
        s = market(held(), 99500, size="0.003")
        s, _ = request(s, "ADD", position_policy=1, execution="GTC",
                       limit_px="99500", qty="0.008", rest_ttl_ms=5000)
        order, = s.live()
        self.assertEqual((allowance(s).filled, allowance(s).pending), (D("0.003"), D("0.005")))
        s, _ = request(s, "CANCEL", order_id=order.order_id)
        self.assertEqual(s.orders[order.order_id].status, "CANCEL_PENDING")
        self.assertEqual(allowance(s).remaining, D("0.002"))
        s, _ = send(s, "Clock", {}, s.config.cancel_latency_ms)
        self.assertEqual(allowance(s).remaining, D("0.007"))
        self.assertEqual(len(s.plan.adverse_intents), 1)

    def test_fallback_shares_reservation_and_keeps_original_intent(self):
        s = held()
        auth = dict(action="IOC_REMAINDER", limit_px="99500", until_ms=s.now+4000)
        s, _ = request(s, "ADD", position_policy=1, execution="ALO", limit_px="99400",
                       qty="0.009", rest_ttl_ms=200, on_expiry=auth)
        self.assertEqual(allowance(s).pending, D("0.009"))
        s, _ = send(s, "Clock", {}, 260)
        self.assertEqual((allowance(s).filled, allowance(s).pending), (D("0.009"), 0))
        self.assertEqual(s.orders[s.fills[-1]["order_id"]].origin, "EXPIRY")
        self.assertEqual(len(s.plan.adverse_intents), 1)

    def test_open_ladder_is_checked_after_primary_fill_with_old_replay_unchanged(self):
        for current in (False, True):
            with self.subTest(current=current):
                s = flat()
                s, _ = request(
                    s, "OPEN", direction="LONG", plan_id="p", batch_id="b",
                    plan=dict(allow_adverse_add=True, max_added_qty="0.1",
                              stop_mark_px="99000", risk_usd="90"),
                    legs=[leg(qty="0.001"),leg("b", limit_px="99999", qty="0.040")],
                    **({"position_policy": 1} if current else {}),
                )
                self.assertEqual(s.account.qty, D("0.001"))
                packed = _pack(s)
                self.assertEqual("position_policy" in str(packed), current)
                s, _ = send(_unpack(packed), "Trade", dict(
                    coin="BTC", tid="through", px="99998", qty="1", aggressor="SELL",
                    block_time=s.now + 1,
                ))
                self.assertEqual(s.account.qty, D("0.001" if current else "0.041"))
                if current:
                    self.assertEqual(s.orders[s.orders[s.fills[0]["order_id"]].command_id + "/b"].reason,
                                     "ADVERSE_PACE")

    def test_restore_cannot_refill_recent_budget(self):
        s, _ = add(held(), "0.008")
        s, _ = request(s, "REDUCE", qty="0.004", execution="IOC", limit_px="99490")
        self.assertEqual(allowance(s).remaining, 0)
        s, log = request(s, "MANAGE", plan_id=s.plan.plan_id, restore_qty="0.004",
                         add=[ep.price(99400, "0.004")])
        self.assertEqual(log[0]["reason"], "ADVERSE_PACE")
        self.assertEqual(s.plan.restored, 0)

    def test_real_frame_and_replay_veto_batches_without_side_effects(self):
        for row in (
            ep.manage(add=[ep.price(47900,"0.003"), ep.price(47800,"0.003")],
                      stop_mark_px="47600", trim=dict(mark_px="47800", qty="0.002")),
            reply(300, "ADD", held=True, qty="0.0075", limit_px="47951"),
        ):
            case = ep.ManagementTests()
            self.addCleanup(case.doCleanups)
            s = case.run_plan(row, reply(650, held=True), plan=dict(ep.PLAN, max_added_qty="0.03"),
                              quotes=(ep.mark(240,"47950"), ep.book(240,"47949","47951")))
            self.assertEqual(case.results[1]["reason"], "ADVERSE_PACE")
            self.assertFalse(s.live() or s.plan.trim)
            self.assertEqual(s.plan.stop, 47500)
            frozen, item = next((f, i) for f, i in case.cuts
                                if "逆势加仓超出滚动额度" in str(f.facts["ledger"]["changes"]))
            self.assertEqual(render(frozen), item)
            prompt = item["messages"][-1]["content"]
            self.assertIn("均价改善", prompt)
            self.assertIn("逆势加仓超出滚动额度", prompt)
            self.assertNotIn("当时可减", prompt)
            self.assertIn("先撤全部增仓", prompt)
            msg = dict(row["reply"], id=item["id"])
            for flag in (0, 1, None):
                with self.assertRaises(ValueError):
                    decode(raw(dict(msg, position_policy=flag)), item)
            trim = dict(ep.manage(trim=None)["reply"], id=item["id"])
            with self.assertRaises(ValueError):
                decode(raw(trim), dict(item, defensive_trim=None))
