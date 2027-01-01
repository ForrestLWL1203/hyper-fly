"""Monthly usage survives a restart, a late receipt and analysis history cleanup."""

from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fly.dashboard.decision_index import DecisionIndex
from fly.dashboard.decisions import _month, collect
from fly.decision import history_scope, runtime_export
from fly.models import token_totals
from fly.models.budget import Budget
from fly.review.brief import window
from fly.runtime import log_archive
from tests import test_review_runtime as fixture
from tests.test_model_budget import bill, claim
from tests.test_review_window import NOON


class TokenHistory(TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.out / "costs.sqlite"

    def test_rebuild_cross_month_missing_usage_and_late_settlement(self):
        first, end = _month(NOON)
        with Budget(self.path) as ledger:
            for key, at in (("late", end - 1), ("review", end), ("no-usage", end), ("empty", end)):
                claim(ledger, key, now=at, daily_limit="1")
            bill(ledger, "review")
            bill(ledger, "empty", status="EMPTY")
            bill(ledger, "no-usage", usage=None, status="REPLY_TIMEOUT")
            self.assertTrue(ledger.receipt("no-usage")["unknown"])
            self.assertEqual(token_totals.read(self.out, ledger), {end: 3000})
            with patch.object(token_totals, "sync", side_effect=sqlite3.OperationalError):
                bill(ledger, "late")
            expected = {first: 1500, end: 3000}
            self.assertEqual(token_totals.read(self.out, ledger), expected)
        for _ in range(2):
            with Budget(self.path, expected_identity=ledger.identity) as reopened:
                self.assertEqual(token_totals.read(self.out, reopened), expected)
                with closing(sqlite3.connect(self.out / token_totals.FILE)) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM pending").fetchone()[0], 0)
                    self.assertEqual(db.execute("SELECT * FROM monthly ORDER BY month_ms").fetchall(),
                                     [(ledger.identity, first, 1000, 500), (ledger.identity, end, 2000, 1000)])
            (self.out / token_totals.FILE).unlink()  # Legacy database has no projection.

    def test_no_cross_account_leak_or_duplicate(self):
        with Budget(self.path) as old:
            claim(old, "same")
            bill(old, "same")
        self.path.rename(self.out / "previous.sqlite")
        with Budget(self.path) as new:
            self.assertNotEqual(old.identity, new.identity)
            self.assertFalse(token_totals.read(self.out, new))
            claim(new, "same")
            bill(new, "same")
            token_totals.sync(self.out, new)
            self.assertEqual(sum(token_totals.read(self.out, new).values()), 1500)

    def test_exclude_older_decisions_from_list_details_export_and_review_but_keep_tokens(self):
        actor = fixture.LoopTests()
        self.addCleanup(actor.doCleanups)
        actor.setUp()
        actor.feed(-1000)
        actor.decide(-1000)
        actor.cut(0)
        actor.decide(0, "OPEN")
        actor.cut(500, 48300)
        actor.decide(500, held=True)
        self.assertTrue(actor.actor.state.account.qty)
        store, out = actor.db, actor.root
        cp = store.decision_checkpoint()
        session = cp["recorder"]["session"]
        calls = [(n, r["request_id"]) for n, r in store.decision_log() if "request_id" in r]
        for _, key in calls:
            claim(actor.costs, key, now=NOON, daily_limit="1")
            bill(actor.costs, key)
        index = DecisionIndex()
        index.refresh(store.db, cp, out)
        self.assertEqual(index.page()["total"], 3)
        before = index.usage(NOON)["monthTokens"]
        self.assertEqual(before, 4500)
        at = history_scope.retain_from(store.db, out, session, *calls[1])
        self.assertEqual(history_scope.boundary(store.db, out, "another"), (0, 0))
        with self.assertRaisesRegex(ValueError, "INVALID_HISTORY_BOUNDARY"):
            history_scope.retain_from(store.db, out, session, *calls[0])
        for current in (index, DecisionIndex()):
            current.refresh(store.db, cp, out)
            self.assertEqual(current.page()["total"], 2)
            self.assertEqual(current.usage(NOON)["monthTokens"], before)
            self.assertIsNone(current.detail(calls[0][1]))
            self.assertIsNone(current.link(calls[0][1]))
            self.assertEqual(current.detail(calls[1][1])["action"], "OPEN")
            self.assertEqual(current.detail(calls[2][1])["positionId"], calls[1][1])
        rows, scope = runtime_export.recent_log(store, cp["now"])
        self.assertEqual([n for n, r in rows if "request_id" in r], [entry[0] for entry in calls[1:]])
        self.assertEqual(scope["since_ms"], at)
        self.assertEqual(window(store, preview=True, start_ms=NOON - 1000)["start_ms"], at)
        data = collect(store, cp, out)
        self.assertEqual(len(data["decisions"]), 2)
        self.assertEqual(data["usage"]["monthTokens"], before)
        actor.actor.close(NOON + 800)
        before_log = list(store.decision_log())
        self.assertGreater(log_archive.maintain(out, session=session, now_ms=NOON + 800), 0)
        self.assertEqual(list(store.decision_log()), before_log)
        self.assertEqual(store.db.execute(
            "SELECT count(*) FROM decision_log WHERE batch>=? AND json_type(payload,'$._fly_log') IS NOT NULL",
            (calls[1][0],),
        ).fetchone()[0], 0)
        self.assertTrue(store.verify())
