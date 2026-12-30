"""Offline account verification. No test here should contact a provider."""

from dataclasses import replace
import json
import os
import traceback
import unittest
from unittest.mock import patch

from fly.dashboard.model_probe import probe_model
from fly.models.catalog import KEYS, load
from tests.test_model_adapters import reply


class ModelProbeTests(unittest.TestCase):
    def setUp(self):
        self.profiles = load()[1]
        self.profile = self.profiles["gpt"]
        self.key = "mock-probe-only"
        self.post = self.enterContext(patch("fly.models.transport.post"))

    def error(self, code, *, profile=None, key=None):
        try:
            probe_model(profile or self.profile, key if key is not None else self.key)
        except ValueError as exc:
            self.assertEqual(str(exc), code)
            self.assertIsNone(exc.__context__)
            self.assertNotIn(self.key, traceback.format_exc())
        else:
            self.fail("probe unexpectedly succeeded")

    def test_four_adapters_bind_only_the_selected_model_and_explicit_key(self):
        env = {var: "mock-do-not-use" for var in KEYS.values()}
        with patch.dict(os.environ, env):
            for name, profile in self.profiles.items():
                with self.subTest(provider=name):
                    self.post.reset_mock()
                    self.post.return_value = "OK", reply(name, {"ok": True})
                    self.assertIsNone(probe_model(profile, self.key))
                    self.post.assert_called_once()
                    provider, (_, path, body), key, timeout = self.post.call_args.args
                    self.assertEqual((provider, key, timeout), (name, self.key, 15_000))
                    self.assertNotIn(self.key, json.dumps(body))
                    self.assertNotIn("mock-do-not-use", json.dumps(body))
                    self.assertEqual({var: os.environ[var] for var in env}, env)
                    if name == "gemini":
                        self.assertEqual(path, f"/v1beta/models/{profile.model}:generateContent")
                        limit = body["generationConfig"]["maxOutputTokens"]
                        prompts = [body["systemInstruction"], *body["contents"]]
                        texts = [msg["parts"][0]["text"] for msg in prompts]
                    else:
                        self.assertEqual(body["model"], profile.model)
                        limit = body.get("max_completion_tokens", body.get("max_tokens"))
                        texts = [msg["content"] for msg in body["messages"]]
                    self.assertEqual(limit + profile.tolerance, 512)
                    self.assertEqual(
                        texts, ["Reply only with a JSON object.", 'Return exactly {"ok":true}.']
                    )

    def test_custom_profile_per_call_limits_and_model_are_preserved(self):
        profile = replace(self.profile, model="custom-id", timeout_ms=4500, output_tokens=330)
        self.post.return_value = "OK", reply("gpt", {"ok": True})
        probe_model(profile, self.key)
        _, (_, _, body), _, timeout = self.post.call_args.args
        self.assertEqual((timeout, body["max_completion_tokens"], body["model"]), (4500, 330, "custom-id"))

    def test_invalid_inputs_never_reach_transport(self):
        for key in ("", "two words", "x\nheader", "含汉字", "x" * 16385, b"invalid"):
            self.error("PROBE_AUTH", key=key)
        self.error("PROBE_MODEL", profile=replace(self.profile, model="other/host"))
        self.error("PROBE_MODEL", profile=replace(self.profile, provider="other"))
        self.post.assert_not_called()

    def test_transport_failures_are_bounded_sanitized_and_not_retried(self):
        for status, expected in [
            ("AUTH_ERROR", "PROBE_AUTH"),
            ("RATE_LIMITED", "PROBE_LIMIT"),
            ("REPLY_TIMEOUT", "PROBE_TIMEOUT"),
            ("SERVER_ERROR", "PROBE_NETWORK"),
            ("TRANSPORT_ERROR", "PROBE_NETWORK"),
            ("HTTP_REDIRECT", "PROBE_NETWORK"),
            ("API_ERROR", "PROBE_MODEL"),
            ("INVALID_RESPONSE", "PROBE_REPLY"),
            (self.key, "PROBE_REPLY"),
        ]:
            self.post.reset_mock()
            self.post.return_value = status, {"error": self.key}
            self.error(expected)
            self.post.assert_called_once()
        self.post.side_effect = OSError(self.key)
        self.error("PROBE_NETWORK")

    def test_http_success_is_insufficient(self):
        truncated = reply("gpt", {"ok": True})
        truncated["choices"][0]["finish_reason"] = "length"
        unmetered = reply("gpt", {"ok": True})
        del unmetered["usage"]
        refused = reply("gpt", {"ok": True})
        refused["choices"][0]["message"]["refusal"] = self.key
        for envelope in (truncated, unmetered, refused, None, {"error": self.key}):
            self.post.return_value = "OK", envelope
            self.error("PROBE_REPLY")
        for raw in ("", self.key, "{}", '{"ok":1}', '{"ok":false,"ok":true}', '{"ok":true,"x":1}'):
            envelope = reply("gpt")
            envelope["choices"][0]["message"]["content"] = raw
            self.post.return_value = "OK", envelope
            self.error("PROBE_REPLY")
