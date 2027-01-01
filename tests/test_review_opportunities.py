"""Flat WAIT evidence at ledger receive times, including missing observations."""

from decimal import Decimal as D, localcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fly.engine import step_group
from fly.model import Event
from fly.review.brief import window
from fly.review.opportunities import OpportunityProbe
from fly.review.prompt import render
from fly.runtime.session import LiveSession
from fly.store import Store
from tests.market.test_paper import SCRIPT, T, book, mark, stream
from tests.support import rows
from tests.test_runtime_session import Controlled


QUARTER = 900_000
HOUR = 4 * QUARTER


def wait(at, **changes):
    return (
        dict(
            command_id=f"d-{at}",
            issued_ms=at,
            style_hash="root",
            action="WAIT",
            held=False,
            outcome="ACCEPTED",
            actions=["WAIT", "OPEN"],
            notes=dict(why="主动买量不足", review="放量时复核", style_use="APPLIED"),
            market=["HL 买卖99/101", "前5档", "60s成交", "OI", "收盘5m", "Binance"],
        )
        | changes
    )


class Tape:
    def __init__(self, stale=HOUR, end=2 * HOUR):
        self.probe = OpportunityProbe(0, end)
        init = rows()[0]["payload"] | dict(stale_ms=stale, execution_version=2)
        self.state, _ = step_group(None, [Event("init", 1, 0, "Init", init)])

    def tick(self, at, price=None, frame=None, *, gap=False, stamp=None):
        group = []

        def add(kind, payload, exchange=None):
            seq = self.state.seq + len(group) + 1
            group.append(Event(f"e-{seq}", seq, at, kind, payload, exchange))

        if gap:
            add("Gap", dict(active=True, stream="Mark"))
        if price is not None:
            add("Mark", dict(mark=str(price)), stamp)
        if not group:
            add("Clock", {})
        self.state, _ = step_group(self.state, group)
        self.probe.observe(self.state, group, frame)


