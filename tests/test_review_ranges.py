"""Review the instruction, commitment and fills as distinct units."""

from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from fly.orders import Order
from fly.review.brief import window
from fly.review.evidence import adoption
from fly.review.prompt import MAX_INPUT, render
from fly.review.ranges import summarize_ranges
from fly.runtime.session import LiveSession
from fly.store import Store
from fly.strategies import payload
from tests.market.test_paper import T, book, mark, stream, trade
from tests.test_decision_protection import PLAN
from tests.test_gtc_matching import Crossing, leg
from tests.test_review_prompt import body, brief
from tests.test_runtime_session import Controlled


def spec(kind, **changes):
    return dict(
        kind=kind, v=1, mode="NEW", targets=[], execution="GTC", rest_ttl_ms=60000,
        lo="49000", hi="49100", count=2, qty="0.01",
    ) | changes


def decision(cid, *ranges, **changes):
    return dict(
        command_id=cid, issued_ms=20, at_ms=30, style_hash="s", action="MANAGE",
        outcome="APPROVED", holding=dict(plan_id="p"),
        notes=dict(why="分批退出", style_use="APPLIED", ranges=list(ranges)),
    ) | changes


def summarize(state, rows, rounds=(), **changes):
    args = dict(start=10, aborted={}, tp_failures={}, expiry_failures={}) | changes
    return summarize_ranges(state, rows, rounds, **args)


