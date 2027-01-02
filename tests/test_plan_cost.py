import json
from copy import deepcopy
from decimal import Decimal as D, localcontext
from unittest import TestCase

from fly.decision.plan_cost import fit_first, quote
from fly.ledger import Account
from fly.matching import make_book
from fly.model import Config
from fly.state import State
from fly.strategies import payload


def flat(**options):
    cfg, version = Config.initial(payload("aggressive") | options)
    book = make_book("snapshot", [["49499", "1"]], [["49500", "0.012"]])
    return State(cfg, Account(cfg.initial_cash), now=100, mark=D(49500), mark_ms=100,
                 book=book, book_ms=100, execution_version=version)


def target(price, share=10000, execution="IOC"):
    return dict(limit_px=str(price), share_bps=share, execution=execution)


def proposal(short=False):
    sign = -1 if short else 1
    return dict(
        direction="SHORT" if short else "LONG", leverage=5, execution="IOC",
        limit_px="49500", qty="0.040", stop_mark_px=str(49500 - sign * 1200), horizon_min=240,
        targets=[target(49500 + sign * 800)],
        adds=[dict(kind="ADVERSE", limit_px=str(49500 - sign * gap), qty="0.006",
                   execution="ALO", rest_ttl_ms=60000) for gap in (300, 600, 900)],
    )


