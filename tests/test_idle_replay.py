"""Replay the idle-account timer and quote-gap boundary without a model call."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.decision.recorder import Recorder
from fly.decision.scenario import Scenario
from fly.decision.session import Session
from fly.market.journal import Archive
from fly.market.model import Policy
from fly.market.paper import simulate
from fly.store import Store
from fly.strategies import payload
from fly.wake import WakePolicy
from tests.market.test_paper import SCRIPT, T, book, gap, mark, stream
from tests.market.test_wake import clock, wait
from tests.test_decision_order_plan import PLAN
from tests.test_decision_protocol import reply
from tests.test_entry_attention import legacy_price_reviews


class IdleReplayTests(TestCase):
    def drive(self, first, *events, session=False, resume=None, policy=None, legacy=False):
        root = Path(self.enterContext(TemporaryDirectory()))
        db, script = root / "paper.sqlite", root / "script.jsonl"
        init = (json.loads(SCRIPT.read_text().splitlines()[0]) if legacy
                else dict(kind="Init", payload=payload("aggressive")))
        rows = list(stream(mark(0), book(0), *events))
        commands = [first]
        if session:
            commands = [dict(kind="Session"), dict(kind="Answer", delay_ms=first["delay_ms"],
                                                   reply=first["reply"])]
        script.write_text("".join(json.dumps(row) + "\n" for row in (init, *commands)))
        if session:
            market = root / "archive.sqlite"
            with Archive(market, create=True) as archive:
                for row in rows:
                    archive.add(row)
            for through in ([resume, len(rows)] if resume else [len(rows)]):
                with Archive(market) as archive, Store(db) as store:
                    recorder = Recorder(None)
                    scenario = Scenario.read(script, T, recorder.texts)
                    actor = Session(store, archive, scenario, recorder, policy or WakePolicy(), "offline")
                    actor.run(through)
                    logs = [entry for _, entry in store.decision_log()]
                    report = dict(
                        decisions=[row["result"] for row in logs if "result" in row],
                        wakeups=[row["wake"] for row in logs if "wake" in row],
                        next_check_ms=actor.scheduler.next_due_ms,
                    )
        else:
            report = simulate(rows, script, db, policy=Policy(), wake_policy=policy,
                              recorder=Recorder(lambda *_: None))
        with Store(db, readonly=True) as store:
            self.assertTrue(store.verify())
            self.assertFalse(store.state.orders)
            self.assertFalse(store.state.fills)
        return report

    @legacy_price_reviews
    def test_ordered_price_confirmation_survives_partial_replay(self):
        condition = dict(metric="mark", operator=">=", value="49100", then=["49000"],
                         direction="SHORT", check="depth")
        for session in (False, True):
            with self.subTest(session=session):
                result = self.drive(reply(0, watch=[condition]), mark(30, "49100"), mark(40, "49060"),
                                    mark(50, "48979"), book(50, "48978", "48980"), clock(51),
                                    session=session, resume=4)
                hit, = [w for w in result["wakeups"] if "watch" in w["reasons"]]
                self.assertEqual(hit["at_ms"], T + 50)
                observation, = hit["observations"]
                self.assertEqual(observation["path"], ["49100", "49000"])
                self.assertEqual((observation["direction"], observation["check"]), ("SHORT", "depth"))

    def test_recovered_quotes_cannot_authorize_a_pre_gap_open(self):
        for session in (False, True):
            for delay, events in (
                (40, (gap(10, "context"), gap(20, "context", False), mark(30), book(30))),
                (40, (gap(40, "context"), gap(40, "context", False), mark(40), book(40))),
                (3700, (book(3000), mark(3650))),
            ):
                with self.subTest(session=session, events=events):
                    data = self.drive(reply(0, "OPEN", delay=delay, plan=PLAN),
                                      *events, clock(3999), session=session)
                    result, = data["decisions"]
                    self.assertEqual((result["outcome"], result["reason"]), ("REJECTED", "MARKET_GAP"))

    @legacy_price_reviews
    def test_explicit_disconnect_retires_wait_but_silent_timer_preserves_watch_across_resume(self):
        watch = [dict(metric="mark", operator=">=", value="48500", direction="LONG", check="depth")]
        for session in (False, True):
            with self.subTest(session=session):
                data = self.drive(reply(0, delay=40, watch=watch), gap(10, "context"),
                                  gap(20, "context", False), mark(30), clock(200), session=session)
                self.assertEqual(data["decisions"][0]["reason"], "MARKET_GAP")
                data = self.drive(reply(0, delay=3700, next_min=60, watch=watch),
                                  book(3000), clock(3800), mark(3900, "48500"),
                                  book(3900), clock(4100), session=session, resume=4)
                self.assertEqual(data["decisions"][0]["outcome"], "ACCEPTED")
                touches = [w for w in data["wakeups"] if "watch" in w["reasons"]]
                self.assertEqual([w["at_ms"] for w in touches], [T + 3900])

    @legacy_price_reviews
    def test_direct_wait_replays_admitted_path_with_its_original_question(self):
        path = dict(id="w3", metric="mark", direction="LONG", operator="<=",
                    value="47950", then=["48000"], check="oi")
        result = self.drive(wait(0, watch=[path]), mark(20, "47950"), mark(40, "48000", oi="1200"), clock(50))
        hit, = [w for w in result["wakeups"] if "watch" in w["reasons"]]
        event, = hit["observations"]
        self.assertEqual((hit["at_ms"], event["watch_id"], event["check"]), (T + 40, "w3", "oi"))

    @legacy_price_reviews
    def test_delayed_oi_only_frame_releases_same_crossing_in_both_replayers(self):
        watch = [dict(metric="mark", operator=">=", value="48500", direction="LONG", check="oi")]
        for session in (False, True):
            with self.subTest(session=session):
                data = self.drive(reply(0, watch=watch), mark(20, "48500"), (40, "context", dict(oi="1500")),
                                  clock(50), session=session, resume=3)
                hit, = [w for w in data["wakeups"] if "watch" in w["reasons"]]
                self.assertEqual((hit["at_ms"], hit["observations"][0]["recv_ms"]), (T + 40, T + 20))

    def test_direct_wait_uses_the_same_default_and_limit_as_a_reply(self):
        default = reply(0)
        del default["reply"]["next_min"]
        for cmd in (wait(0), default):
            self.assertEqual(self.drive(cmd, clock(20))["next_check_ms"], T + 10 + 30 * 60_000)
        for value, minutes in ((5, 15), (15, 15), (60, 60)):
            data = self.drive(wait(0, next_min=value), clock(20))
            self.assertEqual(data["next_check_ms"], T + 10 + minutes * 60_000)
        data = self.drive(wait(0, next_min=61), clock(20), policy=WakePolicy(max_minutes=90))
        self.assertEqual(data["decisions"][0]["reason"], "INVALID_NEXT_MIN")
        self.assertIsNone(data["next_check_ms"])
        legacy = self.drive(wait(0), clock(20), legacy=True)
        self.assertEqual(legacy["next_check_ms"], T + 10 + 5 * 60_000)
