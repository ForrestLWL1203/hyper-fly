import unittest
from decimal import Decimal as D

from fly.engine import step
from tests.support import events


def drive(inputs):
    state, log = None, []
    for event in inputs:
        state, records = step(state, event)
        log.extend(records)
    return state, log


class IocFlow(unittest.TestCase):
    def test_b(self):
        state, _ = drive(events())
        self.assertEqual(state.account.cash, D("4992.882"))
        self.assertEqual(len(state.fills), 4)
        self.assertIsNone(state.plan)

    def test_a(self):
        state, log = drive(events("risk_rejected"))
        self.assertTrue(any(i.get("reason") == "RISK_BUDGET" for i in log))
        self.assertEqual(state.account.qty, D(".02"))
