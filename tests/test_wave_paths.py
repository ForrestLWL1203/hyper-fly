"""Offline only. Replay the three-anchor example and its exact short mirror."""

from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
import unittest

from fly.market.candles import HOUR
from fly.market.wave_paths import common_segment, lock, observe
from fly.market.waves import WaveBook


NOW = 11 * HOUR
EXTREMES = [
    (48300, 48600), (48200, 48400), (48000, 48200),
    (48200, 49000), (49000, 49400), (49800, 50000),
    (49400, 49600), (49200, 49350), (49000, 49300),
    (49050, 49250), (49100, 49200),
]


def _seed(seq=1, extremes=EXTREMES, short=False):
    rows = []
    for i, (lo, hi) in enumerate(extremes):
        if short:
            lo, hi = 100000 - hi, 100000 - lo
        rows.append([i * HOUR, str(lo), str(hi), str(lo), str(hi), "1"])
    return dict(venue="hl", seq=seq, recv_ms=max(NOW, len(rows) * HOUR) + seq - 1,
                kind="seed", payload=dict(interval="1h", rows=rows))


def _probe(snapshot, **changes):
    candidate = snapshot["frames"]["1h"]["candidates"][0]
    args = dict(snapshot_id=snapshot["id"], tf="1h", candidate_id=candidate["id"],
                direction=candidate["direction"], interpretation="IMPULSE",
                action="OBSERVE", expires_ms=snapshot["as_of_ms"] + 12000)
    if changes.get("action") != "WAIT":
        if candidate["direction"] == "LONG":
            args.update(last_px="49200", limit_px="49350", target_px="49900")
        else:
            args.update(last_px="50800", limit_px="50650", target_px="50100")
    return lock(snapshot, **(args | changes))


def _trade(seq, px, *, short=False):
    return dict(venue="hl", seq=seq, recv_ms=NOW + seq, exchange_ms=NOW + seq, kind="trade",
                payload=dict(tid=str(seq), px=str(px), qty="1", side="BUY" if short else "SELL"))


def _book(px, *, short=False):
    bid, ask = (px, 50750) if short else (49250, px)
    return dict(venue="hl", seq=2, recv_ms=NOW + 2, exchange_ms=NOW + 2, kind="book",
                payload=dict(book_id="q", bids=[[str(bid), "1"]], asks=[[str(ask), "1"]]))


