"""Offline attribution of text sizes. No provider call, token cap or billing estimate."""

from .prompt import _instructions, render
from fly.market.model import canonical


def measure(frozen, count, *, reply=None, usage=None):
    """Measure each section alone. Only the three whole messages sum to body_tokens.

    A tokenizer may merge across line boundaries. Provider templates, caching
    and undisclosed reasoning cannot be inferred from these local text counts.
    """
    frame = frozen.facts
    item = render(frozen, count=count)
    ledger = frame["ledger"]
    lines = ledger["lines"]
    n = ledger.get("order_line_count", len(frame["order_ids"]))
    counts = item["local_tokens"]
    usage = usage or {}
    output, reasoning = usage.get("output_tokens"), usage.get("reasoning_tokens")
    return dict(
        input_text=item["body_tokens"],
        system=counts["system"], root=counts["style"], dynamic=counts["dynamic"],
        protocol=count(_instructions(frame)), market=count("\n".join(frame["market"])),
        orders=count("\n".join(lines[1:1 + n])),
        changes=count("\n".join(ledger["changes"])),
        reply_text=count(canonical(reply)) if reply is not None else None,
        provider_input=usage.get("input_tokens"), provider_output=output,
        reasoning=reasoning,
        non_reasoning=output - reasoning if output is not None and reasoning is not None else None,
    )