class RangeReviewTests(TestCase):
    def setUp(self):
        self.state = SimpleNamespace(orders={}, fills=[], plan=None)

    def order(self, oid, cid, *, qty="0.005", action="REDUCE", origin="AI", **changes):
        o = Order(oid, oid, cid, cid, "p", action, 1 if action == "OPEN" else -1,
                  D(qty), D("49000"), "GTC", 1000, 30, origin=origin, **changes)
        if o.parent:
            o.intent_id = self.state.orders[o.parent].intent_id
        self.state.orders[oid] = o
        return o

    def fill(self, order, qty="0.005", price="49000"):
        order.fill(D(qty))
        self.state.fills.append(dict(order_id=order.order_id, qty=D(qty), px=D(price),
                                     fee=D("0.01"), role="maker"))

    def test_fresh_gtc_sweep_then_maker_fills_share_one_level(self):
        paper = Crossing(legs=[leg(), leg("b", limit_px="99800")])
        paper.fill(1200, "0.016")
        row = decision("decision-open", spec("OPEN", lo="99800", hi="100000", qty="0.04"),
                       action="OPEN")
        case, = summarize(paper.s, [row])
        self.assertEqual((case["status"], case["submitted_levels"]), ("PARTIAL", 2))
        self.assertEqual((case["filled_levels"], case["fills"]), (1, 2))
        self.assertEqual((case["maker_btc"], case["taker_btc"]), (D("0.016"), D("0.004")))
        self.assertEqual((case["filled_btc"], case["working_btc"]), (D("0.02"), D("0.02")))
        self.assertEqual((case["avg_px"], case["fees_usd"]), (100000, D("0.42")))

    def test_open_and_partial_tp_activations_do_not_mix_entry_and_exit(self):
        row = decision("p", spec("OPEN"), spec("TP"), action="OPEN")
        self.fill(self.order("a", "p", action="OPEN"))
        self.fill(self.order("b", "p", action="OPEN"))
        for i in range(2):
            o = self.order(f"t{i}", "p", qty="0.0025", origin="TP_LADDER", batch_id="p.tp.0")
            self.fill(o, "0.0025")
        self.order("t2", "p", origin="TP_LADDER", batch_id="p.tp.1")
        entry, tp = summarize(self.state, [row])
        self.assertEqual((entry["status"], entry["filled_btc"]), ("FILLED", D("0.01")))
        self.assertEqual((tp["orders"], tp["submitted_levels"], tp["filled_levels"]), (3, 2, 1))
        self.assertEqual((tp["status"], tp["filled_btc"]), ("PARTIAL", D("0.005")))

    def test_target_clipped_after_partial_close_keeps_original_review_quantity(self):
        row = decision("d", spec("REDUCE"))
        self.fill(self.order("a", "d"))
        self.fill(self.order("b", "d", qty="0.003", original_target_qty=D("0.005")), "0.003")
        case, = summarize(self.state, [row])
        self.assertEqual((case["submitted_btc"], case["filled_btc"]), (D("0.01"), D("0.008")))
        _, examples = adoption(self.state, [row], [], "s", start=10)
        self.assertEqual(examples[0]["status"], "PARTIAL")

    def test_repriced_and_expiry_children_do_not_create_new_levels(self):
        prior = self.order("a", "p", action="OPEN")
        self.fill(prior, "0.001")
        prior.cancel("ENTRY_TIMEOUT")
        self.fill(self.order("ioc", "p", action="OPEN", origin="EXPIRY", parent="a",
                             qty="0.004"), "0.004", "49010")
        self.order("b", "p", action="OPEN").cancel("EXPIRY")
        self.order("c", "first").cancel("REPLAN")
        self.order("d", "first").cancel("MANUAL_CANCEL")
        self.fill(self.order("e", "next", origin="REPLACE", parent="c"))
        self.order("f", "next")
        self.order("g", "next")
        rows = [decision("p", spec("OPEN"), action="OPEN"), decision("first", spec("REDUCE")),
                decision("next", spec("REDUCE", mode="APPEND"))]
        entry, original, new = summarize(self.state, rows)
        self.assertEqual((entry["submitted_btc"], entry["filled_levels"]), (D("0.01"), 1))
        self.assertEqual((entry["avg_px"], entry["repriced_btc"]), (49008, 0))
        self.assertEqual(original["canceled"], {"REPLAN": 1, "MANUAL_CANCEL": 1})
        self.assertEqual((original["orders"], original["repriced_btc"]), (2, D("0.005")))
        self.assertEqual((new["orders"], new["status"], new["filled_btc"]), (2, "WORKING", 0))

    def test_replaced_open_owns_tp_even_when_the_order_keeps_the_first_plan_id(self):
        self.order("a", "p", action="OPEN").cancel("EXPIRY")
        self.fill(self.order("b", "new", action="OPEN", origin="REPLACE", parent="a"))
        self.order("stale", "p", origin="TP_LADDER", batch_id="p.tp.0").cancel("RECONCILING")
        self.fill(self.order("live", "p", origin="TP_LADDER", batch_id="p.tp.0"))
        phase = dict(plan_id="p", closed_ms=500, uncertain=False, cross_window=False,
                     entry_command_id="new")
        rows = [decision(cid, spec("TP"), action="OPEN", holding=None) for cid in ("p", "new")]
        old, new = summarize(self.state, rows, [phase])
        self.assertEqual((old["status"], old["filled_btc"]), ("UNACTIVATED", 0))
        self.assertEqual((new["submitted_btc"], new["filled_btc"]), (D("0.005"), D("0.005")))
        self.assertEqual((new["orders"], new["repriced_btc"]), (1, 0))

    def test_ten_levels_and_thirty_fills_count_as_one_decision_and_round(self):
        row = decision("sell", spec("REDUCE", count=10, qty="0.03"))
        for i in range(10):
            o = self.order(str(i), "sell", qty="0.003")
            for _ in range(3):
                self.fill(o, "0.001")
        phase = dict(plan_id="p", closed_ms=None, uncertain=False, cross_window=False,
                     seeded=False, style_hash="s")
        for stop, label, count in ((None, "ACTIVE", 0), (400, "CLOSED", 1)):
            rounds = [dict(phase, closed_ms=stop)]
            group, = summarize(self.state, [row], rounds)
            self.assertEqual((group["orders"], group["fills"], group["phase"]), (10, 30, label))
            self.assertEqual(group["fees_usd"], D("0.30"))
            stats, _ = adoption(self.state, [row], rounds, "s", start=10)
            self.assertEqual((stats["applied"], stats["applied_closed_rounds"]), (1, count))

    def test_old_unknown_and_unbound_replies_are_not_inferred_from_prices(self):
        self.order("a", "x")
        self.assertEqual(summarize(self.state, [decision("x", notes={}),
                                              decision("x", spec("REDUCE", v=2))]), [])
        self.assertEqual(summarize(self.state, []), [])

    def test_rejected_pending_aborted_and_expired_are_distinct(self):
        self.state.plan = SimpleNamespace(adjustment=dict(command=dict(command_id="pending")))
        replace = spec("REDUCE", mode="REPLACE", targets=["old"])
        rows = [decision("rejected", replace, outcome="REJECTED", reason="REDUCE_LIMIT"),
                decision("pending", replace), decision("abort", replace),
                decision("exp", spec("REDUCE")), decision("p", spec("TP"), action="OPEN")]
        for oid in ("a", "b"):
            self.order(oid, "exp").cancel("EXPIRY")
        cases = summarize(self.state, rows, aborted={"abort": "FILL_DURING_CANCEL"},
                          tp_failures={"p": {"REDUCE_LIMIT": 1}})
        self.assertEqual([r["status"] for r in cases],
                         ["REJECTED", "PENDING", "ABORTED", "UNFILLED", "UNACTIVATED"])
        self.assertEqual([r["submitted_btc"] for r in cases], [0, 0, 0, D("0.01"), 0])
        self.assertEqual(cases[0]["reason"], "REDUCE_LIMIT")
        self.assertEqual(cases[2]["reason"], "FILL_DURING_CANCEL")
        self.assertEqual(cases[3]["canceled"], {"EXPIRY": 2})
        self.assertEqual(cases[4]["errors"], {"REDUCE_LIMIT": 1})

    def test_prompt_counts_one_decision_and_excludes_foreign_or_uncertain_evidence(self):
        data = brief()
        data["strategy"] = "aggressive"
        style = data["style_hash"]
        row = decision("p", spec("OPEN"), spec("TP"), action="OPEN", style_hash=style)
        self.order("one", "p", action="OPEN")
        self.order("two", "p", action="OPEN")
        first, target = summarize(self.state, [row])
        data["range_cases"] = [first, target, dict(first, uncertain=True, why="不可确认"),
                               dict(first, style_hash="old", why="上一版本")]
        request = render(data)
        summary = body(request)
        self.assertEqual(summary["range_summary"]["decisions"], 1)
        self.assertEqual(summary["range_summary"]["groups"], 2)
        self.assertEqual(summary["omitted"]["range_cases"], 2)
        self.assertNotIn("不可确认", str(summary))
        self.assertNotIn("上一版本", str(summary))
        self.assertIn("只有执行异常或证据不足时KEEP", request["messages"][0]["content"])

    def test_large_window_only_sends_bounded_examples(self):
        data = brief()
        data["strategy"] = "aggressive"
        group, = summarize(self.state, [decision("pending", spec("REDUCE"), issued_ms=1)])
        self.assertTrue(group["cross_window"])
        states = ("REJECTED", "ABORTED", "PENDING", "UNACTIVATED")
        data["range_cases"] = [
            dict(group, command_id=f"test-{i}", status=states[i % 4], style_hash=data["style_hash"])
            for i in range(500)
        ]
        request = render(data)
        self.assertLessEqual(request["estimated_input"], MAX_INPUT)
        summary = body(request)
        self.assertEqual(summary["range_summary"]["groups"], 500)
        self.assertLessEqual(len(summary["range_cases"]), 3)
        self.assertEqual(summary["omitted"]["range_cases"] + len(summary["range_cases"]), 500)

    def test_position_bound_exit_ranges_do_not_fabricate_a_deadline(self):
        for kind in ("TP", "REDUCE"):
            data = brief()
            data["strategy"] = "aggressive"
            current = spec(kind)
            del current["rest_ttl_ms"]
            for fields in (current, spec(kind)):
                row = decision("case", fields, style_hash=data["style_hash"])
                data["range_cases"] = summarize(self.state, [row])
                card, = body(render(data))["range_cases"]
                if fields is current:
                    self.assertNotIn("ttl_ms", card)
                else:
                    self.assertEqual(card["ttl_ms"], 60000)

    def test_review_replays_committed_ranges_without_changing_trade_totals(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        cases = []
        ladder = dict(lo="47995", hi="49100", qty="0.006", count=2,
                      execution="GTC", rest_ttl_ms=60000)
        exact = [dict(limit_px=px, qty="0.003", execution="GTC", rest_ttl_ms=60000)
                 for px in ("47995", "49100")]
        for name, legs in (("exact", exact), ("range", ladder)):
            path = root / name
            with Store(path, compact=True) as db:
                actor = LiveSession(db, Controlled(db), start_ms=T, payload=payload("aggressive"))
                for tick in stream(mark(0), book(0)):
                    actor.add(tick)
                actor.pulse(T + 1)
                actor.worker.answer("OPEN", plan=PLAN, style_use="APPLIED")
                actor.pulse(T + 10)
                actor.pulse(T + 111)
                actor.worker.answer("REDUCE", held=True, legs=legs, style_use="APPLIED")
                actor.pulse(T + 120)
                actor.pulse(T + 221)
                actor.close(T + 501)
                cases.append(window(db, preview=True))
            with Store(path, readonly=True) as db:
                self.assertEqual(window(db, preview=True), cases[-1])
                if name == "range":
                    earlier = window(db, start_ms=T, end_ms=T + 220)
                    waiting, = earlier["range_cases"]
                    self.assertEqual(waiting["status"], "WORKING")
                    self.assertEqual(D(waiting["pending_btc"]), D("0.006"))
                    later = window(db, start_ms=T + 130, end_ms=T + 300)
                    self.assertNotIn("range_cases", later)
                    self.assertTrue(later["rounds"][0]["cross_window"])
        plain, ranged = cases
        self.assertNotIn("range_cases", plain)
        self.assertEqual(plain["stats"], ranged["stats"])
        # Independent paper sessions have distinct snapshot and plan IDs.
        def outcomes(report):
            return [{k: v for k, v in r.items() if k not in ("plan_id", "entry_command_id")}
                    for r in report["rounds"]]

        self.assertEqual(outcomes(plain), outcomes(ranged))
        group, = ranged["range_cases"]
        self.assertEqual((group["phase"], group["status"]), ("ACTIVE", "PARTIAL"))
        self.assertEqual(D(group["working_btc"]), D("0.003"))
        self.assertEqual(D(group["taker_btc"]), D("0.003"))
        self.assertEqual(body(render(ranged))["range_cases"][0]["count"], 2)

    def test_actual_entry_and_add_ranges_share_neither_fills_nor_results(self):
        for kind in ("TP", "ADD", "blocked"):
            with self.subTest(kind=kind), TemporaryDirectory() as folder, Store(
                Path(folder) / "paper.sqlite", compact=True
            ) as db:
                actor = LiveSession(db, Controlled(db), start_ms=T, payload=payload("aggressive"))
                depth = book(0, bid="47700")
                depth[2]["asks"].append(["49500", "1"])
                for tick in stream(mark(0), depth):
                    actor.add(tick)
                actor.pulse(T + 1)
                plan = dict(PLAN, max_added_qty="0.02")
                if kind == "TP":
                    plan["take_profits"] = dict(lo="48500", hi="48600", qty="0.01", count=3)
                actor.worker.answer("OPEN", plan=plan, style_use="APPLIED")
                actor.pulse(T + 10)
                actor.pulse(T + 111)
                if kind == "TP":
                    actor.worker.answer("WAIT", held=True)
                    tick = (360, "trade", dict(tid="tp", px="48650", side="BUY", qty="1"))
                else:
                    actor.worker.answer("ADD", held=True, style_use="APPLIED", legs=dict(
                        lo="47800", hi="47900", qty="0.006" if kind == "blocked" else "0.004",
                        count=3, execution="GTC", rest_ttl_ms=60000))
                    tick = trade(360, "add", "1", "47799")
                actor.pulse(T + 120)
                actor.pulse(T + 222)
                actor.add(next(stream(tick)))
                actor.pulse(T + 365)
                actor.close(T + 600)
                report = window(db, preview=True)
                group, = report["range_cases"]
                round_, = report["rounds"]
                sample, = body(render(report))["range_cases"]
                self.assertEqual(sample["kind"], "TP" if kind == "TP" else "ADD")
                self.assertEqual(D(sample["filled_btc"]), D({"TP": "0.01", "ADD": "0.004",
                                                            "blocked": "0"}[kind]))
                self.assertEqual(group["filled_levels"], 0 if kind == "blocked" else 3)
                self.assertEqual(report["stats"]["closed"], int(kind == "TP"))
                self.assertEqual(round_["add_decisions"], int(kind == "ADD"))
                self.assertEqual(round_["adverse_adds"], 3 if kind == "ADD" else 0)
                self.assertEqual(group["reason"], "ADVERSE_PACE" if kind == "blocked" else None)
                self.assertEqual(report["stats"]["adoption"]["applied"], 2 if kind == "ADD" else 1)
