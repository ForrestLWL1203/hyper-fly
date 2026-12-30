"""Protected paper fills, transient depth invalidation and historical replay."""

from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fly.decision.ledger import project
from fly.engine import Reducer, step
from fly.store import Store, _pack, _unpack
from tests.test_ai_exit import request
from tests.test_controls import send
from tests.test_entry_completion import Paper
from tests.test_exit_policy import trade
from tests.test_live_store import stage
from tests.test_managed_protection import book, flat, market, up


def roll_on_print(short=False):
    px, stop, side, mark = (
        ("96200", "96800", "SELL", "96000") if short else ("103800", "103200", "BUY", "104000")
    )
    s, _ = request(up(short), "ADD", execution="ALO", limit_px=px, qty="0.005",
                   rest_ttl_ms=60000, stop_mark_px=stop)
    for _ in range(2):
        s, _ = trade(s, side, mark, "0.00001")
    return s


class RollQuoteTests(TestCase):
    def test_replay_uses_checkpoint_when_expiring_roll_loses_authority_without_a_log(self):
        # Capture the ordinary signed-off commands, not a fabricated checkpoint.
        inputs = []

        def capture(s, event):
            inputs.append(event)
            return step(s, event)

        with patch("tests.test_controls.step", capture), patch("tests.test_managed_protection.step", capture):
            s = up()
            s, _ = request(
                s, "ADD", execution="ALO", limit_px="103800", qty="0.005", rest_ttl_ms=200,
                stop_mark_px="103200",
                on_expiry=dict(action="IOC_REMAINDER", limit_px="104000", until_ms=s.now+2000),
            )
            s, _ = send(s, "Clock", {}, delta=200)
            trade(s, "BUY", "104000", "0.00001")

        for compact in (False, True):
            for legacy in (False, True):
                with self.subTest(compact=compact, legacy=legacy), TemporaryDirectory() as tmp:
                    path = Path(tmp) / "paper.sqlite"
                    with patch.object(Reducer, "legacy_guard", legacy), Store(path, compact=compact) as db:
                        for event in inputs:
                            records = db.apply_group([event], stage=stage if compact else None)
                        self.assertEqual(records, [])
                        (order,) = db.state.live()
                        self.assertEqual(order.status, "CANCEL_PENDING")
                        self.assertEqual(order.fallback_px, None if legacy else D("104000"))
                    with Store(path, compact=compact) as db:
                        self.assertTrue(db.verify())
                        previous = None
                        for batch, group in enumerate(db.history(), 1):
                            prior = previous
                            previous, _ = db.replay_committed(prior, batch, group)
                        self.assertEqual(_pack(previous), _pack(db.state))
                        # Neither policy matches a forged hash. A matching empty
                        # event list must never be sufficient to restore authority.
                        db.db.execute("UPDATE batches SET state_hash='bad' WHERE id=?", (batch,))
                        with self.assertRaisesRegex(ValueError, "REPLAY_MISMATCH"):
                            db.replay_committed(prior, batch, group)

    def test_unrelated_print_keeps_queue_but_cannot_authorize_or_fill_an_increase(self):
        for short in (False, True):
            with self.subTest(short=short):
                s = _unpack(_pack(roll_on_print(short)))
                self.assertFalse(s.fresh("Book"))
                (roll,) = s.live()
                self.assertEqual((roll.status, roll.add_kind), ("RESTING", "ROLL"))
                _, rows = request(s, "ADD", execution="IOC", limit_px=str(s.mark), qty="0.001")
                self.assertEqual(rows[0]["reason"], "STALE_BOOK")
                restored = market(s, int(s.mark), short=short)
                restored, _ = send(restored, "Clock", {}, delta=31)
                self.assertEqual(restored.live(), [roll])
                self.assertEqual(restored.account.qty, s.account.qty)

    def test_new_depth_must_still_cover_exit_and_show_profit(self):
        s = roll_on_print()
        for bid, size, reason in ((103999, "0.01", "PROFIT_UNKNOWN"), (99999, "1", "PROFIT_REQUIRED")):
            with self.subTest(reason=reason):
                bad = book(s, bid, bid + 1, size)
                (order,) = bad.live()
                self.assertEqual((order.status, order.reason), ("CANCEL_PENDING", reason))
                self.assertEqual(bad.plan.stop, s.plan.stop)

    def test_gap_and_original_stale_deadline_still_cancel(self):
        s = roll_on_print()
        gap, _ = send(s, "Gap", dict(stream="Book", active=True))
        self.assertEqual(gap.live()[0].reason, "DATA_GAP")
        deadline = s.timers["STALE/Book"][0]
        s, _ = send(s, "Mark", dict(mark="104000"), delta=deadline - s.now - 1)
        self.assertEqual(s.live()[0].status, "RESTING")
        stale, _ = send(s, "Clock", {})
        self.assertEqual(stale.live()[0].reason, "DATA_GAP")

    def test_matched_roll_still_needs_a_quote_in_the_gap_between_prints(self):
        s = up()
        s, _ = send(s, "Book", dict(book_id="wide", bids=[["103999", "1"], ["103700", "1"]],
                                    asks=[["104000", "1"]]))
        s, _ = request(s, "ADD", execution="ALO", limit_px="103800", qty="0.005",
                       rest_ttl_ms=60000, stop_mark_px="103200")
        oid = s.live()[0].order_id
        stale, _ = trade(s, "BUY", "104000", "0.00001")
        blocked, _ = trade(stale, "SELL", "103800", "0.005")
        self.assertEqual(blocked.orders[oid].reason, "PROFIT_UNKNOWN")
        self.assertEqual(blocked.account.qty, s.account.qty)
        # The same print on fresh evidence is an eligible maker fill.
        filled, _ = trade(s, "SELL", "103800", "0.005")
        self.assertEqual(filled.orders[oid].filled, D("0.005"))


