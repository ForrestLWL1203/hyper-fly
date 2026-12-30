"""One decision protocol and four offline provider envelopes."""

from copy import deepcopy
import json
import unittest

from fly.decision.wire import decode
from fly.models.adapters import build, parse, thinking_modes


MODELS = {
    "deepseek": "deepseek-flash",
    "qwen": "qwen3.8-flash",
    "gpt": "gpt-5.4-mini",
    "gemini": "gemini-3.6-flash",
}
MESSAGES = [
    dict(role="system", content="只回 JSON"),
    dict(role="user", content="本轮风格（参考）"),
    dict(role="user", content="id=123456abcdef"),
]
ITEM = dict(id="123456abcdef", actions=["WAIT", "OPEN"], held=False, default_minutes=5)
WAIT = dict(id=ITEM["id"], action="WAIT", why="还缺证据", review="检查深度")
OPEN = dict(
    id=ITEM["id"],
    action="OPEN",
    why="模拟入场",
    direction="SHORT",
    qty="0.1",
    limit_px="50000",
    execution="IOC",
    ttl_ms=5000,
    next_min=3,
    invalid_if="卖方撤离",
    plan=dict(allow_adverse_add=False, max_added_qty="0"),
)
COUNTS = dict(input_tokens=980, output_tokens=550, cache_hit_tokens=150, reasoning_tokens=420)


def reply(provider, decision=WAIT):
    text = json.dumps(decision, ensure_ascii=False)
    if provider == "gemini":
        return dict(
            candidates=[
                dict(
                    finishReason="STOP",
                    content=dict(
                        role="model",
                        parts=[
                            dict(
                                thought=True,
                                text="never-return-this",
                                thoughtSignature="never-return-this",
                            ),
                            dict(text=text[:12], thoughtSignature="never-return-this"),
                            dict(text=text[12:]),
                        ],
                    ),
                )
            ],
            usageMetadata=dict(
                promptTokenCount=980,
                candidatesTokenCount=130,
                thoughtsTokenCount=420,
                totalTokenCount=1530,
                cachedContentTokenCount=150,
            ),
        )
    usage = dict(
        prompt_tokens=980,
        completion_tokens=550,
        total_tokens=1530,
        completion_tokens_details=dict(reasoning_tokens=420),
        prompt_tokens_details=dict(cached_tokens=150),
    )
    if provider == "deepseek":
        usage.update(prompt_cache_hit_tokens=150, prompt_cache_miss_tokens=830)
    message = dict(role="assistant", content=text, reasoning_content="never-return-this")
    return dict(choices=[dict(index=0, finish_reason="stop", message=message)], usage=usage)


