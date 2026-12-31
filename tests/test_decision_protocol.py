"""End-to-end v2 checks. No credentials, network, or trade-capable adapter."""

import json
import tempfile
import unittest
from argparse import Namespace
from decimal import Decimal as D
from pathlib import Path

from fly.decision.__main__ import replay
from fly.decision.context import Frozen
from fly.decision.ledger import addition_history
from fly.decision.prompt import render
from fly.decision.protocol import Gate
from fly.decision.recorder import Recorder
from fly.market.journal import replay as archive
from fly.market.model import Policy, canonical
from fly.market.paper import simulate
from fly.store import Store
from fly.wake import WakePolicy
from tests.market.test_paper import T, SCRIPT, book, gap, mark, trade, stream
from tests.market.test_wake import clock

EXAMPLE = Path(__file__).parent / "fixtures/replies.jsonl"


def reply(at, action="WAIT", *, delay=10, held=False, **fields):
    data = dict(id="$snapshot", action=action, why="验证执行", next_min=5)
    if held:
        data["plan_state"] = "valid"
    if action == "WAIT":
        data.update(review="下一次复核")
    else:
        data.update(ttl_ms=5000)
    if action == "OPEN":
        plan = fields.get("plan") or {}
        if isinstance(plan, dict) and "stop_mark_px" in plan and "risk_usd" not in plan:
            data["leverage"] = 5
        data.update(
            direction="LONG",
            plan=dict(allow_adverse_add=False, max_added_qty="0"),
            invalid_if="买盘消失",
        )
    if action not in ("CANCEL", "WAIT") and "legs" not in fields:
        data.update(
            qty="0.01", execution="IOC", limit_px="48005" if action in ("OPEN", "ADD") else "47990"
        )
    return dict(kind="Reply", offset_ms=at, delay_ms=delay, reply=dict(data, **fields))


