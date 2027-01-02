"""Public dashboard DTOs. Never serialize a domain object or an unfiltered nested dictionary."""

from decimal import Decimal
import re

from fly.runtime.availability import PROTECTION_ONLY
from fly.strategies import STRATEGIES
from .decisions import _text


_MODEL_ERRORS = {
    "MODEL_VERIFICATION_REQUIRED": "AI 不可用，当前仅风控。请在账户设置检查模型并验证密钥。",
    "AUTH_ERROR": "AI 密钥或访问权限失效，当前仅风控。请在账户设置重新验证。",
    "INSUFFICIENT_BALANCE": "AI 账户余额或可用额度不足，请检查服务商账户。",
    "MODEL_ERROR": "AI 模型请求失败，请检查模型配置和服务状态。",
    "RATE_LIMIT": "AI 服务限流，最近一次请求未完成。",
    "API_TIMEOUT": "AI 请求超时，最近一次决策未完成。",
    "TRANSPORT_ERROR": "无法连接 AI 服务，请检查网络或服务状态。",
}


def apply_model_alert(status, monitor, runtime):
    """Map only current public codes. Never forward provider text or error details."""
    c = status.get("control")
    if c and (not c["online"] or c["mode"] not in ("RUNNING", "PAUSED")
              or c["pending"] in ("stop", "switch")):
        return
    active = monitor.get("running") is True and monitor.get("updated_ms", 0) >= runtime.get("resumed_ms", 0)
    raw = monitor.get("model_alert") if active and not runtime["closing"] else None
    code = raw.get("code") if isinstance(raw, dict) else None
    # The live control state can reflect credential loss before the next monitor tick.
    if c and status["model"] == PROTECTION_ONLY and code != "AUTH_ERROR":
        code = "MODEL_VERIFICATION_REQUIRED"
    if code == "LOW_BALANCE":
        currency, amount = raw.get("currency"), raw.get("amount")
        if currency not in ("CNY", "USD") or not isinstance(amount, str) or not re.fullmatch(
            r"[0-9]{1,12}(?:\.[0-9]{1,8})?", amount
        ):
            return
        status["modelAlert"] = dict(level="warning", message=f"DeepSeek 余额偏低，剩余 {amount} {currency}。")
    elif isinstance(code, str) and code in _MODEL_ERRORS:
        message = _MODEL_ERRORS[code]
        protected = code in ("MODEL_VERIFICATION_REQUIRED", "AUTH_ERROR")
        if protected and c and c["canManage"]:
            message += "仍可手动平仓和撤单。"
        status["health"]["ai"] = "仅风控" if protected else "异常"
        status["modelAlert"] = dict(level="error", message=message)


def pick(source, names):
    # Absent display fields render as a dash. Zero and false are meaningful.
    return {
        k: source[k] for k in names.split() if type(source.get(k)) in (str, int, bool, float, Decimal)
    }


def control(status, token):
    failure = status["error"]
    target = status.get("target")
    return dict(
        mode=status["mode"],
        revision=status["revision"],
        online=status["online"],
        pending=status["pending"],
        target=target if target in STRATEGIES else None,
        canSwitch="target" in status,
        canStart=bool(status.get("model_ref")),
        canManage="manual" in status,
        token=token,
        error=(_text(failure) or "交易引擎异常，请检查服务日志") if failure else None,
    )


def receipt(status, token):
    # A 202 only confirms the pending command. Show final state via the status stream.
    return dict(ok=True, control=dict(pick(status, "mode revision pending target"), token=token))


