"""The first post-crash transaction must outrank every overdue paper timer."""

from dataclasses import replace
from decimal import Decimal
from itertools import groupby
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fly.engine import step_group
from fly.market.core import Market
from fly.market.paper import PaperFeed
from fly.market.sources.funding import HOUR
from fly.model import Event
from fly.runtime.recovery import _events, commit_gap
from fly.store import Store
from tests.market.test_paper import T, SCRIPT, book, mark, stream, trade
from tests.support import ROOT, events


def stage(state, records):
    return {"at": state.now}, {"row_count": len(records)}


class RecoveryGapTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "paper.sqlite"
        self.db = self.enterContext(Store(self.path, compact=True))
        self.payload = json.loads(SCRIPT.read_text().splitlines()[0])["payload"] | {
            "execution_version": 2
        }

    def start(self, *, seeded=False, at=T):
        if seeded:
            self.payload["position"] = dict(qty="0.01", entry_px="48000")
        self.initial = Event("paper-init", 1, at, "Init", self.payload)
        self.db.apply_group([self.initial], stage=stage)
        self.tick(1, "Mark", mark(1)[-1])
        self.tick(2, "Book", book(2)[-1])

    def tick(self, t, kind="Clock", payload=None):
        seq = self.db.state.seq + 1
        event = Event(f"test:{seq}", seq, T + t, kind, payload or {})
        return self.db.apply_group([event], stage=stage)

    def submit(self, action="OPEN", **fields):
        state = self.db.state
        payload = dict(
            command_id="first",
            decision_id="d1",
            snapshot_id="s1",
            account_version=state.version,
            config_version=state.config_version,
            action=action,
            execution="IOC",
            qty="0.01",
            valid_until_ms=T + 5000,
            limit_px="48002" if action == "OPEN" else "47990",
        )
        if action == "OPEN":
            payload.update(direction="LONG", plan=dict(allow_adverse_add=False, max_added_qty="0"))
        notes = self.tick(5, "Command", payload | fields)
        self.assertEqual(notes[0]["kind"], "APPROVED", notes)

    def resume(self, at):
        prior = self.db.state
        self.db.close()
        self.db = self.enterContext(Store(self.path, compact=True))
        self.assertEqual(prior, self.db.state)
        feed = PaperFeed(self.initial, Market())
        feed.settlements.update(f["settlement_ms"] for f in prior.funding)
        records = commit_gap(self.db, feed, start_ms=T + at, stage=stage)
        after = self.db.state
        self.assertEqual(after.now, prior.now + 1)
        self.assertEqual(self.db.decision_checkpoint(), {"at": prior.now + 1})
        self.assertEqual(after.account, prior.account)
        self.assertEqual(after.fills, prior.fills)
        self.assertEqual(after.gaps, {"Book", "Mark", "Trade"})
        self.assertIsNone(after.book)
        self.assertTrue(feed.print_gap)
        self.assertFalse(any(item["kind"] == "FILL" for item in records))
        return feed

    def test_eight_hours_blind_at_every_scenario_boundary(self):
        # Include the less common cases of layered orders, funding receipts,
        # an expiring ALO with an IOC fallback, and an exposure correction.
        for path in sorted(ROOT.glob("*.jsonl")):
            rows = events(path.stem)
            rows[0].payload["execution_version"] = 2
            prior = None
            for at, group in groupby(rows, key=lambda row: row.recv_ms):
                with self.subTest(case=path.stem, at=at):
                    prior, _ = step_group(prior, list(group))
                    after, log = step_group(prior, list(_events(prior, at + 1)))
                    clock = Event("restart-clock", after.seq + 1, at + 8 * HOUR, "Clock", {})
                    end, later = step_group(after, [clock])
                    self.assertFalse(any(row["kind"] == "FILL" for row in log + later))
                    self.assertFalse(end.live())
                    self.assertEqual(end.account, prior.account)
                    if prior.account.qty:
                        self.assertEqual(end.plan.stop, prior.plan.stop)
                        self.assertEqual(end.plan.target, prior.plan.target)

    def test_first_millisecond_outranks_in_flight_entry(self):
        self.start()
        self.submit()
        self.tick(104)
        self.assertTrue(self.db.state.live())
        self.resume(1000)
        self.tick(1000, "Book", book(1000)[-1])
        self.assertFalse(self.db.state.fills)
        self.assertFalse(self.db.state.live())
        self.assertIsNone(self.db.state.plan)
        self.assertTrue(self.db.verify())

    def test_fast_restart_retires_reduce_ioc_even_before_arrival(self):
        self.start(seeded=True)
        self.submit("CLOSE")
        self.resume(7)
        self.tick(7, "Book", book(7)[-1])
        self.tick(8, "Mark", mark(8)[-1])
        self.tick(105)
        self.assertFalse(self.db.state.fills)
        self.assertFalse(self.db.state.live())
        self.assertEqual(self.db.state.plan.stop, Decimal("47500"))
        self.assertTrue(self.db.verify())

    def test_already_triggered_exit_waits_for_fresh_quote(self):
        self.start(seeded=True)
        self.tick(20, "Mark", mark(20, "47499")[-1])
        self.assertEqual(self.db.state.plan.exit_reason, "STOP")
        self.tick(119)
        self.resume(900)
        self.tick(900)
        self.assertEqual(self.db.state.account.qty, Decimal("0.01"))
        self.assertEqual(self.db.state.plan.exit_reason, "STOP")
        self.tick(901, "Book", book(901, "47300", "47301")[-1])
        self.tick(1001)
        state = self.db.state
        self.assertFalse(state.account.qty)
        self.assertEqual(len(state.fills), 1)
        self.assertEqual(state.fills[0]["source"], "b-901")
        self.assertEqual(state.fills[0]["time_ms"], T + 1001)
        self.assertEqual(state.rounds[0]["reason"], "STOP")
        self.assertTrue(state.rounds[0]["uncertain"])
        self.assertTrue(self.db.verify())

    def test_live_position_keeps_first_fill_and_budget_until_fresh_stop(self):
        self.start()
        self.submit()
        self.tick(105)
        plan = self.db.state.plan
        self.assertEqual(plan.stop, Decimal("47501"))
        self.resume(50000)
        self.assertEqual(self.db.state.plan, replace(plan, uncertain=True))
        self.tick(50000, "Mark", mark(50000, "47400")[-1])
        self.assertEqual(self.db.state.plan.exit_reason, "STOP")
        self.tick(50050, "Book", book(50050, "47399", "47401")[-1])
        self.tick(50150)
        self.assertFalse(self.db.state.account.qty)
        self.assertEqual(len(self.db.state.fills), 2)
        self.assertTrue(self.db.verify())

    def test_blind_interval_print_cannot_finish_partial_maker_or_chase(self):
        self.start()
        self.submit(
            execution="ALO",
            limit_px="47999",
            rest_ttl_ms=25,
            on_expiry=dict(action="IOC_REMAINDER", limit_px="48005", until_ms=T + 5000),
        )
        self.tick(105)
        self.tick(
            106,
            "Trade",
            dict(coin="BTC", block_time=T + 106, tid="t1", aggressor="SELL", px="47999", qty="1.002"),
        )
        self.assertEqual(self.db.state.account.qty, Decimal("0.002"))
        self.resume(110)
        self.tick(110, "Book", book(110)[-1])
        self.tick(111, "Gap", dict(stream="Trade", active=False))
        self.tick(
            112,
            "Trade",
            dict(coin="BTC", block_time=T + 112, tid="t2", aggressor="SELL", px="47000", qty="10"),
        )
        self.tick(113, "Book", book(113)[-1])
        self.tick(114, "Mark", mark(114)[-1])
        self.tick(300)
        state = self.db.state
        self.assertEqual(state.account.qty, Decimal("0.002"))
        self.assertEqual(len(state.orders), 1)
        self.assertEqual(state.orders["first"].reason, "QUEUE_UNCERTAIN")
        self.assertFalse(state.live())
        self.assertTrue(self.db.verify())

    def test_attached_profit_order_loses_queue_but_not_hard_stop(self):
        self.start()
        self.submit(
            plan=dict(
                allow_adverse_add=False,
                max_added_qty="0",
                take_profit=dict(limit_px="49000", rest_ttl_ms=50000),
            )
        )
        self.tick(205)
        (tp,) = self.db.state.live()
        self.assertEqual(tp.origin, "TP")
        self.assertEqual(tp.status, "RESTING")
        self.resume(500)
        self.tick(500)
        self.assertFalse(self.db.state.live())
        self.assertEqual(self.db.state.orders[tp.order_id].reason, "QUEUE_UNCERTAIN")
        self.assertEqual(self.db.state.plan.stop, Decimal("47501"))
        self.assertEqual(self.db.state.account.qty, Decimal("0.01"))
        self.assertTrue(self.db.verify())

    def test_ignore_preconnect_exchange_times_on_both_venues(self):
        self.start()
        feed = self.resume(100)
        for venue in ("hl", "binance"):
            for row in stream(book(99), mark(99), trade(99, "old", "1")):
                reason, _ = feed.market.step(
                    dict(row, seq=feed.market.seq + 1, venue=venue, recv_ms=T + 101)
                )
                self.assertEqual(reason, "before_gap")
        self.assertFalse(feed.market.venues["hl"].can_quote(T + 101))
        for row in stream(book(102), mark(102)):
            reason, _ = feed.market.step(dict(row, seq=feed.market.seq + 1))
            self.assertIsNone(reason)
        self.assertTrue(feed.market.venues["hl"].can_quote(T + 102))

    def test_funding_missing_at_crash_remains_unknown_without_double_count(self):
        self.start(seeded=True, at=T - 500)
        self.tick(5)
        feed = self.resume(2 * HOUR + 50)
        self.assertEqual(feed.diagnostics["unconfirmed_hours_at_resume"], 3)
        self.tick(
            2 * HOUR + 50, "FundingSettled", dict(settlement_ms=T, rate="0.0001", oracle_px="48000")
        )
        prior = self.db.state
        feed = self.resume(2 * HOUR + 60)
        self.assertEqual(feed.diagnostics["unconfirmed_hours_at_resume"], 2)
        self.assertEqual(self.db.state.account, prior.account)
        self.assertEqual(len(self.db.state.funding), 1)
        self.assertTrue(self.db.verify())

    def test_invalid_clock_or_failed_checkpoint_leaves_ledger_unchanged(self):
        self.start()
        self.submit()
        prior = self.db.state

        def fail(*_):
            raise RuntimeError("test commit failure")

        for when in (prior.now - 1, prior.now, prior.now + 1):
            with self.assertRaisesRegex(ValueError, "LIVE_CLOCK_REVERSED"):
                commit_gap(self.db, PaperFeed(self.initial, Market()), start_ms=when, stage=stage)
        with self.assertRaisesRegex(RuntimeError, "test commit failure"):
            commit_gap(
                self.db, PaperFeed(self.initial, Market()), start_ms=prior.now + 4000, stage=fail
            )
        self.assertEqual(self.db.state, prior)
        self.assertEqual(self.db.last_batch, 4)
        self.assertTrue(self.db.verify())
