"""Model and ledger boundaries for one AI-selected, program-managed BTC stop."""

from argparse import Namespace
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fly.decision.__main__ import replay
from fly.decision.context import Texts
from fly.decision.prompt import render
from fly.decision.protocol import permissions
from fly.decision.recorder import Recorder
from fly.decision.wire import decode
from fly.market.journal import Archive
from fly.market.model import Policy
from fly.market.paper import simulate
from fly.models import gateway
from fly.store import Store
from fly.strategies import STRATEGIES, payload
from tests.market.test_paper import T, book, gap, mark, stream, trade
from tests.market.test_wake import clock
from tests.test_decision_protocol import reply
from tests.test_decision_wire import BASE, HELD, ITEM, LEG, OPEN, WAIT, choice


PLAN = dict(stop_mark_px="47500")
LEGACY_PLAN = dict(PLAN, risk_usd="20", allow_adverse_add=True, max_added_qty="0.005")
PROTECT = dict(BASE, action="PROTECT", ttl_ms=200, stop_mark_px="47800", plan_state="valid")
ADD = dict(BASE, action="ADD", ttl_ms=3000, plan_state="valid", **LEG)


class WireProtectionTests(TestCase):
    def setUp(self):
        self.flat = dict(ITEM, strategy="conservative")
        self.held = dict(HELD, strategy="conservative", actions=[*HELD["actions"], "PROTECT"])

    def reject(self, obj, item):
        with self.assertRaises(ValueError):
            decode(choice(obj), item)

    def test_model_cannot_supply_internal_reduction_authority(self):
        trim = dict(ADD, action="REDUCE")
        self.assertEqual(decode(choice(trim), self.held), trim)
        self.reject(dict(trim, release_reductions=True), self.held)

    def test_original_strategy_plan_requires_two_positive_decimal_strings(self):
        self.assertEqual(decode(choice(OPEN), ITEM), OPEN)
        self.reject(OPEN, self.flat)
        protected = dict(OPEN, plan=LEGACY_PLAN)
        self.assertEqual(decode(choice(protected), self.flat), protected)
        self.reject(protected, ITEM)
        self.reject(dict(protected, stop_mark_px="47000"), self.flat)
        for name in ("stop_mark_px", "risk_usd"):
            self.reject(dict(OPEN, plan={k: v for k, v in LEGACY_PLAN.items() if k != name}), self.flat)
            for malformed in (0, 20, None, True, "", "-1", "0", "2e1", "NaN"):
                self.reject(dict(OPEN, plan=LEGACY_PLAN | {name: malformed}), self.flat)

    def test_program_budget_still_requires_explicit_valid_stop_and_rejects_extra_mandates(self):
        item = dict(self.flat, program_budget=1, dynamic_add=True)
        protected = dict(OPEN, plan=PLAN)
        self.assertEqual(decode(choice(protected), item), protected)
        self.reject(OPEN, item)
        self.reject(dict(protected, plan=LEGACY_PLAN), item)
        for field in (dict(allow_adverse_add=False), dict(max_added_qty="0")):
            self.reject(dict(protected, plan=PLAN | field), item)
        self.reject(dict(protected, risk_usd="25"), item)
        for malformed in (0, 20, None, True, "", "-1", "0", "2e1", "NaN"):
            self.reject(dict(OPEN, plan=dict(PLAN, stop_mark_px=malformed)), item)

    def test_protect_has_no_order_legs_and_no_hidden_modifications_to_wait(self):
        self.assertEqual(decode(choice(PROTECT), self.held), PROTECT)
        self.reject(PROTECT, HELD)
        self.reject(PROTECT, dict(self.held, strategy=None))
        self.reject(PROTECT, dict(self.held, held=False))
        for field in ("stop_mark_px", "ttl_ms", "plan_state"):
            self.reject({k: v for k, v in PROTECT.items() if k != field}, self.held)
        for extra in (
            LEG,
            dict(legs=[LEG]),
            dict(plan_id="x"),
            dict(risk_usd="12"),
            dict(plan=PLAN),
        ):
            self.reject(PROTECT | extra, self.held)
        self.reject(dict(WAIT, stop_mark_px="47800", plan_state="valid"), self.held)

    def test_atomic_add_protection_is_optional_and_never_per_leg(self):
        self.assertEqual(decode(choice(ADD), self.held), ADD)
        batch = {k: v for k, v in ADD.items() if k not in LEG} | dict(legs=[LEG, LEG])
        for proposal in (ADD, batch):
            protected = dict(proposal, stop_mark_px="47800", min_profit_usd="0.1")
            self.assertEqual(decode(choice(protected), self.held), protected)
            self.reject(protected, HELD)
            self.reject(dict(protected, action="REDUCE"), self.held)
            self.reject(dict(protected, risk_usd="30"), self.held)
            self.reject(dict(protected, min_profit_usd="0"), self.held)
        self.reject(dict(batch, legs=[LEG, dict(LEG, stop_mark_px="47800")]), self.held)


