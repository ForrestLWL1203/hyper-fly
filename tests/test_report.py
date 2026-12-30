"""Section 7.6. Execution reports must count orders independently of fills."""

import json
import unittest
from decimal import Decimal as D

from fly.ledger import Account, apply_fill
from fly.orders import Order, Plan
from fly.report import summary
from fly.state import State
from tests.support import config


def new_state():
    return State(
        config(),
        Account(D(5000)),
        now=500,
        mark=D(85000),
        mark_ms=500,
        high_water=D(5000),
        plan=Plan("p", 1, D(84000), D(1000), True, D("0.1"), D(5000), D(100), D(0)),
    )


def order(state, oid, cid="c", decision="d", execution="IOC", qty="0.02", px="85002", **attrs):
    result = Order(
        oid,
        oid,
        cid,
        decision,
        "p",
        "OPEN",
        1,
        D(qty),
        D(px),
        execution,
        5000,
        20,
        reference_px=D(85000),
        **attrs,
    )
    state.orders[oid] = result
    return result


def fill(state, o, qty, px, fee, time):
    qty, px, fee = D(qty), D(px), D(fee)
    realized = apply_fill(state.account, o.side * qty, px, fee)
    o.fill(qty)
    state.fills.append(
        dict(
            order_id=o.order_id,
            px=px,
            qty=qty,
            fee=fee,
            time_ms=time,
            side=o.side,
            realized=realized,
            role="maker" if o.execution == "ALO" else "taker",
        )
    )


