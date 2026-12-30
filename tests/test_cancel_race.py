"""Combinations of entry, attached take-profit, expiry, and independent protection."""

import unittest
from decimal import Decimal as D

from fly.engine import step
from fly.model import Event
from fly.store import _pack, _unpack
from tests.support import rows

BASE = 1735689600000


def play(inputs):
    state = None
    for row in inputs:
        state, _ = step(state, Event.parse(row))
    return state


def send(state, offset, kind, **payload):
    event = Event.parse(
        dict(
            event_id=f"extra-{offset}",
            recv_ms=BASE + offset,
            seq=state.seq + 1,
            kind=kind,
            payload=payload,
        )
    )
    return step(state, event)[0]


def book(state, offset, bid=84499, ask=84501):
    return send(
        state,
        offset,
        "Book",
        book_id=f"b-{offset}",
        bids=[[str(bid), "1"]],
        asks=[[str(ask), "1"], ["88000", "1"]],
    )


def trade(state, offset, qty, *, buying=False):
    return send(
        state,
        offset,
        "Trade",
        coin="BTC",
        tid=f"t-{offset}",
        block_time=BASE + offset,
        aggressor="BUY" if buying else "SELL",
        px="85500" if buying else "84500",
        qty=qty,
    )


def open_with_target(*, queue=False, ttl=60000):
    inputs = rows("alo_cancel_stop")[:4]
    if not queue:
        # Rest inside the spread. The first print does not consume the public best bid.
        inputs[2]["payload"]["bids"] = [["84499", "1"]]
    inputs[2]["payload"]["asks"].append(["88000", "1"])
    inputs[3]["payload"]["plan"]["take_profit"] = {"limit_px": "85500", "rest_ttl_ms": ttl}
    return play(inputs)


def targets(state):
    return [o for o in state.live() if o.origin == "TP"]