class AdapterRequests(unittest.TestCase):
    def test_only_the_expected_text_reaches_the_fixed_endpoint(self):
        before = deepcopy(MESSAGES)
        for provider, model in MODELS.items():
            with self.subTest(provider=provider):
                host, path, body = build(provider, model, "low", MESSAGES, 7777)
                if provider == "gemini":
                    self.assertEqual(host, "generativelanguage.googleapis.com")
                    self.assertEqual(path, "/v1beta/models/gemini-3.6-flash:generateContent")
                    self.assertEqual(
                        body["systemInstruction"], dict(parts=[dict(text=MESSAGES[0]["content"])])
                    )
                    self.assertEqual(
                        body["contents"],
                        [dict(role="user", parts=[dict(text=m["content"]) for m in MESSAGES[1:]])],
                    )
                    self.assertEqual(
                        body["generationConfig"],
                        dict(
                            maxOutputTokens=7777,
                            responseMimeType="application/json",
                            thinkingConfig=dict(thinkingLevel="LOW"),
                        ),
                    )
                    continue
                expected = {
                    "deepseek": ("api.deepseek.com", "/chat/completions"),
                    "gpt": ("api.openai.com", "/v1/chat/completions"),
                    "qwen": ("dashscope.aliyuncs.com", "/compatible-mode/v1/chat/completions"),
                }
                self.assertEqual((host, path), expected[provider])
                self.assertEqual(body["model"], model)
                instructions = dict(MESSAGES[0], role="developer" if provider == "gpt" else "system")
                self.assertEqual(body["messages"], [instructions, *MESSAGES[1:]])
                self.assertFalse(body["stream"])
                self.assertEqual(body["response_format"], {"type": "json_object"})
                self.assertEqual(body["reasoning_effort"], "low")
                limit = "max_tokens" if provider == "deepseek" else "max_completion_tokens"
                self.assertEqual(body[limit], 7777)
                if provider == "deepseek":
                    self.assertEqual(body["thinking"], {"type": "enabled"})
                if provider == "gpt":
                    self.assertIs(body["store"], False)
                body["messages"][1]["content"] = "changed"
        self.assertEqual(before, MESSAGES)

    def test_default_does_not_set_reasoning_and_no_silent_fallback(self):
        for provider, model in MODELS.items():
            self.assertIn("low", thinking_modes(provider))
            for mode in thinking_modes(provider):
                body = build(provider, model, mode, MESSAGES, 1024)[2]
                if mode == "default":
                    self.assertNotIn("thinking", str(body))
                    self.assertNotIn("reasoning_effort", body)
                elif mode in ("on", "off"):
                    if provider == "qwen":
                        self.assertIs(body["enable_thinking"], mode == "on")
                    elif provider == "gpt":
                        self.assertEqual(body["reasoning_effort"], "none")
                    else:
                        self.assertEqual(
                            body["thinking"]["type"], "enabled" if mode == "on" else "disabled"
                        )
            with self.assertRaisesRegex(ValueError, "^INVALID_THINKING$"):
                build(provider, model, "nonexistent", MESSAGES, 9000)

    def test_malformed_requests_never_return_user_fields_in_errors(self):
        cases = [
            ("other", "model", MESSAGES, 256),
            ("gemini", "abc?key=secret", MESSAGES, 256),
            ("gemini", "../x", MESSAGES, 256),
            ("deepseek", "model", [*MESSAGES, MESSAGES[0]], 256),
            ("deepseek", "model", [dict(MESSAGES[0], extra="secret"), *MESSAGES[1:]], 256),
            ("qwen", "model", MESSAGES, True),
            ("gpt", "model", MESSAGES, 0),
        ]
        for provider, model, messages, limit in cases:
            with self.assertRaisesRegex(ValueError, "^INVALID_[A-Z_]+$"):
                build(provider, model, "default", messages, limit)


