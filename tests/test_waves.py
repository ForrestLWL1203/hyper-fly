"""Visibility, reconstruction and read-only market recording for wave evidence."""

from copy import deepcopy
from decimal import localcontext
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fly.market.candles import HOUR, MINUTE, RETENTION
from fly.market.core import Market
from fly.market.journal import Archive
from fly.market.model import digest
from fly.market.wave_shadow import record, replay
from fly.market.waves import WaveBook, analyze


def bucket(i, high=111, *, step=HOUR):
    return [i * step, "102", str(high), "100", "101", "0.002013"]


def seed(seq, at, *rows, interval="1h", venue="hl"):
    return dict(seq=seq, recv_ms=at, venue=venue, kind="seed",
                payload=dict(interval=interval, rows=list(rows)))


def clock(seq, at):
    return dict(seq=seq, recv_ms=at, venue="system", kind="clock", payload={})


class WaveBookTests(unittest.TestCase):
    def test_separate_extreme_window_close_and_seen_time(self):
        book = WaveBook()
        rows = [bucket(i, 120 if i == 6 else 111) for i in range(4, 9)]
        book.ingest(seed(1, 8 * HOUR, *rows[:4]))
        self.assertFalse(book.snapshot()["frames"]["1h"]["pivots"])
        book.ingest(seed(3, 9 * HOUR + 45, rows[-1]))
        snap = book.snapshot()
        point, = snap["frames"]["1h"]["pivots"]
        self.assertEqual((point["open_ms"], point["right_close_ms"], point["confirmed_ms"]),
                         (6 * HOUR, 9 * HOUR, 9 * HOUR + 45))
        self.assertEqual(snap["id"], digest({k: v for k, v in snap.items() if k != "id"}))
        self.assertEqual(snap["cursor"], 3)
        snap["bars"]["1h"][0]["high"] = "999"
        point["px"] = "999"
        self.assertEqual(book.snapshot()["id"], snap["id"])

    def test_repair_only_changes_new_snapshot_and_affected_parent(self):
        book = WaveBook()
        at = 12 * HOUR
        book.ingest(seed(1, at, *(bucket(i) for i in range(12) if i != 6)))
        old = book.snapshot()
        self.assertEqual(old["frames"]["1h"]["diagnostics"]["gaps"], 1)
        self.assertEqual([p["open_ms"] for p in old["bars"]["4h"]], [0, 8 * HOUR])
        with localcontext() as ctx:
            ctx.prec = 2
            book.ingest(seed(2, at + 1, bucket(6, 120)))
        seen = book.snapshot()
        a, b, c = seen["bars"]["4h"]
        self.assertEqual([a, c], old["bars"]["4h"])
        self.assertEqual((b["available_ms"], b["volume"], b["high"]), (at + 1, "0.008052", "120"))
        self.assertEqual(b["children"], [x["id"] for x in seen["bars"]["1h"][4:8]])
        point, = seen["frames"]["1h"]["pivots"]
        self.assertEqual(point["confirmed_ms"], at + 1)
        self.assertFalse(book.ingest(seed(3, at + 1, bucket(6, "120.0"))))
        self.assertEqual(book.snapshot()["bars"], seen["bars"])
        book.ingest(seed(4, at + 1, bucket(6, 123)))
        new = book.snapshot()
        self.assertNotEqual(new["frames"]["1h"]["pivots"][0]["id"], point["id"])
        self.assertEqual(new["bars"]["4h"][1]["high"], "123")
        self.assertEqual(b["high"], "120")
        self.assertEqual(new["bars"]["4h"][1]["cursor"], 4)

    def test_parent_confirmed_only_after_four_final_hours(self):
        book = WaveBook()
        book.ingest(seed(1, 19 * HOUR, *(bucket(i, 125 if i == 9 else 111) for i in range(19))))
        self.assertFalse(book.snapshot()["frames"]["4h"]["pivots"])
        book.ingest(seed(2, 20 * HOUR + 4, bucket(19)))
        point, = book.snapshot()["frames"]["4h"]["pivots"]
        self.assertEqual((point["open_ms"], point["right_close_ms"], point["confirmed_ms"]),
                         (8 * HOUR, 20 * HOUR, 20 * HOUR + 4))

    def test_parent_sum_may_exceed_a_single_input_volume(self):
        book = WaveBook()
        rows = [bucket(i)[:-1] + ["9999999999999999999"] for i in range(4)]
        book.ingest(seed(1, 4 * HOUR, *rows))
        self.assertEqual(book.snapshot()["bars"]["4h"][0]["volume"], "39999999999999999996")

    def test_missing_latest_is_not_a_live_structure_and_history_is_bounded(self):
        market, book = Market(), WaveBook()
        market.step(seed(1, 5 * HOUR, *(bucket(i, 130 if i == 2 else 111) for i in range(5))))
        book.project(market)
        self.assertTrue(book.snapshot()["frames"]["1h"]["pivots"])
        market.step(clock(2, 6 * HOUR))
        book.project(market)
        frame = book.snapshot()["frames"]["1h"]
        self.assertTrue(frame["diagnostics"]["missing_latest"])
        self.assertFalse(frame["pivots"])
        market.step(clock(3, 5 * HOUR + RETENTION[HOUR]))
        book.project(market)
        self.assertEqual(book.snapshot()["bars"], {"1h": [], "4h": []})

    def test_cache_only_invalidates_when_a_frame_changes(self):
        book = WaveBook()
        with patch("fly.market.waves.analyze", wraps=analyze) as scan:
            book.ingest(seed(1, 4 * HOUR, *(bucket(i) for i in range(4))))
            book.snapshot()
            book.ingest(seed(2, 4 * HOUR + 2, bucket(2)))
            book.snapshot()
            book.ingest(seed(3, 5 * HOUR, bucket(4)))
            book.snapshot()
            self.assertEqual([c.kwargs["tf"] for c in scan.call_args_list], ["1h", "4h", "1h"])

    def test_checkpoint_all_prefixes_and_revisions(self):
        rows = [seed(i + 1, (i + 1) * HOUR, bucket(i, 110 + (i % 5))) for i in range(16)]
        rows.append(seed(19, 16 * HOUR + 1, bucket(9, 130)))
        book = WaveBook()
        expected = [book.snapshot()]
        for row in rows:
            book.ingest(row)
            expected.append(book.snapshot())
        trial = WaveBook()
        for i, row in enumerate(rows):
            restored = WaveBook.restore(json.loads(json.dumps(trial.checkpoint())))
            self.assertEqual(restored.snapshot(), expected[i])
            restored.ingest(row)
            self.assertEqual(restored.snapshot(), expected[i + 1])
            trial.ingest(row)

    def test_repair_outside_window_cannot_backdate_a_newly_selected_candidate(self):
        def low(i, px):
            return [i * HOUR, str(px), "49300", str(px), "49300", "1"]

        rows = [[i * HOUR, "49400", "49500", "49400", "49500", "1"] for i in range(16)]
        rows[2], rows[5], rows[11] = low(2, 48000), low(5, 49000), low(11, 49200)
        rows[8][2] = "50000"
        book = WaveBook()
        book.ingest(seed(1, 14 * HOUR, *rows[:14]))
        self.assertEqual(book.snapshot()["summary"]["1h"]["anchors"][0]["px"], "48000")
        book.ingest(seed(2, 15 * HOUR, low(2, 49100), rows[14]))
        # No snapshot read between the repair and checkpoint.
        restored = WaveBook.restore(book.checkpoint())
        for source in (book, restored):
            source.ingest(seed(3, 16 * HOUR, rows[15]))
            frame = source.snapshot()["frames"]["1h"]
            self.assertEqual(frame["pivots"][0]["px"], "49000")
            candidate, = frame["candidates"]
            self.assertEqual(candidate["window_ready_ms"], 14 * HOUR)
            self.assertEqual(candidate["confirmed_ms"], 15 * HOUR)
            self.assertEqual(candidate["confirmed_cursor"], 2)
        self.assertEqual(book.snapshot(), restored.snapshot())

    def test_rollup_volume_longer_than_one_wire_field_roundtrips(self):
        rows = [bucket(i, step=MINUTE)[:-1] + ["1"] for i in range(60)]
        rows[-1][-1] = "0." + "0" * 37 + "1"
        market, book = Market(), WaveBook()
        market.step(seed(1, HOUR, *rows, interval="1m"))
        book.project(market)
        volume = book.snapshot()["bars"]["1h"][0]["volume"]
        self.assertEqual(volume, "59." + "0" * 37 + "1")
        self.assertEqual(WaveBook.restore(book.checkpoint()).snapshot(), book.snapshot())

    def test_bad_cutoffs_sources_order_and_invalid_checkpoint(self):
        book = WaveBook()
        book.ingest(seed(2, 3 * HOUR, bucket(0)))
        initial = book.checkpoint()
        for row in [seed(2, 4 * HOUR, bucket(2)), seed(3, 2 * HOUR, bucket(1)),
                    seed(3, 3 * HOUR, bucket(3)), seed(3, 3 * HOUR, bucket(1), venue="binance"),
                    seed(3, 3 * HOUR, bucket(0), interval="1m"), seed(3, 3 * HOUR, bucket(1, 2)),
                    clock(4, 4 * HOUR)]:
            with self.assertRaises(ValueError):
                book.ingest(row)
            self.assertEqual(initial, book.checkpoint())
        for key, value in [("version", "old"), ("as_of_ms", HOUR), ("cursor", 1), ("id", "bad")]:
            cp = deepcopy(initial)
            cp[key] = value
            if key != "id":
                cp["id"] = digest({k: v for k, v in cp.items() if k != "id"})
            with self.assertRaises(ValueError):
                WaveBook.restore(cp)


