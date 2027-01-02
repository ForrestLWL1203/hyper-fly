"""Local conditional entries do not become positions until the IOC actually fills."""

from pathlib import Path

from fly.dashboard import mapper
from fly.dashboard.decision_index import DecisionIndex
from fly.dashboard.decisions import collect
from fly.decision import ledger
from fly.decision.protocol import permissions
from fly.engine import manual_matches
from tests.market.test_paper import T, book, mark, trade
from tests.test_dashboard_inventory import inventory
from tests.test_decision_order_plan import PLAN
from tests.test_entry_attention import _EntrySession


class ConditionalViews(_EntrySession):
    strategy = "aggressive"

    def register(self, ttl_ms=900000):
        self.feed(mark(0), book(0), trade(0, "seed", "0.01", "48000"))
        self.actor.pulse(T + 1)
        self.worker.answer("OPEN", plan=PLAN, limit_px="48005", trigger=dict(
            operator="<=", value="47990", then=["48002"], ttl_ms=ttl_ms,
        ))
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        self.assertTrue(self.actor.state.live(), self.actor.log.get("result"))

    def current(self):
        state = self.actor.state
        inv = inventory(state)
        page = mapper.positions(inv.page("all", 1, "", 0), {}, 1, 1)
        row, = page["rows"]
        self.assertEqual((row["status"], row["qty"], row["notional"]), ("pending", 0, 0))
        self.assertEqual((page["summary"]["opens"], page["summary"]["holding"]), (0, 0))
        self.assertNotIn("position", mapper.exposure(inv, state.version))
        self.assertNotIn("condition", row)
        detail = mapper.position(inv.detail(row["id"], state), DecisionIndex(), 1)
        self.assertEqual(detail["fills"], [])
        order, = detail["orders"]
        self.assertNotIn("trigger", order)
        return row, order

    def test_pending_then_armed_entry_preserves_control_and_execution_state(self):
        self.register()
        row, order = self.current()
        self.assertTrue(row["awaiting"])
        self.assertTrue(order["cancelable"])
        self.assertEqual(order["condition"], "≤$47990→≥$48002 · 已达 0/2")
        self.assertEqual(order["expires"], order["at"] + 900000)
        self.feed(trade(20, "first", "0.01", "47990"))
        self.actor.pulse(T + 21)
        state = self.actor.state
        row, order = self.current()
        self.assertEqual(order["condition"], "≤$47990→≥$48002 · 已达 1/2")
        self.assertTrue(manual_matches(state, dict(
            action="MANUAL_CANCEL", order_id=order["id"],
            plan_id=row["id"], account_version=row["accountVersion"],
        )))
        facts = ledger.project(state, [], compact=True)
        line, = (line for line in facts["lines"] if "本地待触发" in line)
        self.assertIn("≤$47990→≥$48002，已达1/2", line)
        self.assertIn(f"余{order['expires'] - state.now}ms", line)
        self.assertIn("CANCEL", facts["actions"])
        self.assertNotIn("OPEN", facts["actions"])
        protocol = permissions(state, ledger.order_refs(state), [], facts["actions"],
                               executable=True, timeout_ms=30000)
        self.assertEqual(protocol["cancel"], {"o1": order["id"]})
        self.assertTrue(protocol["awaiting_trigger"])
        self.feed(trade(30, "second", "0.01", "48002"))
        self.actor.pulse(T + 31)
        row, order = self.current()
        self.assertNotIn("awaiting", row)
        self.assertTrue(order["cancelable"])
        self.assertNotIn("condition", order)
        self.assertNotIn("expires", order)
        self.assertIn("条件已达 在途", " ".join(ledger.project(self.actor.state, [])["lines"]))
        self.actor.pulse(T + 140)
        self.assertIn("等待触发后的新盘口", " ".join(ledger.project(self.actor.state, [])["lines"]))
        self.assertFalse(self.actor.state.account.qty)
        self.feed(book(150, "48002", "48003"))
        self.actor.pulse(T + 151)
        self.assertEqual(inventory(self.actor.state).stats["holding"], 1)
        self.actor.close(T + 152)
        self.assertTrue(self.db.verify())

    def test_decision_receipt_reports_registration_only_and_reuses_command_read(self):
        self.register()
        cp = self.db.decision_checkpoint()
        out = Path(self.db.db.execute("PRAGMA database_list").fetchone()[2]).parent
        index = DecisionIndex()
        queries = []
        self.db.db.set_trace_callback(queries.append)
        try:
            index.refresh(self.db.db, cp, out)
            row, = mapper.decisions(index.page(), index)["rows"]
            self.assertNotIn("result", row)
            detail = mapper.decision(index.detail(row["id"]), {})
        finally:
            self.db.db.set_trace_callback(None)
        self.assertEqual(sum("kind='Command'" in q for q in queries), 1, queries)
        self.assertTrue(row["success"])
        self.assertIn("已登记条件开仓", detail["result"])
        self.assertIn("≤$47990→≥$48002，有效期 15 分钟", detail["result"])
        self.assertNotIn("已成交", detail["result"])
        legacy = collect(self.db, cp, out)["decisions"][0]
        self.assertEqual(legacy["outcome"], "待触发")
        self.assertIn("已登记条件开仓", legacy["detail"])
        self.actor.close(T + 12)
        self.assertTrue(self.db.verify())

    def assert_unfilled(self, reason, now):
        state = self.actor.state
        inv = inventory(state)
        history, = inv.rows.values()
        self.assertEqual(history["status"], "cancelled")
        self.assertFalse(history["qty"] or history["pending"] or inv.current)
        self.assertFalse(inv.stats["holding"] or inv.stats["closed"])
        self.assertFalse(inv.stats["opens"])
        cp = self.db.decision_checkpoint()
        out = Path(self.db.db.execute("PRAGMA database_list").fetchone()[2]).parent
        index = DecisionIndex()
        index.refresh(self.db.db, cp, out)
        row, = mapper.decisions(index.page(), index)["rows"]
        detail = mapper.decision(index.detail(row["id"], orders=state.orders), inv.rows)
        self.assertTrue(detail["success"])
        self.assertIn(reason + "，未成交", detail["result"])
        self.assertEqual(detail["positionId"], history["id"])
        self.assertNotIn("已成交", detail["result"])
        self.assertNotIn(reason, index.detail(row["id"])["result"])
        self.actor.close(now)
        self.assertTrue(self.db.verify())

    def test_protection_invalidates_unfilled_entry_without_losing_decision_evidence(self):
        self.register()
        self.feed(trade(20, "through-stop", "0.01", "47499"))
        self.actor.pulse(T + 21)
        self.assert_unfilled("保护价已失效", T + 22)

    def test_expired_entry_on_a_continuous_market_does_not_report_a_fill(self):
        self.register(ttl_ms=60000)
        for t in range(1000, 60001, 1000):
            self.feed(mark(t), book(t), trade(t, str(t), "0.01", "48000"))
        self.actor.pulse(T + 60011)
        self.assert_unfilled("开仓已到期", T + 60012)

    def test_only_numeric_trigger_prices_are_included(self):
        self.assertEqual(
            ledger.trigger_path(dict(operator=">=", value="48100.0", then=["48000", "48050"])),
            "≥$48100→≤$48000→≥$48050",
        )
        self.assertNotIn("private", ledger.trigger_path(dict(operator="<=", value="private")))
