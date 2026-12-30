"""Replay compatibility and explicit, limit-bound full exits in paper execution v2."""

import unittest
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

from fly.decision.ledger import project
from fly.model import Event
from fly.replay import replay
from fly.store import Store, _digest, _pack
from tests.support import events, rows
from tests.test_ai_exit import quote, request
from tests.test_controls import send
from tests.test_ioc import drive


def opened(*, version=2, short=False, **options):
    data = rows()[:4]
    data[0]["payload"].update(execution_version=version, **options)
    if short:
        data[2]["payload"].update(bids=[["85000", "1"]], asks=[["85001", "1"]])
        data[3]["payload"]["direction"] = "SHORT"
    return drive([Event.parse(row) for row in data])[0]


def close(state, price="84000"):
    return request(state, "CLOSE", execution="IOC", qty=str(abs(state.account.qty)), limit_px=price)


def trade(state, side, px, qty):
    return send(
        state,
        "Trade",
        dict(
            coin="BTC",
            tid=f"trade{state.seq}",
            block_time=state.now + 1,
            aggressor=side,
            px=px,
            qty=qty,
        ),
    )


def reserved():
    """Full ALO reservation, pending expiry instruction and nonzero cancellation latency."""
    state = opened(cancel_latency_ms=300)
    state, _ = send(
        state,
        "Book",
        dict(book_id="rest", bids=[["84499", "1"]], asks=[["84500", "1"], ["86000", "1"]]),
    )
    return request(
        state,
        "REDUCE",
        execution="ALO",
        qty="0.020",
        limit_px="85500",
        rest_ttl_ms=1000,
        on_expiry=dict(action="IOC_REMAINDER", limit_px="84499", until_ms=state.now + 2000),
    )[0]


