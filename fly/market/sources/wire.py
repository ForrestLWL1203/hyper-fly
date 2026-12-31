"""Only primitive, validated BTC values cross into the market journal."""

from decimal import Decimal
import json
import re
import subprocess
from urllib.parse import parse_qsl, urlsplit

from fly.credentials import public_environment
from fly.model import check, integer
from fly.precision import ZERO, decimal
from fly.replay import load_json


def packet(raw):
    data = load_json(raw)
    check(isinstance(data, dict), "EXPECTED_OBJECT")
    return data


def stamp(value):
    return integer(value, minimum=1)


def amount(value, *, signed=False, zero=False):
    check(isinstance(value, str), "EXPECTED_DECIMAL_STRING")
    num = decimal(value)
    check(signed or num > ZERO or (zero and not num), "INVALID_MARKET_VALUE")
    return num


def plain(value: Decimal):
    if not value:
        return "0"
    s = format(value, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def price(value):
    return plain(amount(value))


def quote(bids, asks, book_id):
    check(bids and asks, "EMPTY_BOOK")
    check(Decimal(bids[0][0]) < Decimal(asks[0][0]), "CROSSED_BOOK")
    return {"bids": bids, "asks": asks, "book_id": book_id}


MAX_BYTES = 1024 * 1024


def _allowed(url, body):
    """Accept only the public market-data routes and parameters used by this package."""
    if body is None:
        p = urlsplit(url)
        paths = {
            "/fapi/v1/klines": {"symbol", "interval", "startTime", "endTime", "limit"},
            "/fapi/v1/openInterest": {"symbol"},
            "/fapi/v1/depth": {"symbol", "limit"},
        }
        check(
            p.scheme == "https"
            and p.netloc == "fapi.binance.com"
            and not p.fragment
            and p.path in paths
            and re.fullmatch("[a-zA-Z0-9=&]+", p.query),
            "UNEXPECTED_ENDPOINT",
        )
        pairs = parse_qsl(p.query, strict_parsing=True, keep_blank_values=True)
        params = dict(pairs)
        check(
            len(params) == len(pairs)
            and params.keys() == paths[p.path]
            and params["symbol"] == "BTCUSDT",
            "UNEXPECTED_REQUEST",
        )
        check(params.get("interval", "1m") in ("1m", "1h"), "INVALID_INTERVAL")
        for key in params.keys() & {"startTime", "endTime", "limit"}:
            check(params[key].isdigit(), "INVALID_TIME_OR_LIMIT")
        return
    check(url == "https://api.hyperliquid.xyz/info" and isinstance(body, dict), "UNEXPECTED_ENDPOINT")
    if body == {"type": "meta"}:
        return
    if body.get("type") == "fundingHistory":
        check(
            {"type", "coin", "startTime"} <= body.keys() <= {"type", "coin", "startTime", "endTime"}
            and body["coin"] == "BTC",
            "UNEXPECTED_REQUEST",
        )
        integer(body["startTime"])
        if "endTime" in body:
            integer(body["endTime"])
        return
    check(set(body) == {"type", "req"} and body["type"] == "candleSnapshot", "UNEXPECTED_ENDPOINT")
    req = body["req"]
    check(
        isinstance(req, dict)
        and set(req) == {"coin", "interval", "startTime", "endTime"}
        and req["coin"] == "BTC"
        and req["interval"] in ("1m", "1h"),
        "UNEXPECTED_REQUEST",
    )
    integer(req["startTime"])
    integer(req["endTime"])


def fetch(url, body=None):
    """Bounded public GET or POST using system curl like fly.news. No redirects."""
    _allowed(url, body)
    command = [
        "curl",
        "-q",
        "--silent",
        "--globoff",
        "--proto",
        "=https",
        "--connect-timeout",
        "4",
        "--max-time",
        "8",
        "--max-filesize",
        str(MAX_BYTES),
        "--write-out",
        "%{http_code}",
    ]
    if body is not None:
        command.extend(["--header", "Content-Type: application/json", "--data", json.dumps(body)])
    try:
        result = subprocess.run(
            command + ["--", url],
            capture_output=True,
            timeout=10,
            check=False,
            env=public_environment(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OSError("REST_UNREACHABLE") from exc
    if result.returncode:
        raise OSError(f"CURL_{result.returncode}")
    status = int(result.stdout[-3:])
    if status != 200:
        error = OSError(f"HTTP_{status}")
        error.retry_after = {418: 1800, 429: 120, 403: 600, 451: 600}.get(status, 0)
        raise error
    check(len(result.stdout) <= MAX_BYTES + 3, "OVERSIZE_RESPONSE")
    return load_json(result.stdout[:-3])
