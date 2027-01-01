"""Offline BTC hourly structure study. Future labels never enter market evidence."""

import argparse
import csv
from decimal import localcontext
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path

from fly.market.candles import HOUR, validate_seed
from fly.market.model import digest
from fly.market.wave_rules import evaluate
from fly.market.wave_structure import confirmed_triples
from fly.market.waves import VERSION
from fly.model import check
from fly.precision import CONTEXT, decimal

_FIELDS = ("open", "high", "low", "close", "volume")
_HORIZON = 12


def read_hours(data):
    """Archive CSVs lack receipt times. Explicitly simulate receipt at UTC close."""
    reader = csv.DictReader(StringIO(data.decode("utf-8-sig")))
    check(reader.fieldnames == ["open_ms", *_FIELDS], "EXPECTED_HOURLY_CSV")
    bars = []
    for row in reader:
        check(None not in row and row["open_ms"] and row["open_ms"].isascii() and
              row["open_ms"].isdecimal(), "INVALID_HOURLY_CSV")
        t = int(row["open_ms"])
        check(not bars or t > bars[-1]["open_ms"], "INVALID_SEED_ORDER")
        values = [row[k] for k in _FIELDS]
        validate_seed(dict(interval="1h", rows=[[t, *values]]), t + HOUR)
        bars.append(dict(row, id=digest(row), open_ms=t, available_ms=t + HOUR))
    check(bars, "EMPTY_HOURLY_CSV")
    return bars


def observations(bars, width):
    """Observable portion only. No forward return, spacing or future coverage check."""
    for t, points in confirmed_triples(bars, tf="1h", width=width):
        first = t - (bars[t]["open_ms"] - points[0]["open_ms"]) // HOUR
        facts = evaluate(points, bars[first:t + 1])
        if facts["retracement_in_band"] and not facts["revisited"]:
            yield t, points, facts


def _label(future, direction, prior, pivot):
    up = direction == "LONG"
    for bar in future:
        high, low = decimal(bar["high"]), decimal(bar["low"])
        gain = high >= prior if up else low <= prior
        loss = low <= pivot if up else high >= pivot
        if gain and loss:
            return "same_bar"
        if gain or loss:
            return "prior_first" if gain else "pivot_first"
    return "neither"


def study(bars, width=2):
    groups = {key: dict(n=0, prior_first=0, pivot_first=0, same_bar=0, neither=0,
                        same_direction_6h=0) for key in ("reclaimed", "unconfirmed")}
    excluded = dict(overlap=0, incomplete=0)
    eligible_after = 0
    with localcontext(CONTEXT):
        for t, points, facts in observations(bars, width):
            start = bars[t]["available_ms"]
            if start < eligible_after:
                excluded["overlap"] += 1
                continue
            future = bars[t + 1:t + 1 + _HORIZON]
            if len(future) != _HORIZON or future[-1]["available_ms"] != start + _HORIZON * HOUR:
                excluded["incomplete"] += 1
                continue
            eligible_after = start + _HORIZON * HOUR
            group = groups["reclaimed" if facts["reclaimed"] else "unconfirmed"]
            prior, pivot = (decimal(p["px"]) for p in points[1:])
            label = _label(future, facts["direction"], prior, pivot)
            close, after = decimal(bars[t]["close"]), decimal(future[5]["close"])
            group["n"] += 1
            group[label] += 1
            group["same_direction_6h"] += (after > close if facts["direction"] == "LONG"
                                           else after < close)
    return dict(version=VERSION, width=width, hours=len(bars), start_ms=bars[0]["open_ms"],
                end_ms=bars[-1]["available_ms"], receipt="assumed_hour_close",
                horizon_hours=_HORIZON, excluded=excluded, groups=groups)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path, help="HL BTC 1h OHLCV in ascending UTC order")
    parser.add_argument("--width", type=int, default=2)
    args = parser.parse_args()
    data = args.csv.read_bytes()
    report = study(read_hours(data), width=args.width)
    print(json.dumps(dict(report, sha256=sha256(data).hexdigest()), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