class TargetExpiryTests(TestCase):
    def test_acked_expiry_releases_price_and_does_not_recreate_the_target(self):
        for short in (False, True):
            with self.subTest(short=short):
                stop, target, px, tighter = (
                    ("101000", "99500", 98500, "99000") if short
                    else ("99000", "100500", 101500, "101000")
                )
                s, _ = request(
                    flat(short), "OPEN", direction="SHORT" if short else "LONG",
                    execution="IOC", qty="0.02", limit_px="100000",
                    plan=dict(allow_adverse_add=True, max_added_qty="0.05", stop_mark_px=stop,
                              risk_usd="80", take_profit=dict(limit_px=target, rest_ttl_ms=1000)),
                )
                (tp,) = s.live()
                s = market(s, px, short=short)
                add = dict(execution="IOC", qty="0.005", limit_px=str(px), stop_mark_px=tighter)
                _, logs = request(s, "ADD", **add)
                self.assertEqual(logs[0]["reason"], "INVALID_TAKE_PROFIT")
                s, _ = send(s, "Clock", {}, delta=tp.valid_until_ms-s.now)
                self.assertEqual(s.live()[0].status, "CANCEL_PENDING")
                self.assertTrue(s.plan.tp)
                s, _ = send(_unpack(_pack(s)), "Clock", {}, delta=s.config.cancel_latency_ms)
                self.assertIsNone(s.plan.tp)
                self.assertFalse(s.plan.tp_refresh)
                self.assertIn("无预设止盈", "\n".join(project(s, [])["lines"]))
                s, logs = request(_unpack(_pack(s)), "ADD", **add)
                self.assertEqual(logs[0]["kind"], "APPROVED")
                self.assertEqual(abs(s.account.qty), D("0.025"))
                self.assertEqual(s.orders[tp.order_id].reason, "EXPIRY")
                self.assertFalse(s.live())


class ProtectedExitTests(TestCase):
    def test_first_partial_has_immediate_stop_and_late_fill_is_covered_offline(self):
        for short in (False, True):
            with self.subTest(short=short):
                paper = Paper(short=short)
                stop, px = (101000, 103000) if short else (99000, 97000)
                paper.fill(2000, "0.004")
                self.assertEqual(paper.s.plan.stop, stop)
                self.assertEqual(paper.s.plan.first_fill_px, 100000)
                paper.tick(2001, ("Control", dict(action="MODEL_OFFLINE")))
                paper.fill(2010, "0.001")  # Actual fill before the cancel ACK.
                self.assertEqual(abs(paper.s.account.qty), D("0.005"))
                paper.quote(2020, bid=px-1, ask=px+1, mark=px, size="0.002")
                self.assertEqual(paper.s.plan.exit_reason, "STOP")
                paper.s = _unpack(_pack(paper.s))
                paper.tick(2120)
                self.assertEqual(abs(paper.s.account.qty), D("0.003"))
                self.assertEqual(paper.s.plan.stop, stop)
                paper.quote(2200, bid=px-1, ask=px+1, mark=px)
                paper.tick(2300)
                self.assertEqual(paper.s.account.qty, 0)
                self.assertEqual(paper.s.rounds[-1]["reason"], "STOP")
                self.assertFalse(paper.chasers)

    def test_old_divergent_depth_is_flagged_without_delaying_the_stop(self):
        for short in (False, True):
            for refresh in (False, True):
                with self.subTest(short=short, refresh=refresh):
                    p = Paper(short=short)
                    p.fill(2000, "0.02")
                    mark = 103000 if short else 97000
                    p.tick(2100, ("Mark", dict(mark=str(mark))))
                    p.s = _unpack(_pack(p.s))
                    if refresh:
                        p.quote(2150, bid=mark-1, ask=mark+1, mark=mark)
                    else:
                        p.tick(2150, ("Mark", dict(mark="100000")))
                    records = p.tick(2200)
                    (event,) = [r for r in records if r["kind"] == "PROTECTION"]
                    self.assertEqual((event["trigger_mark_ms"], event["trigger_mark"]), (2100, mark))
                    self.assertEqual(event["book_age_ms"], 50 if refresh else 2000)
                    self.assertEqual(event["uncertain_quote"], not refresh)
                    self.assertEqual(p.s.rounds[-1]["uncertain"], not refresh)
                    self.assertEqual(p.s.rounds[-1]["closed_ms"], 2200)
                    self.assertEqual(p.s.fills[-1]["px"], event["best_px"])

    def test_aligned_older_book_or_new_observed_basis_do_not_imply_stale_execution(self):
        for shift in (-10, 10):
            p = Paper()
            p.fill(2000, "0.02")
            bid = 96999 if shift < 0 else 99999
            events = [("Mark", dict(mark="97000")),
                      ("Book", dict(book_id="basis", bids=[[str(bid), "1"]], asks=[["100001", "1"]]))]
            first = int(shift < 0)
            p.tick(2100, events[first])
            p.tick(2110, events[1-first])
            p.tick(2210)
            self.assertFalse(p.s.rounds[-1]["uncertain"])

    def test_pre_upgrade_and_new_guard_journals_both_verify(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy), TemporaryDirectory() as tmp:
                p = Paper()
                p.fill(2000, "0.02")
                p.tick(2100, ("Mark", dict(mark="97000")))
                p.tick(2200)
                path = Path(tmp) / "paper.sqlite"
                with patch.object(Reducer, "legacy_guard", legacy), Store(path) as db:
                    for group in p.groups:
                        db.apply_group(group)
                with Store(path) as db:
                    self.assertEqual(db.state.rounds[-1]["uncertain"], not legacy)
                    self.assertTrue(db.verify())
