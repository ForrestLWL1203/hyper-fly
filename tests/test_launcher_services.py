"""Exercise detached fixture processes and a disposable fake systemd directory only."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from fly.launcher.core import release, services
from fly.launcher.core.model import DeployConfig
from fly.launcher.core.ssh import ExecResult


@unittest.skipUnless(os.name == "posix", "local deployment requires POSIX")
class LocalProcessTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.cfg = DeployConfig(app_dir=str(self.base))
        self.svc = services.for_mode(None, self.cfg)
        self.assertEqual(self.svc.status(), {"dashboard": "missing", "runtime": "missing"})
        for unit, module in (("dashboard", "dashboard"), ("runtime", "deployed")):
            wd = self.base / unit / "current"
            (wd / ".venv/bin").mkdir(parents=True)
            (wd / ".venv/bin/python").symlink_to(sys.executable)
            (wd / "fly").mkdir()
            (wd / "fly/__init__.py").touch()
            (wd / "fly" / (module + ".py")).write_text(
                "import json, os, sys, time\n"
                "print(json.dumps([os.getpid(),*sys.argv[1:]]),flush=True)\n"
                "time.sleep(15)\n"
            )
            self.assertTrue(self.svc.install(unit).ok)
            self.addCleanup(self.svc.action, "stop", unit)
        self.assertEqual(self.svc.status(), {"dashboard": "inactive", "runtime": "inactive"})

    def command(self, unit):
        return json.loads(self.svc.logs(unit, 1).out)

    def wait_for_log(self, message, timeout=6):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            text = self.svc.logs("runtime").out
            if message in text:
                return text
            time.sleep(0.05)
        self.fail(f"no {message} in runtime log: {text}")

    def test_runtime_restarts_with_the_same_lease_after_post_startup_failure(self):
        path = self.base / "runtime/current/fly/deployed.py"
        path.write_text(
            "from pathlib import Path\nimport time\n"
            "marker=Path('first-attempt')\n"
            "if not marker.exists():\n"
            "    marker.touch()\n"
            "    time.sleep(2.2)\n"
            "    raise SystemExit(7)\n"
            "print('recovered',flush=True)\n"
            "time.sleep(15)\n"
        )
        self.assertTrue(self.svc.action("start", "runtime").ok)
        release.healthy(None, self.cfg, self.svc, "runtime")
        lock = self.base / "run/services/runtime.lock"
        token = lock.read_bytes()
        self.wait_for_log("exit=7, restarting")
        other = services.for_mode(None, self.cfg)
        self.assertEqual(other.status()["runtime"], "active")
        self.assertTrue(other.action("start", "runtime").ok)
        text = self.wait_for_log("recovered", timeout=9)
        self.assertEqual(text.count("fly.deployed pid="), 2)
        self.assertEqual(lock.read_bytes(), token)
        self.assertTrue(other.action("stop", "runtime").ok)
        self.assertEqual(other.status()["runtime"], "inactive")

    def test_operator_stop_during_recovery_cancels_the_delayed_spawn(self):
        path = self.base / "runtime/current/fly/deployed.py"
        path.write_text("import time\ntime.sleep(2.2)\nraise SystemExit(8)\n")
        self.assertTrue(self.svc.action("start", "runtime").ok)
        self.wait_for_log("exit=8, restarting")
        self.assertTrue(self.svc.action("stop", "runtime").ok)
        self.assertEqual(self.svc.status()["runtime"], "inactive")
        self.assertEqual(self.svc.logs("runtime").out.count("fly.deployed pid="), 1)

    def test_failure_in_deployment_probe_remains_visible_for_rollback(self):
        path = self.base / "runtime/current/fly/deployed.py"
        path.write_text("import time\ntime.sleep(1)\nraise SystemExit(9)\n")
        self.assertTrue(self.svc.action("start", "runtime").ok)
        with self.assertRaises(ValueError):
            release.healthy(None, self.cfg, self.svc, "runtime")
        self.assertEqual(self.svc.status()["runtime"], "failed")
        self.assertNotIn("restarting", self.svc.logs("runtime").out)

    def test_runtime_recovery_is_bounded_and_never_follows_a_release_change(self):
        for unit, result, same_version, tries, outcome in (
            ("runtime", (1, False), True, services._START_BURST, b"failed"),
            ("runtime", (1, False), False, 1, b"failed"),
            ("runtime", (0, False), True, 1, b"inactive"),
            ("runtime", (1, True), True, 1, b"failed"),
            ("dashboard", (1, False), True, 1, b"failed"),
        ):
            with self.subTest(unit=unit, result=result, same_version=same_version):
                prefix = self.base / "run/services" / unit
                with (
                    services._owned_file(prefix.with_suffix(".lock")) as lock,
                    patch.object(services.os, "umask"),
                    patch.object(services, "_LOCAL_RUNTIME_WARMUP", 0),
                    patch.object(services, "_RESTART_SECONDS", 0),
                    patch.object(Path, "samefile", return_value=same_version),
                    patch.object(services, "_child", return_value=result) as launch,
                ):
                    services._record(lock, b"0" * 32)
                    services._watch(
                        os.dup(lock.fileno()), str(prefix), services._command(self.cfg, unit)[1]
                    )
                    self.assertEqual(launch.call_count, tries)
                    lock.seek(0)
                    self.assertEqual(lock.read(), outcome)
        self.assertIn("restart limit reached", self.svc.logs("runtime").out)
        self.assertIn("release changed", self.svc.logs("runtime").out)

    def test_two_services_survive_launcher_reopen_and_independent_restart(self):
        self.assertTrue(self.svc.action("start", "runtime").ok)
        initial = self.command("runtime")
        root = str(self.base / "run/account")
        self.assertEqual(initial[1:], ["--root", root])
        self.assertEqual(self.svc.status(), {"dashboard": "inactive", "runtime": "active"})
        self.assertTrue(self.svc.action("start", "dashboard").ok)
        before = self.command("dashboard")
        self.assertEqual(
            before[1:],
            [
                "--root",
                root,
                "--port",
                "8820",
                "--static",
                str(self.base / "dashboard/current/web"),
                "--control",
            ],
        )
        other = services.for_mode(None, DeployConfig(app_dir=str(self.base), port=8821))
        self.assertTrue(other.action("start", "dashboard").ok)
        self.assertEqual(self.command("dashboard"), before)
        self.assertTrue(other.action("restart", "dashboard").ok)
        after = self.command("dashboard")
        self.assertNotEqual(before[0], after[0])
        self.assertIn("8821", after)
        self.assertTrue(other.action("stop", "dashboard").ok)
        self.assertEqual(other.status(), {"dashboard": "inactive", "runtime": "active"})
        self.assertEqual(self.command("runtime"), initial)

    def test_service_survives_parent_exit_without_inheriting_api_credentials(self):
        module = self.base / "dashboard/current/fly/dashboard.py"
        module.write_text("import os, time\nprint('OPENAI_API_KEY' in os.environ)\ntime.sleep(15)\n")
        code = (
            "import sys\n"
            "from fly.launcher.core import services, model\n"
            "cfg = model.DeployConfig(app_dir=sys.argv[1])\n"
            "sys.exit(services.for_mode(None,cfg).action('start','dashboard').code)\n"
        )
        subprocess.run(
            [sys.executable, "-B", "-c", code, str(self.base)],
            cwd=Path(__file__).resolve().parents[1],
            env=dict(os.environ, OPENAI_API_KEY="test-only"),
            check=True,
            timeout=5,
        )
        self.assertEqual(self.svc.status()["dashboard"], "active")
        self.assertEqual(self.svc.logs("dashboard", 1).out, "False")
        self.assertTrue(self.svc.action("stop", "dashboard").ok)
        self.assertEqual(self.svc.status()["dashboard"], "inactive")

    def test_stale_identity_and_tampered_paths_are_not_commands(self):
        state = self.base / "run/services"
        # No process id in a file is ever treated as a signal destination.
        (state / "dashboard.lock").write_text("123456789")
        self.assertEqual(self.svc.status()["dashboard"], "failed")
        self.assertTrue(self.svc.action("stop", "dashboard").ok)
        self.assertFalse((state / "dashboard.stop").exists())
        (state / "dashboard.stop").write_text("0" * 32)
        self.assertTrue(self.svc.action("start", "dashboard").ok)
        self.assertEqual(self.svc.status()["dashboard"], "active")
        (state / "runtime.log").symlink_to(state / "dashboard.log")
        with self.assertRaises(OSError):
            self.svc.logs("runtime")
        for op, unit in (("start", "dashboard/../runtime"), ("status", "dashboard")):
            with self.assertRaises(ValueError):
                self.svc.action(op, unit)

    def test_boot_failure_is_visible_and_logs_are_bounded(self):
        path = self.base / "runtime/current/fly/deployed.py"
        path.write_text("print('x'*2100000)\nprint('boot failed')\nraise SystemExit(1)\n")
        self.assertFalse(self.svc.action("start", "runtime").ok)
        self.assertEqual(self.svc.status()["runtime"], "failed")
        self.assertEqual(self.svc.logs("runtime", 1).out, "boot failed")
        log = self.base / "run/services/runtime.log"
        self.assertTrue(Path(str(log) + ".1").exists())
        self.assertLessEqual(log.stat().st_size, services._LOG_BYTES)
        with self.assertRaises(ValueError):
            self.svc.logs("runtime", -10)


class FakeSystemd:
    def __init__(self, root):
        self.root = root
        self.calls = root / "calls.log"
        self.calls.touch()
        for name in ("systemctl", "journalctl"):
            path = root / name
            path.write_text(
                "#!/bin/sh\n"
                'echo "$@" >> "$CALLS"\n'
                'case "$1" in show) echo active;; is-enabled) exit 1;; esac\n'
            )
            path.chmod(0o700)

    def run(self, cmd, **kwargs):
        # Use shell fixtures, never the host's systemctl or journal.
        cmd = cmd.replace("/etc/systemd/system/", str(self.root) + "/")
        for name in ("systemctl", "journalctl"):
            cmd = cmd.replace(name + " ", f'/bin/sh "$FIXTURES/{name}" ')
        env = {
            "PATH": "/usr/bin:/bin",
            "CALLS": str(self.calls),
            "FIXTURES": str(self.root),
        }
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True, env=env, timeout=3)
        return ExecResult(result.returncode, result.stdout + result.stderr)

    def put_text(self, path, text, mode):
        self.assert_in_sandbox(path)
        (self.root / Path(path).name).write_text(text)

    @staticmethod
    def assert_in_sandbox(path):
        if Path(path).parent != Path("/etc/systemd/system"):
            raise AssertionError(path)


@unittest.skipUnless(os.name == "posix", "fixture scripts require a POSIX shell")
class SystemdProcessTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ex = FakeSystemd(self.root)
        cfg = DeployConfig(mode="vps", app_dir="/opt/hyper-fly")
        self.svc = services.for_mode(self.ex, cfg)

    def test_isolated_units_and_no_implicit_runtime_start(self):
        self.assertEqual(self.svc.status(), {"dashboard": "missing", "runtime": "missing"})
        for unit in ("dashboard", "runtime"):
            result = self.svc.install(unit)
            self.assertTrue(result.ok, result.out)
        calls = self.ex.calls.read_text()
        self.assertIn("enable hyper-fly-dashboard.service", calls)
        self.assertIn("enable hyper-fly-runtime.service", calls)
        self.assertNotIn("start hyper-fly-runtime", calls)
        runtime = self.root / "hyper-fly-runtime.service"
        self.assertIn(" -m fly.deployed --root /opt/hyper-fly/run/account", runtime.read_text())
        self.assertNotIn("dashboard", runtime.read_text())
        self.assertIn(
            "--port 8820 --static /opt/hyper-fly/dashboard/current/web",
            (self.root / "hyper-fly-dashboard.service").read_text(),
        )
        self.assertEqual(self.svc.status(), {"dashboard": "active", "runtime": "active"})
        self.ex.calls.write_text("")
        self.assertTrue(self.svc.install("runtime").ok)
        self.assertNotIn("daemon-reload", self.ex.calls.read_text())
        self.ex.calls.write_text("")
        self.assertTrue(self.svc.action("restart", "dashboard").ok)
        self.assertEqual(self.ex.calls.read_text().strip(), "restart hyper-fly-dashboard.service")
        self.assertTrue(self.svc.logs("runtime", 15).ok)
        self.assertIn("--unit=hyper-fly-runtime.service -n 15", self.ex.calls.read_text())

    def test_refuse_unmanaged_unit_and_command_injection(self):
        runtime = self.root / "hyper-fly-runtime.service"
        runtime.write_text("foreign service")
        self.assertFalse(self.svc.install("runtime").ok)
        self.assertFalse(self.svc.action("stop", "runtime").ok)
        self.assertEqual(runtime.read_text(), "foreign service")
        with self.assertRaises(RuntimeError):
            self.svc.status()
        for op, unit in (
            ("start", "dashboard; echo test"),
            ("stop; echo invalid", "dashboard"),
        ):
            with self.assertRaises(ValueError):
                self.svc.action(op, unit)
        with self.assertRaises(ValueError):
            self.svc.logs("runtime", "1; date")
        self.assertNotIn("daemon-reload", self.ex.calls.read_text())
        self.ex.calls.write_text("")
