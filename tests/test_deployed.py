"""Single-account service entry and compatibility with the read-only HTTP endpoint."""

from contextlib import redirect_stderr
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fly import deployed, control
from fly.dashboard import __main__ as dashboard
from fly.models.catalog import DEFAULT
from fly.runtime import __main__ as cli


class Runtime(TestCase):
    def setUp(self):
        self.run = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.run / "account"
        self.argv = ["--root", str(self.root)]
        self.config = self.run / "runtime.json"
        self.err = self.enterContext(redirect_stderr(StringIO()))

    def test_no_market_calls_before_first_command(self):
        from threading import Event

        stop = Event()
        stop.set()
        with (
            patch.object(cli, "collect") as feed,
            patch("fly.models.transport.post") as post,
        ):
            deployed.serve(self.root, stop)
            feed.assert_not_called()
            post.assert_not_called()
        self.assertFalse(self.root.exists())
        self.assertFalse(control.view(self.root)["online"])

    def test_missing_root_and_paid_mode_never_pass_credentials_as_arguments(self):
        self.config.write_text(
            '{"mode":"api","provider":"deepseek","config":"local.toml","strategy":"aggressive"}'
        )
        key = self.run / "deepseek.key"
        key.write_text("offline-placeholder\n")
        key.chmod(0o600)
        (self.run / "local.toml").write_bytes(DEFAULT.read_bytes())

        def inspect(root, mailbox, strategy, options, shutdown, *, profile, exit_only):
            self.assertEqual(root, self.root)
            self.assertEqual(strategy, "aggressive")
            self.assertNotIn("offline-placeholder", repr(options))
            self.assertEqual(profile.provider, "deepseek")
            self.assertFalse(exit_only)
            self.assertEqual(os.environ["DEEPSEEK_API_KEY"], "offline-placeholder")
            self.assertNotIn("offline-placeholder", repr(control.view(self.root)))

        with (
            patch.dict(os.environ, {"DEEPSEEK_API_KEY": "original"}),
            patch.object(deployed, "_serve", side_effect=inspect) as run,
        ):
            self.assertEqual(deployed.main(self.argv), 0)
            self.assertEqual(os.environ["DEEPSEEK_API_KEY"], "original")
            key.chmod(0o644)
            self.assertEqual(deployed.main(self.argv), 1)
            key.unlink()
            key.symlink_to(self.config)
            self.assertEqual(deployed.main(self.argv), 1)
            run.assert_called_once()
        self.assertNotIn("offline-placeholder", self.err.getvalue())

    def test_bad_config_lost_api_settings_or_unknown_directory_never_reinitialize(self):
        self.root.mkdir()
        existing = self.root / "existing"
        existing.write_text("existing")
        with patch.object(deployed, "_serve") as run:
            self.assertEqual(deployed.main(self.argv), 1)
            self.assertEqual(existing.read_text(), "existing")
            existing.unlink()
            for config in (
                "{}",
                '{"mode":"mock","mode":"mock"}',
                '{"mode":"api","provider":"bad"}',
                '{"mode":"api","provider":"gpt","config":"../else.toml"}',
                '{"mode":"mock","private-value":"private-value"}',
                '{"mode":"mock","strategy":"both"}',
            ):
                self.config.write_text(config)
                self.assertEqual(deployed.main(self.argv), 1)
            run.assert_not_called()
            self.assertNotIn("private-value", self.err.getvalue())
            self.config.unlink()
            (self.root / "costs.sqlite").touch()
            with self.assertRaises(ValueError):
                deployed._settings(self.root, "conservative")
            self.config.write_text('{"mode":"mock","strategy":"aggressive"}')
            self.assertEqual(deployed._settings(self.root, "conservative")[0], "conservative")


class Dashboard(TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory()))
        self.web = base / "web"
        (self.web / "assets").mkdir(parents=True)
        (self.web / "fonts").mkdir()
        (self.web / "index.html").write_bytes(b"home")
        (self.web / "hyper-mark.svg").write_bytes(b"logo")
        (self.web / "assets" / "main.js").write_bytes(b"script")
        (self.web / "assets" / "main.css").write_bytes(b"style")
        (self.web / "fonts" / "font.woff2").write_bytes(b"font")
        (self.web / "assets" / "internal.js.map").write_bytes(b"private")
        (base / "runtime.json").write_bytes(b"private")
        with patch.object(dashboard, "ThreadingHTTPServer", return_value=SimpleNamespace()):
            self.server = dashboard.create_server(base / "paired", static=self.web)
        self.server.server_port = 8820

    def request(self, path, header=""):
        raw = f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:8820\r\n{header}\r\n\r\n".encode()
        data = BytesIO()
        sock = SimpleNamespace(
            makefile=lambda *a: BytesIO(raw),
            sendall=data.write,
            settimeout=lambda _: None,
        )
        dashboard._Handler(sock, ("127.0.0.1", 1234), self.server)
        headers, body = data.getvalue().split(b"\r\n\r\n", 1)
        return int(headers.split()[1]), headers, body

    def test_static_manifest_and_api_before_first_start(self):
        for path, expected in (
            ("/", b"home"),
            ("/hyper-mark.svg", b"logo"),
            ("/assets/main.js", b"script"),
            ("/assets/main.css", b"style"),
            ("/fonts/font.woff2", b"font"),
        ):
            status, headers, body = self.request(path)
            self.assertEqual((status, body), (200, expected))
            self.assertIn(b"frame-ancestors 'none'", headers)
        status, _, body = self.request("/api/dashboard")
        self.assertEqual((status, json.loads(body)), (404, {"error": "NO_ACCOUNT"}))
        self.assertFalse(self.server.root.exists())

    def test_static_manifest_rejects_escapes_and_origins(self):
        for path in (
            "/../runtime.json",
            "/%2e%2e/runtime.json",
            "/assets/internal.js.map",
        ):
            self.assertEqual(self.request(path)[0], 404)
        self.assertEqual(self.request("/", "Origin: https://evil.invalid")[0], 403)
        (self.web / "assets" / "link.js").symlink_to(self.web.parent / "runtime.json")
        with self.assertRaises(ValueError):
            dashboard._static_files(self.web)

    def test_launcher_link_can_open_the_ui_but_cannot_read_account_data(self):
        for site in ("same-site", "cross-site"):
            origin = f"Sec-Fetch-Site: {site}"
            nav = origin + "\r\nSec-Fetch-Mode: navigate\r\nSec-Fetch-Dest: document"
            self.assertEqual(self.request("/", nav)[0], 200)
            self.assertEqual(self.request("/", origin)[0], 403)
            self.assertEqual(self.request("/api/dashboard", nav)[0], 403)
