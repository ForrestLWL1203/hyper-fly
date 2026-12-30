"""A deterministic local model substitute. Nothing here knows a provider URL or key."""

from dataclasses import dataclass
from pathlib import Path

from fly.model import Event, check, integer, keys
from fly.precision import decimal
from fly.replay import load_json
from .context import Texts
from .limits import Limits


def _model(value):
    check(value in ("mock", "deepseek", "qwen", "gpt", "gemini"), "INVALID_MODEL")
    return value


def _fee(value):
    check(isinstance(value, str) and not value.startswith("-"), "INVALID_COST")
    return decimal(value, "INVALID_COST")


def _answer(row, limited):
    keys(row, "kind delay_ms", "reply choice error maximum actual usage")
    integer(row["delay_ms"], minimum=1)
    check(sum(k in row for k in ("reply", "choice", "error")) == 1, "ONE_ANSWER_REQUIRED")
    if "error" in row:
        check(row["error"] == "TRANSPORT_ERROR", "INVALID_ERROR")
    if "usage" in row:
        usage = row["usage"]
        keys(usage, "input_tokens output_tokens", "cache_hit_tokens reasoning_tokens")
        for value in usage.values():
            integer(value)
        check(
            usage.get("cache_hit_tokens", 0) <= usage["input_tokens"]
            and usage.get("reasoning_tokens", 0) <= usage["output_tokens"],
            "INVALID_USAGE",
        )
    maximum = _fee(row.get("maximum", "0"))
    check(not limited or maximum > 0, "MISSING_RESERVATION")
    if "actual" in row:
        check(_fee(row["actual"]) <= maximum, "COST_EXCEEDS_RESERVATION")


@dataclass
class Scenario:
    initial: Event
    model: str
    limits: Limits
    lead_ms: int
    answers: list
    switches: dict

    @classmethod
    def read(cls, path, start, texts):
        with Path(path).open(encoding="utf-8") as src:
            rows = [load_json(line) for line in src if line.strip()]
        check(len(rows) >= 2, "SESSION_REQUIRED")
        first, settings = rows[:2]
        keys(first, "kind payload")
        keys(settings, "kind", "model daily_limit max_retries retry_ms lead_ms")
        check(first["kind"] == "Init" and settings["kind"] == "Session", "SESSION_REQUIRED")
        payload = first["payload"]
        check(
            isinstance(payload, dict) and payload.setdefault("execution_version", 2) == 2,
            "PROTOCOL_VERSION",
        )
        initial = Event.parse(
            dict(kind="Init", event_id="paper-init", seq=1, recv_ms=start, payload=payload)
        )
        limits = Limits(
            **{k: settings[k] for k in ("daily_limit", "max_retries", "retry_ms") if k in settings}
        )
        answers, switches = [], {}
        for row in rows[2:]:
            check(isinstance(row, dict), "INVALID_FIXTURE")
            if row.get("kind") == "Switch":
                keys(row, "kind offset_ms", "model style")
                at = integer(start + integer(row["offset_ms"], minimum=1))
                check(at not in switches and ("model" in row or "style" in row), "INVALID_SWITCH")
                if "model" in row:
                    _model(row["model"])
                if "style" in row:
                    check(type(row["style"]) is str, "INVALID_STYLE")
                    Texts(texts.system, row["style"])
                switches[at] = row
            else:
                check(row.get("kind") == "Answer", "ANSWER_REQUIRED")
                _answer(row, limits.daily_limit is not None)
                answers.append(row)
        return cls(
            initial,
            _model(settings.get("model", "mock")),
            limits,
            integer(settings.get("lead_ms", 300000)),
            answers,
            dict(sorted(switches.items())),
        )
