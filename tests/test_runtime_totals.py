"""Bounded aggregates follow the actual ledger, not the tally of model responses."""

from copy import deepcopy
from decimal import Decimal as D, Inexact, localcontext
import json
import unittest
from unittest.mock import patch

from fly.decision.quality import closed_quality
from fly.engine import step
from fly.runtime.status import snapshot
from fly.runtime.totals import DAY, DAYS, MONTHS, periods, summary, update
from fly.store import _pack, _unpack
from tests import test_runtime_resume as runtime
from tests.support import events
from tests.test_controls import send
from tests.test_ioc import drive
from tests.test_report import fill, new_state, order


class RuntimeTotalsTests(unittest.TestCase):
    def test_recovery_reuses_a_single_account_cut_and_marks_outage_as_unknown(self):
        app = runtime.ResumeTests()
        self.addCleanup(app.doCleanups)
        app.setUp()
        app.opened()
        before = snapshot(app.a, app.a.state.now)["totals"]
        self.assertEqual(before, summary(update(None, app.store.state)))
        self.assertEqual(before["execution"]["fills"], 1)
        self.assertIsNotNone(before["account"]["equity_usd"])
        app.store.close()
        app.start(500)
        after = snapshot(app.a, app.a.state.now)["totals"]
        self.assertEqual(before["execution"], after["execution"])
        self.assertEqual(before["account"]["cash_usd"], after["account"]["cash_usd"])
        self.assertIsNone(after["account"]["equity_usd"])
        app.warm(500)
        fresh = snapshot(app.a, app.a.state.now)["totals"]
        self.assertEqual(fresh, summary(update(None, app.store.state)))
        self.assertEqual(before["account"]["equity_usd"], fresh["account"]["equity_usd"])
        self.assertTrue(app.store.verify())

    def test_each_cut_equals_migration_and_survives_checkpoint(self):
        for case in (
            "ioc_partial_stop",
            "ladder_stop",
            "alo_cancel_stop",
            "alo_expiry_ioc",
            "exposure_buffer",
            "risk_rejected",
        ):
            state = totals = None
            for e in events(case):
                state, _ = step(state, e)
                previous = deepcopy(totals)
                after = update(totals, state)
                self.assertEqual(totals, previous)
                self.assertEqual(after, update(None, state), (case, e.seq))
                self.assertEqual(after, update(after, state))
                totals = _unpack(_pack(after))
                self.assertEqual(totals, json.loads(json.dumps(after)))

    def test_real_round_includes_fees_funding_uncertainty_and_observed_drawdown(self):
        state, _ = drive(events())
        data = update(None, state)
        visible = summary(data)
        self.assertEqual(visible["closed"]["rounds"], 1)
        self.assertEqual(visible["closed"]["uncertain_rounds"], 1)
        self.assertEqual(visible["closed"]["net_usd"], "-7.118")
        self.assertEqual(visible["account"]["cash_usd"], "4992.882")
        self.assertEqual(visible["account"]["funding_usd"], "-0.21")
        self.assertEqual(visible["account"]["fees_usd"], "1.908")
        self.assertEqual(visible["execution"]["settlements"], 1)
        self.assertEqual(visible["execution"]["fills"], 4)
        self.assertEqual(visible["execution"]["taker_volume_usd"], "4240")
        self.assertGreater(D(visible["account"]["observed_max_drawdown_pct"]), 0)
        self.assertNotIn("calendar", visible)
        visible["execution"]["orders"] = 99
        self.assertEqual(summary(data)["execution"]["orders"], 4)

    def test_late_credit_flips_past_loss_but_daily_equity_changes_on_receipt(self):
        state, _ = drive(events())
        before = update(None, state)
        late, _ = send(
            state,
            "FundingSettled",
            dict(settlement_ms=state.fills[0]["time_ms"] + 1, oracle_px="85000", rate="-0.01"),
            delta=32 * DAY,
        )
        totals = update(before, late)
        self.assertEqual(totals, update(None, late))
        closed = summary(totals)["closed"]
        self.assertEqual((closed["wins"], closed["losses"], closed["net_usd"]), (1, 0, "9.882"))
        self.assertEqual(closed["max_win_usd"], "9.882")
        self.assertIsNone(closed["max_loss_usd"])
        self.assertIsNone(closed["profit_factor"])
        days = periods(totals)["daily"]
        self.assertEqual(days["2025-01-01"]["net_usd"], "9.882")
        self.assertEqual(days["2025-01-01"]["ledger_change_usd"], "-7.118")
        self.assertEqual(days["2025-02-02"]["ledger_change_usd"], "17")
        self.assertEqual(days["2025-02-02"]["rounds"], 0)
        self.assertNotIn("2025-01-02", days)
        self.assertEqual(periods(totals)["monthly"]["2025-01"]["wins"], 1)
        self.assertEqual(summary(before)["closed"]["losses"], 1)
        self.assertEqual(update(totals, late), totals)

    def test_partial_fills_and_maker_rebates_stay_distinct_from_orders_and_rounds(self):
        state = new_state()
        entry = order(state, "first", execution="ALO")
        previous = None
        for n in range(20):
            fill(state, entry, "0.001", "85000", "-0.001", time=10 + n)
            previous = update(previous, state)
        result = summary(previous)
        self.assertEqual(result["closed"]["rounds"], 0)
        t = result["execution"]
        self.assertEqual((t["orders"], t["fills"], t["maker_fills"]), (1, 20, 20))
        self.assertEqual((t["maker_volume_usd"], t["maker_fees_usd"]), ("1700", "-0.02"))
        self.assertEqual(result["account"]["booked_net_usd"], "0.02")
        self.assertEqual(periods(previous)["daily"]["1970-01-01"]["fills"], 20)

    def test_seeded_positions_are_in_account_but_not_counted_as_strategy_rounds(self):
        state, _ = drive(events())
        state.seed_plan = state.rounds[0]["plan_id"]
        data = update(None, state)
        self.assertEqual(summary(data)["closed"]["rounds"], 0)
        self.assertEqual(periods(data)["daily"]["2025-01-01"]["rounds"], 0)
        self.assertEqual(summary(data)["account"]["booked_net_usd"], "-7.118")
        self.assertTrue(summary(data)["account"]["seeded"])

    def test_mark_updates_do_not_reload_calendar_or_scan_earlier_ledger(self):
        class OnlyTail(list):
            def __iter__(self):
                raise AssertionError("history iteration")

            def __getitem__(self, index):
                if not isinstance(index, slice) or index.start != len(self):
                    raise AssertionError("history read")
                return []

        state, _ = drive(events()[:4])
        totals = update(None, state)
        state, _ = send(state, "Gap", dict(stream="Mark", active=True))
        state.rounds = OnlyTail(state.rounds)
        state.fills = OnlyTail(state.fills)
        state.funding = OnlyTail(state.funding)
        with patch("fly.runtime.totals._decode", side_effect=AssertionError):
            current = update(totals, state)
            self.assertIs(current["calendar"], totals["calendar"])
            view = summary(current)["account"]
        self.assertIsNone(view["equity_usd"])
        self.assertIsNone(view["trading_net_usd"])
        self.assertIsNone(view["unrealized_usd"])
        self.assertEqual(view["booked_net_usd"], "-0.765")

    def test_bounded_calendar_retains_full_lifetime_and_recomputes_ratios(self):
        state = new_state()
        day = 20_000
        state.now = (day + 1200) * DAY
        for i in range(1201):
            at = (day + i) * DAY
            net = D(("1.23", "-0.4", "0", "4")[i % 4])
            state.rounds.append(
                dict(plan_id=f"p{i}", opened_ms=at - 100, closed_ms=at, net=net, uncertain=i % 5 == 0)
            )
            state.daily[str(day + i)] = net
        with localcontext() as ctx:
            ctx.prec = 3
            ctx.traps[Inexact] = True
            data = update(None, state)
            visible = summary(data)["closed"]
            table = periods(data)
        self.assertEqual(len(table["daily"]), DAYS)
        self.assertEqual(len(table["monthly"]), MONTHS)
        self.assertEqual(visible["rounds"], 1201)
        reference = closed_quality(state.rounds)
        for key in visible.keys() & reference.keys():
            self.assertEqual(visible[key], reference[key], key)
        self.assertEqual(visible["avg_hold_ms"], "100")
        self.assertEqual(
            table["monthly"][max(table["monthly"])]["net_usd"],
            table["monthly"][max(table["monthly"])]["ledger_change_usd"],
        )
        state.now += 1200 * DAY
        state.daily[str(day + 2400)] = D(0)
        next_cut = update(data, state)
        self.assertEqual(next_cut, update(None, state))
        self.assertEqual(len(periods(next_cut)["monthly"]), 1)
        self.assertEqual(len(periods(next_cut)["daily"]), 1)
        self.assertEqual(summary(next_cut)["closed"], visible)

    def test_legacy_cold_start_and_reversed_cuts(self):
        self.assertIsNone(update(None, None))
        self.assertIsNone(summary(None))
        self.assertEqual(periods(None), dict(daily={}, monthly={}))
        early, _ = drive(events()[:1])
        late, _ = drive(events())
        with self.assertRaisesRegex(ValueError, "INVALID_TOTALS_CUT"):
            update(update(None, late), early)
