"""Time-controlled managed decisions across gaps and consumed paper books."""

from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.decision.context import Frozen, Texts, freeze
from fly.decision.prompt import render
from fly.decision.protocol import Gate
from fly.decision.wire import decode
from fly.market.model import canonical
from fly.models import gateway
from fly.models.catalog import load
from fly.runtime.session import LiveSession
from fly.runtime.worker import Completion
from fly.store import Store
from fly.strategies import payload
from tests.market.test_paper import T, book, gap, mark, stream, trade
from tests.test_decision_order_plan import PLAN
from tests.test_decision_protocol import raw, reply
from tests.test_model_adapters import COUNTS
from tests.test_runtime_session import Controlled


class DecisionFreshnessTests(TestCase):
    def start(self, *, strategy="aggressive", timeout=30_000):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(Store(root / "paper.sqlite", compact=True))
        self.worker = Controlled(self.db)
        self.actor = LiveSession(
            self.db, self.worker, start_ms=T, payload=payload(strategy), timeout_ms=timeout
        )
        self.feed(mark(0), book(0))
        self.actor.pulse(T + 1)
        self.assertIn("OPEN", self.worker.requests[0]["actions"])

    def feed(self, *events):
        for row in stream(*events):
            self.assertIsNone(self.actor.add(row)[0])

    def results(self):
        return [log["result"] for _, log in self.db.decision_log() if "result" in log]

    def finish(self, at):
        self.actor.close(T + at)
        self.assertTrue(self.db.verify())

    def silent_mark(self):
        self.start()
        self.feed(book(3000))
        self.actor.pulse(T + 3600)
        self.assertEqual(self.actor.state.gaps, {"Mark"})
        self.assertFalse(self.results())

    def test_quote_size_requires_open_permission_and_aligned_market(self):
        self.start()
        market = self.actor.market.snapshot(self.db.state.now)
        texts = Texts.read()
        self.assertIn("首仓qty", freeze(self.db, market, texts=texts).body)
        self.assertNotIn("首仓qty", freeze(self.db, market, texts=texts, block_increase=True).body)
        market["venues"]["hl"]["book"]["book_id"] = "different"
        self.assertNotIn("首仓qty", freeze(self.db, market, texts=texts).body)
        self.finish(2)

    def test_idle_mark_timeout_still_accepts_wait_and_keeps_watch(self):
        self.silent_mark()
        self.worker.answer(
            "WAIT", next_min=60, watch=[
                dict(metric="mark", operator=">=", value="48500", direction="LONG", check="depth")
            ]
        )
        self.actor.pulse(T + 3700)
        self.actor.pulse(T + 3701)
        result, = self.results()
        self.assertEqual((result["action"], result["outcome"]), ("WAIT", "ACCEPTED"))
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 3700 + 60 * 60_000)
        self.feed(mark(3900, "48500"), book(3900, "48499", "48501"))
        self.actor.pulse(T + 3901)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertIn("watch", self.actor.log["wake"]["reasons"])
        self.assertFalse(self.db.state.orders)
        self.finish(3910)

    def test_live_profile_allows_40_seconds_if_market_stays_current(self):
        _, catalog = load()
        self.start(timeout=catalog["deepseek"].timeout_ms)
        for at in range(2000, 40000, 2000):
            self.feed(mark(at), book(at))
        self.worker.answer("OPEN", plan=PLAN, ttl_ms=44_000, next_min=5)
        self.actor.pulse(T + 40_000)
        self.actor.pulse(T + 40_101)
        result, = self.results()
        self.assertEqual(result["delay_ms"], 40_000)
        self.assertEqual(result["outcome"], "APPROVED")
        self.assertEqual(self.db.state.plan.stop, Decimal("47500"))
        self.finish(40_110)

    @staticmethod
    def opening_without_ttl(item):
        data = reply(0, "OPEN", id=item["id"], plan=PLAN)["reply"]
        del data["ttl_ms"]
        return data

    def test_managed_ttl_is_snapshot_bound_across_gateway_and_paper_execution(self):
        timeout = load()[1]["deepseek"].timeout_ms
        for fields, expected in (
            ({}, "CANDIDATE"),
            ({"ttl_ms": 900_000}, "CANDIDATE"),
            ({"ttl_ms": 40_000}, "EXPIRED"),
            ({"ttl_ms": 5_000}, "EXPIRED"),
        ):
            with self.subTest(fields=fields):
                self.start(timeout=timeout)
                item = self.worker.requests[0]
                cfg = self.actor.state.config
                cap = timeout + cfg.order_latency_ms + cfg.cancel_latency_ms + 1_000
                self.assertEqual(item["default_ttl_ms"], cap)
                proposal = raw(self.opening_without_ttl(item) | fields)
                # The worker receives the remaining request time. It must not
                # recalculate the command deadline from that shorter duration.
                shorter = dict(item, timeout_ms=timeout - 2_000)
                status, action = gateway._interpret(shorter, proposal, COUNTS, 40_000, ())
                self.assertEqual(status, expected)
                self.assertEqual(action, "OPEN" if expected == "CANDIDATE" else None)
                for at in range(2_000, 40_000, 2_000):
                    self.feed(mark(at), book(at))
                # Even if a worker mistakenly forwarded an expired proposal,
                # the single-writer gate must independently veto it.
                self.worker.ready = Completion("d-" + item["snapshot_hash"], "CANDIDATE", proposal)
                self.actor.pulse(T + 40_000)
                self.actor.pulse(T + 40_101)
                result, = self.results()
                if expected == "CANDIDATE":
                    self.assertEqual(result["outcome"], "APPROVED")
                    self.assertEqual(result["valid_until_ms"], T + cap)
                    self.assertEqual(self.db.state.plan.stop, Decimal("47500"))
                else:
                    self.assertEqual(result["reason"], "EXPIRED")
                    self.assertFalse(self.db.state.orders)
                self.finish(40_110)

    def test_held_protection_uses_its_own_frozen_window_after_a_long_inference(self):
        self.start(timeout=45_000)
        self.worker.answer("OPEN", plan=PLAN)
        self.actor.pulse(T + 20)
        self.actor.pulse(T + 121)
        item = self.worker.requests[1]
        cut = self.actor.pending.at
        self.assertIn("PROTECT", item["actions"])
        self.assertNotIn("首仓qty", item["messages"][-1]["content"])
        proposal = raw(dict(id=item["id"], action="PROTECT", plan_state="valid",
                            stop_mark_px="47800", why="收紧保护", next_min=5))
        for at in range(2_000, 40_001, 2_000):
            self.feed(mark(at), book(at))
        self.assertEqual(self.db.state.plan.stop, Decimal("47500"))
        self.assertEqual(gateway._interpret(item, proposal, COUNTS, 40_000, ()),
                         ("CANDIDATE", "PROTECT"))
        self.worker.ready = Completion("d-" + item["snapshot_hash"], "CANDIDATE", proposal)
        self.actor.pulse(cut + 40_000)
        self.actor.pulse(cut + 40_001)
        _, result = self.results()
        self.assertEqual(result["outcome"], "APPROVED")
        self.assertEqual(result["valid_until_ms"], cut + item["default_ttl_ms"])
        self.assertEqual(self.db.state.plan.stop, Decimal("47800"))
        self.finish(40_200)

    def test_managed_invalid_ttl_never_defaults_and_resting_lifetime_is_distinct(self):
        self.start()
        item = self.worker.requests[0]
        proposal = self.opening_without_ttl(item)
        for value in (None, False, 0, -1, "45000", 2**63):
            with self.subTest(value=value):
                invalid = raw(dict(proposal, ttl_ms=value))
                self.assertEqual(gateway._interpret(item, invalid, COUNTS, 20, ()), ("REPLY_TTL", None))
        limit = raw(dict(proposal, execution="GTC", limit_px="47999", rest_ttl_ms=900_000))
        data = decode(limit, item)
        self.assertEqual(data["ttl_ms"], item["default_ttl_ms"])
        self.assertEqual(data["rest_ttl_ms"], 900_000)
        self.finish(2)

    def test_archived_managed_frame_still_requires_its_original_explicit_ttl(self):
        self.start()
        facts = self.actor.pending.ticket.frame.facts
        del facts["protocol"]["default_ttl_ms"]
        archived = Frozen(canonical(facts))
        item = render(archived)
        self.assertNotIn("default_ttl_ms", item)
        proposal = self.opening_without_ttl(item)
        state = self.actor.state
        market = self.actor.market.snapshot(state.now)
        gate = Gate()
        with self.assertRaisesRegex(ValueError, "MISSING_TTL"):
            gate.receive(gate.issue(archived), raw(proposal), state=state, market=market)
        original = raw(dict(proposal, ttl_ms=900_000))
        decision = gate.receive(gate.issue(archived), original, state=state, market=market)
        self.assertEqual(decision.command["valid_until_ms"], T + 900_000)
        self.finish(2)

    def test_fresh_mark_after_timer_gap_never_revives_old_open(self):
        self.silent_mark()
        self.feed(mark(3650))
        self.worker.answer("OPEN", plan=PLAN)
        self.actor.pulse(T + 3700)
        self.actor.pulse(T + 3900)
        self.assertFalse(self.actor.state.gaps)
        self.assertEqual(self.results()[0]["reason"], "MARKET_GAP")
        self.assertFalse(self.db.state.orders)
        self.finish(3910)

    def test_explicit_stream_gap_supersedes_even_wait_before_reconnect(self):
        for action in ("WAIT", "OPEN"):
            with self.subTest(action=action):
                self.start(strategy="conservative")
                self.feed(gap(10, "context"), gap(11, "context", False), mark(12), book(12))
                self.actor.pulse(T + 13)
                self.assertEqual(self.results()[0]["reason"], "MARKET_GAP")
                self.assertEqual(len(self.worker.cancelled), 1)
                self.worker.answer(action, **({"plan": PLAN} if action == "OPEN" else {"next_min": 60}))
                self.actor.pulse(T + 20)
                self.actor.pulse(T + 150)
                self.assertFalse(self.db.state.orders)
                self.assertEqual(len(self.results()), 1)
                self.assertEqual(len(self.worker.requests), 2)
                self.assertNotEqual(self.worker.requests[0]["id"], self.worker.requests[1]["id"])
                self.finish(160)

    def await_book(self, *, ttl=5000, timeout=30_000):
        self.start(timeout=timeout)
        self.feed(trade(10, "consumed", "0.1"))
        self.worker.answer("OPEN", plan=PLAN, ttl_ms=ttl)
        self.actor.pulse(T + 20)
        self.actor.pulse(T + 21)
        self.assertFalse(self.results())
        self.assertFalse(self.db.state.orders)

    def test_replacement_book_reprices_once_and_protects_first_fill(self):
        self.await_book()
        # A new quote consumed again in the same millisecond cannot be reused.
        self.feed(book(100), trade(100, "consumed-again", "0.1"))
        self.actor.pulse(T + 101)
        self.assertFalse(self.results())
        self.feed(book(1519, "48001", "48003"))
        self.actor.pulse(T + 1520)
        result, = self.results()
        self.assertEqual((result["action"], result["outcome"]), ("OPEN", "APPROVED"))
        self.assertEqual(result["response_ms"], T + 20)
        self.assertEqual(result["valid_until_ms"], T + 5000)
        self.assertEqual(len(self.worker.requests), 1)
        self.actor.pulse(T + 1620)
        fill, = self.actor.state.fills
        self.assertEqual(fill["px"], Decimal("48003"))
        self.assertEqual(self.actor.state.plan.stop, Decimal("47500"))
        self.finish(1630)

    def test_no_book_before_earliest_bound_retires_original_instruction(self):
        # TTL and model deadline run from dispatch. Quote grace runs from reply.
        for ttl, timeout, limit in ((5000, 30_000, 1520), (800, 30_000, 800), (5000, 900, 900)):
            with self.subTest(ttl=ttl, timeout=timeout):
                self.await_book(ttl=ttl, timeout=timeout)
                self.actor.pulse(T + limit + 1)
                result, = self.results()
                self.assertEqual(result["outcome"], "REJECTED")
                self.feed(book(limit + 2))
                self.actor.pulse(T + limit + 200)
                self.assertFalse(self.db.state.orders)
                self.assertFalse(self.db.state.fills)
                self.finish(limit + 210)

    def test_new_book_cannot_bypass_ioc_price_limit(self):
        self.await_book()
        self.feed(book(100, "48100", "48102"))
        self.actor.pulse(T + 201)
        self.assertFalse(self.db.state.fills)
        self.assertEqual(len(self.db.state.live()), 1)
        self.feed(book(202, "48100", "48102"))
        self.actor.pulse(T + 203)
        self.assertFalse(self.db.state.fills)
        self.assertFalse(self.db.state.live())
        self.assertFalse(self.db.state.account.qty)
        self.finish(210)

    def test_silent_mark_during_book_wait_invalidates_before_fresh_quotes(self):
        self.start()
        self.feed(book(3000), trade(3030, "late-print", "0.1"))
        self.worker.answer("OPEN", plan=PLAN)
        self.actor.pulse(T + 3100)
        self.actor.pulse(T + 3101)
        self.assertFalse(self.results())
        self.feed(mark(3600), book(3601))
        self.actor.pulse(T + 3800)
        self.assertEqual(self.results()[0]["reason"], "MARKET_GAP")
        self.assertFalse(self.db.state.orders)
        self.finish(3810)

    def test_pause_fences_open_even_on_replacement_book_millisecond(self):
        self.await_book()
        self.feed(book(125))
        self.actor.control("pause", T + 125)
        self.actor.pulse(T + 1600)
        self.assertEqual(self.actor.state.mode, "PAUSED")
        self.assertEqual(self.results()[0]["reason"], "STALE_REQUEST")
        self.assertFalse(self.db.state.orders)
        self.assertEqual(len(self.worker.requests), 1)
        self.finish(1610)

    def test_held_mark_timeout_retains_stop_and_fences_pending_increase(self):
        self.start()
        self.worker.answer("OPEN", plan=PLAN)
        self.actor.pulse(T + 20)
        self.actor.pulse(T + 121)
        self.assertEqual(len(self.worker.requests), 2)
        self.feed(book(3000))
        self.actor.pulse(T + 3600)
        self.assertIsNotNone(self.actor.pending)
        self.worker.answer("ADD", held=True, qty="0.001")
        self.actor.pulse(T + 3610)
        self.feed(mark(3650), book(3650))
        self.actor.pulse(T + 3651)
        self.assertEqual(self.results()[1]["reason"], "STALE_REQUEST")
        self.assertEqual(len(self.db.state.orders), 1)
        self.assertEqual(self.actor.state.plan.stop, Decimal("47500"))
        self.feed(mark(3700, "47400"), book(3700, "47399", "47401"))
        self.actor.pulse(T + 3801)
        self.assertFalse(self.db.state.account.qty)
        self.assertEqual(self.db.state.rounds[0]["reason"], "STOP")
        self.finish(3810)
