"""Run each leg of a deterministic paper session in a fresh CLI process."""

from decimal import Decimal
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from fly.market.journal import Archive
from fly.market.model import canonical
from fly.replay import load_json
from fly.store import Store
from tests.market.test_paper import SCRIPT, T, book, mark, stream
from tests.market.test_wake import clock
from tests.test_decision_protocol import reply


def answer(action="WAIT", *, delay=10, **fields):
    # Only the queue position selects a reply. No scripted decision timestamps.
    return dict(kind="Answer", delay_ms=delay, reply=reply(0, action, **fields)["reply"])


class SessionLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "archive.sqlite"
        self.script = self.root / "session.jsonl"

    def scenario(self, observations, *entries):
        with Archive(self.db, create=True) as db:
            for row in stream(*observations):
                reason, _ = db.add(row)
                self.assertIsNone(reason)
        init = load_json(SCRIPT.read_text().splitlines()[0])
        rows = (init, dict(kind="Session"), *entries)
        self.script.write_text("".join(canonical(row) + "\n" for row in rows), encoding="utf-8")

    def cli(self, name="run", *, through=None, resume=False):
        out = self.root / name
        args = [
            sys.executable,
            "-B",
            "-m",
            "fly.decision",
            self.script,
            "--session",
            "--db",
            self.db,
            "--out",
            out,
            "--timeout-ms",
            "500",
        ]
        if through is not None:
            args.extend(["--through", str(through)])
        if resume:
            args.append("--resume")
        process = subprocess.run(
            args,
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        index = load_json((out / "index.json").read_text())
        frames = [load_json((out / item["file"]).read_text()) for item in index["frames"]]
        report = load_json((out / index["decisions"]).read_text())
        with Store(out / "paper.sqlite", readonly=True) as db:
            self.assertTrue(db.verify())
            state = db.state
        self.assertEqual(state.execution_version, 2)
        return frames, report, state

    def test_scripted_exit_observation_continues_at_exact_archive_cursor(self):
        rows = [mark(0), book(0), mark(150, "48300"), book(150, "48299", "48301"), clock(300)]
        cut = len(rows)
        for at in range(3100, 60110, 3000):
            rows.extend([mark(at, "48400"), book(at, "48399", "48401")])
        rows.append(clock(60110))
        self.scenario(
            rows,
            answer("OPEN", basis_tf="4h", horizon_min=1),
            answer("CLOSE", held=True, why="短时回撤"),
        )
        _, whole, _ = self.cli("whole")
        _, partial, _ = self.cli(through=cut)
        self.assertNotIn("exit_observations", partial)
        _, resumed, _ = self.cli(resume=True)
        self.assertEqual(whole, resumed)
        (point,) = resumed["exit_observations"]
        self.assertEqual(point["horizon"], "plan")
        self.assertEqual(point["basis_tf"], "4h")
        self.assertEqual(Decimal(point["delta_usd"]), Decimal("-0.99955"))

    def test_replay_resume_rebuilds_unfinished_binance_pair_without_realert(self):
        from tests.market.test_binance_signal import quote
        from tests.market.test_core import book as depth

        rows = []
        for t in range(0, 10000, 1000):
            rows.extend([mark(t), depth(t, 48000), quote(t, 48000)])
        rows.extend([quote(10000, 47700, thin="bids"), clock(10020)])
        cut = len(rows)
        rows.extend([quote(10050, 47700, thin="bids"), depth(10200, 47700), clock(10400)])
        self.scenario(rows, answer(), answer())
        _, full, _ = self.cli("full")
        _, interim, _ = self.cli(through=cut)
        _, resumed, _ = self.cli(resume=True)
        self.assertEqual(interim["lead_lag"]["full_window_pairs"], 0)
        self.assertEqual(full["lead_lag"]["full_window_pairs"], 1)
        self.assertEqual(full["lead_lag"], resumed["lead_lag"])
        self.assertEqual([w["reasons"] for w in resumed["wakeups"]], [["STARTUP"], ["binance_shock"]])

    def test_thirteen_three_minute_reservations_are_not_capped_or_duplicated(self):
        # Each interval begins on acceptance, ten milliseconds after the wake.
        period = 180_000 + 10
        self.scenario([clock(0), clock(13 * period + 20)], *(answer(next_min=3) for _ in range(14)))
        frames, report, state = self.cli()
        wakes = report["wakeups"]
        self.assertEqual([w["reasons"] for w in wakes], [["STARTUP"]] + [["SCHEDULED"]] * 13)
        self.assertEqual([w["at_ms"] - T for w in wakes], [i * period for i in range(14)])
        self.assertEqual([d["action"] for d in report["decisions"]], ["WAIT"] * 14)
        self.assertEqual(report["next_check_ms"], T + 14 * period)
        self.assertEqual(len({f["id"] for f in frames}), 14)
        self.assertFalse(state.orders)

    def test_restart_before_and_after_transient_hit_matches_uninterrupted_stop(self):
        self.scenario(
            [
                mark(0),
                book(0),
                mark(300, "48020"),
                clock(400),
                mark(450, "48037"),
                mark(500, "48011"),
                clock(550),
                mark(180000, "48011"),
                book(180000, "48010", "48012"),
                clock(180100),
                mark(180200, "47501"),
                book(180200, "47500", "47502"),
                clock(180500),
            ],
            answer(
                "OPEN",
                why="买方成交持续",
                invalid_if="买方成交中断",
                next_min=10,
                watch=[dict(metric="mark", operator=">=", value="48030")],
            ),
            answer(held=True, why="尚未失效"),
            answer(held=True, plan_state="invalid"),
        )
        first, report, state = self.cli(through=4)
        self.assertEqual(state.account.qty, Decimal("0.01"))
        self.assertEqual(state.plan.stop, Decimal("47501"))
        self.assertEqual(report["next_check_ms"], T + 600010)
        self.assertNotIn("48037", first[0]["messages"][-1]["content"])

        pending, report, state = self.cli(through=7, resume=True)
        self.assertEqual(first, pending)
        self.assertEqual(report["next_check_ms"], T + 180010)
        self.assertEqual(len(state.fills), 1)
        frames, report, state = self.cli(resume=True)
        self.assertEqual(report["wakeups"][1]["reasons"], ["watch"])
        self.assertEqual(report["wakeups"][1]["at_ms"], T + 180010)
        body = frames[1]["messages"][-1]["content"]
        for token in (
            "原开仓依据",
            "买方成交持续",
            "买方成交中断",
            "硬止损锁定47501",
            "mark>=48030",
            "48037",
            "标记48011",
            "浮盈亏高/低0.36",
        ):
            self.assertIn(token, body)
        self.assertNotIn("买卖47500/47502", body)
        self.assertEqual(frames[1]["previous"], first[0]["cut"])
        self.assertEqual(state.account.qty, 0)
        self.assertEqual(len(state.fills), 2)
        self.assertEqual([r["reason"] for r in state.rounds], ["STOP"])

        expected_frames, expected, baseline = self.cli("uninterrupted")
        self.assertEqual(frames, expected_frames)
        for key in ("decisions", "wakeups", "orders", "additions", "excursions", "next_check_ms"):
            self.assertEqual(report[key], expected[key], key)
        self.assertEqual(state.fills, baseline.fills)

    def test_model_handover_does_not_forget_a_position_or_repeat_its_entry(self):
        style = "先核实原依据是否有效。"
        self.scenario(
            [mark(0), book(0), book(250), book(550), clock(900)],
            answer("OPEN", why="回踩后买盘恢复", invalid_if="买盘再次消失"),
            dict(kind="Switch", offset_ms=300, model="qwen", style=style),
            answer(held=True, why="等待第二次确认"),
            dict(kind="Switch", offset_ms=600, model="gpt"),
            answer("CLOSE", held=True),
        )
        first, partial, held = self.cli(through=4)
        self.assertEqual(partial["model"], "qwen")
        self.assertEqual(held.account.qty, Decimal("0.01"))
        frames, report, state = self.cli(resume=True)
        self.assertEqual(first, frames[:2])
        self.assertEqual(frames[1]["style_hash"], frames[2]["style_hash"])
        self.assertEqual([d["model"] for d in report["decisions"]], ["mock", "qwen", "gpt"])
        self.assertEqual([w["at_ms"] - T for w in report["wakeups"]], [0, 300, 600])
        for frame in frames[1:]:
            self.assertIn(style, frame["messages"][1]["content"])
            body = frame["messages"][-1]["content"]
            for term in ("回踩后买盘恢复", "买盘再次消失", "硬止损锁定47501"):
                self.assertIn(term, body)
            self.assertNotIn("OPEN", frame["actions"])
        self.assertIn("等待第二次确认", frames[2]["messages"][-1]["content"])
        self.assertEqual(len(state.fills), 2)
        self.assertEqual(state.account.qty, 0)

    def test_switch_replaces_pending_answer_at_or_before_its_arrival(self):
        for delay in (100, 350):
            with self.subTest(delay=delay):
                self.db = self.root / f"market_{delay}.sqlite"
                self.assert_switch_wins(delay)

    def assert_switch_wins(self, delay):
        style = "复核成交后再决定。"
        self.scenario(
            [mark(0), book(0), clock(450)],
            answer("OPEN", delay=delay, why="已过时的旧模型判断"),
            dict(kind="Switch", offset_ms=100, model="qwen", style=style),
            answer("OPEN", direction="SHORT", limit_px="47999"),
        )
        frames, report, state = self.cli(f"out_{delay}")
        self.assertEqual([w["reasons"] for w in report["wakeups"]], [["STARTUP"], ["HANDOVER"]])
        self.assertEqual([d["model"] for d in report["decisions"]], ["mock", "qwen"])
        old, new = report["decisions"]
        self.assertEqual((old["outcome"], old["reason"]), ("REJECTED", "STALE_REQUEST"))
        self.assertEqual(new["outcome"], "APPROVED")
        self.assertNotEqual(frames[0]["style_hash"], frames[1]["style_hash"])
        self.assertEqual(frames[0]["template_hash"], frames[1]["template_hash"])
        self.assertIn(style, frames[1]["messages"][1]["content"])
        self.assertNotIn("已过时的旧模型判断", canonical(frames))
        self.assertEqual(len(state.orders), 1)
        self.assertEqual(len(state.fills), 1)
        self.assertEqual(state.account.qty, Decimal("-0.01"))
        self.assertEqual(state.plan.stop, Decimal("48499"))
        self.assertEqual(report["next_check_ms"], T + 300110)