def tighten(at, price):
    return dict(
        kind="Reply",
        offset_ms=at,
        delay_ms=10,
        reply=dict(PROTECT, id="$snapshot", stop_mark_px=price, why="收紧保护"),
    )


class ProtectionContractTests(TestCase):
    def paper(self, *replies, strategy="conservative", quotes=(), legacy=False):
        root = Path(self.enterContext(TemporaryDirectory()))
        script = root / "decisions.jsonl"
        init = dict(kind="Init", payload=payload(strategy))
        if legacy:
            init["payload"]["allow_multiple_resting_orders"] = False
        script.write_text("".join(json.dumps(row) + "\n" for row in (init, *replies)))
        self.cuts = []
        recorder = Recorder(lambda f, item: self.cuts.append((f, item)))
        out = simulate(
            stream(mark(0), book(0), *quotes, clock(1400)),
            script,
            root / "paper.sqlite",
            recorder=recorder,
            policy=Policy(),
        )
        with Store(root / "paper.sqlite", readonly=True) as db:
            self.assertTrue(db.verify())
            self.state = db.state
        return out["decisions"]

    def test_both_fixed_identities_survive_review_and_predict_the_wire_contract(self):
        for strategy, label in zip(STRATEGIES, ("保守型", "积极型")):
            with self.subTest(strategy=strategy):
                self.paper(reply(10), strategy=strategy)
                frozen, item = self.cuts[0]
                self.assertEqual(render(frozen), item)
                self.assertEqual(item["strategy"], strategy)
                self.assertEqual(item["schema"], "decision.2")
                gateway._validate(item)
                system, style, dynamic = [m["content"] for m in item["messages"]]
                self.assertIn(label, system)
                self.assertNotIn("硬止损不可改", system)
                self.assertNotIn("硬止损距首笔", dynamic)
                self.assertIn("stop_mark_px", dynamic)
                self.assertNotIn("risk_usd", dynamic)
                self.assertIn("勿填预算", dynamic)
                self.assertIn("逐次核算可加量", dynamic)
                self.assertNotIn("allow_adverse_add", dynamic)
                self.assertNotIn("max_added_qty", dynamic)
                self.assertIn("首仓留出相应额度", system)
                self.assertIn("单纯浮亏不构成加仓依据", system)
                self.assertEqual("不默认小仓试单" in system, strategy == "aggressive")
                self.assertEqual("风险可开量" in dynamic, strategy == "aggressive")
                self.assertEqual(item["program_budget"], 1)
                self.assertNotIn("PROTECT", item["actions"])
                self.assertIn(Texts.read(trader=strategy).style, style)
                changed = Texts.read(trader=strategy, saved_style="重新评估买卖压力。")
                self.assertEqual(system, changed.system)
                self.assertNotIn(changed.style, style)

    def test_legacy_init_cannot_block_new_ladders_or_immediate_trims(self):
        def target(px, qty="0.002"):
            return dict(execution="ALO", qty=qty, limit_px=str(px), rest_ttl_ms=60000)

        for style in STRATEGIES:
            with self.subTest(style=style):
                decisions = self.paper(
                    reply(10, "OPEN", plan=PLAN),
                    reply(300, "REDUCE", held=True, legs=[target(px) for px in (48500, 48600, 48700)]),
                    reply(550, "REDUCE", held=True, **target(48800, "0.004")),
                    reply(800, "REDUCE", held=True, qty="0.004", limit_px="48190"),
                    strategy=style,
                    quotes=(mark(200, "48200"), book(200, "48199", "48201")),
                    legacy=True,
                )
                self.assertEqual([d["outcome"] for d in decisions], ["APPROVED"] * 4)
                frozen, message = self.cuts[-1]
                self.assertNotIn("multiple", frozen.facts)
                prompt = message["messages"][-1]["content"]
                self.assertIn("多档用legs", prompt)
                self.assertIn("可挂减仓0", prompt)
                self.assertIn("即使挂满", prompt)
                self.assertNotIn("增减各单挂", prompt)
                self.assertEqual(self.state.account.qty, Decimal("0.006"))
                self.assertEqual(self.state.plan.stop, 47500)
                self.assertEqual(sorted(o.limit_px for o in self.state.live()), [48500, 48600, 48700])
                self.assertEqual(self.state.config_version, 1)

    def test_loss_trim_with_fully_reserved_tp_uses_one_position_stop(self):
        plan = dict(PLAN, take_profit=dict(limit_px="48500"))
        for style in STRATEGIES:
            with self.subTest(style=style):
                decisions = self.paper(
                    reply(10, "OPEN", plan=plan),
                    reply(350, "REDUCE", held=True, qty="0.005", limit_px="47890"),
                    strategy=style,
                    quotes=(mark(300, "47900"), book(300, "47899", "47901")),
                )
                self.assertEqual([d["outcome"] for d in decisions], ["APPROVED"] * 2)
                frame, item = self.cuts[1]
                self.assertEqual(Decimal(frame.facts["protocol"]["reducible"]), 0)
                self.assertIn("REDUCE", item["actions"])
                self.assertIn("浮亏也可", item["messages"][-1]["content"])
                self.assertEqual(self.state.account.qty, Decimal("0.005"))
                self.assertLess(self.state.account.realized, 0)
                self.assertEqual(self.state.plan.stop, 47500)
                target, = self.state.live()
                self.assertEqual((target.origin, target.remaining), ("TP", Decimal("0.005")))

    def test_protect_long_without_a_trade_is_admitted_and_bound_to_one_round(self):
        decisions = self.paper(
            reply(10, "OPEN", plan=PLAN, basis_tf="4h", horizon_min=720),
            tighten(300, "47800"),
            reply(550, held=True),
        )
        self.assertEqual([d["outcome"] for d in decisions], ["APPROVED", "APPROVED", "ACCEPTED"])
        self.assertEqual(self.state.plan.stop, Decimal("47800"))
        self.assertEqual(self.state.plan.target, 25)
        self.assertEqual(len(self.state.fills), 1)
        self.assertEqual(len(self.state.orders), 1)
        by_time = {f.facts["now"] - T: (f, item) for f, item in self.cuts}
        self.assertIn("首仓执行结束", by_time[120][0].facts["wake"][0])
        _, frame = by_time[300]
        self.assertIn("PROTECT", frame["actions"])
        self.assertIn("min_profit_usd", frame["messages"][-1]["content"])
        gateway._validate(frame)
        proposal = choice(dict(PROTECT, id=frame["id"]))
        self.assertEqual(gateway._interpret(frame, proposal, {}, 1, ()), ("CANDIDATE", "PROTECT"))
        self.assertEqual(gateway._interpret(frame, proposal, {}, 200, ()), ("EXPIRED", None))
        with self.assertRaisesRegex(ValueError, "INVALID_PERMISSIONS"):
            gateway._validate(dict(frame, strategy=None))
        final = by_time[550][0].facts
        self.assertEqual(final["prior"]["action"], "PROTECT")
        self.assertEqual(final["opening"]["notes"]["basis_tf"], "4h")

    def test_short_cannot_loosen_cross_or_silently_round(self):
        decisions = self.paper(
            reply(
                10,
                "OPEN",
                direction="SHORT",
                limit_px="47998",
                plan=dict(PLAN, stop_mark_px="48500"),
            ),
            tighten(300, "48300"),
            tighten(550, "48400"),
            tighten(800, "48000"),
            tighten(1050, "48100.1"),
            strategy="aggressive",
        )
        self.assertEqual(decisions[1]["outcome"], "APPROVED")
        self.assertEqual(
            [d["reason"] for d in decisions[2:]],
            ["STOP_NOT_TIGHTER", "STOP_CROSSED", "STOP_PRECISION"],
        )
        self.assertEqual(self.state.plan.stop, Decimal("48300"))
        self.assertEqual(len(self.state.fills), 1)

    def test_protect_requires_fresh_mark_but_does_not_submit_a_book_order(self):
        decisions = self.paper(
            reply(10, "OPEN", plan=PLAN), tighten(300, "47800"), quotes=(gap(250, "book"),)
        )
        self.assertEqual(decisions[1]["outcome"], "APPROVED")
        item = next(i for f, i in self.cuts if f.facts["now"] == T + 300)
        self.assertEqual(set(item["actions"]), {"WAIT", "PROTECT"})
        self.assertNotIn("给qty", item["messages"][-1]["content"])
        self.assertEqual(self.state.plan.stop, 47800)
        decisions = self.paper(
            reply(10, "OPEN", plan=PLAN), tighten(300, "47800"), quotes=(gap(250, "context"),)
        )
        item = next(i for f, i in self.cuts if f.facts["now"] == T + 300)
        self.assertNotIn("PROTECT", item["actions"])
        self.assertEqual(decisions[1]["reason"], "NOT_ALLOWED")
        self.assertEqual(self.state.plan.stop, 47500)

    def test_replacing_unfilled_entry_exposes_previous_risk_and_cannot_expand_it(self):
        with patch("fly.decision.protocol.CURRENT_POSITION_POLICY", 4):
            decisions = self.paper(
                reply(10, "OPEN", plan=LEGACY_PLAN, limit_px="47999", execution="ALO", rest_ttl_ms=10000),
                reply(300, "CANCEL", order_id="o1", review_after_cancel=True),
                reply(400, "OPEN", plan=dict(LEGACY_PLAN, risk_usd="21"), replaces_order_id="o1"),
                reply(500, "OPEN", plan=LEGACY_PLAN, replaces_order_id="o1"),
            )
        self.assertEqual(decisions[2]["reason"], "RISK_CAP")
        self.assertEqual(decisions[3]["outcome"], "APPROVED")
        self.assertEqual(self.state.plan.target, 20)
        body = next(i for f, i in self.cuts if f.facts["now"] == T + 500)["messages"][-1]["content"]
        self.assertIn("原保护47500", body)
        self.assertIn("risk_usd≤20", body)

    def test_replacement_after_upgrade_keeps_tighter_legacy_authorization(self):
        def upgrade_after_first_request(state, *args, **kwargs):
            if state.now == T + 10:
                with patch("fly.decision.protocol.CURRENT_POSITION_POLICY", 4):
                    return permissions(state, *args, **kwargs)
            return permissions(state, *args, **kwargs)

        with patch("fly.decision.protocol.permissions", upgrade_after_first_request):
            decisions = self.paper(
                reply(10, "OPEN", plan=LEGACY_PLAN, limit_px="47999", execution="ALO", rest_ttl_ms=10000),
                reply(300, "CANCEL", order_id="o1", review_after_cancel=True),
                reply(400, "OPEN", plan=dict(LEGACY_PLAN, risk_usd="21"), replaces_order_id="o1"),
                reply(500, "OPEN", plan=PLAN, replaces_order_id="o1"),
            )
        self.assertEqual(decisions[2]["reason"], "INVALID_FIELDS")
        self.assertEqual(decisions[3]["outcome"], "APPROVED")
        self.assertEqual(self.state.plan.target, 20)
        body = next(i for f, i in self.cuts if f.facts["now"] == T + 500)["messages"][-1]["content"]
        self.assertIn("原保护47500", body)
        self.assertIn("程序取当前上限与原上限20 USD中较小值", body)

    def test_full_adverse_count_allows_only_the_confirmed_same_intent_remainder(self):
        decisions = self.paper(
            reply(10, "OPEN", plan=PLAN),
            reply(270, "ADD", held=True, qty="0.001", limit_px="47902"),
            reply(
                470,
                "ADD",
                held=True,
                qty="0.002",
                limit_px="47799",
                execution="ALO",
                rest_ttl_ms=10000,
            ),
            reply(710, "CANCEL", held=True, order_id="o3", review_after_cancel=True),
            reply(780, "ADD", held=True, qty="0.001", limit_px="47801"),
            reply(820, "ADD", held=True, qty="0.001", limit_px="47801", replaces_order_id="o3"),
            quotes=(
                mark(250, "47900"),
                book(250, "47899", "47901"),
                mark(450, "47800"),
                book(450, "47799", "47801", buy_qty="0.0005"),
                trade(640, "partial", "0.0015", px="47799"),
                book(650, "47799", "47801"),
            ),
        )
        self.assertEqual(decisions[-2]["reason"], "REPLACEMENT_REQUIRED")
        self.assertEqual(decisions[-1]["outcome"], "APPROVED")
        self.assertIn("仅补原单余量", self.cuts[-2][1]["messages"][-1]["content"])
        self.assertEqual(len(self.state.plan.adverse_intents), 2)
        old, new = list(self.state.orders.values())[-2:]
        self.assertEqual(old.intent_id, new.intent_id)
        self.assertEqual(old.filled + new.filled, Decimal("0.002"))

    def test_reject_a_stop_crossing_a_fallback_or_current_mark_before_submission(self):
        for reason, entry in (
            ("STOP_CROSSED", reply(10, "OPEN", plan=dict(PLAN, stop_mark_px="48000"))),
            (
                "INVALID_STOP",
                reply(
                    10,
                    "OPEN",
                    plan=PLAN,
                    execution="ALO",
                    limit_px="47950",
                    rest_ttl_ms=5000,
                    on_expiry=dict(action="IOC_REMAINDER", limit_px="47499", until_ms=T + 10000),
                ),
            ),
        ):
            with self.subTest(entry=entry):
                (decision,) = self.paper(entry)
                self.assertEqual(decision["reason"], reason)
                self.assertFalse(self.state.orders)

    def test_profitable_add_binds_one_protection_to_the_whole_trade(self):
        decisions = self.paper(
            reply(10, "OPEN", plan=PLAN),
            reply(
                300,
                "ADD",
                held=True,
                qty="0.001",
                limit_px="49002",
                stop_mark_px="48600",
                min_profit_usd="3",
            ),
            quotes=(mark(250, "49000"), book(250, "48999", "49001")),
        )
        self.assertEqual([d["outcome"] for d in decisions], ["APPROVED", "APPROVED"])
        self.assertEqual(self.state.plan.stop, Decimal("48600"))
        self.assertEqual(self.state.account.qty, Decimal("0.011"))
        self.assertGreaterEqual(self.state.plan.profit_floor, Decimal("3"))


