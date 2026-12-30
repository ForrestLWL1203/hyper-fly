"""Paper execution v2 at the boundaries between input events and timed orders."""

import unittest
from decimal import Decimal as D

from fly.engine import step, step_group
from fly.model import Event
from fly.store import _pack, _unpack
from tests import test_cancel_race as race
from tests.support import events, rows
from tests.test_ai_exit import quote, request
from tests.test_concurrent import collision
from tests.test_controls import send
from tests.test_exit_policy import opened, trade
from tests.test_ioc import drive


def resizing():
    data = rows("alo_cancel_stop")[:4]
    data[0]["payload"]["execution_version"] = 2
    data[2]["payload"].update(bids=[["84499", "1"]], asks=[["84501", "1"], ["88000", "1"]])
    data[3]["payload"]["plan"]["take_profit"] = dict(limit_px="85500", rest_ttl_ms=1000)
    state = race.trade(race.play(data), 100, "0.006")
    (old,) = race.targets(state)
    return race.trade(state, 200, "0.014"), old.order_id


class ReplacementTests(unittest.TestCase):
    def test_reconcile_canceled_target_before_renewal_or_expiry(self):
        state, old = resizing()
        mismatch = race.send(state, 300, "Receipt", order_id=old, cumulative_qty="0.005")
        pending = race.send(mismatch, 500, "Clock")
        self.assertFalse(race.targets(pending))
        self.assertTrue(pending.plan.tp_refresh)
        held = race.trade(_unpack(_pack(pending)), 600, "0.020", buying=True)
        self.assertEqual(held.account.qty, D(".020"))
        held = race.book(held, 650)
        for at in (700, 1100):
            result = race.send(held, at, "Receipt", order_id=old, cumulative_qty="0")
            self.assertFalse(result.receipts)
            self.assertEqual(result.plan.stop, 84000)
            if at == 700:
                (replacement,) = race.targets(result)
                self.assertEqual((replacement.qty, replacement.ttl), (D(".020"), 400))
            else:
                self.assertFalse(race.targets(result))
                self.assertFalse(result.plan.tp_refresh)
        stopped = race.send(held, 700, "Mark", mark="84000")
        self.assertEqual(stopped.account.qty, 0)
        self.assertIn(old, stopped.receipts)
        self.assertEqual(stopped.plan.exit_reason, "STOP")

    def test_mismatch_in_flight_blocks_placement_until_reconciled(self):
        state, old = resizing()
        state = race.send(state, 250, "ConfigChanged", order_latency_ms=50)
        pending = race.send(state, 500, "Clock")
        self.assertEqual(race.targets(pending)[0].status, "PENDING")
        mismatch = race.send(pending, 520, "Receipt", order_id=old, cumulative_qty="0.005")
        held = race.send(mismatch, 550, "Clock")
        self.assertFalse(race.targets(held))
        renewed = race.send(held, 600, "Receipt", order_id=old, cumulative_qty="0")
        (new,) = race.targets(race.send(renewed, 650, "Clock"))
        self.assertEqual((new.status, new.qty, new.ttl), ("RESTING", D(".020"), 450))


class FundingTests(unittest.TestCase):
    def test_late_settlement_excludes_same_ms_ioc_in_v2_only(self):
        for version, charged in [(1, "-.17"), (2, "0")]:
            seq = events()[:4]
            seq[0].payload["execution_version"] = version
            before, _ = drive(seq[:3])
            cmd = seq[3]
            data = dict(settlement_ms=cmd.recv_ms, oracle_px="85000", rate="0.0001")
            fund = Event("f", cmd.seq + 1, cmd.recv_ms, "FundingSettled", data)
            punctual, _ = step_group(before, [cmd, fund])
            purchased, _ = step(before, cmd)
            late, _ = send(_unpack(_pack(purchased)), "FundingSettled", data)
            self.assertEqual(punctual.account.funding, 0)
            self.assertEqual(late.account.funding, D(charged))
            if version == 2:
                self.assertEqual(punctual.account, late.account)
                self.assertEqual(late.funding[0]["plan_id"], "")

    def test_same_ms_maker_uses_input_order_but_stop_executes_after_settlement(self):
        for first, qty in [(True, ".010"), (False, ".012")]:
            prefix, batch = collision(funding_first=first)
            prefix[0].payload["execution_version"] = 2
            state, _ = drive(prefix)
            punctual, _ = step_group(state, batch)
            self.assertEqual(punctual.funding[0]["qty"], D(qty))
            self.assertEqual(punctual.account.qty, 0)
            if not first:
                others = [e for e in batch if e.kind != "FundingSettled"]
                closed, _ = step_group(state, others)
                data = next(e.payload for e in batch if e.kind == "FundingSettled")
                late, _ = send(_unpack(_pack(closed)), "FundingSettled", data)
                self.assertEqual(late.account, punctual.account)
                self.assertEqual(late.rounds, punctual.rounds)


