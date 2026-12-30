import unittest
from decimal import Decimal as D

from tests.support import events
from tests.test_ioc import drive


class ExposureTests(unittest.TestCase):
    def test_buffer_then_minimum_size(self):
        seq = events("exposure_buffer")
        before, _ = drive(seq[:-3])
        self.assertEqual(before.band, "BUFFER")
        self.assertEqual(before.fills, [])
        after, _ = drive(seq)
        self.assertEqual(after.band, "BUFFER")
        self.assertEqual(after.account.qty, D(".24095"))
        self.assertEqual(after.account.cash, D("4972.4549675"))