class ShadowTests(unittest.TestCase):
    def test_later_cutoff_ages_evidence_even_when_no_market_event_arrives(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tape.sqlite"
            with Archive(path, create=True) as tape:
                prices = [106, 104, 100, 109, 114, 120, 116, 113, 110, 111, 112]
                rows = [[i * HOUR, *([str(p)] * 4), "1"] for i, p in enumerate(prices)]
                tape.add(seed(1, 11 * HOUR, *rows))
            with Archive(path) as tape:
                first, aged = replay(tape, as_of=13 * HOUR)
                self.assertEqual(first["summary"]["1h"]["status"], "READY")
                self.assertEqual(aged["summary"]["1h"]["status"], "UNKNOWN")
                self.assertEqual(aged["cursor"], first["cursor"])
                self.assertEqual(aged["as_of_ms"], 13 * HOUR)
                self.assertEqual(list(replay(tape)), [first])
                market, book = tape.rebuild(), WaveBook()
                book.project(market)
                self.assertEqual(book.snapshot_at(market, 13 * HOUR), aged)
                self.assertEqual(book.snapshot(), first)
                with self.assertRaises(ValueError):
                    book.snapshot_at(market, 10 * HOUR)

    def test_read_only_archive_repair_duplicate_missing_hour_and_truncation(self):
        minutes = [bucket(i, step=MINUTE) for i in range(60)]
        rows = [seed(1, HOUR, *minutes[1:], interval="1m"),
                seed(2, HOUR + 1, minutes[0], interval="1m"),
                seed(3, HOUR + 1, bucket(0, 121)),
                seed(4, HOUR + 2, bucket(0, 131)),
                seed(5, HOUR + 3, bucket(0, 141), venue="binance"),
                clock(6, 2 * HOUR), clock(7, 2 * HOUR + 1)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tape.sqlite"
            with Archive(path, create=True) as tape:
                for row in rows:
                    tape.add(row)
            with Archive(path) as tape:
                before = tape.rebuild(audit=True).snapshot()
                snapshots = list(replay(tape))
                self.assertEqual(before, tape.rebuild(audit=True).snapshot())
                self.assertEqual([s["cursor"] for s in snapshots], [1, 2, 3, 6, 7])
                for s in snapshots:
                    self.assertEqual(list(replay(tape, through=s["cursor"]))[-1], s)
                self.assertEqual(list(replay(tape, as_of=HOUR + 1)), snapshots[:3])
                self.assertEqual(list(replay(tape, through=0)), [])
                self.assertFalse(snapshots[0]["bars"]["1h"])
                self.assertEqual(snapshots[1]["bars"]["1h"][0]["available_ms"], HOUR + 1)
                self.assertEqual(snapshots[1]["bars"]["1h"][0]["high"], "111")
                self.assertEqual(snapshots[-1]["bars"]["1h"][0]["high"], "121")
                self.assertTrue(record(snapshots[-1])["coverage"]["1h"]["missing_latest"])
                self.assertNotIn("bars", record(snapshots[-1]))

    def test_late_last_minute_trade_and_rejected_retransmit(self):
        minutes = [bucket(i, step=MINUTE) for i in range(59)]
        trade = dict(seq=2, recv_ms=HOUR + 1, exchange_ms=HOUR - MINUTE, venue="hl", kind="trade",
                     payload=dict(px="114", side="BUY", qty="1", tid="late"))
        # The first live trade starts the minute exactly. Another arrives after close.
        first = dict(trade, seq=1, recv_ms=HOUR - MINUTE)
        late = dict(trade, seq=3, exchange_ms=HOUR - 1, payload=dict(trade["payload"], tid="t", px="115"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tape.sqlite"
            with Archive(path, create=True) as tape:
                tape.add(first)
                tape.add(seed(2, HOUR, *minutes, interval="1m"))
                self.assertIsNone(tape.add(late)[0])
                self.assertEqual(tape.add(dict(late, seq=4))[0], "duplicate")
            with Archive(path) as tape:
                output = list(replay(tape))
            self.assertEqual([s["cursor"] for s in output], [2, 3, 4])
            self.assertEqual([s["bars"]["1h"][0]["high"] for s in output], ["114", "115", "115"])
            self.assertEqual(output[-2]["bars"], output[-1]["bars"])
