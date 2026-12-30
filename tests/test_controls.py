import unittest
from decimal import Decimal as D

from fly.engine import step, step_group
from fly.model import Event
from tests.support import command, events
from tests.test_ioc import drive


def send(s, kind, payload, delta=1):
    return step(
        s,
        Event.parse(
            dict(
                event_id=f"e{s.seq + 1}",
                seq=s.seq + 1,
                recv_ms=s.now + delta,
                kind=kind,
                payload=payload,
            )
        ),
    )


class Controls(unittest.TestCase):
    def test_pause_maintains_stop_and_funding(self):
        s, _ = drive(events()[:4])
        s, _ = send(s, "Control", {"action": "PAUSE"})
        s, _ = send(s, "FundingSettled", dict(settlement_ms=s.now, oracle_px="85000", rate="0.0001"))
        self.assertEqual(s.account.funding, D("-.17"))
        s, _ = send(s, "Gap", dict(stream="Book", active=True))
        s, _ = send(s, "Mark", dict(mark="83900"))
        self.assertEqual(s.plan.exit_reason, "STOP")
        s, _ = send(s, "Mark", dict(mark="85500"))
        s, _ = send(s, "Book", dict(book_id="b", bids=[["84000", "1"]], asks=[["84001", "1"]]))
        self.assertEqual(s.account.qty, 0)
        self.assertEqual(s.mode, "PAUSED")

    def test_stop_and_resume(self):
        s, _ = drive(events()[:4])
        s, _ = send(s, "Control", dict(action="FLATTEN_STOP"))
        self.assertEqual((s.account.qty, s.mode), (0, "STOPPED"))
        s, _ = send(s, "Control", dict(action="RESUME"))
        self.assertEqual(s.mode, "RUNNING")

    def test_reconfigure_no_budget_creep(self):
        s, _ = drive(events()[:4])
        old = s.plan.target
        s, _ = send(
            s,
            "ConfigChanged",
            dict(risk_target=dict(mode="fixed_usd", value="200"), exposure_target="5.2"),
        )
        self.assertEqual(s.plan.target, old)
        self.assertEqual(s.config.exposure_target, D(5))
        s, _ = send(s, "ConfigChanged", dict(stale_ms=290000))
        s, _ = send(s, "Control", dict(action="FLATTEN_STOP"))
        self.assertEqual(s.config.exposure_target, D("5.2"))

    def test_stale_nonstop_and_duplicate_conflict(self):
        s, _ = drive(events()[:4])
        s, log = send(s, "Command", command(account_version=0))
        self.assertEqual(log[0]["reason"], "STALE_DECISION")
        s, _ = send(s, "Command", command(account_version=1))
        self.assertTrue(s.frozen)
        self.assertEqual(s.account.qty, D(".02"))
        s, _ = send(s, "Control", dict(action="FLATTEN_STOP"))
        self.assertEqual(s.account.qty, 0)

    def test_duplicate_expense_and_qty_at_funding_timestamp(self):
        seq = events()
        s, _ = drive(seq)
        s, _ = send(
            s, "FundingSettled", dict(settlement_ms=seq[3].recv_ms, oracle_px="85000", rate="0.0001")
        )
        self.assertEqual(s.account.funding, D("-.38"))
        start = s.account.cash
        payload = dict(source="ai", item_id="x", amount="0.5")
        for _ in range(2):
            s, _ = send(s, "Expense", payload)
        self.assertEqual((s.account.cash, s.account.expenses), (start, D(".5")))

    def test_price_print_invalidates_old_quote_even_if_flat(self):
        seq = events()
        s, _ = drive(seq[:3])
        s, _ = send(
            s,
            "Trade",
            dict(coin="BTC", block_time=s.now + 1, tid="P", aggressor="BUY", px="85000", qty="1"),
        )
        s, rec = send(s, "Command", seq[3].payload)
        self.assertEqual(s.account.qty, 0)
        self.assertEqual(rec[0]["reason"], "STALE_BOOK")

    def test_same_time_cancel_fill_funding_stop(self):
        s, _ = drive(events("alo_cancel_stop")[:8])
        at = s.now + 300
        batch = [
            Event(str(i), s.seq + i, at, k, p)
            for i, (k, p) in enumerate(
                [
                    (
                        "Trade",
                        dict(
                            coin="BTC",
                            block_time=at,
                            tid="later",
                            aggressor="SELL",
                            px="84500",
                            qty="0.001",
                        ),
                    ),
                    ("FundingSettled", dict(settlement_ms=at, oracle_px="84000", rate="0.0001")),
                    ("Gap", dict(stream="Book", active=True)),
                    ("Mark", dict(mark="84000")),
                ],
                1,
            )
        ]
        state, log = step_group(s, batch)
        self.assertEqual(state.account.qty, D("0.007"))
        self.assertEqual(state.account.funding, D("-0.0588"))
        self.assertEqual(state.plan.exit_reason, "STOP")
        self.assertFalse(state.live())
        self.assertEqual((state, log), step_group(s, batch))