class PlanCostTests(TestCase):
    def test_fit_uses_current_flat_equity_and_preserves_limits_and_proportions(self):
        s = flat(first_multiple="2")
        p = proposal(short=True) | dict(qty="0.30", limit_px="47110", stop_mark_px="47320",
                                        leverage=20, adds=[])
        fitted, audit = fit_first(s, p)
        self.assertEqual(audit["reason"], "FIRST_LIMIT")
        self.assertEqual(fitted, p | dict(qty="0.21132"))
        self.assertEqual(p["qty"], "0.30")
        self.assertEqual(fit_first(s, fitted), (fitted, None))
        self.assertLessEqual(D(fitted["qty"]) * D(47320), 10000)
        self.assertGreater((D(fitted["qty"]) + D("0.00001")) * D(47320), 10000)
        s.account.cash = D("4950")
        p = proposal() | dict(qty="0.3")
        before = deepcopy(p)
        fitted, audit = fit_first(s, p)
        self.assertEqual(fitted["qty"], "0.20000")
        self.assertEqual(audit["requested_add_qty"], ["0.006"] * 3)
        self.assertEqual(fitted["adds"], [a | dict(qty="0.00400") for a in p["adds"]])
        self.assertEqual(p, before)
        self.assertEqual(fit_first(s, fitted), (fitted, None))

    def test_entry_alone_passes_but_adds_together_exceed_budget(self):
        s = flat(risk_target=dict(mode="equity_fraction", value="0.012"))
        p = proposal()
        self.assertTrue(quote(s, p | dict(adds=[]))["approved"])
        result = quote(s, p)
        self.assertFalse(result["approved"])
        self.assertEqual(result["reason"], "RISK_BUDGET")
        self.assertGreater(D(result["scenarios"][-1]["risk_usd"]), D(60))
        self.assertEqual(result["failed_leg"], 2)
        cap = D(result["max_qty"])
        self.assertTrue(0 < cap < D("0.006"))
        revised = p | dict(adds=p["adds"][:2])
        revised["adds"][1]["qty"] = str(cap)
        self.assertTrue(quote(s, revised)["approved"])
        revised["adds"][1]["qty"] = str(cap + D("0.00001"))
        self.assertFalse(quote(s, revised)["approved"])

    def test_long_and_short_are_symmetric_except_for_costs_and_margin(self):
        for short in (True, False):
            with self.subTest(short=short):
                s, p = flat(), proposal(short)
                before = deepcopy((s, p))
                report = quote(s, p)
                self.assertTrue(report["approved"], report["reason"])
                rows = report["scenarios"]
                self.assertEqual([D(r["qty"]) for r in rows], list(map(D, (".040", ".046", ".052", ".058"))))
                self.assertEqual([D(r["gross_to_stop_usd"]) for r in rows], list(map(D, ("48", "53.4", "57", "58.8"))))
                self.assertEqual(D(rows[-1]["average_px"]).quantize(D(".01")),
                                 D("49686.21" if short else "49313.79"))
                self.assertGreater(D(rows[-1]["risk_usd"]), D("58.8"))
                self.assertEqual(before, (s, p))
                with localcontext() as ctx:
                    ctx.prec = 6
                    self.assertEqual(quote(s, p), report)
                json.dumps(report, allow_nan=False)

    def test_partial_entry_changes_rolling_cap_not_authorization(self):
        s, p = flat(), proposal()
        result = quote(s, p, filled=["0.020"])
        self.assertEqual(result["reason"], "ADVERSE_PACE")
        self.assertEqual(D(result["adverse_cap_qty"]), D("0.010"))
        self.assertEqual(D(result["max_qty"]), D("0.004"))
        self.assertEqual(D(result["scenarios"][-1]["qty"]), D("0.038"))
        self.assertEqual(p, proposal())
        partial = quote(s, p, filled=["0.04", "0.002", "0.003", "0.001"])
        self.assertTrue(partial["approved"])
        self.assertEqual(D(partial["scenarios"][-1]["qty"]), D("0.046"))
        self.assertFalse(quote(s, p, filled=["0.041"])["approved"])
        self.assertFalse(quote(s, p, filled=["0"])["approved"])

    def test_normal_exit_has_no_pressure_slippage_or_reserve(self):
        p = proposal() | dict(limit_px="49420", qty="0.09966", adds=[], stop_mark_px="49000",
                              targets=[target(49600)])
        regular = quote(flat(), p)["scenarios"][0]
        high = quote(flat(stress_bps="50", funding_reserve="10"), p)["scenarios"][0]
        self.assertEqual(D(regular["net_usd"]).quantize(D(".01")), D("13.50"))
        self.assertEqual(regular["net_usd"], high["net_usd"])
        self.assertIsNone(regular["funding_usd"])
        self.assertGreater(D(high["risk_usd"]), D(regular["risk_usd"]) + D(10))

    def test_target_allocation_fees_and_hourly_funding(self):
        for short in (False, True):
            sign = -1 if short else 1
            p = proposal(short) | dict(qty="0.04001", execution="GTC", adds=[],
                                       targets=[target(49500 + sign * 200, 5000, "ALO"),
                                                target(49500 + sign * 500, 5000, "GTC")])
            row = quote(flat(), p, funding_rate="0.0001")["scenarios"][0]
            sizes = [D(q) for q in row["target_qty"]]
            self.assertEqual(sum(sizes), D(p["qty"]))
            self.assertEqual(abs(sizes[0] - sizes[1]), D("0.00001"))
            fees = (D("0.04001") * 49500 * D(".00045")
                    + sizes[0] * (49500 + sign * 200) * D(".00015")
                    + sizes[1] * (49500 + sign * 500) * D(".00045"))
            funding = -sign * D("0.04001") * 49500 * D(".0001") * 4
            self.assertEqual(D(row["fees_usd"]), fees)
            self.assertEqual(D(row["funding_usd"]), funding)
            self.assertEqual(D(row["net_usd"]), sizes[0] * 200 + sizes[1] * 500 - fees + funding)

    def test_open_and_group_respect_notional_margin_and_tiers(self):
        s, p = flat(), proposal()
        limited = quote(s, p | dict(qty="0.11", stop_mark_px="49000", adds=[]))
        self.assertEqual(limited["reason"], "FIRST_LIMIT")
        self.assertEqual(D(limited["max_qty"]), D("0.10101"))
        tier = flat(tiers=[dict(lowerBound="0", maxLeverage="40"),
                           dict(lowerBound="2500", maxLeverage="4")])
        self.assertEqual(quote(tier, p)["reason"], "LEVERAGE_LIMIT")
        p = p | dict(qty="0.09", leverage=1, stop_mark_px="48500")
        self.assertEqual(quote(flat(initial_cash="5000", risk_target=dict(mode="equity_fraction", value="0.10")),
                               p)["reason"], "MARGIN_SHORTFALL")
        self.assertEqual(quote(flat(adverse_limit=1), proposal())["reason"], "ADVERSE_LIMIT")

    def test_each_prefix_uses_its_own_continuous_margin_tier(self):
        s = flat(tiers=[dict(lowerBound="0", maxLeverage="40"), dict(lowerBound="2500", maxLeverage="4")])
        p = proposal()
        trial = quote(s, p)
        self.assertEqual((trial["reason"], trial["failed_leg"]), ("LEVERAGE_LIMIT", 2))
        self.assertEqual(D(trial["max_qty"]), D("0.00450"))
        ok = quote(s, p | dict(leverage=4))
        self.assertTrue(ok["approved"])
        before, after = ok["scenarios"][1:3]
        self.assertEqual(D(before["max_leverage"]), 40)
        self.assertEqual(D(after["max_leverage"]), 4)
        self.assertEqual(D(before["maintenance_usd"]), D("2277") / 80)
        self.assertEqual(D(after["maintenance_usd"]), D("2500") / 80 + D("74") / 8)
        self.assertEqual(D(after["margin_usd"]), D("2574") / 4)

    def test_trend_requires_preceding_protection_and_positive_stress_profit(self):
        for short in (False, True):
            sign = -1 if short else 1
            add = dict(kind="TREND", limit_px=str(49500 + sign * 600), execution="IOC", qty="0.006",
                       at_px=str(49500 + sign * 500), ttl_ms=60000, stop_mark_px=str(49500 + sign * 300))
            p = proposal(short) | dict(adds=[add])
            result = quote(flat(), p)
            self.assertTrue(result["approved"], result["reason"])
            self.assertEqual(result["scenarios"][-1]["margin_mark_px"], add["at_px"])
            self.assertGreater(D(result["scenarios"][-1]["stress_net_usd"]), 0)
            self.assertGreater(D(result["scenarios"][-1]["risk_usd"]), 0)
            add["stop_mark_px"] = str(49500 + sign * 550)
            self.assertEqual(quote(flat(), p)["reason"], "STOP_CROSSED")
            add["stop_mark_px"] = "49500"
            self.assertEqual(quote(flat(), p)["reason"], "PROFIT_FLOOR")
            del add["stop_mark_px"]
            self.assertFalse(quote(flat(), p)["approved"])

    def test_rejects_zero_size_target_and_apportions_two_half_exits(self):
        s = flat(stress_bps="0", maker_rate="0", taker_rate="0")
        p = proposal() | dict(stop_mark_px="48500", adds=[],
                              targets=[target(49700, 5000), target(50500, 5000)])
        base = quote(s, p)["scenarios"][0]
        self.assertEqual(D(base["net_usd"]) / D(base["risk_usd"]), D("0.6"))
        self.assertEqual(quote(s, p, filled=["0.00001"])["reason"], "TARGET_SIZE_PRECISION")
        p["targets"] = [target(49700, 1), target(50500, 9999)]
        self.assertEqual(quote(s, p)["reason"], "TARGET_SIZE_PRECISION")

    def test_partial_targets_only_credit_filled_amounts_then_price_remaining_inventory(self):
        s = flat(stress_bps="0", maker_rate="0", taker_rate="0")
        for short in (False, True):
            sign = -1 if short else 1
            p = proposal(short) | dict(stop_mark_px=str(49500 - sign * 1000), adds=[],
                                       targets=[target(49500 + sign * 200, 5000),
                                                target(49500 + sign * 1000, 5000)])
            expiry = str(49500 + sign * 300)
            before = deepcopy((s, p))
            for filled, booked, remaining, stress, expired in (
                ([], 0, "0.04", -40, "12"),
                (["0.02"], 4, "0.02", -16, "10"),
                (["0.02", "0.005"], 9, "0.015", -6, "13.5"),
                (["0.02", "0.02"], 24, "0", 24, "24"),
            ):
                with self.subTest(short=short, filled=filled):
                    report = quote(s, p, target_filled=filled, expiry_px=expiry)
                    self.assertTrue(report["approved"])
                    exit_ = report["exit"]
                    self.assertEqual(D(exit_["booked_usd"]), booked)
                    self.assertEqual(D(exit_["remaining_qty"]), D(remaining))
                    self.assertEqual(D(exit_["stress_net_usd"]), stress)
                    self.assertEqual(D(exit_["expiry_net_usd"]), D(expired))
            self.assertEqual(before, (s, p))

    def test_partial_exit_separates_paid_fees_and_future_costs(self):
        s = flat(funding_reserve="3")
        p = proposal() | dict(adds=[], targets=[target(49700, 5000, "ALO"), target(50300, 5000)])
        t, m = D("0.00045"), D("0.00015")
        paid = D("0.04") * 49500 * t + D("0.01") * 49700 * m
        booked, remaining = 2 - paid, D("0.03")
        stress = 48300 * D(".999")
        exit_ = quote(s, p, target_filled=["0.01"], expiry_px="49600", funding_rate="0.001")["exit"]
        self.assertEqual(D(exit_["booked_usd"]), booked)
        self.assertEqual(D(exit_["paid_fees_usd"]), paid)
        self.assertEqual(D(exit_["stress_net_usd"]), booked + remaining * (stress - 49500 - stress * t) - 3)
        self.assertEqual(D(exit_["expiry_net_usd"]),
                         booked + remaining * (100 - 49600 * t) - 49500 * D("0.04") * D("0.001") * 4)
        self.assertIsNone(quote(s, p, target_filled=["0.01"])["exit"]["expiry_net_usd"])
        for amounts in (["0.02001"], ["0", "0", "0"], ["-0.001"], ["0.000001"]):
            self.assertFalse(quote(s, p, target_filled=amounts)["approved"])

    def test_exit_after_adds_uses_actual_inventory_and_unrounded_cost(self):
        s, p = flat(), proposal()
        result = quote(s, p, filled=["0.04", "0.003"], target_filled=["0.012"], expiry_px="50300")
        self.assertEqual(D(result["exit"]["remaining_qty"]), D("0.043"))
        self.assertEqual(D(result["exit"]["expiry_net_usd"]), D(result["scenarios"][-1]["net_usd"]))
        self.assertEqual(quote(s, p, target_filled=["0.05801"])["reason"], "INVALID_TARGET_FILL")

    def test_shared_and_dedicated_targets_use_distinct_actual_inventory(self):
        s = flat(stress_bps="0", maker_rate="0", taker_rate="0")
        for short in (False, True):
            sign = -1 if short else 1
            p = proposal(short)
            p["targets"] = [target(49500 + sign * 800, 5000), target(49500 + sign * 1000, 5000)]
            p["adds"][0]["targets"] = [target(49500 - sign * 200, 5000), target(49500 - sign * 100, 5000)]
            p["adds"][1]["targets"] = "SHARED"
            p["adds"][2]["targets"] = [target(49500 - sign * 400)]
            before = deepcopy(p)
            filled = ["0.04", "0.00301"]
            result = quote(s, p, filled=filled, target_filled=["0", "0", "0.0015", "0.001", "0.002"],
                           expiry_px="49500")
            self.assertTrue(result["approved"], result["reason"])
            expected = [
                [2000, 2000], [2000, 2000, 150, 151],
                [2300, 2300, 150, 151], [2300, 2300, 150, 151, 600],
            ]
            for row, lots in zip(result["scenarios"], expected, strict=True):
                self.assertEqual([D(q) * 100000 for q in row["target_qty"]], lots)
                self.assertEqual(sum(map(D, row["target_qty"])), D(row["qty"]))
            self.assertEqual(D(row["net_usd"]), D("48.452"))
            self.assertEqual(D(result["exit"]["remaining_qty"]), D("0.05051"))
            self.assertEqual(D(result["exit"]["expiry_net_usd"]), D("8.703"))
            bad = quote(s, p, filled=filled, target_filled=["0", "0", "0.00151"])
            self.assertEqual(bad["reason"], "INVALID_TARGET_FILL")
            self.assertEqual(p, before)

    def test_adverse_dedicated_targets_check_price_shares_precision_and_reduced_size(self):
        p, s = proposal(), flat()
        add = p["adds"][1]
        for levels, reason in (
            ([target(48900)], "INVALID_TAKE_PROFIT"),
            ([target(49000, 9000)], "INVALID_TARGET_SHARES"),
            ([target(49000, 1), target(49100, 9999)], "TARGET_SIZE_PRECISION"),
        ):
            add["targets"] = levels
            trial = quote(s, p)
            self.assertEqual(trial["reason"], reason)
            if reason == "TARGET_SIZE_PRECISION":
                self.assertEqual(trial["path"], "adds.1.targets.0.share_bps")
        # This tiny exit is feasible at 0.006, but not at the 0.004 rolling cap.
        add["targets"] = [target(49000, 20), target(49100, 9980)]
        limited = quote(s, p, filled=["0.020"])
        self.assertEqual(limited["reason"], "ADVERSE_PACE")
        self.assertEqual(D(limited["max_qty"]), 0)
        self.assertEqual(list(map(D, limited["feasible"])), [D(".02"), D(".006")])

    def test_trend_cannot_reach_a_previous_dedicated_exit_before_later_entry(self):
        s = flat(stress_bps="0", maker_rate="0", taker_rate="0")
        for short in (False, True):
            sign = -1 if short else 1
            p = proposal(short)
            p["adds"] = [
                dict(kind="TREND", qty="0.002", execution="IOC", ttl_ms=60000,
                     at_px=str(49500 + sign * (gap - 100)), limit_px=str(49500 + sign * gap),
                     stop_mark_px=str(49500 + sign * (gap - 200)), targets="SHARED")
                for gap in (400, 600)
            ]
            first = p["adds"][0]
            first["targets"] = [target(49500 + sign * 400)]
            self.assertEqual(quote(s, p)["reason"], "INVALID_TAKE_PROFIT")
            for gap in (500, 600):
                first["targets"] = [target(49500 + sign * gap)]
                self.assertEqual(quote(s, p)["reason"], "TREND_AFTER_TARGET")
            first["targets"] = [target(49500 + sign * 700)]
            result = quote(s, p)
            self.assertTrue(result["approved"], result["reason"])
            self.assertEqual(list(map(D, result["scenarios"][-1]["target_qty"])), [D(".042"), D(".002")])

    def test_shared_adds_reserve_their_own_target_children(self):
        p = proposal()
        p["targets"] = [target(49600 + i, 100) for i in range(100)]
        self.assertEqual(quote(flat(), p)["reason"], "ORDER_CAPACITY")

    def test_dedicated_exit_orders_reserve_workspace(self):
        p = proposal()
        p["adds"][0]["targets"] = [target(49300 + i, 40) for i in range(249)] + [target(49600, 40)]
        p["adds"][1]["targets"] = [target(49300 + i, 2500) for i in range(4)]
        self.assertEqual(quote(flat(), p)["reason"], "ORDER_CAPACITY")

    def test_risk_reduction_cannot_offer_zero_size_targets(self):
        p = proposal() | dict(stop_mark_px="46500", adds=[],
                              targets=[target(49800, 3), target(50800, 9997)])
        limited = quote(flat(), p)
        self.assertEqual(limited["reason"], "RISK_BUDGET")
        # The requested 0.04 allocates one lot to the near target, but even
        # the maximum allowed by risk (0.03236) no longer does.
        self.assertEqual(D(limited["max_qty"]), 0)
        self.assertEqual(limited["feasible"], [])

    def test_depth_is_a_non_consuming_preview_not_an_execution_or_a_risk_cap(self):
        s, p = flat(), proposal()
        report = quote(s, p)
        self.assertEqual(D(report["visible_ioc_qty"]), D("0.012"))
        self.assertEqual(D(report["scenarios"][0]["qty"]), D("0.04"))
        self.assertEqual(s.book.asks, [(D(49500), D("0.012"))])
        self.assertIsNone(quote(s, p | dict(execution="ALO"))["visible_ioc_qty"])
        for field, val in (("mode", "PAUSED"), ("frozen", True), ("receipts", {"pending": True})):
            unavailable = flat()
            setattr(unavailable, field, val)
            self.assertEqual(quote(unavailable, p)["reason"], "ENTRY_UNAVAILABLE")

    def test_short_marketable_entry_reserves_best_price_notional_even_at_a_lower_limit(self):
        s = flat()
        s.book = make_book("snapshot", [["49498", "1"]], [["49500", "1"]])
        for execution in ("IOC", "GTC"):
            p = proposal(True) | dict(qty="0.1011", execution=execution, limit_px="49400",
                                      stop_mark_px="49700", targets=[target(49000)], adds=[])
            trial = quote(s, p)
            self.assertEqual(D(trial["visible_ioc_qty"]), D("0.1011"))
            self.assertEqual(trial["reason"], "FIRST_LIMIT")
            cap = D(trial["max_qty"])
            self.assertTrue(cap * 49498 <= 5000 < (cap + D("0.00001")) * 49498)
            self.assertTrue(quote(s, p | dict(qty=str(cap)))["approved"])

    def test_trigger_uses_live_admission_without_registering_entry(self):
        s = flat()
        p = proposal() | dict(trigger=dict(operator="<=", value="49420", then=["49490"], ttl_ms=1200000),
                              ttl_ms=30000)
        self.assertEqual(quote(s, p)["reason"], "TRADE_GAP")
        s.trade_ms = s.now
        before = deepcopy(s)
        self.assertTrue(quote(s, p)["approved"])
        self.assertIsNone(quote(s, p)["visible_ioc_qty"])
        self.assertTrue(quote(s, p, filled=["0.039"])["approved"])
        p["trigger"]["then"] = ["49501"]
        self.assertEqual(quote(s, p)["reason"], "TRIGGER_LIMIT")
        self.assertEqual(before, s)

    def test_stressed_stop_cannot_cross_maintenance_even_with_large_budget(self):
        s = flat(first_multiple="5", risk_target=dict(mode="equity_fraction", value="1"))
        p = proposal() | dict(qty="0.35", leverage=10, stop_mark_px="35500", adds=[])
        risk = quote(s, p)
        self.assertEqual(risk["reason"], "STOP_MARGIN")
        self.assertLess(D(risk["max_qty"]), D("0.35"))

    def test_precision_and_stale_inputs_fail_closed(self):
        s, p = flat(), proposal()
        for change, reason in ((dict(qty="0.040001"), "SIZE_PRECISION"),
                               (dict(qty="0.00001"), "MIN_NOTIONAL"),
                               (dict(limit_px="49500.1"), "PRICE_PRECISION")):
            self.assertEqual(quote(s, p | change)["reason"], reason)
        s.now += s.config.stale_ms + 1
        self.assertEqual(quote(s, p)["reason"], "STALE_MARK")
