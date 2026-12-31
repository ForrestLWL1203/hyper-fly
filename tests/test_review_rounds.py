"""A window selects rounds by lifecycle. Ledger values span the entire round."""

import unittest
from dataclasses import asdict
from decimal import Decimal as D, localcontext

from fly.engine import step
from fly.market.paper import _observe
from fly.review.rounds import summarize_rounds
from tests import test_managed_intents as intents
from tests import test_managed_protection as protected
from tests.support import events
from tests.test_cancel_race import open_with_target, trade
from tests.test_controls import send
from tests.test_exit_policy import close, opened
from tests.test_ioc import drive


def observed(inputs):
    state, rounds = None, {}
    for event in inputs:
        previous = state
        state, records = step(previous, event)
        _observe(rounds, previous, state, records)
    return state, {pid: asdict(item) for pid, item in rounds.items()}


def review(state, results=(), *, start=0, end=None, obs=None):
    return summarize_rounds(
        state, results, start_ms=start, end_ms=end or state.now + 1, excursions=obs or {}
    )


def entry(at):
    return dict(
        command_id="open",
        at_ms=at,
        outcome="APPROVED",
        action="OPEN",
        model="mock",
        model_name="fixture-a",
        config_version=1,
        template_hash="first-template",
        style_hash="first-style",
        notes=dict(why="买盘增强", invalid_if="买盘消失"),
    )


