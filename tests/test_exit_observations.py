"""Execution-linked alternatives. Run feeds identical batches into a separate observer."""

from copy import deepcopy
from decimal import Decimal as D, localcontext
import unittest

from fly.runtime.exit_observations import ExitTracker, HOUR, MINUTE
from tests.test_review_counterfactual import FEE, Run, book


class Observer(ExitTracker):
    def __init__(self, minutes=None):
        super().__init__()
        self.opening = dict(
            plan_id="open", notes=dict(why="结构突破", basis_tf="4h", horizon_min=minutes)
        )

    def observe(self, before, state, group, records, result):
        facts = [(e.event_id, e.kind, e.payload, e.exchange_ms) for e in group if e.kind != "Command"]
        self.advance(state.now, facts)
        self.record(before, state, facts, records, result, self.opening, "v2")

    def read(self, now):
        log = {}
        self.flush(log, now)
        return log.get("exit_observations", [])


def scenario(minutes=None, **options):
    run = Run(**(dict(stale_ms=7_200_000) | options))
    run.probe = Observer(minutes)
    return run


def paid(at):
    return "FundingSettled", dict(settlement_ms=at, oracle_px="84500", rate="0.0001")


class ExitObservationTests(unittest.TestCase):
    def test_actual_flat_observes_earlier_book_and_preserves_unchanged_ledger(self):
        run = scenario(30)
        run.command(5, "CLOSE", qty="0.02")
        self.assertIsNone(run.state.plan)
        cash = run.state.account.cash
        run.tick(14 * MINUTE, book("before", 85200))
        self.assertFalse(run.probe.results)
        # The next book arrives AFTER the 15m cutoff. Do not leak that price.
        run.tick(15 * MINUTE + 6, book("later", 85100))
        (row,) = run.probe.read(run.state.now)
        self.assertEqual(row["due_ms"], run.t + 15 * MINUTE + 5)
        self.assertEqual(row["basis_tf"], "4h")
        self.assertEqual(D(row["actual_usd"]), cash - 5000)
        self.assertEqual(D(row["delta_usd"]), D(".02") * (84999 - 85200) * (1 - FEE))
        self.assertEqual(D(row["actual_usd"]) - D(row["hold_usd"]), D(row["delta_usd"]))
        run.tick(30 * MINUTE, book("plan", 84700))
        (plan,) = run.probe.read(run.state.now)
        self.assertEqual(plan["horizon"], "plan")
        self.assertEqual(D(plan["delta_usd"]), D(".02") * (84999 - 84700) * (1 - FEE))
        self.assertEqual(run.state.account.cash, cash)
        self.assertEqual(len(run.state.fills), 2)
        self.assertEqual(len(run.probe.active), 1)

    def test_early_stop_after_latency_beats_later_extreme_price_and_gap(self):
        run = scenario(order_latency_ms=100)
        run.command(110, "CLOSE", qty="0.02")
        run.tick(210, ("Clock", {}))
        run.stop(250)
        run.tick(600, ("Mark", dict(mark="76000")), ("Gap", dict(stream="Book", active=True)))
        self.assertFalse(run.probe.results)
        run.tick(HOUR + 211, ("Clock", {}))
        rows = run.probe.read(run.state.now)
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row["hold_result"], "STOP")
            self.assertEqual(row["hold_closed_ms"], run.t + 350)
            self.assertEqual(D(row["delta_usd"]), D(".02") * (84999 - 83990) * (1 - FEE))
            self.assertEqual(D(row["adverse_usd"]), D(".02") * (84999 - 84000))
        self.assertFalse(run.probe.active)

    def test_short_and_partial_only_value_the_quantity_that_left(self):
        run = scenario(short=True)
        run.command(10, limit="85500")
        run.tick(15 * MINUTE + 10, book("b", 85100), ("Mark", dict(mark="85101")))
        (row,) = run.probe.read(run.state.now)
        self.assertEqual(D(row["qty_btc"]), D(".01"))
        self.assertEqual(D(row["adverse_usd"]), D("1"))
        self.assertEqual(D(row["delta_usd"]), D("1") * (1 + FEE))
        self.assertEqual(D(row["actual_usd"]), D("-.01") * (1 + (85000 + 85001) * FEE))

    def test_original_attached_maker_tp_survives_immediate_close(self):
        run = scenario(target=True, cancel_latency_ms=0)
        run.command(10, "CLOSE", qty="0.02")
        run.tick(
            20,
            (
                "Trade",
                dict(
                    coin="BTC", block_time=run.t + 20, tid="tp", aggressor="BUY", px="85500", qty="0.02"
                ),
            ),
        )
        run.tick(15 * MINUTE + 10, ("Clock", {}))
        (row,) = run.probe.read(run.state.now)
        self.assertEqual(row["hold_result"], "RESTING_EXIT")
        self.assertEqual(D(row["hold_usd"]), D(".02") * (500 - 85000 * FEE - 85500 * D(".00015")))

    def test_late_funding_does_not_replace_the_observation_price(self):
        run = scenario()
        run.command(5)
        run.tick(HOUR + 5, book("at", 85099))
        (point,) = run.probe.read(run.state.now)
        self.assertEqual(point["horizon"], "15m")
        with localcontext() as ctx:
            ctx.prec = 4
            run.tick(HOUR + 5000, book("later", 86000), paid(run.t + HOUR))
        (hour,) = run.probe.read(run.state.now)
        self.assertEqual(D(hour["delta_usd"]), D("-1") * (1 - FEE) + D(".0845"))
        self.assertFalse(run.probe.active)

    def test_missing_funding_and_insufficient_depth_never_fabricate_a_price(self):
        run = scenario()
        run.command(5)
        run.tick(
            15 * MINUTE + 5,
            ("Book", dict(book_id="tiny", bids=[["85030", "0.001"]], asks=[["85031", "1"]])),
        )
        (row,) = run.probe.read(run.state.now)
        self.assertEqual(row["reason"], "INSUFFICIENT_DEPTH")
        run.tick(30 * MINUTE, book("ok", 85000))
        run.tick(HOUR + 100_000, ("Clock", {}))
        (late,) = run.probe.read(run.state.now)
        self.assertEqual(late["reason"], "MISSING_FUNDING")
        self.assertIsNone(late["delta_usd"])

    def test_cancelled_rejected_or_unfilled_does_not_start_and_gap_invalidates_once(self):
        run = scenario()
        run.command(10, limit="87000")
        self.assertFalse(run.probe.active or run.probe.orders)
        run.command(20)
        run.tick(21, ("Gap", dict(stream="Mark", active=True)))
        run.tick(22, ("Gap", dict(stream="Book", active=True)))
        self.assertEqual([r["reason"] for r in run.probe.results], ["DATA_GAP"] * 2)
        self.assertFalse(run.probe.active)

    def test_protective_order_is_not_an_ai_exit(self):
        run = scenario()
        run.stop(1)
        self.assertFalse(run.probe.active or run.probe.orders or run.probe.results)

    def test_observation_checkpoint_cannot_restore_an_order_or_leak_newer_results(self):
        run = scenario(720)
        run.command(10)
        saved = deepcopy(run.probe.checkpoint())
        self.assertNotIn("book", str(saved))
        self.assertNotIn("timers", str(saved))
        run.tick(15 * MINUTE + 10, book("b", 85100))
        log = {}
        run.probe.interrupt(saved, log, run.state.now)
        self.assertEqual(len(log["exit_observations"]), 3)
        self.assertFalse(run.probe.active or run.probe.results)
        self.assertEqual({r["reason"] for r in log["exit_observations"]}, {"OBSERVATION_INTERRUPTED"})

    def test_locked_price_waits_for_funding_even_after_data_gap(self):
        run = scenario(720)
        run.command(5)
        run.tick(HOUR + 5, book("at", 85099))
        run.probe.read(run.state.now)
        run.tick(HOUR + 100, ("Gap", dict(stream="Book", active=True)))
        (future,) = run.probe.read(run.state.now)
        self.assertEqual((future["horizon"], future["reason"]), ("plan", "DATA_GAP"))
        run.tick(HOUR + 5_000, paid(run.t + HOUR))
        (hour,) = run.probe.read(run.state.now)
        self.assertEqual(D(hour["delta_usd"]), D("-1") * (1 - FEE) + D(".0845"))

    def test_single_ioc_multiple_levels_uses_one_depth_ladder(self):
        run = scenario()
        run.tick(
            2,
            (
                "Book",
                dict(
                    book_id="split", bids=[["84992", "0.005"], ["84991", "0.02"]], asks=[["84993", "1"]]
                ),
            ),
        )
        run.command(5)
        self.assertEqual(len(run.probe.active), 1)
        run.tick(
            15 * MINUTE + 5,
            (
                "Book",
                dict(
                    book_id="depth", bids=[["85020", "0.005"], ["85000", "0.01"]], asks=[["85030", "1"]]
                ),
            ),
        )
        first, second = run.probe.read(run.state.now)
        self.assertNotEqual(first["fill_id"], second["fill_id"])
        self.assertEqual(first["command_id"], second["command_id"])
        self.assertEqual(
            D(first["delta_usd"]) + D(second["delta_usd"]),
            D("0.01") * (D("84991.5") - 85010) * (1 - FEE),
        )

    def test_maker_exit_fills_separately_reuses_decision_without_reusing_quantity(self):
        run = scenario()
        run.tick(
            1,
            (
                "Book",
                dict(book_id="maker", bids=[["84999", "1"]], asks=[["85000", "0.01"], ["85200", "1"]]),
            ),
        )
        cmd = dict(
            command_id="exit",
            decision_id="exit",
            snapshot_id="s",
            action="REDUCE",
            account_version=run.state.version,
            config_version=run.state.config_version,
            valid_until_ms=run.t + 5000,
            execution="ALO",
            qty="0.01",
            limit_px="85100",
            rest_ttl_ms=4000,
        )
        result = dict(
            command_id="exit", action="REDUCE", outcome="APPROVED", notes=dict(why="先锁一部分")
        )
        run.tick(5, ("Command", cmd), result=result)
        self.assertFalse(run.probe.active)
        for at, qty in ((20, "0.003"), (30, "0.007")):
            run.tick(
                at,
                (
                    "Trade",
                    dict(
                        coin="BTC",
                        block_time=run.t + at,
                        tid=str(at),
                        aggressor="BUY",
                        px="85100",
                        qty=qty,
                    ),
                ),
            )
        self.assertEqual(len(run.probe.active), 2)
        run.tick(31, book("last", 84995))
        run.tick(15 * MINUTE + 30, ("Clock", {}))
        samples = run.probe.read(run.state.now)
        self.assertEqual([D(r["qty_btc"]) for r in samples], [D(".003"), D(".007")])
        self.assertEqual({r["why"] for r in samples}, {"先锁一部分"})
        self.assertEqual(
            sum(D(r["actual_usd"]) for r in samples),
            D(".01") * (100 - 85100 * D(".00015") - 85000 * FEE),
        )
        self.assertEqual(sum(D(r["hold_usd"]) for r in samples), D(".01") * (-5 - (85000 + 84995) * FEE))

    def test_at_hour_taker_pays_once_before_leaving_even_when_payment_arrives_late(self):
        for delay in (0, 1):
            with self.subTest(delay=delay):
                run = scenario(order_latency_ms=10)
                run.command(HOUR - 10)
                run.tick(HOUR, *([paid(run.t + HOUR)] if not delay else [("Clock", {})]))
                if delay:
                    run.tick(HOUR + delay, paid(run.t + HOUR))
                run.tick(HOUR + 15 * MINUTE, book("same", 84999))
                (sample,) = run.probe.read(run.state.now)
                self.assertEqual(D(sample["delta_usd"]), 0)
                self.assertEqual(D(sample["extra_funding_usd"]), 0)
                self.assertEqual(
                    D(sample["actual_usd"]), D(".01") * (-1 - (85000 + 84999) * FEE) - D(".0845")
                )

    def test_original_half_day_horizon_spans_hours_and_survives_a_later_real_exit(self):
        run = scenario(720)
        run.command(10)
        run.command(50, "CLOSE", qty="0.01")
        cash = run.state.account.cash
        self.assertEqual(run.state.account.qty, 0)
        for hour in range(1, 13):
            run.tick(
                HOUR * hour,
                book("hour-" + str(hour), 85199),
                ("Mark", dict(mark="85200")),
                paid(run.t + HOUR * hour),
            )
        results = run.probe.read(run.state.now)
        final = [r for r in results if r["horizon"] == "plan"]
        self.assertEqual(len(final), 2)
        self.assertEqual({r["due_ms"] for r in final}, {run.t + 12 * HOUR})
        for row in final:
            self.assertEqual(row["hold_result"], "DEPTH")
            self.assertEqual(D(row["extra_funding_usd"]), D("-.0845") * 12)
            self.assertEqual(D(row["delta_usd"]), -2 * (1 - FEE) + D(".0845") * 12)
        self.assertEqual(sum(D(r["actual_usd"]) for r in final), cash - 5000)
        self.assertEqual(run.state.account.cash, cash)
        self.assertFalse(run.probe.active)

    def test_measurement_limits_do_not_prevent_an_exit(self):
        from unittest.mock import patch

        run = scenario(31 * 24 * 60)
        with patch("fly.runtime.exit_observations.MAX_BRANCHES", 0):
            run.command(10, "CLOSE", qty="0.02")
        self.assertEqual(run.state.account.qty, 0)
        results = run.probe.read(run.state.now)
        self.assertEqual({r["horizon"] for r in results}, {"15m", "1h"})
        self.assertEqual({r["reason"] for r in results}, {"OBSERVATION_CAPACITY"})
        self.assertTrue(all(r["delta_usd"] is None for r in results))
