"""Coordinate protective trims, full exits, attached targets and expiry authority."""

from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fly.decision.ledger import can_cancel, project
from fly.model import Event
from fly.replay import replay
from fly.store import Store
from tests.support import events
from tests.test_ai_exit import request
from tests.test_controls import send
from tests.test_exit_policy import close, trade
from tests.test_ioc import drive


def crossing(short=False):
    """A 100ms correction is pending. The independent hard stop is not hit."""
    seq = events("exposure_buffer")[:1]
    cfg = seq[0].payload
    cfg.update(execution_version=2, order_latency_ms=100)
    px = 103000 if short else 97000
    if short:
        cfg["position"]["qty"] = "-0.25"
    book = dict(
        book_id="crossing",
        bids=[[str(px - int(short)), "1"]],
        asks=[[str(px + int(not short)), "1"]],
    )
    start = seq[0].recv_ms
    seq.extend(
        [
            Event("book", 2, start + 1, "Book", book),
            Event("mark", 3, start + 2, "Mark", dict(mark=str(px))),
        ]
    )
    return seq, px


def with_target(*, latency=0, ttl=1000):
    seq = events()[:4]
    seq[0].payload.update(execution_version=2, order_latency_ms=latency, cancel_latency_ms=50)
    seq[2].payload["asks"].append(["86000", "1"])
    seq[3].payload["plan"]["take_profit"] = dict(limit_px="85500", rest_ttl_ms=ttl)
    state, _ = drive(seq)
    return send(state, "Clock", {}, latency)[0] if latency else state


