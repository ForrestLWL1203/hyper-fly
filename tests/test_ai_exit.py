"""The strategy can take profit or trim exposure. Only the simulator owns stops."""

import unittest
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

from fly.model import Event
from fly.replay import replay
from fly.store import Store
from tests.support import events, rows
from tests.test_controls import send
from tests.test_ioc import drive


def open_position(*, short=False):
    inputs = rows()[:4]
    if short:
        inputs[2]["payload"].update(bids=[["85000", "1"]], asks=[["85001", "1"]])
        inputs[3]["payload"]["direction"] = "SHORT"
    return drive([Event.parse(row) for row in inputs])[0]


def quote(state, px, *, extra=None):
    levels = [[str(px), "1"]] if extra is None else extra
    if state.account.qty > 0:
        bids, asks = levels, [[str(px + 1), "1"]]
    else:
        bids, asks = [[str(px - 1), "1"]], levels
    return send(state, "Book", dict(book_id=f"b-{state.seq}", bids=bids, asks=asks))[0]


def request(state, action, **fields):
    return send(
        state,
        "Command",
        dict(
            action=action,
            command_id=f"order-{state.seq}",
            decision_id=f"decision-{state.seq}",
            snapshot_id=f"snapshot-{state.seq}",
            account_version=state.version,
            config_version=state.config_version,
            valid_until_ms=state.now + 5000,
            **fields,
        ),
    )


