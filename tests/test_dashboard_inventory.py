"""Position page and on-demand details, from committed simulated orders."""

from decimal import Decimal as D
from unittest import TestCase

from fly.dashboard.inventory import Inventory
from tests import test_dashboard_api
from tests.market.test_paper import T, book, stream, trade
from tests.test_controls import send
from tests.test_managed_protection import enter, flat, market


def inventory(state):
    result = Inventory(state, {state.config_version: state.config.leverage})
    result.revalue(state, True)
    return result


class PairedInventory(TestCase):
    setUp = test_dashboard_api.PaperDashboard.setUp
    open = test_dashboard_api.PaperDashboard.open

    def current(self):
        state = self.right.state
        view = inventory(state)
        page = view.page("all", 1, "", 0)
        self.assertEqual(page["counts"], dict(all=1, active=1, closed=0))
        (row,) = page["rows"]
        self.assertTrue(set(row).isdisjoint(("orders", "events", "fills", "fees", "funding")))
        self.assertEqual(row["accountVersion"], state.version)
        return row, page["summary"], view.detail(row["id"], state)

    def test_pending_has_no_exposure_or_open_then_zero_fill_expiry_disappears(self):
        self.open(execution="ALO", limit_px="47999", rest_ttl_ms=500)
        row, summary, detail = self.current()
        self.assertEqual((row["status"], row["qty"], row["notional"]), ("pending", 0, 0))
        self.assertEqual((row["entry"], row["price"], row["pnl"]), (47999, 48000, None))
        self.assertEqual(row["progress"], dict(filled=0, qty=D(".03")))
        self.assertEqual((summary["pending"], summary["holding"]), (1, 0))
        self.assertEqual((summary["opens"], summary["longs"], summary["shorts"]), (0, 0, 0))
        self.assertEqual(detail["fills"], [])
        (order,) = detail["orders"]
        self.assertTrue(order["cancelable"])
        self.pair.pulse(T + 711)
        view = inventory(self.right.state)
        page = view.page("all", 1, "", 0)
        self.assertEqual(page["rows"], [])
        self.assertEqual(page["counts"], dict(all=0, active=0, closed=0))
        self.assertEqual((page["summary"]["opens"], page["summary"]["pending"]), (0, 0))
        self.assertIsNone(view.detail(row["id"], self.right.state))

    def partial(self):
        self.open(execution="ALO", limit_px="47999", rest_ttl_ms=500)
        for row in stream(trade(200, "a", "0.004"), book(210), trade(250, "b", "0.003")):
            self.pair.add(row)
        self.pair.pulse(T + 260)
        self.assertEqual(len(self.right.state.fills), 2)

    def test_two_fills_share_one_row_and_keep_original_size_after_partial_expiry(self):
        self.partial()
        row, summary, detail = self.current()
        self.assertEqual(row["progress"], dict(filled=D(".005"), qty=D(".03")))
        self.assertEqual((row["status"], row["qty"], row["notional"]), ("held", D(".005"), 240))
        self.assertEqual((summary["opens"], summary["holding"], summary["pending"]), (1, 1, 1))
        (order,) = detail["orders"]
        (fill,) = detail["fills"]
        self.assertEqual((order["id"], order["qty"], order["filled"]), (fill["id"], D(".03"), D(".005")))
        self.assertEqual((fill["at"], fill["price"], fill["role"]), (T + 250, 47999, "Maker"))
        self.assertEqual((fill["fee"], fill["pnl"]), (detail["fees"], -detail["fees"]))
        self.assertFalse(fill["cancelled"])

        self.pair.pulse(T + 711)
        row, summary, detail = self.current()
        self.assertEqual((row["qty"], row["pending"], summary["opens"]), (D(".005"), 0, 1))
        self.assertNotIn("progress", row)
        self.assertEqual(detail["orders"], [])
        (entry,) = detail["fills"]
        self.assertEqual((entry["qty"], entry["requested"], entry["cancelled"]), (D(".005"), D(".03"), True))

    def test_complete_entry_keeps_one_fill_and_no_active_order(self):
        self.partial()
        for row in stream(book(270), trade(280, "c", "0.025")):
            self.pair.add(row)
        self.pair.pulse(T + 290)
        row, summary, detail = self.current()
        self.assertEqual((row["qty"], row["pending"], summary["opens"]), (D(".03"), 0, 1))
        self.assertNotIn("progress", row)
        self.assertEqual(detail["orders"], [])
        (entry,) = detail["fills"]
        self.assertEqual((entry["qty"], entry["requested"], entry["cancelled"]), (D(".03"), D(".03"), False))
        self.assertEqual(entry["decisionId"], row["id"])

    def test_attached_take_profit_is_cancellable_but_stop_is_separate(self):
        self.open(plan=dict(take_profit=dict(limit_px="49000", rest_ttl_ms=50000)))
        self.pair.pulse(T + 212)
        row, summary, detail = self.current()
        self.assertEqual((row["pending"], row["tp"], row["stop"]), (1, 49000, 47500))
        self.assertEqual((summary["opens"], summary["pending"]), (1, 1))
        (attached,) = detail["orders"]
        self.assertEqual((attached["action"], attached["cancelable"]), ("TP", True))