class GuardCoordinationTests(unittest.TestCase):
    def test_reconfigure_during_target_flight_preserves_price_and_original_expiry(self):
        state = with_target(latency=100)
        (first,) = state.live()
        self.assertEqual(first.status, "PENDING")
        updated, _ = send(state, "ConfigChanged", dict(stale_ms=290000))
        placed, _ = send(updated, "Clock", {}, 100)
        (second,) = placed.live()
        self.assertEqual(placed.orders[first.order_id].reason, "STALE_CONFIG")
        self.assertEqual(second.status, "RESTING")
        self.assertEqual(second.limit_px, first.limit_px)
        self.assertEqual(second.accepted_ms + second.ttl, first.valid_until_ms)
        self.assertEqual(second.config_version, placed.config_version)
        expired, records = send(state, "ConfigChanged", dict(order_latency_ms=1000))
        self.assertFalse(expired.live())
        self.assertFalse(expired.plan.tp_refresh)
        self.assertIn("TP_UNAVAILABLE", [r["kind"] for r in records])

    def test_trim_resizes_attached_target_only_after_ack_and_late_maker_fill(self):
        state = with_target()
        (first,) = state.live()
        limits = dict(exposure_target="0.20", exposure_hard="0.30")
        pending, _ = send(state, "ConfigChanged", limits)
        self.assertEqual(pending.account.qty, D("0.01764"))
        self.assertEqual([o.status for o in pending.live()], ["CANCEL_PENDING"])
        late, _ = trade(pending, "BUY", "85500", "0.002")
        ready, _ = send(
            late, "Book", dict(book_id="next", bids=[["84999", "1"]], asks=[["86000", "1"]])
        )
        placed, _ = send(ready, "Clock", {}, 48)
        (second,) = placed.live()
        self.assertEqual(second.status, "RESTING")
        self.assertEqual(second.qty, D("0.01564"))
        self.assertEqual(second.qty, placed.account.qty)
        self.assertEqual(second.limit_px, first.limit_px)
        self.assertEqual(second.accepted_ms + second.ttl, first.valid_until_ms)
        self.assertEqual(placed.plan.stop, state.plan.stop)
        flat, _ = trade(placed, "BUY", "85500", "0.020")
        self.assertEqual(flat.account.qty, 0)
        self.assertEqual(flat.fills[-1]["qty"], D("0.01564"))
        self.assertFalse(flat.live())

    def test_user_cancel_or_expired_target_cannot_rearm_on_trim(self):
        for ttl in (30, 1000):
            with self.subTest(ttl=ttl):
                state = with_target(ttl=ttl)
                if ttl == 1000:
                    state, _ = request(state, "CANCEL", order_id=state.live()[0].order_id)
                pending, _ = send(
                    state, "ConfigChanged", dict(exposure_target="0.20", exposure_hard="0.30")
                )
                done, _ = send(pending, "Clock", {}, 100)
                self.assertFalse(done.live())
                self.assertEqual(done.account.qty, D("0.01764"))
                self.assertEqual(len([o for o in done.orders.values() if o.origin == "TP"]), 1)

    def test_revoke_fallback_during_cancel_changes_version_without_losing_late_fills(self):
        data = events("alo_expiry_ioc")
        data[0].payload["execution_version"] = 2
        pending, _ = drive(data[:6])
        deadline = pending.timers["CANCEL/open"]
        self.assertTrue(can_cancel(pending.orders["open"]))
        revoked, records = request(pending, "CANCEL", order_id="open")
        self.assertEqual(revoked.version, pending.version + 1)
        self.assertFalse(can_cancel(revoked.orders["open"]))
        self.assertEqual(revoked.timers["CANCEL/open"], deadline)
        self.assertEqual([r["kind"] for r in records], ["AUTH_REVOKED"])
        self.assertEqual(project(revoked, records)["changes"], ["o1 补单授权已撤"])
        # A response prepared before the revocation must not see the same version.
        held, stale = send(
            revoked,
            "Command",
            dict(
                action="WAIT",
                command_id="old",
                decision_id="old",
                snapshot_id="old",
                account_version=pending.version,
                config_version=pending.config_version,
                valid_until_ms=pending.now + 100,
            ),
        )
        self.assertEqual(stale[0]["reason"], "STALE_DECISION")
        # A maker fill in the cancellation race still counts. The revoked
        # fallback must not execute on the fresh, fully marketable quote.
        for event in data[6:]:
            held, _ = send(held, event.kind, event.payload, event.recv_ms - held.now)
        self.assertEqual(held.account.qty, D("0.010"))
        self.assertEqual(held.orders["open"].canceled, D("0.010"))
        self.assertEqual([f["role"] for f in held.fills], ["maker", "maker"])
        self.assertFalse(held.live())
        self.assertEqual(list(held.orders), ["open"])

    def test_authorized_full_exit_uses_residual_after_earlier_protective_trim_and_restart(self):
        for short in (False, True):
            with self.subTest(short=short), TemporaryDirectory() as folder:
                path = Path(folder) / "paper.sqlite"
                seq, px = crossing(short)
                with Store(path) as db:
                    state = replay(db, seq)
                    self.assertEqual(state.band, "HARD")
                    start = state.now
                    command = dict(
                        command_id="close",
                        decision_id="dec",
                        snapshot_id="snap",
                        account_version=state.version,
                        config_version=state.config_version,
                        valid_until_ms=start + 500,
                        action="CLOSE",
                        execution="IOC",
                        qty="0.25",
                        limit_px=str(px),
                    )
                    db.apply_once(Event("approve", 4, start + 1, "Command", command))
                    db.apply_once(Event("trim", 5, start + 100, "Clock", {}))
                    trimmed = db.state
                    self.assertEqual(trimmed.band, "BUFFER")
                    self.assertEqual(trimmed.orders["close"].status, "PENDING")
                    self.assertEqual(len(trimmed.fills), 1)
                    remaining = abs(trimmed.account.qty)
                    self.assertEqual(remaining, D("0.25") - trimmed.fills[0]["qty"])
                    if not short:
                        self.assertEqual(remaining, D("0.24095"))
                with Store(path) as db:
                    records = db.apply_once(Event("exit", 6, start + 101, "Clock", {}))
                    self.assertEqual(
                        [r["qty"] for r in records if r["kind"] == "CLOSE_RESIZED"], [remaining]
                    )
                    final = db.state
                    self.assertEqual(final.account.qty, 0)
                    self.assertEqual(final.orders["close"].filled, remaining)
                    self.assertEqual(len(final.fills), 2)
                    fees = D("0.25") * px * D("0.00045")
                    self.assertEqual(final.account.fees, fees)
                    self.assertEqual(final.rounds[0]["net"], -750 - fees)
                    self.assertTrue(db.verify())

    def test_trim_cannot_relax_discretionary_limit_or_disarm_stop(self):
        for short in (False, True):
            with self.subTest(short=short):
                seq, px = crossing(short)
                hard, _ = drive(seq)
                pending, _ = close(hard, str(px + (-1 if short else 1)))
                held, _ = send(pending, "Clock", {}, 100)
                self.assertEqual(held.band, "BUFFER")
                self.assertEqual(len(held.fills), 1)
                self.assertEqual(held.orders["order-3"].reason, "IOC_REMAINDER")
                self.assertEqual(held.plan.stop, hard.plan.stop)
                triggered, _ = send(held, "Mark", dict(mark=str(held.plan.stop)))
                flat, _ = send(triggered, "Clock", {}, 100)
                self.assertEqual(flat.account.qty, 0)
                self.assertEqual(flat.rounds[0]["reason"], "STOP")

    def test_stop_before_trim_still_supersedes_pending_full_exit(self):
        seq, px = crossing()
        hard, _ = drive(seq)
        pending, _ = close(hard, str(px))
        triggered, _ = send(pending, "Mark", dict(mark="95000"))
        self.assertEqual(triggered.orders["order-3"].reason, "STOP")
        flat, _ = send(triggered, "Clock", {}, 100)
        self.assertEqual(len(flat.fills), 1)
        self.assertEqual(flat.account.qty, 0)
        self.assertEqual(flat.rounds[0]["reason"], "STOP")
