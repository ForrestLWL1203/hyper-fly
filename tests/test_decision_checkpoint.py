"""Restart at committed batch boundaries, through the same JSON codec as paper."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fly.decision.recorder import Recorder
from fly.engine import step_group
from fly.market.core import Market
from fly.market.model import Policy, canonical
from fly.market.paper import simulate
from fly.market.reviews import STRATEGY_WATCH_METRICS, Watch
from fly.model import Event
from fly.replay import load_json
from fly.strategies import payload
from fly.wake import WakePolicy, WakeScheduler
from tests.market.test_core import book
from tests.market.test_paper import SCRIPT, book as paper_book, mark, stream
from tests.market.test_wake import clock
from tests.support import rows
from tests.test_decision_protocol import reply
from tests.test_order_wake import T, opening, trade


def restart(obj):
    data = obj.to_dict()
    saved = load_json(canonical(data))
    assert saved == data
    restored = type(obj).from_dict(saved)
    assert restored.to_dict() == data
    return restored


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.scheduler = WakeScheduler(WakePolicy(stall_ms=500, jump_merge_ms=200))
        self.state = None
        for event in opening():
            self.state, records = step_group(self.state, [event])
            self.assertIsNone(self.scheduler.observe(self.state, records))

    def tick(self, at, fill=None, **kwargs):
        seq = self.state.seq + 1
        kind, payload = ("Trade", trade(at, fill)) if fill else ("Clock", {})
        event = Event(f"tick{seq}", seq, T + at, kind, payload)
        self.state, records = step_group(self.state, [event])
        return self.scheduler.observe(self.state, records, **kwargs)

    def test_new_strategy_restore_discards_only_retired_watches_and_pending_hits(self):
        watch = Watch()
        conditions = [
            dict(id="w1", metric="cvd_1m", operator=">=", value="1"),
            dict(id="w2", metric="mark", operator=">=", value="49000"),
        ]
        watch.replace(dict(conditions=conditions), 1)
        watch.edge.active.update(w1=1, w2=1)
        self.scheduler.arm(T, next_min=15)
        hits = [dict(watch_id=c["id"], metric=c["metric"], reason="watch") for c in conditions]
        self.assertIsNone(self.tick(1, conditions=hits))
        saved = self.scheduler.to_dict()
        restored = Watch.from_dict(watch.to_dict(), allowed_metrics=STRATEGY_WATCH_METRICS)
        scheduler = WakeScheduler.from_dict(saved, allowed_metrics=STRATEGY_WATCH_METRICS)
        self.assertEqual(restored.conditions, conditions[1:])
        self.assertEqual(restored.edge.active, {"w2": 1})
        self.assertEqual(scheduler.to_dict()["conditions"], [["decision", hits[1]]])
        self.assertEqual(WakeScheduler.from_dict(saved).to_dict(), saved)

        saved["conditions"] = [["decision", hits[0]]]
        scheduler = WakeScheduler.from_dict(saved, allowed_metrics=STRATEGY_WATCH_METRICS)
        self.assertEqual(scheduler.next_due_ms, T + 900_000)

    def test_managed_restart_drops_legacy_alerts_without_losing_reservation_or_recovery(self):
        self.scheduler.arm(T, next_min=15)
        saved = self.scheduler.to_dict()
        saved.update(
            jump=[False, T], reference_only=True,
            shock=dict(plan_id="prior", at_ms=T, escalated=False),
            position_window=dict(plan_id="prior", qty="0.01", stop="47500", last_ms=T,
                                 peaks=[[T, "48000"]], active=True),
        )
        for strategy in ("aggressive", "conservative"):
            state, _ = step_group(None, [Event("init", 1, T, "Init", payload(strategy))])
            scheduler = WakeScheduler.from_dict(saved, allowed_metrics=STRATEGY_WATCH_METRICS)
            fresh = scheduler.to_dict()
            self.assertNotIn("shock", fresh)
            self.assertNotIn("position_window", fresh)
            self.assertIsNone(fresh["jump"])
            self.assertFalse(fresh["reference_only"])
            alerts = [dict(reason=reason, at_ms=T) for reason in
                      ("mid_10s_bps", "mid_1m_bps", "binance_shock", "POSITION_RISK")]
            self.assertIsNone(scheduler.observe(state, [], external=alerts))
            self.assertEqual(scheduler.next_due_ms, T + 900_000)
            wake = restart(scheduler).observe(state, [], external=[*alerts, dict(reason="RECOVERY", at_ms=T)])
            self.assertEqual(wake["reasons"], ["RECOVERY"])

    def test_partial_timer_external_edges_and_jump_dedup_survive_restart(self):
        self.scheduler.arm(T)
        self.assertIsNone(self.tick(100, "0.006"))
        self.scheduler = restart(self.scheduler)
        self.assertEqual(self.scheduler.next_due_ms, T + 600)
        news = dict(reason="NEWS", seq=1, recv_ms=T + 599)
        news2 = dict(news, seq=2)
        jump = dict(seq=9, reason="mid_10s_bps", observed="90")
        request = self.tick(600, hits=[jump], external=[news, dict(news), news2])
        self.assertTrue(request["urgent"])
        self.assertEqual(request["reasons"], ["ALO_STALLED", "mid_10s_bps", "NEWS"])
        self.assertEqual(request["observations"][-2:], [news, news2])
        self.scheduler = restart(self.scheduler)
        self.assertIsNone(self.scheduler.next_due_ms)
        self.assertIsNone(self.scheduler.observe(self.state, [], [jump], external=[news2, news]))
        self.assertIsNone(self.tick(610, hits=[dict(jump, seq=10)]))
        self.assertIsNone(self.tick(800, hits=[dict(jump, seq=10)]))
        self.assertEqual(self.tick(801, hits=[dict(jump, seq=11)])["reasons"], [jump["reason"]])
        self.assertEqual(self.tick(802, external=[news])["observations"], [news])

    def test_simultaneous_due_external_and_separate_watch_namespaces(self):
        self.scheduler.arm(T, next_min=3)
        first = dict(reason="watch", watch_id="w1", watch_seq=1, seq=2, observed="10")
        second = dict(first, seq=3, observed="12")
        self.assertIsNone(self.tick(10, hits=[second], conditions=[first]))
        self.scheduler = restart(self.scheduler)
        self.assertEqual(self.scheduler.next_due_ms, T + 180000)
        request = self.tick(180000, external=[dict(reason="NEWS")])
        self.assertEqual(request["reasons"], ["NEWS", "watch", "SCHEDULED"])
        self.assertEqual(request["observations"][1:3], [first, second])
        self.assertIsNone(restart(self.scheduler).next_due_ms)

    def test_cancel_confirmation_is_still_pending_after_restart(self):
        self.tick(100, "0.006")
        self.state, records = step_group(self.state, [Event.parse(rows("alo_cancel_stop")[7])])
        self.scheduler.arm(self.state.now, after_cancel="open")
        self.assertIsNone(self.scheduler.observe(self.state, records))
        self.scheduler = restart(self.scheduler)
        self.assertEqual(self.tick(500)["reasons"], ["ALO_CANCELED"])
        self.scheduler = restart(self.scheduler)
        self.assertIsNone(self.tick(501))

    def test_watch_keeps_active_edge_and_original_expiration(self):
        market, watch = Market(), Watch()
        market.step(book())
        cond = dict(metric="mid", operator="<=", value="50000", id="dip")
        watch.replace(dict(conditions=[cond], until_ms=market.now + 4), 7)
        self.assertEqual(watch.evaluate(market)[0]["watch_seq"], 7)
        restored = restart(watch)
        self.assertEqual(restored.evaluate(market), [])
        market.step(book(1, 50001))
        self.assertEqual(restored.evaluate(market), [])
        restored = restart(restored)
        market.step(book(2))
        self.assertEqual(restored.evaluate(market)[0]["watch_id"], "dip")
        self.assertFalse(restart(restored).enabled(market.now + 2))
        with self.assertRaises(ValueError):
            Watch.from_dict(dict(restored.to_dict(), active=["other"]))

    def test_future_receipts_and_bad_versions_fail_closed(self):
        self.scheduler.arm(T)
        before = self.scheduler.to_dict()
        with self.assertRaisesRegex(ValueError, "FUTURE_OBSERVATION"):
            self.scheduler.observe(self.state, [], external=[dict(reason="NEWS", recv_ms=T + 1)])
        self.assertEqual(self.scheduler.to_dict(), before)
        for patch in (dict(version=True), dict(cursor=-1), dict(jump=[True, T + 1])):
            with self.assertRaises(ValueError):
                WakeScheduler.from_dict(before | patch)
        with self.assertRaises(ValueError):
            Watch.from_dict(dict(Watch().to_dict(), version=2))

    def test_entry_references_validate_on_restore_and_accept_legacy_notes(self):
        recorder = Recorder(None)
        saved = recorder.to_dict()
        opening = dict(plan_id="entry", notes=dict(why="突破", invalid_if="回落"))
        saved["opening"] = opening
        recorder.restore(saved)
        self.assertEqual(recorder.to_dict(), saved)
        opening["notes"].update(basis_tf="4h", horizon_min=720)
        recorder.restore(load_json(canonical(saved)))
        self.assertEqual(recorder.to_dict(), saved)
        for change in (dict(horizon_min=True), dict(horizon_min=-1), dict(basis_tf="<private>")):
            bad = dict(saved, opening=dict(opening, notes=opening["notes"] | change))
            with self.assertRaisesRegex(ValueError, "^INVALID_OPENING$"):
                recorder.restore(bad)
            self.assertEqual(recorder.to_dict(), saved)

    def test_only_committed_memory_crosses_restart(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        init = load_json(SCRIPT.read_text().splitlines()[0])
        commands = [
            init,
            reply(10, "OPEN"),
            reply(300, held=True, why="继续观察"),
            reply(500, held=True, id="wrong"),
        ]
        path = root / "script.jsonl"
        path.write_text("".join(canonical(item) + "\n" for item in commands))
        frames = []
        rec = Recorder(lambda frame, result: frames.append(frame), session="book-A")
        simulate(
            stream(mark(0), paper_book(0), paper_book(250), paper_book(450), clock(900)),
            path,
            root / "paper.sqlite",
            policy=Policy(),
            recorder=rec,
        )
        ticket = rec.gate.issue(frames[-1])
        saved = load_json(canonical(rec.to_dict()))
        self.assertEqual(saved, rec.to_dict())
        self.assertEqual(saved["prior"]["why"], "继续观察")
        self.assertEqual(saved["opening"]["notes"]["invalid_if"], "买盘消失")
        self.assertEqual(saved["intercepted"][-1][-1], "WRONG_ID")
        self.assertLess(rec.previous.batch, rec.last_cut[0])
        rec.restore(saved)
        self.assertEqual(rec.gate.expire(ticket, now=0), "STALE_REQUEST")
        rec.resolve(
            frames[-1].facts["now"],
            dict(action="WAIT", command_id=ticket.command_id),
            {},
            True,
            batch=rec.last_cut[0] + 1,
        )
        self.assertEqual(rec.to_dict(), saved)
        other = Recorder(None, session="book-B")
        with self.assertRaisesRegex(ValueError, "SESSION_MISMATCH"):
            other.restore(saved)
        self.assertEqual(other.previous.batch, 0)
        saved["opening"]["notes"]["invalid_if"] = "修改副本"
        self.assertEqual(rec.to_dict()["opening"]["notes"]["invalid_if"], "买盘消失")
