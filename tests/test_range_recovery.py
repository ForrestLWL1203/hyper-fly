"""Offline decision replay can resume exactly. A live outage invalidates queue evidence."""

from argparse import Namespace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fly.decision.__main__ import replay
from fly.market.journal import Archive
from fly.market.model import canonical
from fly.runtime.session import LiveSession
from fly.runtime.worker import Completion
from fly.store import Store
from fly.strategies import payload
from tests.market.test_paper import T, book, mark, stream, trade
from tests.market.test_wake import clock
from tests.test_decision_protocol import raw
from tests.test_execution_plan import PLAN, manage, replace
from tests.test_runtime_session import Controlled
from tests.test_session_lifecycle import answer


SPEC = dict(lo="49000", hi="49090", qty="0.006", count=3, execution="GTC", rest_ttl_ms=50_000)
NEW = dict(SPEC, lo="49300", hi="49350", mode="REPLACE", targets=["g2"])


def adjustment(**fields):
    return dict(kind="Answer", delay_ms=10, reply=manage(**fields)["reply"])


class RangeReplayTests(TestCase):
    def scenario(self, change, *observations, interrupt=None):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.args = Namespace(
            db=self.root / "archive.sqlite", script=self.root / "session.jsonl",
            style=None, tokenizer=None, max_input=None, news_db=None, wake_policy=None, session=True,
        )
        depth = book(0)
        depth[2]["asks"].append(["49500", "1"])
        # Cursors 3, 4 and 5 are after approval, after arrival, and before cancel ACK.
        rows = (mark(0), depth, clock(150), clock(250), clock(320), *observations,
                clock(350), clock(455), clock(600))
        with Archive(self.args.db, create=True) as archive:
            for row in stream(*rows):
                self.assertIsNone(archive.add(row)[0])
        # A scripted handover asks for a fresh decision without changing the book.
        script = [
            dict(kind="Init", payload=payload("aggressive")), dict(kind="Session"),
            answer("OPEN", plan=PLAN), adjustment(reduce=SPEC),
            dict(kind="Switch", offset_ms=300, model="mock"), change,
        ]
        if interrupt:
            script.extend([dict(kind="Switch", offset_ms=322, model="mock"), interrupt])
        self.args.script.write_text("".join(canonical(row) + "\n" for row in script), encoding="utf-8")

    def snapshot(self, name, through=None):
        args = self.args
        args.out, args.through = self.root / name, through
        args.resume = args.out.exists()
        replay(args)
        with Store(args.out / "paper.sqlite", readonly=True) as db:
            self.assertTrue(db.verify())
            return (db.state, list(db.history()), list(db.records()),
                    list(db.decision_log()), db.decision_checkpoint())

    def compare(self, *cuts):
        whole = self.snapshot("whole")
        with patch("fly.decision.ranges.expand", side_effect=AssertionError("rebound settled command")):
            for through in cuts:
                self.snapshot("split", through)
            resumed = self.snapshot("split")
            self.assertEqual(whole, resumed)
            # Reopening a completed cursor must not duplicate receipts or AI decisions.
            self.assertEqual(self.snapshot("split"), whole)
        return whole

    def test_tied_arrivals_keep_order_and_rounding_across_checkpoint(self):
        with patch.dict(SPEC, count=10, qty="0.00501"):
            self.scenario(adjustment(stop_mark_px="47600"))
        pending, *_ = self.snapshot("split", 3)
        self.assertEqual([o.status for o in pending.live()], ["PENDING"] * 10)
        s, *_ = self.compare(4, 5)
        self.assertEqual([o.accepted_seq for o in s.live()], list(range(2, 12)))
        self.assertEqual([o.qty for o in s.live()], [D("0.00051")] + [D("0.00050")] * 9)

    def test_group_replacement_persists_exact_legs_and_ignores_redelivery(self):
        self.scenario(adjustment(reduce=NEW))
        pending, *_ = self.snapshot("split", 3)
        self.assertEqual([o.status for o in pending.live()], ["PENDING"] * 3)
        resting, *_ = self.snapshot("split", 4)
        self.assertEqual([o.status for o in resting.live()], ["RESTING"] * 3)
        old = [o.order_id for o in resting.live()]
        waiting, history, _, logs, _ = self.snapshot("split", 5)
        self.assertEqual([o.status for o in waiting.live()], ["CANCEL_PENDING"] * 3)
        self.assertEqual(waiting.plan.stop, D("47500"))
        commands = [batch for batch in history if any(e.kind == "Command" for e in batch)]
        self.assertEqual(len(commands), 3)
        command = next(e.payload for e in commands[-1] if e.kind == "Command")
        self.assertEqual(waiting.plan.adjustment["command"], command)
        self.assertEqual(command["cancel"], old)
        self.assertEqual(command["reduce"], [
            dict(execution="GTC", qty="0.002", limit_px=px, rest_ttl_ms=50_000)
            for px in ["49300", "49325", "49350"]
        ])
        results = [row["result"] for _, row in logs if "result" in row]
        self.assertEqual([d["outcome"] for d in results], ["APPROVED"] * 3)
        self.assertEqual(results[1]["notes"]["ranges"], [
            dict(SPEC, v=1, mode="NEW", kind="REDUCE", targets=[])
        ])
        self.assertEqual(results[2]["notes"]["ranges"], [dict(NEW, v=1, kind="REDUCE", targets=old)])
        with Store(self.args.out / "paper.sqlite") as db:
            # Simulate a missing commit response. A duplicate group returns its
            # committed records without calling the session's staging callback.
            receipts = db.apply_group(commands[-1], stage=lambda *_: self.fail("duplicate group"))
            self.assertEqual([r["kind"] for r in receipts].count("PLAN_PENDING"), 1)
            self.assertEqual(list(db.decision_log()), logs)
            self.assertEqual(db.state, waiting)
        state, _, records, _, _ = self.compare(6, 7)
        self.assertIsNone(state.plan.adjustment)
        self.assertEqual([o.limit_px for o in state.live()], [49300, 49325, 49350])
        self.assertEqual(len(state.orders), 7)
        self.assertEqual([r["kind"] for r in records].count("PLAN_APPLIED"), 2)

    def test_fill_during_cancel_aborts_group_but_reprice_inherits_actual_remainder(self):
        fill = (330, "trade", dict(tid="slice", px="49001", side="BUY", qty="0.001"))
        for group in (True, False):
            with self.subTest(group=group):
                change = adjustment(reduce=NEW) if group else adjustment(replace=[replace()])
                self.scenario(change, fill, book(335))
                self.snapshot("split", 5)
                state, _, records, _, _ = self.compare(6, 7, 8)
                self.assertEqual(state.account.qty, D("0.009"))
                self.assertEqual(state.plan.stop, D("47500"))
                self.assertEqual(len(state.fills), 2)
                self.assertEqual(state.fills[-1]["role"], "maker")
                aborts = [r["reason"] for r in records if r["kind"] == "PLAN_ABORTED"]
                if group:
                    self.assertEqual(aborts, ["FILL_DURING_CANCEL"])
                    self.assertFalse(state.live())
                    self.assertEqual(len(state.orders), 4)
                else:
                    self.assertFalse(aborts)
                    (replacement,) = [o for o in state.live() if o.parent]
                    original = state.orders[replacement.parent]
                    self.assertEqual(replacement.intent_id, original.intent_id)
                    self.assertEqual(replacement.qty, original.canceled)
                    self.assertEqual(replacement.qty, D("0.001"))

    def test_immediate_reduction_or_stop_retires_unconfirmed_group(self):
        for stop in (False, True):
            with self.subTest(stop=stop):
                if stop:
                    self.scenario(adjustment(reduce=NEW), mark(330, "47400"), book(330, "47399", "47401"))
                else:
                    self.scenario(adjustment(reduce=NEW), clock(335),
                                  interrupt=answer("REDUCE", held=True, qty="0.005"))
                self.snapshot("split", 5)
                state, _, records, _, _ = self.compare(7 if stop else 6)
                self.assertEqual([r["reason"] for r in records if r["kind"] == "PLAN_ABORTED"],
                                 ["AUTH_REVOKED" if stop else "IMMEDIATE_REDUCE"])
                self.assertFalse(state.live())
                self.assertEqual(len(state.orders), 5)
                self.assertEqual(len(state.fills), 2)
                self.assertEqual(state.account.qty, D(0) if stop else D("0.005"))
                if stop:
                    self.assertEqual(state.rounds[0]["reason"], "STOP")
                else:
                    self.assertEqual(state.plan.stop, D("47500"))
                    self.assertIsNone(state.plan.adjustment)


