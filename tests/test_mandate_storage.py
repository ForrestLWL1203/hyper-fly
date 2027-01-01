"""Check both persistence formats at the proposal authorization boundary."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.market.core import Market
from fly.market.paper import PaperFeed
from fly.model import Event
from fly.review import cuts
from fly.runtime import compact_state, retention
from fly.runtime.recovery import commit_gap
from fly.store import Store, _pack, _unpack
from tests.market.test_paper import book, mark
from tests.support import events
from tests.test_live_store import stage
from tests.test_mandate import admitted, push


def legacy_open(policy):
    init, mark, book, first = events("ioc_partial_stop")[:4]
    init = replace(init, payload=init.payload | dict(
        strategy="aggressive", execution_version=2, adverse_limit=5,
        first_multiple="1", stop_distance_usd="0",
        risk_target=dict(mode="equity_fraction", value="0.02"),
    ))
    plan = dict(stop_mark_px="84000", take_profit=dict(limit_px="86200"))
    if policy == 6:
        plan.update(allow_adverse_add=True, max_added_qty="0.020")
    first = replace(first, payload=first.payload | dict(
        position_policy=policy, complete_entry=True, leverage=5, plan=plan,
    ))
    yield from (init, mark, book, first)
    if policy == 11:
        yield Event("wait", 5, first.recv_ms + 1, "Command", dict(
            command_id="wait", decision_id="decision-wait", snapshot_id="snap-wait",
            account_version=1, config_version=1, valid_until_ms=first.recv_ms + 1000,
            action="WAIT", plan_id="open", plan_state="unknown",
        ))


class MandateStorageTests(TestCase):
    def test_policy_6_and_11_replay_without_new_authority(self):
        # Original batch hashes before Plan gained the optional mandate field.
        hashes = {
            (6, False): ["e3d4ccc014fce0dc987e8a5c251c5cdf437aa125becd0238cf72182fa4540e26"],
            (6, True): ["584e6cd65be18002c5f8c35d491a1df0084647ee37f0421f5bf67a65377ebb87"],
            (11, False): [
                "1f3e9ad0517d6f0a2820a204d07d71375018530490def8fab03726bb9bc7c8f9",
                "e37a43420d3fd99cca44cf02edc0508c0197cf39602411cefe25dd01a39a153f",
            ],
            (11, True): [
                "978c7db374271a7bf6ad9eb5f27f0face393ec4164b858a7cbb6ecd9d81faceb",
                "44b033e7ee95a2f9152b5f9b01481fab2da0dd9614ff25115e6bc8fefba7fb5a",
            ],
        }
        for (policy, compact), expected in hashes.items():
            with self.subTest(policy=policy, compact=compact), TemporaryDirectory() as root:
                path = Path(root) / "paper.sqlite"
                with Store(path, compact=compact) as writer:
                    for event in legacy_open(policy):
                        writer.apply_group([event], stage=stage if compact else None)
                    rows = writer.db.execute("SELECT state_hash FROM batches WHERE id>=4 ORDER BY id")
                    self.assertEqual([row[0] for row in rows], expected)
                with Store(path, readonly=True) as reader:
                    plan = reader.state.plan
                    self.assertIsNone(plan.mandate)
                    self.assertEqual(plan.position_policy, policy)
                    self.assertEqual(plan.validity, "unknown" if policy == 11 else "valid")
                    self.assertTrue(reader.verify())

    def test_backup_before_entry_fill_and_repeated_delivery(self):
        for compact in (False, True):
            with self.subTest(compact=compact):
                writer, command = admitted(self, compact=compact)
                fn = stage if compact else None
                entry = Event("primary", writer.state.seq + 1, writer.state.now + 1, "Command", command)
                accepted = writer.apply_group([entry], stage=fn)
                before = _pack(writer.state)
                self.assertTrue(writer.state.plan.mandate)
                backup = self.db_path.with_name("copy.sqlite")
                with closing(sqlite3.connect(backup)) as conn:
                    writer.db.backup(conn)
                clock = Event("arrival", entry.seq + 1, entry.recv_ms + 100, "Clock", {})
                with Store(backup, compact=compact) as restored:
                    self.assertEqual(_pack(restored.state), before)
                    self.assertEqual(restored.apply_group([entry], stage=fn), accepted)
                    self.assertEqual(restored.last_batch, writer.last_batch)
                    receipts = writer.apply_group([clock], stage=fn)
                    self.assertEqual(restored.apply_group([clock], stage=fn), receipts)
                    self.assertEqual(restored.apply_group([clock], stage=fn), receipts)
                    self.assertEqual(_pack(restored.state), _pack(writer.state))
                    self.assertTrue(restored.verify())
                with Store(backup, readonly=True) as reader:
                    state = reader.state
                    self.assertGreater(state.account.qty, 0)
                    self.assertTrue(state.plan.mandate)
                    row = reader.db.execute("SELECT payload FROM rounds WHERE active=1").fetchone()
                    self.assertEqual(_unpack(row[0]), state.plan)
                    self.assertTrue(reader.verify())

    def test_restart_outranks_pending_entry_and_preserves_held_stop(self):
        for filled in (False, True):
            with self.subTest(filled=filled):
                writer, command = admitted(self, compact=True)
                push(writer, "Command", command)
                if filled:
                    push(writer, delta=100)
                    push(writer, delta=100)
                    self.assertEqual(sum(o.action == "ADD" for o in writer.state.live()), 3)
                init = next(iter(writer.history()))[0]
                before = writer.state
                writer.close()
                with Store(self.db_path, compact=True) as restored:
                    self.assertEqual(_pack(restored.state), _pack(before))
                    commit_gap(restored, PaperFeed(init, Market()), start_ms=before.now + 60_000,
                               stage=stage)
                    push(restored, delta=60_000)
                    current = restored.state
                    self.assertEqual(current.fills, before.fills)
                    self.assertFalse(any(not o.reduce_only for o in current.live()))
                    if filled:
                        self.assertTrue(current.plan.mandate["revoked"])
                        self.assertEqual(current.plan.stop, before.plan.stop)
                        self.assertEqual(sum(o.remaining for o in current.live()), before.account.qty)
                        push(restored, "Mark", mark(200, "48000")[2])
                        push(restored, "Book", book(201, "47999", "48000")[2])
                        push(restored, delta=100)
                        self.assertEqual(restored.state.rounds[-1]["reason"], "STOP")
                    self.assertEqual(restored.state.account.qty, 0)
                    self.assertIsNone(restored.state.plan)
                    self.assertTrue(restored.verify())

    def test_live_compaction_and_pruning_keep_authority_and_entry_evidence(self):
        writer, command = admitted(self, compact=True)

        # Exercise the physical projection checkpoint and the independent
        # historical cut. Only the recorder is a stub, not order execution.
        def record(state, records):
            cursor = dict(session="local", previous=dict(batch=writer.last_batch))
            return dict(sources="live", recorder=cursor, runtime={}, rounds={}, now=state.now), {}

        entry = Event("primary", writer.state.seq + 1, writer.state.now + 1, "Command", command)
        writer.apply_group([entry], stage=record)
        for delay in (1, 100, 60_000):
            tick = Event(f"tick{delay}", writer.state.seq + 1, entry.recv_ms + delay, "Clock", {})
            writer.apply_group([tick], stage=record)
        active = writer.state
        self.assertTrue(active.plan.mandate)
        raw, = writer.db.execute("SELECT payload FROM checkpoint").fetchone()
        self.assertTrue(compact_state.is_compact(raw))
        self.assertEqual(_pack(compact_state.unpack(writer.db, raw)), _pack(active))
        now = active.now + retention.AGE_MS + 1
        writer.apply_group([Event("later", active.seq + 1, now, "Clock", {})], stage=record)
        seal = retention.maintain(self.db_path.parent, session="local", now_ms=now,
                                  confirmed_batch=writer.last_batch)
        self.assertGreater(seal["removed"], 0)
        with Store(self.db_path, readonly=True) as reader:
            self.assertEqual(reader.replay_boundary(), seal)
            batch, cut = cuts.before(reader.db, active.now + 1, "local")
            self.assertEqual(batch, seal["batch"])
            self.assertEqual(_pack(cut["state"]), _pack(active))
            row = reader.db.execute("SELECT payload FROM inputs WHERE event_id='primary'").fetchone()
            self.assertEqual(_unpack(row[0]), entry)
            self.assertEqual(_pack(reader.state), _pack(writer.state))
            self.assertTrue(reader.verify())

    def test_stage_abort_does_not_partially_commit_protection_or_advance_plan(self):
        writer, command = admitted(self, compact=True)
        entry = Event("primary", writer.state.seq + 1, writer.state.now + 1, "Command", command)
        writer.apply_group([entry], stage=stage)
        before = _pack(writer.state)
        clock = Event("arrival", entry.seq + 1, entry.recv_ms + 100, "Clock", {})

        def abort(state, records):
            self.assertGreater(state.account.qty, 0)
            state.plan.mandate.clear()
            raise RuntimeError("abort")

        with self.assertRaisesRegex(RuntimeError, "abort"):
            writer.apply_group([clock], stage=abort)
        self.assertEqual(_pack(writer.state), before)
        with Store(self.db_path, readonly=True) as reader:
            self.assertEqual(_pack(reader.state), before)
            self.assertTrue(reader.verify())
        writer.apply_group([clock], stage=stage)
        self.assertTrue(writer.state.plan.mandate)
        self.assertTrue(writer.verify())
