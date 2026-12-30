"""In-memory HTTP with the real credential boundary and temporary deployment."""

from base64 import b64decode, b64encode
import json
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from Crypto.Cipher import PKCS1_OAEP
from Crypto.Hash import SHA256
from Crypto.PublicKey import RSA
from fly import control, deployed, model_access
from fly.dashboard import accounts, secrets
from fly.dashboard import __main__ as api
from fly.models.catalog import DEFAULT
from tests.test_dashboard_control import DashboardControl as _HTTP

ACCOUNT = "/api/account"
KEY = "/api/credential-wrap-key"
STATUS = "/api/status?view=account"
MAIN = "0x" + "1" * 40
AGENT = "0x" + "2" * 40
EXPIRY = 4000000000000
SAMPLE = "offline-test-key-XXXX"


class AccountAPI(TestCase):
    request = _HTTP.request

    @classmethod
    def setUpClass(cls):
        cls.wrapper = secrets.WrappingKey()
        cls.wrapper.public()

    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.base / "account"
        with patch.object(api, "ThreadingHTTPServer", return_value=SimpleNamespace()):
            self.server = api.create_server(self.root, control=True)
        self.server.server_port = 8820
        self.server.wrapper = self.wrapper
        self.probe = self.enterContext(patch.object(accounts, "probe_model"))
        self.agent = self.enterContext(patch.object(accounts, "verify_agent", return_value=EXPIRY))
        self.initial = self.request(path=ACCOUNT)
        self.assertEqual(self.initial["revision"], self.request(path=STATUS)["versions"]["account"])

    def form(self, action, secret=None, **params):
        data = dict(action=action, revision=self.request(path=ACCOUNT)["revision"], **params)
        if secret is not None:
            rsa = RSA.import_key(b64decode(self.request(path=KEY)["spki"]))
            key = os.urandom(32)
            wrapped = PKCS1_OAEP.new(rsa, hashAlgo=SHA256).encrypt(key)
            data["envelope"] = dict(
                secrets.encrypt(secret, key, data), wrapped=b64encode(wrapped).decode()
            )
        return data

    def save(self, action, secret=None, expected=200, **params):
        return self.request(self.form(action, secret, **params), path=ACCOUNT, expected=expected)

    @skipUnless(shutil.which("node"), "requires the Dashboard build toolchain")
    def test_web_crypto_to_http_credential_interoperability(self):
        # Execute the same Web Crypto module as the dashboard, with no network.
        js = """
        import {webcrypto} from 'node:crypto';
        import {sealCredential} from './src/sealCredential.js';
        import {readFileSync} from 'node:fs';
        const {publicKey,body}=JSON.parse(readFileSync(0,'utf8'));
        globalThis.isSecureContext=true;
        if(!globalThis.crypto)globalThis.crypto=webcrypto;
        globalThis.fetch=async url=>{
          if(url!=='/api/credential-wrap-key')throw Error();
          return {ok:true,json:async()=>publicKey};
        };
        const envelope=await sealCredential("synthetic-key-for-web-crypto",body);
        console.log(JSON.stringify({...body,envelope}));
        """
        body = self.form("saveKey", provider="gemini")
        bundle = {"publicKey": self.request(path=KEY), "body": body}
        encoded = subprocess.run(
            ["node", "--input-type=module", "-e", js],
            check=True,
            timeout=10,
            cwd=Path(__file__).resolve().parents[1] / "dashboard",
            input=json.dumps(bundle).encode(),
            capture_output=True,
        ).stdout
        self.assertNotIn(b"synthetic-key", encoded)
        result = self.request(encoded, path=ACCOUNT)
        self.assertTrue(result["models"]["gemini"]["verified"])
        self.assertEqual(self.probe.call_args.args[1], "synthetic-key-for-web-crypto")

    def test_private_routes_and_confirmations(self):
        self.assertEqual(self.initial.keys(), {"revision", "models", "active", "pending", "wallet"})
        self.assertEqual(self.initial["models"]["deepseek"], {"model": "deepseek-flash"})
        self.assertIsNone(self.initial["active"])
        self.assertIsNone(self.initial["pending"])
        self.assertFalse(self.root.exists())
        body = self.form("enable", provider="deepseek", confirmed=True)
        for headers in ({"X-HyperFly-Token": None}, {"Origin": "https://not-the-operator.invalid"}):
            self.request(body, path=ACCOUNT, headers=headers, expected=403)
        for extra in ({"confirmed": 1}, {"verified": True}, {"secret": SAMPLE}, {"provider": "fake"}):
            self.request(body | extra, path=ACCOUNT, expected=400)
        self.request(body, path=ACCOUNT, expected=422)
        self.request(path=ACCOUNT + "?provider=deepseek", expected=400)
        self.server.control_token = None
        for path in (KEY, ACCOUNT):
            self.request(path=path, expected=405)
        self.probe.assert_not_called()

    def test_real_loader_after_enable_and_replacement(self):
        config = self.base / "runtime.json"
        self.assertFalse(config.exists())
        result = self.save("saveKey", SAMPLE, provider="deepseek")
        self.probe.assert_called_once()
        self.assertEqual(self.probe.call_args.args[0].provider, "deepseek")
        self.assertEqual(self.probe.call_args.args[1], SAMPLE)
        self.assertTrue(result["models"]["deepseek"]["verified"])
        self.assertFalse(config.exists())
        self.assertNotIn(SAMPLE, json.dumps(result))
        self.assertEqual((self.base / "deepseek.key").stat().st_mode & 0o777, 0o600)
        ready = self.save("enable", provider="deepseek", confirmed=True)
        self.assertEqual(ready["pending"], "deepseek")
        self.assertIsNone(ready["active"])
        self.assertNotIn(SAMPLE, config.read_text())

        def inspect(*args, **kwargs):
            current = self.request(path=ACCOUNT)
            self.assertEqual(current["active"], "deepseek")
            self.assertIsNone(current["pending"])
            self.assertEqual(os.environ["DEEPSEEK_API_KEY"], SAMPLE)
            self.assertEqual(kwargs["profile"].model, current["models"]["deepseek"]["model"])
            ref = control.view(self.root)["model_ref"]
            self.assertNotIn(ref, json.dumps(self.request(path=STATUS)))
            self.assertNotIn(ref, json.dumps(current))
            pending = self.save("saveKey", SAMPLE + "2", provider="deepseek")
            self.assertEqual(pending["pending"], "deepseek")
            self.assertEqual(os.environ["DEEPSEEK_API_KEY"], SAMPLE)

        with patch.object(deployed, "_serve", side_effect=inspect):
            deployed.serve(self.root)
        with patch.object(deployed, "_serve", return_value=None):
            deployed.serve(self.root)
        self.assertIsNone(self.request(path=ACCOUNT)["pending"])

    def test_unverified_legacy_key_revision_and_model_change(self):
        config = self.base / "runtime.json"
        config.write_text(
            '{"mode":"api","provider":"gpt","strategy":"aggressive","config":"local.toml"}'
        )
        custom = self.base / "local.toml"
        custom.write_bytes(DEFAULT.read_bytes())
        key = self.base / "deepseek.key"
        model_access.write(key, SAMPLE)
        self.save("enable", provider="deepseek", confirmed=True, expected=422)
        self.save("verifyKey", provider="deepseek")
        self.save("enable", provider="deepseek", confirmed=True)
        self.assertEqual(
            json.loads(config.read_text()),
            dict(mode="api", provider="deepseek", strategy="aggressive", config="local.toml"),
        )
        custom.write_text(DEFAULT.read_text().replace("deepseek-flash", "different-model"))
        self.assertFalse(self.request(path=ACCOUNT)["models"]["deepseek"].get("verified"))
        with patch.object(deployed, "_serve", return_value=None) as standby:
            deployed.serve(self.root)
            self.assertIsNone(standby.call_args.kwargs["profile"])
            self.assertIsNone(standby.call_args.args[1].availability.ref)
        custom.write_bytes(DEFAULT.read_bytes())
        key.write_text(SAMPLE + "-other")
        self.assertFalse(self.request(path=ACCOUNT)["models"]["deepseek"].get("verified"))

    def test_failed_replacement_and_failed_recheck(self):
        original = self.save("saveKey", SAMPLE, provider="gemini")
        self.probe.side_effect = ValueError("PROBE_AUTH")
        self.save("saveKey", "bad-key", expected=422, provider="gemini")
        self.assertEqual(self.request(path=ACCOUNT), original)
        self.assertEqual((self.base / "gemini.key").read_text(), SAMPLE)
        self.save("verifyKey", expected=422, provider="gemini")
        self.assertFalse(self.request(path=ACCOUNT)["models"]["gemini"]["verified"])
        self.save("enable", expected=422, provider="gemini", confirmed=True)

    def test_envelope_binding_stale_writes_transient_errors_and_busy(self):
        body = self.form("saveKey", SAMPLE, provider="qwen")
        self.request(body | {"provider": "gpt"}, path=ACCOUNT, expected=422)
        self.request(body | {"envelope": dict(body["envelope"], iv="bad")}, path=ACCOUNT, expected=422)
        with self.server.account_guard:
            self.request(body, path=ACCOUNT, expected=429)
        self.probe.assert_not_called()
        self.probe.side_effect = RuntimeError(SAMPLE)
        with self.assertLogs("fly.dashboard", level="WARNING") as log:
            answer = self.request(body, path=ACCOUNT, expected=503)
        self.assertNotIn(SAMPLE, str(log.output) + repr(answer))
        self.assertFalse((self.base / "qwen.key").exists())
        self.probe.side_effect = lambda *_: model_access.write(
            self.base / "qwen.key", "newer-same-tail-XXXX"
        )
        self.request(body, path=ACCOUNT, expected=409)
        self.assertEqual((self.base / "qwen.key").read_text(), "newer-same-tail-XXXX")
        self.request(body, path=ACCOUNT, expected=409)
        self.assertEqual(self.probe.call_count, 2)

    def test_unified_wallet_secret_isolated_and_main_locked(self):
        secret = "b" * 64
        wallet = self.save("saveAgent", secret, main=MAIN, agent=AGENT)["wallet"]
        self.assertEqual(wallet, dict(main=MAIN, agent="0x2222…2222", verified=True, expires=EXPIRY))
        self.agent.assert_called_once_with(MAIN, AGENT, secret)
        for path in self.base.iterdir():
            if path.is_file():
                self.assertNotIn(secret.encode(), path.read_bytes())
                self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.assertEqual(self.save("verifyAgent")["wallet"], wallet)
        self.save("saveAgent", secret, main="0x" + "4" * 40, agent=AGENT, expected=422)
        self.agent.side_effect = ValueError("AGENT_NOT_AUTHORIZED")
        self.save("saveAgent", secret, main=MAIN, agent="0x" + "3" * 40, expected=422)
        self.assertEqual(self.request(path=ACCOUNT)["wallet"], wallet)
        self.save("verifyAgent", expected=422)
        self.assertFalse(self.request(path=ACCOUNT)["wallet"]["verified"])
        self.assertFalse((self.base / "runtime.json").exists())
        self.assertFalse(self.root.exists())
        self.probe.assert_not_called()

    def test_wallet_expiry_changes_the_status_and_snapshot(self):
        self.save("saveAgent", "a" * 64, main=MAIN, agent=AGENT)
        before = self.request(path=STATUS)["versions"]["account"]
        with patch.object(accounts, "_now", return_value=EXPIRY):
            row = self.request(path=ACCOUNT)
            self.assertNotEqual(before, row["revision"])
            self.assertFalse(row["wallet"]["verified"])
            self.assertEqual(row["revision"], self.request(path=STATUS)["versions"]["account"])

    def test_network_outage_does_not_invalidate_verified_key_or_approve_new_one(self):
        verified = self.save("saveKey", SAMPLE, provider="deepseek")
        self.probe.side_effect = ValueError("PROBE_TIMEOUT")
        self.save("verifyKey", provider="deepseek", expected=422)
        self.save("saveKey", SAMPLE, provider="qwen", expected=422)
        self.assertEqual(self.request(path=ACCOUNT), verified)
        self.save("enable", provider="qwen", confirmed=True, expected=422)

    def test_cancel_rejected_pending_before_engine_load(self):
        self.save("saveKey", SAMPLE, provider="gpt")
        self.save("enable", provider="gpt", confirmed=True)
        self.save("cancelEnable", confirmed=False, expected=400)
        restored = self.save("cancelEnable", confirmed=True)
        self.assertIsNone(restored["pending"])
        self.assertEqual(deployed._settings(self.root, None)[1], [])
        self.save("enable", provider="gpt", confirmed=True)
        with patch.object(deployed, "_serve", return_value=None):
            deployed.serve(self.root)
        self.save("saveKey", SAMPLE + "-new", provider="qwen")
        self.save("enable", provider="qwen", confirmed=True)
        self.probe.side_effect = ValueError("PROBE_AUTH")
        self.save("verifyKey", provider="qwen", expected=422)
        restored = self.save("cancelEnable", confirmed=True)
        self.assertIsNone(restored["pending"])
        self.assertEqual(restored["active"], "gpt")
        self.assertEqual(deployed._settings(self.root, None)[2], "gpt")
        self.save("cancelEnable", confirmed=True, expected=409)

    def test_key_rotation_interruption_preserves_old_verification(self):
        self.save("saveKey", SAMPLE, provider="gpt")
        self.save("enable", provider="gpt", confirmed=True)
        write = model_access.write

        def interrupted(path, value):
            if path.name == "gpt.key":
                raise OSError("simulated failure")
            write(path, value)

        with patch.object(model_access, "write", side_effect=interrupted):
            self.save("saveKey", SAMPLE + "-new", provider="gpt", expected=503)
        self.assertTrue(self.request(path=ACCOUNT)["models"]["gpt"]["verified"])
        with patch.object(deployed, "_serve", return_value=None):
            deployed.serve(self.root)
        model_access.proof_path(self.root, "gpt").unlink()
        with patch.object(deployed, "_serve", return_value=None) as standby:
            deployed.serve(self.root)
            self.assertIsNone(standby.call_args.kwargs["profile"])
            self.assertIsNone(standby.call_args.args[1].availability.ref)
        self.assertNotIn("verified", self.request(path=ACCOUNT)["models"]["gpt"])

    def test_no_dashboard_downgrade_or_credential_leak_in_sse(self):
        result = self.save("saveKey", SAMPLE, provider="qwen")
        status = self.request(path=STATUS)
        self.assertEqual(status["versions"], {"account": result["revision"]})
        self.assertNotIn("XXXX", json.dumps(status))
        self.assertNotIn("models", status)
        self.assertNotIn("wallet", status)
        self.assertNotIn("account", self.request(path="/api/status?view=settings")["versions"])

    def test_symlinks_are_not_read_or_replaced(self):
        outside = self.base / "other"
        model_access.write(outside, SAMPLE)
        (self.base / "gpt.key").symlink_to(outside)
        self.request(path=ACCOUNT, expected=503)
        self.assertEqual(outside.read_text(), SAMPLE)


del _HTTP
