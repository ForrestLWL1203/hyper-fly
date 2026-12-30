"""Engine-level admission, latching, restart and comparison regressions."""

from decimal import Decimal as D
from unittest import TestCase
from tempfile import TemporaryDirectory

from fly.decision.ledger import project
from fly.engine import step
from fly.model import Config, Event
from fly.risk import assess
from fly.runtime.comparison import _quality, compare
from fly.runtime.cooldown import _can_open
from fly.store import _pack, _unpack
from fly.strategies import payload
from fly.valuation import stress_net
from tests.test_ai_exit import request
from tests.test_controls import send


def book(s, bid, ask, size="1"):
    return send(
        s, "Book", dict(book_id=f"price-{s.seq}", bids=[[str(bid), size]], asks=[[str(ask), size]])
    )[0]


def market(s, mark, *, short=False, size="1"):
    s, _ = send(s, "Mark", dict(mark=str(mark)))
    return book(s, mark if short else mark - 1, mark + 1 if short else mark, size)


def flat(short=False, style="aggressive", **opts):
    params = payload(style) | dict(order_latency_ms=0) | opts
    s, _ = step(
        None, Event.parse(dict(kind="Init", event_id="init", seq=1, recv_ms=1000, payload=params))
    )
    return market(s, 100000, short=short)


def enter(s, short=False, qty="0.05", risk="100", stop=None, px="100000"):
    return request(
        s,
        "OPEN",
        direction="SHORT" if short else "LONG",
        execution="IOC",
        limit_px=px,
        qty=qty,
        plan=dict(
            allow_adverse_add=True,
            max_added_qty="0.5",
            risk_usd=risk,
            stop_mark_px=stop or ("101000" if short else "99000"),
        ),
    )


def up(short=False):
    s, _ = enter(flat(short), short)
    s = market(s, 96000 if short else 104000, short=short)
    return request(s, "PROTECT", stop_mark_px="98000" if short else "102000")[0]


def roll(s, px="104000", qty="0.05", **extra):
    return request(s, "ADD", execution="IOC", limit_px=px, qty=qty, **extra)


