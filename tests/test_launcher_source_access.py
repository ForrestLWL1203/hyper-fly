"""Private-source publication without touching GitHub, a VPS or real keys."""

import base64
import hashlib
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from fly.launcher.core import source_access as source
from fly.launcher.core.model import DeployConfig
from fly.launcher.core.ssh import ExecResult


PUBLIC = "ssh-ed25519 " + base64.b64encode(
    b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + bytes(range(32))
).decode()
SHA = "abcdef0123" * 4
OK = ExecResult(0, "")


def fake(*results):
    ex = Mock()
    ex.run.side_effect = results
    return ex


class SourceAccessTests(TestCase):
    def setUp(self):
        self.cfg = DeployConfig.parse(dict(mode="vps", host="example.invalid"))

    def test_pin_and_public_projection(self):
        pin = base64.b64decode(source._HOST.split()[2])
        digest = base64.b64encode(hashlib.sha256(pin).digest()).decode().rstrip("=")
        self.assertEqual(digest, "+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU")
        self.assertTrue(source.is_public_key(PUBLIC))
        self.assertTrue(source.is_public_key(source._HOST.split(" ", 1)[1]))
        for value in (None, "", PUBLIC + " extra", PUBLIC + "\n", PUBLIC[:-1], "ssh-ed25519 " + "A"*68):
            self.assertFalse(source.is_public_key(value))
        self.assertEqual(source.KEY_URL, "https://github.com/ForrestLWL1203/hyper-fly/settings/keys")

    def test_generate_and_reuse_on_target_with_a_stub_keygen(self):
        with TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            root = home / ".ssh/hyper-fly"
            stub = home / "ssh-keygen"
            stub.write_text(
                "#!/bin/sh\nset -eu\nwhile test \"$1\" != -f; do shift; done\n"
                "test ! -f \"$2\"\nprintf unused > \"$2\"\n"
                f"printf '%s\\n' '{PUBLIC} hyper-fly' > \"$2.pub\"\n"
            )
            stub.chmod(0o700)

            def run(mode):
                return subprocess.run(
                    [sys.executable, "-IB", "-c", source._KEY_SCRIPT, str(root),
                     source._HOST, mode, source._PUBLIC],
                    env={"PATH": str(home)}, text=True, capture_output=True, timeout=10,
                )

            self.assertNotEqual(run("audit").returncode, 0)
            self.assertFalse((home / ".ssh").exists())
            self.assertEqual(run("prepare").stdout.strip(), PUBLIC)
            stub.unlink()
            self.assertEqual(run("prepare").stdout.strip(), PUBLIC)
            self.assertEqual(run("audit").stdout.strip(), PUBLIC)
            key = root / "id_ed25519"
            key.chmod(0o644)
            self.assertNotEqual(run("prepare").returncode, 0)
            key.chmod(0o600)
            known = root / "known_hosts"
            known.write_text("foreign")
            self.assertNotEqual(run("audit").returncode, 0)
            known.unlink()
            known.symlink_to(key)
            self.assertNotEqual(run("prepare").returncode, 0)
            self.assertTrue(known.is_symlink())

    def test_audit_and_failed_authorization_keep_only_public_material(self):
        error = ExecResult(1, "untrusted stderr")
        ex = fake(error)
        ok, reason, pub = source.audit(ex, self.cfg)
        self.assertFalse(ok)
        self.assertNotIn(error.out, reason)
        self.assertEqual(pub, "")
        self.assertEqual(ex.run.call_count, 1)
        for status, expected in ((error, False), (OK, True)):
            ex = fake(ExecResult(0, PUBLIC + "\n"), status)
            ok, detail, pub = source.audit(ex, self.cfg)
            self.assertIs(ok, expected)
            self.assertEqual(pub, PUBLIC)
            self.assertNotIn(error.out, detail)
            cmd = ex.run.call_args.args[0]
            for part in (
                "ls-remote --exit-code git@github.com:ForrestLWL1203/hyper-fly.git refs/heads/main",
                "env -i", "GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=/dev/null",
                "-F /dev/null", "IdentityAgent=none", "IdentitiesOnly=yes",
                "StrictHostKeyChecking=yes", "UserKnownHostsFile=/root/.ssh/hyper-fly/known_hosts",
            ):
                self.assertIn(part, cmd)

    def test_no_local_or_malformed_key(self):
        ex = fake(ExecResult(0, "noise\n" + PUBLIC))
        with self.assertRaises(ValueError):
            source.ensure_key(ex, DeployConfig())
        ex.run.assert_not_called()
        with self.assertRaises(ValueError):
            source.ensure_key(ex, self.cfg)
        ex.put_bytes.assert_not_called()

    def test_one_fetch_clean_checkout_and_cleanup_after_build_failure(self):
        ex = fake(ExecResult(0, PUBLIC), OK, ExecResult(0, SHA + "\n"), OK)
        log = []
        with self.assertRaisesRegex(RuntimeError, "build"):
            with source.checkout(ex, self.cfg, log.append) as (path, sha):
                self.assertRegex(path, r"^/root/\.hyper-fly-src-[a-f0-9]{32}$")
                self.assertEqual(sha, SHA)
                raise RuntimeError("build")
        self.assertIn(SHA[:12], log[0])
        commands = [call.args[0] for call in ex.run.call_args_list]
        self.assertEqual(sum("clone -q" in line for line in commands), 1)
        fetch = shlex.split(commands[-2])[-1]
        self.assertIn(f"--branch main git@github.com:ForrestLWL1203/hyper-fly.git {path}", fetch)
        self.assertIn("refs/heads/main", fetch)
        self.assertLess(fetch.index("git ls-tree"), fetch.index("checkout -q HEAD"))
        self.assertIn('shutil.rmtree(".git")', fetch)
        self.assertIn(path, commands[-1])
        self.assertNotIn(self.cfg.app_dir, "\n".join(commands))
        subprocess.run(["/bin/sh", "-n", "-c", fetch], check=True)

    def test_never_clean_foreign_path_or_return_partial_snapshot(self):
        for response in (ExecResult(0, "../other"), ExecResult(1, SHA)):
            ex = fake(ExecResult(0, PUBLIC), OK, response, OK)
            with self.assertRaises(ValueError):
                with source.checkout(ex, self.cfg, lambda _: None):
                    self.fail("unsafe checkout")
            self.assertEqual(ex.run.call_count, 4)
            self.assertNotIn(response.out, ex.run.call_args.args[0])
        ex = fake(ExecResult(0, PUBLIC), ExecResult(1, "already exists"))
        with self.assertRaises(ValueError):
            with source.checkout(ex, self.cfg, lambda _: None):
                self.fail("not our directory")
        self.assertEqual(ex.run.call_count, 2)
