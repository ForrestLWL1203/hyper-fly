"""Six-stage integration with synthetic feeds and controlled replies, no API calls."""

from decimal import Decimal as D
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fly.news.calendar import utc_ms
from fly.news.schedule import import_calendar
from fly.review.brief import HOUR, boundary, window
from fly.review.prompt import render
from fly.runtime.audit import audit
from fly.runtime.session import LiveSession
from fly.store import Store
from tests.market.test_core import T, book, gap, row, trade
from tests.market.test_paper import SCRIPT
from tests.test_runtime_session import Controlled


EAST = "America/New_York"
LOCAL_TIME = "2027-01-15T08:30"
RELEASE = utc_ms(LOCAL_TIME, EAST)
START = RELEASE - 901_000
END = boundary(RELEASE) + 12 * HOUR


class PhaseSevenTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        calendar = self.root / "calendar.json"
        import_calendar(
            calendar,
            [
                dict(
                    topic="CPI",
                    period="2026-12",
                    local_time=LOCAL_TIME,
                    timezone=EAST,
                    url="https://www.bls.gov/schedule/news_release/cpi.htm",
                )
            ],
            known_ms=START - 500,
            covered_until_ms=START + 31 * 24 * HOUR,
        )
        self.db = self.enterContext(Store(self.root / "paper.sqlite", compact=True))
        self.worker = Controlled(self.db)
        payload = json.loads(SCRIPT.read_text().splitlines()[0])["payload"]
        self.session = LiveSession(
            self.db,
            self.worker,
            start_ms=START,
            calendar_path=calendar,
            payload=payload | dict(execution_version=2),
        )

    def quote(self, at, mid):
        offset = RELEASE + at - T
        for event in (row("context", offset, dict(mark=str(mid))), book(offset, mid)):
            self.assertIsNone(self.session.add(event)[0])

    def answer(self, at, action="WAIT", **fields):
        self.worker.answer(action, next_min=15, **fields)
        self.session.pulse(RELEASE + at + 10)
        self.session.pulse(RELEASE + at + 111)  # 10 ms reply, then 100 ms order latency.

    def request(self, index, phase):
        self.assertTrue(self.worker.busy)
        self.assertEqual(len(self.worker.requests), index + 1)
        frame = self.worker.requests[index]
        self.assertEqual([m["role"] for m in frame["messages"]], ["system", "user", "user"])
        self.assertEqual(
            frame["messages"][1]["content"],
            "root prompt（核心交易记忆）\n" + self.session.recorder.texts.style,
        )
        self.assertEqual(frame["cut"]["news"], 0)
        self.assertIsNone(frame["news_id"])
        self.assertEqual(frame["calendar"]["phase"], phase)
        (event,) = frame["calendar"]["events"]
        self.assertEqual(event["known_ms"], START - 500)
        self.assertEqual(event["scheduled_ms"], RELEASE)
        prompt = frame["messages"][-1]["content"]
        self.assertIn("Binance盘口断流", prompt)
        self.assertNotIn("核心同比", prompt)
        self.assertNotIn("路透", prompt)
        return prompt

    def open_then_receive_shock(self):
        self.session.add(gap(START - T, "all", venue="binance"))
        self.quote(-901_000, 48300)
        self.session.pulse(START + 1)
        self.assertIn("15分1秒", self.request(0, "APPROACHING"))
        self.answer(-901_000)

        # No exposure at T-15m. The next scheduled review sees the upgraded note.
        self.quote(-995, 48300)
        self.session.pulse(RELEASE - 989)
        approaching = self.request(1, "IMMINENT")
        self.assertIn("临近事件", approaching)
        self.assertIn("WAIT不撤单", approaching)
        self.answer(-990)

        self.quote(-5, 48300)
        self.session.pulse(RELEASE + 200)
        self.assertEqual(len(self.worker.requests), 2)
        # The calendar gives no result or direction. HL falls then rebounds
        # across the original reference. Both edges bypass the long WAIT.
        self.quote(200, 48000)
        self.session.pulse(RELEASE + 201)
        released = self.request(2, "OBSERVING")
        self.assertIn("实际结果未知", released)
        self.assertIn("延续、修复与等待", released)
        self.assertNotIn("买卖48599/48601", released)
        self.answer(200, "OPEN", style_use="APPLIED", basis_tf="4h", horizon_min=720)
        self.assertEqual(self.db.state.account.qty, D("0.01"))
        self.assertEqual(self.db.state.plan.stop, 47501)
        self.assertEqual(self.db.state.account.cash, D("4999.7839955"))

        self.session.add(trade(RELEASE + 699 - T, qty="0.3", px="48600"))
        self.quote(700, 48600)
        self.session.pulse(RELEASE + 701)
        urgent = self.request(3, "OBSERVING")
        self.assertIn("退出可成交性", urgent)
        self.assertIn('"basis_tf":"4h"', urgent)
        self.assertIn("净主动买+0.3 BTC", urgent)
        self.assertIn("买卖48599/48601", urgent)
        self.assertIn("开仓全部成交", urgent)
        self.assertIn("硬止损锁定47501", urgent)
        self.assertNotIn("买卖47399/47401", urgent)

    def verify_close(self, exit_px, reason):
        self.session.pulse(END)
        self.session.close(END)
        self.assertTrue(self.db.verify())
        self.assertEqual(self.db.state.account.qty, 0)
        self.assertEqual([f["px"] for f in self.db.state.fills], [48001, exit_px])
        fees = (48001 + exit_px) * D("0.01") * D("0.00045")
        net = (exit_px - 48001) * D("0.01") - fees

        report = audit(self.root)
        self.assertTrue(report["replay_verified"])
        self.assertEqual(report["cash_usd"], 5000 + net)
        self.assertEqual(report["equity_usd"], 5000 + net)
        self.assertEqual(report["combined"]["net_usd"], net)
        self.assertEqual(report["fills"]["by_role"], {"taker": 2})
        wakes = [r for r in report["timeline"] if r["kind"] == "wake"]
        self.assertEqual(
            [(r["at_ms"] - RELEASE, r["triggers"]) for r in wakes[:4]],
            [
                (-901000, ["STARTUP"]),
                (-990, ["SCHEDULED"]),
                (200, ["mid_10s_bps"]),
                (700, ["mid_10s_bps"]),
            ],
        )
        self.assertEqual(wakes[2]["outcome"], "APPROVED")
        self.assertEqual(wakes[3]["snapshot"], self.worker.requests[3]["id"])
        brief = window(self.db, end_ms=END)
        self.assertFalse(brief["preview"])
        stats = brief["stats"]
        self.assertTrue(stats["partial"])  # Session started mid-window.
        self.assertEqual(stats["adoption"]["applied_closed_rounds"], 1)
        self.assertEqual(stats["closed"], 1)
        self.assertEqual(D(stats["fees_usd"]), fees)
        self.assertEqual(D(stats["net_closed_usd"]), net)
        self.assertEqual(D(stats["equity_change_usd"]), net)
        (closed,) = brief["rounds"]
        self.assertEqual(closed["exit_reason"], reason)
        self.assertEqual(D(closed["net_usd"]), net)
        return json.loads(render(brief)["messages"][1]["content"])

    def test_bidirectional_shocks_interrupt_wait_and_prompt_evidence_reaches_review(self):
        self.open_then_receive_shock()
        self.answer(700, "CLOSE", held=True, style_use="APPLIED")
        review = self.verify_close(48599, "AI_CLOSE")
        (case,) = review["holding_cases"]
        self.assertEqual(case["action"], "CLOSE")
        frame = self.worker.requests[3]
        lo, hi = frame["market_span"]
        self.assertEqual(case["market"], frame["messages"][-1]["content"].splitlines()[lo:hi])
        self.assertEqual(D(review["stats"]["net_closed_usd"]), D("5.5453"))

    def test_guard_beats_pending_shock_decision_and_recovery_reports_fills(self):
        self.open_then_receive_shock()
        self.quote(850, 47400)
        self.session.pulse(RELEASE + 951)
        self.assertTrue(self.worker.busy)
        self.assertFalse(self.db.state.account.qty)
        self.worker.answer("CLOSE", held=True)
        self.session.pulse(RELEASE + 960)
        self.session.pulse(RELEASE + 962)
        recovery = self.request(4, "OBSERVING")
        self.assertIn("空仓", recovery)
        self.assertIn("止损全部成交", recovery)
        self.assertIn("净-6.4493 USD", recovery)
        self.answer(960)
        review = self.verify_close(47399, "STOP")
        self.assertEqual(review["stats"]["rejected"], {"STALE_REQUEST": 1})
        self.assertEqual(D(review["stats"]["net_closed_usd"]), D("-6.4493"))
