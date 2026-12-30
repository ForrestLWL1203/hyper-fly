"""Replayable mixed traces. Save the first failing prefix for the CLI."""

import json
import unittest
from collections import Counter
from decimal import Decimal as D
from decimal import localcontext
from pathlib import Path
from random import Random

from fly.engine import step
from fly.model import Event
from fly.precision import CONTEXT
from tests.support import rows


def decision(rng, s, key, now, mid):
    qty = rng.choice(["0.002", "0.005", "0.010", "0.025"])
    cmd = dict(
        command_id=key,
        decision_id=key,
        snapshot_id=key,
        account_version=s.version,
        config_version=s.config_version,
        valid_until_ms=now + 500,
    )
    if s.live() and rng.random() < 0.25:
        return dict(cmd, action="CANCEL", order_id=rng.choice(s.live()).order_id)
    if not s.plan:
        side = rng.choice([-1, 1])
        plan = dict(allow_adverse_add=bool(rng.randrange(2)), max_added_qty="0.030")
        if rng.random() < 0.2:
            plan["take_profit"] = dict(limit_px=str(mid + side * 120), rest_ttl_ms=420)
        cmd.update(action="OPEN", direction="LONG" if side > 0 else "SHORT", plan=plan)
    elif not s.account.qty:
        return dict(cmd, action="WAIT")
    else:
        side = s.plan.side
        action = rng.choice(["ADD", "REDUCE", "ADD", "CLOSE", "REDUCE"])
        cmd["action"] = action
        if action in ("REDUCE", "CLOSE"):
            side = -side
            if action == "CLOSE":
                qty = str(abs(s.account.qty))
    if rng.randrange(2):
        return dict(cmd, qty=qty, execution="IOC", limit_px=str(mid + side * 25))
    cmd.update(
        qty=qty, execution="ALO", limit_px=str(mid - side), rest_ttl_ms=rng.choice([50, 170, 420])
    )
    if rng.randrange(3) == 0:
        cmd["on_expiry"] = dict(
            action="IOC_REMAINDER", limit_px=str(mid + side * 40), until_ms=now + 600
        )
    return cmd


def generate(rng, s, key, now, mid, index):
    roll = rng.randrange(100)
    if index == 0 or roll < 18:
        return "Mark", dict(mark=str(mid))
    if index == 1 or roll < 38:
        a, b = rng.choices(["0.001", "0.006", "0.010", "0.050"], k=2)
        return "Book", dict(
            book_id=key,
            bids=[[str(mid - 1), a], [str(mid - 10), "0.020"]],
            asks=[[str(mid + 1), b], [str(mid + 10), "0.020"]],
        )
    if index == 2 or roll < 64:
        return "Command", decision(rng, s, key, now, mid)
    if roll < 81:
        candidates = [o for o in s.live() if o.execution == "ALO"]
        chosen = rng.choice(candidates) if candidates else None
        side = -chosen.side if chosen else rng.choice([-1, 1])
        px = chosen.limit_px + side * rng.choice([0, 0, 1]) if chosen else mid + side
        return "Trade", dict(
            coin="BTC",
            block_time=now,
            tid=key,
            aggressor="BUY" if side > 0 else "SELL",
            px=str(px),
            qty=rng.choice(["0.001", "0.006", "0.018", "0.036"]),
        )
    if roll < 86:
        return "FundingSettled", dict(
            settlement_ms=now, oracle_px=str(mid), rate=rng.choice(["0.0001", "-0.0002"])
        )
    if roll < 90:
        return "ConfigChanged", dict(exit_slippage_bps=str(rng.choice((20, 30))))
    if roll < 94:
        return "Gap", dict(stream=rng.choice(["Book", "Mark", "Trade"]), active="Trade" not in s.gaps)
    if roll < 97 or s.mode == "PAUSED":
        return "Control", dict(action="RESUME" if s.mode == "PAUSED" else "PAUSE")
    return "Clock", {}