class ManagedTests(TestCase):
    def test_new_protection_requires_flat_v2_without_legacy_distance(self):
        for change in [
            dict(position=dict(qty="1", entry_px="10")),
            dict(execution_version=1),
            dict(stop_distance_usd="10"),
            dict(first_multiple="6"),
            dict(risk_buffer=dict(mode="fixed_usd", value="1")),
        ]:
            with self.assertRaises(ValueError):
                Config.initial(payload("aggressive") | change)
        self.assertTrue(_can_open(flat()))
        self.assertTrue(_can_open(flat(style="conservative")))

    def test_size_cap_rejection_returns_executable_lot_without_rounding_order_down(self):
        s = flat(style="conservative")
        s, rows = enter(s, qty="0.01001", risk="25")
        self.assertEqual(rows[0]["reason"], "FIRST_LIMIT")
        self.assertEqual(rows[0]["risk"]["max_qty"], D(".01"))
        self.assertFalse(s.orders)
        s, rows = enter(s, qty="0.01", risk="5")
        self.assertEqual(rows[0]["reason"], "RISK_BUDGET")
        safe = rows[0]["risk"]["max_qty"]
        self.assertGreater(safe, 0)
        s, rows = enter(s, qty=str(safe), risk="5")
        self.assertEqual(s.account.qty, safe)
        self.assertEqual(s.plan.target, 5)

    def test_stop_must_precede_maintenance_on_stressed_path(self):
        s = flat()
        s, rows = enter(s, stop="1", risk="100")
        self.assertEqual(rows[0]["reason"], "STOP_MARGIN")
        self.assertFalse(s.plan)

    def test_protection_is_monotone_even_in_profit_atomic_in_both_directions(self):
        for short in (True, False):
            s = up(short)
            px, new, loose = ("96000", "96800", "99000") if short else ("104000", "103200", "101000")
            before = stress_net(s, s.plan.stop)
            self.assertGreater(before, 0)
            for raw, reason in [(loose, "STOP_NOT_TIGHTER"), (px, "STOP_CROSSED")]:
                s, log = request(s, "PROTECT", stop_mark_px=raw)
                self.assertEqual(log[0]["reason"], reason)
            s, log = roll(s, px, stop_mark_px=new, min_profit_usd="300")
            self.assertEqual(log[0]["reason"], "PROFIT_DILUTION")
            self.assertEqual(s.plan.protection_version, 2)
            self.assertIsNone(s.plan.profit_floor)
            s, log = roll(s, px, qty="0.001")
            self.assertEqual(log[0]["reason"], "PROFIT_DILUTION")
            s, log = roll(s, px, stop_mark_px=new, min_profit_usd="90")
            self.assertEqual(log[0]["kind"], "APPROVED")
            self.assertEqual(abs(s.account.qty), D("0.1"))
            s = _unpack(_pack(s))
            self.assertGreater(s.plan.profit_floor, before)
            self.assertEqual(s.plan.profit_floor, stress_net(s, D(new)))
            self.assertEqual(s.plan.protection_version, 3)
            self.assertEqual(s.plan.stop, D(new))
            self.assertEqual(s.plan.target, D(100))
            self.assertEqual(len(s.plan.risk_lots), 2)
            self.assertGreater(assess(s.account, s.config, s.plan, s.mark, []).used, D(50))
            if not short:
                self.assertEqual(s.plan.profit_floor.quantize(D(".01")), D("100.45"))

    def test_adverse_fallback_cannot_disguise_a_profitable_primary_order(self):
        s, _ = enter(flat())
        s = market(s, 104000)
        s, rows = request(
            s,
            "ADD",
            qty="0.001",
            execution="ALO",
            limit_px="103990",
            rest_ttl_ms=500,
            on_expiry=dict(action="IOC_REMAINDER", limit_px="99500", until_ms=s.now + 1000),
        )
        self.assertEqual(rows[0]["reason"], "PROFIT_FLOOR")
        self.assertFalse(s.live())

    def test_profits_cannot_finance_separate_losing_lots(self):
        s = up()
        # Old inventory would more than cover the adverse price of the new lot.
        s, log = roll(s, qty="0.11", stop_mark_px="103200")
        self.assertEqual(log[0]["reason"], "RISK_BUDGET")
        self.assertEqual(s.plan.stop, 102000)
        self.assertEqual(s.account.qty, D(".05"))
        s, _ = roll(s, stop_mark_px="103200")
        s, rows = request(s, "REDUCE", qty="0.025", execution="IOC", limit_px="103999")
        self.assertEqual(rows[0]["kind"], "APPROVED")
        self.assertEqual(s.plan.risk_lots, {D(100000): D(".0375"), D(104000): D(".0375")})
        self.assertEqual(s.plan.target, 100)

    def test_recheck_before_arrival_and_unknown_depth(self):
        s = up()
        shallow = book(s, 103999, 104000, size="0.02")
        shallow, log = roll(shallow, stop_mark_px="103200")
        self.assertEqual(log[0]["reason"], "PROFIT_UNKNOWN")
        self.assertEqual(shallow.plan.stop, 102000)
        s, _ = enter(flat(order_latency_ms=100))
        s, _ = send(s, "Clock", {}, delta=110)
        s = market(s, 104000)
        s, log = roll(s, qty="0.01", stop_mark_px="101000")
        self.assertEqual(log[0]["kind"], "APPROVED")
        s = book(s, 99999, 100000)
        s, _ = send(s, "Clock", {}, delta=110)
        self.assertEqual(len(s.fills), 1)
        self.assertEqual(s.plan.stop, 101000)
        self.assertEqual(list(s.orders.values())[-1].reason, "PROFIT_REQUIRED")

    def test_gap_through_fresh_mark_latches_change_cannot_unlock_after_restart(self):
        s = up()
        s, _ = roll(s, stop_mark_px="103200")
        s, _ = send(s, "Gap", dict(stream="Book", active=True))
        s, rows = send(s, "Mark", dict(mark="102100"))
        self.assertTrue(any(r["kind"] == "STOP_TRIGGERED" for r in rows))
        s = _unpack(_pack(s))
        s, _ = send(s, "Mark", dict(mark="104000"))
        s, rows = request(s, "PROTECT", stop_mark_px="103800")
        self.assertEqual(rows[0]["reason"], "EXIT_PENDING")
        s = book(s, 103000, 103001, size="0.03")
        self.assertEqual(s.account.qty, D("0.07"))
        self.assertEqual(s.plan.exit_reason, "STOP")
        s = book(_unpack(_pack(s)), 102999, 103000)
        self.assertEqual(s.account.qty, 0)
        self.assertEqual(len(s.rounds), 1)
        self.assertEqual(s.rounds[0]["stop"], 103200)
        self.assertEqual(s.rounds[0]["risk_usd"], 100)
        self.assertEqual(s.rounds[0]["protection_version"], 3)
        self.assertEqual(s.rounds[0]["net"], s.account.cash - 5000)
        self.assertIsNone(s.plan)

    def test_equity_changes_do_not_rebase_old_budget_and_config_waits_until_flat(self):
        s, _ = enter(flat(maker_rate="0", taker_rate="0"))
        s = market(s, 140000)
        self.assertEqual(s.account.equity(s.mark), 7000)
        self.assertEqual(s.plan.start_equity, 5000)
        self.assertEqual(s.plan.target, 100)
        s, rows = send(s, "ConfigChanged", dict(stale_ms=4000))
        self.assertEqual(rows[0]["kind"], "CONFIG_QUEUED")
        self.assertEqual(s.config.stale_ms, 3500)
        s = book(s, 140000, 140001)
        s, _ = request(s, "CLOSE", qty="0.05", execution="IOC", limit_px="140000")
        self.assertEqual(s.account.cash, 7000)
        self.assertEqual(s.config.stale_ms, 4000)
        self.assertEqual(s.config_version, 2)
        s = market(s, 140000)
        s, rows = enter(s, px="140000", stop="139000", risk="140")
        self.assertEqual(rows[0]["kind"], "APPROVED")
        self.assertEqual(s.plan.start_equity, 7000)
        self.assertEqual(s.plan.target, 140)
        self.assertEqual(s.plan.opening_notional, 7000)

    def test_funding_can_block_increases_without_changing_the_single_stop(self):
        s, _ = roll(up(), stop_mark_px="103200")
        floor = s.plan.profit_floor
        s, rows = send(
            s, "FundingSettled", dict(settlement_ms=s.now + 1, oracle_px="104000", rate="0.0001")
        )
        self.assertIn("PROTECTION_LOST", [r["kind"] for r in rows])
        self.assertEqual(s.plan.stop, 103200)
        self.assertEqual(s.plan.profit_floor, floor)
        self.assertEqual(s.plan.protection_hold, "PROFIT_DILUTION")
        self.assertEqual(s.plan.exit_reason, "")
        self.assertEqual(s.plan.settled_net, s.account.cash - s.account.initial_cash)
        s = _unpack(_pack(s))
        actions = project(s, [])["actions"]
        self.assertNotIn("ADD", actions)
        self.assertTrue({"CLOSE", "REDUCE", "PROTECT"}.issubset(actions))
        s, log = roll(s, qty="0.001")
        self.assertEqual(log[0]["reason"], "PROTECTION_LOST")
        s, log = request(s, "PROTECT", stop_mark_px="103300")
        self.assertIn("PROTECTION_RESTORED", [r["kind"] for r in log])
        self.assertIn("ADD", project(s, [])["actions"])
        self.assertEqual(s.plan.profit_floor, floor)
        self.assertEqual(s.plan.stop, 103300)
        self.assertEqual(s.account.qty, D("0.1"))

    def test_budget_breach_on_settlement_allows_reduction_and_does_not_force_exit(self):
        s, _ = enter(flat(), risk="60")
        s, rows = send(
            s, "FundingSettled", dict(settlement_ms=s.now + 1, oracle_px="100000", rate="0.001")
        )
        self.assertEqual(s.plan.protection_hold, "RISK_BUDGET")
        self.assertEqual(s.account.qty, D("0.05"))
        s, rows = request(s, "REDUCE", execution="IOC", qty="0.01", limit_px="99999")
        self.assertEqual(rows[0]["kind"], "APPROVED")
        self.assertFalse(s.plan.protection_hold)
        self.assertEqual(s.plan.stop, 99000)
        self.assertEqual(s.plan.target, 60)
        self.assertEqual(s.plan.settled_net, s.account.cash - s.account.initial_cash)

    def test_config_limit_does_not_mutate_an_active_round(self):
        s, _ = enter(flat(), risk="90")
        s, _ = send(s, "ConfigChanged", dict(risk_target=dict(mode="equity_fraction", value="0.001")))
        self.assertEqual(s.plan.target, 90)
        self.assertEqual(s.config.budget(D(5000))[0], D(100))
        s, _ = request(s, "CLOSE", execution="IOC", qty="0.05", limit_px="99999")
        self.assertEqual(s.config.budget(D(5000))[0], D(5))
        s, rows = enter(s, risk="10")
        self.assertEqual(rows[0]["reason"], "RISK_CAP")

    def test_fee_depleted_margin_takes_only_one_emergency_exit(self):
        s, _ = enter(flat())
        s, rows = send(
            s, "FundingSettled", dict(settlement_ms=s.now + 1, oracle_px="100000", rate="0.98")
        )
        self.assertEqual(s.account.qty, 0)
        self.assertEqual(len(s.rounds), 1)
        self.assertEqual(s.rounds[0]["reason"], "PROTECTION_LOST")
        self.assertEqual(sum(r["kind"] == "PROTECTION" for r in rows), 1)

    def test_late_funding_charged_to_original_closed_round(self):
        s, _ = enter(flat())
        when = s.now + 1
        s = market(s, 101000)
        s, _ = request(s, "CLOSE", execution="IOC", limit_px="100999", qty="0.05")
        s = market(s, 100000)
        s, _ = enter(s, risk="75")
        s, _ = send(s, "FundingSettled", dict(settlement_ms=when, oracle_px="100000", rate="0.001"))
        self.assertEqual(s.plan.funding_paid, 0)
        self.assertEqual(s.rounds[0]["net"], D("40.4275225"))
        self.assertEqual(s.plan.target, 75)