class ExitPolicyTests(unittest.TestCase):
    def test_legacy_checkpoint_keeps_original_bytes_and_policy(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "old.sqlite"
            with Store(path) as db:
                legacy = events()[:4]
                legacy[0].payload["allow_multiple_resting_orders"] = False
                state = replay(db, legacy)
                self.assertNotIn("execution_version", _pack(state))
                # Fixed before adding the new State field.
                self.assertEqual(
                    _digest(_pack(state)),
                    "b45c5b7581acfa4d56d698475773a501ccc136fbc5b2448b6e9c25967862b808",
                )
            with Store(path, readonly=True) as db:
                self.assertEqual(db.state.execution_version, 1)
                self.assertTrue(db.verify())
                after, log = close(quote(db.state, 84500))
                self.assertIn("LOSS_EXIT_BLOCKED", [r.get("reason") for r in log])
                self.assertEqual(after.account, state.account)

    def test_version_is_init_only_and_strict(self):
        for value in (0, 3, None, "2", True, 2.0):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ValueError, "INVALID_EXECUTION_VERSION"),
            ):
                opened(version=value)
        for version in (1, 2):
            state = opened(version=version)
            with self.assertRaisesRegex(ValueError, "UNKNOWN_FIELD:execution_version"):
                send(state, "ConfigChanged", dict(execution_version=3 - version))
            with self.assertRaisesRegex(ValueError, "UNKNOWN_FIELD:execution_version"):
                request(state, "WAIT", execution_version=3 - version)
            updated, _ = send(state, "ConfigChanged", dict(stop_distance_usd="500"))
            self.assertEqual(updated.execution_version, version)
            self.assertEqual(updated.plan.stop, 84000)

    def test_ioc_loss_and_fees_are_realized_on_either_side_without_stopping(self):
        for action in ("REDUCE", "CLOSE"):
            for short in (False, True):
                for move in (-500, 0, 1, 500):
                    with self.subTest(action=action, short=short, move=move):
                        price = 85000 - move if short else 85000 + move
                        state = quote(opened(short=short), price)
                        self.assertNotIn("全平受阻", str(project(state, [])))
                        after, log = request(
                            state, action, execution="IOC", qty="0.02", limit_px=str(price)
                        )
                        fees = D("0.02") * (85000 + price) * D("0.00045")
                        self.assertEqual(after.account.qty, 0)
                        self.assertEqual(after.account.fees, fees)
                        self.assertEqual(after.rounds[0]["net"], D("0.02") * move - fees)
                        self.assertEqual(after.mode, "RUNNING")
                        self.assertIn("OPEN", project(after, log)["actions"])

    def test_alo_loss_resting_and_aggregated_sweep(self):
        state = opened()
        state, _ = send(
            state,
            "Book",
            dict(book_id="low", bids=[["84499", "1"]], asks=[["84500", "1"], ["85500", "1"]]),
        )
        legs = [
            dict(intent_id=f"a{i}", qty="0.010", execution="ALO", limit_px=str(px), rest_ttl_ms=1000)
            for i, px in enumerate((84600, 84700))
        ]
        state, _ = request(state, "REDUCE", batch_id="loss", plan_id=state.plan.plan_id, legs=legs)
        self.assertEqual([o.status for o in state.live()], ["RESTING", "RESTING"])
        state, _ = send(state, "Mark", {"mark": "84500"})
        self.assertEqual(len(state.live()), 2)
        flat, records = trade(state, "BUY", "84800", "0.020")
        self.assertEqual(flat.account.qty, 0)
        self.assertEqual(flat.account.realized, D("-7"))
        self.assertEqual([r["role"] for r in records if r["kind"] == "FILL"], ["maker", "maker"])

    def test_only_explicit_valid_full_ioc_preempts_existing_reservations(self):
        state = reserved()
        self.assertEqual(len(state.live()), 1)
        self.assertIn("CLOSE", project(state, [])["actions"])
        self.assertNotIn("REDUCE", project(state, [])["actions"])
        leg = dict(qty="0.020", execution="IOC", limit_px="84499")
        for action, fields in (
            ("REDUCE", leg),
            ("CLOSE", dict(leg, execution="ALO", rest_ttl_ms=100)),
            ("CLOSE", dict(leg, qty="0.021")),
            ("CLOSE", dict(leg, qty="0.020001")),
            ("CLOSE", dict(leg, qty="0.019")),
            ("CLOSE", dict(leg, plan_id="wrong")),
            ("CLOSE", dict(legs=[dict(leg, intent_id="part")], plan_id="open", batch_id="one")),
        ):
            with self.subTest(action=action, fields=fields):
                rejected, log = request(state, action, **fields)
                self.assertEqual(log[0]["kind"], "REJECTED")
                self.assertEqual(rejected.orders, state.orders)
                self.assertEqual(rejected.account, state.account)
        flat, _ = close(state)
        self.assertEqual(flat.account.qty, 0)
        self.assertEqual(flat.mode, "RUNNING")
        (old,) = flat.live()
        self.assertIsNone(old.fallback_px)
        self.assertEqual(old.status, "CANCEL_PENDING")
        self.assertFalse(flat.rounds)
        late, _ = trade(flat, "BUY", "85500", "0.02")
        self.assertEqual(late.fills, flat.fills)
        done, _ = send(late, "Clock", {}, delta=2200)
        self.assertFalse(done.live())
        self.assertEqual(len(done.rounds), 1)
        self.assertEqual(len(done.orders), 3)

    def test_expired_or_stale_decision_cannot_cancel_a_target_or_act_after_stop(self):
        state = reserved()
        state, _ = send(state, "ConfigChanged", dict(order_latency_ms=50))
        command = dict(
            command_id="stale",
            decision_id="d",
            snapshot_id="s",
            valid_until_ms=state.now + 51,
            account_version=state.version,
            config_version=state.config_version,
            action="CLOSE",
            execution="IOC",
            qty="0.02",
            limit_px="84000",
        )
        expired, records = send(state, "Command", command)
        self.assertEqual(records[0]["reason"], "EXPIRED")
        self.assertEqual(expired.orders, state.orders)
        before = dict(command, valid_until_ms=state.now + 5000)
        stopped, _ = send(state, "Mark", dict(mark="84000"))
        for action, size in (("ADD", "0.01"), ("CLOSE", "0.02")):
            frozen, log = send(stopped, "Command", dict(before, qty=size, action=action))
            self.assertEqual(log[0]["reason"], "STALE_DECISION")
            self.assertEqual(frozen.plan.exit_reason, "STOP")
            self.assertEqual(frozen.orders, stopped.orders)

    def test_automatic_target_is_revoked_without_changing_the_stop_or_overfilling(self):
        inputs = rows()[:4]
        inputs[0]["payload"].update(execution_version=2, cancel_latency_ms=300)
        inputs[2]["payload"]["asks"].append(["86000", "1"])
        inputs[3]["payload"]["plan"]["take_profit"] = dict(limit_px="85500", rest_ttl_ms=1000)
        state, _ = drive([Event.parse(row) for row in inputs])
        (target,) = state.live()
        self.assertEqual(target.origin, "TP")
        state, _ = close(quote(state, 84500, extra=[["84500", "0.01"]]))
        self.assertIsNone(state.plan.tp)
        self.assertEqual(state.plan.stop, 84000)
        self.assertEqual(state.orders[target.order_id].status, "CANCEL_PENDING")
        flat, _ = trade(state, "BUY", "85500", "0.02")
        self.assertEqual(flat.account.qty, 0)
        self.assertEqual(flat.orders[target.order_id].filled, D("0.01"))
        done, _ = send(flat, "Clock", {}, 300)
        self.assertFalse(done.live())
        self.assertEqual(len(done.rounds), 1)

    def test_closing_order_remembers_reservations_and_size_after_restart(self):
        inputs = rows("ladder_stop")[:6]
        inputs[0]["payload"]["execution_version"] = 2
        with TemporaryDirectory() as folder:
            path = Path(folder) / "pending.sqlite"
            with Store(path) as db:
                state = replay(db, [Event.parse(row) for row in inputs])
                t = state.now
                db.apply_once(Event("cfg", 7, t + 1, "ConfigChanged", dict(order_latency_ms=50)))
                state = db.state
                cmd = dict(
                    command_id="exit",
                    decision_id="close",
                    snapshot_id="s",
                    valid_until_ms=t + 1000,
                    account_version=state.version,
                    config_version=state.config_version,
                    action="CLOSE",
                    execution="IOC",
                    qty="0.02",
                    limit_px="84400",
                )
                db.apply_once(Event("c", 8, t + 2, "Command", cmd))
                pending = db.state
                self.assertEqual(project(pending, [])["actions"], ["WAIT", "CANCEL"])
                self.assertEqual(sum(x.status == "CANCEL_PENDING" for x in pending.live()), 3)
                _, log = close(pending)
                self.assertEqual(log[0]["reason"], "EXIT_PENDING")
            with Store(path) as db:
                self.assertEqual(db.state, pending)
                self.assertEqual(db.state.execution_version, 2)
                db.apply_once(
                    Event(
                        "late",
                        9,
                        t + 3,
                        "Trade",
                        dict(
                            coin="BTC",
                            block_time=t + 3,
                            tid="t",
                            aggressor="BUY",
                            px="85500",
                            qty="0.004",
                        ),
                    )
                )
                db.apply_once(
                    Event(
                        "book",
                        10,
                        t + 4,
                        "Book",
                        dict(
                            book_id="new",
                            bids=[["84400", "1"]],
                            asks=[["84401", "1"]],
                        ),
                    )
                )
                log = db.apply_once(Event("arrival", 11, t + 52, "Clock", {}))
                self.assertIn("CLOSE_RESIZED", [r["kind"] for r in log])
                self.assertEqual(db.state.orders["exit"].filled, D("0.016"))
                self.assertEqual(db.state.account.qty, 0)
                db.apply_once(Event("done", 12, t + 302, "Clock", {}))
                self.assertEqual(len(db.state.rounds), 1)
                self.assertTrue(db.verify())

    def test_no_fill_or_partial_ioc_never_turns_into_unlimited_exit(self):
        for limit, left in (("85000", "0.020"), ("84500", "0.010")):
            state = quote(reserved(), 84500, extra=[["84500", "0.01"], ["84499", "1"]])
            amended, _ = close(state, limit)
            held, _ = send(amended, "Clock", {}, delta=350)
            self.assertEqual(held.account.qty, D(left))
            self.assertEqual(held.plan.stop, 84000)
            self.assertFalse(held.plan.exit_reason)
            self.assertFalse(held.live())
            self.assertFalse(held.rounds)
            stopped, _ = send(held, "Mark", dict(mark="83999"))
            self.assertEqual(stopped.rounds[0]["reason"], "STOP")
            self.assertEqual(stopped.account.qty, 0)
            guard_fills = stopped.fills[len(held.fills) :]
            self.assertEqual(sum(f["qty"] for f in guard_fills), D(left))

    def test_late_increase_before_or_after_arrival_never_reopens_a_new_round(self):
        state = opened(cancel_latency_ms=300)
        state, _ = send(
            state,
            "Book",
            dict(book_id="wide", bids=[["84499", "1"]], asks=[["85001", "1"]]),
        )
        state, _ = request(
            state, "ADD", qty="0.005", limit_px="84500", execution="ALO", rest_ttl_ms=1000
        )
        state, _ = send(state, "ConfigChanged", {"order_latency_ms": 50})
        pending, _ = close(state, "84499")
        for before in (False, True):
            with self.subTest(before=before):
                s = pending if before else send(pending, "Clock", {}, 50)[0]
                s, _ = trade(s, "SELL", "84500", "0.005")
                s, _ = send(s, "Clock", {}, 350)
                self.assertEqual(s.account.qty, 0)
                self.assertEqual(len(s.rounds), 1)
                self.assertEqual({r["plan_id"] for r in s.fills}, {"open"})
                self.assertEqual(sum(r["qty"] for r in s.fills if r["side"] < 0), D("0.025"))
                self.assertEqual(s.mode, "RUNNING")

    def test_stop_or_manual_shutdown_preempts_pending_close_even_through_gap(self):
        state, _ = send(reserved(), "ConfigChanged", dict(order_latency_ms=50))
        pending, _ = close(state, "84499")
        lost, _ = send(pending, "Gap", dict(stream="Book", active=True))
        for kind, payload, reason, mode in (
            ("Mark", dict(mark="84000"), "STOP", "RUNNING"),
            ("Control", dict(action="FLATTEN_STOP"), "MANUAL", "STOPPED"),
        ):
            with self.subTest(kind=kind):
                s, _ = send(lost, kind, payload)
                self.assertEqual(s.plan.exit_reason, reason)
                self.assertEqual(s.account.qty, D("0.02"))
                self.assertEqual(project(s, [])["actions"], ["WAIT"])
                s = quote(s, 83900)
                s, _ = send(s, "Clock", {}, delta=350)
                self.assertEqual(s.account.qty, 0)
                self.assertEqual(s.rounds[0]["reason"], reason)
                self.assertEqual(s.mode, mode)
                self.assertEqual(len(s.fills), 2)
                self.assertEqual(s.orders[s.fills[-1]["order_id"]].origin, "GUARD")
