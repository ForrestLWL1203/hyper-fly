"""Offline deployment of the real Dashboard and a resident, idle engine."""

from dataclasses import replace
from functools import partial
from http.client import HTTPConnection
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from fly.launcher.core import ops, pipeline, release, services, targets
from fly.launcher.core.model import DeployConfig, PROJECT


@skipUnless(os.name == "posix", "local deployment requires POSIX")
class LocalDeploymentTest(TestCase):
    def setUp(self):
        web = PROJECT / "dashboard"
        if (
            not all(shutil.which(tool) for tool in ("node", "npm"))
            or not (web / "node_modules/.bin/vite").exists()
        ):
            self.skipTest("install Dashboard dependencies to run the offline deployment test")
        probe = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                "import websockets; print(websockets.__version__)",
            ],
            capture_output=True,
        )
        if probe.returncode or not probe.stdout.startswith(b"16."):
            self.skipTest("offline test requires websockets 16")
        probe = subprocess.run(
            [sys.executable, "-B", "-c", release._DASHBOARD_DEPS],
            capture_output=True,
        )
        if probe.returncode:
            self.skipTest("offline test requires fly/dashboard/requirements.txt")
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", 0))
                sock.listen()
            except PermissionError:
                self.skipTest("loopback listener unavailable in sandbox")
            port = sock.getsockname()[1]

        tmp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.app = tmp / "hyper-fly"
        self.cfg = DeployConfig.parse(dict(mode="local", app_dir=str(self.app), port=port))
        self.enterContext(patch.object(targets, "DATA", tmp / "launcher-data"))
        self.enterContext(patch.dict(os.environ, PIP_NO_INDEX="1", npm_config_offline="true"))

        # Build the current sources in a disposable copy, never change a developer's dist or release.
        self.src = tmp / "source"
        for entry in ("fly", "prompts", "memory"):
            shutil.copytree(
                PROJECT / entry,
                self.src / entry,
                ignore=shutil.ignore_patterns("launcher", "__pycache__"),
            )
        shutil.copyfile(PROJECT / "requirements-market.txt", self.src / "requirements-market.txt")
        client = self.src / "dashboard"
        for name in ("src", "public", "worker", "scripts"):
            shutil.copytree(web / name, client / name)
        for name in (
            "package.json",
            "index.html",
            "vite.config.mjs",
            ".openai/hosting.json",
        ):
            (client / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(web / name, client / name)
        (client / "node_modules").symlink_to(web / "node_modules", target_is_directory=True)
        self.enterContext(patch.object(release, "PROJECT", self.src))
        self.enterContext(patch.object(release, "bundle", partial(release.bundle, project=self.src)))
        self.addCleanup(self.stop_fixture)

    def stop_fixture(self):
        svc = services.for_mode(None, self.cfg)
        self.assertTrue(svc.action("stop", "runtime").ok)
        self.assertTrue(svc.action("stop", "dashboard").ok)
        self.assertNotIn("active", svc.status().values())

    def deploy(self, scope, *, fails=False):
        cfg = replace(self.cfg, scope=scope, confirm_runtime=scope == "runtime")
        job = pipeline.Job(cfg, "deploy")
        job.run(cfg)
        self.assertEqual(job.events[-1]["ok"], not fails, job.events)
        if fails:
            self.assertEqual(job.events[-1]["failed"], "activate", job.events)
            self.assertTrue(any("已撤回" in e.get("line", "") for e in job.events), job.events)
        else:
            self.assertEqual(job.events[-1]["artifacts"]["targetId"], cfg.id)
        state = ops.status(self.cfg)
        self.assertEqual(state["services"], {"dashboard": "active", "runtime": "active"})
        self.assertEqual(state["dashboardHttp"], "200")
        self.assertEqual(targets.get(cfg.id)["port"], cfg.port)
        return state["versions"]

    def test_build_independent_upgrades_and_failed_activation_rollback(self):
        initial = self.deploy("all")
        self.assertFalse((self.app / "run/account").exists())
        self.assertTrue(ops.run(self.cfg, {"unit": "dashboard"}, logs=True)["ok"])
        conn = HTTPConnection("127.0.0.1", self.cfg.port, timeout=3)
        try:
            conn.request("GET", "/")
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(
                response.read(),
                (self.src / "dashboard/dist/client/index.html").read_bytes(),
            )
            # The packaged server must lock the HTTPS site before serving
            # ledger data, while leaving the local Launcher path unchanged.
            proxy = {
                "X-HyperFly-Origin": "https://fly.example.invalid",
                "X-HyperFly-Client": "192.0.2.7",
                "Authorization": "HyperFly admin:$2b$12$" + "A" * 53,
            }
            conn.request("GET", "/api/session/check", headers=proxy)
            response = conn.getresponse()
            self.assertEqual(response.status, 401)
            self.assertIsNone(response.getheader("WWW-Authenticate"))
            response.read()
            conn.request("GET", "/api/dashboard")
            import json

            control = json.loads(conn.getresponse().read())["control"]
            self.assertTrue(control["online"])
            self.assertEqual(control["mode"], "STOPPED")
        finally:
            conn.close()

        clock = self.app / "run/services/dashboard.lock"
        original = clock.read_bytes()
        marker = self.app / "run/history.json"
        marker.write_text('{"completed":7}')
        dashboard = self.app / "dashboard/current"
        runtime = self.app / "runtime/current"
        old_runtime = runtime.resolve()
        with (self.src / "dashboard/index.html").open("a") as f:
            f.write("<!-- integration build 2 -->")
        updated = self.deploy("dashboard")
        self.assertNotEqual(updated["dashboard"], initial["dashboard"])
        self.assertEqual(runtime.resolve(), old_runtime)
        self.assertNotEqual(clock.read_bytes(), original)

        running = clock.read_bytes()
        installed = dashboard.resolve()
        disposable = old_runtime.parent / ("f" * 12 + "-" + "0" * 12)
        disposable.mkdir()
        with (self.src / "fly/deployed.py").open("a") as f:
            f.write("\n# engine revision 2\n")
        final = self.deploy("runtime")
        self.assertNotEqual(final["runtime"], initial["runtime"])
        self.assertEqual(dashboard.resolve(), installed)
        self.assertEqual(clock.read_bytes(), running)
        self.assertTrue(old_runtime.is_dir())
        self.assertFalse(disposable.exists())
        new_runtime = runtime.resolve()

        # A package that imports cleanly but exits at startup must restore the old Dashboard.
        entry = self.src / "fly/dashboard/__main__.py"
        entry.write_text("if __name__ == '__main__': raise SystemExit(1)\n" + entry.read_text())
        self.assertEqual(self.deploy("dashboard", fails=True), final)
        self.assertEqual(dashboard.resolve(), installed)
        self.assertEqual(runtime.resolve(), new_runtime)
        self.assertEqual(marker.read_text(), '{"completed":7}')
        self.assertFalse((self.app / ".launcher-lock").exists())
        self.assertTrue(ops.run(self.cfg, {"unit": "dashboard", "op": "stop"})["ok"])
        self.assertEqual(ops.status(self.cfg)["services"]["dashboard"], "inactive")
