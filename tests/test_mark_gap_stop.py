"""A failed mark stream must not leave a paper position indefinitely unprotected."""

from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.decision.ledger import project
from fly.engine import step
from fly.model import Event
from fly.store import Store, _pack, _unpack
from fly.strategies import payload
from tests.market.test_paper import T, book as depth, line
from tests.test_conditional_engine import book, tick
from tests.test_decision_order_plan import V9_PLAN as PLAN
from tests.test_entry_attention import _EntrySession


def crossed(at, short=False, depth="1"):
    quote = book(at, 48999, 49001) if short else book(at, 44999, 45001)
    quote[1]["asks" if short else "bids"][0][1] = depth
    return quote


def initial(short=False, policy=8):
    cmd = dict(
        command_id="entry", decision_id="dec", account_version=0,
        config_version=1, snapshot_id="s", valid_until_ms=5000, action="OPEN", execution="IOC",
        position_policy=policy, complete_entry=True, leverage=2, qty="0.01",
        plan=dict(PLAN, stop_mark_px="48500" if short else "47500"),
        direction="SHORT" if short else "LONG", limit_px="47999" if short else "48001",
    )
    return [(1000, ("Init", payload("aggressive")), ("Mark", {"mark": "48000"}), book(1000)),
            (1010, ("Command", cmd)), (1110,), (4000, book(4000)), (4501,)]


