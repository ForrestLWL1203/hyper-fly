"""Read-only watches and publication ordering at the market/news boundaries."""

from decimal import Decimal
import unittest

from fly.market.binance_signal import BinanceSignal
from fly.market.core import Market
from fly.market.reviews import Watch
from fly.news.model import prepare
from fly.news.replay import verify
from fly.news.snapshot import explain, snapshot
from fly.news.sources.bls import parse_ics
from tests.market.test_binance_signal import quote
from tests.market.test_core import T as START, trade
from tests.news.test_econ import ics
from tests.news.test_news import CPI, Setup, T, entry


class ObservationTests(unittest.TestCase):
    def test_untouched_trade_cutoff_when_watch_fires_on_a_later_clock(self):
        market = Market()
        for sec in range(901):
            t = sec * 1000
            if 890 <= sec < 900:
                market.step(quote(t))
            market.step(
                trade(t, "BUY", "0.5", venue="binance")
                if sec < 900
                else trade(t, "SELL", "264", venue="binance")
            )
        venue = market.venues["binance"]
        # At 900s the last minute has 29.5 BTC buys and 264 BTC sells.
        # At 901s it has only 29 BTC buys. Dropping the earlier bucket from
        # the first cutoff crosses the 80% imbalance threshold spuriously.
        now = START + 901000
        watch = Watch()
        watch.replace(
            dict(
                conditions=[
                    dict(id="f", venue="binance", metric="volume_1m", operator=">=", value="100000000")
                ]
            ),
            market.seq,
        )
        self.assertEqual(watch.evaluate(market, as_of=now), [])
        self.assertEqual(venue.metric("cvd_1m", now), Decimal("-235"))
        self.assertEqual(venue.flow.total[60].buy, Decimal("29.5"))
        self.assertEqual(venue.metric("cvd_1m", market.now), Decimal("-234.5"))
        row = quote(901100, 49500)
        market.step(row)
        signal = BinanceSignal()
        self.assertIsNone(signal.observe(market, row))
        # A real new trade must advance the window and may then trigger the alert.
        row = trade(901200, "SELL", "1", venue="binance")
        market.step(row)
        self.assertEqual(signal.observe(market, row)["reason"], "binance_shock")


class CalendarOrderingTests(Setup):
    def test_bls_revisions_are_compared_across_http_responses_for_the_same_uid(self):
        def receive(sequence, day, uid="cpi-may"):
            (row,) = parse_ics(
                ics(
                    f"UID:{uid}\r\nSUMMARY:Consumer Price Index for May 2026\r\n"
                    f"DTSTART:{day}T123000Z\r\nSEQUENCE:{sequence}"
                )
            )
            cursor = self.db.last()[0]
            self.db.record(entry(str(cursor), T - 1000 + cursor, "bls", "schedule", **row))
            return explain(self.db, str(cursor))["outcome"]

        self.assertEqual(receive(5, "20260611"), "NEW")
        self.assertEqual(receive(8, "20260611"), "DUPLICATE")
        self.assertEqual(receive(7, "20260610"), "STALE")
        self.assertEqual(receive(3, "20260610"), "STALE")
        self.assertEqual(self.db.latest(CPI)["schedule"]["local_time"], "2026-06-11T08:30")
        self.assertEqual(receive(1, "20260612", "different-uid"), "UPDATE")
        self.assertTrue(verify(self.db)["verified"])

    def test_duplicate_confirmation_blocks_late_correction_but_not_missing_value(self):
        self.actual()
        self.actual("confirmation", T + 10, published_ms=T + 10)
        self.assertEqual(explain(self.db, "confirmation")["outcome"], "DUPLICATE")
        self.actual("fill-in", T + 20, published_ms=T + 1, values={"yoy": "2.1"})
        before = snapshot(self.db)
        self.actual("late", T + 21, published_ms=T + 5, values={"mom": "0.7"})
        self.assertEqual(explain(self.db, "late")["outcome"], "STALE")
        self.assertEqual(self.db.latest(CPI)["result"]["values"]["mom"], "0.0")
        self.assertEqual(self.db.latest(CPI)["result"]["values"]["yoy"], "2.1")
        self.assertEqual(snapshot(self.db, through=3), before)
        self.assertEqual(snapshot(self.db, after_cursor=3)["review_requests"], [])
        self.actual("new", T + 30, published_ms=T + 30, values={"mom": "0.5"})
        self.assertEqual(self.db.latest(CPI)["result"]["values"]["mom"], "0.5")
        self.assertTrue(verify(self.db)["verified"])

    def test_newer_schedule_reconfirmation_prevents_stale_cancellation(self):
        self.schedule("base", T - 100, published_ms=T - 120)
        self.schedule("confirmation", T - 80, published_ms=T - 90)
        self.schedule("late", T - 50, published_ms=T - 95, status="CANCELED")
        self.tick("pulse", T - 10)
        self.assertEqual(explain(self.db, "late")["outcome"], "STALE")
        self.assertEqual(snapshot(self.db)["review_requests"][0]["reason"], "APPROACHING")
        self.schedule("fresh", T - 5, published_ms=T - 10, status="CANCELED")
        self.assertEqual(self.db.latest(CPI)["schedule"]["status"], "CANCELED")
        self.assertEqual(snapshot(self.db)["review_requests"], [])

    def test_old_receipt_ids_and_audits_keep_the_persisted_ordering_policy(self):
        def old(identifier, at, published, mom):
            raw = entry(
                identifier,
                T + at,
                "bls",
                "release",
                topic="CPI",
                period="2026-05",
                values={"mom": mom},
                published_ms=T + published,
            )
            receipt = prepare(raw)
            receipt.pop("calendar_order")
            self.db._save(receipt)
            return raw

        old("initial", 0, 0, "0.0")
        old("repeat", 10, 10, "0.0")
        late = old("legacy", 20, 5, "0.1")
        self.assertEqual(self.db.record(late), 3)
        self.assertEqual(self.db.latest(CPI)["result"]["values"]["mom"], "0.1")
        self.assertTrue(verify(self.db)["verified"])
