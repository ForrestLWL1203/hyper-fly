"""The adverse-add example is hypothetical and uses only current executable depth."""

from copy import deepcopy
from decimal import Decimal as D
from unittest import TestCase

from fly.decision.add_preview import preview
from fly.matching import make_book
from tests.test_ai_exit import request
from tests.test_managed_protection import enter, flat, market


def held(short=False):
    state, _ = enter(flat(short), short, stop="101500" if short else "99000")
    return market(state, 100500 if short else 99500, short=short)


class AddPreviewTests(TestCase):
    def test_two_level_vwap_in_both_directions_and_stressed_exit_includes_both_fees(self):
        for short in (False, True):
            with self.subTest(short=short):
                s = held(short)
                if short:
                    s.book = make_book(
                        "short", [["100500", "0.0002"], ["100400", "1"]], [["100501", "1"]]
                    )
                else:
                    s.book = make_book(
                        "long", [["99499", "1"]], [["99500", "0.0002"], ["99600", "1"]]
                    )
                before = deepcopy(s)
                text = preview(s)
                self.assertIn("假设非指令", text)
                self.assertIn("0.001BTC(量+2.00%)", text)
                self.assertIn("均价改善0.82bp", text)
                # VWAP 99580/100420, stressed exit 98901/101601.5, 4.5bp per side.
                self.assertIn("-1.27USD" if short else "-0.77USD", text)
                self.assertLess(len(text), 90)
                self.assertEqual(s, before)

    def test_pending_add_reserves_authorization_but_not_hypothetical_fills(self):
        s = held()
        s.plan.max_added = D("0.0015")
        s, _ = request(s, "ADD", execution="ALO", limit_px="99300", qty="0.001", rest_ttl_ms=4000)
        self.assertIn("0.0005BTC(量+1.00%)", preview(s))
        s.plan.max_added = D("0.0011")  # Remaining 0.0001 BTC is below minimum notional.
        self.assertEqual(preview(s), "")

    def test_pending_adverse_order_also_reserves_short_window_capacity(self):
        s = held()
        for qty, expected in (("0.0245", "0.0005BTC"), ("0.025", "")):
            with self.subTest(qty=qty):
                reserved, rows = request(
                    s, "ADD", execution="ALO", limit_px="99300", qty=qty, rest_ttl_ms=4000
                )
                self.assertEqual(rows[0]["kind"], "APPROVED")
                if expected:
                    self.assertIn(expected, preview(reserved))
                else:
                    self.assertEqual(preview(reserved), "")

    def test_no_unfillable_or_misleading_illustrations(self):
        s = held()
        self.assertEqual(preview(flat()), "")
        self.assertEqual(preview(market(s, 100500)), "")
        for stream in ("Book", "Mark"):
            s.gaps = {stream}
            self.assertEqual(preview(s), "")
        s.gaps.clear()
        s.book.asks = [(D("99500"), D("0")), (D("99600"), D("0.0008"))]
        self.assertEqual(preview(s), "")
        s.book.asks.append((D("100010"), D("1")))
        self.assertEqual(preview(s), "")

    def test_no_preview_while_exiting_or_when_paused(self):
        s = held()
        s.mode = "PAUSED"
        self.assertEqual(preview(s), "")
        s.mode = "RUNNING"
        s.plan.trim = {"triggered": True}
        self.assertEqual(preview(s), "")

    def test_counts_stressed_risk_and_locked_profit_can_suppress_the_example(self):
        s = held()
        s.plan.adverse_intents = {f"spent{i}" for i in range(s.config.adverse_limit)}
        self.assertEqual(preview(s), "")
        s.plan.adverse_intents.clear()
        s.plan.profit_floor = D("5")
        self.assertEqual(preview(s), "")
        s.plan.profit_floor = None
        s.plan.target = D("60")  # Current stressed loss 59.43, after trial 60.11.
        self.assertEqual(preview(s), "")
