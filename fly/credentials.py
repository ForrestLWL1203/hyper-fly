"""Keep provider credentials out of public data collectors' child processes."""

import os


KEYS = dict(
    deepseek="DEEPSEEK_API_KEY", qwen="DASHSCOPE_API_KEY", gpt="OPENAI_API_KEY", gemini="GEMINI_API_KEY"
)


def public_environment():
    env = os.environ.copy()
    for name in KEYS.values():
        env.pop(name, None)
    return env