class CancelRaceTests(unittest.TestCase):
    def test_partial_entry_resize_restart_partial_target_then_stop(self):
        initial = open_with_target()
        self.assertFalse(targets(initial))
        first = trade(initial, 100, "0.006")
        (original,) = targets(first)
        self.assertEqual((original.status, original.remaining), ("RESTING", D(".006")))
        self.assertEqual(first.plan.stop, 84000)
        self.assertEqual(first.orders["open"].remaining, D(".014"))

        pending = trade(first, 200, "0.014")
        (old,) = targets(pending)
        self.assertEqual((old.status, old.remaining), ("CANCEL_PENDING", D(".006")))
        # Simulate restarting exactly between the cancel request and its confirmation.
        renewed = send(_unpack(_pack(pending)), 500, "Clock")
        self.assertEqual(renewed, send(pending, 500, "Clock"))
        (replacement,) = targets(renewed)
        self.assertNotEqual(replacement.order_id, original.order_id)
        self.assertEqual(replacement.remaining, D(".020"))
        self.assertEqual(replacement.accepted_ms + replacement.ttl, BASE + 60100)
        partial = trade(renewed, 600, "0.005", buying=True)
        (target,) = targets(partial)
        self.assertEqual((target.order_id, target.remaining), (replacement.order_id, D(".015")))
        self.assertEqual(partial.account.qty, D(".015"))
        restored = _unpack(_pack(partial))
        stopped = send(book(restored, 700, 83900, 83901), 701, "Mark", mark="84000")
        self.assertEqual(stopped.fills[-1]["qty"], D(".015"))
        self.assertEqual(stopped.account.qty, 0)
        self.assertEqual(stopped.account.cash, D("4995.11605"))
        # An aggressive buy during cancellation can no longer open a short.
        late = trade(stopped, 800, "0.010", buying=True)
        done = send(late, 1001, "Clock")
        self.assertEqual(done.fills, stopped.fills)
        self.assertFalse(done.live())
        self.assertIsNone(done.plan)
        self.assertEqual(len(done.rounds), 1)

    def test_old_target_fills_while_resize_cancellation_is_pending(self):
        first = trade(open_with_target(), 100, "0.006")
        pending = trade(first, 200, "0.014")
        late = trade(pending, 300, "0.005", buying=True)
        confirmed = send(book(late, 400), 500, "Clock")
        (target,) = targets(confirmed)
        self.assertEqual((target.qty, confirmed.account.qty), (D(".015"), D(".015")))
        self.assertEqual(confirmed.plan.stop, 84000)

    def test_wait_for_fresh_book_without_extending_original_target_expiry(self):
        first = trade(open_with_target(queue=True, ttl=1000), 100, "0.016")
        self.assertFalse(first.fresh("Book"))
        self.assertEqual(first.account.qty, D(".006"))
        self.assertEqual(first.plan.stop, 84000)
        ready = book(_unpack(_pack(first)), 250)
        (target,) = targets(ready)
        self.assertEqual(target.qty, D(".006"))
        self.assertEqual(target.accepted_ms + target.ttl, BASE + 1100)
        self.assertEqual(len(targets(book(ready, 260))), 1)
        too_late = book(first, 1101)
        self.assertFalse(targets(too_late))
        self.assertEqual(too_late.plan.stop, 84000)

    def test_rejected_target_leaves_stop_and_does_not_convert_to_taker(self):
        first = trade(open_with_target(queue=True), 100, "0.016")
        crossed = book(first, 110, 85600, 85601)
        (rejected,) = [o for o in crossed.orders.values() if o.origin == "TP"]
        self.assertEqual((rejected.status, rejected.reason), ("CANCELED", "POST_ONLY_WOULD_TAKE"))
        fresh = book(crossed, 200, 83900, 83901)
        self.assertFalse(targets(fresh))
        self.assertEqual(fresh.account.qty, D(".006"))
        stopped = send(fresh, 220, "Mark", mark="84000")
        self.assertEqual(stopped.account.qty, 0)
        self.assertEqual([f["role"] for f in stopped.fills], ["maker", "taker"])

    def test_full_target_before_stop_no_second_exit(self):
        entered = trade(open_with_target(), 100, "0.020")
        flat = trade(entered, 200, "0.020", buying=True)
        self.assertFalse(flat.live())
        self.assertIsNone(flat.plan)
        after_stop = send(book(flat, 300, 83900, 83901), 310, "Mark", mark="84000")
        self.assertEqual(after_stop.fills, flat.fills)
        self.assertEqual(after_stop.account.qty, 0)

    def test_reconfiguration_preserves_existing_targets_and_stop_after_restart(self):
        placed = play(rows("ladder_stop")[:6])
        switched = send(placed, 210, "ConfigChanged", stale_ms=290000)
        self.assertEqual(switched.live(), placed.live())
        self.assertEqual(len(switched.live()), 3)
        restored = _unpack(_pack(switched))
        self.assertEqual(restored.config.stale_ms, 290000)
        self.assertEqual(restored.plan.stop, 84000)
        partial = trade(restored, 220, "0.005", buying=True)
        self.assertEqual(len(partial.live()), 2)
        stopped = send(book(partial, 230, 83900, 83901), 240, "Mark", mark="84000")
        self.assertEqual(stopped.fills[-1]["qty"], D(".015"))
        self.assertEqual(stopped.account.qty, 0)
        self.assertFalse(send(stopped, 540, "Clock").live())

    def test_expiry_requires_reconciliation_then_consumes_authorization_once(self):
        inputs = rows("alo_expiry_ioc")
        expiring = play(inputs[:6])
        receipt = dict(order_id="open", cumulative_qty="0.010")
        ahead = send(expiring, 120010, "Receipt", **receipt)
        self.assertIn("open", ahead.receipts)
        late = trade(ahead, 120100, "0.004")
        ready = send(late, 120101, "Receipt", **receipt)
        self.assertFalse(ready.receipts)
        ready = send(ready, 120298, "Mark", mark="84510")
        ready = book(ready, 120299, 84509, 84510)
        completed = send(_unpack(_pack(ready)), 120300, "Clock")
        self.assertEqual(completed.account.qty, D(".020"))
        self.assertEqual(completed.account.cash, D("4999.492955"))
        duplicate = send(_unpack(_pack(completed)), 120400, "Receipt", **receipt)
        duplicate = send(duplicate, 120401, "Command", **inputs[3]["payload"])
        final = send(duplicate, 122001, "Clock")
        self.assertEqual(final.fills, completed.fills)
        self.assertEqual(len([o for o in final.orders.values() if o.origin == "EXPIRY"]), 1)

    def test_expiry_deadline_checked_at_child_arrival(self):
        inputs = rows("alo_expiry_ioc")
        inputs[0]["payload"]["order_latency_ms"] = 10
        # Original order posts at +10. Cancel at +120010, confirmed at +120310.
        inputs[3]["payload"]["on_expiry"]["until_ms"] = BASE + 120320
        final = play(inputs)
        (child,) = [o for o in final.orders.values() if o.origin == "EXPIRY"]
        self.assertEqual((child.status, child.reason), ("CANCELED", "EXPIRED"))
        self.assertEqual(final.account.qty, D(".010"))
        self.assertEqual(len(final.fills), 2)

    def test_reconciliation_after_cancel_ack_rechecks_authorization(self):
        filled = play(rows("alo_expiry_ioc")[:7])
        # The summary temporarily lags T2. Cancellation confirms before the correction arrives.
        lag = send(filled, 120200, "Receipt", order_id="open", cumulative_qty="0.006")
        marked = send(lag, 120298, "Mark", mark="84510")
        pending = send(book(marked, 120299, 84509, 84510), 120300, "Clock")
        self.assertIn("open", pending.receipts)
        self.assertEqual(pending.account.qty, D(".010"))
        for action, at, expected in [
            (None, 120340, ".020"),
            (None, 122000, ".010"),
            ("PAUSE", 120340, ".010"),
            ("CANCEL", 120340, ".010"),
        ]:
            with self.subTest(action=action, at=at):
                state = _unpack(_pack(pending))
                if action == "CANCEL":
                    state = send(
                        state,
                        120310,
                        "Command",
                        action=action,
                        command_id="revoke",
                        decision_id="d-revoke",
                        snapshot_id="snap",
                        account_version=state.version,
                        config_version=state.config_version,
                        valid_until_ms=state.now + 100,
                        order_id="open",
                    )
                    self.assertIsNone(state.orders["open"].fallback_px)
                elif action:
                    state = send(state, 120310, "Control", action=action)
                corrected = send(state, at, "Receipt", order_id="open", cumulative_qty="0.010")
                self.assertFalse(corrected.receipts)
                self.assertEqual(corrected.account.qty, D(expected))
                repeated = send(corrected, at + 1, "Receipt", order_id="open", cumulative_qty="0.010")
                self.assertEqual(repeated.fills, corrected.fills)

    def test_partial_child_does_not_chase_new_depth(self):
        inputs = rows("alo_expiry_ioc")
        inputs[8]["payload"]["asks"][0][1] = "0.003"
        limited = play(inputs[:-1])
        (child,) = [o for o in limited.orders.values() if o.origin == "EXPIRY"]
        self.assertEqual((child.filled, child.canceled), (D(".003"), D(".007")))
        self.assertEqual(limited.account.cash, D("4999.7591615"))
        after = book(_unpack(_pack(limited)), 120400, 84509, 84510)
        final = send(after, 122001, "Clock")
        self.assertEqual(final.account.qty, D(".013"))
        self.assertEqual(final.fills, limited.fills)
        self.assertFalse(final.live())

    def test_short_expiry_child_obeys_minimum_price(self):
        for bid, quantity in [("84490", "-.020"), ("84489", "-.010")]:
            with self.subTest(bid=bid):
                inputs = rows("alo_expiry_ioc")
                inputs[2]["payload"].update(bids=[["84499", "1"]], asks=[["84500", "0.010"]])
                order = inputs[3]["payload"]
                order["direction"] = "SHORT"
                order["on_expiry"]["limit_px"] = "84490"
                for row in inputs:
                    if row["kind"] == "Trade":
                        row["payload"]["aggressor"] = "BUY"
                inputs[7]["payload"]["mark"] = "84490"
                inputs[8]["payload"].update(bids=[[bid, "1"]], asks=[["84491", "1"]])
                final = play(inputs)
                self.assertEqual(final.account.qty, D(quantity))
                self.assertFalse(final.live())
                if bid == "84490":
                    self.assertEqual(final.account.entry_px, D("84495"))
                    self.assertEqual(final.account.fees, D(".506955"))

    def test_stop_at_confirmation_time_preempts_remainder(self):
        s = play(rows("alo_expiry_ioc")[:7])
        ready = book(s, 120299, 83900, 84510)
        stopped = send(ready, 120300, "Mark", mark="84000")
        self.assertEqual(stopped.account.qty, 0)
        self.assertFalse([o for o in stopped.orders.values() if o.origin == "EXPIRY"])
        self.assertEqual(stopped.fills[-1]["qty"], D(".010"))
        self.assertEqual(stopped.fills[-1]["side"], -1)
