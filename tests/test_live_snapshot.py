"""The private live writer must still match an independent full replay byte for byte."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.model import Event
from fly.review.cuts import install
from fly.store import Store, _digest, _pack
from tests.test_entry_completion import Paper
from tests.test_live_store import stage


class LiveSnapshotTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "paper.sqlite"
        paper = Paper()
        paper.fill(2000, "0.004")
        paper.quote(2010)
        paper.quote(2020)
        with Store(self.path, compact=True) as db:
            db.apply_group(paper.groups[0], stage=stage)
            install(db.db)
        self.db = self.enterContext(Store(self.path, compact=True))
        for group in paper.groups[1:]:
            self.db.apply_group(group, stage=stage)
            self.exact()
        self.assertIsNotNone(self.db._packed_series)

    def event(self, kind, **payload):
        s = self.db.state
        return Event(f"later-{s.seq+1}", s.seq+1, s.now+1, kind, payload)

    def exact(self):
        current = _pack(self.db.state)
        (wanted,) = self.db.db.execute("SELECT state_hash FROM batches ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(_digest(current), wanted)
        with Store(self.path, readonly=True) as reader:
            self.assertEqual(_pack(reader.state), current)

    def apply(self, kind, **payload):
        self.db.apply_group([self.event(kind, **payload)], stage=stage)
        self.exact()

    def test_market_cache_uses_identical_hash_and_invalidates_on_execution(self):
        cache = self.db._packed_series
        self.apply("Book", book_id="other", asks=[["100002", "1.0"]], bids=[["99999", "1"]])
        self.apply("Mark", mark="100000.001")
        self.apply("Trade", coin="BTC", tid="tiny", aggressor="BUY", block_time=2023,
                   qty="0.00001", px="100001")
        self.assertIs(cache, self.db._packed_series)
        self.apply("Trade", coin="BTC", tid="more", aggressor="SELL", block_time=2024,
                   qty="0.001", px="100000")
        self.assertIsNone(self.db._packed_series)
        self.apply("Clock")
        self.assertIsNot(cache, self.db._packed_series)
        self.assertEqual(len(self.db.state.fills), 2)
        self.assertTrue(self.db.verify())

    def test_abort_and_mutation_of_stage_or_preview_cannot_leak(self):
        db = self.db
        cache = db._packed_series
        prior = _pack(db.state)
        before = db.last_batch

        def mutate(s, records):
            s.orders["open"].reason = "incorrect"
            s.fills[0]["px"] = 0
            s.identities.clear()
            s.plan.adverse_intents.add("bad")
            s.plan.risk_lots.clear()
            s.book.bids.clear()
            s.queues.clear()
            records.clear()

        def broken(s, records):
            mutate(s, records)
            raise RuntimeError("abort stage")

        event = self.event("FundingSettled", settlement_ms=2001, oracle_px="100001", rate="0.0001")
        mutate(*db.preview([event]))
        with self.assertRaisesRegex(RuntimeError, "abort stage"):
            db.apply_group([event], stage=broken)
        self.assertEqual(db.last_batch, before)
        self.assertEqual(_pack(db.state), prior)
        self.assertIs(db._packed_series, cache)
        self.exact()
        observed = []
        tick = self.event("Clock")
        expected = _pack(db.preview([tick])[0])

        def observe(s, records):
            observed.append(s)
            return stage(s, records)

        db.apply_group([tick], stage=observe)
        mutate(observed[0], [])
        self.assertEqual(_pack(db.state), expected)
        self.assertIs(db._packed_series, cache)
        self.exact()
        self.assertTrue(db.verify())

    def test_late_settlement_and_decimal_scale_are_never_cached_as_unchanged(self):
        self.apply("Expense", source="api", item_id="z", amount="0.00100")
        self.apply("Mark", mark="97000")
        self.apply("Book", book_id="low", bids=[["96999", "1"]], asks=[["97001", "1"]])
        self.db.apply_group([Event("settled", self.db.state.seq+1, 2200, "Clock", {})], stage=stage)
        self.apply("Clock")
        cache = self.db._packed_series
        prior = self.db.state.rounds[0]["net"]
        self.apply("FundingSettled", settlement_ms=2001, oracle_px="100000.00",
                   rate="0.000000000000000000")
        self.assertIsNone(self.db._packed_series)
        current = self.db.state.rounds[0]["net"]
        self.assertEqual(current, prior)
        self.assertNotEqual(str(current), str(prior))
        self.apply("Clock")
        self.assertIsNot(cache, self.db._packed_series)
        s, _ = self.db.preview([self.event("Clock")])
        s.rounds[0]["net"] = s.funding[0]["amount"] = s.costs[0]["amount"] = 100
        self.exact()
        self.assertTrue(self.db.verify())
