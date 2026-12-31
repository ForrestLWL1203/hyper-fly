"""Text-only model envelopes. No transport, credentials, retries or order authority."""

import re

from fly.model import check, integer


_CHAT = {
    "deepseek": ("api.deepseek.com", "/chat/completions"),
    "qwen": ("dashscope.aliyuncs.com", "/compatible-mode/v1/chat/completions"),
    "gpt": ("api.openai.com", "/v1/chat/completions"),
}
_THINKING = {
    "deepseek": ("default", "off", "on", "low", "high", "max"),
    "qwen": ("default", "off", "on", "low", "medium", "xhigh"),
    "gpt": ("default", "off", "low", "medium", "high", "xhigh"),
    "gemini": ("default", "minimal", "low", "medium", "high"),
}


def thinking_modes(provider: str) -> tuple[str, ...]:
    check(type(provider) is str and provider in _THINKING, "INVALID_PROVIDER")
    return _THINKING[provider]


def build(
    provider: str, model: str, thinking: str, messages: list, limit: int, *, review=False
) -> tuple[str, str, dict]:
    """Two messages for review, three for trading. The limit includes reasoning."""
    check(
        type(model) is str and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", model), "INVALID_MODEL"
    )
    check(thinking in thinking_modes(provider), "INVALID_THINKING")
    integer(limit, minimum=1)
    roles = ("system", "user") if review else ("system", "user", "user")
    check(type(messages) is list and len(messages) == len(roles), "INVALID_MESSAGES")
    for row, role in zip(messages, roles):
        check(
            type(row) is dict
            and row.keys() == {"role", "content"}
            and row["role"] == role
            and type(row["content"]) is str
            and row["content"].strip(),
            "INVALID_MESSAGES",
        )
    if provider == "gemini":
        generation = dict(maxOutputTokens=limit, responseMimeType="application/json")
        if thinking != "default":
            generation["thinkingConfig"] = dict(thinkingLevel=thinking.upper())
        body = dict(
            systemInstruction=dict(parts=[dict(text=messages[0]["content"])]),
            contents=[dict(role="user", parts=[dict(text=m["content"]) for m in messages[1:]])],
            generationConfig=generation,
        )
        return "generativelanguage.googleapis.com", f"/v1beta/models/{model}:generateContent", body

    body = dict(
        model=model,
        messages=[dict(m) for m in messages],
        stream=False,
        response_format=dict(type="json_object"),
    )
    if provider == "deepseek":
        body["max_tokens"] = limit
        if thinking != "default":
            body["thinking"] = dict(type="disabled" if thinking == "off" else "enabled")
    else:
        # DashScope's max_tokens can cap only visible output. Its newer
        # max_completion_tokens and GPT's equivalent cap both parts together.
        body["max_completion_tokens"] = limit
        if provider == "qwen" and thinking in ("off", "on"):
            body["enable_thinking"] = thinking == "on"
        if provider == "gpt":
            # Current OpenAI reasoning models take app instructions as a
            # developer message. The two data messages stay unprivileged.
            body["messages"][0]["role"] = "developer"
            body["store"] = False
            if thinking == "off":
                body["reasoning_effort"] = "none"
    if thinking not in ("default", "on", "off"):
        body["reasoning_effort"] = thinking
    return (*_CHAT[provider], body)


def _optional(data, field):
    value = data.get(field)
    return None if value is None else integer(value)


def _detail(data, key, field):
    details = data.get(key)
    check(details is None or type(details) is dict, "INVALID_USAGE")
    return _optional(details or {}, field)


def _usage(data, gemini):
    """Return the billable output once. Reasoning and cache are subset counts."""
    row = data.get("usageMetadata" if gemini else "usage")
    check(type(row) is dict, "INVALID_USAGE")
    if gemini:
        prompt = integer(row.get("promptTokenCount"), minimum=1)
        cached = _optional(row, "cachedContentTokenCount")
        thinking = _optional(row, "thoughtsTokenCount")
        output = integer(row.get("candidatesTokenCount")) + (thinking or 0)
        check(integer(row.get("toolUsePromptTokenCount", 0)) == 0, "INVALID_USAGE")
        total = row.get("totalTokenCount", prompt + output)
    else:
        prompt = integer(row.get("prompt_tokens"), minimum=1)
        output = integer(row.get("completion_tokens"))
        total = row.get("total_tokens", prompt + output)
        thinking = _detail(row, "completion_tokens_details", "reasoning_tokens")
        cached = _detail(row, "prompt_tokens_details", "cached_tokens")
        # DeepSeek can give both a cache breakdown and the common detail field.
        hit = _optional(row, "prompt_cache_hit_tokens")
        miss = _optional(row, "prompt_cache_miss_tokens")
        for other in (hit, None if miss is None else prompt - miss):
            if other is not None:
                check(cached is None or other == cached, "INVALID_USAGE")
                cached = other
    check(integer(total) == prompt + output, "INVALID_USAGE")
    check(cached is None or 0 <= cached <= prompt, "INVALID_USAGE")
    check(thinking is None or thinking <= output, "INVALID_USAGE")
    return dict(
        input_tokens=prompt, output_tokens=output, cache_hit_tokens=cached, reasoning_tokens=thinking
    )


