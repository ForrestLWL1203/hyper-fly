"""A policy-10 journal predates the persistent plan_state guard."""

from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.model import Event
from fly.store import Store
from tests.support import events


class LegacyPlanReplayTests(TestCase):
    def test_partial_add_and_wait_reopen_with_original_protection(self):
        # Captured from the pre-guard reducer. Absent plan_state did not revoke
        # the unfilled ADD or change the position-bound take profit.
        add_hashes = (
            "502ac3fa7a43313cb29e59dbf4b8ff24cc2fb932a478d4a1720427e6f6ebfe2a",
            "567b4f0220ffbe8c003b6be0c02ab65802b1ba0015befa6d066899b029d708b5",
        )
        wait_hashes = (
            "2268afed5e05f7ed54d87b996d67e4cdbe6c42d26b6bcf43b91ff2b557eacdf9",
            "fde0b20cab8dd1d0d55bf8baf540d2e4d9e5cd73f57506c4e29bf23421c54111",
        )
        init, mark, book, first, dip, depth, add = events("ioc_partial_stop")[:7]
        init = replace(init, payload=init.payload | dict(
            strategy="aggressive", execution_version=2, adverse_limit=5,
            first_multiple="1", stop_distance_usd="0",
            risk_target=dict(mode="equity_fraction", value="0.02"),
        ))
        first = replace(first, payload=first.payload | dict(
            position_policy=10, complete_entry=True, leverage=5,
            plan=dict(stop_mark_px="84000", take_profit=dict(limit_px="86200")),
        ))
        add = replace(add, payload=add.payload | dict(
            position_policy=10, qty="0.010", execution="GTC", rest_ttl_ms=60_000,
        ))
        wait = Event("wait", 8, add.recv_ms + 1, "Command", dict(
            command_id="wait", decision_id="decision-wait", snapshot_id="snap-wait",
            account_version=2, config_version=1, valid_until_ms=add.recv_ms + 1000, action="WAIT",
        ))
        path = Path(self.enterContext(TemporaryDirectory())) / "legacy.sqlite"
        with Store(path) as db:
            for event in (init, mark, book, first, dip, depth):
                db.apply_once(event)
            receipts = db._commit([add], stage=None, expected=add_hashes)
            db._commit([wait], stage=None, expected=wait_hashes)
            self.assertEqual(db.db.execute(
                "SELECT records_hash,state_hash FROM batches WHERE id>=7 ORDER BY id"
            ).fetchall(), [add_hashes, wait_hashes])
        with Store(path) as db:
            state = db.state
            self.assertEqual(state.plan.position_policy, 10)
            self.assertEqual(state.plan.stop, 84000)
            self.assertEqual(state.account.qty, Decimal("0.025"))
            self.assertEqual([(o.action, o.status, o.remaining) for o in state.live()], [
                ("ADD", "PARTIAL", Decimal("0.005")),
                ("CLOSE", "RESTING", Decimal("0.025")),
            ])
            self.assertEqual(db.apply_once(add), receipts)
            self.assertEqual(db.state, state)
            self.assertTrue(db.verify())
