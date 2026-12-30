"""Public AI health messages use one sanitized mapping for every status stream."""

from io import BytesIO
import json
from unittest import TestCase
from unittest.mock import patch

from fly.dashboard import __main__ as api
from fly.dashboard.board import Board
from fly.runtime.availability import PROTECTION_ONLY
from tests import test_dashboard_api as fixture
from tests.market.test_paper import T
from tests.test_runtime_paired import FAST


class ModelAlerts(TestCase):
    def setUp(self):
        fixture.PaperDashboard.setUp(self)
        self.out = self.root / FAST
        self.board = Board(self.out, token="token")
        self.control = dict(
            online=True, mode="RUNNING", strategy=FAST, revision=2, manual=True,
            pending=None, target=None, model="test-model", error=None,
        )
        self.enterContext(patch("fly.control.view", return_value=self.control))

    def heartbeat(self, alert, **override):
        data = dict(session=self.right.recorder.session, updated_ms=T + 1, running=True)
        if alert is not None:
            data["model_alert"] = alert
        data.update(override)
        (self.out / "status.json").write_text(json.dumps(data), encoding="utf-8")

    def read(self, view="positions", now=5):
        return self.board.get("status", {"view": view}, now_ms=T + now, force=True)

    def test_error_visible_on_all_pages_without_exposing_provider_payload_or_locking_controls(self):
        for code in (
            "AUTH_ERROR", "MODEL_VERIFICATION_REQUIRED", "INSUFFICIENT_BALANCE",
            "MODEL_ERROR", "RATE_LIMIT", "API_TIMEOUT", "TRANSPORT_ERROR",
        ):
            self.heartbeat(dict(code=code, message="NEVER_SEND", provider="NEVER_SEND"))
            before = None
            for view in ("positions", "decisions", "settings", "account"):
                result = self.read(view)
                alert = result["modelAlert"]
                self.assertNotIn("NEVER_SEND", repr(result))
                self.assertEqual(set(alert), {"level", "message"})
                self.assertEqual(alert["level"], "error")
                self.assertTrue(result["control"]["canManage"])
                if code in ("AUTH_ERROR", "MODEL_VERIFICATION_REQUIRED"):
                    self.assertIn("手动平仓和撤单", alert["message"])
                    self.assertEqual(result["health"]["ai"], "仅风控")
                else:
                    self.assertNotIn("仅风控", alert["message"])
                    self.assertEqual(result["health"]["ai"], "异常")
                if before:
                    self.assertEqual(before, alert)
                before = alert

    def test_balance_display_has_strict_currency_and_decimal_shape(self):
        for currency, amount in (("CNY", "0.30"), ("USD", "1.00000001"), ("CNY", "0")):
            self.heartbeat(dict(code="LOW_BALANCE", amount=amount, currency=currency))
            status = self.read("account")
            self.assertEqual(status["modelAlert"]["level"], "warning")
            self.assertIn(f"{amount} {currency}", status["modelAlert"]["message"])
            self.assertNotEqual(status["health"]["ai"], "异常")
        for raw in (
            "NEVER_SEND", dict(code=["AUTH_ERROR"]), dict(code="NEVER_SEND"),
            dict(code="LOW_BALANCE", amount="1", currency="NEVER_SEND"),
            *(dict(code="LOW_BALANCE", amount=value, currency="USD")
              for value in ("0.10 NEVER_SEND", "-1", "0.123456789", "0e1", [], False, None, 1.0)),
        ):
            self.heartbeat(raw)
            for view in ("positions", "settings"):
                self.assertNotIn("modelAlert", self.read(view))

    def test_alert_expiry_session_recovery_and_protection_mode_override(self):
        for meta in (dict(session="other"), dict(updated_ms=T-16000), dict(running=False)):
            self.heartbeat(dict(code="MODEL_ERROR"), **meta)
            self.assertNotIn("modelAlert", self.read())
        self.heartbeat(None)
        self.control.update(model=PROTECTION_ONLY, mode="PAUSED")
        for view in ("positions", "account"):
            self.assertIn("仅风控", self.read(view)["modelAlert"]["message"])
        self.heartbeat(dict(code="AUTH_ERROR"))
        self.assertIn("失效", self.read()["modelAlert"]["message"])
        for changed in (dict(mode="STOPPING"), dict(mode="STOPPED"), dict(online=False),
                        dict(pending="switch"), dict(pending="stop")):
            with patch.dict(self.control, changed):
                for view in ("decisions", "settings"):
                    self.assertNotIn("modelAlert", self.read(view))

    def test_sse_clears_optional_warning_once_with_no_list_invalidation(self):
        self.heartbeat(None)
        initial = self.read("account")
        self.heartbeat(dict(code="RATE_LIMIT"))
        warning = self.read("account")
        self.heartbeat(None)
        restored = self.read("account")
        handler = api._Handler.__new__(api._Handler)
        handler.wfile = BytesIO()
        handler.connection = object()
        handler.request_version = "HTTP/1.1"
        handler.requestline = "GET /api/events?view=account HTTP/1.1"
        handler.command = "GET"
        with (
            patch.object(self.board, "get", side_effect=(initial, warning, restored, restored, BrokenPipeError())),
            patch.object(api, "monotonic", return_value=5),
            patch.object(api, "select", return_value=([], [], [])),
        ):
            handler._events(self.board, {"view": "account"})
        frames = [json.loads(line[6:]) for line in handler.wfile.getvalue().splitlines()
                  if line.startswith(b"data: ")]
        first, error, clear = frames
        self.assertNotIn("modelAlert", first)
        self.assertEqual(error["modelAlert"]["level"], "error")
        self.assertNotIn("versions", error)
        self.assertEqual(clear, dict(health=initial["health"], now=initial["now"], sequence=3, modelAlert=None))