class WavePathTests(unittest.TestCase):
    def setUp(self):
        self.book = WaveBook(width=2)
        self.book.ingest(_seed())
        self.snapshot = self.book.snapshot()
        self.long = _probe(self.snapshot)
        mirror = WaveBook(width=2)
        mirror.ingest(_seed(short=True))
        self.short = _probe(mirror.snapshot())

    def test_locked_original_survives_repair_but_stale_reference_cannot_be_rebound(self):
        self.book.ingest(_seed(2, EXTREMES[:8] + [(48900, 49300)]))
        revised = self.book.snapshot()
        with self.assertRaisesRegex(ValueError, "STALE_WAVE_REFERENCE"):
            _probe(revised, snapshot_id=self.long.snapshot_id)
        with self.assertRaisesRegex(ValueError, "UNKNOWN_WAVE_CANDIDATE"):
            _probe(revised, candidate_id=self.long.candidate_id)
        self.snapshot["frames"]["1h"]["pivots"][-1]["px"] = "48000"
        with self.assertRaisesRegex(ValueError, "WAVE_SNAPSHOT_CHANGED"):
            _probe(self.snapshot)
        with self.assertRaises(FrozenInstanceError):
            self.long.invalid_px = "48900"
        rows = [_trade(3, 48999), _trade(4, 49301)]
        self.assertEqual(observe(self.long, rows, as_of_ms=NOW + 4)["status"], "INVALIDATED_FIRST")
        self.assertEqual(observe(_probe(revised), rows, as_of_ms=NOW + 4)["status"], "TRIGGER_FIRST")

    def test_rejects_unavailable_or_inconsistent_observations(self):
        for change in (dict(direction="SHORT"), dict(tf="4h"), dict(expires_ms=NOW),
                       dict(action="OPEN"), dict(interpretation="made_up"), dict(last_px="49301"),
                       dict(last_px="48999"), dict(limit_px="49300"), dict(target_px="49350")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                _probe(self.snapshot, **change)
        for last in [(48950, 49200), (49150, 50000)]:
            self.book.ingest(_seed(self.book.cursor + 1, EXTREMES + [last]))
            with self.assertRaisesRegex(ValueError, "ALREADY_PASSED"):
                _probe(self.book.snapshot())

    def test_wait_never_checks_prices_even_if_both_interpretations_agree(self):
        for label in ("IMPULSE", "ZIGZAG_AB"):
            probe = _probe(self.snapshot, action="WAIT", interpretation=label)
            answer = observe(probe, [_book(49302), _trade(3, 49301)], as_of_ms=NOW + 4)
            self.assertEqual((answer["status"], answer["cursor"]), ("WAIT", 1))
            self.assertIsNone(common_segment(probe, self.long, as_of_ms=NOW))

    def test_common_segment_checks_direction_interval_exit_invalidation_and_time(self):
        other = _probe(self.snapshot, interpretation="ZIGZAG_AB", limit_px="49320", expires_ms=NOW + 8)
        self.assertEqual(common_segment(self.long, other, as_of_ms=NOW), dict(
            direction="LONG", trigger_px="49300", limit_px="49320", invalid_px="49000",
            target_px="49900", expires_ms=NOW + 8))
        self.assertIsNone(common_segment(self.long, other, as_of_ms=NOW + 8))
        for change in (dict(direction="SHORT"), dict(invalid_px=48999), dict(target_px=49901),
                       dict(trigger_px=49350, limit_px=49400)):
            self.assertIsNone(common_segment(self.long, replace(other, **change), as_of_ms=NOW))

    def test_strict_both_sides_terminal_first_hit_and_jump(self):
        for probe, invalid, trigger, last, step in (
            (self.long, 49000, 49300, 49350, 1), (self.short, 51000, 50700, 50650, -1),
        ):
            prefix = [_trade(2, invalid), _trade(5, trigger)]
            self.assertEqual(observe(probe, prefix, as_of_ms=NOW + 5)["status"], "PENDING")
            for px, expected in ((invalid - step, "INVALIDATED_FIRST"), (last, "TRIGGER_FIRST"),
                                 (last + step, "JUMP")):
                rows = prefix + [_trade(6, px), _trade(7, trigger + step), _trade(8, invalid - step)]
                answer = observe(probe, rows, as_of_ms=NOW + 8)
                self.assertEqual((answer["status"], answer["cursor"]), (expected, 6))

    def test_visible_quote_is_separate_from_trade_no_future_book_repair(self):
        for probe, short, px, limit, step in (
            (self.long, False, 49301, 49350, 1), (self.short, True, 50699, 50650, -1),
        ):
            event = _trade(3, px, short=short)
            for quote, expected in ((limit + step, "OUT_OF_RANGE"), (limit, "WITHIN_LIMIT")):
                rows = [_book(quote, short=short), event]
                before = deepcopy(rows)
                answer = observe(probe, rows, as_of_ms=NOW + 5)
                self.assertEqual((answer["quote"], answer["quote_px"]), (expected, str(quote)))
                self.assertEqual(rows, before)
            later = dict(_book(limit, short=short), seq=5, recv_ms=NOW + 5)
            self.assertEqual(observe(probe, [event, later], as_of_ms=NOW + 5)["quote"], "UNAVAILABLE")
        # A crossing trade consumes that side of the visible book.
        rows = [_book(49301), _trade(3, 49301, short=True)]
        self.assertEqual(observe(self.long, rows, as_of_ms=NOW + 3)["quote"], "UNAVAILABLE")
        rows = [_book(49302), _trade(6000, 49301)]
        self.assertEqual(observe(self.long, rows, as_of_ms=NOW + 6000)["quote"], "UNAVAILABLE")

    def test_late_gap_and_expiry_do_not_reactivate(self):
        gap = dict(venue="hl", seq=2, recv_ms=NOW + 2, kind="gap",
                   payload=dict(stream="trade", active=True, reason="disconnect"))
        for event, status in ((gap, "DATA_GAP"), (dict(_trade(2, 49301), exchange_ms=NOW - 1), "LATE"),
                              (dict(_trade(2, 49301), recv_ms=NOW + 6000), "LATE")):
            rows = [event, _trade(6001, 49302)]
            self.assertEqual(observe(self.long, rows, as_of_ms=NOW + 7000)["status"], status)
        rows = [dict(gap, venue="binance"), dict(_trade(3, 48999), venue="binance"),
                _trade(12000, 49301)]
        self.assertEqual(observe(self.long, rows, as_of_ms=NOW + 11999)["status"], "PENDING")
        self.assertEqual(observe(self.long, rows, as_of_ms=NOW + 12000)["status"], "EXPIRED")

    def test_missing_exchange_time_and_same_millisecond_retransmissions(self):
        for event, reason in ((_book(49302), "MISSING_BOOK_TIME"), (_trade(2, 49301), "INVALID_TRADE")):
            del event["exchange_ms"]
            with self.assertRaisesRegex(ValueError, reason):
                observe(self.long, [event], as_of_ms=NOW + 3)
            for recv in (NOW, NOW + 2):
                repeated = dict(event, exchange_ms=NOW, recv_ms=recv)
                answer = observe(self.long, [repeated, _trade(3, 49302)], as_of_ms=NOW + 3)
                self.assertEqual((answer["status"], answer["reason"]), ("LATE", "at_or_before_cutoff"))

    def test_cutoff_and_sequence_at_same_receipt(self):
        rows = [dict(_trade(3, 48999), recv_ms=NOW + 4), _trade(4, 49301)]
        self.assertEqual(observe(self.long, rows, as_of_ms=NOW + 3)["status"], "PENDING")
        self.assertEqual(observe(self.long, rows, as_of_ms=NOW + 4)["status"], "INVALIDATED_FIRST")
        for invalid in ([_trade(1, 49301)], [_trade(2, 49200), _trade(2, 49301)],
                        [_trade(3, 49200), dict(_trade(4, 49301), recv_ms=NOW + 2)]):
            with self.assertRaisesRegex(ValueError, "UNORDERED_WAVE_SUFFIX"):
                observe(self.long, invalid, as_of_ms=NOW + 5)

    def test_closed_bars_cannot_invent_sequence_or_quote(self):
        for probe, low, high in ((self.long, 48999, 49301), (self.short, 50699, 51001)):
            row = dict(seq=2, recv_ms=NOW + 4, venue="hl", kind="bar",
                       payload=dict(open_ms=NOW, close_ms=NOW + 4, low=str(low), high=str(high)))
            self.assertEqual(observe(probe, [row], as_of_ms=NOW + 4)["status"], "ORDER_UNKNOWN")
            row["payload"]["low" if probe is self.long else "high"] = str(probe.invalid_px)
            self.assertEqual(observe(probe, [row], as_of_ms=NOW + 4)["status"], "BAR_CROSSED")
            row["payload"]["open_ms"] += 1
            self.assertEqual(observe(probe, [row], as_of_ms=NOW + 4)["status"], "DATA_GAP")
