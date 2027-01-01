"""Settings HTTP contract, cold reads and portable style downloads on a paper ledger."""

from contextlib import closing
from decimal import Decimal
import json
import sqlite3
from unittest import TestCase
from unittest.mock import patch

from fly import control, deployed
from fly.dashboard.board import Board, _Read
from fly.decision.context import Texts
from fly.runtime.preferences import preference_path, read_preferences
from fly.runtime.session import LiveSession
from fly.runtime.settings import SessionSettings
from fly.runtime.strategy import switch_strategy
from fly.store import Store
from fly.strategies import payload
from tests import test_dashboard_control as http_fixture
from tests.market.test_paper import T, book, mark, stream
from tests.test_runtime_session import Controlled

SETTINGS = "/api/settings"
STATUS = "/api/status?view=settings"
PROMPT = "/api/root-prompt?strategy="
FAST, SLOW = "aggressive", "conservative"
DEFAULTS = {
    FAST: dict(first="100", exposure="5", risk="2", adds=5),
    SLOW: dict(first="20", exposure="0.6", risk="0.5", adds=2),
}
GENERAL = dict(review=True, ask=False, mode="hybrid", rounds=5, hours=12, min=4)
LIMIT = dict(first="32.5", exposure="1.2", risk="0.75")


class DashboardParameters(TestCase):
    setUp = http_fixture.DashboardControl.setUp
    request = http_fixture.DashboardControl.request

    def save(self, revision, **fields):
        return self.request(dict(revision=revision, **fields), path=SETTINGS)

    def test_wave_mode_uses_checkpoint_until_saved_and_never_writes_the_ledger(self):
        self.state.update(wave_settings=1)
        with Store(self.root / "paper.sqlite", compact=True) as db:
            actor = LiveSession(db, deployed.IdleWorker(), start_ms=T, payload=payload(FAST),
                                plan_mode=True, wave_mode="ASSIST")
            actor.control("stop", T)
            actor.close(T)
            batch, before = db.last_batch, db.decision_checkpoint()
            page = self.request(path=SETTINGS)
            self.assertEqual(page, dict(revision=0, equity="5000", maxLeverage="40", risk=DEFAULTS,
                                        general=GENERAL, waveMode="ASSIST"))
            saved = self.save(0, waveMode="OFF")
            self.assertEqual(saved, dict(page, revision=1, waveMode="OFF"))
            self.assertEqual(self.save(1, waveMode="OFF"), saved)
            self.assertEqual(self.request(path=SETTINGS), saved)
            self.assertEqual(self.request(path=STATUS)["versions"], {"settings": 1})
            self.request(dict(revision=0, waveMode="ASSIST"), path=SETTINGS, expected=409)
            self.assertEqual(read_preferences(self.root).wave_mode, "OFF")

            update = dict(GENERAL, review=False)
            combined = self.save(1, waveMode="RECORD", risk={FAST: LIMIT}, general=update)
            self.assertEqual(combined, dict(page, revision=2, waveMode="RECORD", general=update,
                                            risk=DEFAULTS | {FAST: dict(LIMIT, adds=5)}))
            self.assertEqual(self.save(2, general=GENERAL), dict(combined, revision=3, general=GENERAL))
            self.assertEqual(self.save(3, waveMode="ASSIST")["revision"], 4)
            self.assertEqual(read_preferences(self.root).wave_mode, "ASSIST")
            self.assertEqual((db.last_batch, db.decision_checkpoint()), (batch, before))
            self.ctl.submit.assert_not_called()

    def test_wave_mode_defaults_off_and_rejects_invalid_patches_atomically(self):
        with Store(self.root / "paper.sqlite", compact=True) as db:
            actor = LiveSession(db, deployed.IdleWorker(), start_ms=T, payload=payload(FAST), plan_mode=True)
            actor.control("stop", T)
            actor.close(T)
        with patch.object(_Read, "inventory", side_effect=AssertionError("inventory rebuild")):
            self.assertEqual(self.request(path=SETTINGS)["waveMode"], "OFF")
        for value in (None, False, 1, "", "assist", "TRADE", ["ASSIST"], {"mode": "RECORD"}):
            with self.subTest(value=value):
                body = dict(revision=0, risk={FAST: LIMIT}, general=GENERAL, waveMode=value)
                self.request(body, path=SETTINGS, expected=400)
        self.ctl.view.assert_not_called()
        self.assertFalse(preference_path(self.root).exists())

    def test_wave_mode_unavailable_before_plan_initialization_and_on_legacy_accounts(self):
        self.state.update(wave_settings=1)
        for legacy in (False, True):
            if legacy:
                deployed._initialize(self.root, FAST)
            self.assertNotIn("waveMode", self.request(path=SETTINGS))
            body = dict(revision=0, waveMode="ASSIST", risk={FAST: LIMIT})
            error = self.request(body, path=SETTINGS, expected=400)
            self.assertIn("计划模式", error["error"])
            self.assertFalse(preference_path(self.root).exists())

    def test_wave_settings_wait_for_engine_upgrade_without_blocking_legacy_saves(self):
        with Store(self.root / "paper.sqlite", compact=True) as db:
            actor = LiveSession(db, deployed.IdleWorker(), start_ms=T, payload=payload(FAST), plan_mode=True)
            actor.control("stop", T)
            actor.close(T)
        self.save(0, risk={FAST: LIMIT})
        before = preference_path(self.root).read_bytes()
        self.assertNotIn("wave_mode", json.loads(before))
        for capability in ({}, {"wave_settings": None}):
            self.state.update(capability)
            body = dict(revision=1, waveMode="ASSIST", general=GENERAL)
            err = self.request(body, path=SETTINGS, expected=409)
            self.assertEqual(err["error"], "请先升级模拟引擎，再调整波浪辅助")
            self.assertEqual(preference_path(self.root).read_bytes(), before)
        self.ctl.view.side_effect = control.view
        path, _ = control._paths(self.root)
        with closing(sqlite3.connect(path)) as db:
            db.execute("""CREATE TABLE control(
                id INTEGER PRIMARY KEY, mode TEXT, revision INTEGER, pending TEXT, error TEXT,
                strategy TEXT, model TEXT, target TEXT, origin TEXT, manual TEXT, model_ref TEXT,
                profile_leverage INTEGER)""")
            db.execute("INSERT INTO control (id,mode,revision,strategy) VALUES (1,'STOPPED',7,?)", (FAST,))
            db.commit()
        with control.owner(self.root, mode="STOPPED", strategy=FAST, model="本地模拟"):
            state = control.view(self.root)
            self.assertEqual((state["wave_settings"], state["revision"]), (1, 8))
            self.assertNotIn("wave_settings", self.request(path=STATUS)["control"])
            self.assertEqual(self.save(1, waveMode="ASSIST")["waveMode"], "ASSIST")

    def test_stopped_before_first_start_saves_only_requested_sections(self):
        self.ctl.view.side_effect = control.view
        with control.owner(self.root, mode="STOPPED", strategy=FAST, model="本地模拟") as owner:
            control_before = owner.read()
            status = self.request(path=STATUS)
            self.assertEqual(status["versions"], {"settings": 0})
            self.assertEqual(status["control"]["token"], self.server.control_token)
            original = dict(revision=0, equity="5000", maxLeverage="40", risk=DEFAULTS, general=GENERAL)
            self.assertEqual(self.request(path=SETTINGS), original)

            # Warmed status cache must be invalidated by a successful save.
            update = dict(GENERAL, review=False, ask=True, mode="fixed", hours=1, min=1)
            first = self.save(0, general=update)
            self.assertEqual(first, dict(original, revision=1, general=update))
            self.assertEqual(self.request(path=STATUS)["versions"], {"settings": 1})
            saved = self.save(1, risk={SLOW: dict(LIMIT, risk="0.750")})
            self.assertEqual(saved, dict(first, revision=2, risk=DEFAULTS | {SLOW: dict(LIMIT, adds=2)}))
            self.assertEqual(self.request(path=SETTINGS), saved)
            self.assertEqual(self.request(path=STATUS)["versions"], {"settings": 2})
            self.assertEqual(owner.read(), control_before)
            self.assertFalse(self.root.exists())
        preferences = read_preferences(self.root)
        self.assertEqual(preferences.profiles, {
            SLOW: dict(first_multiple="0.325", exposure_multiple="1.2", risk_fraction="0.0075")
        })
        self.assertFalse(preferences.review.enabled)
        self.assertTrue(preferences.review.ask_ai)
        self.ctl.submit.assert_not_called()

    def test_both_styles_and_hybrid_review_commit_together_and_reject_stale_writer(self):
        update = dict(GENERAL, rounds=7, min=3, hours=18, ask=True)
        fast = dict(first="500", exposure="5", risk="3.7")
        saved = self.save(0, risk={FAST: fast, SLOW: LIMIT}, general=update)
        self.assertEqual(saved, dict(
            revision=1, equity="5000", maxLeverage="40", general=update,
            risk={FAST: dict(fast, adds=5), SLOW: dict(LIMIT, adds=2)},
        ))
        before = preference_path(self.root).read_bytes()
        for revision in (0, 2):
            err = self.request(dict(revision=revision, general=GENERAL), path=SETTINGS, expected=409)
            self.assertEqual(set(err), {"error"})
            self.assertEqual(preference_path(self.root).read_bytes(), before)
        self.assertEqual(self.request(path=SETTINGS), saved)
        # Decimal spellings and idempotent saves must not invalidate other tabs.
        self.assertEqual(self.save(1, risk={SLOW: dict(LIMIT, first="32.50")}), saved)
        self.assertEqual(self.save(1, general=GENERAL), dict(saved, revision=2, general=GENERAL))

    def test_only_the_authorized_online_dashboard_can_save(self):
        valid = dict(revision=0, general=GENERAL)
        for headers in (
            {"Origin": None}, {"Origin": "https://other.invalid"},
            {"X-HyperFly-Token": None}, {"X-HyperFly-Token": "different"},
            {"Sec-Fetch-Site": "cross-site"}, {"Host": "other.invalid"},
        ):
            with self.subTest(headers=headers):
                self.request(valid, path=SETTINGS, headers=headers, expected=403)
        self.request(valid, path=SETTINGS, extra=["X-HyperFly-Token: duplicate"], expected=403)
        self.request(valid, path=SETTINGS, headers={"Content-Type": "text/plain"}, expected=400)
        self.request(valid, path=SETTINGS + "?strategy=aggressive", expected=404)
        self.ctl.view.assert_not_called()
        self.state.update(online=False)
        self.request(valid, path=SETTINGS, expected=503)
        with patch.object(self.server, "control_token", None):
            self.request(valid, path=SETTINGS, expected=405)
        self.assertFalse(preference_path(self.root).exists())
        self.ctl.submit.assert_not_called()

    def test_invalid_sections_never_partially_overwrite_valid_settings(self):
        self.state.update(profile_leverage=2)
        saved = self.save(0, risk={FAST: LIMIT})
        before = preference_path(self.root).read_bytes()
        bad_risk = (
            {}, dict(first="10"), dict(LIMIT, adds=3), dict(LIMIT, first=30),
            dict(LIMIT, first="0"), dict(LIMIT, exposure="40.000000000000000000001"),
            dict(LIMIT, first="120.00000000000000000001"), dict(LIMIT, risk="100.01"),
            dict(LIMIT, risk="0." + "1" * 23), dict(LIMIT, risk="1e-2"),
        )
        bad_review = (
            {}, dict(GENERAL, review=1), dict(GENERAL, ask=None), dict(GENERAL, mode="auto"),
            dict(GENERAL, rounds=0), dict(GENERAL, rounds=2**53), dict(GENERAL, min=13),
            dict(GENERAL, hours=25), dict(GENERAL, mode="fixed", hours=7),
            dict(GENERAL, retention=False), dict(GENERAL, allow_multiple_resting_orders=False),
        )
        for body in (
            {}, dict(revision=1), dict(revision=True, general=GENERAL), dict(revision=1, risk={}),
            dict(revision=1, risk={"unknown": LIMIT}), dict(revision=1, general=GENERAL, prompt="x"),
            *(dict(revision=1, general=GENERAL, risk={SLOW: LIMIT, FAST: risk}) for risk in bad_risk),
            *(dict(revision=1, risk={SLOW: LIMIT}, general=g) for g in bad_review),
        ):
            with self.subTest(body=body):
                self.request(body, path=SETTINGS, expected=400)
        self.assertEqual(preference_path(self.root).read_bytes(), before)
        self.assertEqual(self.request(path=SETTINGS), saved)

    def test_cold_header_and_parameters_do_not_build_or_scan_trade_history(self):
        deployed._initialize(self.root, FAST)
        connect, queries = sqlite3.connect, []

        def traced(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(queries.append)
            return db

        with (
            patch.object(Board, "_sync", side_effect=AssertionError("full sync")),
            patch.object(_Read, "inventory", side_effect=AssertionError("inventory rebuild")),
            patch.object(sqlite3, "connect", traced),
        ):
            status = self.request(path=STATUS)
            self.assertEqual(status["versions"], {"settings": 0})
            self.assertTrue({"decisions", "positions", "summary", "quote", "usage"}.isdisjoint(status))
            self.assertEqual(self.request(path=SETTINGS)["risk"], DEFAULTS)
        statements = [" ".join(sql.lower().split()) for sql in queries if sql.lower().startswith("select")]
        self.assertTrue(any("from decision_state" in sql for sql in statements))
        self.assertTrue(any("from account" in sql for sql in statements))
        for sql in statements:
            self.assertNotRegex(sql, r"\b(events|fills|orders|closed_archive|decision_events)\b")
            if "from decision_log" in sql:
                self.assertIn("order by batch desc limit 1", sql)
            if "from inputs" in sql:
                self.assertIn("where batch=1 and ordinal=0", sql)

    def test_status_matches_the_controller_except_for_an_explicit_switch_in_progress(self):
        self.state.update(mode="RUNNING")
        self.request(path=STATUS, expected=503)  # No live ledger.
        self.state.update(mode="STOPPED", strategy=SLOW)
        deployed._initialize(self.root, FAST)
        self.request(path=STATUS, expected=503)  # Controller and ledger disagree.
        self.state.update(pending="switch", target=FAST)
        status = self.request(path=STATUS)
        self.assertEqual(status["strategy"], FAST)
        self.assertEqual(status["control"]["pending"], "switch")
        self.server.boards[FAST].invalidate()
        self.ctl.view.side_effect = [
            dict(self.state, pending=None, target=None),
            dict(self.state, pending=None, target=None, revision=6, strategy=FAST),
        ]
        self.assertEqual(self.request(path=STATUS)["control"]["revision"], 6)

    def test_open_round_uses_marked_equity_and_http_saves_do_not_touch_the_ledger(self):
        self.state.update(mode="RUNNING")
        with Store(self.root / "paper.sqlite", compact=True) as db:
            actor = LiveSession(db, Controlled(db), start_ms=T, payload=payload(FAST))
            for row in stream(mark(0), book(0)):
                actor.add(row)
            actor.pulse(T + 1)
            actor.worker.answer(
                "OPEN", qty="0.03", style_use="APPLIED", why="入场测试",
                plan=dict(stop_mark_px="47500"),
            )
            actor.pulse(T + 10)
            actor.pulse(T + 111)
            account = db.state.account
            equity = account.equity(db.state.mark)
            self.assertNotEqual(equity, account.cash)
            batch = db.last_batch
            self.assertEqual(Decimal(self.request(path=SETTINGS)["equity"]), equity)
            saved = self.save(0, risk={FAST: LIMIT})
            self.assertEqual(Decimal(saved["equity"]), equity)
            self.assertEqual(db.last_batch, batch)
            self.assertEqual(db.state.config.exposure_target, Decimal("5"))
            self.ctl.submit.assert_not_called()
            actor.close(T + 112)

    def test_contract_limit_is_read_only_and_shared_by_both_styles(self):
        self.state.update(profile_leverage=2)
        fields = dict(first="200", exposure="8", risk="2")
        for extra in ({"leverage": "40"}, {"leverage": 8}, {"maxLeverage": "40"}):
            with self.subTest(extra=extra):
                self.request(dict(revision=0, risk={FAST: dict(fields, **extra)}), path=SETTINGS, expected=400)
        self.request(dict(revision=0, maxLeverage="40", risk={FAST: fields}), path=SETTINGS, expected=400)
        self.assertFalse(preference_path(self.root).exists())
        saved = self.save(0, risk={FAST: fields})
        self.assertEqual(saved["maxLeverage"], "40")
        self.assertEqual(saved["risk"], {FAST: dict(fields, adds=5), SLOW: DEFAULTS[SLOW]})
        self.assertEqual(saved, self.request(path=SETTINGS))
        self.assertNotIn("leverage", read_preferences(self.root).profiles[FAST])

    def test_new_dashboard_never_writes_unsupported_profiles_for_an_older_engine(self):
        self.save(0, risk={FAST: LIMIT})
        fields = dict(LIMIT, exposure="5.0000000000000000000001")
        for capability in ({}, {"profile_leverage": None}, {"profile_leverage": 1}):
            self.state.update(capability)
            err = self.request(dict(revision=1, risk={FAST: fields}), path=SETTINGS, expected=409)
            self.assertIn("升级模拟引擎", err["error"])
            self.assertEqual(read_preferences(self.root).revision, 1)
        self.ctl.view.side_effect = control.view
        with control.owner(self.root, mode="STOPPED", strategy=FAST, model="本地模拟"):
            saved = self.save(1, risk={FAST: fields})
            self.assertEqual(saved["risk"][FAST], dict(fields, adds=5))

    def test_reduced_contract_limit_keeps_existing_settings_visible_and_allows_correction(self):
        self.state.update(profile_leverage=2)
        fields = dict(LIMIT, exposure="12")
        self.save(0, risk={FAST: fields})
        with Store(self.root / "paper.sqlite", compact=True) as db:
            actor = LiveSession(db, Controlled(db), start_ms=T, payload=payload(FAST))
            actor.pulse(T + 1)
            self.assertEqual(self.request(path=SETTINGS)["maxLeverage"], "40")
            actor.set_contract_tiers([dict(lowerBound="0", maxLeverage="8")], T + 2)
            actor.pulse(T + 2)
            actor.pulse(T + 3)
            self.assertEqual(db.state.config.contract_leverage, 8)
            actor.control("stop", T + 4)
            actor.close(T + 4)
        before = self.request(path=SETTINGS)
        self.assertEqual(before["maxLeverage"], "8")
        self.assertEqual(before["risk"][FAST], dict(fields, adds=5))
        self.save(1, risk={SLOW: LIMIT}, general=dict(GENERAL, review=False))
        err = self.request(dict(revision=2, general=GENERAL, risk={FAST: dict(fields, exposure="8.000000000000000000001")}),
                           path=SETTINGS, expected=400)
        self.assertIn("合约上限", err["error"])
        self.assertEqual(read_preferences(self.root).revision, 2)
        saved = self.save(2, risk={FAST: dict(fields, exposure="8")})
        self.assertEqual(saved["risk"][FAST], dict(fields, exposure="8", adds=5))
        self.assertFalse(saved["general"]["review"])

    def test_saved_200_percent_replaces_unadmitted_open_and_sizes_the_next_round(self):
        self.state.update(mode="RUNNING", profile_leverage=2)
        with Store(self.root / "paper.sqlite", compact=True) as db:
            actor = LiveSession(db, Controlled(db), start_ms=T, payload=payload(FAST))
            actor.settings = SessionSettings(actor, self.root, controlled=True)
            for row in stream(mark(0), book(0)):
                actor.add(row)
            actor.pulse(T + 1)
            plan = dict(stop_mark_px="47700")
            actor.worker.answer("OPEN", qty="0.03", plan=plan)
            actor.pulse(T + 10)  # received, not yet admitted
            saved = self.save(0, risk={FAST: dict(first="200", exposure="8", risk="2")})
            self.assertEqual(saved["risk"][FAST]["first"], "200")
            self.assertEqual(db.state.config_version, 1)
            # No settings watcher tick between the save and either decision.
            actor.pulse(T + 11)
            self.assertEqual(actor.log["result"]["reason"], "RISK_PROFILE_CHANGED")
            self.assertFalse(db.state.orders)
            actor.pulse(T + 12)
            self.assertEqual(len(actor.worker.requests), 2)
            frame = actor.worker.requests[-1]
            self.assertEqual(frame["config_version"], 2)
            msg = frame["messages"][-1]["content"]
            self.assertIn("旧决策未执行", msg)
            self.assertIn("首仓≤2倍权益", msg)
            self.assertIn("多0.20729BTC@48001 空0.2073BTC@47999", msg)
            self.assertIn("计划亏损上限100 USD", msg)
            self.assertIn("敞口目标/硬限8/8.8倍 HL全仓杠杆1–40×", msg)
            self.assertNotIn("risk_usd", msg)
            page = self.request(path="/api/decisions")
            self.assertEqual(page["counts"]["issues"], 0)
            [row] = page["rows"]
            self.assertEqual((row["action"], row["success"]), ("WAIT", None))
            self.assertIn("风控参数已更新", row["summary"])

            # $9,600.20 is over the old cap, below the new one.
            actor.worker.answer("OPEN", qty="0.2", leverage=3, plan=plan)
            actor.pulse(T + 20)
            actor.pulse(T + 121)
            self.assertEqual(db.state.account.qty, Decimal("0.2"))
            self.assertEqual(db.state.plan.stop, 47700)
            self.assertEqual(db.state.plan.target, 100)
            self.assertEqual(db.state.effective_leverage, 3)
            self.assertEqual(db.state.config_version, 2)
            actor.close(T + 122)
            self.assertTrue(db.verify())

    def test_settings_sse_only_invalidates_the_settings_version(self):
        # Run the actual HTTP stream without a port. Make a second HTTP request
        # between frames and then simulate closing the tab.
        def first_tick(*_):
            self.save(0, risk={SLOW: LIMIT})
            return [], [], []

        ticks = [first_tick, lambda *_: ([True], [], [])]
        with patch.object(http_fixture.http, "select", side_effect=lambda *args: ticks.pop(0)(*args)):
            _, body = self.request(path="/api/events?view=settings", download=True)
        self.assertEqual(body.count(b"event: status"), 1)
        self.assertEqual(body.count(b"event: delta"), 1)
        initial, delta = [
            json.loads(line[6:]) for line in body.splitlines() if line.startswith(b"data: ")
        ]
        self.assertEqual(initial["versions"], {"settings": 0})
        self.assertEqual(delta, {"sequence": 2, "now": None, "versions": {"settings": 1}})
        self.assertTrue({"risk", "general", "quote", "summary", "rows"}.isdisjoint(initial))

    def download(self, strategy):
        top, body = self.request(path=PROMPT + strategy, download=True)
        filename = f'attachment; filename="HyperFly-{strategy}-Root-Prompt.md"'
        self.assertIn(b"Content-Type: text/markdown; charset=utf-8", top)
        self.assertIn(("Content-Disposition: " + filename).encode(), top)
        self.assertIn(b"Cross-Origin-Resource-Policy: same-origin", top)
        self.assertIn(b"X-Content-Type-Options: nosniff", top)
        self.assertIn(f"Content-Length: {len(body)}".encode(), top)
        return body.decode()

    def test_download_requires_exactly_one_known_style_and_returns_only_portable_text(self):
        for style in (SLOW, FAST):
            self.assertEqual(self.download(style), Texts.read(trader=style).style + "\n")
        self.assertFalse(self.root.exists())
        for path in (
            "/api/root-prompt", PROMPT, PROMPT + "both", PROMPT + FAST + "&strategy=" + SLOW,
            PROMPT + FAST + "&version=1", SETTINGS + "?strategy=" + FAST,
        ):
            self.request(path=path, expected=400)
        self.request(path=PROMPT + FAST, headers={"Origin": "https://other.invalid"}, expected=403)
        self.ctl.submit.assert_not_called()

    def test_custom_init_and_committed_style_survive_switch_without_leaking_mirror_or_rollback(self):
        latest = "已生效的交易准则。"
        initial = payload(FAST, first_multiple="0.75", exposure_multiple="4", risk_fraction="0.019")
        initial["initial_cash"] = "7219.25"
        with Store(self.root / "paper.sqlite", compact=True) as db:
            actor = LiveSession(
                db, deployed.IdleWorker(), start_ms=T, payload=initial,
                texts=Texts.read(trader=FAST, saved_style=latest),
            )
            actor.review = dict(rollback="NOT_FOR_BROWSER")
            actor.control("stop", T)
            actor.close(T)
        mirror = self.root / "review" / "current.md"
        mirror.parent.mkdir(exist_ok=True)
        mirror.write_text("NOT_FOR_BROWSER")
        before = self.request(path=SETTINGS)
        self.assertEqual(before["equity"], "7219.25")
        self.assertEqual(before["risk"][FAST], dict(first="75", exposure="4", risk="1.9", adds=5))
        for current in (FAST, SLOW, FAST):
            if current != self.state["strategy"]:
                switch_strategy(self.root, current, now=T + (1 if current == SLOW else 3), paused=False)
                self.state.update(strategy=current)
            self.assertEqual(self.download(FAST), latest + "\n")
            self.assertEqual(self.download(SLOW), Texts.read(trader=SLOW).style + "\n")
        self.assertEqual(self.request(path=SETTINGS), before)
        self.ctl.submit.assert_not_called()
