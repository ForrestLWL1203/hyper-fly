"""Each trade keeps its original leverage across edits, switches and restarts."""

from decimal import Decimal
from unittest import TestCase

from fly.dashboard import mapper
from fly.dashboard.decision_index import DecisionIndex
from fly.dashboard.decisions import _config_leverage, _opening_leverage, collect
from fly.dashboard.inventory import Inventory
from fly.dashboard.reader import _View, _ledger
from fly.runtime.preferences import save_preferences
from fly.runtime.strategy import switch_strategy
from fly.store import Store
from tests import test_runtime_risk_profiles as profiles
from tests.market.test_paper import T


class DashboardLeverage(TestCase):
    setUp = profiles.RiskProfileTests.setUp
    actor = profiles.RiskProfileTests.actor
    feed = profiles.RiskProfileTests.feed

    def test_legacy_edits_and_switches_inherit_last_recorded_value(self):
        leverage = _config_leverage(dict(leverage="5"), None)
        leverage = _config_leverage(dict(leverage="7"), leverage)
        self.assertEqual(_config_leverage(dict(risk_profile=dict(first_multiple="2")), leverage), 7)
        self.assertEqual(_config_leverage(dict(preset=dict(strategy="conservative")), leverage), 7)
        self.assertEqual(_opening_leverage({}, "7"), "7")
        self.assertIsNone(_opening_leverage(dict(position_policy=6), "7"))

    def open_position(self, actor, at, leverage):
        actor.worker.answer(
            "OPEN", qty="0.001", leverage=leverage, style_use="APPLIED",
            plan=dict(allow_adverse_add=False, max_added_qty="0", stop_mark_px="47500"),
        )
        actor.pulse(T + at)
        actor.pulse(T + at + 101)
        self.assertEqual(actor.state.account.qty, Decimal("0.001"))

    def test_two_rounds_same_strategy_and_cap_use_their_own_leverage(self):
        index = DecisionIndex()
        with Store(self.path, compact=True) as db:
            actor = self.actor(db)
            self.feed(actor, 0)
            self.open_position(actor, 10, 3)
            version = actor.state.config_version
            with _View(self.path) as reader:
                index.refresh(reader.db, reader.decision_checkpoint(), self.root)
                previous = Inventory(reader.state, reader.leverages())
                previous.revalue(reader.state, True)
                self.assertEqual(previous.stats["equity"] - previous.stats["available"], 16)
                self.assertEqual(mapper.exposure(previous, reader.state.version)["position"]["leverage"], 3)
            actor.worker.answer("CLOSE", qty="0.001", held=True, limit_px="47990", style_use="APPLIED")
            actor.pulse(T + 120)
            actor.pulse(T + 221)
            actor.alarm = (T + 400, "RECOVERY")
            self.feed(actor, 400)
            self.open_position(actor, 410, 12)
            self.assertEqual(actor.state.config_version, version)
            actor.close(T + 530)
            self.assertTrue(db.verify())
        with _View(self.path) as reader:
            positions = Inventory(reader.state, reader.leverages(), previous=previous)
            positions.revalue(reader.state, True)
            self.assertEqual(positions.stats["equity"] - positions.stats["available"], 4)
            self.assertEqual([r["leverage"] for r in positions.page("all", 1, "", 0)["rows"]], [12, 3])
            for view in (index, DecisionIndex()):
                view.refresh(reader.db, reader.decision_checkpoint(), self.root)
                self.assertEqual([(r["action"], r["leverage"]) for r in view.page("trades")["rows"]],
                                 [("OPEN", "12"), ("CLOSE", "3"), ("OPEN", "3")])
        data = _ledger(self.root, "aggressive", T + 530)
        self.assertEqual([r["leverage"] for r in data["positions"]], ["12", "3"])
        self.assertEqual([r["leverage"] for r in data["decisions"] if r["action"] in ("OPEN", "CLOSE")],
                         ["12", "3", "3"])

    def test_positions_and_decisions_retain_leverage_at_open(self):
        index = DecisionIndex()
        with Store(self.path, compact=True) as db:
            actor = self.actor(db)
            actor.set_risk_profiles(dict(aggressive=profiles.FAST))
            self.feed(actor, 0)
            self.open_position(actor, 10, 3)
            actor.control("switch", T + 120)
            actor.pulse(T + 121)
            actor.pulse(T + 225)
            actor.close(T + 230)
        with _View(self.path) as reader:
            index.refresh(reader.db, reader.decision_checkpoint(), self.root)
            first, = index.page("trades")["rows"]
            self.assertEqual(first["leverage"], "3")

        save_preferences(self.root, 0, profiles=dict(conservative=profiles.SAFE), review=None)
        switch_strategy(self.root, "conservative", now=T + 250, paused=True)
        with Store(self.path, compact=True) as db:
            actor = self.actor(db, 260)
            self.feed(actor, 265)
            actor.control("resume", T + 270)
            actor.pulse(T + 271)
            self.open_position(actor, 280, 4)
            actor.close(T + 390)
            self.assertTrue(db.verify())

        with _View(self.path) as reader:
            cp = reader.decision_checkpoint()
            for view in (index, DecisionIndex()):
                view.refresh(reader.db, cp, self.root)
                self.assertEqual([r["leverage"] for r in view.page("trades")["rows"]], ["4", "3"])
                self.assertEqual(view.detail(first["id"])["leverage"], "3")
            legacy = collect(reader, cp, self.root)["decisions"]
            self.assertEqual([r["leverage"] for r in legacy if r["action"] == "OPEN"], ["4", "3"])
            positions = Inventory(reader.state, reader.leverages())
            positions.revalue(reader.state, True)
            self.assertEqual([r["leverage"] for r in positions.page("all", 1, "", 0)["rows"]], [4, 3])
            self.assertFalse(reader.db.total_changes)
