"""Versionable text model settings. Keys, endpoints and spending authority stay outside TOML."""

from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
import re
import tomllib

from fly.credentials import KEYS as KEYS
from fly.model import check, integer
from fly.precision import decimal
from .adapters import thinking_modes

DEFAULT = Path(__file__).with_name("catalog.toml")
_CST = timezone(timedelta(hours=8))
_KNOWN = {
    "deepseek": {"deepseek-flash"},
    "qwen": {"qwen3.8-flash"},
    "gpt": {"gpt-5.4-mini", "gpt-5.4-mini-2026-03-17"},
    "gemini": {"gemini-3.6-flash"},
}


@dataclass(frozen=True)
class Rates:
    input: str
    cached: str
    output: str

    @classmethod
    def read(cls, data):
        check(isinstance(data, dict) and data.keys() == {"input", "cached", "output"}, "INVALID_RATES")
        check(all(isinstance(s, str) and not s.startswith("-") for s in data.values()), "INVALID_RATES")
        check(
            decimal(data["output"]) > 0
            and 0 <= decimal(data["cached"]) <= decimal(data["input"])
            and decimal(data["input"]) > 0,
            "INVALID_RATES",
        )
        return cls(**data)


def _peak(instant):
    local = instant.astimezone(_CST)
    # No external calendar. Statutory holidays falling on weekdays may overstate cost.
    return local.weekday() < 5 and (9 <= local.hour < 12 or 14 <= local.hour < 18)


@dataclass(frozen=True)
class Profile:
    provider: str
    model: str
    thinking: str
    timeout_ms: int
    min_output_tokens: int
    context_tokens: int
    output_tokens: int
    currency: str
    rates: Rates
    off_peak: Rates | None = None
    effective_utc: datetime | None = None
    new_rates: Rates | None = None
    review_thinking: str = "auto"
    supported_thinking: tuple[str, ...] | None = None

    @property
    def modes(self):
        if self.supported_thinking is not None:
            return self.supported_thinking
        return thinking_modes(self.provider) if self.model in _KNOWN[self.provider] else ("default",)

    @property
    def review_mode(self):
        if self.review_thinking != "auto":
            return self.review_thinking
        if self.provider == "deepseek" and self.model == "deepseek-flash" and "max" in self.modes:
            return "max"
        # Only climb within the selected model's ladder. Do not translate high
        # to xhigh or off to minimal across vendors.
        ladder = [k for k in ("minimal", "low", "medium", "high", "xhigh", "max") if k in self.modes]
        if self.thinking in ladder:
            return ladder[min(ladder.index(self.thinking) + 1, len(ladder) - 1)]
        if self.thinking == "off" and "low" in ladder:
            return "low"
        return "on" if self.thinking == "off" and "on" in self.modes else self.thinking

    def with_modes(self, *, thinking=None, review_thinking=None):
        decision = self.thinking if thinking is None else thinking
        review = self.review_thinking if review_thinking is None else review_thinking
        check(decision in self.modes and (review == "auto" or review in self.modes), "INVALID_THINKING")
        return replace(self, thinking=decision, review_thinking=review)

    @property
    def tolerance(self):
        # DashScope documents an up-to-10-token difference from max_completion_tokens.
        return 10 if self.provider == "qwen" else 0

    def prices(self, now_ms):
        start = datetime.fromtimestamp(integer(now_ms) // 1000, UTC)
        end = start + timedelta(milliseconds=self.timeout_ms + 1000)
        if self.new_rates and end >= self.effective_utc:
            return self.new_rates
        if self.off_peak and not (_peak(start) or _peak(end)):
            return self.off_peak
        return self.rates

    def describe(self, now_ms):
        return dict(
            provider=self.provider,
            model=self.model,
            thinking=self.thinking,
            thinking_modes=self.modes,
            review_thinking=self.review_mode,
            thinking_adjustable=len(self.modes) > 1,
            key_env=KEYS[self.provider],
            timeout_ms=self.timeout_ms,
            context_tokens=self.context_tokens,
            output_tokens=self.output_tokens,
            min_output_tokens=self.min_output_tokens,
            currency=self.currency,
            per_million=asdict(self.prices(now_ms)),
        )


def _profile(name, row, timeout, floor):
    required = {"model", "thinking", "context_tokens", "output_tokens", "currency", "rates"}
    optional = {"off_peak"} if name == "deepseek" else {"effective_utc", "new_rates"}
    check(
        isinstance(row, dict)
        and (row.keys() - {"review_thinking", "supported_thinking"}) in (required, required | optional),
        "INVALID_PROFILE",
    )
    check(
        type(row["model"]) is str
        and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", row["model"])
        and not re.search(r"sk-[\w-]{12,}|AIza[\w-]{20,}", row["model"], re.I),
        "INVALID_MODEL",
    )
    check(row["thinking"] in thinking_modes(name), "INVALID_THINKING")
    check(row.get("review_thinking", "auto") in ("auto", *thinking_modes(name)), "INVALID_THINKING")
    if "supported_thinking" in row:
        requested = row["supported_thinking"]
        check(
            type(requested) is list and all(k in thinking_modes(name) for k in requested),
            "INVALID_THINKING",
        )
        row["supported_thinking"] = tuple(
            k for k in thinking_modes(name) if k == "default" or k in requested
        )
    elif row["model"] not in _KNOWN[name]:
        # Changing only the model id must not copy a vendor sibling's API options.
        row.update(thinking="default", review_thinking="auto")
    check(row["currency"] in ("USD", "CNY"), "INVALID_CURRENCY")
    check(
        floor <= integer(row["output_tokens"]) <= integer(row["context_tokens"]), "INVALID_TOKEN_LIMITS"
    )
    for field in ("rates", "off_peak", "new_rates"):
        if field in row:
            row[field] = Rates.read(row[field])
    if "effective_utc" in row:
        when = row["effective_utc"]
        check(isinstance(when, datetime) and when.tzinfo == UTC, "INVALID_EFFECTIVE_TIME")
    profile = Profile(provider=name, timeout_ms=timeout, min_output_tokens=floor, **row)
    check(floor + profile.tolerance <= profile.output_tokens, "INVALID_TOKEN_LIMITS")
    return profile.with_modes()


def load(path=DEFAULT):
    try:
        cfg = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (ValueError, RecursionError):
        raise ValueError("INVALID_CATALOG") from None
    check(
        cfg.keys() == (KEYS.keys() | {"selected", "timeout_ms", "min_output_tokens"}), "INVALID_CATALOG"
    )
    check(isinstance(cfg["selected"], str) and cfg["selected"] in KEYS, "INVALID_PROVIDER")
    timeout = integer(cfg["timeout_ms"], minimum=1)
    check(timeout <= 300000, "INVALID_TIMEOUT")
    floor = integer(cfg["min_output_tokens"], minimum=1)
    return cfg["selected"], {k: _profile(k, cfg[k], timeout, floor) for k in KEYS}
