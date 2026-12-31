"""Canonical BTC market observations. All money/quantity fields are decimal strings."""

from dataclasses import asdict, dataclass
from decimal import Decimal
from hashlib import sha256
import json

from fly.matching import make_book
from fly.model import check, identifier, integer, keys
from fly.precision import decimal, positive


VENUES = ("hl", "binance")
SYMBOLS = {"hl": "BTC", "binance": "BTCUSDT"}
STREAMS = ("book", "trade", "context", "oi", "history", "settlement")
WINDOWS = (10, 60, 300, 900, 3600)
SCHEMA = "market.1"
FRAME_TIMEOUT = 15  # Seconds without a frame on the shared public socket.


def fmt(x):
    if x is None:
        return None
    return format(x, "f")


def rounded(n, places=6):
    return fmt(round(n, places)) if n is not None else None


def change(n, ref):
    return (n / ref - 1) * 100 if ref and n is not None else None


def canonical(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
        default=encode_number,
    )


def encode_number(value):
    if isinstance(value, Decimal) and value.is_finite():
        return fmt(value)
    raise TypeError("INVALID_MARKET_VALUE")


def digest(value):
    return sha256(canonical(value).encode()).hexdigest()


@dataclass(frozen=True)
class Policy:
    """Initial observation parameters for replay calibration. No trading permissions."""

    # Archive-only compatibility marker, not an execution or runtime setting.
    legacy_flow = False
    book_ms: int = 5000
    trade_ms: int = 5000
    context_ms: int = 15000
    oi_ms: int = 120000
    max_skew_ms: int = 1000
    pair_skew_ms: int = 1500
    jump_10s_bps: str = "50"
    jump_1m_bps: str = "100"
    trend_1h_bps: str = "75"
    trend_4h_bps: str = "150"
    trend_efficiency: str = "0.25"
    depth_loss_pct: str = "70"
    volume_multiple: str = "4"
    flow_imbalance_pct: str = "80"
    oi_5m_bps: str = "150"
    venue_spread_bps: str = "50"

    def __post_init__(self):
        for name, value in asdict(self).items():
            if name.endswith("_ms"):
                integer(value, minimum=1)
                check(value <= 3600000, "POLICY_TIME_OUT_OF_RANGE")
            else:
                check(isinstance(value, str), "POLICY_DECIMAL_STRING")
                positive(value)
        check(
            decimal(self.trend_efficiency) <= 1
            and decimal(self.depth_loss_pct) <= 100
            and decimal(self.flow_imbalance_pct) <= 100,
            "POLICY_OUT_OF_RANGE",
        )

    @classmethod
    def parse(cls, options):
        keys(options, "", " ".join(cls.__annotations__))
        return cls(**options)


def validate(row):
    keys(row, "venue kind recv_ms payload", "seq exchange_ms")
    kind, p, v = row["kind"], row["payload"], row["venue"]
    now = integer(row["recv_ms"])
    if "seq" in row:
        integer(row["seq"], minimum=1)
    ts = row.get("exchange_ms")
    if ts is not None:
        integer(ts)
    check(isinstance(p, dict), "BAD_PAYLOAD")
    if kind in ("clock", "watch"):
        check(v == "system" and ts is None, "BAD_SYSTEM_SOURCE")
        if kind == "clock":
            keys(p)
        else:
            from .reviews import validate_watch

            validate_watch(p, now)
        return
    check(v in VENUES, "BAD_VENUE")
    if kind == "book":
        keys(p, "book_id bids asks")
        check(ts is not None, "MISSING_BOOK_TIME")
        for side in ("bids", "asks"):
            levels = p[side]
            check(type(levels) is list and 0 < len(levels) <= 1000, "INVALID_DEPTH")
            check(
                all(
                    type(level) is list and len(level) == 2 and all(isinstance(x, str) for x in level)
                    for level in levels
                ),
                "INVALID_LEVEL",
            )
        return make_book(p["book_id"], p["bids"], p["asks"])
    if kind == "trade":
        keys(p, "tid side px qty")
        check(ts is not None and p["side"] in ("BUY", "SELL"), "INVALID_TRADE")
        identifier(p["tid"])
        positive(p["px"])
        positive(p["qty"])
    elif kind == "context":
        keys(p, "", "mark index oi funding next_funding_ms")
        check(p, "EMPTY_CONTEXT")
        for name, x in p.items():
            if name == "next_funding_ms":
                integer(x)
            elif name == "funding":
                decimal(x)
            elif name == "oi":
                check(decimal(x) >= 0, "NEGATIVE_OI")
            else:
                positive(x)
    elif kind == "gap":
        keys(p, "stream active reason")
        check(p["stream"] in STREAMS + ("all",) and type(p["active"]) is bool, "INVALID_GAP")
        check(isinstance(p["reason"], str) and 0 < len(p["reason"]) <= 320, "BAD_REASON")
    elif kind == "seed":
        from .candles import validate_seed

        validate_seed(p, now)
    elif kind == "settlement":
        keys(p, "settlement_ms oracle_px rate", "index_observed_ms")
        if "index_observed_ms" in p:
            check(
                0 <= integer(p["settlement_ms"]) - integer(p["index_observed_ms"]) <= 10000,
                "BAD_INDEX_SAMPLE",
            )
        check(v == "hl" and integer(p["settlement_ms"]) <= now, "INVALID_SETTLEMENT")
        positive(p["oracle_px"])
        decimal(p["rate"])
    else:
        raise ValueError("INVALID_MARKET_EVENT")
