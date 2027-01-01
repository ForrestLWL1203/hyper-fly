"""Wake attribution is a read projection of committed evidence only."""

from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from fly.dashboard import mapper
from fly.dashboard.decision_index import DecisionIndex
from fly.dashboard.decisions import _deferred_wake, _display_wake, _wake_detail, collect
from tests.market.test_paper import T, book, mark, trade
from tests.test_entry_attention import _EntrySession, legacy_price_reviews


class HistoricalWakeTests(_EntrySession):
    strategy = "aggressive"

    @legacy_price_reviews
    def test_quote_delay_attributed_across_refresh_without_rewriting_the_ledger(self):
        index = DecisionIndex()
        out = Path(self.db.db.execute("PRAGMA database_list").fetchone()[2]).parent
        self.feed(mark(0), book(0), trade(0, "seed", "0.01", "48000"))
        self.actor.pulse(T + 1)
        self.worker.answer(next_min=60, watch=[
            dict(metric="price", operator="<=", value="47500", direction="SHORT", check="depth")
        ])
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        self.feed(mark(30, "47499"), book(30, "47499", "47501"), trade(30, "bid", "0.01", "47499"))
        # Emulate the earlier engine which dispatched before book readiness.
        with patch("fly.wake.scheduler._idle_status", return_value="ready"):
            self.actor.pulse(T + 31)
        self.assertEqual(self.actor.log["deferred_reason"], "MARKET_NOT_ALIGNED")
        index.refresh(self.db.db, self.db.decision_checkpoint(), out)

        # Reproduce the old engine's generic recovery on the next aligned book.
        self.actor._quote_wake = None
        self.feed(mark(50, "48005"), book(50, "48004", "48006"))
        capture = self.actor._capture

        def historical_capture(request):
            ticket = capture(request)
            self.actor.log.pop("trade_flow", None)
            return ticket

        with patch.object(self.actor, "_capture", historical_capture):
            self.actor.pulse(T + 51)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["RECOVERY"])
        index.refresh(self.db.db, self.db.decision_checkpoint(), out)
        self.worker.answer(next_min=60, watch=[
            dict(metric="mark", operator=">=", value="48500", direction="LONG", check="flow")
        ])
        self.actor.pulse(T + 60)
        self.actor.pulse(T + 61)
        cp = self.db.decision_checkpoint()
        before = self.db.db.total_changes
        queries = []
        self.db.db.set_trace_callback(queries.append)
        try:
            index.refresh(self.db.db, cp, out)
            row = mapper.decisions(index.page(), index)["rows"][0]
            self.assertEqual(row["trigger"], "条件触发")
            self.assertNotIn("result", row)
            self.assertNotIn("47499", str(row))
            result = mapper.decision(index.detail(row["id"]), {})["result"]
        finally:
            self.db.db.set_trace_callback(None)
        self.assertEqual(len(queries), 2, queries)
        self.assertIn("候选空 成交价≤$47500，实际 $47499，需核对盘口深度", result)
        self.assertIn("候选多 标记价≥$48500（单次触价），需核对主动成交", result)
        old = collect(self.db, cp, out)["decisions"][0]
        self.assertEqual(old["trigger"], "条件触发")
        self.assertIn("实际 $47499", old["detail"])
        cold = DecisionIndex()
        cold.refresh(self.db.db, cp, out)
        self.assertEqual(index.detail(row["id"]), cold.detail(row["id"]))
        self.assertEqual(self.db.db.total_changes, before)
        self.actor.close(T + 62)
        self.assertTrue(self.db.verify())


class WakeEvidenceTests(TestCase):
    def test_only_adjacent_unmixed_recovery_matches(self):
        version = dict(account_version=0, config_version=1)
        wake = dict(**version, reasons=["RECOVERY"], observations=[dict(reason="RECOVERY")], at_ms=T)
        entry = dict(wake=wake, frame=version)
        for reasons, expected in ((["watch"], "条件触发"), (["SCHEDULED"], "定时唤醒"),
                                  (["watch", "SCHEDULED"], "条件触发、定时唤醒")):
            delayed = dict(**version, reasons=reasons, at_ms=T - 5,
                           observations=[dict(reason=r) for r in reasons])
            log = dict(deferred=delayed, deferred_reason="MARKET_NOT_ALIGNED")
            prior = _deferred_wake(2, log)
            self.assertEqual(_display_wake(3, entry, prior)[0], expected)
            self.assertEqual(_display_wake(4, entry, prior)[0], "恢复复核")
            for other in (
                dict(entry, transition={}), dict(entry, result={}),
                dict(entry, wake=dict(wake, account_version=1)),
                dict(entry, frame=dict(version, config_version=2)),
                dict(entry, wake=dict(wake, at_ms=T - 6)),
            ):
                self.assertEqual(_display_wake(3, other, prior)[0], "恢复复核")
            self.assertIsNone(_deferred_wake(2, dict(log, deferred_reason="WORKER_BUSY")))
            self.assertIsNone(_deferred_wake(2, dict(log, result={})))

    def test_confirmations_show_only_verified_price_fields_and_accepted_idle_watches(self):
        hit = dict(reason="watch", metric="price", venue="hl", operator="<=", threshold="49060",
                   observed="49059.500000", path=["49100", "49060"], direction="LONG")
        wake = dict(reasons=["watch"], observations=[hit])
        trigger, touch = _display_wake(1, dict(wake=wake, frame={}), None)
        self.assertEqual(trigger, "条件触发")
        self.assertIn("候选多 成交价≥$49100 → ≤$49060，实际 $49059.5", touch)
        watch = dict(metric="price", operator="<=", value="49000", then=["49050", "49000"],
                     direction="SHORT")
        result = dict(action="WAIT", outcome="ACCEPTED", watch=[watch])
        self.assertIn("候选空 成交价≤$49000 → ≥$49050 → ≤$49000（按序确认）",
                      _wake_detail(touch, True, result))
        self.assertEqual(_wake_detail(touch, False, result), touch)
        self.assertEqual(_wake_detail(touch, True, dict(result, action="OPEN")), touch)
        self.assertEqual(_wake_detail(touch, True, dict(result, outcome="REJECTED")), touch)
        result["watch"] = [dict(watch, value="private"), dict(watch, then=["private"]),
                           dict(watch, direction="private"), watch, watch]
        text = _wake_detail(touch, True, result)
        self.assertNotIn("private", text)
        self.assertEqual(text.count("按序确认"), 2)