class StrategyReplayTests(TestCase):
    def test_plain_and_scripted_replay_use_init_and_resume_keeps_updated_root(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        args = Namespace(
            db=root / "archive.sqlite",
            script=root / "script.jsonl",
            out=root / "plain",
            style=None,
            tokenizer=None,
            max_input=None,
            news_db=None,
            through=None,
            wake_policy=None,
        )
        with Archive(args.db, create=True) as archive:
            for row in stream(
                mark(0),
                book(0),
                clock(250),
                mark(350, "48300"),
                book(350, "48299", "48301"),
                clock(600),
                # The jump no longer interrupts the reservation. Keep execution
                # quotes fresh over the scheduled interval after the restart.
                *(event for t in range(3000, 180001, 3000)
                  for event in (mark(t, "48300"), book(t, "48299", "48301"))),
                clock(180250),
            ):
                archive.add(row)
        init = dict(kind="Init", payload=payload("aggressive"))
        start = reply(10, "OPEN", plan=PLAN)
        args.script.write_text(json.dumps(init) + "\n" + json.dumps(start) + "\n")
        expected = Texts.read(trader="aggressive")

        def frames():
            index = replay(args)
            return [json.loads((args.out / row["file"]).read_text()) for row in index["frames"]]

        plain = frames()[0]
        self.assertEqual(plain["messages"][0]["content"], expected.system)
        self.assertIn(expected.style, plain["messages"][1]["content"])
        updated = "重新评估主动买盘的延续性。"
        script = [
            init,
            dict(kind="Session"),
            dict(kind="Answer", delay_ms=10, reply=start["reply"]),
            dict(kind="Answer", delay_ms=10, reply=reply(110, held=True)["reply"]),
            dict(kind="Switch", offset_ms=200, style=updated),
            dict(kind="Answer", delay_ms=10, reply=dict(tighten(200, "47800")["reply"], next_min=3)),
            dict(kind="Answer", delay_ms=10, reply=reply(180210, held=True)["reply"]),
        ]
        args.script.write_text("".join(json.dumps(row) + "\n" for row in script))
        args.out, args.session, args.through = root / "scripted", True, 3
        first, filled, second = frames()
        self.assertIn(expected.style, first["messages"][1]["content"])
        self.assertIn("首仓执行结束", filled["messages"][2]["content"])
        self.assertIn(updated, second["messages"][1]["content"])
        args.resume, args.through = True, None
        resumed = frames()
        self.assertEqual(len(resumed), 4)
        self.assertEqual(resumed[3]["messages"][:2], second["messages"][:2])
        self.assertEqual(resumed[3]["messages"][0]["content"], expected.system)
        self.assertIn("唤醒=预约到期", resumed[3]["messages"][2]["content"])
        self.assertIn("标记止损47800", resumed[3]["messages"][2]["content"])
        self.assertIn('"action":"PROTECT"', resumed[3]["messages"][2]["content"])
        result = json.loads((args.out / "decisions.json").read_text())
        self.assertEqual(result["trader"], "aggressive")
        self.assertEqual(result["decisions"][2]["outcome"], "APPROVED")
