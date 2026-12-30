"""Optional DeepSeek balance notifications. No trading or account authority."""

import asyncio
from decimal import Decimal
import os
import re
from threading import Event

from fly import diagnostics
from . import transport
from .catalog import KEYS


_INTERVAL_MS = 15 * 60_000
_WARN = {"CNY": Decimal("10"), "USD": Decimal("1.5")}


def _alert(body):
    """Use only confirmed totals. A zero, unused currency is not a low balance."""
    if type(body) is not dict or type(body.get("is_available")) is not bool:
        raise ValueError("INVALID_BALANCE")
    if not body["is_available"]:
        return {"code": "INSUFFICIENT_BALANCE"}
    rows = body.get("balance_infos")
    if type(rows) is not list or not rows:
        raise ValueError("INVALID_BALANCE")
    balances = {}
    for row in rows:
        if type(row) is not dict:
            raise ValueError("INVALID_BALANCE")
        unit, value = row.get("currency"), row.get("total_balance")
        if (
            type(unit) is not str
            or unit not in _WARN
            or unit in balances
            or type(value) is not str
            or not re.fullmatch(r"[0-9]{1,20}(?:\.[0-9]{1,18})?", value)
        ):
            raise ValueError("INVALID_BALANCE")
        balances[unit] = Decimal(value)
    # No conversion rate or debit order is assumed. Never present a single
    # pocket as the whole balance when more than one currency is usable.
    if len(balances) > 1:
        balances = {unit: total for unit, total in balances.items() if total > 0}
    if len(balances) == 1:
        currency, total = next(iter(balances.items()))
        if total <= _WARN[currency]:
            return {"code": "LOW_BALANCE", "currency": currency, "amount": format(total, ".2f")}
    return None


def _enabled(session):
    return session.model == "deepseek" and not session.protection_only and not session.stopping


async def _refresh(session, worker):
    key = os.environ.get(KEYS["deepseek"])
    if not key:
        return
    retired = Event()

    def stale():
        return (
            retired.is_set()
            or not _enabled(session)
            or getattr(session, "worker", None) is not worker
            or os.environ.get(KEYS["deepseek"]) != key
        )

    try:
        status, body = await asyncio.to_thread(transport.deepseek_balance, key, cancelled=stale)
        if stale():
            return
        if status == "OK":
            session.balance_alert = _alert(body)
        elif status == "INSUFFICIENT_BALANCE":
            session.balance_alert = {"code": "INSUFFICIENT_BALANCE"}
        else:
            diagnostics.emit("BALANCE_CHECK_FAILED", "WARNING", source="deepseek", reason=status)
    finally:
        retired.set()


async def monitor(session, clock):
    """Query off-loop at most every 15 minutes per loaded DeepSeek worker."""
    due, worker = 0, None
    while not session.stopping:
        try:
            current = getattr(session, "worker", None)
            if not _enabled(session) or current is not worker:
                session.balance_alert = None
                due, worker = 0, current
            if _enabled(session) and (now := clock()) >= due:
                due = now + _INTERVAL_MS
                await _refresh(session, worker)
        except Exception:
            # Never expose a response, key, amount or exception, and never
            # tear down the trading task group because this probe failed.
            diagnostics.emit("BALANCE_CHECK_FAILED", "WARNING", source="deepseek", reason="UNAVAILABLE")
        await asyncio.sleep(5)
