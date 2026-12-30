"""Budget, retries, crash cuts and a joined calendar/market/protection timeline."""

from argparse import Namespace
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fly.decision.__main__ import replay
from fly.market.journal import Archive, replay as market_replay
from fly.market.model import canonical
from fly.news.store import Store as News
from fly.news.replay import ingest
from fly.store import Store
from tests.market.test_paper import T, SCRIPT, book, mark, stream, line
from tests.market.test_wake import clock
from tests.test_decision_protocol import reply

ROOT = Path(__file__).resolve().parents[1]


def answer(action="WAIT", delay=10, **fields):
    return dict(
        kind="Answer",
        delay_ms=delay,
        reply=reply(0, action, **fields)["reply"],
        maximum="0.03",
        actual="0.01",
    )


class SessionFailures(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.args = Namespace(
            db=self.path / "market.sqlite",
            out=self.path / "out",
            script=self.path / "run.jsonl",
            news_db=None,
            style=None,
            tokenizer=None,
            wake_policy=None,
            session=True,
            timeout_ms=500,
            max_input=None,
            through=None,
            resume=False,
        )
        self.ledger = self.args.out / "paper.sqlite"

    def setup(self, observations, *rows, **options):
        with Archive(self.args.db, create=True) as db:
            for row in stream(*observations):
                self.assertIsNone(db.add(row)[0])
        self.args.script.write_text(
            SCRIPT.read_text().splitlines()[0]
            + "\n"
            + "".join(canonical(row) + "\n" for row in (dict(kind="Session", **options), *rows))
        )

    def run_for(self, through=None, resume=False):
        self.args.through, self.args.resume = through, resume
        index = replay(self.args)
        self.frames = [json.loads((self.args.out / f["file"]).read_text()) for f in index["frames"]]
        with Store(self.ledger, readonly=True) as store:
            self.assertTrue(store.verify())
            self.state = store.state
        return json.loads((self.args.out / index["decisions"]).read_text())

    def log(self):
        return [
            json.loads(line) for line in Path(str(self.args.out) + ".log.jsonl").read_text().splitlines()
        ]

    def test_proactive_is_bound_on_resume_and_invalid_wait_is_only_flagged(self):
        self.setup(
            [mark(0), book(0), clock(500)],
            answer("OPEN"),
            dict(kind="Switch", offset_ms=200, model="qwen"),
            answer(held=True, plan_state="invalid"),
        )
        self.args.trader = "proactive"
        report = self.run_for()
        self.assertEqual(report["trader"], "proactive")
        for frame in self.frames:
            self.assertIn("不等回本", frame["messages"][0]["content"])
            self.assertEqual(frame["messages"][0]["role"], "system")
        review = report["review"]
        self.assertEqual(review["decisions"]["invalid_plan_wait_with_close_allowed"], 1)
        self.assertEqual(review["decisions"]["wait_held"], 1)
        self.assertEqual(review["decisions"]["opens_approved"], 1)
        self.assertEqual(review["account"]["opened_plans_filled"], 1)
        self.assertEqual(review["account"]["qty_btc"], "0.01")
        self.assertEqual(review["closed"]["rounds"], 0)
        self.assertEqual(self.run_for(resume=True), report)
        self.args.trader = "baseline"
        with self.assertRaisesRegex(ValueError, "SESSION_INPUT_CHANGED"):
            self.run_for(resume=True)

    def test_free_wait_with_watch_and_approved_unfilled_open(self):
        self.setup(
            [mark(0), book(0), clock(500)],
            answer(watch=[dict(metric="mark", operator=">=", value="49000")]),
            dict(kind="Switch", offset_ms=200, model="qwen"),
            answer("OPEN", execution="ALO", limit_px="47980", rest_ttl_ms=300000),
            dict(kind="Switch", offset_ms=400, model="mock"),
            answer(),
        )
        report = self.run_for()
        self.assertEqual(report["trader"], "baseline")
        self.assertNotIn("不等回本", self.frames[0]["messages"][0]["content"])
        review = report["review"]
        self.assertEqual(review["decisions"]["wait_entry_allowed"], 1)
        self.assertEqual(review["decisions"]["wait_entry_with_watch"], 1)
        self.assertEqual(review["decisions"]["wait_flat_cancelable"], 1)
        self.assertEqual(review["decisions"]["opens_approved"], 1)
        self.assertEqual(review["account"]["opened_plans_filled"], 0)
        self.assertEqual(review["account"]["trading_net_usd"], "0")

    def test_missing_answer_is_not_wait_or_rejected(self):
        self.setup([mark(0), book(0), clock(500)])
        review = self.run_for()["review"]
        self.assertEqual(review["decisions"]["blocked"], 1)
        self.assertEqual(review["decisions"]["accepted"], 0)
        self.assertEqual(review["decisions"]["rejected"], 0)
        self.assertEqual(review["decisions"]["wait_entry_allowed"], 0)

    def test_stale_position_does_not_look_like_a_zero_float(self):
        self.setup([mark(0), book(0), clock(5000)], answer("OPEN"))
        account = self.run_for()["review"]["account"]
        self.assertIsNone(account["unrealized_usd"])
        self.assertIsNone(account["trading_net_usd"])
        self.assertLess(D(account["booked_net_usd"]), 0)
        self.assertEqual(D(account["booked_net_usd"]), -D(account["fees_usd"]))

    def test_early_short_exit_and_reentry_have_independent_costs_and_stops(self):
        self.args.trader = "proactive"
        self.setup(
            [
                mark(0),
                book(0),
                mark(180010, "48050"),
                book(180010, "48049", "48051"),
                mark(360020, "48140"),
                book(360020, "48139", "48141"),
                clock(360500),
            ],
            answer("OPEN", direction="SHORT", limit_px="47999", next_min=3),
            answer("CLOSE", held=True, plan_state="invalid", limit_px="48051", next_min=3),
            answer("OPEN", direction="SHORT", limit_px="48139", why="新一轮上攻回落"),
        )
        report = self.run_for()
        self.assertEqual([r["action"] for r in report["decisions"]], ["OPEN", "CLOSE", "OPEN"])
        first, exit_fill, second = self.state.fills
        self.assertEqual(first["plan_id"], exit_fill["plan_id"])
        self.assertNotEqual(first["plan_id"], second["plan_id"])
        self.assertIn("硬止损锁定48499", self.frames[1]["messages"][-1]["content"])
        self.assertIn("回合已结束", self.frames[2]["messages"][-1]["content"])
        self.assertEqual(self.state.plan.stop, D("48639"))
        review = report["review"]
        self.assertEqual(review["account"]["qty_btc"], "-0.01")
        self.assertEqual(review["account"]["opened_plans_filled"], 2)
        self.assertEqual(review["closed"]["losses"], 1)
        loss = D("0.52") + first["fee"] + exit_fill["fee"]
        self.assertEqual(D(review["closed"]["net_usd"]), -loss)
        self.assertEqual(D(review["account"]["booked_net_usd"]), -loss - second["fee"])

    def test_independent_watch_crossing_during_response_waits_for_minimum(self):
        external = line(
            20,
            "watch",
            dict(conditions=[dict(id="alarm", metric="mark", operator=">=", value="48030")]),
            venue="system",
            exchange_ms=None,
        )
        self.setup(
            [
                mark(0),
                book(0),
                external,
                mark(30, "48037"),
                mark(40, "48011"),
                clock(300),
                clock(182000),
            ],
            answer(delay=100, next_min=10),
            answer(),
        )
        self.run_for(6)
        report = self.run_for(resume=True)
        self.assertEqual([w["at_ms"] - T for w in report["wakeups"]], [0, 180100])
        self.assertIn("mark>=48030 当时48037", self.frames[1]["messages"][-1]["content"])

    def test_transient_crossing_survives_timeout_and_restart_until_acknowledged(self):
        self.setup(
            [
                mark(0),
                book(0),
                mark(450, "48037"),
                mark(500, "48011"),
                mark(180000, "48011"),
                book(180000, "48010", "48012"),
                clock(180520),
                clock(182000),
            ],
            answer("OPEN", next_min=10, watch=[dict(metric="mark", operator=">=", value="48030")]),
            answer(held=True, delay=700),
            answer(held=True),
            dict(kind="Switch", offset_ms=181000, model="qwen"),
            answer(held=True),
            retry_ms=50,
        )
        self.run_for(7)
        report = self.run_for(resume=True)
        self.assertEqual(
            [w["reasons"] for w in report["wakeups"]], [["STARTUP"], ["watch"], ["RETRY"], ["HANDOVER"]]
        )
        message = self.frames[2]["messages"][-1]["content"]
        self.assertIn("未确认历史(180110ms前)", message)
        self.assertIn("mark>=48030 当时48037", message)
        self.assertIn("标记48011", message)
        self.assertNotIn("未确认历史", self.frames[3]["messages"][-1]["content"])

    def test_bad_future_style_is_rejected_before_any_ledger_write(self):
        self.setup(
            [mark(0), book(0), mark(350, "47400"), clock(900)],
            answer("OPEN"),
            dict(kind="Switch", offset_ms=240, style="买" * 2731),
            answer(held=True),
        )
        self.args.tokenizer = self.args.script
        with (
            patch("fly.decision.__main__.tokenizer", return_value=lambda text: len(text) * 4),
            self.assertRaisesRegex(ValueError, "INVALID_STYLE"),
        ):
            self.run_for()
        self.assertFalse(self.ledger.exists())
        self.assertEqual([r["event"] for r in self.log()], ["START", "FAILED"])

    def test_input_limit_defers_without_losing_a_fixture_or_reserving_cost(self):
        self.setup([clock(0), clock(300050)], answer(), daily_limit="0.03")
        self.args.tokenizer = self.args.script
        self.args.max_input = 200

        def count(value):
            return 500 if "唤醒=实验启动" in value else 5

        with patch("fly.decision.__main__.tokenizer", return_value=count):
            report = self.run_for()
        self.assertEqual([w["blocked"] for w in report["wakeups"]], ["INPUT_LIMIT", None])
        self.assertEqual(report["review"]["decisions"]["blocked"], 1)
        self.assertEqual(report["review"]["decisions"]["wait_flat_restricted"], 1)
        self.assertEqual(report["wakeups"][1]["reasons"], ["RECOVERY"])
        self.assertEqual(next(iter(report["budget"]["days"].values()))["requests"], 1)
        self.assertEqual(self.frames[0]["messages"], [])
        self.assertEqual(report["decisions"][0]["snapshot_ms"], T + 300000)

    def test_consumed_paper_depth_is_not_a_fresh_offer(self):
        self.setup(
            [mark(0), book(0, sell_qty="0.01"), clock(500)],
            answer("OPEN"),
            dict(kind="Switch", offset_ms=200, model="qwen"),
            answer(held=True),
        )
        self.run_for()
        self.assertIn("已耗尽", self.frames[1]["messages"][2]["content"])

    def test_budget_denial_and_no_later_reply_cannot_disable_stop(self):
        self.setup(
            [mark(0), book(0), mark(350, "47400"), clock(900)],
            answer("OPEN"),
            dict(kind="Switch", offset_ms=240, model="qwen"),
            answer("ADD", held=True),
            daily_limit="0.03",
        )
        result = self.run_for()
        self.assertEqual([x["blocked"] for x in result["wakeups"]], [None, "BUDGET_EXHAUSTED"])
        self.assertEqual(len(self.state.fills), 2)
        self.assertEqual(self.state.rounds[0]["reason"], "STOP")
        day = next(iter(result["budget"]["days"].values()))
        self.assertEqual((day["requests"], day["denied"], day["spent"]), (1, 1, "0.01"))
        self.assertEqual(len(result["decisions"]), 1)

    def test_midnight_releases_budget_and_keeps_rejected_answer_unread(self):
        end = (T // 86400000 + 1) * 86400000
        start = end - 300
        a = clock(0)
        a["recv_ms"] = start
        b = clock(0)
        b["recv_ms"] = end + 100
        self.setup(
            [a, b],
            answer(),
            dict(kind="Switch", offset_ms=20, model="qwen"),
            answer(why="新预算"),
            daily_limit="0.03",
        )
        out = self.run_for()
        self.assertEqual([w["blocked"] for w in out["wakeups"]], [None, "BUDGET_EXHAUSTED", None])
        self.assertEqual(out["decisions"][-1]["snapshot_ms"], end)
        self.assertEqual(out["decisions"][-1]["notes"]["why"], "新预算")
        self.assertEqual(len(out["budget"]["days"]), 2)

    def test_empty_timeout_and_new_prompt_on_retry_with_budget(self):
        empty = dict(
            kind="Answer",
            delay_ms=10,
            maximum="0.03",
            actual="0.02",
            choice=dict(
                finish_reason="stop", message=dict(content="", reasoning_content="never-log-this")
            ),
        )
        valid = answer()
        valid["reply"].pop("next_min")
        self.setup(
            [mark(0), book(0), book(80, "47998", "48000"), clock(1400)],
            empty,
            answer(delay=890),
            valid,
            retry_ms=50,
            max_retries=2,
            daily_limit="0.10",
        )
        result = self.run_for()
        self.assertEqual([x["at_ms"] - T for x in result["wakeups"]], [0, 60, 660])
        self.assertEqual([x["attempt"] for x in result["decisions"]], [0, 1, 2])
        self.assertEqual([x["reason"] for x in result["decisions"]], ["EMPTY", "REPLY_TIMEOUT", None])
        self.assertEqual(next(iter(result["budget"]["days"].values()))["spent"], "0.06")
        self.assertEqual(result["next_check_ms"], T + 670 + 300000)
        self.assertEqual(len({f["id"] for f in self.frames}), 3)
        self.assertIn("47998", self.frames[2]["messages"][2]["content"])
        self.assertEqual(result["previous"], self.frames[2]["cut"])
        self.assertNotIn(b"never-log-this", self.ledger.read_bytes())
        events = self.log()
        self.assertNotIn("never-log-this", str(events))
        self.assertEqual([r["reason"] for r in events if r["event"] == "SCHEDULED"], ["RETRY", "RETRY"])
        self.assertEqual(
            [r.get("reason") for r in events if r["event"] == "DECISION_RESULT"],
            ["EMPTY", "REPLY_TIMEOUT", None],
        )

    def test_no_fast_retry_after_veto_or_exhausted_transport(self):
        failure = dict(kind="Answer", delay_ms=10, error="TRANSPORT_ERROR")
        self.setup(
            [mark(0), book(0), clock(2000)],
            failure,
            failure,
            answer("OPEN"),
            max_retries=1,
            retry_ms=50,
        )
        out = self.run_for()
        self.assertEqual([d["reason"] for d in out["decisions"]], ["TRANSPORT_ERROR"] * 2)
        self.assertFalse(self.state.orders)

    def test_wrong_snapshot_never_retried_as_order(self):
        self.setup([mark(0), book(0), clock(3000)], answer("OPEN", id="wrong"), answer("OPEN"))
        out = self.run_for()
        self.assertEqual([d["reason"] for d in out["decisions"]], ["WRONG_ID"])
        self.assertFalse(self.state.orders)

    def test_restart_mid_request_reclaims_no_unknown_cost_and_never_executes_it(self):
        self.setup(
            [mark(0), book(0), clock(50), book(100), clock(900)],
            answer("OPEN", delay=150),
            answer(),
            daily_limit="0.06",
        )
        part = self.run_for(3)
        self.assertIsNotNone(part["in_flight"])
        self.assertEqual(part["review"]["decisions"]["in_flight"], 1)
        self.assertEqual(part["previous"]["batch"], 0)
        result = self.run_for(resume=True)
        self.assertFalse(self.state.orders)
        self.assertEqual([d["reason"] for d in result["decisions"]], ["INTERRUPTED", None])
        self.assertEqual(result["review"]["decisions"]["rejected"], 1)
        self.assertEqual(result["review"]["decisions"]["wait_entry_allowed"], 1)
        day = next(iter(result["budget"]["days"].values()))
        self.assertEqual((day["unknown"], day["spent"], day["reserved"]), (1, "0.04", "0"))
        self.assertIn("INTERRUPTED", self.frames[1]["messages"][2]["content"])
        self.assertEqual(self.run_for(resume=True), result)

    def test_atomic_failure_rolls_back_command_and_its_ack(self):
        self.setup([mark(0), book(0), clock(900)], answer("OPEN"), answer())
        original = Store._stage_decisions

        def fault(store, checkpoint, log):
            original(store, checkpoint, log)
            if "result" in log:
                raise sqlite3.OperationalError("failure between write and commit")

        with (
            patch.object(Store, "_stage_decisions", fault),
            self.assertRaises(sqlite3.OperationalError),
        ):
            self.run_for()
        events = self.log()
        self.assertEqual(
            [r["event"] for r in events], ["START", "INITIALIZED", "SNAPSHOT", "BATCH_FAILED", "FAILED"]
        )
        self.assertNotIn("failure between", str(events))
        self.assertEqual(events[-1]["error_type"], "OperationalError")
        with Store(self.ledger, readonly=True) as db:
            self.assertTrue(db.verify())
            self.assertEqual(db.last_batch, 1)
            self.assertEqual(db.decision_checkpoint()["recorder"]["previous"]["batch"], 0)
            self.assertFalse(db.state.orders)
        self.run_for(resume=True)
        self.assertFalse(self.state.orders)

    def test_script_change_corruption_and_split_group_are_rejected(self):
        self.setup([mark(0), book(0), clock(200)], answer())
        with self.assertRaisesRegex(ValueError, "SPLIT_TIME_GROUP"):
            self.run_for(1)
        self.run_for(2)
        self.args.script.write_text(self.args.script.read_text() + "\n")
        with self.assertRaisesRegex(ValueError, "SESSION_INPUT_CHANGED"):
            self.run_for(resume=True)
        with sqlite3.connect(self.ledger) as db:
            db.execute("UPDATE decision_log SET payload='{}'")
        with self.assertRaisesRegex(ValueError, "CORRUPT_DECISION_LOG"):
            Store(self.ledger, readonly=True)

    def test_local_calendar_replay_hides_later_schedule_and_pins_file_across_resume(self):
        from tests.test_calendar_session import schedule

        self.setup(
            [mark(0), book(0), clock(100), mark(180010), book(180010), clock(180100)],
            answer(next_min=3),
            answer(),
        )
        path = self.path / "calendar.json"
        schedule(path, T + 10 * 60000, T + 500)
        self.run_for(3)
        self.assertNotIn("calendar", self.frames[0])
        report = self.run_for(resume=True)
        self.assertEqual([w["reasons"] for w in report["wakeups"]], [["STARTUP"], ["SCHEDULED"]])
        self.assertEqual(self.frames[-1]["calendar"]["phase"], "IMMINENT")
        schedule(path, T + 60 * 60000, T + 200000)
        with self.assertRaisesRegex(ValueError, "SESSION_INPUT_CHANGED"):
            self.run_for(resume=True)

    def test_calendar_correction_invalidates_old_add_and_partial_protection_survives_restart(self):
        self.args.script = ROOT / "tests/fixtures/session.jsonl"
        self.args.news_db = self.path / "news.sqlite"
        self.args.timeout_ms = 5000
        with News(self.args.news_db, create=True) as db:
            ingest(db, ROOT / "tests/news/scenarios/briefing.jsonl")
        market_replay(self.args.db, SCRIPT.with_name("calendar_stop.jsonl"))
        self.run_for(12)
        self.assertEqual(self.state.account.qty, D("0.006"))
        self.assertEqual(self.state.plan.exit_reason, "STOP")
        out = self.run_for(resume=True)
        self.assertEqual(
            [w["reasons"][0] for w in out["wakeups"]],
            [
                "STARTUP",
                "CALENDAR_APPROACHING",
                "NEWS_URGENT",
                "NEWS_CORRECTION",
                "RETRY",
                "CALENDAR_RELEASE",
                "CALENDAR_RELEASE",
            ],
        )
        self.assertEqual(out["decisions"][2]["reason"], "STALE_REQUEST")
        self.assertFalse(out["additions"])
        self.assertEqual(
            [f["qty"] for f in self.state.fills], list(map(D, ["0.01", "0.004", "0.002", "0.004"]))
        )
        self.assertEqual(self.state.account.qty, 0)
        self.assertEqual(out["review"]["closed"]["net_usd"], "-4.6241217")
        self.assertEqual(out["review"]["account"]["trading_net_usd"], "-4.6241217")
        self.assertEqual(out["review"]["closed"]["uncertain_rounds"], 1)
        self.assertIn("止损触发", self.frames[5]["messages"][2]["content"])
        self.assertIn("回合已结束", self.frames[5]["messages"][2]["content"])
        self.assertNotIn("2.9", self.frames[4]["messages"][2]["content"])
        self.assertIn("2.9", self.frames[5]["messages"][2]["content"])
        self.assertIn("2.8", self.frames[6]["messages"][2]["content"])
        events = self.log()
        self.assertEqual(sum(r["event"] == "FILL" for r in events), 4)
        self.assertEqual(sum(r["event"] == "RESTORED" for r in events), 1)
        self.assertEqual(
            [r["command_id"] for r in events if r["event"] == "SNAPSHOT"],
            [r["command_id"] for r in out["decisions"]],
        )
        self.assertNotIn("模拟开仓", str(events))
        self.assertNotIn("买方承接消失", str(events))
        self.assertNotIn("messages", str(events))
        old = self.args.out
        self.args.out = self.path / "whole"
        self.ledger = self.args.out / "paper.sqlite"
        self.assertEqual(out, self.run_for())
        self.assertEqual(
            {f.name: f.read_bytes() for f in old.glob("*.json")},
            {f.name: f.read_bytes() for f in self.args.out.glob("*.json")},
        )
