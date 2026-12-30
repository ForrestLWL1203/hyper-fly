"""A fixed omit-exit alternative with genuine paper fills, timers and accounting."""

from copy import deepcopy
from decimal import Decimal as D, localcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fly.engine import step_group
from fly.model import Event
from fly.review.brief import window
from fly.review.counterfactual import ExitProbe
from fly.runtime.session import LiveSession
from fly.store import Store
from tests.market.test_paper import SCRIPT, T, book as market_book, mark, stream
from tests.support import rows
from tests.test_ioc import drive
from tests.test_runtime_session import Controlled

FEE = D("0.00045")


class Run:
    def __init__(self, *, target=False, start=None, short=False, **options):
        inputs = rows()[:4]
        inputs[0]["payload"].update(execution_version=2, **options)
        if short:
            inputs[2]["payload"].update(bids=[["85000", "1"]], asks=[["85001", "1"]])
            inputs[3]["payload"]["direction"] = "SHORT"
        if target:
            inputs[2]["payload"]["asks"].append(["86000", "1"])
            inputs[3]["payload"]["plan"]["take_profit"] = dict(limit_px="85500", rest_ttl_ms=5000)
        self.state = drive([Event.parse(row) for row in inputs])[0]
        self.t = self.state.now
        self.probe = ExitProbe(start_ms=self.t if start is None else start)
        if self.state.config.order_latency_ms:
            self.tick(self.state.config.order_latency_ms, ("Clock", {}))

    def tick(self, offset, *events, result=None):
        old = self.state
        group = [
            Event(f"event-{old.seq + i}", old.seq + i, self.t + offset, kind, payload)
            for i, (kind, payload) in enumerate(events, 1)
        ]
        self.state, records = step_group(old, group)
        baseline = deepcopy(self.state)
        self.probe.observe(old, self.state, group, records, result)
        assert self.state == baseline
        return records

    def command(self, offset, action="REDUCE", *, use="APPLIED", qty="0.01", limit="84000"):
        cid = f"cmd-{offset}"
        order = dict(
            command_id=cid,
            action=action,
            decision_id=cid,
            account_version=self.state.version,
            config_version=self.state.config_version,
            valid_until_ms=self.t + offset + 2000,
            snapshot_id=f"s-{offset}",
        )
        if action != "WAIT":
            order.update(execution="IOC", qty=qty, limit_px=limit)
        result = dict(
            command_id=cid,
            action=action,
            style_hash="v2",
            outcome="APPROVED",
            notes=dict(style_use=use),
        )
        if action == "WAIT":
            result["outcome"] = "ACCEPTED"
        self.tick(offset, ("Command", order), result=result)

    def stop(self, offset, *, short=False):
        price = "86000" if short else "84000"
        self.tick(offset, book("stop", 86009 if short else 83990), ("Mark", dict(mark=price)))

    def finish(self):
        return self.probe.finish(self.state)


def book(name, bid):
    return "Book", dict(book_id=name, bids=[[str(bid), "1"]], asks=[[str(bid + 1), "1"]])


