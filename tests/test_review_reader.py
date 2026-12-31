"""Compare the full review request with its read-only, indexed reconstruction."""

from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fly.review import history
from fly.review.brief import window
from fly.review.prompt import render
from fly.review.reader import ReviewReader
from fly.runtime import retention
from fly.runtime.session import LiveSession
from fly.runtime.worker import Completion
from fly.store import Store
from fly.strategies import payload
from tests import test_review_window as fixture
from tests.market.test_paper import T, book, mark, settlement, stream, trade
from tests.test_decision_protection import PLAN, PROTECT
from tests.test_decision_protocol import raw
from tests.test_review_prompt import body
from tests.test_review_window import NOON
from tests.test_runtime_session import Controlled


class ReviewReaderTests(unittest.TestCase):
    def setUp(self):
        self.a = fixture.WindowTests()
        self.addCleanup(self.a.doCleanups)

    def compare(self, start, *, cut, end=None):
        """Require actual suffix replay, even if falling back would return identical data."""
        a = self.a
        kwargs = dict(start_ms=NOON + start, preview=end is None)
        if end is not None:
            kwargs["end_ms"] = NOON + end
        with Store(a.path, readonly=True) as full:
            expected = history._prepare_brief(a.path.parent, window(full, **kwargs))
            offset = 0
            if cut is not None:
                (offset,) = full.db.execute(
                    "SELECT batch FROM review_cuts WHERE visible_ms=?", (NOON + cut,)
                ).fetchone()
        with patch.object(
            ReviewReader, "history", autospec=True, side_effect=ReviewReader.history
        ) as read:
            actual = history.prepare(a.path.parent, **kwargs)
        self.assertEqual(read.call_args.kwargs.get("after_batch", 0), offset)
        self.assertEqual(actual, expected)
        return actual["brief"]

    def test_pending_request_then_approved_order_then_first_execution_on_boundary(self):
        a = self.a
        a.start(-10)
        a.answer(-10, "OPEN")
        a.session.close(NOON + 250)
        # Each event at an exclusive upper bound must appear in the next window only.
        pending = self.compare(-10, end=0, cut=None)
        self.assertEqual(pending["stats"]["decisions"], 0)
        approved = self.compare(0, end=100, cut=-10)
        self.assertEqual(approved["stats"]["approved"], 1)
        self.assertEqual(approved["rounds"], [])
        opened = self.compare(100, cut=0)
        self.assertEqual(opened["stats"]["decisions"], 0)
        (row,) = opened["rounds"]
        self.assertEqual(row["opened_ms"], NOON + 100)
        self.assertFalse(row["cross_window"])
        self.assertEqual(row["entry_why"], "验证执行")
        self.assertEqual(row["style_hash"], approved["style_hash"])

    def test_cut_retains_initial_stop_and_entry_volatility_after_tightening(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "paper.sqlite"
        volatility = "持有波幅USD 1h/2h/3h/4h高低差中位数=240/360/420/510(30个已收滚动窗口) ATR14 1h/4h=250/530"
        with Store(path, compact=True) as db:
            worker = Controlled(db)
            actor = LiveSession(db, worker, start_ms=NOON - 500, payload=payload("aggressive"))
            at = NOON - 500 - T
            with patch("fly.decision.market._holding_ranges", return_value=[volatility]):
                for tick in stream(mark(at), book(at)):
                    actor.add(tick)
                actor.pulse(NOON - 499)
            worker.answer("OPEN", plan=PLAN, basis_tf="8h", horizon_min=180, next_min=5)
            actor.pulse(NOON - 490)
            actor.pulse(NOON - 389)
            request = worker.requests[-1]
            worker.ready = Completion(
                "d-" + request["snapshot_hash"], "CANDIDATE", raw(dict(PROTECT, id=request["id"]))
            )
            actor.pulse(NOON - 380)
            actor.pulse(NOON - 379)
            self.assertEqual(actor.state.plan.stop, D("47800"))
            actor.add(next(stream(mark(NOON - T))))
            actor.close(NOON + 100)
            expected = window(db, preview=True, start_ms=NOON + 1)
        with ReviewReader(path) as reader:
            actual = window(reader, preview=True, start_ms=NOON + 1)
        self.assertEqual(actual, expected)
        packet = body(render(actual))
        card = dict(zip(packet["round_fields"].split(), packet["rounds"][0], strict=True))
        self.assertEqual(card["entry_context"], dict(
            first_px="48001", initial_stop="47500", basis_tf="8h", horizon_min=180, volatility=volatility, leverage=5,
            planned_btc="0.01000", entry_btc="0.01000", gross_to_stop_usd="5.01000", cap_usd="100.00",
            first_cap_usd="5000.00", first_used_pct="9.60", stress_used_pct="5.91",
        ))

    def test_resting_queue_and_split_fills_keep_one_entry(self):
        a = self.a
        a.start(-110)
        a.answer(-110, "OPEN", execution="ALO", limit_px="47999", rest_ttl_ms=180000)
        for item in stream(
            trade(NOON - T + 80, "a", "1.003"),
            trade(NOON - T + 140, "b", "0.007"),
        ):
            a.session.add(item)
        a.session.close(NOON + 250)
        partial = self.compare(80, end=140, cut=0)
        self.assertEqual(D(partial["stats"]["open_qty_btc"]), D("0.003"))
        completed = self.compare(140, cut=0)
        self.assertEqual(D(completed["stats"]["open_qty_btc"]), D("0.01"))
        (row,) = completed["rounds"]
        self.assertTrue(row["cross_window"])
        self.assertEqual(row["entry_command_id"], partial["rounds"][0]["entry_command_id"])
        self.assertEqual(row["add_count"], 0)

    def test_prior_opening_and_excursions_survive_a_distinct_pending_close(self):
        a = self.a
        a.start(-1000)
        a.answer(-1000, "OPEN")
        a.feed(0, 48300)
        self.assertIsNotNone(a.db.decision_checkpoint()["in_flight"])
        a.answer(0, "CLOSE", held=True)
        a.session.close(NOON + 250)
        held = self.compare(1, end=110, cut=0)
        self.assertIsNone(held["rounds"][0]["closed_ms"])
        closed = self.compare(1, cut=0)
        (row,) = closed["rounds"]
        self.assertEqual(row["entry_why"], "验证执行")
        self.assertEqual(row["invalid_if"], "买盘消失")
        self.assertEqual(row["exit_reason"], "AI_CLOSE")
        self.assertTrue(row["cross_window"])
        self.assertEqual(D(row["mfe_usd"]), D("2.99"))
        self.assertEqual(D(row["mae_usd"]), D("-0.01"))
        self.assertEqual(closed["stats"]["wins"], 1)

    def test_late_funding_updates_closed_round_only_after_receipt(self):
        a = self.a
        a.start(-1000)
        a.answer(-1000, "OPEN")
        a.feed(-110, 48300)
        a.answer(-110, "CLOSE", held=True)
        # At noon the round is already closed. A later projection changes its net.
        for item in stream(settlement(NOON - T + 200, NOON - T - 500)):
            a.session.add(item)
        a.session.close(NOON + 250)
        unpaid = self.compare(0, end=200, cut=-1000)
        paid = self.compare(0, cut=-1000)
        delta = D(paid["rounds"][0]["net_usd"]) - D(unpaid["rounds"][0]["net_usd"])
        self.assertEqual(delta, D("-0.048"))
        after = self.compare(200, cut=0)
        self.assertEqual(after["rounds"], [])
        self.assertEqual(after["stats"]["closed"], 0)
        self.assertEqual(D(after["stats"]["funding_usd"]), delta)
        self.assertEqual(D(after["stats"]["equity_change_usd"]), delta)

    def test_open_reader_cannot_mix_later_funding_with_its_earlier_checkpoint(self):
        a = self.a
        a.start(-1000)
        a.answer(-1000, "OPEN")
        a.feed(0, 48300)
        a.answer(0, "WAIT", held=True)
        before = window(a.db, start_ms=NOON + 1, preview=True)
        with ReviewReader(a.path) as pinned:
            for item in stream(settlement(NOON - T + 200, NOON - T - 500)):
                a.session.add(item)
            a.session.close(NOON + 250)
            self.assertLess(pinned.last_batch, a.db.last_batch)
            self.assertEqual(window(pinned, start_ms=NOON + 1, preview=True), before)
        after = self.compare(1, cut=0)
        self.assertEqual(D(before["stats"]["funding_usd"]), 0)
        self.assertEqual(D(after["stats"]["funding_usd"]), D("-0.048"))

    def test_restart_gap_belongs_to_real_resume_time_and_never_repeats_orphan(self):
        a = self.a
        a.start(-2000)
        a.start(0, resume=True)
        a.answer(0, "WAIT")
        a.session.close(NOON + 250)
        prior = self.compare(-2000, end=0, cut=None)
        resumed = self.compare(0, cut=-2000)
        later = self.compare(1, cut=0)
        self.assertEqual(prior["stats"]["interruptions"], 0)
        self.assertEqual(resumed["stats"]["interruptions"], 1)
        self.assertEqual(resumed["stats"]["rejected"], {"INTERRUPTED": 1})
        self.assertEqual(later["stats"]["interruptions"], 0)
        self.assertEqual(later["stats"]["rejected"], {})
        self.assertEqual(later["stats"]["wait_flat"], 1)

    def test_pruned_mark_preserves_peak_in_cross_window_review(self):
        a = self.a
        a.start(-1000)
        a.answer(-1000, "OPEN")
        # This isolated peak is the only removable batch in the prefix.
        for item in stream(mark(NOON - T - 750, "48400")):
            a.session.add(item)
        a.feed(0, 48300)
        a.answer(0, "WAIT", held=True)
        now = NOON + retention.AGE_MS + 250
        a.session.close(now)
        span = dict(start_ms=NOON + 1, end_ms=NOON + 100)
        expected = history._prepare_brief(a.path.parent, window(a.db, **span))
        self.assertEqual(D(expected["brief"]["rounds"][0]["mfe_usd"]), D("3.99"))
        retained = retention.maintain(
            a.path.parent,
            session=a.session.recorder.session,
            now_ms=now,
            confirmed_batch=a.db.last_batch,
        )
        self.assertEqual(retained["removed"], 1)
        self.assertEqual(retained["through_ms"], NOON)
        self.assertEqual(history.prepare(a.path.parent, **span), expected)
        with self.assertRaisesRegex(ValueError, "OUTSIDE_REPLAY_HISTORY"):
            history.prepare(a.path.parent, start_ms=NOON - 800, end_ms=NOON + 100)

    def test_corrupt_cut_is_rejected_but_never_used_for_trading_recovery(self):
        a = self.a
        a.start(-10)
        a.answer(-10, "OPEN")
        a.session.close(NOON + 250)
        a.db.db.execute("UPDATE review_cuts SET packed=x'00' WHERE visible_ms=?", (NOON,))
        with self.assertRaisesRegex(ValueError, "CORRUPT_REVIEW_CUT"):
            history.prepare(a.path.parent, start_ms=NOON + 1, preview=True)
        with Store(a.path, readonly=True) as full:
            self.assertTrue(full.verify())
            self.assertEqual(full.state.account.qty, D("0.01"))

    def test_corrupt_journal_after_cut_cannot_be_hidden_by_valid_snapshot(self):
        a = self.a
        a.start(-1000)
        a.answer(-1000, "OPEN")
        a.feed(0, 48300)
        a.answer(0, "CLOSE", held=True)
        a.session.close(NOON + 250)
        for table, reason in (
            ("inputs", "CORRUPT_INPUTS"),
            ("events", "CORRUPT_EVENTS"),
            ("decision_log", "CORRUPT_DECISION_LOG"),
        ):
            with self.subTest(table=table):
                sql = a.db.db
                row, payload = sql.execute(
                    f"SELECT rowid,payload FROM {table} WHERE batch="
                    "(SELECT id FROM batches WHERE recv_ms=?) LIMIT 1",
                    (NOON + 10,),
                ).fetchone()
                try:
                    sql.execute(f"UPDATE {table} SET payload='{{}}' WHERE rowid=?", (row,))
                    with self.assertRaisesRegex(ValueError, reason):
                        history.prepare(a.path.parent, start_ms=NOON + 1, preview=True)
                finally:
                    sql.execute(f"UPDATE {table} SET payload=? WHERE rowid=?", (payload, row))
        self.compare(1, cut=0)

    def test_index_unavailable_never_blocks_fill_or_legacy_review(self):
        a = self.a
        with patch("fly.review.cuts.capture", side_effect=ValueError("failed capture")):
            a.start(-10)
            a.answer(-10, "OPEN")
            a.session.close(NOON + 250)
        self.assertFalse(a.db.review_cuts)
        report = self.compare(1, cut=None)
        self.assertEqual(D(report["stats"]["open_qty_btc"]), D("0.01"))
