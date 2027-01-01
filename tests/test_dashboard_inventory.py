"""Position page and on-demand details, from committed simulated orders."""

from decimal import Decimal as D
from unittest import TestCase

from fly.dashboard import mapper
from fly.dashboard.decision_index import DecisionIndex
from fly.dashboard.inventory import Inventory
from fly.dashboard.positions import project
from fly.strategies import payload
from tests import test_conditional_engine, test_dashboard_api, test_decision_protocol
from tests.market.test_paper import T, book, mark, stream, trade
from tests.market.test_wake import clock
from tests.test_controls import send
from tests.test_decision_protection import PLAN
from tests.test_decision_protocol import reply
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
        self.open(execution="ALO", limit_px="47999", rest_ttl_ms=500, leverage=3)
        row, summary, detail = self.current()
        self.assertEqual(row["leverage"], 3)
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

    def test_partial_order_keeps_its_public_key_through_cancel_and_ack(self):
        self.partial()
        state = self.right.state
        (order,) = state.live()
        index = DecisionIndex()

        def read(s):
            return mapper.position(inventory(s).detail(order.plan_id, s), index, "v")

        initial = read(state)
        self.assertNotIn("cancelling", initial["orders"][0])
        self.assertEqual(initial["orders"][0]["id"], initial["fills"][0]["id"])
        waiting, _ = send(state, "Control", dict(
            action="MANUAL_CANCEL", account_version=state.version,
            plan_id=order.plan_id, order_id=order.order_id,
        ))
        pending = read(waiting)
        (live,) = pending["orders"]
        (partial,) = pending["fills"]
        self.assertTrue(live["cancelling"])
        self.assertFalse(live["cancelable"])
        self.assertEqual((live["id"], live["filled"], live["qty"]),
                         (partial["id"], partial["qty"], partial["requested"]))
        settled, _ = send(waiting, "Clock", {}, delta=100)
        done = read(settled)
        self.assertEqual(done["orders"], [])
        self.assertEqual(done["fills"], [dict(partial, cancelled=True)])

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
        self.open(plan=dict(take_profit=dict(limit_px="49000")))
        (submitting,) = mapper.position(self.current()[2], DecisionIndex(), "v")["orders"]
        self.assertTrue(submitting["submitting"])
        self.assertNotIn("cancelling", submitting)
        self.pair.pulse(T + 212)
        row, summary, detail = self.current()
        self.assertEqual((row["pending"], row["tp"], row["stop"]), (1, 49000, 47500))
        self.assertEqual((summary["opens"], summary["pending"]), (1, 1))
        (attached,) = detail["orders"]
        self.assertEqual(attached["id"], submitting["id"])
        self.assertNotIn("submitting", attached)
        self.assertEqual((attached["action"], attached["cancelable"]), ("TP", True))


class EntryAttribution(TestCase):
    paper = test_decision_protocol.ProtocolTests.paper

    def setUp(self):
        test_decision_protocol.ProtocolTests.setUp(self)
        self.init = dict(kind="Init", payload=payload("conservative"))

    def test_attached_targets_and_initial_stop_follow_filled_open_after_requote(self):
        single = dict(take_profit=dict(limit_px="48500"))
        exact = dict(take_profits=[
            dict(limit_px=px, qty="0.005") for px in ("48500", "48600")
        ])
        interval = dict(take_profits=dict(lo="48500", hi="48600", qty="0.009", count=3))
        fallback = dict(
            execution="ALO", limit_px="47998", rest_ttl_ms=100,
            on_expiry=dict(action="IOC_REMAINDER", limit_px="48005", until_ms=T + 10000),
        )
        for targets, options in ((single, {}), (exact, fallback), (interval, {})):
            with self.subTest(targets=targets):
                depth = book(0)
                depth[2]["asks"].append(["49000", "1"])
                result = self.paper(
                    mark(0), depth,
                    (1100, "trade", dict(tid="high", px="48501", side="BUY", qty="0.01")),
                    clock(1400),
                    replies=[
                        reply(10, "OPEN", leverage=3, plan=PLAN, limit_px="47999", execution="ALO", rest_ttl_ms=10000),
                        reply(300, "CANCEL", order_id="o1", review_after_cancel=True),
                        reply(500, "OPEN", leverage=3, plan=dict(PLAN, **targets), replaces_order_id="o1", **options),
                    ],
                )
                pid, cancellation, entry = (d["command_id"] for d in result["decisions"])
                state = self.state
                self.assertEqual(state.orders[state.fills[0]["order_id"]].origin,
                                 "EXPIRY" if options else "REPLACE")
                detail = inventory(state).detail(pid, state)
                self.assertEqual([(f["action"], f["decisionId"]) for f in detail["fills"]],
                                 [("TP", entry), ("OPEN", entry)])
                _, (row,) = project(state, self.records, {1: state.config.leverage})
                self.assertEqual(row["id"], pid)
                self.assertEqual(row["leverage"], 3)
                self.assertEqual(row["orders"][-1]["decisionId"], pid)
                self.assertEqual(row["events"][-1]["decisionId"], cancellation)
                self.assertEqual({o["decisionId"] for o in row["orders"][:-1]}, {entry})
                self.assertEqual({e["decisionId"] for e in row["events"][:-1]}, {entry})


class InventoryIndex(TestCase):
    def test_conditional_ioc_only_submits_after_its_last_trigger(self):
        case = test_conditional_engine.ConditionalEngineTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        state = case.arm()

        def current(s):
            detail = inventory(s).detail(s.plan.plan_id, s)
            order, = mapper.position(detail, DecisionIndex(), "v")["orders"]
            return order

        armed = current(state)
        self.assertIn("condition", armed)
        self.assertNotIn("submitting", armed)
        for at, px in ((1030, 47950), (1040, 48020)):
            state, _ = test_conditional_engine.tick(state, at, test_conditional_engine.trade(at, px))
        submitted = current(state)
        self.assertEqual(submitted["id"], armed["id"])
        self.assertTrue(submitted["submitting"])
        self.assertNotIn("condition", submitted)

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
