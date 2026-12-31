"""A venue schedule, the user's exposure limit and the AI's leverage are independent."""

import asyncio
from decimal import Decimal as D
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from fly.decision.ledger import first_size_hint, project
from fly.decision.protocol import permissions
from fly.margin import liquidation_price
from fly.market.collector import _contract_updates
from fly.store import Store, _pack, _unpack
from tests import test_runtime_risk_profiles as profiles
from tests.market.test_paper import T
from tests.test_ai_exit import request
from tests.test_conditional_engine import book, tick, trade
from tests.test_controls import send
from tests.test_managed_protection import flat, market


def tiers(first="20"):
    return [dict(lowerBound="0", maxLeverage=first)]


def enter(state, leverage, qty="0.06", *, plan=None, **order):
    return request(
        state, "OPEN", direction="LONG", position_policy=6, complete_entry=True,
        leverage=leverage, qty=qty,
        plan=dict(allow_adverse_add=True, max_added_qty="0.02", stop_mark_px="99500", **(plan or {})),
        **(dict(execution="IOC", limit_px="100000") | order),
    )


class RoundLeverage(TestCase):
    def test_same_position_different_initial_margin_same_liquidation(self):
        s = flat(first_multiple="2", exposure_target="8", exposure_hard="8.8")
        small, rows = enter(s, 1)
        self.assertEqual(rows[0]["reason"], "MARGIN_SHORTFALL")
        self.assertFalse(small.live() or small.account.qty)
        prices = set()
        for lev in (2, 8, 40):
            position, _ = enter(s, lev)
            self.assertEqual(position.account.qty, D("0.06"))
            self.assertEqual(position.effective_leverage, lev)
            self.assertEqual(position.plan.target, 100)
            self.assertEqual(position.plan.stop, 99500)
            shown = " ".join(project(position, [])["lines"])
            self.assertIn(f"本回合{lev}×", shown)
            self.assertIn(f"初始保证金{6000//lev} 维持保证金75", shown)
            self.assertIn("现仓强平标记价≈16923.21", shown)
            prices.add(liquidation_price(position.account, position.mark, position.config.tiers))
        self.assertEqual(len(prices), 1)
        self.assertIn("强平标记价≈多50424.04/空148350.87", first_size_hint(s))
        self.assertFalse(s.account.qty or s.plan)
        self.assertIn("强平标记价≈多无正价", first_size_hint(flat(style="conservative")))

    def test_contract_and_projected_tier_limit_are_separate_checks(self):
        s = flat(tiers=tiers("17") + [dict(lowerBound="2000", maxLeverage="8")])
        self.assertIn("≥2000限8×", " ".join(project(s, [])["lines"]))
        for lev, qty in [(18, "0.01"), (9, "0.02")]:
            blocked, rows = enter(s, lev, qty)
            self.assertEqual(rows[0]["reason"], "LEVERAGE_LIMIT")
            self.assertFalse(blocked.plan or blocked.account.qty)
        self.assertEqual(enter(s, 8, "0.02")[0].effective_leverage, 8)
        below, _ = enter(s, 17, "0.015")
        denied, rows = request(below, "ADD", qty="0.005", limit_px="100000",
                               execution="IOC", position_policy=6)
        self.assertEqual(rows[0]["reason"], "LEVERAGE_LIMIT")
        self.assertEqual(denied.account.qty, below.account.qty)

    def test_venue_revision_preserves_stop_and_original_order_evidence(self):
        s, _ = enter(flat(), 12, "0.02", plan=dict(take_profit=dict(limit_px="101000")))
        target, = s.live()
        placed = target.config_version
        for cap in ("18", "8"):
            s, _ = send(s, "ConfigChanged", dict(contract_tiers=tiers(cap)))
            s = _unpack(_pack(s))
            self.assertEqual(s.effective_leverage, 12)
            self.assertEqual(s.plan.stop, 99500)
            live, = s.live()
            self.assertEqual(live.execution_revision, s.config_version)
            self.assertEqual((live.order_id, live.config_version), (target.order_id, placed))
        self.assertIn("禁增仓", " ".join(project(s, [])["lines"]))
        s = market(s, 99400)
        self.assertFalse(s.account.qty)
        self.assertEqual(s.plan.exit_reason, "STOP")
        s, _ = send(s, "Clock", {}, delta=s.config.cancel_latency_ms)
        self.assertEqual(s.rounds[-1]["reason"], "STOP")

    def test_downgrade_cancellation_race_books_fill_and_only_allows_exits(self):
        s, _ = enter(flat(), 35, "0.02", execution="GTC", limit_px="99999", rest_ttl_ms=60000)
        s, rows = send(s, "ConfigChanged", dict(contract_tiers=tiers()))
        self.assertIn("LEVERAGE_LIMIT", [row.get("reason") for row in rows])
        s, _ = send(s, "Trade", dict(coin="BTC", tid="race", block_time=s.now+1,
                                     aggressor="SELL", px="99998", qty="1"))
        s = market(s, 100000)
        self.assertEqual((s.account.qty, s.effective_leverage, s.plan.stop), (D("0.02"), 35, 99500))
        self.assertEqual(next(iter(s.orders.values())).config_version, 1)
        actions = project(s, [])["actions"]
        self.assertNotIn("ADD", actions)
        self.assertTrue({"CLOSE", "REDUCE", "PROTECT"}.issubset(actions))
        auth = permissions(s, {}, [], actions, executable=True, timeout_ms=30000)
        self.assertFalse(auth.get("can_increase"))
        s, _ = request(s, "CLOSE", execution="IOC", limit_px="99999", qty="0.02", position_policy=6)
        self.assertFalse(s.account.qty)

    def test_conditional_entry_retains_chosen_leverage_through_refresh(self):
        s = flat(order_latency_ms=100)
        s, _ = tick(s, 1010, trade(1010, 100000))
        s, _ = enter(s, 14, "0.01", trigger=dict(operator="<=", value="99980", ttl_ms=60000))
        self.assertTrue(s.live()[0].awaiting_trigger)
        s, _ = send(s, "ConfigChanged", dict(contract_tiers=tiers("16")))
        s, _ = tick(_unpack(_pack(s)), 1030, trade(1030, 99980))
        s, _ = tick(s, 1130, book(1130, 99999, 100000))
        self.assertEqual((s.account.qty, s.effective_leverage), (D("0.01"), 14))
        self.assertEqual(next(iter(s.orders.values())).leverage, 14)


