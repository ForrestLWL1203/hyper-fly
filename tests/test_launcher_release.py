"""Publication guardrails. No connections, model calls or operational credentials."""

from contextlib import nullcontext
from dataclasses import replace
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

from fly.launcher.core import environment, pipeline, release
from fly.launcher.core.model import DeployConfig, PROJECT
from fly.launcher.core.ssh import LocalExecutor, ExecResult

SOURCE = ("/root/.hyper-fly-src-" + "a" * 32, "b" * 40)


class LauncherReleaseTest(TestCase):
    def test_node_probe_follows_locked_plugin_engines(self):
        ex = Mock()
        for node, valid in (
            ("18.20.2", False), ("20.19.0", True), ("21.9.0", False),
            ("22.11.0", False), ("22.12.0", True), ("24.0.1", True), ("unknown", False),
        ):
            with self.subTest(node=node):
                ex.run.return_value = ExecResult(0, node + "\n")
                self.assertEqual(environment._node_ready(ex), valid)

    def test_archive_excludes_console_credentials_and_local_runs(self):
        with ZipFile(io.BytesIO(release.bundle("runtime"))) as z:
            paths = z.namelist()
        self.assertIn("fly/deployed.py", paths)
        self.assertIn("fly/models/catalog.toml", paths)
        self.assertIn("fly/news/schedule_seed.json", paths)
        self.assertIn("fly/runtime/default.json", paths)
        self.assertTrue(
            all(
                name.startswith(("fly/", "memory/", "prompts/"))
                or name == "requirements-market.txt"
                for name in paths
            )
        )
        for name in paths:
            self.assertNotIn("launcher", Path(name).parts)
            self.assertNotIn("dashboard", Path(name).parts)
            self.assertFalse(name.endswith((".key", ".sqlite", ".env", ".log")))

    def test_dashboard_manifest_is_bundled_outside_public_assets(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            client = root / "dashboard/dist/client"
            (client / "assets").mkdir(parents=True)
            (client / "index.html").write_text("HyperFly")
            (client / "assets/app.js").write_text("void 0")
            with ZipFile(io.BytesIO(release.bundle("runtime"))) as runtime:
                runtime.extractall(root)
            manifest = "fly/dashboard/requirements.txt"
            (root / "fly/dashboard").mkdir()
            expected = (PROJECT / manifest).read_bytes()
            (root / manifest).write_bytes(expected)
            auth = "fly/dashboard/auth.py"
            auth_code = (PROJECT / auth).read_bytes()
            (root / auth).write_bytes(auth_code)
            with ZipFile(io.BytesIO(release.bundle("dashboard", project=root))) as archive:
                self.assertEqual(archive.read(manifest), expected)
                self.assertIn(b"bcrypt>=4,<6", expected.splitlines())
                self.assertEqual(archive.read(auth), auth_code)
                self.assertFalse(
                    any(p.startswith("web/") and p.endswith((".txt", ".py")) for p in archive.namelist())
                )

    def test_unit_specific_dependency_bootstrap(self):
        for unit, mode, compatible, requirements in (
            ("dashboard", "local", True, None),
            ("dashboard", "local", False, "fly/dashboard/requirements.txt"),
            ("dashboard", "vps", True, "fly/dashboard/requirements.txt"),
            ("runtime", "local", True, None),
            ("runtime", "vps", True, "requirements-market.txt"),
        ):
            with self.subTest(unit=unit, mode=mode, compatible=compatible):
                cfg = DeployConfig.parse(dict(mode=mode, host="example.invalid", scope=unit))
                ex = Mock()

                def run(cmd, **_kwargs):
                    if ".venv/bin/python -B -c " in cmd and "from fly." not in cmd:
                        return ExecResult(0 if compatible else 1, "")
                    return ExecResult(0, "")

                ex.run.side_effect = run
                with (
                    patch.object(release, "build_web") as build_web,
                    patch.object(release, "bundle", return_value=b"test") as bundle,
                ):
                    rel = release.stage(
                        ex, cfg, unit, lambda _: None,
                        source=SOURCE if mode == "vps" else None,
                    )
                commands = [c.args[0] for c in ex.run.call_args_list]
                if mode == "vps":
                    self.assertTrue(rel.startswith("releases/bbbbbbbbbbbb-"))
                    ex.put_bytes.assert_not_called()
                    build_web.assert_not_called()
                    bundle.assert_not_called()
                    self.assertEqual(any("npm ci " in c for c in commands), unit == "dashboard")
                    self.assertTrue(any("REVISION" in c and SOURCE[1] in c for c in commands))
                else:
                    ex.put_bytes.assert_called_once()
                installed = [c.split(" -r ")[1] for c in commands if "pip install " in c]
                self.assertEqual(installed, [requirements] if requirements else [])
                venv_commands = [c for c in commands if " -m venv " in c]
                self.assertEqual("--system-site-packages" in venv_commands[0], mode == "local")
                self.assertEqual("--system-site-packages" in venv_commands[-1], not requirements)
                self.assertEqual("eth_keys" in commands[-1], unit == "dashboard")
                self.assertEqual("from bcrypt import checkpw" in commands[-1], unit == "dashboard")
                self.assertEqual("from fly.dashboard import auth" in commands[-1], unit == "dashboard")
                self.assertEqual("websockets" in commands[-1], unit == "runtime")

    def test_vps_never_falls_back_to_local_build(self):
        cfg = DeployConfig.parse(dict(mode="vps", host="example.invalid"))
        ex = Mock()
        for source in (None, ("/tmp/other", SOURCE[1]), (SOURCE[0], "main")):
            with self.assertRaisesRegex(ValueError, "GitHub"):
                release.stage(ex, cfg, "dashboard", Mock(), source=source)
        ex.run.assert_not_called()
        ex.put_bytes.assert_not_called()

    def test_dual_publication_resolves_one_revision_and_stages_before_activation(self):
        cfg = DeployConfig.parse(dict(mode="vps", host="example.invalid", key_path="/test"))
        ex = Mock()
        ex.run.return_value = ExecResult(0, "")
        pub = Mock(units=("dashboard", "runtime"), staged={})
        with (
            patch.object(pipeline, "connect", return_value=nullcontext(ex)),
            patch.object(environment, "validate_platform"),
            patch.object(environment, "layout"),
            patch.object(release, "Publication", return_value=pub),
            patch.object(pipeline.source_access, "checkout", return_value=nullcontext(SOURCE)) as checkout,
            patch.object(release, "stage", side_effect=["rel", ValueError("probe failed")]) as stage,
        ):
            with self.assertRaisesRegex(ValueError, "probe failed"):
                pipeline.execute(cfg, "deploy", nullcontext, Mock())
        checkout.assert_called_once()
        self.assertEqual([c.kwargs["source"] for c in stage.call_args_list], [SOURCE, SOURCE])
        pub.activate.assert_not_called()

    def test_protect_sources_and_foreign_target(self):
        with self.assertRaises(ValueError):
            DeployConfig.parse({"app_dir": str(PROJECT / "fly/new")})
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "sentinel").write_text("unrelated")
            cfg = DeployConfig.parse({"app_dir": str(root)})
            with self.assertRaises(ValueError):
                environment.layout(LocalExecutor(), cfg, create=True)
            self.assertEqual([p.name for p in root.iterdir()], ["sentinel"])

    def test_operations_do_not_reveal_password_in_config_repr(self):
        cfg = DeployConfig.parse(
            {
                "mode": "vps",
                "host": "example.invalid",
                "domain": "fly.example.invalid",
                "password": "unique-password-value",
                "dash_password": "unique-dashboard-secret",
            }
        )
        for secret in (cfg.password, cfg.dash_password):
            self.assertNotIn(secret, repr(cfg))
            self.assertNotIn(secret, str(cfg.public()))

    def test_pending_restart_is_busy_but_not_healthy(self):
        cfg = DeployConfig.parse(
            {"mode": "vps", "host": "example.invalid", "scope": "runtime"}
        )
        ex = Mock()
        ex.run.return_value = ExecResult(3, "")
        svc = Mock()
        svc.status.return_value = {"runtime": "active"}
        with patch("fly.launcher.core.services.for_mode", return_value=svc):
            with self.assertRaisesRegex(ValueError, "确认"):
                release.Publication(ex, cfg, lambda line: None).inspect()
            with patch("fly.launcher.core.release.time.sleep"):
                with self.assertRaisesRegex(ValueError, "启动检查失败"):
                    release.healthy(
                        ex, replace(cfg, confirm_runtime=True), svc, "runtime"
                    )
        svc.action.assert_not_called()