class OpportunityTests(unittest.TestCase):
    def test_session_joins_dispatch_lines_to_accepted_wait_without_writing(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        db = self.enterContext(Store(folder / "paper.sqlite", compact=True))
        payload = json.loads(SCRIPT.read_text().splitlines()[0])["payload"]
        payload["execution_version"] = 2
        worker = Controlled(db)
        session = LiveSession(db, worker, start_ms=T, payload=payload)
        for row in stream(mark(0), book(0)):
            session.add(row)
        session.pulse(T + 1)
        watch = [
            dict(metric="price", operator=">=", value="49000"),
            dict(venue="binance", metric="mid", operator="<=", value="47000"),
            dict(metric="mark", operator=">=", value="51000"),
        ]
        worker.answer("WAIT", next_min=7, watch=watch)
        session.pulse(T + 10)
        for row in stream(mark(20, "48005")):
            session.add(row)
        session.close(T + 100)
        cursor = db.last_batch
        report = window(db, preview=True)
        self.assertEqual(cursor, db.last_batch)
        self.assertTrue(db.verify())
        summary = report["opportunities"]
        self.assertEqual((summary["wait_entry_allowed"], summary["wait_entry_with_watch"]), (1, 1))
        self.assertNotIn("watch_checks", summary)
        self.assertEqual(summary["next_min_counts"], {"7": 1})
        self.assertEqual(summary["hl_mark"]["last"], "48005")
        (case,) = report["entry_cases"]
        frame = worker.requests[0]
        self.assertEqual(case["command_id"], "d-" + frame["snapshot_hash"])
        self.assertEqual((case["issued_ms"], case["mark"]), (T, "48000"))
        lines = frame["messages"][2]["content"].splitlines()
        lo, hi = frame["market_span"]
        self.assertEqual(case["market"][0], lines[lo])
        funding = next(s for s in lines[lo:hi] if "预估资金费率" in s)
        self.assertIn(funding, case["market"])
        for prefix in ("收盘", "已收量价 ", "已收背景 "):
            original = next(s for s in lines[lo:hi] if s.startswith(prefix))
            self.assertIn(original, case["market"])
        self.assertEqual(case["fees"], "maker/taker费1.5/4.5bp")
        self.assertIn(case["fees"], " ".join(lines[:lo]))
        self.assertEqual(case["watch_count"], 3)
        self.assertEqual(case["watch_sample"], ["hl.price>=49000", "binance.mid<=47000"])
        message = json.loads(render(report)["messages"][1]["content"])
        (shown,) = message["entry_cases"]
        self.assertNotIn("prior_market", shown)
        for field in ("fees", "watch_count", "watch_sample", "market"):
            self.assertEqual(shown[field], case[field])
        self.assertIsNone(case["after_15m_bps"])

    def test_permissions_are_at_dispatch_and_only_accepted_flat_waits_count(self):
        tape = Tape()
        entry = wait(1, next_min=7, watch=[dict(metric="price")])
        legacy = wait(2, next_min=7, market=None)
        tape.tick(1, 100, entry)
        tape.tick(2, 100, legacy)
        tape.tick(QUARTER + 2, 101)
        report = tape.probe.finish(
            [
                wait(-10),  # In-window response to a pre-window snapshot.
                entry,
                legacy,
                wait(3, actions=["WAIT", "CANCEL"], next_min=5, watch=[{}]),
                wait(4, actions=["WAIT"]),
                wait(5, held=True),
                wait(6, outcome="REJECTED"),
                wait(7, action="OPEN", outcome="APPROVED"),
                wait(8, actions=[]),
            ]
        )
        counts = report["summary"]
        self.assertEqual(counts["wait_entry_allowed"], 3)
        self.assertEqual(counts["wait_entry_with_watch"], 1)
        self.assertEqual(counts["wait_flat_cancelable"], 1)
        self.assertEqual(counts["wait_flat_restricted"], 1)
        self.assertEqual(counts["wait_flat_unknown"], 1)
        self.assertEqual(counts["next_min_counts"], {"7": 2})
        self.assertEqual(counts["observed_15m"], 2)
        (case,) = report["cases"]
        self.assertEqual(case["market"], entry["market"][:3] + ["收盘5m"])
        self.assertEqual((case["watch_count"], case["next_min"]), (1, 7))
        for field, value in entry["notes"].items():
            self.assertEqual(case[field], value)

    def test_watch_checks_count_each_accepted_path_once_even_outside_the_sample(self):
        paths = [
            dict(metric="price", operator="<=", value="95", then=["97"], direction="LONG", check="flow"),
            dict(metric="price", operator=">=", value="105", direction="SHORT", check="flow"),
            dict(metric="mid", operator=">=", value="108", direction="SHORT", check="depth"),
            dict(metric="mark", operator="<=", value="92", direction="LONG", check="oi"),
        ]
        result = Tape().probe.finish([
            wait(1, watch=paths),
            wait(2, watch=paths, held=True),
            wait(3, watch=paths, actions=["WAIT"]),
            wait(4, watch=paths, outcome="REJECTED"),
            wait(5, watch=paths, action="OPEN", outcome="APPROVED"),
            wait(6, watch=[dict(metric="price", operator=">=", value="105")]),
        ])
        self.assertEqual(result["summary"]["watch_checks"], {"flow": 2, "depth": 1, "oi": 1})

    def test_entry_context_uses_sent_lines_across_market_formats(self):
        quote = "HL 买卖99/101 标记100"
        context = ["已收背景 1h振幅0.3%", "OI 900 BTC", "已收量价 5m缺 15m缺"]
        trend = ["收盘1h/4h/12h=0.1/0.2/0.3%", context[0], "小时路径 1h=98/99/100"]
        risk = ["执行与风控 5m/15m=0.1/0.2%", "前5档买卖额100/200 USD"]
        intraday = ["短线结构 15m=98→100", "短线成交 5m买60%", "已收ATR14美元 5m/15m/1h=1/2/缺"]
        for visible in (
            [quote, "前5档买卖额100/200 USD", "60s成交1M USD", "收盘5m/15m/1h=缺", *context],
            [quote, "成交缺", *context],
            [quote, *trend, "持有波幅USD 1h/2h/3h/4h=10/12/15/19", context[1], *risk, context[2]],
            [quote, *trend, *intraday, *risk],
            ["行情仅有旧缓存 HL不可执行 Binance未知"],
        ):
            with self.subTest(lines=visible):
                tape = Tape()
                lines = visible + ["Binance未对齐"]
                lines.insert(2, "已收ATR14美元 1m/5m/15m/1h=缺")
                row = wait(1, market=lines)
                tape.tick(1, 100, row)
                (case,) = tape.probe.finish([row])["cases"]
                self.assertEqual(case["market"], visible)

    def test_as_of_deadline_excludes_late_packet_and_keeps_prior_preview(self):
        tape, row = Tape(), wait(10)
        tape.tick(10, 100, row)
        tape.tick(QUARTER + 9, 98)
        before = tape.probe.finish([row])
        # Exchange time is on the deadline, but this packet was received later.
        tape.tick(QUARTER + 11, 101, stamp=QUARTER + 10)
        with localcontext() as ctx:
            ctx.prec = 2
            tape.tick(HOUR + 10, "102.1234")
            after = tape.probe.finish([row])
        (case,) = after["cases"]
        self.assertIsNone(before["cases"][0]["after_15m_bps"])
        self.assertEqual(case["mark"], 100)
        self.assertEqual(case["after_15m_bps"], -200)
        self.assertEqual(case["after_1h_bps"], D("212.34"))
        self.assertEqual(after["summary"]["observed_1h"], 1)
        market = after["summary"]["hl_mark"]
        self.assertEqual((market["low"], market["high"]), (98, D("102.1234")))
        self.assertEqual((market["first_ms"], market["last_ms"]), (10, HOUR + 10))
        self.assertEqual(market["covered_ms"], HOUR + 1)
        self.assertEqual(market["change_bps"], D("212.34"))

    def test_gap_and_recovery_in_one_batch_preserve_only_completed_measurements(self):
        tape, row = Tape(), wait(1)
        tape.tick(1, 100, row)
        tape.tick(1 + QUARTER, 101)
        tape.tick(2 + QUARTER, 102, gap=True)
        tape.tick(1 + HOUR, 103)
        report = tape.probe.finish([row])
        (case,) = report["cases"]
        self.assertEqual(case["after_15m_bps"], 100)
        self.assertIsNone(case["after_1h_bps"])
        self.assertEqual(report["summary"]["hl_mark"]["segments"], 2)
        self.assertIsNone(report["summary"]["hl_mark"]["change_bps"])

    def test_freshness_uses_exchange_age_and_a_refresh_at_stale_timer_is_continuous(self):
        for age in (0, 1):
            with self.subTest(age=age):
                tape, row = Tape(stale=QUARTER - 1), wait(10)
                tape.tick(10, 100, row, stamp=10 - age)
                tape.tick(10 + QUARTER, 102)
                report = tape.probe.finish([row])
                market = report["summary"]["hl_mark"]
                self.assertEqual(market["segments"], 1 + age)
                self.assertEqual(market["covered_ms"], QUARTER + 1 - age)
                self.assertEqual(report["cases"][0]["after_15m_bps"], None if age else 200)

    def test_end_is_exclusive_and_no_evidence_is_unknown(self):
        tape, row = Tape(end=QUARTER + 1), wait(1)
        tape.tick(1, 100, row)
        tape.tick(QUARTER, 101)
        tape.tick(QUARTER + 1, 200)
        report = tape.probe.finish([row])
        self.assertEqual(report["summary"]["hl_mark"]["high"], 101)
        self.assertIsNone(report["cases"][0]["after_15m_bps"])
        self.assertIsNone(report["cases"][0]["watch_count"])
        self.assertIsNone(report["cases"][0]["watch_sample"])
        self.assertIsNone(report["cases"][0]["fees"])
        self.assertIsNone(report["cases"][0]["next_min"])
        tape = Tape()
        tape.tick(1)
        empty = tape.probe.finish([])
        self.assertEqual(empty["cases"], [])
        self.assertIsNone(empty["summary"]["hl_mark"]["low"])
        self.assertEqual(empty["summary"]["hl_mark"]["covered_ms"], 0)

    def test_no_extension_past_last_batch_and_clock_alone_does_not_prove_zero_move(self):
        for stale in (3500, HOUR):
            with self.subTest(stale=stale):
                tape, row = Tape(stale=stale), wait(1)
                tape.tick(1, 100, row)
                early = tape.probe.finish([row])
                self.assertEqual(early["summary"]["hl_mark"]["covered_ms"], 1)
                tape.tick(HOUR + 1)
                report = tape.probe.finish([row])
                market = report["summary"]["hl_mark"]
                self.assertEqual(market["covered_ms"], stale + 1)
                self.assertEqual(market["last_ms"], 1)
                self.assertIsNone(market["change_bps"])
                self.assertIsNone(report["cases"][0]["after_15m_bps"])
                self.assertIsNone(report["cases"][0]["after_1h_bps"])

    def test_examples_contrast_up_down_quiet_and_latest_without_duplicates(self):
        tape = Tape()
        decisions = [wait(i) for i in range(1, 7)]
        for row in decisions:
            tape.tick(row["issued_ms"], 100, row)
        early = tape.probe.finish(decisions)
        self.assertEqual([case["issued_ms"] for case in early["cases"]], [1, 6])
        for i, price in enumerate([101, 98, 104, 100, 99], 1):
            tape.tick(QUARTER + i, price)
        report = tape.probe.finish(decisions)
        self.assertEqual(report["summary"]["observed_15m"], 5)
        self.assertEqual([case["issued_ms"] for case in report["cases"]], [3, 2, 4, 6])
        decisions[0]["entry_watch"] = dict(triggered_by=["hl 条件命中"], prior_review="核对主动成交")
        report = tape.probe.finish(decisions)
        self.assertEqual([case["issued_ms"] for case in report["cases"]], [1, 3, 2, 4])
        self.assertEqual(report["summary"]["entry_watch_results"], {"WAIT": 1})

    def test_early_hit_survives_bigger_neighbouring_move_and_recent_wait(self):
        tape = Tape()
        decisions = [wait(i) for i in range(1, 5)]
        for row in decisions:
            tape.tick(row["issued_ms"], 100, row)
        for row in (decisions[1], decisions[3]):
            row["entry_watch"] = dict(triggered_by=["hl 条件命中"], prior_review="原目标与失效价")
        for i, px in enumerate([95, 97, 107, 101], 1):
            tape.tick(HOUR + i, px)
        cases = tape.probe.finish(decisions)["cases"]
        self.assertEqual([row["issued_ms"] for row in cases[:2]], [4, 2])

    def test_hourly_contrasts_and_latest_keep_one_distinct_short_move(self):
        tape = Tape()
        decisions = [wait(i) for i in range(1, 8)]
        for row in decisions:
            tape.tick(row["issued_ms"], 100, row)
        for i, price in enumerate([110, 90, 100, 99, 102, 101, 98], 1):
            tape.tick(QUARTER + i, price)
        for i, price in enumerate([101, 99, 102, 97, 104, 100], 1):
            tape.tick(HOUR + i, price)
        report = tape.probe.finish(decisions)
        self.assertEqual(report["summary"]["observed_1h"], 6)
        self.assertEqual(report["summary"]["observed_15m"], 7)
        cases = report["cases"]
        self.assertEqual([c["issued_ms"] for c in cases], [5, 1, 4, 6, 7])
        self.assertEqual([c["after_1h_bps"] for c in cases], [400, 100, -300, 0, None])
        self.assertEqual([c["after_15m_bps"] for c in cases], [200, 1000, -100, 100, -200])
        decisions[0]["entry_watch"] = dict(triggered_by=["hl 条件命中"])
        cases = tape.probe.finish(decisions)["cases"]
        self.assertEqual([c["issued_ms"] for c in cases], [1, 2, 5, 4, 6])

    def test_flat_hour_is_evidence_even_when_both_short_directions_exist(self):
        tape = Tape()
        decisions = [wait(i) for i in range(1, 5)]
        for row in decisions:
            tape.tick(row["issued_ms"], 100, row)
        for i, price in enumerate([100, 110, 90], 1):
            tape.tick(QUARTER + i, price)
        tape.tick(HOUR + 1, 100)
        report = tape.probe.finish(decisions)
        self.assertEqual([c["issued_ms"] for c in report["cases"]], [1, 2, 4])
        self.assertIsNone(report["cases"][1]["after_1h_bps"])

    def test_missing_or_zero_short_moves_do_not_create_an_extra_case(self):
        tape = Tape()
        decisions = [wait(i) for i in (1, HOUR + 2, HOUR + 3, HOUR + 4)]
        tape.tick(1, 100, decisions[0])
        tape.tick(QUARTER + 1, 110)
        tape.tick(HOUR + 1, 103)
        for row in decisions[1:]:
            tape.tick(row["issued_ms"], 100, row)
        tape.tick(HOUR + QUARTER + 2, 100)
        tape.tick(HOUR + QUARTER + 3, 98, gap=True)
        report = tape.probe.finish(decisions)
        self.assertEqual(report["summary"]["observed_15m"], 2)
        self.assertEqual([c["issued_ms"] for c in report["cases"]], [1, HOUR + 4])