class ReportTests(unittest.TestCase):
    def test_flat_before_first_market_event(self):
        s = State(config(), Account(D(5000)), now=0)
        result = summary(s, iter([]))
        self.assertEqual(result["account"]["available"], D(5000))
        self.assertFalse(result["controls"]["mark_fresh"])
        self.assertIsNone(result["plan"])
        self.assertFalse(result["order_details"])
        json.dumps(result, default=str, sort_keys=True)

    def test_twenty_fills_one_order_no_extra_slippage_charge(self):
        s = new_state()
        o = order(s, "o1")
        for i in range(20):
            px, fee = ("85000", "0.03825") if i < 10 else ("85002", "0.0382509")
            fill(s, o, "0.001", px, fee, 50 + i)
        s.account.expenses = D("0.2")
        s.identities["command/c"] = json.dumps(
            dict(action="OPEN", snapshot_id="snap", decision_id="d", command_id="c", execution="IOC")
        )
        r = summary(s, iter([dict(kind="APPROVED", command_id="c", reason="OK")]))
        self.assertEqual(r["account"]["equity"], D("4999.214991"))
        self.assertEqual(r["account"]["net_after_costs"], D("-0.985009"))
        self.assertEqual(r["account"]["available"], D("4659.214991"))
        self.assertEqual(r["fees"]["taker"], D("0.765009"))
        self.assertEqual(r["orders"]["count"], 1)
        self.assertEqual(r["decisions"]["filled"], 1)
        self.assertEqual(r["fills"]["count"], 20)
        row = r["order_details"]["o1"]
        self.assertEqual(row["snapshot_id"], "snap")
        self.assertEqual(row["avg_px"], D(85001))
        self.assertEqual(row["adverse_px"], D(1))
        self.assertEqual(row["first_fill_ms"], 30)
        self.assertEqual(row["last_fill_ms"], 49)

    def test_ladder_independent_decisions_and_margin_reserve(self):
        for batch in (True, False):
            with self.subTest(batch=batch):
                s = new_state()
                s.account.qty, s.account.cost = D("0.02"), D(1700)
                for i in range(3):
                    cid = "0" if batch else str(i)
                    o = order(
                        s,
                        f"order-{i}",
                        cid,
                        f"decision-{cid}",
                        "ALO",
                        "0.01",
                        "84500",
                        usage="ADVERSE_ADD",
                        status="RESTING",
                        accepted_seq=i + 1,
                    )
                    o.action = "ADD"
                r = summary(s, [])
                self.assertEqual(r["orders"]["count"], 3)
                self.assertEqual(r["orders"]["active"], 3)
                self.assertEqual(r["decisions"]["placed"], 1 if batch else 3)
                self.assertEqual(r["orders"]["by_usage"]["ADVERSE_ADD"], 3)
                self.assertEqual(r["account"]["reserved"], D("510.38025"))
                self.assertEqual(r["account"]["available"], D("4149.61975"))
                self.assertEqual(r["orders"]["by_execution"]["ALO"]["posted"], 3)

    def test_rejected_add_without_order_and_gap(self):
        s = new_state()
        s.identities["command/bad"] = json.dumps(
            dict(action="ADD", command_id="bad", decision_id="d2", snapshot_id="s3", execution="IOC")
        )
        s.gaps.add("Book")
        s.daily["2025-01-01"] = D("-30")
        s.max_drawdown = D("0.006")
        s.mode, s.frozen = "PAUSED", True
        records = [
            dict(kind="REJECTED", command_id="bad", reason="RISK_BUDGET", risk={"used": D(30)}),
            dict(kind="GAP", stream="Book"),
        ]
        r = summary(s, iter(records))
        self.assertEqual(r["orders"]["count"], 0)
        self.assertEqual(r["decisions"]["add_requested"], 1)
        self.assertEqual(r["decisions"]["add_rejected"], 1)
        self.assertEqual(r["decisions"]["add_filled"], 0)
        self.assertEqual(r["reviews"]["bad"]["risk"]["used"], D(30))
        ioc = r["orders"]["by_execution"]["IOC"]
        self.assertEqual(ioc["requested"], 1)
        self.assertEqual(ioc["rejected"], {"RISK_BUDGET": 1})
        self.assertEqual(r["gaps"]["events"], {"Book": 1})
        self.assertEqual(r["gaps"]["active"], ["Book"])
        self.assertEqual(r["daily"], {"2025-01-01": D(-30)})
        self.assertEqual(r["max_drawdown"], D("0.006"))
        self.assertEqual(r["mode"], "PAUSED")
        self.assertTrue(r["frozen"])

    def test_expiry_child_contributes_fills_but_no_new_decision(self):
        s = new_state()
        o = order(s, "parent", execution="ALO", px="84500", accepted_seq=1)
        fill(s, o, "0.006", "84500", "0.07605", 100)
        o.cancel("EXPIRY")
        child = order(
            s, "child", decision="system", qty="0.014", px="84510", origin="EXPIRY", parent="parent"
        )
        fill(s, child, "0.014", "84510", "0.532413", 200)
        r = summary(s, [])
        self.assertEqual(r["orders"]["count"], 2)
        self.assertEqual(r["decisions"]["placed"], 1)
        self.assertEqual(r["decisions"]["filled"], 1)
        self.assertEqual(r["orders"]["by_execution"]["ALO"]["canceled_qty"], D("0.014"))
        self.assertEqual(r["orders"]["by_execution"]["IOC"]["filled_qty"], D("0.014"))
        self.assertEqual(r["order_details"]["child"]["parent"], "parent")
        self.assertEqual(r["fees"]["maker"], D("0.07605"))

    def test_exit_counts_closed_rounds_only(self):
        s = new_state()
        s.plan.exit_reason = "STOP"
        for i, reason in enumerate(
            ("STOP_GAP", "MANUAL", "STOP", "STOP", "FLAT", "LIQUIDATION", "OTHER")
        ):
            s.rounds.append(dict(plan_id=str(i), reason=reason, uncertain=False))
        r = summary(s, [])
        self.assertEqual(
            r["exit_reasons"],
            {"STOP_GAP": 1, "MANUAL": 1, "STOP": 2, "FLAT": 1, "LIQUIDATION": 1, "OTHER": 1},
        )
        self.assertEqual(sum(r["exit_reasons"].values()), r["rounds"])

    def test_replacement_and_expiry_first_fill_share_the_original_decision(self):
        s = new_state()
        root = order(s, "root", "add", "ai-add", execution="ALO")
        root.action = "ADD"
        root.cancel("USER")
        replacement = order(
            s, "replacement", "edit", "ai-edit", execution="ALO", origin="REPLACE", parent=root.order_id
        )
        replacement.action = "ADD"
        replacement.cancel("EXPIRY")
        child = order(s, "child", "auto", "system", origin="EXPIRY", parent=replacement.order_id)
        child.action = "ADD"
        fill(s, child, "0.02", "85000", "0.765", 300)
        records = [
            dict(kind="APPROVED", command_id=cid, action="ADD", reason="OK")
            for cid in ("add", "edit", "auto")
        ]
        r = summary(s, records)
        self.assertEqual(r["orders"]["count"], 3)
        self.assertEqual(r["decisions"]["placed"], 1)
        self.assertEqual(r["decisions"]["filled"], 1)
        self.assertEqual(r["decisions"]["add_requested"], 1)
        self.assertEqual(r["decisions"]["add_filled"], 1)
        self.assertEqual(r["order_details"]["child"]["root_decision_id"], "ai-add")

    def test_maker_evidence_counts_prints_and_allocations_separately(self):
        s = new_state()
        first = order(s, "a", execution="ALO", px="84500", qty="0.002", accepted_seq=1)
        second = order(s, "b", execution="ALO", px="84500", qty="0.005", accepted_seq=2)
        far = order(s, "far", execution="ALO", px="84250", accepted_seq=3, status="RESTING")
        s.queues["1:84250"] = [dict(order_id=far.order_id, ready_ms=None)]
        for o in (first, second):
            fill(s, o, "0.002", "84500", "0.02535", 100)
            s.fills[-1].update(evidence="same_price", source="trade/BTC/100/T1")
        fill(s, second, "0.001", "84500", "0.012675", 101)
        s.fills[-1].update(evidence="through_trade_estimate", source="trade/BTC/101/T2")
        second.cancel("QUEUE_UNCERTAIN")
        records = [dict(kind="RESTING", order_id=oid, note="QUEUE_UNKNOWN") for oid in ("a", "far")]
        records += [dict(kind="GAP", stream="Trade"), dict(kind="GAP", stream="Mark")]
        r = summary(s, iter(records))
        evidence = r["maker_evidence"]
        self.assertEqual(evidence["same_price"], dict(trade_count=1, fill_count=2, qty=D("0.004")))
        self.assertEqual(
            evidence["through_trade_estimate"], dict(trade_count=1, fill_count=1, qty=D("0.001"))
        )
        self.assertEqual(evidence["queue_unknown_active"], 1)
        self.assertEqual(evidence["queue_unknown_orders"], 2)
        self.assertEqual(evidence["queue_uncertain_orders"], 1)
        self.assertEqual(evidence["fully_filled_orders"], 1)
        self.assertEqual(evidence["partially_filled_orders"], 1)
        self.assertEqual(evidence["unfilled_orders"], 1)
        self.assertEqual(evidence["gap_events"], 2)
        self.assertEqual(evidence["trade_gap_events"], 1)
        self.assertEqual(
            r["order_details"]["b"]["maker_qty"],
            {"same_price": D("0.002"), "through_trade_estimate": D("0.001")},
        )

    def test_real_scenarios(self):
        from tests.support import events
        from tests.test_ioc import drive

        state, log = drive(events("alo_cancel_stop"))
        report = summary(state, iter(log))
        self.assertEqual(report["maker_evidence"]["same_price"]["qty"], D("0.012"))
        self.assertEqual(report["maker_evidence"]["same_price"]["trade_count"], 3)
        self.assertEqual(report["fees"]["maker"], D("0.1521"))
        self.assertEqual(report["account"]["equity"], D("4992.19484"))
        self.assertIn("2025-01-01", report["daily"])
        state, log = drive(events("risk_rejected"))
        report = summary(state, iter(log))
        self.assertEqual(report["decisions"]["add_rejected"], 1)
        self.assertEqual(report["orders"]["by_execution"]["IOC"]["rejected"]["RISK_BUDGET"], 1)