class RangeRuntimeRecoveryTests(TestCase):
    """The paper worker is controlled locally. A cold start has no queue continuity."""

    def start(self, at):
        self.db = self.enterContext(Store(self.path, compact=True))
        self.worker = Controlled(self.db)
        self.actor = LiveSession(self.db, self.worker, start_ms=T + at, timeout_ms=75,
                                 payload=payload("aggressive"), resume=bool(at))
        for row in stream(trade(at, str(at), "0.001"), mark(at), book(at)):
            self.actor.add(row)
        self.actor.pulse(T + at + 1)

    def candidate(self, spec):
        frame = self.worker.requests[-1]
        reply = dict(manage(reduce=spec)["reply"], id=frame["id"])
        return Completion("d-" + frame["snapshot_hash"], "CANDIDATE", raw(reply))

    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "paper.sqlite"
        self.start(0)
        self.worker.answer("OPEN", plan=PLAN)
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 111)
        self.worker.ready = self.candidate(SPEC)
        self.actor.pulse(T + 120)
        self.actor.pulse(T + 230)
        self.assertEqual([o.status for o in self.db.state.live()], ["RESTING"] * 3)
        self.actor.alarm = (T + 300, "RECOVERY")
        self.actor.pulse(T + 301)
        self.ticket = self.actor.pending.ticket
        self.old = self.candidate(NEW)

    def manual_exit(self):
        state = self.db.state
        self.actor.control("close", T + 317, request=dict(
            action="MANUAL_CLOSE", account_version=state.version, plan_id=state.plan.plan_id,
        ))
        self.actor.pulse(T + 318)

    def check_flat(self):
        self.actor.pulse(T + 325)
        self.actor.pulse(T + 430)
        state = self.db.state
        self.assertFalse(state.live())
        self.assertFalse(state.account.qty)
        self.assertEqual([r["reason"] for r in state.rounds], ["MANUAL"])
        self.assertEqual(len(state.fills), 2)
        self.assertEqual(len(state.orders), 5)
        self.assertIn("回合已结束(人工退出)", self.worker.requests[-1]["messages"][-1]["content"])
        self.assertTrue(self.db.verify())

    def test_manual_close_fences_a_late_range_reply_and_notifies_next_decision(self):
        self.manual_exit()
        self.worker.ready = self.old
        self.check_flat()

    def test_manual_close_aborts_pending_group_before_its_cancel_receipts(self):
        self.worker.ready = self.old
        self.actor.pulse(T + 310)
        self.actor.pulse(T + 315)
        self.assertIsNotNone(self.db.state.plan.adjustment)
        self.manual_exit()
        self.check_flat()
        self.assertEqual([r["reason"] for r in self.db.records() if r["kind"] == "PLAN_ABORTED"],
                         ["MANUAL_CLOSE"])

    def test_timeout_and_late_response_leave_existing_group_untouched(self):
        original = self.db.state.live()
        self.actor.pulse(T + 380)
        self.worker.ready = self.old
        self.actor.pulse(T + 381)
        self.actor.pulse(T + 383)
        logs = [entry for _, entry in self.db.decision_log()]
        self.assertEqual([x["result"]["reason"] for x in logs if "result" in x],
                         ["OK", "OK", "REPLY_TIMEOUT"])
        self.assertEqual([x["late_request_id"] for x in logs if "late_request_id" in x],
                         [self.old.request_id])
        self.assertEqual(self.db.state.live(), original)
        self.assertIsNone(self.db.state.plan.adjustment)
        self.assertFalse(any(r["kind"] == "CANCEL_REQUEST" for r in self.db.records()))
        self.assertTrue(self.db.verify())

    def test_interrupted_reply_cannot_displace_a_new_ticket_or_duplicate_its_group(self):
        self.db.close()
        self.start(400)
        self.assertEqual(self.db.state.account.qty, D("0.01"))
        self.assertEqual(self.db.state.plan.stop, D("47500"))
        self.assertFalse(self.db.state.live())
        entry = [row["result"] for _, row in self.db.decision_log() if "result" in row][-1]
        self.assertEqual((entry["command_id"], entry["reason"]), (self.old.request_id, "INTERRUPTED"))
        ticket = self.actor.pending.ticket
        fresh = self.candidate(SPEC)
        self.assertNotEqual(fresh.request_id, self.old.request_id)
        gate = self.actor.recorder.gate
        with self.assertRaisesRegex(ValueError, "STALE_REQUEST"):
            gate.receive(self.ticket, self.old.choice, state=self.db.state,
                         market=self.actor.market.snapshot(T + 400))
        self.worker.ready = fresh
        self.actor.pulse(T + 420)
        self.actor.pulse(T + 540)
        with self.assertRaisesRegex(ValueError, "STALE_REQUEST"):
            gate.receive(ticket, fresh.choice, state=self.db.state, market=self.actor.market.snapshot(T + 540))
        self.assertEqual([o.command_id for o in self.db.state.live()], [fresh.request_id] * 3)
        self.assertEqual(len(self.db.state.fills), 1)
        self.assertTrue(self.db.verify())

    def test_gap_before_cancel_ack_retires_pending_rebuild_and_preserves_stop(self):
        self.worker.ready = self.old
        self.actor.pulse(T + 310)
        self.actor.pulse(T + 320)
        before = self.db.state
        self.assertEqual([o.status for o in before.live()], ["CANCEL_PENDING"] * 3)
        self.assertIsNotNone(before.plan.adjustment)
        self.db.close()
        self.start(400)
        self.actor.pulse(T + 500)
        after = self.db.state
        self.assertEqual((after.account, after.fills), (before.account, before.fills))
        self.assertEqual(after.plan.stop, before.plan.stop)
        self.assertIsNone(after.plan.adjustment)
        self.assertFalse(after.live())
        self.assertEqual(after.orders.keys(), before.orders.keys())
        aborts = [r for r in self.db.records() if r["kind"] == "PLAN_ABORTED"]
        self.assertEqual([(r["command_id"], r["reason"]) for r in aborts],
                         [(self.old.request_id, "AUTH_REVOKED")])
        self.assertTrue(self.db.verify())
