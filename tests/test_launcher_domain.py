"""Simulate Caddy and systemd against temporary configuration files only."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from fly.launcher.core import domain
from fly.launcher.core.model import DeployConfig
from fly.launcher.core.ssh import ExecResult


HASH = "$2b$12$" + "a" * 53
ORIGINAL = b"# Shared\r\necho.example.com {\r\n    reverse_proxy 127.0.0.1:8810\r\n}"


class CaddySite(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "Caddyfile"
        self.path.write_bytes(ORIGINAL)
        self.cfg = SimpleNamespace(
            domain="fly.example.com",
            port=8820,
            dash_user="admin",
            password_hash=HASH,
            app_dir="/opt/hyper-fly",
        )
        self.commands = []
        self.validate = True
        self.reloads = []
        self.enterContext(patch.object(domain, "_run", side_effect=self.command))

    def command(self, *cmd):
        self.commands.append(cmd[:2])
        if cmd[:2] == ("caddy", "validate"):
            self.assertEqual(cmd[2], "--config")
            candidate = Path(cmd[3])
            self.assertTrue(candidate.exists())
            self.assertNotEqual(candidate, self.path)
            return SimpleNamespace(returncode=int(not self.validate))
        if cmd[:2] == ("systemctl", "reload") and self.reloads:
            return SimpleNamespace(returncode=self.reloads.pop(0))
        self.assertIn(cmd[:2], [("systemctl", "reload"), ("systemctl", "is-active")])
        return SimpleNamespace(returncode=0)

    def apply(self):
        return domain._configure(self.path, self.cfg)

    def test_add_noop_change_reset_and_remove_leave_other_sites_intact(self):
        self.assertIn("https://fly.example.com", self.apply())
        installed = self.path.read_bytes()
        self.assertTrue(installed.startswith(ORIGINAL))
        self.assertNotIn(b"basic_auth", installed)
        self.assertNotIn(b"basicauth", installed)
        self.assertIn(b"reverse_proxy 127.0.0.1:8820", installed)
        self.assertIn(b"forward_auth @protected 127.0.0.1:8820", installed)
        for line in (
            "header_up Host 127.0.0.1:8820",
            "header_up X-HyperFly-Origin https://fly.example.com",
            "header_up X-HyperFly-Client {remote_host}",
            f'header_up Authorization "HyperFly admin:{HASH}"',
            "header_down -Authorization",
        ):
            self.assertEqual(installed.count(line.encode()), 2)
        self.cfg.password_hash = ""
        self.apply()
        self.assertEqual(self.path.read_bytes(), installed)
        self.assertEqual(self.commands.count(("systemctl", "reload")), 1)
        self.cfg.domain = "new.example.com"
        self.cfg.port = 8821
        self.apply()
        self.assertIn(HASH.encode(), self.path.read_bytes())
        self.assertIn(b"new.example.com", self.path.read_bytes())
        self.assertNotIn(b"fly.example.com", self.path.read_bytes())
        self.assertIn(b"127.0.0.1:8821", self.path.read_bytes())
        self.cfg.password_hash = HASH.replace("a", "b")
        self.apply()
        self.assertNotIn(HASH.encode(), self.path.read_bytes())
        self.assertIn(self.cfg.password_hash.encode(), self.path.read_bytes())
        self.cfg.domain = ""
        self.apply()
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.commands.clear()
        self.apply()
        self.assertEqual(self.commands, [])

    def test_only_the_login_ui_and_session_endpoints_skip_the_rollback_guard(self):
        lines = [line.strip() for line in domain._edit("", self.cfg).splitlines()]
        start = lines.index("@protected {")
        guard = lines.index("forward_auth @protected 127.0.0.1:8820 {")
        self.assertEqual(
            lines[start:guard],
            [
                "@protected {",
                "not {",
                "method GET",
                "path / /index.html /hyper-mark.svg /assets/* /fonts/* /api/session",
                "}",
                "not {",
                "method POST",
                "path /api/session/login /api/session/logout",
                "}",
                "}",
            ],
        )
        self.assertEqual(lines[guard + 1], "uri /api/session/check?")
        self.assertNotIn("header_up -Origin", lines)

    @staticmethod
    def legacy_site(directive, origin):
        return f"""