_NON_TEXT = (
    "error",
    "errors",
    "refusal",
    "tool",
    "tool_call",
    "tool_calls",
    "tool_call_id",
    "function",
    "function_call",
    "functionCall",
    "functionResponse",
    "executableCode",
    "codeExecutionResult",
    "audio",
    "search_results",
)


def _plain(row):
    return type(row) is dict and all(row.get(key) is None for key in _NON_TEXT)


def _gemini_text(candidate):
    content = candidate.get("content", {})
    check(_plain(content) and content.get("role", "model") == "model", "INVALID_MESSAGE")
    parts = content.get("parts", [])
    check(type(parts) is list, "INVALID_MESSAGE")
    visible = []
    for part in parts:
        check(
            type(part) is dict and part.keys() <= {"text", "thought", "thoughtSignature"},
            "INVALID_MESSAGE",
        )
        hidden = part.get("thought", False)
        text = part.get("text", "")
        check(type(hidden) is bool and type(text) is str, "INVALID_MESSAGE")
        if not hidden:
            visible.append(text)
    return "".join(visible)


def _choice(data, gemini):
    check(_plain(data), "INVALID_MESSAGE")
    check(("choices" if gemini else "candidates") not in data, "INVALID_MESSAGE")
    rows = data.get("candidates" if gemini else "choices")
    check(type(rows) is list and len(rows) == 1, "INVALID_MESSAGE")
    candidate = rows[0]
    check(_plain(candidate) and integer(candidate.get("index", 0)) == 0, "INVALID_MESSAGE")
    if gemini:
        feedback = data.get("promptFeedback", {})
        check(_plain(feedback) and not feedback.get("blockReason"), "INVALID_MESSAGE")
        for block in (feedback, candidate):
            ratings = block.get("safetyRatings", [])
            check(
                type(ratings) is list and all(_plain(r) and not r.get("blocked") for r in ratings),
                "INVALID_MESSAGE",
            )
        finish = candidate.get("finishReason")
        check(finish in ("STOP", "MAX_TOKENS"), "INVALID_MESSAGE")
        reason = "stop" if finish == "STOP" else "length"
        text = _gemini_text(candidate)
    else:
        reason = candidate.get("finish_reason")
        check(reason in ("stop", "length"), "INVALID_MESSAGE")
        msg = candidate.get("message")
        check(_plain(msg) and msg.get("role", "assistant") == "assistant", "INVALID_MESSAGE")
        # No reasoning_content, server IDs or unknown provider fields cross the boundary.
        text = msg.get("content")
        if text is None:
            text = ""
        check(type(text) is str, "INVALID_MESSAGE")
    check(not re.search(r"[\ud800-\udfff]", text), "INVALID_MESSAGE")
    return dict(
        finish_reason=reason, message=dict(role="assistant", content=text if reason == "stop" else "")
    )


def empty_code(provider, data):
    """Classify a validated but blank completion without retaining any model text."""
    if provider == "gemini":
        return "EMPTY_VISIBLE_PARTS"
    message = data["choices"][0]["message"]
    if "content" not in message:
        return "EMPTY_MISSING_CONTENT"
    text = message["content"]
    if text is None:
        return "EMPTY_NULL"
    if not text:
        return "EMPTY_STRING"
    return "EMPTY_SPACES" if not text.strip(" ") else "EMPTY_WHITESPACE"


def parse(provider: str, data: dict) -> tuple[dict | None, dict | None]:
    """Keep valid metering even on failed generations. The v2 gate still checks every decision."""
    thinking_modes(provider)
    if type(data) is not dict:
        return None, None
    gemini = provider == "gemini"
    try:
        usage = _usage(data, gemini)
    except ValueError:
        usage = None
    try:
        choice = _choice(data, gemini)
    except ValueError:
        choice = None
    # The bill cannot attribute every output token to reasoning if the same
    # envelope delivered visible text. Preserve valid reasoning-only bills
    # on empty replies, but do not admit an order with contradictory usage.
    if choice and choice["message"]["content"].strip() and usage:
        if usage["output_tokens"] == (usage["reasoning_tokens"] or 0):
            usage = None
    return choice, usage