class AdapterReplies(unittest.TestCase):
    def test_one_wire_contract_and_one_cost_for_all_providers(self):
        for provider in MODELS:
            for decision in (WAIT, OPEN):
                with self.subTest(provider=provider, action=decision["action"]):
                    envelope = reply(provider, decision)
                    before = deepcopy(envelope)
                    choice, usage = parse(provider, envelope)
                    self.assertEqual(usage, COUNTS)
                    self.assertNotIn("never-return-this", str((choice, usage)))
                    self.assertEqual(
                        decode(choice, ITEM), dict(decision, next_min=decision.get("next_min", 5))
                    )
                    self.assertEqual(before, envelope)
                    with self.assertRaisesRegex(ValueError, "WRONG_ID"):
                        decode(choice, dict(ITEM, id="fresh"))

    def test_truncated_and_empty_do_not_look_like_wait(self):
        for provider in MODELS:
            gemini = provider == "gemini"
            envelope = reply(provider)
            if gemini:
                envelope["candidates"][0]["finishReason"] = "MAX_TOKENS"
            else:
                envelope["choices"][0]["finish_reason"] = "length"
            choice, usage = parse(provider, envelope)
            self.assertEqual(usage, COUNTS)
            self.assertNotIn("WAIT", str(choice))
            with self.assertRaisesRegex(ValueError, "TRUNCATED"):
                decode(choice, ITEM)
            envelope = reply(provider)
            if gemini:
                del envelope["candidates"][0]["content"]["parts"][1:]
            else:
                envelope["choices"][0]["message"]["content"] = None
            choice, usage = parse(provider, envelope)
            self.assertEqual(usage, COUNTS)
            self.assertNotIn("never-return-this", str(choice))
            with self.assertRaisesRegex(ValueError, "EMPTY"):
                decode(choice, ITEM)

    def test_error_ambiguity_or_non_text_never_authorizes_a_decision(self):
        for provider in MODELS:
            gemini = provider == "gemini"
            rows = "candidates" if gemini else "choices"
            for field in ("error", "refusal", "tool_calls", "function_call"):
                for part in (
                    lambda d: d,
                    lambda d: d[rows][0],
                    lambda d: d[rows][0]["content" if gemini else "message"],
                ):
                    envelope = reply(provider)
                    part(envelope)[field] = "secret"
                    self.assertEqual(parse(provider, envelope), (None, COUNTS))
            for invalid in ([], [None], [dict(), dict()], "x"):
                envelope = reply(provider)
                envelope[rows] = invalid
                self.assertEqual(parse(provider, envelope), (None, COUNTS))
            mixed = reply(provider)
            mixed["choices" if gemini else "candidates"] = [{}]
            self.assertEqual(parse(provider, mixed), (None, COUNTS))
            envelope = reply(provider)
            envelope[rows][0]["finishReason" if gemini else "finish_reason"] = "unexpected"
            self.assertEqual(parse(provider, envelope), (None, COUNTS))
            self.assertEqual(parse(provider, None), (None, None))

    def test_gemini_blocked_or_mixed_content(self):
        for extra in (
            dict(functionCall={"name": "open"}),
            dict(thought="true", text="x"),
            dict(inlineData={}),
        ):
            envelope = reply("gemini")
            envelope["candidates"][0]["content"]["parts"].append(extra)
            self.assertEqual(parse("gemini", envelope), (None, COUNTS))
        envelope = reply("gemini")
        envelope["candidates"][0]["safetyRatings"] = [dict(blocked=True)]
        self.assertEqual(parse("gemini", envelope), (None, COUNTS))
        envelope = reply("gemini")
        envelope["promptFeedback"] = dict(blockReason="SAFETY")
        self.assertEqual(parse("gemini", envelope), (None, COUNTS))

    def test_invalid_usage_is_unknown_even_with_a_valid_reply(self):
        for provider in MODELS:
            envelope = reply(provider)
            key = "usageMetadata" if provider == "gemini" else "usage"
            invalid = (
                [
                    dict(totalTokenCount=1110),
                    dict(thoughtsTokenCount=True),
                    dict(candidatesTokenCount=-1),
                    dict(cachedContentTokenCount=981),
                    dict(toolUsePromptTokenCount=1),
                ]
                if provider == "gemini"
                else [
                    dict(total_tokens=False),
                    dict(prompt_tokens="980"),
                    dict(completion_tokens=-10),
                    dict(completion_tokens_details=dict(reasoning_tokens=551)),
                    dict(prompt_tokens_details=[]),
                    dict(prompt_cache_hit_tokens=151),
                    dict(prompt_cache_miss_tokens=900),
                ]
            )
            for patch in invalid:
                data = deepcopy(envelope)
                data[key].update(patch)
                self.assertIsNone(parse(provider, data)[1])
            del envelope[key]
            self.assertIsNone(parse(provider, envelope)[1])

    def test_missing_optional_counts_are_not_zero_and_deepseek_cache_is_reconciled(self):
        envelope = reply("deepseek")
        envelope["usage"] = dict(prompt_tokens=7, completion_tokens=2)
        usage = parse("deepseek", envelope)[1]
        self.assertEqual(
            usage, dict(input_tokens=7, output_tokens=2, cache_hit_tokens=None, reasoning_tokens=None)
        )
        envelope["usage"].update(prompt_cache_miss_tokens=0)
        self.assertEqual(parse("deepseek", envelope)[1]["cache_hit_tokens"], 7)
        envelope = reply("gemini")
        envelope["usageMetadata"] = dict(promptTokenCount=7, candidatesTokenCount=2, totalTokenCount=9)
        self.assertEqual(parse("gemini", envelope)[1], usage)