# BEGIN HyperFly Launcher /opt/hyper-fly
fly.example.com {{
    {directive} {{
        admin {HASH}
    }}
    reverse_proxy 127.0.0.1:8820 {{
        header_up Host 127.0.0.1:8820
        header_up {origin}
        header_up -Authorization
    }}
}}
# END HyperFly Launcher /opt/hyper-fly
""".encode()

    def test_basic_auth_sites_upgrade_without_a_reset_and_keep_adjacent_sites(self):
        suffix = b"other.example.net {\n    respond 404\n}\n"
        current = ORIGINAL + domain._edit("", self.cfg).encode() + suffix
        self.cfg.password_hash = ""
        for directive in ("basicauth", "basic_auth"):
            for origin in ("-Origin", "X-HyperFly-Origin https://fly.example.com"):
                with self.subTest(directive=directive, origin=origin):
                    legacy = self.legacy_site(directive, origin)
                    self.path.write_bytes(ORIGINAL + legacy + suffix)
                    self.apply()
                    self.assertEqual(self.path.read_bytes(), current)

    def test_manual_changes_to_basic_auth_block_abort_the_migration(self):
        manual = self.legacy_site("basic_auth", "X-HyperFly-Origin https://other.invalid")
        self.path.write_bytes(manual)
        with self.assertRaisesRegex(ValueError, "手动修改"):
            self.apply()
        self.assertEqual(self.path.read_bytes(), manual)

    def test_first_login_requires_a_password(self):
        self.cfg.password_hash = ""
        with self.assertRaisesRegex(ValueError, "密码"):
            self.apply()
        self.assertEqual(self.path.read_bytes(), ORIGINAL)

    def test_changed_user_requires_new_hash_and_leaves_previous_access_untouched(self):
        self.apply()
        installed = self.path.read_bytes()
        self.cfg.dash_user = "operator"
        self.cfg.password_hash = ""
        with self.assertRaisesRegex(ValueError, "变更 Dashboard 访问账号时请重新设置密码"):
            self.apply()
        self.assertEqual(self.path.read_bytes(), installed)
        self.assertEqual(self.commands.count(("systemctl", "reload")), 1)
        self.cfg.password_hash = HASH.replace("a", "b")
        self.apply()
        self.assertIn(f"HyperFly operator:{self.cfg.password_hash}", self.path.read_text())
        self.assertNotIn(HASH, self.path.read_text())

    def test_malformed_markers_domain_conflicts_and_manual_edits_are_not_overwritten(self):
        managed = domain._edit("", self.cfg)
        for source in (
            "https://FLY.example.com:443 {\n}",
            "*.example.com {\n}",
            managed + managed,
            managed.partition("# END")[0],
            managed.replace("header_up X-HyperFly-Origin", "another.example.com {}"),
            managed.replace(HASH, HASH.replace("a", "b"), 1),
            managed.replace("/api/session/check?", "/api/session"),
            managed.replace("path /api/session/login", "path /api/*"),
            managed.replace("forward_auth @protected", "forward_auth @public"),
            managed.replace("{remote_host}", "127.0.0.1"),
            managed.replace("/opt/hyper-fly", "/other"),
        ):
            self.path.write_text(source)
            with self.assertRaises(ValueError):
                self.apply()
            self.assertEqual(self.path.read_text(), source)
        self.assertNotIn(("systemctl", "reload"), self.commands)

    def test_validate_precedes_switch_and_reload_failure_reverts_and_reloads(self):
        self.validate = False
        with self.assertRaisesRegex(ValueError, "校验失败"):
            self.apply()
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.assertNotIn(("systemctl", "reload"), self.commands)
        self.validate = True
        self.reloads = [1, 0]
        with self.assertRaisesRegex(ValueError, "已还原"):
            self.apply()
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.assertEqual(self.commands.count(("systemctl", "reload")), 2)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_concurrent_edit_prevents_replacement(self):
        def concurrent(*cmd):
            if cmd[:2] == ("caddy", "validate"):
                self.path.write_bytes(b"independent change")
            return self.command(*cmd)

        with patch.object(domain, "_run", side_effect=concurrent):
            with self.assertRaisesRegex(ValueError, "其他进程"):
                self.apply()
        self.assertEqual(self.path.read_bytes(), b"independent change")
        self.assertNotIn(("systemctl", "reload"), self.commands)

    def test_no_domain_needs_no_caddy_and_missing_caddyfile_can_be_created(self):
        self.path.unlink()
        self.cfg.domain = ""
        self.assertIn("SSH", self.apply())
        self.assertFalse(self.path.exists())
        self.assertEqual(self.commands, [])
        self.cfg.domain = "fly.example.com"
        self.apply()
        self.assertIn("fly.example.com", self.path.read_text())
        self.cfg.domain = ""
        self.apply()
        self.assertEqual(self.path.read_bytes(), b"")

    def test_only_controlled_remote_messages_are_displayed(self):
        ex = Mock()
        cfg = DeployConfig.parse(dict(mode="vps", host="vps.example.com"))
        ex.run.return_value = ExecResult(1, "[HyperFly] 未能重载")
        with self.assertRaisesRegex(ValueError, "未能重载"):
            domain.apply(ex, cfg)
        ex.run.return_value = ExecResult(1, "unexpected traceback\n" + HASH)
        with self.assertRaisesRegex(ValueError, "^无法应用域名配置，请检查 VPS 和 Caddy 服务$"):
            domain.apply(ex, cfg)

    def test_ssh_upload_omits_password_and_other_target_fields(self):
        ex = Mock()
        ex.run.return_value = ExecResult(0, "已配置\n")
        cfg = DeployConfig.parse(
            dict(
                mode="vps",
                host="vps.example.com",
                domain="fly.example.com",
                password="ssh-demo-only",
                dash_password="dashboard-demo-only",
            )
        )
        bcrypt = Mock()
        bcrypt.hashpw.return_value = HASH.encode()
        with patch.dict("sys.modules", bcrypt=bcrypt):
            self.assertEqual(domain.apply(ex, cfg), "已配置")
        _, code, mode = ex.put_text.call_args.args
        compile(code, "helper.py", "exec")
        self.assertEqual(mode, 0o600)
        self.assertIn(HASH, code)
        self.assertNotIn(HASH, ex.run.call_args.args[0])
        for value in (cfg.password, cfg.dash_password, cfg.host):
            self.assertNotIn(value, repr(ex.mock_calls))
        ex.reset_mock()
        cfg.scope = "runtime"
        domain.apply(ex, cfg)
        self.assertFalse(ex.mock_calls)
