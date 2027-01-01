"""One payment claim per physical call, even after history cleanup and handovers."""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fly.decision import history_scope
from fly.models import token_totals
from fly.models.budget import Budget
from fly.models.catalog import KEYS, load
from fly.runtime import accounting, log_archive
from tests.test_model_budget import bill, claim


def tags(purpose, *, session="paper", trader="aggressive", **options):
    return dict(session=session, trader=trader, purpose=purpose, **options)


def usage(budget, *, session="paper", trader="aggressive", start=100, end=200):
    return accounting.usage_window(budget, session=session, trader=trader, start_ms=start, end_ms=end)


class RequestAccountingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "costs.sqlite"

    def test_mixed_roles_models_styles_and_half_open_window(self):
        with Budget(self.path) as db:
            for key, at, scope in (
                ("before", 99, tags("PLAN")),
                ("close", 100, tags("CLOSE", roles=["PLAN", "HOLD"])),
                ("failure", 108, tags("PLAN")),
                ("retry", 111, tags("SUPPLEMENT", attempt=2)),
                ("other-style", 120, tags("PLAN", trader="conservative")),
                ("elsewhere", 121, tags("PLAN", session="other")),
                ("review", 199, tags("REVIEW")),
                ("after", 200, tags("PLAN")),
            ):
                opts = dict(model="deep", thinking="high") if key == "review" else {}
                claim(db, key, at, attribution=scope, daily_limit=None, **opts)
                bill(db, key, status="INVALID_REPLY" if key == "failure" else "CANDIDATE")
            with self.assertRaisesRegex(ValueError, "DUPLICATE_REQUEST"):
                claim(db, "close", 101, attribution=tags("PLAN"), daily_limit=None)
            report = usage(db)
            self.assertEqual((report["requests"], report["failed"], report["retries"]), (4, 1, 1))
            self.assertEqual((report["input_tokens"], report["output_tokens"]), (4000, 2000))
            self.assertEqual(report["currencies"]["CNY"]["usage_cost"], "0.0204")
            groups = {g["purpose"]: g for g in report["groups"]}
            self.assertEqual(set(groups), {"CLOSE", "PLAN", "SUPPLEMENT", "REVIEW"})
            self.assertEqual(groups["CLOSE"]["roles"], {"PLAN": 1, "HOLD": 1})
            self.assertEqual(groups["REVIEW"]["thinking"], "high")
            self.assertEqual(groups["REVIEW"]["model"], "deep")
            self.assertEqual(usage(db, trader="conservative")["requests"], 1)
            self.assertEqual(usage(db, session="other")["requests"], 1)
            self.assertIsNone(usage(db, session="none"))

    def test_restart_unsent_and_late_receipts_do_not_invent_spending(self):
        with Budget(self.path) as db:
            for key in ("unsent", "pending", "unknown", "denied"):
                opts = dict(input_tokens=10000) if key == "denied" else {}
                claim(db, key, 100, attribution=tags("HOLD"), daily_limit=None, **opts)
            db.release_unsent("unsent", latency_ms=0)
            bill(db, "unknown", usage=None, status="REPLY_TIMEOUT")
            before = usage(db)
            self.assertEqual((before["requests"], before["billed"], before["failed"]), (2, 1, 1))
            self.assertEqual((before["not_sent"], before["denied"], before["in_flight"]), (1, 1, 1))
            self.assertEqual(before["unknown"], 1)
            self.assertEqual(before["currencies"]["CNY"],
                             dict(usage_cost="0", unknown_cost="0.018", reserved="0.018"))
        with Budget(self.path, expected_identity=db.identity) as restarted:
            self.assertEqual(usage(restarted), before)
            bill(restarted, "pending")
        with Budget(self.path, expected_identity=db.identity, readonly=True) as snapshot:
            after = usage(snapshot)
            self.assertEqual((after["billed"], after["unknown"], after["input_tokens"]), (2, 1, 1000))
            self.assertEqual(after["currencies"]["CNY"],
                             dict(usage_cost="0.0051", unknown_cost="0.018", reserved="0"))
            self.assertEqual(sum(token_totals.read(self.root, snapshot).values()), 1500)

    def test_bound_legacy_database_retains_unattributed_bills_and_identity(self):
        with Budget(self.path) as old:
            claim(old, "legacy", 100, daily_limit=None)
            original = bill(old, "legacy")
        with Budget(self.path, expected_identity=old.identity, readonly=True) as view:
            self.assertIsNone(usage(view))
        with Budget(self.path, expected_identity=old.identity) as resumed:
            claim(resumed, "new", 101, attribution=tags("PLAN"), daily_limit=None)
            bill(resumed, "new")
            self.assertEqual(original, resumed.receipt("legacy"))
            self.assertEqual(usage(resumed)["requests"], 1)
            self.assertEqual(sum(token_totals.read(self.root, resumed).values()), 3000)
            self.assertEqual(resumed.summary()["days"]["1970-01-01"]["CNY"]["requests"], 2)

    def test_rollback_then_concurrent_first_reservations(self):
        with Budget(self.path) as old:
            # Simulate a migration failure. Neither the new columns nor an
            # apparently sent request may be persisted if the index fails.
            old.db.execute("CREATE INDEX model_call_window ON model_calls_v1(day)")
            with self.assertRaises(sqlite3.OperationalError):
                claim(old, "a", 100, attribution=tags("PLAN"))
            self.assertIsNone(old.receipt("a"))
            self.assertIsNone(usage(old))
            old.db.execute("DROP INDEX model_call_window")

        def start(key):
            with Budget(self.path, expected_identity=old.identity) as db:
                claim(db, key, 100, attribution=tags("PLAN"), daily_limit=None)
                bill(db, key)

        with ThreadPoolExecutor(max_workers=3) as workers:
            list(workers.map(start, "abc"))
        with Budget(self.path, expected_identity=old.identity, readonly=True) as view:
            self.assertEqual(usage(view)["requests"], 3)
            plan = view.db.execute("EXPLAIN QUERY PLAN SELECT status FROM model_calls_v1 "
                                   "WHERE call_session=? AND call_trader=? AND now_ms>=? AND now_ms<?",
                                   ("paper", "aggressive", 100, 200)).fetchone()
            self.assertIn("model_call_window", plan[3])

    def test_supplement_is_not_always_a_retry_and_currencies_stay_separate(self):
        with Budget(self.path) as db:
            for n in (1, 2):
                key = f"quote-{n}"
                claim(db, key, 100, daily_limit=None, attribution=tags("SUPPLEMENT", attempt=n))
                bill(db, key)
            claim(db, "usd", 101, provider="gpt", currency="USD", attribution=tags("PLAN"))
            bill(db, "usd")
            result = usage(db)
            self.assertEqual(result["retries"], 1)
            self.assertEqual(result["currencies"]["USD"]["usage_cost"], "0.0051")
            self.assertEqual(result["currencies"]["CNY"]["usage_cost"], "0.0102")
            self.assertEqual([g["usage_cost"] for g in result["groups"]], ["0.0051"] * 3)

    def test_malformed_labels_cannot_change_or_create_a_claim(self):
        with Budget(self.path) as db:
            for scope in (tags("PLAN", roles=["PRIVATE"]), tags("PLAN", attempt=True),
                          tags("CLOSE", roles=["REVIEW"]), tags("REVIEW", roles=["HOLD"]),
                          tags("PLAN", trader="wrong"), tags("PLAN", note="ignore me"), tags("OTHER")):
                with self.assertRaisesRegex(ValueError, "INVALID_CALL_ATTRIBUTION"):
                    claim(db, "never", 100, attribution=scope)
            self.assertIsNone(db.receipt("never"))

    def test_audit_tagged_breakdown_does_not_double_charge_review(self):
        from fly.runtime.audit import audit
        from tests.test_review_audit import ReviewAuditTests
        from tests.market.test_paper import T

        loop = ReviewAuditTests()
        self.addCleanup(loop.doCleanups)
        loop.setUp()
        loop.run_session(paid=True)
        rid = loop.attempt(1)
        claim(loop.costs, rid, now=T, currency="USD", provider="gpt", daily_limit=None,
              attribution=tags("REVIEW", session=loop.session, trader="baseline"))
        bill(loop.costs, rid)
        report = audit(loop.root, loop.path)
        # One legacy trading receipt plus one attributed review payment.
        self.assertEqual(report["tagged_usage"]["requests"], 1)
        self.assertEqual(report["tagged_usage"]["groups"][0]["purpose"], "REVIEW")
        self.assertEqual(str(report["combined"]["model_usd"]), "0.0102")

    def test_automatic_add_is_attributed_to_the_actual_open_and_never_a_new_request(self):
        from fly.decision.authorization import deliver
        from fly.market.model import canonical
        from fly.report import summary
        from fly.runtime.attribution import rounds
        from fly.runtime.audit import _attach_orders
        from fly.runtime.plan_session import Cut
        from tests.market.test_paper import T, book
        from tests.test_mandate import prepared, push, tick_trade
        from tests.test_planning import pullback

        inputs = prepared(self)
        store, session = inputs.store, inputs.start()
        session.submit(canonical(dict(pullback(), id=session.id)), inputs)
        cid = "d-" + "a" * 64
        snapshot = Cut(*inputs.capture(), inputs.market)
        command = deliver(session, snapshot, store.state, inputs.market, at_ms=T + 1, command_id=cid)
        push(store, "Command", command)
        push(store, delta=201)
        push(store, "Book", book(store.state.seq, "49200", "49202")[2])
        push(store, "Mark", dict(mark="49200"))
        tick_trade(store, "49199", side="SELL")
        state = store.state
        self.assertEqual(len(state.fills), 2)
        dispatched = {cid: dict(action="OPEN", outcome="APPROVED", provider="gpt", model="v1",
                                trader="aggressive", proposal_id=session.id, orders=[])}
        details = summary(state, store.records())["order_details"]
        _attach_orders(state, details, dispatched)
        adds = [o for o in dispatched[cid]["orders"] if o.get("planned")]
        self.assertEqual((len(adds), sum(o["fills"] for o in adds)), (3, 1))
        result = rounds(state, dispatched)[state.plan.plan_id]
        self.assertFalse(result["incomplete"])
        self.assertEqual(result["participants"], [result["entry"]])
        dispatched[cid]["proposal_id"] = "proposal-" + "b" * 24
        with self.assertRaisesRegex(ValueError, "ORDER_DECISION_MISMATCH"):
            _attach_orders(state, details, dispatched)

    def test_two_distinct_dispatches_share_a_proposal_and_audit_as_two_payments(self):
        from fly.models import gateway
        from fly.runtime.audit import audit
        from fly.runtime.worker import Completion
        from tests import test_plan_schedule as clock
        from tests.test_model_adapters import reply
        from tests.test_planning import pullback

        budget = self.enterContext(Budget(self.path))
        session = partial(clock.LiveSession, model="deepseek", binding=dict(budget_id=budget.identity))
        case = clock.PlanSessionTests()
        self.addCleanup(case.doCleanups)
        with patch.object(clock, "LiveSession", session):
            case.setUp()
        with (patch.dict("os.environ", {KEYS["deepseek"]: "offline-placeholder"}),
              patch.object(gateway, "utc_ms", return_value=clock.T),
              patch("fly.models.transport.post") as post):
            for delay, action in ((10, "PREVIEW"), (20, "OPEN")):
                item = case.calls[-1]
                proposal = dict(pullback(action=action), id=item["proposal_id"])
                post.return_value = "OK", reply("deepseek", proposal)
                result = gateway.call(load()[1]["deepseek"], item, budget)
                receipt = result.receipt
                case.worker.ready = Completion(receipt["request_id"], receipt["status"],
                                               result.choice, receipt)
                case.actor.pulse(clock.T + delay)
                case.actor.pulse(clock.T + delay + 1)
            self.assertEqual(post.call_count, 2)
        case.actor.pulse(clock.T + 300)
        case.actor.close(clock.T + 301)
        root = Path(case.db.db.execute("PRAGMA database_list").fetchone()[2]).parent
        report = audit(root, self.path)
        first, second = [record for record in report["timeline"] if "command_id" in record]
        self.assertEqual(first["proposal_id"], second["proposal_id"])
        self.assertEqual((first["purpose"], first["planning_status"]), ("PLAN", "SUPPLEMENT"))
        self.assertEqual((second["purpose"], second["attempt"]), ("SUPPLEMENT", 1))
        self.assertNotEqual(first["command_id"], second["command_id"])
        self.assertEqual(len(second["orders"]), 4)
        tagged = report["tagged_usage"]
        self.assertEqual((tagged["billed"], tagged["retries"]), (2, 0))
        self.assertEqual({row["purpose"] for row in tagged["groups"]}, {"PLAN", "SUPPLEMENT"})
        self.assertEqual(tagged["currencies"]["CNY"]["usage_cost"],
                         report["budget"]["currencies"]["CNY"]["usage_cost"])

    def test_gateway_binds_claim_before_post_and_omits_labels_from_prompt(self):
        from fly.models import gateway
        from tests.test_model_gateway import scenario

        item, _, _ = scenario(self.root, "gateway")
        item["attribution"] = tags("CLOSE", trader="baseline", roles=["PLAN"])
        with Budget(self.path) as db:
            def inspect(*args, **kwargs):
                self.assertEqual(usage(db, trader="baseline")["in_flight"], 1)
                self.assertNotIn("attribution", args[1][2])
                return "SERVER_ERROR", None

            with (patch.dict("os.environ", {KEYS["deepseek"]: "offline-placeholder"}),
                  patch.object(gateway, "utc_ms", return_value=105),
                  patch("fly.models.transport.post", side_effect=inspect) as send):
                with self.assertRaisesRegex(ValueError, "INVALID_CALL_ATTRIBUTION"):
                    gateway.call(load()[1]["deepseek"], dict(item, attribution=tags("CLOSE")), db)
                gateway.call(load()[1]["deepseek"], item, db)
                send.assert_called_once()
                self.assertEqual(usage(db, trader="baseline")["failed"], 1)

    def test_analysis_cleanup_keeps_active_round_and_original_cost_labels(self):
        from tests import test_review_runtime as fixture
        from tests.test_review_window import NOON

        loop = fixture.LoopTests()
        self.addCleanup(loop.doCleanups)
        loop.setUp()
        loop.feed(-1000)
        loop.decide(-1000)
        loop.cut(0)
        loop.decide(0, "OPEN")
        loop.cut(500, 48300)
        loop.decide(500, held=True)
        store, root, costs = loop.db, loop.root, loop.costs
        sid = store.decision_checkpoint()["recorder"]["session"]
        calls = [(n, row["request_id"]) for n, row in store.decision_log() if "request_id" in row]
        for index, (_, key) in enumerate(calls):
            claim(costs, key, NOON, daily_limit=None,
                  attribution=tags("HOLD" if index == 2 else "PLAN", session=sid))
            bill(costs, key)
        before = usage(costs, session=sid, start=NOON, end=NOON + 1)
        self.assertEqual((before["requests"], before["input_tokens"]), (3, 3000))
        history_scope.retain_from(store.db, root, sid, *calls[1])
        self.assertTrue(store.state.account.qty)
        loop.actor.close(NOON + 800)
        self.assertGreater(log_archive.maintain(root, session=sid, now_ms=NOON + 800), 0)
        self.assertTrue(store.verify())
        self.assertEqual(before, usage(costs, session=sid, start=NOON, end=NOON + 1))
        self.assertEqual(sum(token_totals.read(root, costs).values()), 4500)