class ExitProbeTests(unittest.TestCase):
    def test_committed_live_replay_changes_no_evidence_and_counts_once(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        db = self.enterContext(Store(folder / "paper.sqlite", compact=True))
        worker = Controlled(db)
        payload = json.loads(SCRIPT.read_text().splitlines()[0])["payload"] | dict(execution_version=2)
        session = LiveSession(db, worker, start_ms=T, payload=payload)

        def quote(at, price):
            for row in stream(mark(at, str(price)), market_book(at, str(price - 1), str(price + 1))):
                session.add(row)
            session.pulse(T + at + 1)

        quote(0, 48000)
        worker.answer("OPEN")
        session.pulse(T + 10)
        session.pulse(T + 111)
        quote(150, 48300)
        worker.answer("REDUCE", held=True, qty="0.005", style_use="APPLIED")
        session.pulse(T + 160)
        session.pulse(T + 261)
        (before,) = window(db, preview=True)["exit_pairs"]
        self.assertEqual(before["reason"], "UNSETTLED")
        quote(300, 47400)
        session.pulse(T + 410)
        session.close(T + 500)
        cursor = db.last_batch
        after = window(db, preview=True)
        (pair,) = after["exit_pairs"]
        self.assertEqual(pair["command_id"], before["command_id"])
        self.assertIsNone(before["delta_usd"])
        self.assertEqual(D(pair["actual_usd"]), D("-1.951325"))
        self.assertEqual(D(pair["hold_usd"]), D("-6.449300"))
        self.assertEqual(D(pair["delta_usd"]), D("4.497975"))
        self.assertEqual(after["stats"]["exit_comparison"]["better"], 1)
        self.assertEqual(db.last_batch, cursor)
        self.assertTrue(db.verify())

    def test_reduction_followed_by_wait_and_original_stop(self):
        run = Run()
        run.command(5)
        run.command(6, "WAIT")
        run.command(7, "WAIT")
        (pending,) = run.finish()
        self.assertEqual(pending["reason"], "UNSETTLED")
        self.assertIsNone(pending["delta_usd"])
        run.stop(10)
        expected = D("0.01") * (84999 - 83990) * (1 - FEE)
        with localcontext() as ctx:
            ctx.prec = 3
            (pair,) = run.finish()
        self.assertEqual(pair["actual_usd"], run.state.rounds[0]["net"])
        self.assertEqual(pair["hold_usd"], D("0.02") * (-1010 - (85000 + 83990) * FEE))
        self.assertEqual(pair["delta_usd"], expected)
        self.assertIsNone(pending["delta_usd"])
        self.assertEqual(
            (pair["plan_id"], pair["command_id"], pair["style_hash"]), ("open", "cmd-5", "v2")
        )

    def test_short_reduction_fills_only_at_arrival_then_protection_waits_for_latency(self):
        run = Run(order_latency_ms=100, short=True)
        run.command(120, limit="85500")
        run.tick(220, book("arrived", 85100))
        run.stop(250, short=True)
        self.assertIsNone(run.finish()[0]["delta_usd"])
        run.tick(350, ("Clock", {}))
        (pair,) = run.finish()
        self.assertEqual(pair["delta_usd"], D("0.01") * (86010 - 85101) * (1 + FEE))

    def test_preexisting_target_survives_in_counterfactual_and_can_outperform_close(self):
        run = Run(target=True, cancel_latency_ms=300)
        run.command(10, "CLOSE", qty="0.02")
        self.assertIsNotNone(run.state.plan)  # Pending cancel keeps a full feed.
        run.tick(
            20,
            (
                "Trade",
                dict(
                    coin="BTC", block_time=run.t + 20, tid="tp", aggressor="BUY", px="85500", qty="0.02"
                ),
            ),
        )
        run.tick(310, ("Clock", {}))
        (pair,) = run.finish()
        self.assertEqual(pair["hold_usd"], D("0.02") * (500 - 85000 * FEE - 85500 * D("0.00015")))
        self.assertLess(pair["delta_usd"], 0)

    def test_late_funding_uses_each_branch_size_and_does_not_rewrite_past_cut(self):
        run = Run(stale_ms=7_200_000)
        run.command(5)
        run.stop(3_600_100)
        (cut,) = run.finish()
        self.assertEqual(cut["reason"], "MISSING_FUNDING")
        run.tick(
            3_601_000,
            ("FundingSettled", dict(settlement_ms=run.t + 3_600_000, oracle_px="84500", rate="0.0001")),
        )
        (pair,) = run.finish()
        self.assertEqual(pair["actual_usd"], run.state.rounds[-1]["net"])
        self.assertEqual(pair["delta_usd"], D("0.01") * (84999 - 83990) * (1 - FEE) + D("0.0845"))
        self.assertEqual(run.finish(), [pair])
        self.assertIsNone(cut["delta_usd"])

    def test_no_future_quotes_after_flat_no_marks_as_realized_no_unfilled(self):
        for action, qty, limit, reason in (
            ("CLOSE", "0.020", "84000", "FLAT_FEED_TRUNCATED"),
            ("REDUCE", "0.01", "86000", "UNFILLED"),
        ):
            with self.subTest(action=action):
                run = Run()
                run.command(10, action, qty=qty, limit=limit)
                run.stop(500)
                (pair,) = run.finish()
                self.assertEqual(pair["reason"], reason)
                self.assertIsNone(pair["delta_usd"])

    def test_intervening_orders_cannot_double_count_same_round(self):
        run = Run()
        run.command(1, qty="0.005")
        run.command(2, qty="0.005")
        run.stop(5)
        earlier, latest = run.finish()
        self.assertEqual(earlier["reason"], "ANOTHER_COMMAND")
        self.assertIsNone(earlier["delta_usd"])
        self.assertEqual(latest["delta_usd"], D("0.005") * (84999 - 83990) * (1 - FEE))

    def test_unreliable_inputs_and_cross_window_are_not_used(self):
        for event, reason in (
            (("ConfigChanged", dict(cancel_latency_ms=200)), "INTERVENTION"),
            (("Gap", dict(stream="Trade", active=True)), "UNCERTAIN"),
        ):
            run = Run()
            run.command(10)
            run.tick(20, event)
            run.stop(100)
            (pair,) = run.finish()
            self.assertEqual(pair["reason"], reason)
            self.assertIsNone(pair["delta_usd"])
        run = Run()
        run.probe = ExitProbe(start_ms=run.t + 1)
        run.command(10)
        run.stop(20)
        self.assertEqual(run.finish()[0]["reason"], "OUTSIDE_WINDOW")

    def test_unreported_or_declined_exit_is_not_a_claim(self):
        for use in (None, "SKIPPED"):
            run = Run()
            run.command(1, use=use)
            run.stop(20)
            self.assertEqual(run.finish(), [])
