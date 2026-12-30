"""Same-ms ordering and ledger safety with a controllable, single-slot model."""

from decimal import Decimal
import json
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from fly.decision.session import export
from fly.models.budget import Budget
from fly.models.catalog import load
from fly.news.store import Store as News
from fly.runtime.audit import audit
from fly.runtime.session import LiveSession
from fly.runtime.worker import Completion, Worker
from fly.store import Store
from tests.market.test_core import book as reference_book, gap as reference_gap
from tests.market.test_paper import SCRIPT, T, book, gap, mark, stream, trade
from tests.test_decision_protocol import raw, reply
from tests.test_model_adapters import reply as provider_reply


class Controlled:
    """An already-sent request may still deliver a candidate after supersede()."""

    def __init__(self, db):
        self.db = db
        self.requests = []
        self.cancelled = []
        self.ready = None
        self.busy = False
        self.closed = False

    def submit(self, item, *, deadline_ms):
        if self.busy or self.closed or self.db.db.in_transaction:
            raise AssertionError("unsafe submit")
        with self.db.db as connection:
            if not connection.execute(
                "SELECT 1 FROM decision_log WHERE batch=?", (item["cut"]["batch"],)
            ).fetchone():
                raise AssertionError("missing evidence")
        self.requests.append(item)
        self.busy = True
        return True

    def answer(self, action="WAIT", *, error=None, **fields):
        item = self.requests[-1]
        data = reply(0, action, **fields)["reply"]
        if data["id"] == "$snapshot":
            data["id"] = item["id"]
        self.ready = Completion(
            "d-" + item["snapshot_hash"], error or "CANDIDATE", None if error else raw(data)
        )

    def poll(self):
        done, self.ready = self.ready, None
        if done:
            self.busy = False
        return done

    def supersede(self, cid):
        self.cancelled.append(cid)

    def close(self):
        self.closed = True


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(Store(self.root / "paper.sqlite", compact=True))
        self.worker = Controlled(self.db)
        self.payload = json.loads(SCRIPT.read_text().splitlines()[0])["payload"] | {
            "execution_version": 2
        }

    def start(self, **opts):
        self.a = LiveSession(self.db, self.worker, start_ms=T, payload=self.payload, **opts)

    def seed(self):
        self.payload.update(position=dict(qty="0.01", entry_px="48000"))

    def feed(self, *rows):
        for row in stream(*rows):
            self.a.add(row)

    def pulse(self, t):
        self.a.pulse(T + t)

    def warm(self):
        self.feed(mark(0), book(0))
        self.pulse(1)

    def results(self):
        return [log["result"] for _, log in self.db.decision_log() if "result" in log]

    def finish(self, t):
        self.a.close(T + t)
        self.assertIsNone(self.a.pending)
        self.assertTrue(self.db.verify())
        export(self.db, self.root, trader="proactive")
        return json.loads((self.root / "decisions.json").read_text())

    def test_binance_fully_offline_hl_opens_fills_and_stops_independently(self):
        self.start()
        self.feed(reference_gap(0, "all", venue="binance"))
        self.warm()
        item = self.worker.requests[0]
        self.assertIn("OPEN", item["actions"])
        self.assertIn("Binance盘口断流", item["messages"][-1]["content"])
        self.worker.answer("OPEN")
        self.pulse(10)
        self.pulse(111)
        self.assertEqual(self.db.state.account.qty, Decimal("0.01"))
        self.feed(book(130, "47399", "47401"), mark(130, "47400"))
        self.pulse(240)
        self.assertFalse(self.db.state.account.qty)
        self.assertEqual([f["px"] for f in self.db.state.fills], [Decimal("48001"), Decimal("47399")])
        self.assertTrue(any(row["kind"] == "STOP_TRIGGERED" for row in self.db.records()))
        self.assertFalse(self.db.state.gaps)
        self.finish(250)

    def test_binance_reconnection_and_jump_do_not_preempt_hl_order_or_fake_fill(self):
        self.start()
        self.warm()
        self.feed(
            reference_book(5, 48000, "binance"),
            reference_gap(10, "book", venue="binance"),
            reference_gap(20, "book", False, venue="binance"),
            reference_book(21, 48000, "binance"),
        )
        self.worker.answer("OPEN", execution="ALO", limit_px="47999", rest_ttl_ms=180000)
        reason, hits = self.a.add(reference_book(100, 45000, "binance"))
        self.assertIsNone(reason)
        self.assertTrue(any(h["reason"] == "mid_10s_bps" for h in hits))
        self.pulse(201)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertEqual(self.results()[0]["outcome"], "APPROVED")
        self.feed(
            (*trade(210, "foreign", "4", px="45000"), "binance"),
            (*mark(211, "45000"), "binance"),
            reference_gap(220, "all", venue="binance"),
        )
        self.pulse(221)
        self.assertFalse(self.db.state.fills)
        self.assertTrue(self.db.state.live())
        self.assertFalse(self.db.state.gaps)
        self.assertEqual(self.db.state.mark, Decimal("48000"))
        self.feed(trade(230, "native", "2", px="47999"))
        self.pulse(231)
        self.assertEqual(self.db.state.account.qty, Decimal("0.01"))
        self.finish(250)

    def test_binance_never_replaces_hl_authorization(self):
        self.start()
        self.feed(reference_book(0, 48000, "binance"), (*mark(0), "binance"), gap(1, "book"), mark(1))
        self.pulse(20)
        self.assertFalse(self.worker.requests)
        self.feed(gap(21, "book", False), book(22))
        self.pulse(23)
        self.assertEqual(len(self.worker.requests), 1)
        self.worker.answer("OPEN")
        self.feed(gap(30, "book"), reference_book(30, 48000, "binance"))
        self.pulse(31)
        self.assertEqual(self.results()[0]["reason"], "STALE_REQUEST")
        self.assertFalse(self.db.state.orders)
        self.finish(40)

    def test_cold_start_and_filtered_flat_journal(self):
        self.start()
        self.feed(book(0))
        self.pulse(10)
        self.assertFalse(self.worker.requests)
        self.feed(mark(20))
        self.pulse(21)
        self.assertEqual(self.worker.requests[0]["cut"]["market"], 2)
        self.worker.answer()
        self.pulse(30)
        for i in range(31, 531):
            self.feed(book(i), mark(i))
        report = self.finish(540)
        self.assertEqual(report["decisions"][0]["outcome"], "ACCEPTED")
        self.assertEqual(report["previous"]["market"], 2)
        self.assertEqual(self.a.feed.cursor, 1002)
        self.assertLessEqual(self.db.last_batch, 5)
        self.assertEqual(self.db.state.book.book_id, "b-530")
        self.assertEqual(self.db.state.mark_ms, T + 530)

    def test_ioc_timer_fills_without_new_quote_then_stop_wins_over_reply(self):
        self.start()
        self.warm()
        self.worker.answer("OPEN")
        self.pulse(10)
        self.pulse(110)
        self.assertFalse(self.db.state.account.qty)
        self.pulse(111)
        self.assertEqual(self.db.state.account.qty, Decimal("0.01"))
        self.assertEqual(self.db.state.plan.stop, Decimal("47501"))
        self.a.alarm = (T + 140, "RECOVERY")
        self.feed(book(121))
        self.pulse(141)
        self.assertEqual(len(self.worker.requests), 2)
        self.worker.answer("CLOSE", held=True)
        self.pulse(150)
        self.feed(mark(150, "47400"))
        self.pulse(151)
        self.assertEqual(self.results()[-1]["reason"], "STALE_REQUEST")
        self.feed(book(200, "47399", "47401"), book(251, "47399", "47401"))
        r = self.finish(400)
        self.assertFalse(self.db.state.account.qty)
        self.assertEqual(len(self.db.state.fills), 2)
        self.assertTrue(any(row["kind"] == "STOP_TRIGGERED" for row in self.db.records()))
        self.assertFalse(any(row["action"] == "CLOSE" for row in r["decisions"]))

    def test_slow_response_does_not_delay_guard_or_revive_position(self):
        self.seed()
        self.start()
        self.warm()
        self.feed(mark(40, "47400"), book(50, "47399", "47401"))
        self.pulse(200)
        self.assertTrue(self.worker.busy)
        self.assertFalse(self.db.state.account.qty)
        self.assertEqual(len(self.worker.cancelled), 1)
        self.worker.answer("CLOSE", held=True)
        self.pulse(220)
        self.feed(book(220, "47399", "47401"))
        self.pulse(221)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertFalse(self.worker.requests[-1]["held"])
        self.assertNotEqual(self.worker.requests[0]["id"], self.worker.requests[-1]["id"])
        self.assertEqual(self.a.recorder.previous.batch, 0)
        r = self.finish(250)
        self.assertEqual([x["reason"] for x in r["decisions"]], ["STALE_REQUEST", "INTERRUPTED"])
        self.assertEqual(len(self.db.state.fills), 1)

    def test_alo_partial_fill_invalidates_pending_cancel(self):
        self.start()
        self.feed(mark(0), book(0, buy_qty="0.002"))
        self.pulse(1)
        self.worker.answer("OPEN", execution="ALO", limit_px="47999", rest_ttl_ms=180000)
        self.pulse(10)
        self.pulse(150)
        self.a.alarm = (T + 180, "RECOVERY")
        self.pulse(190)
        self.worker.answer("CANCEL", order_id="o1")
        self.feed(trade(200, "a", "0.004"))
        self.pulse(201)
        self.assertEqual(self.results()[-1]["reason"], "STALE_REQUEST")
        self.assertEqual(self.db.state.account.qty, Decimal("0.002"))
        self.feed(book(210), trade(220, "b", "0.003"))
        self.finish(250)
        self.assertEqual(self.db.state.account.qty, Decimal("0.005"))
        self.assertEqual(len(self.db.state.orders), 1)

    def test_admission_checks_real_reply_id_and_shutdown_discards_uncommitted_reply(self):
        self.start()
        self.warm()
        self.worker.answer("OPEN", id="aaaaaaaaaaaa")
        self.pulse(2)
        self.pulse(3)
        self.assertEqual(self.results()[-1]["reason"], "WRONG_ID")
        self.a.alarm = (T + 4, "RECOVERY")
        self.pulse(5)
        self.worker.answer("OPEN", ttl_ms=500)
        self.pulse(504)
        r = self.finish(505)
        self.assertEqual(r["decisions"][-1]["reason"], "INTERRUPTED")
        self.assertFalse(self.db.state.orders)

    def test_expiry_boundary_rejected_before_execution(self):
        self.start()
        self.warm()
        self.worker.answer("OPEN", ttl_ms=500)
        self.pulse(500)
        self.pulse(501)
        self.assertEqual(self.results()[0]["reason"], "EXPIRED")
        self.assertFalse(self.db.state.orders)

    def test_execution_price_consumed_between_request_and_order(self):
        self.start()
        self.warm()
        self.feed(trade(60, "sweep", "1"))
        self.worker.answer("OPEN")
        self.pulse(70)
        self.pulse(71)
        self.assertEqual(self.results()[0]["reason"], "STALE_EXECUTION")
        self.assertFalse(self.db.state.orders)
        self.feed(book(80))
        self.pulse(81)
        self.assertEqual(len(self.worker.requests), 2)
        self.finish(82)

    def test_disconnect_in_same_ms_even_if_restored(self):
        self.start()
        self.warm()
        self.worker.answer("OPEN")
        self.pulse(100)
        self.feed(gap(100, "book"), gap(100, "book", False), book(100))
        self.pulse(101)
        self.assertEqual(self.results()[0]["reason"], "STALE_REQUEST")
        self.finish(102)
        self.assertFalse(self.db.state.orders)

    def test_silent_staleness_then_recovery_cannot_restore_old_authority(self):
        self.start()
        self.warm()
        self.pulse(3502)
        self.assertEqual(self.results()[0]["reason"], "STALE_REQUEST")
        self.assertEqual(len(self.worker.cancelled), 1)
        self.feed(book(3600), mark(3600))
        self.worker.answer("OPEN")
        self.pulse(3601)
        self.pulse(3602)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertFalse(self.db.state.orders)
        self.finish(3800)

    def test_busy_through_retry_preserves_retry_limit(self):
        self.start(timeout_ms=30)
        self.warm()
        for t in [1040, 3080]:
            self.pulse(t)
            self.worker.answer()
            self.pulse(t + 1)
            self.pulse(t + 2)
        self.pulse(3200)
        self.assertEqual(self.a.alarm[1], "RECOVERY")
        r = self.finish(3210)
        self.assertEqual([x["attempt"] for x in r["decisions"]], [0, 1, 2])
        self.assertEqual(r["budget"]["timeouts"], 3)
        audit_report = audit(self.root)
        events = audit_report["timeline"]
        self.assertEqual([r["reason"] for r in events if r["kind"] == "deferred"], ["WORKER_BUSY"] * 2)
        self.assertEqual([r["triggers"] for r in events[1:]], [["RETRY"]] * 4)
        self.assertEqual(audit_report["budget"]["mode"], "mock")
        self.assertEqual(audit_report["combined"]["net_usd"], 0)

    def test_slow_event_loop_cannot_backdate_reply_or_revive_expired_order(self):
        clock = [T]
        self.start(clock=lambda: clock[0])
        self.warm()
        self.worker.answer("OPEN", ttl_ms=500)
        clock[0] = T + 450
        self.pulse(300)
        self.pulse(450)
        self.assertFalse(self.results())
        clock[0] = T + 601
        self.pulse(601)
        result = self.results()[0]
        self.assertEqual(result["response_ms"], T + 450)
        self.assertEqual(result["reason"], "EXPIRED")
        self.assertFalse(self.db.state.orders)

    def test_no_pending_delivery_after_rollback_of_cancellation(self):
        self.start()
        self.warm()
        self.feed(gap(40, "book"))
        with patch.object(self.db, "_stage_decisions", side_effect=RuntimeError("commit failure")):
            with self.assertRaises(RuntimeError):
                self.pulse(41)
        self.assertEqual(self.worker.cancelled, ["d-" + self.worker.requests[0]["snapshot_hash"]])
        self.assertEqual(self.results(), [])
        self.a.abort()

    def test_market_buffers_cannot_mutate_after_emit(self):
        self.start()
        r = next(stream(book(0)))
        self.a.add(r)
        r["payload"]["bids"][0][1] = "0"
        self.feed(mark(0))
        self.pulse(1)
        self.assertEqual(self.db.state.book.bids[0][1], Decimal("1"))
        self.finish(100)

    def test_deadline_wins_and_retry_never_queues_behind_late_call(self):
        self.start(timeout_ms=500)
        self.warm()
        self.pulse(1600)
        self.assertTrue(self.worker.busy)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertEqual(self.results()[0]["reason"], "REPLY_TIMEOUT")
        self.worker.answer("OPEN")
        self.pulse(1650)
        self.pulse(1651)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.worker.requests[1]["cut"]["market"], 2)
        self.assertFalse(self.db.state.orders)
        r = self.finish(1660)
        self.assertEqual(r["budget"]["timeouts"], 1)
        self.assertTrue(self.worker.closed)

    def test_retired_story_does_not_invalidate_a_valid_reply(self):
        path = self.root / "news.sqlite"
        w = self.enterContext(News(path, create=True))
        reader = self.enterContext(News(path, readonly=True))
        self.start(news=reader)
        self.warm()
        w.record(
            dict(
                receipt_id="n1",
                recv_ms=T + 30,
                source="reuters",
                kind="story",
                payload=dict(uid="wire", published_ms=T + 30, text="US attacks Cuba"),
            )
        )
        self.worker.answer("OPEN")
        self.pulse(31)
        self.pulse(32)
        self.assertFalse(reader.db.in_transaction)
        self.assertEqual(self.results()[0]["outcome"], "APPROVED")
        self.assertEqual(len(self.worker.requests), 1)
        self.assertEqual(self.worker.requests[-1]["cut"]["news"], 0)
        r = self.finish(150)
        self.assertNotIn("NEWS_URGENT", r["wakeups"][-1]["reasons"])
        self.assertEqual(self.db.state.account.qty, Decimal("0.01"))

    def test_busy_archive_does_not_block_decision_or_stop(self):
        path = self.root / "news.sqlite"
        self.enterContext(News(path, create=True))
        reader = self.enterContext(News(path, readonly=True))
        self.seed()
        self.start(news=reader)
        self.warm()
        self.worker.answer("WAIT", held=True)
        busy = sqlite3.OperationalError("database busy")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        with patch.object(reader, "last", side_effect=busy) as last:
            self.pulse(30)
            self.pulse(31)
            self.assertEqual(self.results()[0]["outcome"], "ACCEPTED")
            self.feed(mark(60, "47400"), book(70, "47399", "47401"))
            self.pulse(210)
            self.assertFalse(self.db.state.account.qty)
        self.feed(book(305, "47399", "47401"))
        self.pulse(310)
        last.assert_not_called()
        self.assertEqual(self.db.state.rounds[-1]["reason"], "STOP")
        self.finish(320)

    def test_archive_busy_does_not_delay_scheduled_wake(self):
        path = self.root / "news.sqlite"
        self.enterContext(News(path, create=True))
        reader = self.enterContext(News(path, readonly=True))
        self.start(news=reader)
        self.warm()
        self.worker.answer("WAIT")
        self.pulse(10)
        self.pulse(11)
        prior = self.a.recorder.previous
        self.a.alarm = (T + 30, "RECOVERY")
        busy = sqlite3.OperationalError("busy")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        with patch.object(reader, "facts", side_effect=busy) as facts:
            self.pulse(31)
        self.assertFalse(self.a.failed)
        self.assertFalse(reader.db.in_transaction)
        facts.assert_not_called()
        self.assertEqual(self.a.recorder.previous, prior)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertNotIn("deferred_reason", list(self.db.decision_log())[-1][-1])
        self.feed(book(305))
        self.pulse(310)
        self.assertEqual(len(self.worker.requests), 2)
        self.finish(320)

    def test_fresh_story_never_reaches_prompt_or_wake(self):
        path = self.root / "news.sqlite"
        writer = self.enterContext(News(path, create=True))
        reader = self.enterContext(News(path, readonly=True))
        self.start(news=reader)
        self.warm()
        self.worker.answer()
        self.pulse(10)
        self.pulse(11)
        writer.record(
            dict(
                receipt_id="wire",
                recv_ms=T + 20,
                source="reuters",
                kind="story",
                payload=dict(uid="wire", published_ms=T + 20, text="US attacks Cuba"),
            )
        )
        self.a.alarm = (T + 30, "RECOVERY")
        self.pulse(31)
        self.assertEqual(self.worker.requests[-1]["cut"]["news"], 0)
        self.assertEqual(list(self.db.decision_log())[-1][1]["wake"]["reasons"], ["RECOVERY"])
        self.assertNotIn("军事袭击", str(self.worker.requests[-1]))
        self.worker.answer()
        self.pulse(40)
        self.pulse(300)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.results()[-1]["outcome"], "ACCEPTED")
        self.finish(350)

    def test_budget_denial_does_not_stop_protection(self):
        self.seed()
        self.start()
        self.warm()
        self.worker.answer(error="BUDGET_EXHAUSTED")
        self.pulse(20)
        self.pulse(21)
        self.assertEqual(self.a.alarm, (T + 20 + 300000, "RECOVERY"))
        self.assertEqual(self.a.paused_until, 0)
        self.feed(book(30, "47399", "47401"), mark(30, "47400"))
        self.pulse(200)
        # The stop still executes and its wake can reach the next model.
        self.assertEqual(len(self.worker.requests), 2)
        self.assertNotEqual(self.worker.requests[0]["id"], self.worker.requests[1]["id"])
        self.assertFalse(self.db.state.account.qty)
        self.finish(230)

    def test_failed_commit_never_calls_worker_or_reuses_actor(self):
        self.start()
        self.feed(book(0), mark(0))
        with patch.object(self.db, "_stage_decisions", side_effect=RuntimeError("commit failure")):
            with self.assertRaises(RuntimeError):
                self.pulse(10)
        self.assertFalse(self.worker.requests)
        self.assertIsNone(self.db.state)
        with self.assertRaisesRegex(ValueError, "SESSION_CLOSED"):
            self.pulse(20)
        self.a.abort()

    def test_budget_and_actual_background_adapter_with_late_billed_reply(self):
        self.seed()
        billing = self.root / "costs.sqlite"
        self.enterContext(patch("fly.models.gateway.utc_ms", return_value=T))
        self.enterContext(patch.dict(os.environ, {"DEEPSEEK_API_KEY": "placeholder-only"}))
        reached, release = Event(), Event()

        def transport(*args, **kw):
            reached.set()
            if not release.wait(5):
                raise RuntimeError("timeout")
            return "OK", provider_reply(
                "deepseek", dict(reply(0, "CLOSE", held=True)["reply"], id=snapshot)
            )

        post = self.enterContext(patch("fly.models.transport.post", side_effect=transport))
        self.worker = Worker(load()[1]["deepseek"], billing, daily_limit="1")
        self.addCleanup(self.worker.close)
        self.addCleanup(release.set)
        self.start(model="deepseek")
        self.warm()
        snapshot = self.a.pending.ticket.snapshot_id[:12]
        self.assertTrue(reached.wait(3))
        self.feed(mark(30, "47400"), book(50, "47399", "47401"))
        self.pulse(210)
        self.assertFalse(self.db.state.account.qty)
        self.assertTrue(self.worker.busy)
        release.set()
        self.a.close(T + 300)
        self.assertTrue(self.db.verify())
        post.assert_called_once()
        with Budget(billing) as costs:
            export(self.db, self.root, trader="proactive", costs=costs)
        r = json.loads((self.root / "decisions.json").read_text())
        self.assertEqual(r["decisions"][0]["reason"], "STALE_REQUEST")
        self.assertEqual(r["decisions"][0]["billing_status"], "CANDIDATE")
        self.assertEqual(r["budget"]["billed"], 1)
        self.assertTrue(r["decisions"][0]["usage"]["input_tokens"])
        self.assertEqual(len(self.db.state.fills), 1)