class ExitTests(unittest.TestCase):
    def test_distance_is_positive_program_configuration(self):
        init = rows()[0]
        self.assertEqual(init["payload"]["stop_distance_usd"], "1000")
        for value in ("0", "-10", "", "NaN", None, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Event.parse(dict(init, payload=dict(init["payload"], stop_distance_usd=value)))

    def test_strategy_cannot_supply_or_change_stop_or_force_exit(self):
        opening = rows()[3]
        for key, value in [
            ("stop_px", "84000"),
            ("invalid_if", {"mark_lte": "84000"}),
            ("stop_distance_usd", "10"),
        ]:
            plan = dict(opening["payload"]["plan"], **{key: value})
            with self.subTest(field=key), self.assertRaises(ValueError):
                Event.parse(dict(opening, payload=dict(opening["payload"], plan=plan)))
        state = open_position()
        for action, fields in [("TIGHTEN_STOP", {"stop_px": "84900"}), ("EXIT_NOW", {})]:
            with self.subTest(action=action), self.assertRaises(ValueError):
                request(state, action, **fields)

    def test_first_fill_not_limit_or_average_anchors_both_directions(self):
        for direction, first, second, avg, stop in [
            ("LONG", "84900", "84950", "84935", "83900"),
            ("SHORT", "85100", "85050", "85065", "86100"),
        ]:
            with self.subTest(direction=direction):
                inputs = rows()[:4]
                book = inputs[2]["payload"]
                levels = [[first, "0.006"], [second, "0.014"]]
                if direction == "LONG":
                    book.update(bids=[["84899", "1"]], asks=levels)
                else:
                    book.update(bids=levels, asks=[["85101", "1"]])
                inputs[3]["payload"].update(direction=direction, limit_px="85000")
                state, _ = drive([Event.parse(row) for row in inputs])
                self.assertEqual(len(state.fills), 2)
                self.assertEqual(state.account.entry_px, D(avg))
                self.assertEqual(state.plan.stop, D(stop))

    def test_add_partial_profit_reconfiguration_and_restart_keep_original_stop(self):
        inputs = events()
        with TemporaryDirectory() as folder:
            path = Path(folder) / "fixed-stop.sqlite"
            with Store(path) as db:
                state = replay(db, inputs[:7])
                self.assertEqual((state.account.qty, state.account.entry_px), (D(".025"), D("84900")))
                self.assertEqual(state.plan.stop, D("84000"))
                state = replay(db, inputs[7:11])
                self.assertEqual(state.account.qty, D(".015"))
                self.assertEqual(state.plan.stop, D("84000"))
                for i, distance in enumerate(("400", "2000")):
                    db.apply_once(
                        Event.parse(
                            dict(
                                event_id=f"distance-{i}",
                                seq=state.seq + 1,
                                recv_ms=state.now + 1,
                                kind="ConfigChanged",
                                payload={"stop_distance_usd": distance},
                            )
                        )
                    )
                    state = db.state
                    self.assertEqual(state.plan.stop, D("84000"))
            with Store(path) as db:
                self.assertEqual(db.state.plan.stop, D("84000"))
                self.assertTrue(db.verify())
                state, _ = send(db.state, "Mark", {"mark": "84001"})
                self.assertEqual(state.account.qty, D(".015"))
                state, _ = send(quote(state, 83900), "Mark", {"mark": "84000"})
                self.assertEqual(state.account.qty, 0)
                self.assertEqual(state.rounds[-1]["reason"], "STOP")

    def test_loss_may_be_trimmed_but_not_flattened_by_either_action(self):
        for short in (False, True):
            with self.subTest(short=short):
                px = 85500 if short else 84500
                state = quote(open_position(short=short), px)
                partial, _ = request(state, "REDUCE", qty="0.010", limit_px=str(px), execution="IOC")
                self.assertEqual(abs(partial.account.qty), D(".010"))
                self.assertEqual(partial.account.realized, D("-5"))
                for action in ("REDUCE", "CLOSE"):
                    with self.subTest(action=action):
                        after, log = request(
                            partial, action, qty="0.010", limit_px=str(px), execution="IOC"
                        )
                        self.assertIn("LOSS_EXIT_BLOCKED", [r.get("reason") for r in log])
                        self.assertEqual(after.account, partial.account)
                        self.assertEqual(after.fills, partial.fills)
                        self.assertEqual(after.plan.stop, state.plan.stop)
                        self.assertFalse(after.plan.exit_reason)
                manual, _ = send(partial, "Control", {"action": "FLATTEN_STOP"})
                self.assertEqual(manual.account.qty, 0)
                self.assertEqual(manual.mode, "STOPPED")

    def test_remaining_entry_fee_is_prorated_and_prior_pnl_does_not_subsidize_exit(self):
        for short in (False, True):
            for profitable_trim in (False, True):
                with self.subTest(short=short, profitable_trim=profitable_trim):
                    sign = -1 if short else 1
                    px = 85000 + sign * (500 if profitable_trim else -500)
                    partial, _ = request(
                        quote(open_position(short=short), px),
                        "REDUCE",
                        qty="0.010",
                        limit_px=str(px),
                        execution="IOC",
                    )
                    # Half of the original 0.765 entry fee remains. A 76-dollar move
                    # does not cover both fees, whereas a 77-dollar move does.
                    low = 85000 + sign * 76
                    blocked, log = request(
                        quote(partial, low), "CLOSE", qty="0.010", limit_px=str(low), execution="IOC"
                    )
                    self.assertIn("LOSS_EXIT_BLOCKED", [r.get("reason") for r in log])
                    self.assertEqual(blocked.account, partial.account)
                    high = 85000 + sign * 77
                    flat, _ = request(
                        quote(blocked, high), "CLOSE", qty="0.010", limit_px=str(high), execution="IOC"
                    )
                    self.assertEqual(flat.account.qty, 0)
                    self.assertEqual(flat.fills[-1]["realized"], D(".77"))

    def test_depth_weighted_exit_uses_actual_proceeds_and_both_fees(self):
        # Identical best quote. The second level changes the whole-order net result.
        for second, allowed in [("84900", False), ("84960", True)]:
            with self.subTest(second=second):
                state = quote(open_position(), 85200, extra=[["85200", "0.010"], [second, "0.010"]])
                result, log = request(state, "CLOSE", qty="0.020", limit_px="84900", execution="IOC")
                if allowed:
                    self.assertEqual(result.account.qty, 0)
                    self.assertEqual(result.account.cash, D("5000.06928"))
                else:
                    self.assertIn("LOSS_EXIT_BLOCKED", [r.get("reason") for r in log])
                    self.assertEqual(result.account, state.account)
                    self.assertEqual(result.book.bids, state.book.bids)

    def test_full_maker_exit_is_also_checked_net_of_fees(self):
        for price, allowed in [("85050", False), ("85052", True)]:
            with self.subTest(price=price):
                state, _ = send(
                    open_position(),
                    "Book",
                    dict(
                        book_id="maker-book",
                        bids=[["84999", "1"]],
                        asks=[["85000", "1"], ["86000", "1"]],
                    ),
                )
                posted, log = request(
                    state, "REDUCE", qty="0.020", limit_px=price, execution="ALO", rest_ttl_ms=1000
                )
                after, records = send(
                    posted,
                    "Trade",
                    dict(
                        coin="BTC",
                        tid="buyer",
                        block_time=posted.now + 1,
                        aggressor="BUY",
                        px=price,
                        qty="0.020",
                    ),
                )
                if allowed:
                    self.assertEqual(after.account.qty, 0)
                    self.assertEqual(after.fills[-1]["role"], "maker")
                    self.assertEqual(after.account.cash, D("5000.019844"))
                else:
                    self.assertIn("LOSS_EXIT_BLOCKED", [r.get("reason") for r in log + records])
                    self.assertEqual(after.account, state.account)
                    self.assertEqual(after.plan.stop, D("84000"))
