"""Distinguish a small OPEN from incomplete execution of a larger one."""

from decimal import Decimal as D
from unittest import TestCase

from fly.review.brief import DAY, _period_returns, window
from fly.review.rounds import summarize_rounds
from fly.risk import assess
from tests.market.test_paper import T, book, mark, trade
from tests.test_entry_attention import _EntrySession
from tests.test_runtime_risk_profiles import PROFILES
from tests.test_valuation import account


class GrowthWindowTests(TestCase):
    def test_separate_utc_windows_use_initial_cash_and_never_count_the_current_day(self):
        state = account()
        state.account.cash = D("8000")
        state.daily = {str(i): D(0) for i in range(31)}
        state.daily.update({"0": D(-100), "1": D(2000), "24": D(1000), "31": D(-5000)})
        for end in (31 * DAY, 32 * DAY - 1):
            self.assertEqual(_period_returns(state, end, 0), {"7d": 20, "30d": 60})
            self.assertEqual(_period_returns(state, end, DAY + 1), {"7d": 20})
            self.assertEqual(_period_returns(state, end, 24 * DAY + 1), {})

    def test_missing_days_are_never_zero_filled_or_scaled_up(self):
        state = account()
        state.daily = {str(i): D(-10) for i in range(30)}
        self.assertEqual(_period_returns(state, 30 * DAY, 0), {"7d": D("-1.4")})
        del state.daily["26"]
        self.assertEqual(_period_returns(state, 30 * DAY, 0), {})


class ReviewEntryUseTests(_EntrySession):
    strategy = "aggressive"

    def context(self):
        row, = window(self.db, start_ms=T, preview=True)["rounds"]
        return row["entry_context"]

    def test_partial_maker_and_ioc_share_one_plan_and_use_filled_qty_only(self):
        self.submit(execution="ALO", limit_px="48000", rest_ttl_ms=90000)
        self.feed(trade(200, "first", "0.006", "48000"))
        self.actor.pulse(T + 201)
        for now in range(2000, 30001, 2000):
            self.feed(book(now), mark(now))
        self.feed(book(30220, sell_qty="0.001"))
        self.actor.pulse(T + 30331)
        self.actor.close(T + 30332)
        state = self.db.state
        self.assertEqual([f["role"] for f in state.fills], ["maker", "taker"])
        context = self.context()
        self.assertEqual(D(context["planned_btc"]), D("0.01"))
        self.assertEqual(D(context["entry_btc"]), D("0.007"))
        self.assertEqual(D(context["first_used_pct"]), D("6.72"))
        risk = assess(state.account, state.config, state.plan, state.mark, [])
        self.assertEqual(D(context["stress_used_pct"]), round(100 * risk.used / risk.target, 2))

    def test_closed_entry_ignores_new_profile_and_post_close_cash(self):
        self.submit()
        self.actor.set_risk_profiles(PROFILES)
        self.worker.answer("CLOSE", held=True)
        self.actor.pulse(T + 120)
        self.actor.pulse(T + 221)
        self.actor.pulse(T + 222)
        self.actor.close(T + 230)
        state = self.db.state
        self.assertFalse(state.account.qty)
        self.assertEqual(state.config.first_multiple, D("0.7"))
        self.assertLess(state.account.cash, D(5000))
        context = self.context()
        self.assertEqual(D(context["first_cap_usd"]), D(5000))
        self.assertEqual(D(context["cap_usd"]), D(100))
        self.assertEqual(D(context["first_used_pct"]), D("9.60"))
        # A ledger without its approval facts has no reliable historical terms.
        row, = summarize_rounds(state, [], start_ms=T, end_ms=state.now + 1, excursions={})
        for field in ("first_cap_usd", "first_used_pct", "stress_used_pct"):
            self.assertNotIn(field, row["entry_context"])

    def test_short_stress_exit_pays_higher_buyback_price(self):
        self.feed(mark(0), book(0))
        self.actor.pulse(T + 1)
        self.worker.answer("OPEN", direction="SHORT", limit_px="47995", plan=dict(
            stop_mark_px="48500", allow_adverse_add=False, max_added_qty="0"
        ))
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 111)
        self.actor.close(T + 112)
        state = self.db.state
        self.assertLess(state.account.qty, 0)
        risk = assess(state.account, state.config, state.plan, state.mark, [])
        self.assertEqual(D(self.context()["stress_used_pct"]), round(100 * risk.used / risk.target, 2))
