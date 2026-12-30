"""Real HL view and execution config, no wall-clock sleeps or model calls."""

from copy import deepcopy
from decimal import Decimal as D, localcontext
import json
from types import SimpleNamespace
import unittest

from fly.ledger import Account
from fly.market.core import Market, Stamp
from fly.matching import make_book
from fly.runtime.cooldown import Cooldown, HISTORY_MS, MIN_PAUSE_MS, MIN_SAMPLES, WINDOW_MS
from fly.state import State
from tests.support import config


STEP = 3_000
TRIGGER = [{"kind": "LIQUIDATION_TRIGGERED"}]


def quote(*, width=2, buy="1", sell="1", extra=False):
    bids = [[str(50000 - width // 2), buy]]
    asks = [[str(50000 + width // 2), sell]]
    if extra:
        bids.append(["49900", "1"])
        asks.append(["50100", "1"])
    return make_book("public", bids, asks)


class Run:
    def __init__(self):
        self.market = Market()
        self.hl = self.market.venues["hl"]
        self.state = State(config(stale_ms=STEP), Account(D(5000)), 0)
        self.cool = Cooldown(stale_ms=STEP)
        self.now = 0
        self.book = quote()
        self.tick()

    def tick(self, advance=0, *, mark=50000, hits=(), facts=(), records=(), omit=None, used=False):
        self.now += advance
        s = self.state
        s.now = s.book_ms = s.mark_ms = s.trade_ms = self.now
        s.mark = self.hl.ctx["mark"] = D(mark)
        s.book = self.book
        self.hl.book_used = used
        self.hl.depth.add(s.book, self.now)
        for field in ("book", "mark", "trade"):
            if field != omit:
                self.hl.stamps[field] = Stamp(self.now, self.now)
        self.cool.observe(self.market, self.now, hits=hits, facts=facts)
        return self.cool.update(s, records)

    def run(self, duration, **kwargs):
        stop = self.now + duration
        released = []
        while self.now < stop:
            if self.tick(min(STEP, stop - self.now), **kwargs):
                released.append(self.now)
        return released

    def liquidate(self):
        self.run(MIN_SAMPLES * WINDOW_MS)
        self.tick(records=TRIGGER)
        assert self.cool.blocked and self.cool.source == "prior"


class CooldownTests(unittest.TestCase):
    def test_trigger_and_clear_only_after_no_remaining_exposure_orders_or_receipts(self):
        r = Run()
        for kind in ("STOP_TRIGGERED", "FORCED_REDUCE", "FILL", "ENTRY_INVALIDATED"):
            r.tick(records=[{"kind": kind}])
            self.assertFalse(r.cool.blocked)
        r.state.account.qty = D("0.01")
        r.state.plan = SimpleNamespace(exit_reason="LIQUIDATION")
        r.tick(records=TRIGGER)
        self.assertTrue(r.cool.blocked)
        self.assertEqual(r.cool.reason, "SETTLING")
        r.state.plan = None
        r.tick(STEP)
        self.assertIsNone(r.cool.settled_ms)
        r.state.account.qty = D(0)
        r.state.orders["o"] = SimpleNamespace(active=True)
        r.tick(STEP)
        self.assertIsNone(r.cool.settled_ms)
        r.state.orders["o"].active = False
        r.state.receipts["r"] = True
        r.tick(STEP)
        self.assertIsNone(r.cool.settled_ms)
        r.state.receipts.clear()
        r.tick(STEP)
        self.assertEqual(r.cool.settled_ms, r.now)
        self.assertIn("1800秒", r.cool.note(r.now))
        # Reconciliation reopened. The old flat timestamp is no longer a safe reference.
        r.state.receipts["r"] = True
        r.tick(STEP)
        self.assertIsNone(r.cool.settled_ms)
        r.state.receipts.clear()
        r.tick(STEP)
        self.assertEqual(r.cool.settled_ms, r.now)

    def test_exact_minimum_pause_ignores_binance_and_never_modifies_ledger(self):
        r = Run()
        r.liquidate()
        bn = [{"venue": "binance", "reason": "mid_10s_bps"}, {"reason": "binance_shock"}]
        r.market.venues["binance"].gaps["book"] = {}
        self.assertFalse(r.run(MIN_PAUSE_MS - 1, hits=bn))
        self.assertEqual(r.cool.passed, 2)
        before = deepcopy(r.state)
        with localcontext() as ctx:
            ctx.prec = 4
            self.assertTrue(r.tick(1, hits=bn))
        before.now = before.book_ms = before.mark_ms = before.trade_ms = r.now
        self.assertEqual(r.state, before)
        self.assertFalse(r.cool.blocked)
        self.assertIsNone(r.cool.note(r.now))
        self.assertFalse(r.tick(STEP))

    def test_cold_start_requires_complete_reference_then_two_distinct_windows(self):
        r = Run()
        r.tick(records=TRIGGER)
        self.assertFalse(r.run(MIN_PAUSE_MS))
        self.assertEqual(r.cool.reason, "BASELINE_WARMUP")
        self.assertIn("补充", r.cool.note(r.now))
        self.assertFalse(r.run(MIN_SAMPLES * WINDOW_MS - MIN_PAUSE_MS))
        self.assertEqual(r.cool.source, "supplemented")
        self.assertEqual(r.cool.passed, 0)
        self.assertFalse(r.run(2 * WINDOW_MS - 1))
        self.assertTrue(r.tick(1))

    def test_frozen_p90_excludes_old_outlier_and_rolling_sample_never_self_normalizes(self):
        r = Run()
        r.book = quote(width=100)
        r.tick()
        r.book = quote()
        r.liquidate()
        frozen = r.cool.baseline
        # 2 / 50000 = 0.4 bp. One wider window is above the nearest-rank P90.
        self.assertEqual(frozen[1], 40_000)
        self.assertEqual(
            r.cool.baseline_bps,
            {"mark_range": "0", "spread": "0.4", "buy_impact": "0.2", "sell_impact": "0.2"},
        )
        r.book = quote(width=10)
        self.assertFalse(r.run((MIN_SAMPLES + 2) * WINDOW_MS))
        self.assertEqual(r.cool.baseline, frozen)
        self.assertEqual(r.cool.passed, 0)
        r.book = quote()
        self.assertFalse(r.run(3 * WINDOW_MS - 1))
        self.assertTrue(r.tick(1))

    def test_same_spread_but_worse_fixed_notional_impact_blocks_each_side(self):
        for side in ("buy", "sell"):
            with self.subTest(side=side):
                r = Run()
                r.liquidate()
                r.book = quote(**{side: "0.001"}, extra=True)
                old = deepcopy(r.book)
                self.assertFalse(r.run(MIN_PAUSE_MS))
                self.assertEqual(r.cool.passed, 0)
                self.assertEqual(r.book, old)
                r.book = quote(**{side: "0.001"})
                self.assertFalse(r.run(WINDOW_MS))
                self.assertEqual(r.cool.passed, 0)

    def test_shock_or_gap_discards_continuity_even_if_same_group_also_fresh(self):
        for kwargs in (
            dict(hits=[{"venue": "hl", "reason": "mid_1m_bps"}]),
            dict(facts=[("wire", "Gap", dict(stream="Book", active=True), None)]),
        ):
            with self.subTest(kwargs=kwargs):
                r = Run()
                r.liquidate()
                r.run(MIN_PAUSE_MS - STEP)
                self.assertFalse(r.tick(STEP, **kwargs))
                self.assertEqual(r.cool.passed, 0)
                r.tick(1)
                self.assertFalse(r.run(2 * WINDOW_MS - 1))
                self.assertTrue(r.tick(1))

    def test_each_stream_must_be_continuous_not_only_fresh_at_end(self):
        for field in ("book", "trade", "mark"):
            with self.subTest(field=field):
                r = Run()
                r.liquidate()
                r.run(MIN_PAUSE_MS - 2 * STEP)
                r.tick(STEP, omit=field)
                self.assertFalse(r.tick(STEP, omit=field))
                self.assertEqual(r.cool.passed, 0)
                r.tick(1)
                self.assertFalse(r.run(2 * WINDOW_MS - 1))
                self.assertTrue(r.tick(1))
        r = Run()
        r.liquidate()
        r.run(MIN_PAUSE_MS - STEP)
        # Coalesced fresh updates cannot hide the preceding lapse.
        self.assertFalse(r.tick(STEP + 1))
        self.assertEqual(r.cool.passed, 0)

    def test_mark_excursion_and_consumed_book_cannot_release(self):
        r = Run()
        r.liquidate()
        r.run(MIN_PAUSE_MS - 2 * STEP)
        self.assertFalse(r.tick(STEP, mark=50100))
        self.assertFalse(r.tick(STEP))
        self.assertEqual(r.cool.passed, 0)
        r.run(2 * WINDOW_MS - 1)
        self.assertFalse(r.tick(1, used=True))
        self.assertTrue(r.tick(1))

    def test_equity_margin_and_real_minimum_order_budget_are_independent_gates(self):
        r = Run()
        r.liquidate()
        original = r.state.config
        r.state.account.cash = D(0)
        self.assertFalse(r.run(MIN_PAUSE_MS))
        self.assertEqual(r.cool.reason, "ACCOUNT_LIMIT")
        r.state.account.cash = D("1.5")
        self.assertFalse(r.tick(1))
        r.state.account.cash = D(5000)
        r.state.config = original.changed(dict(leverage="21"))
        self.assertFalse(r.tick(1))
        r.state.config = original.changed(dict(risk_target=dict(mode="fixed_usd", value="0.01")))
        self.assertFalse(r.tick(1))
        r.state.config = original
        r.state.frozen = True
        self.assertFalse(r.tick(1))
        r.state.frozen = False
        self.assertTrue(r.tick(1))

    def test_checkpoint_preserves_lock_and_thresholds_never_partial_passes(self):
        r = Run()
        self.assertFalse(r.cool.dirty)
        r.run(WINDOW_MS - 1)
        self.assertFalse(r.cool.dirty)
        r.tick(1)
        self.assertTrue(r.cool.dirty)
        r.cool = Cooldown(json.loads(json.dumps(r.cool.checkpoint())))
        r.tick()
        self.assertFalse(r.cool.dirty)
        r.liquidate()
        r.run(MIN_PAUSE_MS - 1)
        cp = r.cool.checkpoint()
        self.assertFalse(r.cool.dirty)
        r.cool = Cooldown(json.loads(json.dumps(cp)))
        self.assertEqual(r.cool.checkpoint(), cp)
        self.assertEqual(r.cool.passed, 0)
        self.assertFalse(r.tick(1))
        self.assertFalse(r.run(2 * WINDOW_MS - 1))
        self.assertTrue(r.tick(1))
        with self.assertRaisesRegex(ValueError, "INVALID_COOLDOWN_HISTORY"):
            Cooldown(dict(cp, history="bad"))

    def test_expired_history_cannot_release_a_new_liquidation(self):
        r = Run()
        r.run(MIN_SAMPLES * WINDOW_MS)
        r.tick(HISTORY_MS + 1, records=TRIGGER)
        self.assertTrue(r.cool.blocked)
        self.assertIsNone(r.cool.baseline)
        self.assertFalse(r.run(MIN_PAUSE_MS))

    def test_continuous_offline_cursor_split_preserves_exact_window_and_passes(self):
        from fly.store import _pack, _unpack

        def split(r):
            partial = _unpack(_pack(r.cool.script_checkpoint()))
            r.cool = Cooldown(r.cool.checkpoint(), stale_ms=STEP)
            r.cool.restore_script(partial)

        r = Run()
        r.run(MIN_SAMPLES * WINDOW_MS - 1)
        split(r)
        r.tick(1, records=TRIGGER)
        self.assertIsNotNone(r.cool.baseline)
        r.run(MIN_PAUSE_MS - 1)
        self.assertEqual(r.cool.passed, 2)
        split(r)
        self.assertTrue(r.tick(1))
        self.assertEqual(r.cool.observation["passed"], 2)
        self.assertEqual(r.cool.observation["metrics_bps"], r.cool.observation["threshold_bps"])

    def test_new_liquidation_on_release_boundary_restarts_the_flat_timer(self):
        r = Run()
        r.liquidate()
        frozen = r.cool.baseline
        r.run(MIN_PAUSE_MS - 1)
        self.assertFalse(r.tick(1, records=TRIGGER))
        self.assertEqual(r.cool.settled_ms, r.now)
        self.assertEqual(r.cool.passed, 0)
        self.assertEqual(r.cool.baseline, frozen)
