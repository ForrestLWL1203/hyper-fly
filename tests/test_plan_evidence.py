"""Offline plan evidence must be reproducible at a particular HL cursor."""

from copy import deepcopy
from decimal import localcontext
import json
import unittest

from fly.decision.plan_evidence import compact, evidence
from fly.market.candles import DAY, HOUR, MINUTE
from fly.market.core import Market


NOW = 40 * DAY


def seed(seq, interval, rows, received=NOW):
    return dict(venue="hl", kind="seed", seq=seq, recv_ms=received,
                payload=dict(interval=interval, rows=rows))


def candle(start, o="49500", h="50300", l="48300", c="49600"):
    return [start, o, h, l, c, "2"]


def snapshot(*events):
    market = Market()
    for event in events:
        assert market.step(event)[0] is None
    return market.snapshot(as_of=NOW)


class PlanEvidenceTests(unittest.TestCase):
    def test_amplitude_is_not_an_invalidation_anchor(self):
        snap = snapshot()
        windows = snap["venues"]["hl"]["candles"]["windows"]
        windows["15m"]["atr14"] = "150"
        windows["1h"]["forming"] = {"low": "48200", "coverage": "complete"}
        self.assertEqual(evidence(snap)["anchors"], {})
        self.assertIsNone(evidence(snap)["holding"]["1h"]["median_usd"])
        self.assertNotIn("48200", compact(evidence(snap)))

    def test_only_last_complete_verified_hl_prices_can_be_referenced(self):
        snap = snapshot(seed(1, "1h", [candle(NOW - HOUR)]))
        bar = snap["venues"]["hl"]["candles"]["windows"]["1h"]["closed"]
        original = deepcopy(snap)
        facts = evidence(snap)
        self.assertEqual(snap, original)
        self.assertEqual(set(facts["anchors"]), {"1h.high", "1h.low", "1h.close"})
        low = facts["anchors"]["1h.low"]
        self.assertEqual((low["px"], low["source"], low["tf"]), ("48300", "hl", "1h"))
        self.assertEqual((low["open_ms"], low["confirmed_ms"]), (NOW - HOUR, NOW))
        self.assertEqual(json.loads(json.dumps(facts)), facts)
        self.assertIn("1h=50300/48300/49600", compact(facts))
        self.assertEqual(facts["holding"]["1h"]["n"], 1)
        for field, value in (
            ("coverage", "partial"), ("open_ms", NOW - 2 * HOUR), ("open_ms", NOW),
            ("open_ms", NOW - HOUR + 1), ("high", "49500"), ("low", 48300),
            ("close", "NaN"), ("open", "-5"),
        ):
            with self.subTest(field=field, value=value):
                bar[field] = value
                self.assertEqual(evidence(snap)["anchors"], {})
                bar[field] = original["venues"]["hl"]["candles"]["windows"]["1h"]["closed"][field]

    def test_horizon_extrema_relative_to_first_open_not_final_close(self):
        event = seed(1, "1h", [
            candle(NOW - 4 * HOUR, "50100", "50160", "50000", "50050"),
            candle(NOW - 3 * HOUR, "50050", "50100", "49920", "49921"),
            candle(NOW - 2 * HOUR, "49500", "49800", "49200", "49600"),
            candle(NOW - HOUR, "49600", "49801", "49400", "49700"),
        ])
        snap = snapshot(event)
        with localcontext() as ctx:
            ctx.prec = 2
            facts = evidence(snap, bars=[event])
        self.assertEqual(facts["holding"]["1h"]["n"], 4)  # latest counted once
        pair = facts["holding"]["2h"]
        self.assertEqual((pair["n"], pair["missing"]), (2, 28))
        self.assertEqual(pair["median_usd"], {
            "range": "420.5", "long_adverse": "240", "short_adverse": "180.5",
        })
        self.assertIn("2h[2/30]=420.5/240/180.5", compact(facts))
        self.assertEqual(facts["holding"]["4h"]["median_usd"]["long_adverse"], "900")

    def test_no_bridge_over_gaps_or_backfill_after_cutoff(self):
        # Only the second of two 15-minute windows is complete.
        visible = seed(1, "1m", [
            candle(NOW - i * MINUTE) for i in range(30, 0, -1) if i != 20
        ])
        snap = snapshot(visible)
        omit = [candle(NOW - 20 * MINUTE)]
        future = seed(2, "1m", omit)
        delayed = seed(1, "1m", omit, NOW + 1)
        alternate = dict(future, venue="binance", seq=1)
        facts = evidence(snap, bars=[visible])
        self.assertEqual(facts, evidence(snap, bars=[visible, future, delayed, alternate]))
        self.assertIn("5m.close", facts["anchors"])
        self.assertEqual(facts["holding"]["15m"]["n"], 1)
        self.assertEqual(facts["holding"]["30m"]["n"], 0)
        self.assertNotIn("1m", compact(facts))
        repaired = evidence(snapshot(visible, future), bars=[visible, future])
        self.assertEqual(repaired["holding"]["30m"]["n"], 1)

    def test_seed_observed_before_close_and_unordered_replay_are_rejected(self):
        first = seed(1, "1h", [candle(NOW - HOUR)])
        second = seed(2, "1h", [candle(NOW - 2 * HOUR)])
        snap = snapshot(first, second)
        with self.assertRaisesRegex(ValueError, "UNFINISHED_SEED"):
            evidence(snap, bars=[dict(first, recv_ms=NOW - 1)])
        with self.assertRaisesRegex(ValueError, "ORDER"):
            evidence(snap, bars=[second, first])

    def test_cutoff_is_receipt_time_not_close_time_and_samples_are_bounded(self):
        periods = [candle(NOW - i * HOUR) for i in range(31, 0, -1)]
        # Alter only the oldest observation, which falls outside the sample.
        periods[0][2] = "99999"
        history = seed(1, "1h", periods, NOW + 10)
        market = Market()
        market.step(history)
        snap = market.snapshot()
        facts = evidence(snap, bars=[history])
        self.assertEqual(facts["anchors"]["1h.low"]["closed_ms"], NOW)
        self.assertEqual(facts["anchors"]["1h.low"]["confirmed_ms"], NOW + 10)
        self.assertEqual(facts["holding"]["1h"]["n"], 30)
        self.assertEqual(facts["holding"]["1h"]["missing"], 0)
        periods[0][2] = "50300"
        self.assertEqual(facts, evidence(snap, bars=[history]))

    def test_no_unversioned_or_cached_history(self):
        snap = snapshot()
        with self.assertRaisesRegex(ValueError, "CACHED_MARKET"):
            evidence(dict(snap, source="cached_observation"))
        for args in (dict(schema="unknown"), dict(as_of_ms=True)):
            with self.assertRaisesRegex(ValueError, "SNAPSHOT"):
                evidence(dict(snap, **args))
        with self.assertRaisesRegex(ValueError, "CURSOR"):
            evidence(snap, bars=[dict(kind="seed", venue="hl", recv_ms=NOW)])
