"""Wave evidence shares the plan clock, never the order lifecycle."""

from itertools import takewhile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

from fly.baseline.examples import T, _entry, _quote, _start, _wait, _wave_path
from fly.market.candles import HOUR
from fly.market.model import canonical
from fly.models import gateway
from fly.runtime.plan_session import PlanRun
from fly.runtime.session import LiveSession
from fly.runtime.worker import Completion
from fly.store import Store
from fly.strategies import payload
from tests.test_runtime_session import Controlled


def note(item, impact):
    return dict(ref=item["wave"]["packet"]["frames"]["1h"]["ref"], impact=impact,
                why="仅参考已收回撤，越过支撑则不再采信")


class RuntimeWaveTests(TestCase):
    def start(self, mode=None, *, short=False, resume=None, recent=None):
        if resume is None:
            root = Path(self.enterContext(TemporaryDirectory()))
            self.store = self.enterContext(Store(root / "paper.sqlite", compact=True))
        self.worker = Controlled(self.store)
        with patch("fly.runtime.continuation.uuid4", return_value=UUID(int=1)):
            self.actor = LiveSession(self.store, self.worker, start_ms=T + (resume or 0),
                                     resume=resume is not None, plan_mode=True,
                                     wave_mode=mode, payload=payload("aggressive"))
        if resume is None:
            for row in _start() if short else takewhile(lambda r: r["recv_ms"] == T, _wave_path()):
                if recent and row["kind"] == "seed":
                    row["payload"]["rows"] = row["payload"]["rows"][-recent:]
                self.actor.add(row)
            self.actor.pulse(T + 1)
            self.assertEqual(len(self.worker.requests), 1)
            return self.worker.requests[0]

    def finish(self, ms):
        self.actor.close(T + ms)
        self.assertTrue(self.store.verify())

    def answer(self, ms, proposal):
        item = self.worker.requests[-1]
        content = canonical(dict(id=item.get("proposal_id", item["id"]), **proposal))
        choice = dict(finish_reason="stop", message=dict(role="assistant", content=content))
        cid = gateway._validate(item)
        status, action = gateway._interpret(item, choice, {}, ms, ())
        self.assertEqual((status, action), ("CANDIDATE", proposal["action"]))
        self.worker.ready = Completion(cid, status, choice)
        self.actor.pulse(T + ms)
        self.actor.pulse(T + ms + 1)
        self.assertIn(self.actor.log["result"]["outcome"], ("ACCEPTED", "APPROVED"))

    def tick(self, ms, mark=49499):
        for row in _quote(ms, mark):
            self.actor.add(row)
        self.actor.pulse(T + ms + 1)

    def test_record_has_no_model_visible_difference_and_off_is_default(self):
        off = self.start()
        self.assertNotIn("wave", self.actor.log["frame"])
        self.assertIsNone(self.actor.plan_run.waves)
        self.finish(10)
        record = self.start("RECORD")
        self.assertNotIn("wave", record)
        for key in ("messages", "proposal_id", "message_hash", "actions", "market_id"):
            self.assertEqual(off[key], record[key], key)
        audit = self.actor.log["frame"]["wave"]
        self.assertEqual(audit["status"], "AVAILABLE")
        self.assertEqual(set(audit["packet"]["frames"]), {"1h", "4h"})
        self.answer(10, _wait(record))
        self.finish(20)

    def test_unknown_or_projection_failure_preserves_the_base_prompt(self):
        for short in (True, False):
            with self.subTest(short=short):
                off = self.start(short=short)
                self.finish(10)
                if short:
                    request = self.start("ASSIST", short=True)
                else:
                    with patch("fly.runtime.wave_input.packet", side_effect=ValueError("broken")), \
                            patch("fly.runtime.wave_input.diagnostics.failure") as warning:
                        request = self.start("ASSIST")
                        warning.assert_called_once()
                self.assertEqual(request["wave"]["status"], "UNKNOWN" if short else "ERROR")
                self.assertNotIn("packet", request["wave"])
                self.assertEqual(request["messages"], off["messages"])
                self.answer(10, _entry(request, True))
                self.assertNotIn("wave", self.actor.state.plan.mandate["context"])
                self.finish(20)

    def test_late_parent_window_produces_no_wake_or_rewrite_of_frozen_plan(self):
        item = self.start("ASSIST", recent=18)
        original = item["wave"]["packet"]
        self.assertEqual(list(original["frames"]), ["1h"])
        plan = dict(_entry(item, True), wave=note(item, "ENTRY"))
        plan.pop("trigger")
        self.answer(10, plan)
        self.actor.pulse(T + 1200)
        hold = self.worker.requests[-1]
        self.answer(1300, dict(_wait(hold), plan_state="unknown"))
        previous = self.actor.state.plan
        self.assertEqual(previous.validity, "unknown")
        late = next(_wave_path())
        late.update(recv_ms=T + 1350, exchange_ms=T + 1350)
        self.actor.add(late)
        self.tick(1400)
        run = self.actor.plan_run
        cut = self.actor.market.snapshot(T + 1400)
        now = run.waves.capture("ASSIST", self.actor.market, cut)["packet"]
        self.assertEqual(set(now["frames"]), {"1h", "4h"})
        self.assertGreater(now["frames"]["4h"]["confirmed_ms"], original["as_of_ms"])
        run.set_wave_mode("OFF")
        self.tick(1500)
        self.assertEqual(len(self.worker.requests), 2)
        current = self.actor.state.plan
        self.assertEqual(current.mandate["context"]["wave"], original)
        self.assertEqual(current.plan_id, previous.plan_id)
        self.assertEqual(current.stop, previous.stop)
        self.assertEqual(current.validity, "unknown")
        self.finish(1600)

    def test_enabling_after_authorization_does_not_supplement_an_old_position(self):
        item = self.start()
        proposal = _entry(item, True)
        proposal.pop("trigger")
        self.answer(10, proposal)
        self.actor.plan_run.set_wave_mode("ASSIST")
        self.actor.pulse(T + 1200)
        self.assertEqual(len(self.worker.requests), 2)
        hold = self.worker.requests[-1]
        self.assertNotIn("wave", hold)
        self.assertNotIn("wave_refs", hold["management"])
        self.assertNotIn("波浪", canonical(hold["messages"]))
        self.assertEqual(self.actor.log["frame"]["wave"]["mode"], "RECORD")
        self.finish(1300)

    def test_cited_wait_has_no_trade_trigger_and_clock_survives_restart(self):
        item = self.start("ASSIST")
        self.answer(10, dict(_wait(item), wave=note(item, "WAIT")))
        self.tick(500, 49419)
        self.assertIsNone(self.actor.state.plan)
        self.assertFalse(self.actor.state.orders)
        self.assertEqual(len(self.worker.requests), 1)
        self.finish(600)
        self.start(resume=700)
        self.assertEqual(self.actor.plan_run.clock.wave_mode, "ASSIST")
        self.tick(800, 49418)
        self.tick(HOUR // 2 - 1)
        self.assertFalse(self.worker.requests)
        self.tick(HOUR // 2)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertEqual(self.worker.requests[0]["wave"]["status"], "UNKNOWN")
        self.finish(HOUR // 2 + 3)

    def test_turn_off_during_preview_keeps_one_evidence_cut_and_original_trade(self):
        item = self.start("ASSIST")
        proposal = dict(_entry(item, True), wave=note(item, "ENTRY"))
        self.actor.plan_run.set_wave_mode("OFF")
        self.tick(5)
        self.answer(10, dict(proposal, action="PREVIEW"))
        supplement = self.worker.requests[-1]
        self.assertEqual(supplement["wave"], item["wave"])
        self.assertEqual(supplement["proposal_id"], item["proposal_id"])
        self.assertGreater(supplement["cut"]["market"], item["cut"]["market"])
        self.answer(20, proposal)
        self.tick(100, 49419)
        self.tick(170, 49418)
        self.actor.pulse(T + 1250)
        self.assertTrue(self.actor.state.account.qty)
        self.assertEqual(self.actor.state.plan.mandate["context"]["wave"], item["wave"]["packet"])
        self.assertEqual([c["attribution"]["purpose"] for c in self.worker.requests],
                         ["PLAN", "SUPPLEMENT", "HOLD"])
        hold = self.worker.requests[-1]
        self.assertNotIn("wave", hold)
        self.assertNotIn("wave_refs", hold["management"])
        self.answer(1300, _wait(hold))
        self.finish(1320)
        self.start(resume=1500)
        self.assertEqual(self.actor.plan_run.clock.wave_mode, "OFF")
        self.assertEqual(self.actor.state.plan.mandate["proposal"]["wave"], proposal["wave"])
        self.assertEqual(self.actor.state.plan.stop, 48300)
        self.finish(1520)

    def held(self, *, gap=False):
        item = self.start("ASSIST")
        proposal = dict(_entry(item, True), wave=note(item, "ENTRY"))
        proposal.pop("trigger")
        self.answer(10, proposal)
        if gap:
            self.actor.plan_run.waves.error = True
        self.actor.pulse(T + 1200)
        self.assertEqual(len(self.worker.requests), 2)
        hold = self.worker.requests[-1]
        self.assertEqual(hold["management"]["reason"], "ENTRY")
        self.assertIn(proposal["wave"]["why"], canonical(hold["messages"]))
        return item, hold

    def test_current_hold_reference_audited_separately_from_locked_plan(self):
        item, hold = self.held()
        ref = note(hold, "HOLD")
        self.assertNotEqual(ref["ref"], note(item, "ENTRY")["ref"])
        self.assertIn(ref["ref"], hold["management"]["wave_refs"])
        self.answer(1300, dict(_wait(hold), wave=ref))
        self.assertEqual(self.actor.log["result"]["notes"]["wave"], ref)
        self.assertNotIn("wave", self.actor.recorder._prior)
        self.assertEqual(self.actor.state.plan.mandate["proposal"]["wave"], note(item, "ENTRY"))
        self.finish(1320)

    def test_stale_annotation_even_after_gap_cannot_block_tighter_stop(self):
        for gap in (False, True):
            with self.subTest(gap=gap):
                item, hold = self.held(gap=gap)
                self.assertEqual(bool(hold["management"]["wave_refs"]), not gap)
                self.answer(1300, dict(action="PROTECT", why="收紧保护", plan_state="valid",
                                       stop_mark_px="49250", wave=note(item, "PROTECT")))
                self.assertEqual(self.actor.state.plan.stop, 49250)
                notes = self.actor.log["result"]["notes"]
                self.assertEqual(notes["wave_issue"], "WAVE_STALE_REF")
                self.assertNotIn("wave", notes)
                self.assertNotIn("wave_issue", self.actor.recorder._prior)
                self.finish(1320)

    def test_baselines_lock_the_mode(self):
        for group in "ABCD":
            run = PlanRun(offline=True)
            run.set_baseline(group)
            self.assertEqual(run.clock.wave_mode, "OFF" if group in "AB" else "ASSIST")
            with self.assertRaisesRegex(ValueError, "BASELINE_LOCKED"):
                run.set_wave_mode("RECORD")
        with self.assertRaisesRegex(ValueError, "INVALID_WAVE_MODE"):
            PlanRun(wave_mode="TRADE")