class MarkGapStopTests(TestCase):
    def opened(self, short=False):
        state = None
        for when, *events in initial(short):
            state, records = tick(state, when, *events)
        self.assertEqual(state.gaps, {"Mark"})
        self.assertEqual(sum(r["kind"] == "MARK_GAP_PROTECTION" for r in records), 1)
        return state

    def test_sustained_breach_uses_real_depth_both_sides_survives_partial_and_recovery(self):
        for short in (False, True):
            s = self.opened(short)
            for when in (5000, 6000):
                s, _ = tick(s, when, crossed(when, short))
                self.assertFalse(s.plan.exit_reason)
            s, rows = tick(_unpack(_pack(s)), 7000, crossed(7000, short, "0.003"))
            event, = [r for r in rows if r["kind"] == "MARK_GAP_STOP"]
            self.assertEqual((event["book_ms"], event["best_px"]), (7000, 49001 if short else 44999))
            self.assertNotIn("mark", event)
            self.assertIn("标记价缺失，HL盘口", " ".join(project(s, rows)["changes"]))
            self.assertEqual((s.plan.exit_reason, s.mark, s.plan.trigger_mark), ("STOP", 48000, None))
            s, _ = tick(s, 7100)
            self.assertEqual(abs(s.account.qty), D("0.007"))
            self.assertEqual(s.fills[-1]["px"], event["best_px"])
            self.assertFalse(s.orders[s.fills[-1]["order_id"]].reference_px)
            s, _ = tick(s, 7200, ("Mark", {"mark": "48000"}), book(7200))
            s, _ = tick(s, 7300)
            self.assertFalse(s.account.qty)
            self.assertEqual(s.rounds[-1]["reason"], "STOP")

    def test_no_confirmation_on_timers_repeated_timestamps_or_a_burst(self):
        s = self.opened()
        for when in (5000, 5100, 5200):
            s, _ = tick(s, when, crossed(when))
        s, _ = tick(s, 7050)
        s, _ = step(s, Event("duplicate", s.seq + 1, 7100, *crossed(7100), 5200))
        self.assertFalse(s.plan.exit_reason)
        s, _ = tick(s, 7200, crossed(7200))
        self.assertEqual(s.plan.exit_reason, "STOP")

    def test_book_interruption_or_recross_resets_and_no_depth_never_fakes_an_exit(self):
        for reset in (book(6500), ("Gap", dict(stream="Book", active=True))):
            s = self.opened()
            for when in (5000, 6000):
                s, _ = tick(s, when, crossed(when))
            s, _ = tick(s, 6500, reset)
            s, _ = tick(s, 7000, crossed(7000))
            s, _ = tick(s, 7050, crossed(7050))
            s, _ = tick(s, 12000)
            self.assertEqual((s.account.qty, s.plan.exit_reason), (D("0.01"), ""))
            s, _ = tick(s, 12100, crossed(12100))
            self.assertFalse(s.plan.exit_reason)

    def test_latched_stop_waits_for_depth_after_disconnect_at_arrival(self):
        s = self.opened()
        for when in (5000, 6000, 7000):
            s, _ = tick(s, when, crossed(when))
        s, rows = tick(s, 7100, ("Gap", dict(stream="Book", active=True)))
        self.assertIn("EXIT_PENDING", [r["kind"] for r in rows])
        s, _ = tick(_unpack(_pack(s)), 25000)
        self.assertEqual((s.plan.exit_reason, s.account.qty), ("STOP", D("0.01")))
        s, _ = tick(s, 26000, book(26000, 44500, 44501))
        s, _ = tick(s, 26100)
        self.assertFalse(s.account.qty)
        self.assertEqual(s.fills[-1]["px"], 44500)

    def test_mark_or_operator_in_same_group_takes_precedence(self):
        s = self.opened()
        for when in (5000, 6000):
            s, _ = tick(s, when, crossed(when))
        manual = ("Control", dict(action="MANUAL_CLOSE", account_version=s.version, plan_id="entry"))
        for fact, expected in ((("Mark", dict(mark="48000")), ""),
                               (("Mark", dict(mark="47499")), "STOP"), (manual, "MANUAL")):
            current, records = tick(s, 7000, crossed(7000), fact)
            self.assertEqual(current.plan.exit_reason, expected)
            self.assertNotIn("MARK_GAP_STOP", [r["kind"] for r in records])
            if expected:
                current, _ = tick(current, 7100)
                self.assertEqual(current.rounds[-1]["reason"], expected)
            else:
                self.assertIsNone(current.plan.mark_gap_evidence)

    def test_replay_and_reopen_between_quotes_and_legacy_hash_compatibility(self):
        for policy in (7, 8):
            path = Path(self.enterContext(TemporaryDirectory())) / "ledger.sqlite"
            seq = 0
            with Store(path) as db:
                for at, *events in initial(policy=policy) + [(5000, crossed(5000)), (6000, crossed(6000))]:
                    group = []
                    for kind, p in events or [("Clock", {})]:
                        seq += 1
                        group.append(Event(f"e{seq}", seq, at, kind, p))
                    db.apply_group(group)
                self.assertEqual("mark_gap_evidence" in _pack(db.state), policy >= 8)
            with Store(path) as db:
                db.apply_group([Event("final", seq + 1, 7000, *crossed(7000))])
                db.apply_group([Event("arrival", seq + 2, 7100, "Clock", {})])
                self.assertEqual(bool(db.state.account.qty), policy < 8)
                self.assertTrue(db.verify())


class MarkGapSessionTests(_EntrySession):
    strategy = "aggressive"

    def test_only_hl_books_participate_and_no_model_is_needed_for_protection(self):
        self.submit()
        self.worker.answer("WAIT", held=True, next_min=15)
        self.actor.pulse(T + 200)
        for when in (4000, 5000, 6000, 7000):
            self.feed(depth(when), line(*depth(when, "44999", "45001"), venue="binance"))
            self.actor.pulse(T + when + 1)
        self.assertEqual(self.db.state.account.qty, D("0.01"))
        self.assertIsNone(self.db.state.plan.mark_gap_evidence)
        for when in (8000, 9000, 10000):
            self.feed(depth(when, "44999", "45001"))
            self.actor.pulse(T + when + 1)
        self.actor.pulse(T + 10101)
        self.assertEqual(self.db.state.rounds[-1]["reason"], "STOP")
        self.assertEqual(self.db.state.fills[-1]["px"], 44999)
        self.assertEqual(len(self.worker.requests), 2)
        self.actor.close(T + 10102)
        self.assertTrue(self.db.verify())