def status(snapshot, quote, view):
    result = pick(snapshot, "strategy model running accountVersion")
    result["now"] = snapshot["now"]
    result["health"] = pick(snapshot["health"], "book mark binance ai calendar")
    if "modelAlert" in snapshot:
        result["modelAlert"] = pick(snapshot["modelAlert"], "level message")
    if "control" in snapshot:
        # Already mapped once, including explicit nulls that clear pending operations.
        c = snapshot["control"]
        result["control"] = {
            k: c[k]
            for k in (
                "mode",
                "revision",
                "online",
                "pending",
                "target",
                "canSwitch",
                "canStart",
                "canManage",
                "token",
                "error",
            )
        }
    if view:
        keys = {"positions": "positions inventory", "settings": "settings"}.get(view, "decisions")
        result["versions"] = pick(snapshot["versions"], keys)
    if view == "positions":
        # Null is an explicit invalidation for a lost mark or closed position.
        result["quote"] = (
            None
            if quote is None
            else dict(
                id=quote["id"],
                seq=quote["seq"],
                row={k: quote["row"][k] for k in ("price", "pnl", "notional")},
                summary={k: quote["summary"][k] for k in ("equity", "available", "unrealized")},
            )
        )
    return result


def positions(page, usage, seq, inventory):
    rows = []
    for source in page["rows"]:
        row = pick(source, "id symbol side leverage status qty entry price pnl opened closed pending")
        if "orderState" in source:
            row["orderState"] = source["orderState"]
        if source["status"] != "closed":
            row.update(pick(source, "accountVersion stop tp notional"))
            if source.get("awaiting") is True:
                row["awaiting"] = True
            if source.get("progress"):
                row["progress"] = pick(source["progress"], "filled qty")
        rows.append(row)
    return dict(
        rows=rows,
        page=page["page"],
        counts=pick(page["counts"], "all active closed"),
        summary=pick(
            page["summary"],
            "initial equity available opens longs shorts holding pending realized wins closed unrealized",
        ),
        usage=pick(usage, "count reviews monthTokens projected"),
        seq=seq,
        inventory=inventory,
    )


def position(detail, index, inventory):
    if not detail:
        return None
    orders = []
    for o in detail["orders"]:
        row = pick(o, "id action at execution price qty filled cancelable")
        if o.get("condition"):
            row.update(pick(o, "condition expires"))
        elif o.get("submitting") is True:
            row["submitting"] = True
        elif o.get("cancelling") is True:
            row["cancelling"] = True
        orders.append(row)
    fills = []
    for f in detail["fills"]:
        # The same order may have executions and a live remainder. Only the
        # order ID can safely join them, including equal-price ladder legs.
        row = pick(f, "id action at price qty requested role fee pnl")
        if f.get("cancelled"):
            row["cancelled"] = True
        if cid := index.link(f.get("decisionId")):
            row["decisionId"] = cid
        fills.append(row)
    result = dict(orders=orders, fills=fills, inventory=inventory)
    if detail.get("ended"):
        result["ended"] = []
        for o in detail["ended"]:
            row = pick(o, "condition expires action at price qty filled execution orderState reason")
            if cid := index.link(o.get("decisionId")):
                row["decisionId"] = cid
            result["ended"].append(row)
    if fills:
        result.update(pick(detail, "realized fees funding"))
    return result


_DECISION = "at trigger stage action symbol side leverage method conditional orderState tokens latency"


def _decision_fields(source, fields):
    row = pick(source, _DECISION + fields)
    # Explicit null covers a superseded SKIP or a neutral unexecuted WAIT.
    if "success" in source and (source["success"] is None or type(source["success"]) is bool):
        row["success"] = source["success"]
    return row


def decisions(page, index):
    rows = [
        dict(_decision_fields(source, " summary"), id=index.link(source["id"]))
        for source in page["rows"]
    ]
    result = dict(
        rows=rows, page=page["page"], counts=pick(page["counts"], "all trades WAIT REVIEW issues PLAN HOLD CLOSE PROGRAM SKIP")
    )
    if page.get("until"):
        result["until"] = page["until"]
    return result


def decision(item, positions):
    if not item:
        return None
    result = _decision_fields(item, " reason result model inputTokens outputTokens basis horizonMin")
    if item.get("stage") == "PROGRAM" and item.get("originalId"):
        result["originalId"] = item["originalId"]
    if item.get("positionId") in positions:
        result["positionId"] = item["positionId"]
    return result


def exposure(inventory, version):
    p = inventory.rows.get(inventory.current)
    result = dict(pending=inventory.stats["pending"], accountVersion=version)
    if p and p["qty"]:
        result["position"] = pick(p, "symbol qty side leverage pnl notional")
    return result