class MixedTraces(unittest.TestCase):
    def run_trace(self, seed, prefix, coverage):
        rng = Random(seed)
        init = rows()[0]
        init["payload"].update(
            order_latency_ms=rng.choice([0, 12, 35]),
            cancel_latency_ms=rng.choice([0, 25, 85]),
            stale_ms=420,
            stop_distance_usd=str(rng.choice([70, 280, 800])),
        )
        prefix.append(init)
        state, _ = step(None, Event.parse(init))
        qty = cashflow = fees = funding = D(0)
        depth, volume, fills_by_order = Counter(), Counter(), Counter()
        ids = set()
        mid = 85000
        for i in range(200):
            key = f"s{seed}.{i}"
            now = state.now + rng.randint(10, 50)
            if i > 2 and rng.random() < 0.22:
                mid += rng.choice([-130, -15, 15, 130])
            kind, p = generate(rng, state, key, now, mid, i)
            row = dict(event_id=key, seq=i + 2, recv_ms=now, kind=kind, payload=p)
            prefix.append(row)
            if kind == "Trade":
                volume[f"trade/BTC/{now}/{key}"] = D(p["qty"])
            if kind == "Book":
                for side, levels in [(1, p["asks"]), (-1, p["bids"])]:
                    for px, size in levels:
                        depth[key, side, D(px)] = D(size)
            old = len(state.fills)
            state, log = step(state, Event.parse(row))
            coverage.update([kind])
            for f in state.fills[old:]:
                o = state.orders[f["order_id"]]
                self.assertNotIn(f["fill_id"], ids)
                ids.add(f["fill_id"])
                size, px, side = f["qty"], f["px"], f["side"]
                self.assertGreater(size, 0)
                self.assertLessEqual((px - o.limit_px) * side, 0)
                if o.reduce_only:
                    self.assertLess(qty * side, 0)
                    self.assertLessEqual(size, abs(qty))
                else:
                    self.assertGreaterEqual(qty * side, 0)
                qty += size * side
                cashflow -= size * side * px
                fills_by_order[o.order_id] += size
                coverage.update([f["role"], o.usage])
                if f["role"] == "maker":
                    self.assertEqual(o.execution, "ALO")
                    self.assertEqual(o.limit_px, px)
                    volume[f["source"]] -= size
                    self.assertGreaterEqual(volume[f["source"]], 0)
                    rate = D("0.00015")
                else:
                    self.assertEqual(o.execution, "IOC")
                    level = f["source"], side, px
                    depth[level] -= size
                    self.assertGreaterEqual(depth[level], 0)
                    rate = D("0.00045")
                self.assertEqual(f["fee"], rate * size * px)
                fees += f["fee"]
            if kind == "FundingSettled":
                # New inputs at this time precede pending arrival timers.
                settled_qty = qty - sum(
                    (f["side"] * f["qty"] for f in state.fills[old:] if f["time_ms"] == now), D(0)
                )
                self.assertEqual(state.funding[-1]["qty"], settled_qty)
                funding -= D(p["rate"]) * D(p["oracle_px"]) * settled_qty
            a = state.account
            self.assertEqual(a.qty, qty)
            self.assertEqual(a.funding, funding)
            self.assertEqual(a.fees, fees)
            self.assertEqual(a.cash, D(5000) + cashflow + a.cost.copy_sign(qty) - fees + funding)
            self.assertEqual(
                a.equity(state.mark), D(5000) + cashflow + qty * state.mark - fees + funding
            )
            if qty:
                self.assertGreater(state.plan.stop, 0)
                self.assertEqual(
                    state.plan.stop,
                    state.plan.first_fill_px - state.plan.side * state.plan.stop_distance_usd,
                )
                self.assertGreater(qty * state.plan.side, 0)
            for o in state.orders.values():
                self.assertEqual(fills_by_order[o.order_id], o.filled)
                self.assertGreaterEqual(o.remaining, 0)
                if o.origin == "EXPIRY":
                    self.assertLessEqual(o.qty, state.orders[o.parent].canceled)
            for slots in state.queues.values():
                self.assertEqual(
                    [x["accepted_seq"] for x in slots], sorted(x["accepted_seq"] for x in slots)
                )
                for slot in slots:
                    self.assertGreaterEqual(slot["ahead_qty"], 0)
                    self.assertTrue(state.orders[slot["order_id"]].active)

    def test_100_seeds_200_events(self):
        coverage = Counter()
        with localcontext(CONTEXT):
            for seed in range(100):
                prefix = []
                try:
                    self.run_trace(seed, prefix, coverage)
                except Exception as exc:
                    path = Path("run/failures") / f"seed-{seed}-seq-{len(prefix)}.jsonl"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("".join(json.dumps(row) + "\n" for row in prefix))
                    exc.add_note(f"First divergence seed={seed}, seq={len(prefix)}, prefix={path}")
                    raise
        for name in ("maker", "taker", "STOP", "ADVERSE_ADD", "TREND_ADD", "REDUCE", "Gap"):
            self.assertGreater(coverage[name], 0, name)
