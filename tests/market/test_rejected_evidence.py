"""Rejected observations must never become fills or revive an uncertain queue."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fly.market.journal import Archive
from fly.market.paper import simulate
from fly.store import Store
from tests.market.test_paper import SCRIPT, T, book, gap, line, mark, settlement, stream, trade
from tests.market.test_wake import clock


class RejectedEvidenceTests(unittest.TestCase):
    def replay(self, *observations, alo=True):
        root = Path(self.enterContext(TemporaryDirectory()))
        initial, order = map(json.loads, SCRIPT.read_text().splitlines())
        initial["payload"]["execution_version"] = 2
        if alo:
            order["payload"].update(execution="ALO", limit_px="47999", rest_ttl_ms=10000)
        script = root / "paper.jsonl"
        script.write_text(json.dumps(initial) + "\n" + json.dumps(order) + "\n")
        rows = list(stream(mark(0), book(0, buy_qty="0.01"), *observations))
        with Archive(root / "market.sqlite", create=True) as archive:
            for row in rows:
                archive.add(row)
        with Archive(root / "market.sqlite") as archive:
            self.assertTrue(archive.verify()["verified"])
            raw = simulate(rows, script, root / "raw.sqlite", policy=archive.policy)
            restored = simulate(
                archive.paper_rows(preserve_rejections=True),
                script,
                root / "paper.sqlite",
                policy=archive.policy,
            )
            self.assertEqual(raw, restored)
        with Store(root / "paper.sqlite", readonly=True) as ledger:
            self.assertTrue(ledger.verify())
        return restored

    def test_conflicting_trade_freezes_risk_without_filling_the_order(self):
        out = self.replay(
            trade(400, "x", "0.005"),
            line(*trade(401, "x", "0.015"), exchange_ms=T + 400),
            trade(402, "y", "0.015"),
            clock(500),
        )
        self.assertEqual(out["diagnostics"]["trade_conflict"], 1)
        self.assertTrue(out["status"]["frozen"])
        self.assertEqual(out["status"]["fills"]["count"], 0)
        self.assertEqual(out["status"]["order_details"]["open"]["reason"], "QUEUE_UNCERTAIN")

    def test_retransmission_even_after_ttl_does_not_break_fifo(self):
        out = self.replay(
            trade(400, "x", "0.005"),
            mark(3000),
            book(3000, buy_qty="0.005"),
            line(*trade(5500, "x", "0.005"), exchange_ms=T + 400),
            trade(5501, "y", "0.015"),
        )
        self.assertFalse(out["status"]["frozen"])
        self.assertEqual(out["status"]["gaps"]["events"], {})
        self.assertEqual(out["status"]["order_details"]["open"]["status"], "FILLED")

    def test_invalid_first_print_cannot_be_replaced_under_the_same_identity(self):
        out = self.replay(
            trade(10, "x", "0.000001"),
            line(*trade(11, "x", "0.02"), exchange_ms=T + 10),
            trade(12, "next", "1", px="48000"),
            clock(400),
        )
        self.assertEqual(out["diagnostics"]["trade_invalid_size"], 1)
        self.assertEqual(out["diagnostics"]["trade_conflict"], 1)
        self.assertTrue(out["status"]["frozen"])
        self.assertFalse(out["status"]["order_details"])

    def test_disordered_or_invalid_print_cancels_fifo_before_next_fill(self):
        for reason, stamp, size in (
            ("late", 350, "1"),
            ("out_of_order", 4499, "1"),
            ("future_time", 5501, "1"),
            ("invalid_size", 5500, "0.000001"),
            ("invalid_size", 5500, "0.020001"),
        ):
            with self.subTest(reason=reason, size=size):
                out = self.replay(
                    mark(3000),
                    book(3000),
                    trade(4500, "valid", "0.001", px="48000"),
                    line(*trade(5500, "lost", size), exchange_ms=T + stamp),
                    trade(5501, "next", "2"),
                    clock(5600),
                )
                self.assertEqual(out["diagnostics"]["trade_" + reason], 1)
                self.assertFalse(out["status"]["frozen"])
                self.assertEqual(out["status"]["fills"]["count"], 0)
                order = out["status"]["order_details"]["open"]
                self.assertEqual((order["status"], order["reason"]), ("CANCELED", "QUEUE_UNCERTAIN"))

    def test_resume_waits_for_valid_fresh_print(self):
        rows = [
            trade(10, "before", "1", px="48000"),
            gap(20, "trade"),
            gap(30, "trade", False),
            line(*trade(30, "before", "1", px="48000"), exchange_ms=T + 10),
        ]
        out = self.replay(*rows, clock(400))
        self.assertEqual(out["decisions"][0]["reason"], "TRADE_GAP")
        self.assertIn("Trade", out["status"]["gaps"]["active"])
        rows.append(line(*trade(40, "bad", "1"), exchange_ms=T + 41))
        out = self.replay(*rows, clock(400))
        self.assertEqual(out["decisions"][0]["reason"], "TRADE_GAP")
        out = self.replay(*rows, trade(50, "good", "0.000010", px="48000"), clock(400))
        self.assertNotIn("Trade", out["status"]["gaps"]["active"])
        self.assertEqual(out["status"]["order_details"]["open"]["status"], "RESTING")

    def test_book_conflict_blocks_execution_without_replacing_depth(self):
        bad = line(*book(0, ask="48005"))
        bad["recv_ms"] += 150
        out = self.replay(bad, clock(500), alo=False)
        self.assertTrue(out["status"]["frozen"])
        self.assertEqual(out["diagnostics"]["book_conflict"], 1)
        self.assertFalse(out["status"]["controls"]["book_fresh"])
        self.assertEqual(out["status"]["fills"]["count"], 0)

    def test_funding_conflict_does_not_charge_the_account_twice(self):
        bad = line(*settlement(550, 400))
        bad["payload"]["rate"] = "0.002"
        out = self.replay(settlement(500, 400), bad, alo=False)
        self.assertEqual(out["funding_settlements"], 1)
        self.assertEqual(out["diagnostics"]["settlement_conflict"], 1)
        self.assertTrue(out["status"]["frozen"])
        self.assertTrue(out["status"]["controls"]["mark_fresh"])
        self.assertTrue(out["status"]["controls"]["book_fresh"])