class RoundTests(unittest.TestCase):
    def test_managed_adds_count_filled_intents_across_window_and_close(self):
        legs = [
            dict(intent_id=f"leg{i}", execution="ALO", qty="0.002",
                 limit_px=str(84500 - i), rest_ttl_ms=200)
            for i in range(2)
        ]
        s, _ = intents.request(intents.opened(), "ADD", plan_id="open", batch_id="two", legs=legs)
        self.assertEqual(review(s)[0]["add_count"], 0)
        s = intents.sell(s, "0.001")
        self.assertEqual(review(s)[0]["add_count"], 1)
        s = intents.sell(s, "0.003", 84499)
        held = review(s)[0]
        self.assertEqual(len(s.plan.adverse_intents), 2)
        s, _ = intents.request(s, "CLOSE", qty="0.009", execution="IOC", limit_px="84490")
        closed = review(s, start=s.now)[0]
        self.assertTrue(closed["cross_window"])
        self.assertEqual(closed["exit_reason"], "AI_CLOSE")
        for row in (held, closed):
            self.assertEqual((row["add_decisions"], row["add_count"], row["adverse_adds"]), (1, 2, 2))

    def test_opening_ladder_counts_only_later_legs_and_not_an_add_decision(self):
        seq = intents.inputs()[:3]
        seq[2]["payload"].update(bids=[["84497", "1"]], asks=[["84501", "1"]])
        s = intents.play(seq)
        legs = [
            dict(intent_id=f"entry{i}", execution="ALO", qty="0.002",
                 limit_px=str(84500 - i), rest_ttl_ms=200)
            for i in range(3)
        ]
        s, _ = intents.request(
            s, "OPEN", direction="LONG", plan=intents.inputs()[3]["payload"]["plan"],
            plan_id="multi", batch_id="entries", legs=legs,
        )
        s = intents.sell(intents.sell(s, "0.002"), "0.004", 84498)
        row = review(s)[0]
        self.assertEqual((row["add_decisions"], row["add_count"], row["adverse_adds"]), (0, 2, 2))

    def test_replacement_and_profitable_roll_do_not_overstate_adverse_use(self):
        s, _ = intents.resting(intents.opened(), qty="0.004")
        parent = s.live()[0].order_id
        s = intents.sell(s, "0.002")
        s, _ = intents.request(s, "CANCEL", order_id=parent)
        s, _ = intents.request(
            intents.clock(s, 30), "ADD", qty="0.002", execution="IOC",
            limit_px="84501", replaces_order_id=parent,
        )
        self.assertEqual(s.account.qty, D("0.009"))
        row = review(s)[0]
        self.assertEqual((row["add_decisions"], row["add_count"], row["adverse_adds"]), (1, 1, 1))
        roll, _ = protected.roll(protected.up(), stop_mark_px="103200", min_profit_usd="90")
        row = review(roll)[0]
        self.assertEqual((row["add_decisions"], row["add_count"], row["adverse_adds"]), (1, 1, 0))

    def test_cross_window_stop_includes_fees_funding_extrema_and_original_entry(self):
        state, obs = observed(events())
        opened_ms = state.fills[0]["time_ms"]
        original = entry(opened_ms)
        changed = dict(original, command_id="add", action="ADD", model="other", style_hash="new")
        (row,) = review(state, [original, changed], start=state.now, obs=obs)
        self.assertEqual((row["plan_id"], row["side"], row["exit_reason"]), ("open", "LONG", "STOP"))
        self.assertEqual((row["opened_ms"], row["closed_ms"]), (opened_ms, state.now))
        self.assertTrue(row["cross_window"])
        self.assertEqual(row["held_ms"], 1200)
        self.assertEqual((row["add_count"], row["reduce_count"]), (1, 1))
        self.assertEqual(row["net_usd"], D("-7.118"))
        self.assertEqual((row["fees_usd"], row["funding_usd"]), (D("1.908"), D("-.21")))
        self.assertEqual((row["mfe_usd"], row["mae_usd"]), (D("25"), D("-13.5")))
        self.assertTrue(row["uncertain"])
        self.assertEqual((row["entry_why"], row["invalid_if"]), ("买盘增强", "买盘消失"))
        for key in ("model", "model_name", "template_hash", "style_hash", "config_version"):
            self.assertEqual(row[key], original[key])
        self.assertEqual(review(state, start=state.now + 1, end=state.now + 2), [])

    def test_open_round_at_cut_values_remainder_only_while_mark_is_fresh(self):
        state, obs = observed(events()[:11])
        opened_ms = state.fills[0]["time_ms"]
        with localcontext() as ctx:
            ctx.prec = 3
            (row,) = review(state, start=opened_ms, obs=obs)
        self.assertFalse(row["cross_window"])
        self.assertIsNone(row["closed_ms"])
        self.assertIsNone(row["exit_reason"])
        self.assertEqual(row["held_ms"], 701)
        self.assertEqual(row["net_usd"], D("23.448325"))
        cutoff = state.mark_ms + state.config.stale_ms + 1
        self.assertEqual(review(state, end=cutoff)[0]["net_usd"], row["net_usd"])
        self.assertIsNone(review(state, end=cutoff + 1, obs=obs)[0]["net_usd"])
        gap, _ = send(state, "Gap", dict(stream="Mark", active=True))
        self.assertIsNone(review(gap, obs=obs)[0]["net_usd"])

    def test_intraday_context_comes_only_from_the_original_entry(self):
        state, _ = observed(events())
        volatility = "持有波幅USD 1h/2h/3h/4h高低差中位数=210/320/490/540"
        short = ["短线结构 15m=84500→85000", "短线成交 5m买60%", "已收ATR14美元 5m/15m/1h=70/110/250"]
        original = entry(state.fills[0]["time_ms"])
        original["market"] = [short[0], volatility, "已收ATR14美元 1m/5m/15m/1h=缺", *short[1:]]
        later = dict(entry(state.now + 1), market=["短线结构 15m=85000→85500"])
        (row,) = review(state, [original, later], start=state.now)
        self.assertEqual(row["entry_context"]["volatility"], volatility)
        self.assertEqual(row["entry_context"]["intraday"], short)

    def test_late_settlement_adjusts_only_the_known_closed_round(self):
        state, obs = observed(events())
        after, _ = send(
            state,
            "FundingSettled",
            dict(settlement_ms=state.fills[0]["time_ms"] + 1, oracle_px="85000", rate="0.0001"),
        )
        (row,) = review(after, obs=obs)
        self.assertEqual((row["funding_usd"], row["net_usd"]), (D("-.38"), D("-7.288")))
        self.assertEqual(review(after, start=after.now), [])

    def test_many_legs_and_partial_fills_count_as_one_independent_reduction(self):
        state, _ = drive(events("ladder_stop"))
        (row,) = review(state, [entry(state.fills[0]["time_ms"])])
        self.assertEqual((row["plan_id"], row["entry_command_id"]), ("long", "open"))
        self.assertEqual(row["entry_why"], "买盘增强")
        self.assertEqual((row["reduce_count"], row["exit_reason"]), (1, "STOP"))

    def test_expiry_ioc_first_fill_uses_parent_open_and_unfilled_quotes_are_absent(self):
        seq = [e for e in events("alo_expiry_ioc") if e.kind != "Trade"]
        pending, _ = drive(seq[:4])
        self.assertEqual(review(pending), [])
        state, _ = drive(seq)
        self.assertEqual(state.fills[0]["order_id"], "open~ioc")
        (row,) = review(state, [entry(pending.now)])
        self.assertEqual(row["opened_ms"], state.fills[0]["time_ms"])
        self.assertEqual((row["add_count"], row["entry_why"]), (0, "买盘增强"))

    def test_close_and_attached_target_have_distinct_origins(self):
        short, _ = close(opened(short=True), price="85001")
        (row,) = review(short)
        self.assertEqual((row["side"], row["exit_reason"]), ("SHORT", "AI_CLOSE"))
        target = trade(trade(open_with_target(), 100, "0.020"), 200, "0.020", buying=True)
        (row,) = review(target)
        self.assertEqual((row["exit_reason"], row["reduce_count"]), ("TP", 0))

    def test_missing_or_future_evidence_does_not_assign_a_model(self):
        state = opened()
        rejected = dict(entry(state.now), outcome="REJECTED")
        (row,) = review(state, [rejected, entry(state.now + 1)])
        self.assertNotIn("entry_context", row)
        for key in ("model", "style_hash", "entry_why", "invalid_if", "mfe_usd", "mae_usd"):
            self.assertIsNone(row[key])
        seq = events()[:1]
        seq[0].payload["position"] = dict(qty="-0.02", entry_px="85000")
        state, obs = observed(seq)
        (row,) = review(state, obs=obs)
        self.assertTrue(row["seeded"])
        self.assertEqual(row["side"], "SHORT")
        for key in ("entry_command_id", "config_version", "net_usd", "mfe_usd", "mae_usd"):
            self.assertIsNone(row[key])
