"""Offline fixtures for receipt-aware pivots and independent timeframe summaries."""

from copy import deepcopy
from unittest import TestCase

from fly.market.candles import HOUR
from fly.market.wave_structure import analyze, compact, confirmed_triples


def bucket(i, low=49400, high=49500, *, hours=1):
    start = i * hours * HOUR
    return dict(id=f"{hours}h-{i}", open_ms=start, available_ms=start + hours * HOUR,
                open=str(low), high=str(high), low=str(low), close=str(high))


def series(*extremes, start=0, hours=1, spacing=3):
    bars = [bucket(start + i, hours=hours) for i in range(5 + spacing * (len(extremes) - 1))]
    for j, price in enumerate(extremes):
        i = 2 + j * spacing
        if price < 49400:
            bars[i] = bucket(start + i, price, 49300, hours=hours)
        else:
            bars[i] = bucket(start + i, 49500, price, hours=hours)
    return bars


def hourly(bars):
    return analyze(bars, tf="1h")


class WaveStructureTests(TestCase):
    def test_center_close_and_visibility_are_distinct(self):
        bars = series(48000, start=4)
        self.assertEqual(hourly(bars[:-1])["pivots"], [])
        point, = hourly(bars)["pivots"]
        self.assertEqual(point["kind"], "LOW")
        self.assertEqual(point["open_ms"], 6 * HOUR)
        self.assertEqual(point["right_close_ms"], 9 * HOUR)
        self.assertEqual(point["confirmed_ms"], 9 * HOUR)
        bars[0]["available_ms"] = 10 * HOUR + 33
        delayed, = hourly(bars)["pivots"]
        self.assertEqual(delayed["confirmed_ms"], 10 * HOUR + 33)
        self.assertEqual(delayed["right_close_ms"], 9 * HOUR)
        self.assertNotEqual(point["id"], delayed["id"])

    def test_ties_are_not_local_extremes_even_when_decimal_scale_differs(self):
        for field in ("high", "low"):
            with self.subTest(field=field):
                bars = series(50000 if field == "high" else 48000)
                bars[4][field] = bars[2][field] + ".00"
                self.assertEqual(hourly(bars)["pivots"], [])
                # Narrowing the local window leaves the equal endpoint outside.
                point, = analyze(bars, tf="1h", width=1)["pivots"]
                self.assertEqual(point["kind"], field.upper())

    def test_same_side_replacement_is_local_to_the_new_snapshot(self):
        for first, weaker, stronger in ((50000, 49800, 50100), (49000, 49100, 48000)):
            bars = series(first, first, weaker, stronger)
            earlier = hourly(bars[:-1])
            frozen = deepcopy(earlier)
            self.assertEqual(earlier["pivots"][0]["bar_id"], "1h-2")
            self.assertEqual(earlier["diagnostics"]["ignored"], 2)
            later = hourly(bars)
            self.assertEqual(later["pivots"][0]["px"], str(stronger))
            self.assertEqual(later["diagnostics"]["replaced"], 1)
            self.assertEqual(earlier, frozen)
            self.assertEqual(hourly(bars[:-1]), frozen)

    def test_gap_and_dual_extremes_break_the_chain(self):
        bars = series(48000, 50000, 49000, 51000, 48500)
        self.assertTrue(hourly(bars[:11])["candidates"])
        bars[11]["low"] = "47000"
        broken = hourly(bars)
        self.assertEqual(broken["diagnostics"]["dual_extremes"], 1)
        self.assertEqual([point["px"] for point in broken["pivots"]], ["48500"])
        self.assertEqual(broken["candidates"], [])
        gap = hourly(bars[:11] + bars[12:])
        self.assertEqual(gap["diagnostics"]["gaps"], 1)
        self.assertEqual(gap["diagnostics"]["continuous_count"], 5)
        self.assertEqual(gap["status"], "UNKNOWN")
        self.assertEqual(gap["pivots"], broken["pivots"])

    def test_inverted_leg_cannot_be_skipped(self):
        bars = [bucket(i, lo, hi) for i, (lo, hi) in enumerate(
            [(125, 135), (126, 140), (128, 133), (180, 199), (170, 201), (184, 202)])]
        frame = analyze(bars, tf="1h", width=1)
        self.assertEqual(frame["diagnostics"]["invalid_legs"], 1)
        self.assertEqual([p["px"] for p in frame["pivots"]], ["170"])
        self.assertEqual(frame["candidates"], [])

    def test_groups_are_contiguous_suffixes_of_latest_pivots(self):
        frame = hourly(series(48000, 50000, 49000, 51000, 48500, 50200, 48100))
        ids = [point["id"] for point in frame["pivots"]]
        self.assertEqual(len(ids), 7)
        self.assertEqual([c["anchors"] for c in frame["candidates"]],
                         [ids[-n:] for n in (6, 5, 4, 3)])
        self.assertEqual(len({c["id"] for c in frame["candidates"]}), 4)

    def test_archive_events_match_live_prefixes_on_replacement_breaks_and_gaps(self):
        bars = series(48000, 50000, 49000, 48500, 48500, 51000, 49000, 51000, 48000)
        bars[17]["low"] = "47000"   # outside bar starts a fresh chain
        bars += series(52000, 48000, 51000, start=len(bars) + 1)
        actual = list(confirmed_triples(bars, tf="1h"))
        self.assertEqual([i for i, _ in actual], [10, 13, 28, 39])
        for i, points in actual:
            prefix = bars[:i + 1]
            self.assertEqual(points, hourly(prefix)["pivots"][-3:])
            self.assertEqual([row for row in actual if row[0] <= i],
                             list(confirmed_triples(prefix, tf="1h")))
        self.assertEqual(actual[0][1][-1]["px"], "49000")
        self.assertEqual(actual[1][1][-1]["px"], "48500")

    def test_archive_cannot_backdate_late_candles_or_read_future_buckets(self):
        bars = series(48000, 50000, 49000)
        rows = confirmed_triples(bars + [bucket(11) | {"available_ms": 13 * HOUR}], tf="1h")
        self.assertEqual(next(rows), (10, hourly(bars)["pivots"]))
        with self.assertRaisesRegex(ValueError, "LATE_WAVE_ARCHIVE_BUCKET"):
            next(rows)

    def test_between_window_data_changes_group_confirmation_without_changing_pivot(self):
        bars = series(48000, 50000, 49000, spacing=7)
        old = hourly(bars)
        bars[5].update(id="backfill", available_ms=31 * HOUR)
        new = hourly(bars)
        self.assertEqual(old["pivots"], new["pivots"])
        self.assertEqual(new["candidates"][0]["confirmed_ms"], 31 * HOUR)
        self.assertNotEqual(old["candidates"][0]["id"], new["candidates"][0]["id"])
        # New closes update local evidence but do not redate the existing group.
        current = hourly(bars + [bucket(19, 48999)])
        self.assertEqual(current["candidates"][0]["id"], new["candidates"][0]["id"])
        self.assertFalse(new["candidates"][0]["local_invalidated"])
        self.assertTrue(current["candidates"][0]["local_invalidated"])

    def test_summary_uses_one_compatible_group_and_reports_conflicts(self):
        parent = analyze([], tf="4h")

        def summarize(*prices):
            return compact({"1h": hourly(series(*prices)), "4h": parent})["1h"]

        common = summarize(48000, 50000, 49000)
        self.assertEqual(common["retracement"], "0.5")
        self.assertEqual([item["code"] for item in common["interpretations"]],
                         ["IMPULSE", "ZIGZAG_AB"])
        self.assertNotIn("projections", common)
        self.assertNotIn("retracement_in_band", common)
        longer = summarize(48000, 50000, 49000, 50500)
        self.assertEqual(len(longer["anchors"]), 4)
        self.assertEqual([item["code"] for item in longer["interpretations"]], ["IMPULSE"])
        tied = summarize(48000, 50000, 48000)
        self.assertEqual([item["code"] for item in tied["interpretations"]], ["ZIGZAG_AB"])
        self.assertEqual(tied["conflicts"][0]["code"], "IMPULSE")
        excluded = summarize(48000, 50000, 47000)
        self.assertEqual(excluded["status"], "EXCLUDED")
        self.assertEqual(excluded["interpretations"], [])
        self.assertEqual(len(excluded["conflicts"]), 2)

    def test_context_uses_exclusive_times_not_price_or_direction(self):
        parent = analyze(series(52000, 47000, 51000, hours=4), tf="4h")
        for start, relation in ((6, "CONTAINED"), (30, "OVERLAP"), (34, "DISJOINT")):
            child = hourly(series(48000, 50000, 49000, start=start))
            output = compact({"1h": child, "4h": parent})
            self.assertEqual(output["context"]["relation"], relation)
            self.assertEqual(output["1h"]["id"], child["candidates"][0]["id"])
            self.assertEqual(output["4h"]["id"], parent["candidates"][0]["id"])
            output["4h"]["interpretations"][0]["pending"].clear()
            self.assertTrue(parent["candidates"][0]["interpretations"][0]["pending"])
        no_parent = compact({"1h": child, "4h": analyze([], tf="4h")})
        self.assertEqual(no_parent["context"]["relation"], "UNKNOWN")
        self.assertEqual(no_parent["4h"]["status"], "UNKNOWN")

    def test_reject_unordered_ambiguous_or_unclosed_buckets(self):
        for invalid in ([bucket(1), bucket(0)], [bucket(0)] * 2,
                        [bucket(0), bucket(1) | {"id": "1h-0"}],
                        [bucket(0) | {"open_ms": 1}], [bucket(0) | {"available_ms": HOUR - 1}],
                        [bucket(0) | {"low": "49501"}]):
            with self.subTest(bars=invalid), self.assertRaises(ValueError):
                hourly(invalid)
        for params in (dict(tf="15m"), dict(tf="1h", width=True), dict(tf="4h", width=0),
                       dict(tf="4h", width=2**63 - 1)):
            with self.assertRaises(ValueError):
                analyze([], **params)
