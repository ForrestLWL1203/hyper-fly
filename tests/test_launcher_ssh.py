"""First-use host trust in a disposable Launcher. No SSH or network needed."""

from base64 import b64encode
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from fly.launcher import views
from fly.launcher.core import ssh, targets
from fly.launcher.core.model import DeployConfig


class LauncherSSHTest(TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(targets, "DATA", Path(root)))
        self.auth = Mock()
        self.key = Mock()
        self.key.get_name.return_value = "ssh-ed25519"
        self.key.asbytes.return_value = b"first-public-key"
        self.key.get_base64.side_effect = lambda: b64encode(self.key.asbytes()).decode()
        client = Mock()
        client.get_transport.return_value.get_remote_server_key.return_value = self.key

        def simulate(host, **kwargs):
            policy = client.set_missing_host_key_policy.call_args.args[0]
            policy.missing_host_key(client, host, self.key)
            self.auth()

        client.connect.side_effect = simulate
        shim = SimpleNamespace(MissingHostKeyPolicy=object, SSHClient=lambda: client)
        self.enterContext(patch.dict("sys.modules", paramiko=shim))

    def config(self, port=22):
        return DeployConfig.parse(dict(mode="vps", host="vps.invalid", ssh_port=port))

    def test_auto_remember_and_reject_change_before_auth_across_form_requests(self):
        first = self.config()
        with ssh.connect(first):
            pass
        record = targets.host_file(first)
        self.assertTrue(record.read_text().startswith("vps.invalid ssh-ed25519 "))
        self.assertEqual(record.stat().st_mode & 0o077, 0)
        before = record.read_bytes()
        with ssh.connect(self.config()):
            pass
        self.key.asbytes.return_value = b"other"
        with self.assertRaisesRegex(ValueError, "主机密钥已变更"):
            ssh.connect(self.config())
        self.assertEqual(self.auth.call_count, 2)
        self.assertEqual(record.read_bytes(), before)

    def test_failed_auth_cannot_pin_a_server(self):
        cfg = self.config()
        self.auth.side_effect = OSError("failure")
        with self.assertRaisesRegex(ValueError, "SSH 连接失败"):
            ssh.connect(cfg)
        self.assertFalse(targets.host_file(cfg).exists())
        self.assertEqual(cfg.host_fingerprint, "")

    def test_port_scoping_and_saved_pins_stay_off_the_browser(self):
        cfg = self.config(2222)
        with ssh.connect(cfg):
            pass
        self.assertTrue(targets.host_file(cfg).read_text().startswith("[vps.invalid]:2222 "))
        self.assertFalse(targets.host_file(self.config()).exists())
        targets.save(cfg)
        saved = targets.get(cfg.id)
        self.assertTrue(saved["host_fingerprint"].startswith("SHA256:"))
        self.assertNotIn("host_fingerprint", views.target(saved))
        # Simulate an older Launcher target with only a stored fingerprint.
        targets.host_file(cfg).unlink()
        self.key.asbytes.return_value = b"other"
        with self.assertRaisesRegex(ValueError, "主机密钥已变更"):
            ssh.connect(self.config(2222))
        self.auth.assert_called_once()

    def test_preconfigured_pin_still_checked_on_first_connection(self):
        cfg = self.config()
        cfg.host_fingerprint = "SHA256:" + "A" * 43
        with self.assertRaisesRegex(ValueError, "主机密钥已变更"):
            ssh.connect(cfg)
        self.auth.assert_not_called()
        self.assertFalse(targets.host_file(cfg).exists())
