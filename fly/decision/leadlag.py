"""Descriptive, offline-only statistics. Never feed later prices into a decision."""

from bisect import bisect_left
from collections import defaultdict
from decimal import Decimal
from statistics import median

from fly.market.leadlag import HORIZONS_MS


def _timing(deltas):
    # Signed HL minus Binance time. Keep integer-millisecond ties separate.
    def earlier(values):
        return dict(
            count=len(values),
            mean_lead_ms=str(round(Decimal(sum(values)) / len(values), 2)) if values else None,
            median_lead_ms=str(median(list(map(Decimal, values)))) if values else None,
        )

    return dict(
        binance_first=earlier([d for d in deltas if d > 0]),
        hl_first=earlier([-d for d in deltas if d < 0]),
        ties=deltas.count(0),
    )


def _alerts(starts, pairs, wakes, decisions):
    """Compare actual request cutoffs with HL receipt time, never with a remote clock.

    An observed jump may predate confirmation. Skip mere observations, deferred
    historical notices, budget vetoes and any pair without a direct request.
    """
    by_side = defaultdict(list)
    for wake in wakes:
        if not wake.get("request_id"):
            continue
        for obs in wake["observations"]:
            if obs["reason"] == "binance_shock":
                key = (obs["window_ms"], 1 if Decimal(obs["observed"]) > 0 else -1)
                by_side[key].append((obs["seq"], wake))
    results = {d["command_id"]: d for d in decisions}
    windows = []
    for pair in pairs:
        start = starts[pair["event_id"]]
        if start["venue"] != "binance" or pair["hl_minus_binance_recv_ms"] <= 0:
            continue
        horizon = 10000 if start["reason"] == "mid_10s_bps" else 60000
        candidates = by_side[horizon, start["direction"]]
        pos = bisect_left(candidates, (start["seq"],))
        if pos == len(candidates) or candidates[pos][0] >= pair["seq"]:
            continue
        wake = candidates[pos][1]
        ahead = pair["recv_ms"] - wake["at_ms"]
        if ahead <= 0:
            continue
        cid = wake["request_id"]
        result = results.get(cid, {})
        response = result.get("response_ms")
        windows.append(
            dict(
                event_id=start["event_id"],
                request_id=cid,
                model=wake["model"],
                snapshot_lead_ms=ahead,
                accepted_before_hl=(
                    result.get("outcome") in ("APPROVED", "ACCEPTED")
                    and response is not None
                    and response < pair["recv_ms"]
                ),
            )
        )
    return windows


def report(records, wakes, decisions):
    """Pairing measures threshold crossings, not causality or executable prices."""
    starts = {r["event_id"]: r for r in records if r["kind"] == "start"}
    pairs = [r for r in records if r["kind"] == "pair" and r["full_window"]]
    samples = [r for r in records if r["kind"] == "sample"]
    windows = _alerts(starts, pairs, wakes, decisions)
    recv = [r["hl_minus_binance_recv_ms"] for r in pairs]
    exchange = [r["hl_minus_binance_exchange_ms"] for r in pairs]
    return dict(
        starts=len(starts),
        gaps=sum(r["kind"] == "gap" for r in records),
        missing_samples=sum("missing" in r for r in samples),
        unobserved_horizons=len(HORIZONS_MS) * len(starts) - len(samples),
        differing_thresholds=sum(
            Decimal(starts[r["event_id"]]["threshold_bps"]) != Decimal(r["threshold_bps"])
            for r in pairs
        ),
        incomplete_window_pairs=sum(r["kind"] == "pair" and not r["full_window"] for r in records),
        full_window_pairs=len(pairs),
        opposite_order=sum(a * b < 0 for a, b in zip(recv, exchange)),
        by_receipt=_timing(recv),
        by_exchange=_timing(exchange),
        early_requests=windows,
        records=records,
    )
