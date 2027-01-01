"""Forward labels live exclusively in the offline study, never in WaveBook."""

from copy import deepcopy
import unittest

from fly.baseline.waves import observations, read_hours, study
from fly.market.candles import HOUR
from fly.market.waves import WaveBook


def sample(*, reclaimed=True, mirror=False, double=False):
    # P0=100, P1=120, P2=110 (high=112). Right window closes at 11h.
    prices = [106, 104, 100, 108, 114, 120, 116, 114, 110, 111, 113 if reclaimed else 112]
    prices.extend([120 if reclaimed else 110] + [115] * 11)
    rows = ["open_ms,open,high,low,close,volume"]
    for i, close in enumerate(prices):
        high, low = (112 if i == 8 else close), close
        if i == 11 and double:
            high, low = 120, 110
        if mirror:
            close, high, low = 220 - close, 220 - low, 220 - high
        rows.append(f"{i * HOUR},{close},{high},{low},{close},1")
    return read_hours("\n".join(rows).encode())


class StudyTests(unittest.TestCase):
    def test_direction_and_touch_labels_are_symmetric_and_equality_is_not_reclaim(self):
        for mirror in (False, True):
            for active in (True, False):
                bars = sample(mirror=mirror, reclaimed=active)
                key = "reclaimed" if active else "unconfirmed"
                group = study(bars)["groups"][key]
                self.assertEqual(group["n"], 1)
                self.assertEqual(group["prior_first" if active else "pivot_first"], 1)
                self.assertEqual(group["same_direction_6h"], 1)
                both = study(sample(mirror=mirror, reclaimed=active, double=True))
                self.assertEqual(both["groups"][key]["same_bar"], 1)

    def test_incomplete_horizon_or_gap_does_not_invent_outcome(self):
        bars = sample()
        for subset in (bars[:-1], bars[:15] + bars[16:]):
            report = study(subset)
            self.assertEqual(report["groups"]["reclaimed"]["n"], 0)
            self.assertEqual(report["excluded"]["incomplete"], 1)

    def test_first_confirmation_matches_receipt_book_and_is_prefix_invariant(self):
        bars = sample()
        first = list(observations(bars[:11], 2))
        self.assertEqual(first, list(observations(bars, 2))[:1])
        self.assertEqual(first, list(observations(sample(double=True), 2))[:1])
        self.assertEqual(list(observations(bars[:10], 2)), [])
        book = WaveBook()
        for i, bar in enumerate(bars[:11], 1):
            row = [bar[k] for k in ("open_ms", "open", "high", "low", "close", "volume")]
            book.ingest(dict(seq=i, recv_ms=i * HOUR, venue="hl", kind="seed",
                             payload=dict(interval="1h", rows=[row])))
        facts = first[0][2]
        candidate, = book.snapshot()["frames"]["1h"]["candidates"]
        for k in ("direction", "a", "b", "reclaimed", "revisited", "retracement"):
            self.assertEqual(candidate[k], facts[k])
        for key in ("same_direction_6h", "prior_first", "overlap"):
            self.assertNotIn(key, candidate)

    def test_csv_rejects_invalid_hour_and_late_history_is_not_a_close_time_study(self):
        for row in ("1,1,1,1,1,1", "0,1,0,1,1,1", "0,1,1,1,1,1\n0,1,1,1,1,1"):
            with self.assertRaises(ValueError):
                read_hours(("open_ms,open,high,low,close,volume\n" + row).encode())
        bars = deepcopy(sample())
        bars[0]["available_ms"] += 1
        with self.assertRaisesRegex(ValueError, "LATE_WAVE_ARCHIVE_BUCKET"):
            study(bars)
