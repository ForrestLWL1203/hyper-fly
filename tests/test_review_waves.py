"""From the plan actor's actual journal to a bounded review. No remote calls."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

from fly.market.candles import HOUR
from fly.market.model import canonical
from fly.models.catalog import load
from fly.review.history import prepare
from fly.review.model import _validate, review_profile
from fly.runtime.session import LiveSession
from fly.store import Store
from fly.strategies import payload
from tests.market.test_paper import T, line
from tests.test_planning import pullback
from tests.test_runtime_session import Controlled


def cite(request, impact):
    return dict(ref=request["wave"]["packet"]["frames"]["1h"]["ref"],
                impact=impact, why="本轮佐证原文不回传")


class WaveReviewTests(TestCase):
    def start(self, mode="ASSIST", *, seed=True, failed=False):
        from tests.test_plan_schedule import PlanSessionTests

        app = PlanSessionTests()
        self.addCleanup(app.doCleanups)
        self.root = Path(self.enterContext(TemporaryDirectory()))
        app.db = self.enterContext(Store(self.root / "paper.sqlite", compact=True))
        app.worker = Controlled(app.db)
        with patch("fly.runtime.continuation.uuid4", return_value=UUID(int=1)):
            app.actor = LiveSession(app.db, app.worker, start_ms=T, plan_mode=True,
                                    payload=payload("aggressive"), wave_mode=mode)
        if seed:
            prices = [48500, 48300, 48000, 48900, 49400, 51000, 49600, 49300, 48100, 49100, 49200]
            rows = [[T + (i - len(prices)) * HOUR, *([str(px)] * 4), "1"]
                    for i, px in enumerate(prices)]
            rows[-1][1:5] = ["49400", "50300", "48300", "49450"]
            app.actor.add(line(0, "seed", dict(interval="1h", rows=rows)))
        if failed:
            app.actor.plan_run.waves.error = True
            with patch.object(app.actor.plan_run.waves, "observe"):
                app.tick(0)
        else:
            app.tick(0)
        return app

    def report(self, end, start=0):
        request = prepare(self.root, start_ms=T + start, end_ms=T + end)["request"]
        profile = review_profile(load()[1]["deepseek"])
        self.assertEqual(_validate(request, profile, ())[0], "review-" + request["id"])
        self.assertNotIn("本轮佐证原文", canonical(request))
        return request, json.loads(request["messages"][1]["content"])

    def test_supplement_one_citation_and_separate_holding_then_cross_window_exit(self):
        app = self.start()
        entry = cite(app.calls[0], "ENTRY")
        app.answer(10, **pullback(action="PREVIEW", wave=entry))
        app.answer(20, **pullback(wave=entry))
        app.actor.pulse(T + 1200)
        hold = cite(app.calls[-1], "HOLD")
        app.worker.answer("WAIT", why="结构仍成立", plan_state="valid", wave=hold)
        app.actor.pulse(T + 1300)
        app.actor.pulse(T + 1301)
        app.tick(1500, 50299)
        app.tp(1600)
        app.tick(1800, 50301)
        app.answer(1900, action="WAIT", intent="NO_SETUP", why="尚无独立回踩")
        app.actor.close(T + 2100)
        request, body = self.report(2100)
        self.assertTrue(request["binding"]["wave"])
        self.assertNotIn(entry["ref"], canonical(body))
        self.assertNotIn(hold["ref"], canonical(body))
        stats = body["stats"]["planning"]["wave"]
        self.assertEqual(stats["plans"]["total"], 2)
        self.assertEqual(stats["plans"]["waits"], 1)
        self.assertEqual(stats["plans"]["impacts"], {"ENTRY": 1})
        self.assertEqual(stats["holding"]["total"], 1)
        self.assertEqual(stats["holding"]["impacts"], {"HOLD": 1})
        self.assertEqual(body["holding_cases"][0]["wave"]["impact"], "HOLD")
        bucket = stats["by_entry"]["cited"]
        self.assertEqual((bucket["filled"], bucket["closed"], bucket["comparable"]), (1, 1, 1))
        self.assertEqual(bucket["mean_return_pct"], "0.616144")
        self.assertIsNone(bucket["pf"])
        self.assertEqual(body["plan_cases"][0]["wave"], dict(status="AVAILABLE", tf="1h", impact="ENTRY"))
        _, carry = self.report(2100, start=1400)
        wave = carry["stats"]["planning"]["wave"]
        self.assertEqual(wave["plans"]["cited"], 0)
        closed = wave["by_entry"]["cited"]
        self.assertEqual((closed["carried"], closed["closed"], closed["comparable"]), (1, 1, 0))
        self.assertIsNone(closed["net_usd"])
        self.assertTrue(app.db.verify())

    def test_no_fills_distinguishes_missing_and_unused_from_cited_wait(self):
        for field in ("unknown", "error", "unused", "cited"):
            with self.subTest(field=field):
                app = self.start(seed=field not in ("unknown", "error"), failed=field == "error")
                extra = {"wave": cite(app.calls[0], "WAIT")} if field == "cited" else {}
                if "OPEN" in app.calls[0]["actions"]:
                    extra["intent"] = "NO_SETUP"
                app.answer(10, action="WAIT", why="无独立依据", **extra)
                app.actor.close(T + 20)
                request, body = self.report(20)
                stats = body["stats"]["planning"]["wave"]
                kind = "RESTRICTED" if field in ("unknown", "error") else "NO_SETUP"
                self.assertEqual(body["stats"]["planning"]["intents"], {kind: 1})
                self.assertFalse(stats["by_entry"])
                plans = stats["plans"]
                self.assertEqual((plans["total"], plans["waits"]), (1, 1))
                self.assertEqual(plans["available"], int(field in ("cited", "unused")))
                if field in ("unknown", "error"):
                    self.assertEqual(plans[field], 1)
                    self.assertIsNone(plans["cited_pct"])
                self.assertEqual(plans["impacts"], {"WAIT": 1} if field == "cited" else {})
                if field == "cited":
                    self.assertEqual(body["entry_cases"][0]["wave"]["impact"], "WAIT")
                self.assertIn("零或少成交", request["messages"][0]["content"])

    def test_stale_reference_is_not_a_citation_or_a_rejected_management_action(self):
        app = self.start()
        expired = cite(app.calls[0], "HOLD")
        app.answer(10, **pullback())
        with patch("fly.runtime.wave_input.packet", return_value=None):
            app.actor.pulse(T + 1200)
        app.worker.answer("WAIT", plan_state="valid", why="结构仍成立", wave=expired)
        app.actor.pulse(T + 1300)
        app.actor.pulse(T + 1301)
        self.assertEqual(app.actor.log["result"]["outcome"], "ACCEPTED")
        app.actor.close(T + 1350)
        _, body = self.report(1350)
        wave = body["stats"]["planning"]["wave"]
        self.assertEqual(wave["by_entry"]["uncited"]["filled"], 1)
        self.assertEqual(wave["by_entry"]["uncited"]["closed"], 0)
        held = wave["holding"]
        self.assertEqual((held["unknown"], held["available"]), (1, 0))
        self.assertIsNone(held["cited_pct"])
        self.assertEqual((held["cited"], held["unmatched"], held["rejected"]), (0, 1, 0))

    def test_rejected_proposal_remains_visible_without_creating_a_billed_review(self):
        app = self.start()
        ref = cite(app.calls[0], "WAIT") | dict(ref="wdeadbeef")
        app.answer(10, action="WAIT", intent="NO_SETUP", why="证据过期", wave=ref)
        app.actor.close(T + 20)
        review = prepare(self.root, start_ms=T, end_ms=T + 20)
        self.assertIsNone(review["request"])
        stats = review["brief"]["stats"]["planning"]
        self.assertEqual(stats["draft_issues"], {"WAVE_STALE_REF": 1})
        plans = stats["wave"]["plans"]
        self.assertEqual((plans["cited"], plans["unmatched"], plans["rejected"]), (0, 1, 1))

    def test_shadow_only_preserves_previous_review(self):
        requests = []
        for mode in ("OFF", "RECORD"):
            app = self.start(mode)
            app.answer(10, action="WAIT", intent="NO_SETUP", why="无独立依据")
            app.actor.close(T + 20)
            request, body = self.report(20)
            self.assertNotIn("wave", body["stats"]["planning"])
            self.assertNotIn("wave", request["binding"])
            self.assertNotIn("波浪", request["messages"][0]["content"])
            requests.append(request["messages"])
        self.assertEqual(*requests)
