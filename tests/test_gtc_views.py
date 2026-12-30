"""Mixed liquidity and batched decisions through the paper dashboard and review."""

from decimal import Decimal as D
from unittest import TestCase

from fly.dashboard.decision_index import DecisionIndex
from fly.report import summary
from fly.review.brief import window
from fly.runtime.worker import Completion
from tests import test_dashboard_api, test_dashboard_decisions, test_dashboard_inventory
from tests.market.test_paper import T, book, gap, stream, trade
from tests.test_decision_protocol import raw


def target(price):
    return dict(qty="0.01", limit_px=str(price), rest_ttl_ms=5000)


def limit(price, qty="0.01"):
    return dict(target(price), qty=qty, execution="GTC")


class ExecutionViews(TestCase):
    open = test_dashboard_api.PaperDashboard.open
    current = test_dashboard_inventory.PairedInventory.current
    refresh = test_dashboard_decisions.DecisionFeedTests.refresh

    def setUp(self):
        test_dashboard_api.PaperDashboard.setUp(self)
        self.index = DecisionIndex()

    def manage(self, **fields):
        self.pair.pulse(T + 211)  # Include attached target receipts in the entry review.
        item = self.right.worker.requests[-1]
        data = dict(
            id=item["id"], action="MANAGE", why="核对调仓", next_min=5, ttl_ms=5000,
            plan_state="valid", style_use="APPLIED", **fields,
        )
        cid = "d-" + item["snapshot_hash"]
        self.right.worker.ready = Completion(cid, "CANDIDATE", raw(data))
        self.pair.pulse(T + 220)
        self.pair.pulse(T + 221)
        return cid

    def report(self):
        return summary(self.right.state, self.right.store.records())

    def test_gtc_taker_then_maker_same_order_quantity_average_and_actual_fees(self):
        for row in stream(book(5, sell_qty="0.01")):
            self.pair.add(row)
        self.open(execution="GTC", limit_px="48001", rest_ttl_ms=10000)
        row, stats, detail = self.current()
        self.assertEqual(row["progress"], dict(filled=D(".01"), qty=D(".03")))
        self.assertEqual((stats["opens"], stats["pending"]), (1, 1))
        (active,) = detail["orders"]
        self.assertTrue(active["cancelable"])
        self.assertEqual(active["execution"], "GTC")
        self.assertEqual(detail["fills"][0]["role"], "Taker")
        for row in stream(trade(250, "residual", "0.02")):
            self.pair.add(row)
        self.pair.pulse(T + 260)
        row, stats, detail = self.current()
        self.assertEqual((stats["opens"], row["pending"]), (1, 0))
        (entry,) = detail["fills"]
        self.assertEqual((entry["id"], entry["role"]), (active["id"], "Maker+Taker"))
        self.assertEqual((entry["qty"], entry["price"]), (D(".03"), D(48001)))
        report = self.report()
        fees = report["fees"]
        self.assertEqual((fees["taker"], fees["maker"]), (D(".2160045"), D(".144003")))
        total = fees["maker"] + fees["taker"]
        self.assertEqual((entry["fee"], entry["pnl"], detail["fees"]), (total, -total, total))
        gtc = report["orders"]["by_execution"]["GTC"]
        self.assertEqual((gtc["requested"], gtc["posted"], gtc["filled_orders"]), (1, 1, 1))
        roles = report["order_details"][active["id"]]["by_role"]
        self.assertEqual(roles["maker"], dict(qty=D(".02"), fee=fees["maker"]))
        self.assertEqual(roles["taker"], dict(qty=D(".01"), fee=fees["taker"]))
        brief = window(self.right.store, preview=True)
        self.assertEqual(brief["stats"]["adoption"]["applied_filled"], 1)
        self.assertNotIn("last_unfilled_gtc", brief["opportunities"])

    def test_gtc_immediate_complete_is_not_a_posted_order(self):
        self.open(execution="GTC", limit_px="48001", rest_ttl_ms=500)
        result = self.report()
        self.assertEqual(result["orders"]["by_execution"]["GTC"]["posted"], 0)
        self.assertEqual(result["maker_evidence"]["fully_filled_orders"], 0)

    def test_gtc_resting_miss_is_not_a_post_only_miss(self):
        self.open(execution="GTC", limit_px="47999", rest_ttl_ms=500)
        self.pair.pulse(T + 711)
        evidence = window(self.right.store, preview=True)["opportunities"]
        self.assertEqual(evidence["unfilled_gtc_plans"], 1)
        self.assertNotIn("unfilled_alo_plans", evidence)

    def test_multiple_targets_and_adjustment_are_one_decision_with_separate_orders(self):
        self.open(plan=dict(allow_adverse_add=True, max_added_qty="0.004",
                            take_profits=[target(48500), target(48600)]))
        cid = self.manage(add=[limit(47900, "0.001"), limit(47850, "0.001")],
                          reduce=[limit(48900)], stop_mark_px="47700")
        self.pair.pulse(T + 331)
        row, stats, detail = self.current()
        self.assertEqual((row["tp"], row["stop"], stats["pending"]), (48500, 47700, 5))
        self.assertCountEqual([o["action"] for o in detail["orders"]], ["TP"] * 2 + ["ADD"] * 2 + ["REDUCE"])
        self.assertEqual(self.refresh()["counts"]["trades"], 2)
        decision = self.index.detail(cid)
        self.assertEqual((decision["action"], decision["positionId"]), ("MANAGE", row["id"]))
        self.assertIn("加仓 2 档、减仓 1 档、收紧止损", decision["result"])
        self.assertEqual(self.report()["decisions"]["add_requested"], 1)
        self.assertEqual(window(self.right.store, preview=True)["uses"][-1]["status"], "UNFILLED")
        for event in stream(
            book(340, "47840", "47902"), trade(350, "two-levels", "0.002", px="47849")
        ):
            self.pair.add(event)
        self.pair.pulse(T + 360)
        brief = window(self.right.store, preview=True)
        self.assertEqual(brief["uses"][-1]["status"], "PARTIAL")
        self.assertEqual(D(brief["uses"][-1]["filled_btc"]), D(".002"))
        (trade_round,) = brief["rounds"]
        self.assertEqual((trade_round["add_decisions"], trade_round["add_count"]), (1, 2))
        self.assertIn("逆势上限", brief["holding_cases"][0]["adverse"])

    def test_protection_only_does_not_create_an_unfilled_order(self):
        self.open()
        self.manage(stop_mark_px="47700")
        brief = window(self.right.store, preview=True)
        self.assertEqual(brief["uses"][-1]["status"], "MANAGE")
        self.assertEqual(brief["stats"]["adoption"]["applied_unfilled"], 0)

    def test_one_rejected_adjustment_preserves_the_risk_reason_per_order(self):
        self.open(plan=dict(allow_adverse_add=True, max_added_qty="0.004"))
        cid = self.manage(add=[limit(47900, "0.003"), limit(47850, "0.003")])
        self.refresh()
        self.assertFalse(self.index.detail(cid)["success"])
        report = self.report()
        self.assertEqual(report["decisions"]["add_rejected"], 1)
        self.assertEqual(report["orders"]["by_execution"]["GTC"]["rejected"], {"ADD_LIMIT": 2})
        self.assertEqual(window(self.right.store, preview=True)["stats"]["rejected"], {"ADD_LIMIT": 1})

    def test_later_abort_amends_index_and_review_without_waiting_for_another_reply(self):
        self.open(plan=dict(take_profits=[target(48500), target(48600)]))
        cid = self.manage(cancel=["o2"], reduce=[limit(48700)], stop_mark_px="47700")
        self.refresh()
        self.assertTrue(self.index.detail(cid)["success"])
        self.assertEqual(window(self.right.store, preview=True)["uses"][-1]["status"], "PENDING")
        for event in stream(gap(230, "book")):
            self.pair.add(event)
        self.pair.pulse(T + 251)
        page = self.refresh()
        self.assertFalse(self.index.detail(cid)["success"])
        self.assertIn("调仓未完成", self.index.detail(cid)["result"])
        self.assertEqual(self.index.page("issues")["rows"][0]["id"], cid)
        self.assertEqual(self.report()["reviews"][cid]["plan_result"], "PLAN_ABORTED")
        brief = window(self.right.store, preview=True)
        self.assertEqual(brief["uses"][-1]["status"], "ABORTED")
        self.assertEqual(brief["stats"]["plan_aborted"], {"AUTH_REVOKED": 1})
        self.index = DecisionIndex()
        self.assertEqual(self.refresh(), page)
        self.assertTrue(self.right.store.verify())
