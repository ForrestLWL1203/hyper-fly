"""Explicit one-shot paid probe for at most two inspected paper prompts.

Send only messages to the fixed official origin. No redirects, automatic
retries, account credentials in files, trading hooks or reasoning text logs.
"""

import argparse
from datetime import UTC, datetime
from decimal import Decimal

from fly.decision.response import inspect_reply, output_limit
import getpass
from hashlib import sha256
import http.client
import json
from pathlib import Path
import sys
from time import monotonic


def sample(path):
    item = json.loads(path.read_text(encoding="utf-8"))
    messages = item["messages"]
    raw = json.dumps(messages, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    if (
        item["blocked"]
        or item["schema"] != "decision.1"
        or sha256(raw.encode()).hexdigest() != item["message_hash"]
        or [m["role"] for m in messages] != ["system", "user", "user"]
        or len(raw.encode("utf-8")) > 16000
    ):
        raise ValueError("Unexpected or blocked sample")
    return item


def measure(item, mode, key, limit):
    body = dict(
        model="deepseek-flash",
        messages=item["messages"],
        stream=False,
        response_format={"type": "json_object"},
        thinking={"type": "disabled" if mode == "off" else "enabled"},
    )
    if limit is not None:
        body["max_tokens"] = limit
    if mode == "low":
        body["reasoning_effort"] = "low"
    conn = http.client.HTTPSConnection("api.deepseek.com", timeout=45)
    try:
        timestamp = datetime.now(UTC).isoformat(timespec="seconds")
        start = monotonic()
        conn.request(
            "POST",
            "/chat/completions",
            json.dumps(body, ensure_ascii=False).encode(),
            {"Content-Type": "application/json", "Authorization": "Bearer " + key},
        )
        res = conn.getresponse()
        if res.status != 200:
            raise SystemExit(f"DeepSeek HTTP {res.status}. Stopped without retry.")
        data = json.loads(res.read(1_000_000))
        elapsed = round((monotonic() - start) * 1000)
    finally:
        conn.close()
    choice, usage = data["choices"][0], data["usage"]
    metrics = {
        k: usage.get(k)
        for k in (
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "prompt_cache_hit_tokens",
            "prompt_cache_miss_tokens",
        )
    }
    metrics["reasoning_tokens"] = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
    # Never retain reasoning_content, untrusted free text, headers or key.
    status, obj = inspect_reply(item, choice)
    obj = obj or {}
    action = obj.get("action")
    minutes = obj.get("next_min")
    lengths = {k: len(obj[k]) for k in ("why", "review", "invalid_if") if isinstance(obj.get(k), str)}
    return dict(
        id=item["id"],
        message_hash=item["message_hash"],
        time_utc=timestamp,
        max_tokens=limit,
        model=data.get("model"),
        thinking=mode,
        latency_ms=elapsed,
        usage=metrics,
        finish=choice["finish_reason"],
        validation=status,
        text_lengths=lengths,
        action=action if action in item["actions"] else None,
        next_min=minutes if type(minutes) is int else None,
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("samples", nargs="+", type=Path)
    modes_group = p.add_mutually_exclusive_group()
    modes_group.add_argument("--compare-low", action="store_true")
    modes_group.add_argument("--off", action="store_true")
    p.add_argument("--max-tokens", type=int, help="optional explicit cap for reproduction only")
    p.add_argument("--repeat-low", type=int, default=1, choices=range(1, 6))
    p.add_argument("--budget-yuan", type=Decimal, help="total test budget at conservative peak prices")
    args = p.parse_args()
    if len(args.samples) > 2 or not sys.stdin.isatty():
        p.error("Use a private terminal with one or two files")
    items = [sample(path) for path in args.samples]
    if args.max_tokens is not None and not 1 <= args.max_tokens <= 393216:
        p.error("Invalid cap")
    remaining = args.budget_yuan
    if remaining is not None and (
        not remaining.is_finite() or remaining <= 0 or not all(i["body_tokens"] for i in items)
    ):
        p.error("Budget requires a positive amount and tokenized samples")
    modes = ["off"] if args.off else (["off"] if args.compare_low else []) + ["low"] * args.repeat_low
    key = getpass.getpass(
        f"{len(items) * len(modes)} calls to api.deepseek.com. DeepSeek key (hidden): "
    ).strip()
    if not key.isascii() or not key.isprintable() or not key:
        p.error("Invalid key")
    for mode in modes:
        for item in items:
            try:
                limit = args.max_tokens
                if remaining is not None:
                    available = output_limit(
                        item["body_tokens"] + 64,
                        context_tokens=1_000_000,
                        output_tokens=393216,
                        remaining=remaining,
                        input_per_million=Decimal("2"),
                        output_per_million=Decimal("8"),
                    )
                    if not available:
                        raise SystemExit("Budget exhausted")
                    limit = min(limit or (8192 if mode == "off" else 65536), available)
                result = measure(item, mode, key, limit)
                if remaining is not None:
                    u = result["usage"]
                    remaining -= (
                        Decimal(2 * u["prompt_tokens"] + 8 * u["completion_tokens"]) / 1_000_000
                    )
            except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TypeError):
                raise SystemExit("Transport or response error. No automatic retry.") from None
            print(json.dumps(result, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