class ComparisonTests(TestCase):
    def test_risk_multiples_and_executable_giveback_exclude_missing_quotes(self):
        rows = [
            dict(plan_id=str(i), net=D(net), risk_usd=D(risk), reason=reason)
            for i, (net, risk, reason) in enumerate(
                [(15, 10, "FLAT"), (5, 10, "FLAT"), (-30, 20, "LIQUIDATION")]
            )
        ]
        stats = _quality(rows, {"0": dict(peak_exit_usd=D("20")), "2": dict(peak_exit_usd=D("5"))})
        self.assertEqual(stats["mean_round_r"], D(".5") / 3)
        self.assertEqual(stats["net_per_planned_usd"], D("-.25"))
        self.assertEqual(stats["actual_loss_over_budget"], 1)
        self.assertEqual(stats["largest_win_share_pct"], 75)
        self.assertEqual(stats["liquidations"], 1)
        self.assertEqual(stats["quoted_rounds"], 2)
        self.assertEqual(stats["exit_giveback_pct"], 160)
        self.assertIsNone(_quality([], {})["mean_round_r"])

    def test_missing_reports_are_not_created_or_scored(self):
        with TemporaryDirectory() as name:
            report = compare(name)
            self.assertEqual(report["warnings"], ["INCOMPLETE_PAIR"])
            from pathlib import Path

            self.assertFalse(list(Path(name).iterdir()))
