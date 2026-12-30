"""Provider-specific decision and review options, without a network transport."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fly.models.adapters import build
from fly.models.budget import Budget
from fly.models.catalog import DEFAULT, KEYS, load
from fly.runtime.switch import SwitchFile
from tests.market.test_paper import T
from tests.test_model_adapters import MESSAGES, MODELS


class ReviewModeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.config = root / "catalog.toml"
        self.config.write_text(DEFAULT.read_text())
        self.path = root / "change.json"
        db = root / "costs.sqlite"
        self.costs = self.enterContext(Budget(db))
        self.switch = SwitchFile(self.path, config=self.config, db=db, budget_id=self.costs.identity)
        self.revision = 0
        self.enterContext(patch("os.environ", {key: "offline-" + name for name, key in KEYS.items()}))
        self.post = self.enterContext(
            patch("fly.models.transport.post", side_effect=AssertionError("unexpected API request"))
        )

    def tearDown(self):
        self.post.assert_not_called()
        self.assertEqual(self.costs.summary()["days"], {})

    def configure(self, provider, **changes):
        # Keep the actual presets and price tables, changing only the fields under test.
        lines = []
        active = False
        for line in DEFAULT.read_text().splitlines():
            if line.startswith("["):
                active = line == f"[{provider}]"
            if active and line.partition("=")[0].strip() in changes:
                continue
            lines.append(line)
            if line == f"[{provider}]":
                lines.extend(f"{key} = {json.dumps(value)}" for key, value in changes.items())
        self.config.write_text("\n".join(lines))

    def select(self, provider, **changes):
        row = dict(
            session="offline",
            revision=self.revision + 1,
            provider=provider,
            daily_limit="1",
            call_limit="0.05",
        )
        self.path.write_text(json.dumps(row | changes))
        self.path.chmod(0o600)
        choice = self.switch._selection("offline", self.revision, T)
        self.assertEqual(choice.revision, self.revision + 1)
        self.revision = choice.revision
        self.assertEqual(choice.profile.provider, provider)
        return choice.profile

    def test_packaged_profiles_generate_the_correct_two_message_review(self):
        _, catalog = load()
        for provider, model in MODELS.items():
            with self.subTest(provider=provider):
                p = catalog[provider]
                expected = "high" if provider == "deepseek" else "medium"
                self.assertEqual((p.model, p.thinking, p.review_mode), (model, "low", expected))
                self.assertEqual(p.describe(T)["review_thinking"], expected)
                for review, mode in ((False, p.thinking), (True, p.review_mode)):
                    messages = MESSAGES[:2] if review else MESSAGES
                    _, _, body = build(provider, model, mode, messages, 4096, review=review)
                    if provider == "gemini":
                        self.assertEqual(len(body["contents"][0]["parts"]), len(messages) - 1)
                        self.assertEqual(
                            body["generationConfig"]["thinkingConfig"], {"thinkingLevel": mode.upper()}
                        )
                        self.assertNotIn("reasoning_effort", body)
                    else:
                        self.assertEqual(body["reasoning_effort"], mode)
                        self.assertEqual(len(body["messages"]), len(messages))
                        first = "developer" if provider == "gpt" else "system"
                        self.assertEqual(body["messages"][0]["role"], first)
                        if provider == "deepseek":
                            self.assertEqual(body["thinking"], {"type": "enabled"})
                        else:
                            self.assertNotIn("thinking", body)

    def test_auto_never_downgrades_the_highest_supported_decision_mode(self):
        for provider, top in (
            ("deepseek", "max"),
            ("qwen", "xhigh"),
            ("gpt", "xhigh"),
            ("gemini", "high"),
        ):
            with self.subTest(provider=provider):
                p = self.select(provider, thinking=top, review_thinking="auto")
                self.assertEqual((p.thinking, p.review_mode), (top, top))

    def test_switch_resolves_each_provider_against_its_own_catalog(self):
        first = self.select("deepseek", thinking="max", review_thinking="high")
        self.assertEqual((first.thinking, first.review_mode), ("max", "high"))
        qwen = self.select("qwen", thinking="off", review_thinking="xhigh")
        self.assertEqual((qwen.thinking, qwen.review_mode), ("off", "xhigh"))
        self.assertFalse(build("qwen", qwen.model, qwen.thinking, MESSAGES, 4096)[2]["enable_thinking"])
        gemini = self.select("gemini")
        self.assertEqual((gemini.thinking, gemini.review_mode), ("low", "medium"))
        gpt = self.select("gpt", review_thinking="high")
        self.assertEqual((gpt.thinking, gpt.review_mode), ("low", "high"))
        back = self.select("deepseek")
        self.assertEqual((back.thinking, back.review_mode), ("low", "high"))
        self.assertEqual(first.thinking, "max")

    def test_custom_model_name_alone_does_not_inherit_sibling_options(self):
        for provider in MODELS:
            with self.subTest(provider=provider):
                self.configure(provider, model="custom-model")
                p = self.select(provider)
                self.assertEqual((p.thinking, p.review_mode), ("default", "default"))
                self.assertFalse(p.describe(T)["thinking_adjustable"])
                self.assertEqual(tuple(p.describe(T)["thinking_modes"]), ("default",))
                body = build(provider, p.model, p.review_mode, MESSAGES[:2], 4096, review=True)[2]
                self.assertNotIn("thinkingConfig", body.get("generationConfig", {}))
                self.assertFalse({"thinking", "reasoning_effort", "enable_thinking"} & body.keys())
                with self.assertRaisesRegex(ValueError, "INVALID_THINKING"):
                    p.with_modes(thinking="low")
                with self.assertRaisesRegex(ValueError, "INVALID_THINKING"):
                    self.select(provider, review_thinking="low")

    def test_declared_subset_includes_default_and_limits_hot_overrides(self):
        self.configure(
            "gpt", model="custom-gpt", supported_thinking=["low", "medium"], review_thinking="auto"
        )
        p = self.select("gpt")
        self.assertEqual(p.modes, ("default", "low", "medium"))
        self.assertEqual((p.thinking, p.review_mode), ("low", "medium"))
        self.assertEqual(self.select("gpt", thinking="medium").review_mode, "medium")
        self.assertEqual(self.select("gpt", review_thinking="default").review_mode, "default")
        with self.assertRaisesRegex(ValueError, "INVALID_THINKING"):
            self.select("gpt", thinking="high")
        with self.assertRaisesRegex(ValueError, "INVALID_THINKING"):
            self.select("gpt", review_thinking="high")
        self.configure("gpt", review_thinking="xhigh")
        self.assertEqual(self.select("gpt").review_mode, "xhigh")
        self.assertEqual(self.select("gpt", review_thinking="auto").review_mode, "medium")

    def test_invalid_capability_or_mode_is_rejected_before_a_request(self):
        for fields in (
            dict(supported_thinking="low"),
            dict(supported_thinking=["low", "max"]),
            dict(supported_thinking=["medium"], thinking="low"),
            dict(supported_thinking=["low"], review_thinking="medium"),
            dict(review_thinking="max"),
            dict(review_thinking=False),
        ):
            self.configure("gpt", **fields)
            with self.subTest(catalog=fields), self.assertRaises(ValueError):
                load(self.config)
        self.config.write_text(DEFAULT.read_text())
        for provider, fields in (
            ("deepseek", dict(thinking="medium")),
            ("qwen", dict(review_thinking="high")),
            ("gemini", dict(thinking="xhigh")),
            ("gpt", dict(review_thinking="max")),
            ("gpt", dict(thinking=None)),
            ("gpt", dict(review_thinking=None)),
            ("gpt", dict(supported_thinking=["low"])),
        ):
            with self.subTest(provider=provider, switch=fields), self.assertRaises(ValueError):
                self.select(provider, **fields)
