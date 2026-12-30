"""Single-account operator HTTP. Exercise the real parser over an in-memory socket."""

from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import fly
from fly import control, deployed
from fly.dashboard import __main__ as http
from fly.dashboard.reader import account_snapshot
from fly.runtime import paired
from fly.runtime.strategy import switch_strategy
from tests.test_runtime_paired import T, FAST, SLOW, feed, local


class DashboardControl(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.base / "account"
        with patch.object(http, "ThreadingHTTPServer", return_value=SimpleNamespace()):
            self.server = http.create_server(self.root, control=True)
        self.server.server_port = 8820
        self.state = dict(
            strategy=FAST,
            model="本地模拟",
            online=True,
            revision=5,
            mode="STOPPED",
            pending=None,
            target=None,
            error=None,
            internal="NOT_FOR_BROWSER",
        )
        self.ctl = self.enterContext(patch.object(fly, "control", Mock(), create=True))
        self.ctl.view.return_value = self.state
        self.ctl.submit.return_value = dict(self.state, pending="start")
        self.command = dict(action="start", revision=5)

    def request(self, body=None, *, path=None, headers=None, extra=(), expected=200, download=False):
        if body is None:
            method = "GET"
            path = path or "/api/dashboard"
            payload = b""
            fields = {}
        else:
            method = "POST"
            path = path or "/api/control"
            payload = body if isinstance(body, bytes) else json.dumps(body).encode()
            fields = {
                "Origin": "http://127.0.0.1:8820",
                "Content-Length": len(payload),
                "Content-Type": "application/json",
                "X-HyperFly-Token": self.server.control_token,
            }
        fields["Host"] = "127.0.0.1:8820"
        fields.update(headers or {})
        lines = [f"{method} {path} HTTP/1.1"]
        lines.extend(f"{key}: {value}" for key, value in fields.items() if value is not None)
        lines.extend(extra)
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode() + payload
        out = BytesIO()
        sock = SimpleNamespace(
            makefile=lambda *a: BytesIO(raw),
            sendall=out.write,
            settimeout=lambda _: None,
        )
        http._Handler(sock, ("127.0.0.1", 1234), self.server)
        top, content = out.getvalue().split(b"\r\n\r\n", 1)
        self.assertEqual(int(top.split()[1]), expected, content)
        self.assertIn(b"Cache-Control: no-store", top)
        self.assertNotIn(b"Access-Control-Allow-Origin", top)
        self.assertNotIn(b"NOT_FOR_BROWSER", content)
        if download:
            return top, content
        return json.loads(content)

    def test_fresh_account_is_readable_without_creating_a_database_or_starting(self):
        snap = self.request()
        self.assertEqual(snap["control"]["token"], self.server.control_token)
        self.assertEqual((snap["strategy"], snap["model"]), (FAST, "本地模拟"))
        self.assertTrue({"positions", "decisions", "summary", "usage"}.isdisjoint(snap))
        snap = self.request(path="/api/positions")
        self.assertEqual((snap["rows"], self.request(path="/api/decisions")["rows"]), ([], []))
        self.assertEqual((snap["summary"]["equity"], snap["usage"]["count"]), ("5000", 0))
        self.request(path="/api/dashboard?strategy=aggressive", expected=400)
        self.assertFalse(self.root.exists())
        self.assertFalse(self.ctl.submit.called)

    def test_switch_is_an_explicit_confirmed_single_account_command(self):
        snap = self.request()["control"]
        self.assertTrue(snap["canSwitch"])
        self.assertIsNone(snap["target"])
        for old, target in ((FAST, SLOW), (SLOW, FAST)):
            self.state.update(strategy=old)
            self.ctl.submit.return_value = dict(self.state, pending="switch", target=target, revision=6)
            body = dict(action="switch", strategy=target, revision=5, confirmed=True)
            ack = self.request(body, expected=202)["control"]
            self.ctl.submit.assert_called_with(self.root, "switch", 5, strategy=target)
            self.assertEqual(set(ack), {"token", "revision", "mode", "pending", "target"})
            self.assertEqual((ack["pending"], ack["target"]), ("switch", target))
        self.assertFalse(self.root.exists())

    def test_legacy_engine_does_not_offer_strategy_switching(self):
        del self.state["target"]
        self.ctl.submit.return_value = dict(self.state, pending="start")
        status = self.request()["control"]
        self.assertFalse(status["canSwitch"])
        self.assertIsNone(status["target"])
        receipt = self.request(self.command, expected=202)["control"]
        self.assertEqual(set(receipt), {"token", "revision", "mode", "pending"})
        self.ctl.submit.assert_called_once_with(self.root, "start", 5)

    def test_invalid_or_unconfirmed_strategy_is_never_enqueued(self):
        body = dict(action="switch", strategy=FAST, revision=5, confirmed=True)
        for command in (
            dict(action="switch", revision=5, confirmed=True),
            dict(action="switch", revision=5, strategy=SLOW),
            dict(body, confirmed=False),
            dict(body, confirmed=1),
            dict(body, revision=True),
            dict(body, strategy=[]),
            dict(body, strategy=None),
            dict(body, strategy="both"),
            dict(body, target=SLOW),
            dict(body, action="stop"),
            dict(action="pause", revision=5, strategy=None),
        ):
            self.request(command, expected=400)
        self.ctl.submit.assert_not_called()

    def test_switch_reads_the_committed_style_on_either_side_of_the_ack(self):
        with paired.open_pair(self.base / "pair", worker_factory=local, start_ms=T) as pair:
            feed(pair, T)
            self.state.update(strategy=SLOW, pending="switch", target=FAST)
            for mode in ("RUNNING", "PAUSED", "STOPPING", "STOPPED"):
                self.state.update(mode=mode)
                for actual in (SLOW, FAST):
                    self.server.root = self.base / "pair" / actual
                    snap = self.request()
                    self.assertEqual(snap["strategy"], actual)
                    self.assertEqual(snap["control"]["target"], FAST)
                    self.assertEqual(snap["health"]["ai"], "已停止")
            self.state.update(pending=None, target=None)
            self.request(expected=503)  # no explicit switch authorizes this mismatch
            self.ctl.view.side_effect = [
                self.state,
                dict(self.state, revision=6, strategy=FAST),
            ]
            self.assertEqual(self.request()["strategy"], FAST)

    def test_command_response_is_an_ack_not_a_fabricated_running_state(self):
        for action in ("start", "pause", "resume", "stop"):
            command = dict(self.command, action=action)
            if action == "stop":
                command["confirmed"] = True
            self.ctl.submit.return_value = dict(self.state, pending=action)
            reply = self.request(command, expected=202)
            self.ctl.submit.assert_called_with(self.root, action, 5)
            self.assertTrue(reply["ok"])
            self.assertEqual(
                (reply["control"]["pending"], reply["control"]["mode"]),
                (action, "STOPPED"),
            )
        self.assertFalse(self.root.exists())

    def test_real_mailbox_rejects_stale_confirmations_and_offline_commands(self):
        self.ctl.submit.side_effect = control.submit
        self.ctl.view.side_effect = control.view
        offline = self.request()["control"]
        self.assertFalse(offline["online"])
        self.request({"action": "start", "revision": offline["revision"]}, expected=409)
        with control.owner(self.root, mode="STOPPED", strategy=FAST, model="未启用模型"):
            blocked = self.request()["control"]
            self.assertFalse(blocked["canStart"])
            self.request({"action": "start", "revision": blocked["revision"]}, expected=409)
            self.assertIsNone(control.view(self.root)["pending"])
        with control.owner(self.root, mode="STOPPED", strategy=FAST, model="test", model_ref="test:id") as owner:
            initial = self.request()["control"]
            self.assertTrue(initial["online"])
            self.assertTrue(initial["canStart"])
            command = {"action": "start", "revision": initial["revision"]}
            ack = self.request(command, expected=202)["control"]
            self.assertEqual((ack["mode"], ack["pending"]), ("STOPPED", "start"))
            current = self.request()["control"]
            self.assertEqual(ack, {k: current[k] for k in ack})
            self.request(command, expected=409)
            owner.publish(ack["revision"], "STOPPED", error="首次启动失败")
            failure = self.request()["control"]
            self.assertEqual(failure["error"], "首次启动失败")
            self.request(command, expected=409)
        self.request(dict(command, revision=failure["revision"]), expected=409)
        self.assertFalse(self.root.exists())

    def test_real_switch_receipt_keeps_current_style_until_the_engine_acknowledges(
        self,
    ):
        self.ctl.submit.side_effect = control.submit
        self.ctl.view.side_effect = control.view
        with control.owner(self.root, mode="STOPPED", strategy=SLOW, model="本地模拟"):
            initial = self.request()["control"]
            command = dict(
                action="switch",
                strategy=FAST,
                revision=initial["revision"],
                confirmed=True,
            )
            self.request(dict(command, strategy=SLOW), expected=409)
            ack = self.request(command, expected=202)["control"]
            self.assertEqual((ack["pending"], ack["target"]), ("switch", FAST))
            self.assertNotIn("origin", ack)
            current = self.request()
            self.assertEqual(current["strategy"], SLOW)
            self.assertEqual({k: current["control"][k] for k in ack}, ack)
            self.request(command, expected=409)
            self.assertFalse(self.root.exists())

    def test_http_continues_reading_during_real_stopped_preset_handoff(self):
        self.ctl.submit.side_effect = control.submit
        self.ctl.view.side_effect = control.view
        deployed._initialize(self.root, SLOW)
        with control.owner(self.root, mode="STOPPED", strategy=SLOW, model="本地模拟") as owner:
            before = self.request()
            summary = self.request(path="/api/positions")["summary"]
            command = dict(
                action="switch",
                strategy=FAST,
                revision=before["control"]["revision"],
                confirmed=True,
            )
            ack = self.request(command, expected=202)["control"]
            self.assertEqual(self.request()["strategy"], SLOW)
            switch_strategy(self.root, FAST, now=before["now"] + 1, paused=False)
            handoff = self.request()
            self.assertEqual({k: handoff["control"][k] for k in ack}, ack)
            self.assertEqual(handoff["strategy"], FAST)
            self.assertEqual(self.request(path="/api/positions")["summary"], summary)
            owner.switched(ack["revision"], FAST, "STOPPED")
            after = self.request()
            self.assertEqual(after["strategy"], FAST)
            self.assertIsNone(after["control"]["target"])
            self.assertIsNone(after["control"]["pending"])

    def test_token_origin_host_and_duplicate_headers_are_checked_before_submit(self):
        for header in (
            {"X-HyperFly-Token": None},
            {"X-HyperFly-Token": "other"},
            {"Host": "evil.invalid"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Origin": "https://other.invalid"},
            {"Origin": None},
        ):
            with self.subTest(header=header):
                self.request(self.command, headers=header, expected=403)
        for line in [
            "Origin: http://127.0.0.1:8820",
            "Host: 127.0.0.1:8820",
            "X-HyperFly-Token: another",
        ]:
            self.request(self.command, extra=[line], expected=403)
        self.request(self.command, path="/api/control?action=start", expected=404)
        self.ctl.submit.assert_not_called()

    def test_authenticated_proxy_site_must_match_real_origin_and_token(self):
        site = {"X-HyperFly-Origin": "https://fly.example.com"}
        self.request(headers=site)
        self.request(
            self.command,
            headers=site | {"Origin": "https://fly.example.com"},
            expected=202,
        )
        self.request(self.command, headers=site, expected=403)
        self.request(
            self.command,
            headers=site | {"Origin": "https://echo.example.com"},
            expected=403,
        )
        self.request(self.command, headers=site | {"Origin": None}, expected=403)
        self.ctl.submit.assert_called_once()

    def test_only_bounded_commands_and_explicit_stop_confirmation(self):
        for body in (
            [],
            {},
            dict(action="stop", revision=5),
            dict(action="stop", revision=5, confirmed=1),
            dict(action="stop", revision=5, confirmed=False),
            dict(action="stop", revision=True, confirmed=True),
            dict(self.command, confirmed=True),
            dict(self.command, strategy="conservative"),
            dict(self.command, action="flatten"),
            dict(self.command, revision=-1),
            b'{"action":"stop","action":"start","revision":1}',
            b"{" * 1025,
        ):
            self.request(body, expected=400)
        for headers in (
            {"Content-Type": "text/plain"},
            {"Content-Length": None},
            {"Transfer-Encoding": "chunked"},
        ):
            self.request(self.command, headers=headers, expected=400)
        self.request(self.command, extra=["Content-Length: 9"], expected=400)
        self.ctl.submit.assert_not_called()

    def test_conflict_and_storage_errors_do_not_leak_command_details(self):
        self.ctl.submit.side_effect = ValueError("交易引擎离线")
        reply = self.request(self.command, expected=409)
        self.assertEqual(reply, dict(ok=False, error="交易引擎离线"))
        self.ctl.submit.side_effect = ValueError("NOT_FOR_BROWSER")
        self.request(self.command, expected=409)
        self.ctl.submit.side_effect = OSError("NOT_FOR_BROWSER")
        self.request(self.command, expected=503)

    def test_broken_or_linked_ledger_cannot_be_confused_with_first_start(self):
        self.state["mode"] = "RUNNING"
        self.request(expected=503)
        self.state["mode"] = "STOPPED"
        self.root.mkdir()
        db = self.root / "paper.sqlite"
        db.write_text("NOT_FOR_BROWSER")
        self.request(expected=503)
        self.assertEqual(db.read_text(), "NOT_FOR_BROWSER")
        db.unlink()
        db.symlink_to(self.base / "elsewhere")
        self.request(expected=404)
        self.assertFalse((self.base / "elsewhere").exists())

    def test_model_and_error_metadata_are_filtered_like_ledger_text(self):
        secret = "sk-" + "synthetic-for-filter-test"
        self.state.update(model=secret, error="连接失败 " + secret)
        snap = self.request()
        self.assertEqual(snap["model"], "未知")
        self.assertNotIn(secret, json.dumps(snap))

    def test_single_account_projection_uses_actual_live_journal_without_subdirectories(
        self,
    ):
        with paired.open_pair(self.base / "pair", worker_factory=local, start_ms=T) as pair:
            feed(pair, T)
            root = self.base / "pair" / FAST
            self.server.root = root
            self.state["mode"] = "RUNNING"
            current = self.request()
            self.assertEqual(current["now"], T)
            self.assertEqual(current["control"]["mode"], "RUNNING")
            self.assertNotIn("decisions", current)
            self.assertEqual(self.request(path="/api/decisions")["rows"], [])
            self.assertEqual(
                account_snapshot(root, self.state, now_ms=T + 1)["health"]["ai"],
                "决策中",
            )
            self.state["pending"] = "stop"
            self.assertEqual(self.request()["health"]["ai"], "已停止")
            self.state["online"] = False
            self.assertEqual(self.request()["health"]["book"], "失联")
            self.assertEqual(self.request()["health"]["calendar"], "已停止")
            self.state["strategy"] = "conservative"
            self.request(expected=503)
