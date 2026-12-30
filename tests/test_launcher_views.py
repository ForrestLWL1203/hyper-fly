"""Offline Launcher response contracts. No listeners, worker threads or SSH."""

from io import BytesIO
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from fly.launcher import server
from fly.launcher.core import environment, ops, pipeline, targets
from fly.launcher.core.model import DeployConfig


class LauncherViews(TestCase):
    def setUp(self):
        self.queue = pipeline.Queue()
        self.http = SimpleNamespace(server_port=8798, token="session", queue=self.queue)
        self.target = DeployConfig.parse(
            dict(mode="vps", host="host.invalid", key_path="/test/key")
        )
        self.local = DeployConfig.parse({})
        self.noise = dict(
            password="PRIVATE", dash_password="PRIVATE", extra={"detail": "PRIVATE"}
        )
        self.saved = [dict(c.public(), **self.noise) for c in (self.target, self.local)]
        self.enterContext(patch.object(targets, "load", return_value=self.saved))
        self.command = dict(id=self.target.id)

    def request(self, path, body=None, *, events=False):
        payload = b"" if body is None else json.dumps(body).encode()
        method = "GET" if body is None else "POST"
        raw = (
            f"{method} /api/{path} HTTP/1.1\r\nHost: 127.0.0.1:8798\r\n"
            "Content-Type: application/json\r\nX-Launcher-Token: session\r\n"
            f"Content-Length: {len(payload)}\r\n\r\n"
        ).encode() + payload
        out = BytesIO()
        socket = SimpleNamespace(
            makefile=lambda *a: BytesIO(raw),
            sendall=out.write,
            settimeout=lambda _: None,
        )
        server.Handler(socket, ("127.0.0.1", 1), self.http)
        headers, content = out.getvalue().split(b"\r\n\r\n", 1)
        self.assertIn(b" 200 ", headers, content)
        self.assertNotIn(b"PRIVATE", content)
        if events:
            self.assertIn(b"text/event-stream", headers)
            self.assertIn(b": keepalive", content)
            return [
                json.loads(line[6:])
                for line in content.splitlines()
                if line.startswith(b"data: ")
            ]
        return json.loads(content)

    def test_disk_metadata_is_projected_by_target_type(self):
        result = self.request("meta")
        self.assertEqual(
            set(result), {"token", "localDir", "localPort", "vpsDir", "targets"}
        )
        remote, local = result["targets"]
        self.assertEqual(remote, self.target.public())
        self.assertEqual(set(local), {"id", "name", "mode", "app_dir", "port"})
        self.assertIn("password", self.saved[0])
        self.saved[0]["name"] = self.noise
        self.assertNotIn("name", self.request("meta")["targets"][0])

    def test_operation_responses_are_scoped_to_the_two_services(self):
        services = dict(dashboard="active", runtime="inactive")
        versions = dict(dashboard="release1", runtime="release2")
        info = dict(
            ok=True,
            runtimeMode="模拟 WAIT",
            dashboardHttp=200,
            url="http://localhost:8820",
            tunnel="ssh command",
        )
        internal = dict(
            info,
            **self.noise,
            services=services | self.noise,
            versions=versions | self.noise,
        )
        with patch.object(ops, "status", return_value=internal):
            self.assertEqual(
                self.request("ops/status", self.command),
                dict(info, services=services, versions=versions),
            )
            internal["services"]["dashboard"] = "inactive"
            internal["tunnel"] = ""
            result = self.request("ops/status", self.command)
            self.assertNotIn("url", result)
            self.assertNotIn("tunnel", result)
        with patch.object(
            ops, "run", return_value=dict(ok=True, detail="完成", **self.noise)
        ):
            for operation in ("logs", "action"):
                self.assertEqual(
                    self.request("ops/" + operation, self.command),
                    dict(ok=True, detail="完成"),
                )

    def test_audit_and_job_creation_never_forward_internal_data(self):
        check = dict(title="连接", status="ok", detail="本地")
        public = dict(ok=True, installed=True, runtimeActive=False, ready=True)
        internal = dict(public, checks=[dict(check, **self.noise)], **self.noise)
        with patch.object(environment, "audit", return_value=internal):
            self.assertEqual(
                self.request("environment/audit", self.command),
                dict(public, checks=[check]),
            )
        with patch.object(
            self.queue, "start", return_value=dict(jobId="task", **self.noise)
        ):
            for endpoint in ("environment/prepare", "deploy"):
                self.assertEqual(
                    self.request(endpoint, self.command), dict(jobId="task")
                )

    def test_deploy_key_is_public_only_and_links_to_this_repository(self):
        key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI" + "A" * 43
        item = dict(publicKey=key, url="https://example.invalid", **self.noise)
        internal = dict(ok=True, ready=False, deployKey=item)
        with patch.object(environment, "audit", return_value=internal):
            result = self.request("environment/audit", self.command)
            self.assertEqual(
                result["deployKey"],
                dict(publicKey=key, url="https://github.com/ForrestLWL1203/hyper-fly/settings/keys"),
            )
            internal["ready"] = True
            self.assertNotIn("deployKey", self.request("environment/audit", self.command))
            internal["ready"] = False
            for bad in (self.noise, "PRIVATE", key + "\nPRIVATE", None):
                item["publicKey"] = bad
                self.assertNotIn("deployKey", self.request("environment/audit", self.command))

    def test_stream_filters_steps_logs_and_terminal_artifacts_without_mutating_replay(
        self,
    ):
        task = Mock()
        self.queue.jobs["job"] = task
        step = dict(id="check", title="检查")
        source = [
            None,
            dict(type="begin", steps=[dict(step, **self.noise)], **self.noise),
            dict(type="step", id="check", status="done", **self.noise),
            dict(type="log", line="就绪", step="PRIVATE", **self.noise),
            dict(type="internal", data="PRIVATE"),
            dict(
                type="end",
                ok=True,
                phase="deploy",
                url="PRIVATE",
                artifacts=dict(targetId="a", **self.noise),
                **self.noise,
            ),
        ]
        task.stream.return_value = source
        expected = [
            dict(type="begin", steps=[step]),
            dict(type="step", id="check", status="done"),
            dict(type="log", line="就绪"),
            dict(type="end", ok=True, phase="deploy", artifacts=dict(targetId="a")),
        ]
        path = "events/job?token=session"
        for _ in range(2):
            self.assertEqual(self.request(path, events=True), expected)
        self.assertIn("password", source[-1]["artifacts"])
        failed = dict(type="end", ok=False, phase="prepare", error="检查失败")
        task.stream.return_value = [
            None,
            dict(failed, failed="PRIVATE", artifacts=self.noise),
        ]
        self.assertEqual(self.request(path, events=True), [failed])