class InventoryIndex(TestCase):
    def test_one_taker_order_across_levels_uses_volume_weighted_price(self):
        state, _ = send(
            flat(),
            "Book",
            dict(book_id="levels", bids=[["99998", "1"]], asks=[["99999", "0.02"], ["100000", "1"]]),
        )
        state, _ = enter(state)
        self.assertEqual(len(state.fills), 2)
        view = inventory(state)
        (fill,) = view.detail(view.current, state)["fills"]
        self.assertEqual((fill["role"], fill["qty"], fill["price"]), ("Taker", D(".05"), D("99999.6")))
        self.assertEqual(fill["fee"], sum(f["fee"] for f in state.fills))

    def test_manual_close_reconciles_funding_and_never_appears_as_an_ai_action(self):
        state, _ = enter(flat())
        state, _ = send(
            state, "FundingSettled", dict(settlement_ms=state.now + 1, oracle_px="100000", rate="0.0001")
        )
        state, _ = send(state, "Control", dict(action="FLATTEN_STOP"))
        view = inventory(state)
        page = view.page("closed", 1, "", 0)
        (row,) = page["rows"]
        self.assertTrue(set(row).isdisjoint(("accountVersion", "stop", "tp", "notional")))
        detail = view.detail(row["id"], state)
        close, entry = detail["fills"]
        self.assertEqual((close["action"], close["decisionId"]), ("MANUAL", None))
        self.assertEqual(detail["funding"], D("-.5"))
        self.assertEqual(close["pnl"] + entry["pnl"] + detail["funding"], row["pnl"])
        self.assertEqual(detail["realized"], page["summary"]["realized"])

    def test_quotes_revalue_current_only_and_never_estimate_a_stale_mark(self):
        state, _ = enter(flat())
        view = inventory(state)
        state, _ = send(state, "Mark", dict(mark="100400"))
        view.revalue(state, True)
        (row,) = view.page("active", 1, "", 0)["rows"]
        self.assertEqual((row["price"], row["pnl"], row["notional"]), (100400, 20, 5020))
        view.revalue(state, False)
        page = view.page("active", 1, "", 0)
        (row,) = page["rows"]
        self.assertEqual((row["price"], row["pnl"], row["notional"]), (None, None, None))
        self.assertIsNone(page["summary"]["equity"])
        self.assertEqual(row["qty"], D(".05"))

    def test_page_counts_time_boundary_direction_and_link_to_older_round(self):
        state = flat()
        for i in range(21):
            short = bool(i % 2)
            state = market(state, 100000, short=short)
            state, _ = enter(state, short, risk="45", qty="0.02")
            self.assertTrue(state.account.qty)
            if i < 20:
                state, _ = send(state, "Control", dict(action="FLATTEN_STOP"))
                state, _ = send(state, "Control", dict(action="RESUME"))
        view = inventory(state)
        first, second, last = (view.page("all", n, "", 0) for n in (1, 2, 99))
        self.assertEqual(first["counts"], dict(all=21, active=1, closed=20))
        self.assertEqual((len(first["rows"]), len(second["rows"]), len(last["rows"])), (8, 8, 5))
        rows = first["rows"] + second["rows"] + last["rows"]
        self.assertEqual(len({r["id"] for r in rows}), 21)
        self.assertEqual(rows, sorted(rows, key=lambda r: r["opened"], reverse=True))
        self.assertEqual(view.page("all", 1, "", 0, focus=rows[-1]["id"]), last)
        boundary = rows[8]["opened"]
        self.assertEqual(view.page("all", 2, "", boundary)["rows"], [rows[8]])
        self.assertEqual(view.page("all", 2, "", boundary + 1)["page"], 1)
        self.assertEqual(view.page("all", 1, "LONG", 0)["counts"], dict(all=11, active=1, closed=10))
        shorts = view.page("closed", 2, "SHORT", 0)
        self.assertEqual(shorts["counts"], dict(all=10, active=0, closed=10))
        self.assertEqual(shorts["rows"], [r for r in rows if r["side"] == "SHORT"][8:])
        self.assertEqual(shorts["summary"], first["summary"])
