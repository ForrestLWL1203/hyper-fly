"""Public Hyperliquid perpetual margin schedules for the cross-margin simulator."""

import asyncio

from fly.model import check, identifier, integer, validate_tiers
from . import wire

ENDPOINT = "https://api.hyperliquid.xyz/info"


def _leverage(value):
    check(type(value) is int and 1 <= value <= 50, "INVALID_CONTRACT_LEVERAGE")
    return value


def _tiers(meta, coin):
    check(isinstance(meta, dict) and isinstance(meta.get("universe"), list), "INVALID_CONTRACT_META")
    matches = [a for a in meta["universe"] if isinstance(a, dict) and a.get("name") == coin]
    check(len(matches) == 1, "MISSING_OR_AMBIGUOUS_CONTRACT")
    asset = matches[0]
    check(asset.get("isDelisted", False) is False, "DELISTED_CONTRACT")
    check(asset.get("onlyIsolated", False) is False and asset.get("marginMode", "normal") == "normal",
          "CROSS_MARGIN_UNAVAILABLE")
    maximum = _leverage(asset.get("maxLeverage"))
    table_id = integer(asset.get("marginTableId", maximum), minimum=1)
    tables = meta.get("marginTables", [])
    check(isinstance(tables, list), "INVALID_MARGIN_TABLES")
    selected = None
    for pair in tables:
        check(isinstance(pair, list) and len(pair) == 2, "INVALID_MARGIN_TABLE")
        if integer(pair[0], minimum=1) == table_id:
            check(selected is None and isinstance(pair[1], dict), "INVALID_MARGIN_TABLE")
            selected = pair[1]
    if selected is None:
        # Built-in single-tier IDs denote their own leverage. A missing custom
        # table must never be silently flattened to the universe maximum.
        check(table_id == maximum and table_id < 50, "MISSING_MARGIN_TABLE")
        return [dict(lowerBound="0", maxLeverage=str(maximum))]

    rows = selected.get("marginTiers")
    check(isinstance(rows, list) and rows, "MISSING_TIERS")
    result = []
    for row in rows:
        check(isinstance(row, dict), "INVALID_TIERS")
        bound = wire.amount(row.get("lowerBound"), zero=True)
        leverage = _leverage(row.get("maxLeverage"))
        result.append(dict(lowerBound=wire.plain(bound), maxLeverage=str(leverage)))
    validate_tiers(result, whole=True)
    check(result[0]["maxLeverage"] == str(maximum), "INVALID_INITIAL_TIER")
    return result


async def fetch_tiers(coin="BTC") -> list[dict]:
    """Fetch one metadata snapshot. Surface transport and validation failures to the caller."""
    identifier(coin)
    meta = await asyncio.to_thread(wire.fetch, ENDPOINT, {"type": "meta"})
    return _tiers(meta, coin)