def raw(data):
    return dict(finish_reason="stop", message=dict(content=json.dumps(data)))


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.init, self.old = map(json.loads, SCRIPT.read_text().splitlines())
        self.serial = 0

    def paper(self, *items, replies, wake_policy=None, **options):
        self.serial += 1
        path = self.root / "script.jsonl"
        self.db = self.root / f"paper{self.serial}.sqlite"
        path.write_text("".join(json.dumps(row) + "\n" for row in (self.init, *replies)))
        self.frames = []
        self.rec = Recorder(lambda f, r: self.frames.append((f, r)), **options)
        out = simulate(
            stream(*items), path, self.db, policy=Policy(), recorder=self.rec, wake_policy=wake_policy
        )
        with Store(self.db, readonly=True) as db:
            self.assertTrue(db.verify())
            self.state = db.state
            self.records = list(db.records())
        return out

    def test_complete_lifecycle_can_close_at_loss_and_reopen_only_after_flat(self):
        out = self.paper(
            mark(0),
            book(0),
            book(250),
            book(500),
            book(750),
            book(1000),
            clock(1400),
            replies=[
                reply(10, "OPEN", plan=dict(allow_adverse_add=True, max_added_qty="0.005")),
                reply(300, "ADD", held=True, qty="0.005"),
                reply(550, "REDUCE", held=True, qty="0.007"),
                reply(800, "CLOSE", held=True, qty="0.008", plan_state="invalid"),
                reply(1050, "OPEN", direction="SHORT", limit_px="47998"),
            ],
        )
        self.assertEqual([d["outcome"] for d in out["decisions"]], ["APPROVED"] * 5)
        self.assertEqual(self.state.account.qty, D("-0.01"))
        self.assertLess(self.state.rounds[0]["net"], 0)
        self.assertEqual(len([r for r in self.records if r["kind"] == "STOP_LOCKED"]), 2)
        self.assertEqual(len(self.state.fills), 5)
        self.assertNotIn("净亏损限制", self.frames[2][1]["messages"][-1]["content"])
        self.assertIn("买盘消失", self.frames[2][1]["messages"][-1]["content"])
        self.assertEqual(self.frames[4][0].facts["opening"], None)

    def test_reference_is_local_to_one_round_and_allows_early_exit(self):
        out = self.paper(
            mark(0),
            book(0),
            book(250),
            book(500),
            book(750),
            book(1000),
            clock(1400),
            replies=[
                reply(10, "OPEN", basis_tf="4h", horizon_min=720, next_min=3, why="突破区间"),
                reply(300, "WAIT", held=True, why="缩量但站稳"),
                reply(550, "CLOSE", held=True, why="重新跌回区间", plan_state="invalid"),
                reply(800, "OPEN", direction="SHORT", limit_px="47998"),
                reply(1050, held=True),
            ],
        )
        initial = out["decisions"][0]
        self.assertEqual(initial["next_min"], 3)
        self.assertEqual(initial["notes"]["horizon_min"], 720)
        self.assertEqual(initial["notes"]["basis_tf"], "4h")
        self.assertEqual(self.state.account.qty, D("-0.01"))
        self.assertEqual(out["decisions"][2]["outcome"], "APPROVED")
        self.assertIn("basis_tf", self.frames[0][1]["messages"][2]["content"])
        for frame, item in self.frames[1:3]:
            self.assertEqual(frame.facts["opening"]["notes"], initial["notes"])
            body = item["messages"][2]["content"]
            for phrase in ('"basis_tf":"4h"', '"horizon_min":720', "突破区间", "勿仅因缩量"):
                self.assertIn(phrase, body)
        self.assertIn("缩量但站稳", self.frames[2][1]["messages"][2]["content"])
        self.assertIsNone(self.frames[3][0].facts["opening"])
        self.assertNotIn("horizon_min", self.frames[4][0].facts["opening"]["notes"])
        self.assertNotIn("突破区间", self.frames[4][1]["messages"][2]["content"])

        # A previously captured v2 frame must not advertise the new optional fields.
        old = self.frames[0][0].facts
        del old["protocol"]["entry_reference"]
        previous = render(Frozen(canonical(old)))
        self.assertNotIn("basis_tf", previous["messages"][2]["content"])
        self.assertNotEqual(previous["snapshot_hash"], self.frames[0][1]["snapshot_hash"])

    def test_cancel_after_partial_fill_allows_only_actual_remainder(self):
        out = self.paper(
            mark(0),
            book(0, buy_qty="0.002"),
            trade(400, "a", "0.004"),
            book(450),
            trade(530, "b", "0.003"),
            book(545),
            clock(980),
            replies=[
                reply(100, "OPEN", execution="ALO", limit_px="47999", rest_ttl_ms=180000),
                reply(500, "CANCEL", held=True, order_id="o1", review_after_cancel=True),
                reply(550, "ADD", held=True, qty="0.008", replaces_order_id="o1"),
                reply(580, "ADD", held=True, qty="0.005"),
                reply(610, "ADD", held=True, qty="0.005", replaces_order_id="o1"),
                reply(810, "ADD", held=True, qty="0.005", replaces_order_id="o1"),
            ],
        )
        self.assertEqual(
            [d["reason"] for d in out["decisions"]][2:],
            ["REPLACEMENT_TOO_LARGE", "REPLACEMENT_REQUIRED", "OK", "NOT_ALLOWED"],
        )
        self.assertEqual(self.state.account.qty, D("0.01"))
        self.assertEqual(self.state.plan.added, D(0))
        self.assertEqual(len(self.state.live()), 0)
        self.assertIn("实撤0.005", self.frames[2][1]["messages"][2]["content"])
        initial, replacement = self.state.orders.values()
        self.assertEqual(replacement.parent, initial.order_id)
        self.assertEqual(replacement.intent_id, initial.intent_id)
        self.assertEqual(addition_history(self.state), [])
        self.assertEqual(self.state.plan.stop, D(47499))

    def test_micro_moves_and_split_fills_are_visible_without_a_new_strategy_threshold(self):
        plan = dict(allow_adverse_add=True, max_added_qty="0.01")
        leg = dict(execution="IOC", qty="0.002", limit_px="48001")
        result = self.paper(
            mark(0),
            book(0),
            mark(300, "47999"),
            book(300, "47998", "48000"),
            mark(600, "47998"),
            book(600, "47997", "47999"),
            book(900),
            clock(980),
            replies=[
                reply(10, "OPEN", plan=plan),
                reply(320, "ADD", held=True, legs=[leg, dict(leg, limit_px="48002")]),
                reply(620, "ADD", held=True, qty="0.003", limit_px="47999"),
                reply(920, "ADD", held=True, qty="0.005", limit_px="48002"),
            ],
        )
        self.assertEqual([d["reason"] for d in result["decisions"]], ["OK", "OK", "OK", "ADD_LIMIT"])
        a, b = addition_history(self.state)
        self.assertEqual(a["filled"], D("0.004"))
        self.assertEqual(b["interval_ms"], 300)
        self.assertLess(b["move_since_prior_add_bps"], 0)
        self.assertEqual(self.state.plan.added, D("0.007"))
        body = self.frames[3][1]["messages"][2]["content"]
        self.assertIn("独立加仓已批2次(提交时逆势2)", body)
        self.assertIn("why说明新增证据", body)

    def test_unfilled_replacement_reuses_plan_and_must_match_direction(self):
        result = self.paper(
            mark(0),
            book(0),
            clock(900),
            replies=[
                reply(100, "OPEN", execution="ALO", limit_px="47999", rest_ttl_ms=10000),
                reply(300, "CANCEL", order_id="o1", review_after_cancel=True),
                reply(340, "OPEN", direction="SHORT", limit_px="47998", replaces_order_id="o1"),
                reply(400, "OPEN", replaces_order_id="o1"),
            ],
        )
        self.assertEqual(
            [d["reason"] for d in result["decisions"]], ["OK", None, "INVALID_REPLACEMENT", "OK"]
        )
        original, replacement = self.state.orders.values()
        self.assertEqual(original.plan_id, replacement.plan_id)
        self.assertEqual(replacement.parent, original.order_id)

    def test_multi_leg_is_one_approval_and_one_bad_price_rejects_whole_batch(self):
        first = dict(execution="ALO", qty="0.005", limit_px="47998", rest_ttl_ms=50000)
        plan = dict(allow_adverse_add=True, max_added_qty="0.005")
        for price, ok in (("47997.1", False), ("47997", True)):
            out = self.paper(
                mark(0),
                book(0),
                clock(300),
                replies=[reply(10, "OPEN", plan=plan, legs=[first, dict(first, limit_px=price)])],
            )
            self.assertEqual(out["decisions"][0]["reason"], "OK" if ok else "PRICE_PRECISION")
            self.assertEqual(len(self.state.orders), 2 if ok else 0)
            if ok:
                a, b = self.state.live()
                self.assertNotEqual(a.intent_id, b.intent_id)
                self.assertEqual(a.command_id, b.command_id)
                self.assertEqual(a.batch_id, b.batch_id)

    def test_emergency_full_close_retires_reserved_tp_never_trades_beyond_limit(self):
        plan = dict(
            allow_adverse_add=False,
            max_added_qty="0",
            take_profit=dict(limit_px="48400", rest_ttl_ms=60000),
        )
        out = self.paper(
            mark(0),
            book(0),
            book(400, sell_qty="1", buy_qty="0.004"),
            clock(800),
            replies=[reply(10, "OPEN", plan=plan), reply(450, "CLOSE", held=True)],
        )
        self.assertEqual([d["reason"] for d in out["decisions"]], ["OK", "OK"])
        self.assertEqual(self.frames[1][0].facts["protocol"]["reducible"], "0")
        self.assertEqual(self.state.account.qty, D("0.006"))
        self.assertEqual(self.state.plan.stop, D("47501"))
        self.assertFalse(self.state.live())
        self.assertIn("部分成交", self.frames[-1][1]["messages"][-1]["content"])

    def test_no_ack_when_rejected_by_risk_or_protocol(self):
        out = self.paper(
            mark(0),
            book(0),
            clock(900),
            replies=[
                reply(10, "OPEN", qty="1"),
                reply(200, "OPEN", config_version=2),
                reply(400, id="wrong"),
                reply(500, "CANCEL", order_id="o1"),
                reply(600, "OPEN", ttl_ms=110),
            ],
        )
        self.assertEqual(out["decisions"][0]["outcome"], "REJECTED")
        self.assertEqual(
            [d["reason"] for d in out["decisions"][1:]],
            ["INVALID_FIELDS", "WRONG_ID", "NOT_ALLOWED", "EXPIRED"],
        )
        self.assertFalse(self.state.orders)
        self.assertIsNone(out["next_check_ms"])
        self.assertTrue(all(r["previous"]["batch"] == 0 for _, r in self.frames))
        self.assertIn("WRONG_ID", self.frames[-1][1]["messages"][-1]["content"])

    def test_new_wake_supersedes_even_unchanged_account_and_input_cap_cannot_dispatch(self):
        for options, reason in [
            ({}, "STALE_REQUEST"),
            (dict(count=lambda _: 10, max_input=10), "INPUT_LIMIT"),
        ]:
            out = self.paper(
                mark(0),
                book(0),
                clock(700),
                replies=[reply(10, "OPEN", delay=390), reply(200)],
                **options,
            )
            self.assertEqual(out["decisions"][0]["reason"], "STALE_REQUEST")
            self.assertEqual(out["decisions"][1]["reason"], None if not options else reason)
            self.assertFalse(self.state.orders)
            self.assertEqual(
                self.frames[-1][1]["previous"]["batch"],
                self.frames[1][1]["cut"]["batch"] if not options else 0,
            )

    def test_timeout_empty_truncation_and_forbidden_raw_placeholder(self):
        incomplete = raw(reply(0)["reply"])
        out = self.paper(
            mark(0),
            book(0),
            clock(800),
            timeout_ms=100,
            replies=[
                reply(10, "OPEN", delay=100),
                *[
                    dict(kind="Reply", offset_ms=200 + 100 * i, delay_ms=10, choice=choice)
                    for i, choice in enumerate(
                        [
                            dict(incomplete, finish_reason="length"),
                            raw({}),
                            incomplete,
                            dict(
                                finish_reason="stop",
                                message=dict(content="", reasoning_content="private"),
                            ),
                        ]
                    )
                ],
            ],
        )
        self.assertEqual(
            [d["reason"] for d in out["decisions"]],
            ["REPLY_TIMEOUT", "TRUNCATED", "WRONG_ID", "WRONG_ID", "EMPTY"],
        )
        self.assertNotIn("private", str(out) + str(self.frames))
        self.assertIsNone(out["next_check_ms"])
        self.assertFalse(self.state.orders)

    def test_duplicate_accepted_wait_blocked_live_and_after_db_recovery(self):
        self.paper(mark(0), book(0), clock(100), replies=[reply(10)])
        frame, item = self.frames[0]
        gate = Gate()
        ticket = gate.issue(frame)
        choice = raw(dict(reply(10)["reply"], id=item["id"]))
        with self.assertRaisesRegex(ValueError, "ALREADY_PROCESSED"):
            gate.receive(ticket, choice, state=self.state, market={})
        with self.assertRaisesRegex(ValueError, "STALE_REQUEST"):
            gate.receive(ticket, choice, state=self.state, market={})
        self.assertEqual(len([r for r in self.records if r["kind"] == "WAIT"]), 1)

    def test_timeout_without_any_return_in_observation_window(self):
        out = self.paper(
            mark(0), book(0), clock(200), timeout_ms=100, replies=[reply(10, "OPEN", delay=5000)]
        )
        result = out["decisions"][0]
        self.assertEqual(result["deadline_ms"], T + 110)
        self.assertEqual(result["reason"], "REPLY_TIMEOUT")
        self.assertIsNone(result["response_ms"])
        self.assertIsNone(result["action"])
        self.assertIn("REPLY_TIMEOUT", self.frames[-1][1]["messages"][2]["content"])
        self.assertFalse(self.state.orders)

    def test_same_tick_stop_cannot_be_overridden_by_reply(self):
        out = self.paper(
            mark(0),
            book(0),
            mark(510, "47400"),
            clock(950),
            replies=[
                reply(10, "OPEN", plan=dict(allow_adverse_add=True, max_added_qty="0.02")),
                reply(500, "ADD", held=True),
            ],
        )
        self.assertEqual(out["decisions"][-1]["reason"], "STALE_DECISION")
        self.assertEqual(self.state.account.qty, D(0))
        self.assertEqual(len(self.state.fills), 2)
        self.assertIn("止损触发", self.frames[-1][1]["messages"][2]["content"])

    def test_same_adverse_path_allows_discretion_without_moving_independent_stop(self):
        plan = dict(allow_adverse_add=True, max_added_qty="0.01")
        opening = reply(10, "OPEN", plan=plan)
        for action, fields, remaining in [
            ("WAIT", {}, "0.01"),
            ("ADD", {"limit_px": "47901"}, "0.02"),
            ("REDUCE", {"qty": "0.004", "limit_px": "47899"}, "0.006"),
            ("CLOSE", {"limit_px": "47899"}, "0"),
        ]:
            with self.subTest(action=action):
                result = self.paper(
                    mark(0),
                    book(0),
                    mark(300, "47900"),
                    book(300, "47899", "47901"),
                    book(600, "47899", "47901"),
                    mark(800, "47500"),
                    book(800, "47499", "47501"),
                    clock(1050),
                    replies=[
                        opening,
                        reply(350, action, held=True, **fields),
                        reply(650, held=action != "CLOSE"),
                    ],
                )
                f, item = self.frames[1]
                self.assertTrue({"WAIT", "ADD", "REDUCE", "CLOSE"}.issubset(item["actions"]))
                self.assertIn("自主判断提前止损", item["messages"][2]["content"])
                self.assertIn("若按硬线成交余仓估净", item["messages"][2]["content"])
                self.assertEqual(D(f.facts["protocol"]["position"]), D("0.01"))
                after = self.frames[2][0].facts
                self.assertEqual(D(after["protocol"]["position"]), D(remaining))
                if action == "ADD":
                    self.assertIn("均价47951", after["ledger"]["lines"][0])
                if action != "CLOSE":
                    self.assertIn("硬止损锁定47501", " ".join(after["ledger"]["lines"]))
                self.assertEqual(self.state.account.qty, 0)
                self.assertEqual(
                    result["excursions"][0]["exit_reason"], "FLAT" if action == "CLOSE" else "STOP"
                )
                self.assertEqual(
                    len([r for r in self.records if r["kind"] == "STOP_TRIGGERED"]),
                    int(action != "CLOSE"),
                )

    def test_only_full_current_market_can_authorize_open_on_return(self):
        self.paper(mark(0), book(0), clock(50), replies=[reply(10, id="wrong")])
        frame, item = self.frames[0]
        choice = raw(dict(reply(10, "OPEN")["reply"], id=item["id"]))
        for market in ({}, None, dict(source="cached_observation")):
            gate = Gate()
            with self.assertRaisesRegex(ValueError, "STALE_EXECUTION"):
                gate.receive(gate.issue(frame), choice, state=self.state, market=market)

    def test_wait_watch_and_schedule_only_follow_committed_decisions(self):
        out = self.paper(
            mark(0),
            book(0),
            clock(180050),
            replies=[reply(10, watch=[dict(metric="mid", operator=">=", value="48000")])],
        )
        self.assertEqual(out["wakeups"][0]["at_ms"], T + 180020)
        self.assertIn("条件命中", self.frames[1][1]["messages"][2]["content"])
        self.assertIsNone(out["next_check_ms"])

    def test_same_tick_stall_has_priority_over_stale_close(self):
        out = self.paper(
            mark(0),
            book(0, buy_qty="0.002"),
            trade(400, "a", "0.004"),
            book(450),
            clock(1100),
            wake_policy=WakePolicy(stall_ms=500),
            replies=[
                reply(100, "OPEN", execution="ALO", limit_px="47999", rest_ttl_ms=180000),
                reply(700, "CLOSE", delay=200, qty="0.002", held=True),
            ],
        )
        self.assertEqual(out["decisions"][-1]["reason"], "STALE_REQUEST")
        self.assertEqual(out["wakeups"][0]["reasons"], ["ALO_STALLED"])
        self.assertEqual(self.state.account.qty, D("0.002"))
        self.assertEqual(self.state.live()[0].remaining, D("0.008"))

    def test_ignored_quote_during_gap_cannot_execute_exit(self):
        self.init["payload"]["position"] = dict(qty="0.01", entry_px="48001")
        self.paper(
            mark(0),
            book(0),
            gap(201, "book"),
            book(202),
            clock(400),
            replies=[reply(190, "CLOSE", held=True)],
        )
        self.assertEqual(self.state.account.qty, D("0.01"))
        self.assertFalse(self.state.fills)
        self.assertIn("Book", self.state.gaps)

    def test_real_echoed_id_and_reasoning_is_not_replayed(self):
        self.paper(mark(0), book(0), clock(400), replies=[reply(10)])
        item = self.frames[0][1]
        content = dict(reply(10, "OPEN")["reply"], id=item["id"])
        choice = raw(content)
        choice["message"]["reasoning_content"] = "untrusted-text"
        result = self.paper(
            mark(0),
            book(0),
            clock(400),
            replies=[dict(kind="Reply", offset_ms=10, delay_ms=10, choice=choice)],
        )
        self.assertEqual(result["decisions"][0]["reason"], "OK")
        self.assertEqual(self.state.account.qty, D("0.01"))
        self.assertNotIn("untrusted-text", str(self.state) + str(self.frames) + str(result))

    def test_offline_cli_fixture_and_real_receipts_in_followup(self):
        path = self.root / "archive.sqlite"
        archive(path, SCRIPT.with_name("session.jsonl"))
        out = self.root / "evidence"
        index = replay(
            Namespace(
                db=path,
                out=out,
                script=EXAMPLE,
                news_db=None,
                through=None,
                tokenizer=None,
                style=None,
                wake_policy=None,
                max_input=None,
            )
        )
        evidence = json.loads((out / index["decisions"]).read_text())
        self.assertEqual(
            [d["outcome"] for d in evidence["decisions"]], ["APPROVED", "ACCEPTED", "REJECTED"]
        )
        self.assertEqual(evidence["excursions"][0]["exit_reason"], "STOP")
        last = json.loads((out / index["frames"][-1]["file"]).read_text())
        self.assertIn("回合已结束(止损)", last["messages"][2]["content"])
        self.assertNotIn("测试迟到回复", last["messages"][2]["content"])

    def test_scripts_cannot_mix_trusted_commands_with_replies(self):
        with self.assertRaisesRegex(ValueError, "(UNKNOWN_FIELD|REPLY_REQUIRED)"):
            self.paper(mark(0), book(0), clock(900), replies=[reply(10), self.old])
        self.init["payload"]["execution_version"] = 1
        with self.assertRaisesRegex(ValueError, "PROTOCOL_VERSION"):
            self.paper(mark(0), book(0), clock(900), replies=[reply(10)])