class RiskTests(unittest.TestCase):
    def test_delayed_correction_rearms_when_same_mark_returns_after_gap(self):
        for short, mark in [(False, "97000"), (True, "103000")]:
            data = rows("exposure_buffer")[:1]
            data[0]["payload"].update(execution_version=2, order_latency_ms=10)
            if short:
                data[0]["payload"]["position"]["qty"] = "-0.25"
            state = quote(race.play(data), int(mark))
            hard, _ = send(state, "Mark", dict(mark=mark))
            self.assertIn("GUARD/exit", hard.timers)
            missing, _ = send(hard, "Gap", dict(stream="Mark", active=True))
            self.assertNotIn("GUARD/exit", missing.timers)
            paused, _ = send(missing, "Clock", {}, 10)
            self.assertFalse(paused.fills)
            restored, _ = send(_unpack(_pack(paused)), "Mark", dict(mark=mark))
            self.assertIn("GUARD/exit", restored.timers)
            done, _ = send(restored, "Clock", {}, 10)
            self.assertEqual((done.band, len(done.fills)), ("BUFFER", 1))
            self.assertLess(abs(done.account.qty), D(".25"))

    def test_add_rechecks_executable_prices_before_consuming_depth(self):
        for short in (False, True):
            for adverse, distance, reason in [
                (False, 1, "ADD_NOT_ALLOWED"),
                (True, 1000, "PLAN_INVALID"),
                (True, 999, "FILLED"),
            ]:
                with self.subTest(short=short, distance=distance):
                    seq = events()[:4]
                    seq[0].payload["execution_version"] = 2
                    seq[3].payload["plan"]["allow_adverse_add"] = adverse
                    if short:
                        seq[2].payload.update(bids=[["85000", "1"]], asks=[["85001", "1"]])
                        seq[3].payload["direction"] = "SHORT"
                    state, _ = drive(seq)
                    state, _ = send(state, "ConfigChanged", dict(order_latency_ms=20))
                    pending, _ = request(state, "ADD", qty="0.001", execution="IOC", limit_px="85000")
                    px = 85000 + (distance + 1) * (1 if short else -1)
                    changed = quote(pending, px)
                    after, records = send(changed, "Clock", {}, 19)
                    self.assertEqual(records[-1]["reason"], reason)
                    self.assertEqual(after.plan.stop, state.plan.stop)
                    if reason == "FILLED":
                        self.assertEqual(after.plan.added, D(".001"))
                    else:
                        self.assertEqual(after.account, state.account)
                        self.assertEqual(after.book, changed.book)

    def test_expiry_ioc_cannot_average_down_without_permission(self):
        seq = events()[:4]
        seq[0].payload["execution_version"] = 2
        seq[3].payload["plan"]["allow_adverse_add"] = False
        state = quote(drive(seq)[0], 85000)
        pending, _ = request(
            state,
            "ADD",
            qty="0.001",
            execution="ALO",
            limit_px="85000",
            rest_ttl_ms=10,
            on_expiry=dict(action="IOC_REMAINDER", limit_px="85000", until_ms=state.now + 1000),
        )
        changed = quote(pending, 84998)
        after, _ = send(changed, "Clock", {}, 9)
        (child,) = [o for o in after.orders.values() if o.origin == "EXPIRY"]
        self.assertEqual((child.status, child.reason), ("CANCELED", "ADD_NOT_ALLOWED"))
        self.assertEqual(after.account, state.account)
        self.assertEqual(after.book, changed.book)

    def test_slippage_reference_survives_partial_stop_and_changes_on_new_snapshot(self):
        for short, best, far in [(False, 84000, 83747), (True, 86000, 86259)]:
            for version in (1, 2):
                state = opened(version=version, short=short, exit_slippage_bps="30")
                levels = [[str(best), "0.010"], [str(far), "1"]]
                quoted = quote(state, best, extra=levels)
                stopped, _ = send(quoted, "Mark", dict(mark=str(best)))
                if version == 1:
                    self.assertEqual(stopped.account.qty, 0)
                    continue
                self.assertEqual(abs(stopped.account.qty), D(".010"))
                self.assertEqual(stopped.plan.exit_reason, "STOP")
                held, _ = send(_unpack(_pack(stopped)), "Mark", dict(mark="85000"))
                self.assertEqual(held.fills, stopped.fills)
                done = quote(held, far)
                self.assertEqual(done.account.qty, 0)
                self.assertEqual([f["px"] for f in done.fills], [85000, best, far])

    def test_zero_slippage_late_fill_uses_only_unspent_depth_at_original_best(self):
        for short, side, add, stop, next_px in [
            (False, "SELL", "84500", 84000, 83999),
            (True, "BUY", "85500", 86000, 86001),
        ]:
            state = opened(short=short, exit_slippage_bps="0", cancel_latency_ms=300)
            levels = [[str(stop), "0.022"], [str(next_px), "1"]]
            book = dict(
                book_id="late",
                bids=[["84999", "1"]] if short else levels,
                asks=levels if short else [["85001", "1"]],
            )
            state, _ = send(state, "Book", book)
            state, _ = request(
                state, "ADD", qty="0.005", execution="ALO", limit_px=add, rest_ttl_ms=1000
            )
            flat, _ = send(state, "Mark", dict(mark=str(stop)))
            self.assertEqual(flat.account.qty, 0)
            self.assertEqual(flat.live()[0].status, "CANCEL_PENDING")
            late, _ = trade(_unpack(_pack(flat)), side, add, "0.005")
            self.assertEqual(abs(late.account.qty), D(".003"))
            self.assertEqual((late.fills[-1]["qty"], late.fills[-1]["px"]), (D(".002"), stop))
            self.assertEqual(late.plan.exit_reason, "STOP")
            done = quote(late, next_px)
            self.assertEqual(done.account.qty, 0)
            self.assertEqual(len(done.rounds), 1)
