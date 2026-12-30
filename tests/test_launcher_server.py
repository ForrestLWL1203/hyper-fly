"""Exercise the real loopback HTTP and event stream without targeting any host."""

from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase
from unittest.mock import patch

from fly.launcher import server
from fly.launcher.core import environment, ops, pipeline, targets
from fly.launcher.core.model import DeployConfig, PROJECT


class LauncherServerTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(targets, "DATA", self.root / "data"))
        self.execute = self.enterContext(patch.object(pipeline, "execute"))
        self.audit = self.enterContext(
            patch.object(environment, "audit", return_value={"ok": True})
        )
        self.status = self.enterContext(
            patch.object(ops, "status", return_value={"ok": True})
        )
        self.operation = self.enterContext(
            patch.object(ops, "run", return_value={"ok": True})
        )

        try:
            self.http = self.enterContext(server.create_server(0))
        except PermissionError:
            self.skipTest("loopback listener unavailable in sandbox")
        self.assertEqual(self.http.server_address[0], "127.0.0.1")
        thread = Thread(target=self.http.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.http.shutdown)
        self.session = self.get("/api/meta")["token"]
        self.headers = {
            "X-Launcher-Token": self.session,
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{self.http.server_port}",
            "Sec-Fetch-Site": "same-origin",
        }
        self.vps = dict(
            mode="vps",
            name="测试目标",
            host="example.invalid",
            domain="dashboard.example.invalid",
            key_path="/test/operator-key",
            password="ssh-test-marker",
            dash_password="dashboard-test-marker",
        )

    def request(self, path, *, status=200, body=None, headers=None):
        with closing(HTTPConnection(*self.http.server_address, timeout=5)) as conn:
            conn.request("GET" if body is None else "POST", path, body, headers or {})
            with conn.getresponse() as response:
                data = response.read()
                self.assertEqual(response.status, status, path)
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                return response.getheader("Content-Type"), data

    def get(self, path, **kwargs):
        return json.loads(self.request(path, **kwargs)[1])

    def post(self, path, data, status=200, **headers):
        return self.get(
            path, status=status, body=json.dumps(data), headers=self.headers | headers
        )

    def events(self, path):
        kind, data = self.request(path)
        self.assertTrue(kind.startswith("text/event-stream"))
        return [
            json.loads(line[6:])
            for line in data.splitlines()
            if line.startswith(b"data: ")
        ]

    def test_same_origin_required_for_meta_and_control_even_with_valid_token(self):
        for headers in (
            {"Host": "example.invalid"},
            {"Origin": "http://localhost:1"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            with self.subTest(headers=headers):
                self.assertNotIn(
                    "token", self.get("/api/meta", headers=headers, status=403)
                )
                self.post("/api/environment/audit", {}, 403, **headers)
        self.audit.assert_not_called()
        self.post("/api/environment/audit", {})
        self.audit.assert_called_once()

    def test_mutations_require_session_token_and_bounded_json_object(self):
        path = "/api/environment/prepare"
        self.request(
            path, status=403, body="{}", headers={"Content-Type": "application/json"}
        )
        self.post(path, {}, 403, **{"X-Launcher-Token": "wrong"})
        self.post(path, {}, 400, **{"Content-Type": "text/plain"})
        for body in ("[]", "{", "null", " " * 32769):
            self.request(path, status=400, body=body, headers=self.headers)
        self.execute.assert_not_called()

    def test_static_allowlist_excludes_launcher_sources_and_private_state(self):
        for path in ("/", "/app.css", "/app.js"):
            self.assertTrue(self.request(path)[1])
        for path in (
            "/app.jsx",
            "/../server.py",
            "/%2e%2e/data/targets.json",
            "/data/targets.json",
            "/vendor/../core/ssh.py",
        ):
            with self.subTest(path=path):
                self.get(path, status=404)
        self.assertFalse(targets.DATA.exists())

    def test_invalid_locations_and_partial_first_install_do_not_start_jobs(self):
        (self.root / "link").symlink_to(self.root)
        for data in (
            {"app_dir": "/"},
            {"app_dir": str(PROJECT)},
            {"app_dir": str(self.root / "link" / "site")},
            {"app_dir": "/opt/../fly"},
            {"app_dir": "relative"},
            {"port": 0},
            {"scope": "runtime"},
            {"scope": "dashboard"},
            {"scope": "other"},
            self.vps | {"domain": "https://example.invalid"},
            self.vps | {"key_path": "relative.key"},
            self.vps | {"confirm_runtime": "true"},
        ):
            with self.subTest(fields=list(data)):
                self.post("/api/deploy", data, 400)
        self.execute.assert_not_called()

    def test_only_connection_metadata_is_saved_or_listed(self):
        cfg = DeployConfig.parse(self.vps)
        targets.save(cfg)
        disk = targets.DATA / "targets.json"
        self.assertEqual(disk.stat().st_mode & 0o077, 0)
        for rows in (json.loads(disk.read_text()), self.get("/api/meta")["targets"]):
            self.assertEqual(rows, [cfg.public()])
            for field in ("password", "dash_password"):
                self.assertNotIn(field, rows[0])
                self.assertNotIn(self.vps[field], json.dumps(rows))
        self.post("/api/targets/remove", {"id": cfg.id})
        self.assertEqual(self.get("/api/meta")["targets"], [])
        self.operation.assert_not_called()

    def test_ops_use_saved_connection_only_and_reject_unknown_targets(self):
        cfg = DeployConfig.parse(self.vps)
        targets.save(cfg)
        body = dict(
            id=cfg.id,
            op="stop",
            unit="runtime",
            confirm_runtime=True,
            host="other.invalid",
            port=9999,
            app_dir="/opt/other",
            key_path="/other",
            password="ignored",
        )
        for endpoint, operation in (
            ("status", self.status),
            ("action", self.operation),
            ("logs", self.operation),
        ):
            path = "/api/ops/" + endpoint
            with self.subTest(path=path):
                self.post(path, {}, 400)
                self.post(path, {"id": "missing"}, 400)
                operation.assert_not_called()
                self.post(path, body)
                (actual, *_) = operation.call_args.args
                self.assertEqual(actual.public(), cfg.public())
                self.assertFalse(actual.password)
                self.assertTrue(actual.confirm_runtime)
                operation.reset_mock()
        self.assertEqual(targets.get(cfg.id), cfg.public())

    def test_runtime_update_cannot_retarget_or_reconfigure_dashboard(self):
        cfg = DeployConfig.parse(self.vps)
        targets.save(cfg)
        for change in (
            {"host": "other.invalid"},
            {"app_dir": "/opt/other"},
            {"ssh_port": 2200},
        ):
            self.post("/api/deploy", {"id": cfg.id, **change}, 400)
        self.execute.assert_not_called()
        self.post(
            "/api/environment/audit",
            dict(
                id=cfg.id,
                scope="runtime",
                port=9999,
                domain="other.invalid",
                dash_user="new",
                dash_password="different-secret",
            ),
        )
        actual = self.audit.call_args.args[0]
        self.assertEqual(actual.public(), cfg.public())
        self.assertFalse(actual.dash_password)

    def test_sse_disconnect_replays_one_job_and_does_not_release_mutation_lock(self):
        started, resume = Event(), Event()
        self.addCleanup(resume.set)

        def deploy(cfg, phase, step, emit):
            with step("check"):
                emit("正在验证目标")
                started.set()
                if not resume.wait(5):
                    raise TimeoutError
            with step("save"):
                targets.save(cfg)

        self.execute.side_effect = deploy
        payload = self.vps | {"password": ""}
        job_id = self.post("/api/deploy", payload)["jobId"]
        endpoint = "/api/events/" + job_id
        path = f"{endpoint}?token={self.session}"
        try:
            self.assertTrue(started.wait(3))
            self.get(endpoint, status=403)
            self.get(endpoint + "?token=wrong", status=403)
            self.get(path, headers={"Sec-Fetch-Site": "cross-site"}, status=403)
            self.get("/api/events/missing?token=" + self.session, status=404)
            with closing(HTTPConnection(*self.http.server_address, timeout=3)) as conn:
                conn.request("GET", path)
                with conn.getresponse() as response:
                    self.assertEqual(response.status, 200)
                    first_line = response.readline()
                    self.assertTrue(first_line.startswith(b"data: "))
                    first = json.loads(first_line[6:])
                    self.assertEqual(first["type"], "begin")
            self.post("/api/deploy", payload, 400)
        finally:
            resume.set()
        events = self.events(path)
        self.assertEqual(events[0], first)
        self.assertEqual(events[-1]["type"], "end")
        self.assertTrue(events[-1]["ok"])
        self.assertEqual(events[-1]["artifacts"]["targetId"], targets.load()[0]["id"])
        self.assertIn("正在验证目标", [e.get("line") for e in events])
        self.assertEqual(self.events(path), events)
        self.execute.assert_called_once()
        for field in ("password", "dash_password"):
            self.assertNotIn(self.vps[field], json.dumps(events))

    def test_failed_job_reports_terminal_event_without_raw_exception_details(self):
        self.execute.side_effect = RuntimeError("private diagnostic")
        job_id = self.post("/api/environment/prepare", {})["jobId"]
        events = self.events(f"/api/events/{job_id}?token={self.session}")
        self.assertEqual(events[-1]["type"], "end")
        self.assertFalse(events[-1]["ok"])
        self.assertEqual(events[-1]["phase"], "prepare")
        self.assertNotIn("private diagnostic", json.dumps(events))
        self.assertFalse(targets.DATA.exists())