class ScheduleJournal(TestCase):
    setUp = profiles.RiskProfileTests.setUp
    actor = profiles.RiskProfileTests.actor
    feed = profiles.RiskProfileTests.feed

    def test_updates_are_versioned_deduplicated_and_recover_with_the_store(self):
        with Store(self.path, compact=True) as db:
            actor = self.actor(db)
            actor.set_contract_tiers(tiers("12"), T)
            self.feed(actor, 0)
            self.assertEqual(actor.worker.requests[0]["max_leverage"], 12)
            self.assertEqual(db.state.config_version, 2)
            actor.set_contract_tiers(tiers("12"), T+2)
            actor.pulse(T+3)
            actor.pulse(T+4)
            self.assertEqual(db.state.config_version, 2)
            actor.worker.answer("OPEN", qty="0.01", leverage=12, style_use="APPLIED",
                                plan=dict(allow_adverse_add=False, max_added_qty="0", stop_mark_px="47500"))
            actor.set_contract_tiers(tiers("9"), T+10)
            actor.pulse(T+10)
            actor.pulse(T+11)
            actor.pulse(T+200)
            self.assertFalse(db.state.account.qty or db.state.live())
            self.assertEqual(db.state.config_version, 3)
            actor.close(T+210)
            self.assertTrue(db.verify())
        with Store(self.path, compact=True) as db:
            self.assertEqual(db.state.config.contract_leverage, 9)
            self.assertTrue(db.verify())


class ScheduleCollector(IsolatedAsyncioTestCase):
    async def test_retry_does_not_replace_the_schedule_with_a_guess(self):
        seen = []
        with patch("fly.market.sources.contracts.fetch_tiers", side_effect=[OSError(), tiers()]), \
             patch("fly.market.collector.wall_ms", return_value=T), \
             patch("fly.market.collector.asyncio.sleep", side_effect=[None, asyncio.CancelledError]) as sleep:
            with self.assertRaises(asyncio.CancelledError):
                await _contract_updates(lambda schedule, now: seen.append((schedule, now)))
        self.assertEqual(seen, [(tiers(), T)])
        self.assertEqual([a.args[0] for a in sleep.call_args_list], [300, 21600])
