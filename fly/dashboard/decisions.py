"""Read-only dashboard projection. Never expose system/market prompts or provider envelopes."""

from bisect import bisect_right
from collections import defaultdict
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
import sqlite3

from fly.decision import history_scope
from fly.decision.context import TRIGGERS
from fly.decision.field_issue import describe
from fly.decision.ledger import _ACTION, _REASONS, trigger_path
from fly.decision.prompt import LEGACY_STYLE_HEADER, ROOT_PROMPT_HEADER
from fly.decision.wire import _UNSAFE, valid_entry_reference
from fly.market.model import digest
from fly.market.reviews import WATCH_CHECKS, WATCH_SKIP_REASONS
from fly.model import supports_policy
from fly.models import token_totals
from fly.models.budget import Budget, REPLY_DIAGNOSTICS, _usage
from fly.precision import positive
from fly.review.evidence import activity_summary, insufficient_evidence
from fly.review.history import _path, _tables
from fly.review.protocol import parse_reply
from fly.runtime.accounting import billing_fields
from fly.store import _unpack

_ZONE = timezone(timedelta(hours=8))
_DAY = 86_400_000
_WAKE = dict(
    TRIGGERS,
    SCHEDULED="定时唤醒",
    STARTUP="启动检查",
    RECOVERY="恢复复核",
    CALENDAR_APPROACHING="日历预警",
    CALENDAR_RELEASE="经济数据公布",
    binance_shock="币安异动",
    watch="条件触发",
    HANDOVER="模型或准则变更",
)
_REASON = dict(
    _REASONS,
    REPLY_TIMEOUT="等待模型回复超时",
    EXPIRED="执行前已超过指令有效期",
    STALE_REQUEST="决策已被新状态或事件取代",
    STALE_EXECUTION="行情未对齐或已过期",
    MARKET_GAP="行情中断，等待行情补齐",
    RISK_PROFILE_CHANGED="风控参数已更新，旧决策已作废",
    SETTINGS_UNAVAILABLE="无法核对风控参数，暂缓开仓",
    INTERRUPTED="运行中断",
    INPUT_LIMIT="超过输入上限",
    WRONG_ID="回复未通过快照编号校验",
    REPLY_NOT_OBJECT="模型未返回单个 JSON 对象",
    REPLY_ID_MISSING="模型回复缺少快照编号",
    REPLY_ID_INVALID="模型回复的快照编号格式错误",
    REPLY_ID_MISMATCH="模型返回了其他快照编号",
    INVALID_REPLY="模型回复未通过校验",
    NOT_JSON="模型回复的 JSON 不完整",
    MISSING_PLAN_STATE="缺少持仓计划有效性判断",
    INVALID_NEXT_MIN="下次复核间隔无效",
    MISSING_TEXT="缺少决策理由或复核说明",
    REPLY_JSON="模型回复的 JSON 格式无效",
    REPLY_FIELDS="指令字段多余或与动作不符",
    REPLY_PLAN_STATE="持仓计划有效性判断缺失或无效",
    REPLY_SCHEDULE="下次复核间隔缺失或无效",
    REPLY_TEXT="决策说明缺失或格式无效",
    REPLY_TEXT_LIMIT="单项决策说明超过 240 字",
    REPLY_TTL="指令有效期缺失或无效",
    REPLY_ORDER="委托字段缺失或无效",
    REPLY_SIZE_PRICE="数值格式无效，价量须用十进制字符串",
    REPLY_WATCH="唤醒条件格式无效",
    REPLY_STOP="止损价缺失或无效",
    REPLY_RISK="风险或保底利润金额缺失或无效",
    REPLY_MANAGE="组合调仓指令无效",
    REPLY_RANGE="区间委托参数无效",
    TRUNCATED="模型回复不完整",
    EMPTY="模型回复为空",
    FILL_DURING_CANCEL="撤单期间出现新成交，仓位已变化",
    RESTORE_LIMIT="超出可恢复的加仓额度",
    CANCEL_UNCONFIRMED="未确认原委托的撤单结果",
    PLAN_PENDING="上次调仓尚未完成",
    NOT_CANCELABLE="委托已失效或正在撤销",
    REENTRY_EVIDENCE_MISSING="同向重开缺少新的收盘依据",
    PROPOSAL_EXPIRED="入场计划已过有效期",
    SNAPSHOT_EXPIRED="规划快照已过期",
    PLANNING_CONTEXT_CHANGED="规划依据与当前状态不一致",
    ALREADY_INVALID="入场条件已失效",
    STRUCTURE_CHANGED="规划期间结构周期已切换",
    MANDATE_CHANGED="补充方案改变了原授权范围",
    SUPPLEMENT_EXHAUSTED="已用完本次补充机会",
)
_ACTIONS = {"OPEN", "ADD", "REDUCE", "CLOSE", "WAIT", "CANCEL", "PROTECT", "MANAGE"}
_REVIEWED = {"TRY": "已更新", "KEEP": "已保留", "REVERT": "已回退"}


def _display_result(db, batch, result):
    """Older engines reported quote gaps and account changes as STALE_REQUEST."""
    if result.get("outcome") != "REJECTED" or result.get("reason") != "STALE_REQUEST":
        return result
    # Seek the result's batch via events(batch,ordinal). With no evidence or
    # a mixed batch (e.g. a fill or control), keep the original rejection.
    found = False
    for kind, raw in db.execute("SELECT kind,payload FROM events WHERE batch=?", (batch,)):
        if kind != "GAP":
            return result
        event = _unpack(raw)
        if event.get("kind") != "GAP" or event.get("stream") not in ("Book", "Mark", "Trade"):
            return result
        found = True
    return dict(result, reason="MARKET_GAP") if found else result


def _empty_reply(result):
    """A blank completion has a bill, but no decision or execution to display."""
    return (
        result.get("reason") == "EMPTY"
        and result.get("outcome") == "REJECTED"
        and result.get("action") is None
    )


def _neutral_result(result):
    """Project superseded work separately from a market or settings wait."""
    code = result.get("reason")
    if result.get("outcome") != "REJECTED" or code not in (
        "STALE_REQUEST", "STALE_EXECUTION", "MARKET_GAP", "RISK_PROFILE_CHANGED"
    ):
        return None
    action = result.get("action")
    prior = f"原计划{_ACTION[action]}。" if action in _ACTIONS else ""
    why = _text((result.get("notes") or {}).get("why"))
    if code == "STALE_REQUEST":
        if why:
            prior += f"原判断为“{why}”。"
        return "SKIP", _REASON[code], prior + "旧决策已作废，未提交交易指令。"
    return "WAIT", why or _REASON[code], prior + _REASON[code] + "，未执行。"


def _reply_error(result):
    """Do not invent an action or field for historical, unclassified failures."""
    code = result.get("reason")
    if result.get("outcome") != "REJECTED" or code not in REPLY_DIAGNOSTICS:
        return None
    notes = result.get("notes")
    field = notes.get("field_issue") if isinstance(notes, dict) else None
    if code == "REPLY_SCHEDULE" and field == "WAIT:invalid:next_min":
        return "复核间隔无效（WAIT.next_min）", "复核间隔未通过校验，本次等待安排未生效。"
    return describe(field) or _REASON[code], "回复未通过校验，本次未提交交易指令。"


def _text(value, limit=240):
    if (
        isinstance(value, str)
        and len(value) <= limit
        and value.isprintable()
        and not _UNSAFE.search(value)
        and not re.search(r"AIza[\w-]{20,}|https?://|[<>]", value, re.I)
    ):
        return value
    return ""


def _amount(value):
    return format(value.normalize(), "f") if isinstance(value, Decimal) else value


def _watch_price(item, *, hit):
    """Render only verified prices. Never pass arbitrary condition text to the UI."""
    if not isinstance(item, dict):
        return
    name = {"price": "成交价", "mark": "标记价", "mid": "中间价"}.get(str(item.get("metric")))
    venue, op = item.get("venue", "hl"), item.get("operator")
    if not name or venue not in ("hl", "binance") or op not in (">=", "<="):
        return
    if hit:
        if item.get("reason") != "watch":
            return
        values = item.get("path", [item.get("threshold")])
    else:
        tail = item.get("then", [])
        values = [item.get("value"), *tail] if isinstance(tail, list) else None
    if not isinstance(values, list) or not 1 <= len(values) <= 3:
        return
    try:
        levels = [positive(value) for value in values]
        if hit:
            observed = positive(item.get("observed"))
            crossed = observed >= levels[-1] if op == ">=" else observed <= levels[-1]
            if not crossed or levels[-1] != positive(item.get("threshold")):
                return
    except ValueError:
        return
    # A hit describes the final leg. A new reservation starts at the first.
    up = op == ">="
    if hit and len(levels) % 2 == 0:
        up = not up
    steps = []
    for price in levels:
        steps.append(("≥" if up else "≤") + "$" + _amount(price))
        up = not up
    side = {"LONG": "候选多 ", "SHORT": "候选空 "}.get(str(item.get("direction")), "")
    label = side + ("币安" if venue == "binance" else "") + name + " → ".join(steps)
    if hit:
        label += "，实际 $" + _amount(observed)
    else:
        label += "（按序确认）" if len(levels) > 1 else "（单次触价）"
    check = item.get("check")
    evidence = WATCH_CHECKS.get(check) if isinstance(check, str) else None
    return label + ("，需核对" + evidence if evidence else "")


def _watch_note(rows, *, hit):
    prices = []
    for item in rows:
        if price := _watch_price(item, hit=hit):
            if len(prices) == 2:
                prices.append("…")
                break
            prices.append(price)
    if not prices:
        return ""
    return ("本次触发 " if hit else "下次提醒 ") + "、".join(prices) + "。"


_PLAN_EVENTS = {
    "STARTUP": "启动后首次规划", "SCHEDULED": "空仓定时规划",
    "PLAN_EVIDENCE": "指定周期已收盘", "PLAN_SUPPLEMENT": "补充同一份计划",
    "PLAN_STRUCTURE": "15 分钟放量收盘突破原小时区间", "PLAN_REASSESS": "原开仓条件失效后重新规划",
    "PLAN_ENTRY": "首笔成交", "PLAN_HOURLY": "预设管理条件满足",
    "PLAN_BOUNDARY": "触及计划失效边界", "PLAN_HORIZON": "到达持仓期限",
    "CALENDAR_APPROACHING": "重要日历事件临近", "CALENDAR_RELEASE": "经济数据公布",
}
_EXIT_EVENTS = {
    "TAKE_PROFIT": "止盈平仓", "STOP": "止损平仓", "REDUCTION": "减仓至零",
    "MANUAL": "手动平仓", "STYLE_SWITCH": "切换风格清仓", "LIQUIDATION": "强制平仓",
}


def _plan_trigger(wake):
    # A carried receipt (PLAN_CLOSE / PLAN_MISS) did not cause a new call.
    labels = []
    if wake["purpose"] == "CLOSE":
        receipt = wake.get("previous_close") or {}
        label = _EXIT_EVENTS.get(receipt.get("reason"), "本回合已平仓")
        labels.append(label + ("，同步规划下一轮" if "PLAN" in wake.get("roles", ()) else "，仅反馈结果"))
    labels.extend(_PLAN_EVENTS[r] for r in wake["reasons"] if r in _PLAN_EVENTS)
    return "、".join(dict.fromkeys(labels)) or "计划检查"


def _wake_info(wake):
    if wake.get("purpose") in ("PLAN", "SUPPLEMENT", "HOLD", "CLOSE"):
        return _plan_trigger(wake), ""
    reasons = wake["reasons"]
    trigger = "、".join(dict.fromkeys(_WAKE.get(k, "行情复核") for k in reasons))
    touch = _watch_note(wake.get("observations", ()), hit=True) if "watch" in reasons else ""
    return trigger, touch


def _deferred_wake(batch, entry):
    """Keep only one compact candidate across incremental reads of legacy journals."""
    if (entry.get("deferred_reason") != "MARKET_NOT_ALIGNED"
            or entry.keys() - {"deferred", "deferred_reason", "lead_lag"}):
        return
    wake = entry.get("deferred") or {}
    reasons = wake.get("reasons")
    if reasons not in (["watch"], ["SCHEDULED"], ["watch", "SCHEDULED"], ["SCHEDULED", "watch"]):
        return
    if list(dict.fromkeys(o.get("reason") for o in wake.get("observations", ()))) != reasons:
        return
    if any(type(wake.get(k)) is not int for k in ("at_ms", "account_version", "config_version")):
        return
    return batch, wake["at_ms"], wake["account_version"], wake["config_version"], _wake_info(wake)


def _display_wake(batch, entry, deferred):
    """Only the immediately following, unambiguous quote recovery inherits a cause."""
    wake, frame = entry["wake"], entry["frame"]
    if deferred and wake["reasons"] == ["RECOVERY"]:
        previous, at, account, config, info = deferred
        if (
            batch == previous + 1 and at < wake["at_ms"]
            and account == wake.get("account_version") == frame.get("account_version")
            and config == wake.get("config_version") == frame.get("config_version")
            and [o.get("reason") for o in wake.get("observations", ())] == ["RECOVERY"]
            and not entry.keys() - {"request_id", "request_context", "wake", "frame", "model",
                                    "attempt", "lead_lag"}
        ):
            return info
    return _wake_info(wake)


def _skipped_watches(notes):
    skipped = notes.get("watch_skipped") if isinstance(notes, dict) else None
    if not isinstance(skipped, dict):
        return ""
    reasons = []
    for key, label in WATCH_SKIP_REASONS:
        count = skipped.get(key)
        if type(count) is int and 1 <= count <= 64:
            reasons.append(f"{count} 项{label}")
    return "未设提醒（" + "，".join(reasons) + "）。" if reasons else ""


def _wake_detail(touch, idle, result):
    if idle and result.get("action") == "WAIT" and result.get("outcome") in ("ACCEPTED", "APPROVED"):
        notes = result.get("notes") or {}
        change = _text(notes.get("change"), 120)
        return (touch + (f" 原候选未执行，{change}。" if change else "")
                + _watch_note(result.get("watch", ()), hit=False) + _skipped_watches(notes))
    return touch


def _record(uid, when, trigger, action, outcome, reason, *, source="AI", **fields):
    row = dict.fromkeys(
        (
            "side",
            "qty",
            "price",
            "stop",
            "leverage",
            "execution",
            "detail",
            "planId",
            "tokens",
            "inputTokens",
            "outputTokens",
            "latency",
            "model",
            "nextMin",
            "fee",
            "currency",
            "before",
            "after",
        )
    )
    row.update(
        id=uid,
        time=when,
        trigger=trigger,
        action=action,
        outcome=outcome,
        reason=reason,
        source=source,
        **fields,
    )
    return row


def _bill(row, result, costs):
    # The paper result is authoritative. Only a missing or unfinished bill and
    # a review need an indexed receipt lookup, never a scan across sessions.
    bill = result
    if result.get("model") == "mock":
        row.update(tokens=0, inputTokens=0, outputTokens=0, model="本地模拟", fee="0")
        return
    if costs and result.get("billing_status") in (None, "NO_RECEIPT", "RESERVED"):
        try:
            receipt = costs.receipt(row["id"])
            if receipt and (not result.get("model") or receipt["provider"] == result["model"]):
                bill = billing_fields(receipt)
        except (sqlite3.Error, ValueError, KeyError):
            # An unreadable auxiliary receipt must not hide a committed order.
            pass
    row["model"] = _text(bill.get("model_name") or result.get("model"), 100) or None
    if row["action"] == "REVIEW":
        row["latency"] = bill.get("latency_ms")
    if bill.get("currency") in ("CNY", "USD"):
        row["currency"] = bill["currency"]
    if usage := _usage(bill.get("usage")):
        # Cached inputs and hidden reasoning are already included in these totals.
        i, o = usage["input_tokens"], usage["output_tokens"]
        row.update(inputTokens=i, outputTokens=o, tokens=i + o, fee=bill.get("actual"))
    elif bill.get("billing_status") in ("DENIED", "NOT_SENT"):
        row.update(inputTokens=0, outputTokens=0, tokens=0, fee="0")
    return bill.get("billing_status")


def _costs(stack, cp, out):
    identity = cp.get("runtime", {}).get("binding", {}).get("budget_id")
    file = out / "costs.sqlite"
    if identity and not file.is_symlink() and file.is_file() and file.stat().st_nlink == 1:
        try:
            return stack.enter_context(Budget(file, expected_identity=identity, readonly=True))
        except (sqlite3.Error, ValueError, OSError):
            return None


# Project only bounded counts. The first column is present on new reviews.
# Older windows still have ledger totals even when every close was excluded.
_REVIEW_COLUMNS = """request_id,end_ms,recorded_ms,reply,
    CASE WHEN json_valid(brief) THEN json_extract(brief,
        '$.activity_summary', '$.stats.closed', '$.stats.uncertain',
        '$.opportunities.wait_entry_allowed', '$.opportunities.entry_watch_results.WAIT',
        '$.stats.activity.fills')
    END"""


def _review_reason(raw, evidence):
    if not raw:
        return evidence
    summary, closed, uncertain, waits, declined, fills = json.loads(raw)
    if not summary and type(uncertain) is int and uncertain > 0 and type(closed) is int:
        summary = activity_summary(
            dict(closed=closed, uncertain=uncertain),
            dict(wait_entry_allowed=waits if type(waits) is int else 0,
                 entry_watch_results=dict(WAIT=declined if type(declined) is int else 0)),
        )
    if not _text(summary):
        return evidence
    # Do not repeat a contradicted historical assertion beside verified totals.
    if insufficient_evidence(evidence, traded=closed or fills):
        return summary
    return summary + evidence


def _review_history(out, session):
    path = _path(out)
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        return {}
    reviews = {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
        db.execute("BEGIN")
        tables = _tables(db)
        if "attempts_v1" in tables:
            for rid, end in db.execute(
                "SELECT request_id,end_ms FROM attempts_v1 WHERE session=?", (session,)
            ):
                if re.fullmatch("review-[0-9a-f]{64}", rid):
                    reviews[rid] = dict(end=end)
        if "reviews_v1" in tables:
            for rid, end, at, raw, facts in db.execute(
                f"SELECT {_REVIEW_COLUMNS} FROM reviews_v1 WHERE session=?", (session,)
            ):
                if not re.fullmatch("[0-9a-f]{64}", rid):
                    continue
                item = reviews.setdefault("review-" + rid, dict(end=end))
                if item["end"] == end:
                    try:
                        reply = parse_reply(raw, review_id=rid)
                    except ValueError:
                        # Preserve the attempt for billing, never expose the failed payload.
                        continue
                    reply["evidence"] = _review_reason(facts, reply["evidence"])
                    item.update(recorded=at, reply=reply)
    return reviews


def _reviews(out, cp, applied, styles, costs, empty):
    try:
        history = _review_history(out, cp["recorder"]["session"])
    except (sqlite3.Error, ValueError, OSError):
        history = {}
    for rid, change in applied.items():
        history.setdefault(rid, dict(end=change["end_ms"]))
    for rid, item in history.items():
        change = applied.get(rid)
        reply = item.get("reply", {})
        action = change["action"] if change else reply.get("action")
        if change:
            outcome = _REVIEWED.get(action, "已处理")
        else:
            outcome = "未生效" if reply else "待核实"
        reason = reply.get("evidence") or ("复盘准则已处理" if change else "尚无有效复盘结果")
        when = (change or {}).get("at_ms", item.get("recorded", item["end"]))
        row = _record(rid, when, "交易复盘", "REVIEW", outcome, reason, detail=reply.get("check"))
        if change:
            # Activation may precede the first trading wake using this version.
            guidance = reply.get("guidance")
            if guidance and digest(ROOT_PROMPT_HEADER + guidance) == change["after"]:
                styles[change["after"]] = guidance
            row.update(before=styles.get(change["before"]), after=styles.get(change["after"]))
        elif reply.get("guidance"):
            row["detail"] = "建议调整为" + reply["guidance"] + " " + reply["check"]
        if _bill(row, {}, costs) == "EMPTY" and not action:
            empty.add(rid)
        yield row


def _config_leverage(payload, previous):
    """Read the recorded revision. Older edits and switches inherited leverage."""
    patch = payload.get("risk_profile", payload.get("preset", payload))
    return positive(patch.get("leverage", previous))


def _leverages(db):
    previous = None
    for version, data in db.execute(
        "SELECT c.version,i.payload FROM config_versions c JOIN inputs i USING(event_id) ORDER BY c.version"
    ):
        previous = _config_leverage(_unpack(data).payload, previous)
        yield version, previous


def _opening_leverage(cmd, legacy):
    # Rejected commands may have no admitted plan. Only expose a numeric
    # selection from the command, never arbitrary model text.
    if "leverage" not in cmd and not supports_policy(cmd, 6):
        return legacy
    return str(cmd["leverage"]) if type(cmd.get("leverage")) is int else None


def _by_plan(state, db):
    """Keep decision-time prices and position direction, including already closed rounds."""
    windows = [(r["opened_ms"], r["closed_ms"], r["plan_id"]) for r in state.rounds]
    if state.plan and state.plan.started_ms is not None:
        windows.append((state.plan.started_ms, state.now + 1, state.plan.plan_id))
    opened = [r[0] for r in windows]
    held, leverage_by_plan = {}, {}
    volume = defaultdict(Decimal)
    for fill in state.fills:
        pid = fill["plan_id"]
        if pid not in held:
            held[pid] = "LONG" if fill["side"] > 0 else "SHORT"
            entry = state.orders[fill["order_id"]]
            if entry.leverage is not None:
                leverage_by_plan[pid] = str(entry.leverage)
        volume[fill["order_id"]] += fill["qty"] * fill["px"]
    stops, aborted = defaultdict(list), {}
    for (data,) in db.execute(
        "SELECT payload FROM events WHERE kind IN ('STOP_LOCKED','PROTECTION_TIGHTENED','PLAN_ABORTED') "
        "ORDER BY batch,ordinal"
    ):
        item = _unpack(data)
        if item["kind"] == "PLAN_ABORTED":
            aborted[item["command_id"]] = item["reason"]
        else:
            stops[item["plan_id"]].append((item["time_ms"], item["stop"]))
    by_request = defaultdict(list)
    for order in state.orders.values():
        if order.origin in ("AI", "REPLACE", "EXPIRY") or order.usage == "DEFENSIVE_TRIM":
            key = order.decision_id
            if order.action == "OPEN" and key and key.startswith("proposal-"):
                # The top-up inherits the original OPEN, not the later planned adds.
                original = state.orders.get(order.parent) if order.origin == "EXPIRY" else order
                if original:
                    key = original.command_id
            by_request[key].append(order)
    configs = {version: format(leverage, "f") for version, leverage in _leverages(db)}

    def locate(row, cmd, frame):
        cid, at = row["id"], row["time"]
        orders = by_request[cid]
        cancel = state.orders.get(cmd.get("order_id"))
        if cmd.get("action") == "MANAGE":
            if ids := cmd.get("cancel"):
                cancel = state.orders.get(ids[0])
            if cid in aborted:
                row["outcome"] = "调仓未完成"
                row["detail"] = _REASON.get(aborted[cid], "后续委托未提交")
        pid = orders[0].plan_id if orders else cancel.plan_id if cancel else None
        if not pid and frame.get("held"):
            i = bisect_right(opened, at) - 1
            if i >= 0 and at < windows[i][1]:
                pid = windows[i][2]
        side = cmd.get("direction") or held.get(pid)
        if not side and cancel and not cancel.reduce_only:
            side = "LONG" if cancel.side > 0 else "SHORT"
        stop = cmd.get("stop_mark_px") or cmd.get("plan", {}).get("stop_mark_px")
        if not stop and pid:
            stop = next((p for ts, p in reversed(stops[pid]) if ts <= at), None)
        leverage = configs.get(frame.get("config_version"))
        if cmd.get("action") == "OPEN":
            leverage = _opening_leverage(cmd, leverage)
        elif cancel and cancel.action == "OPEN":
            if cancel.leverage is not None:
                leverage = str(cancel.leverage)
        else:
            leverage = leverage_by_plan.get(pid, leverage)
        row.update(
            side=side,
            planId=pid,
            stop=_amount(stop),
            leverage=leverage if side else None,
        )
        return orders, cancel, sum(volume[o.order_id] for o in orders)

    return locate


def _management(cmd):
    parts = []
    for key, label, unit in (
        ("cancel", "撤单", "笔"),
        ("replace", "改价", "笔"),
        ("add", "加仓", "档"),
        ("reduce", "减仓", "档"),
    ):
        if legs := cmd.get(key):
            parts.append(f"{label} {len(legs)} {unit}")
    if cmd.get("stop_mark_px"):
        parts.append("收紧止损")
    if cmd.get("restore_qty"):
        parts.append("申请恢复加仓额度")
    if "trim" in cmd:
        if trim := cmd["trim"]:
            parts.append(f"标记价 {trim['mark_px']} 触发防御减仓 {trim['qty']} BTC")
        else:
            parts.append("取消防御减仓")
    return "、".join(parts)


def _duration(ttl):
    return f"{ttl // 60000} 分钟" if ttl % 60000 == 0 else f"{_amount(Decimal(ttl) / 1000)} 秒"


def _entry_condition(trigger):
    # A successful decision registers an instruction. Its eventual fills belong
    # to the inventory view and must not be inferred from this receipt.
    duration = _duration(trigger["ttl_ms"])
    return (
        f"已登记条件开仓，HL 成交价{trigger_path(trigger)}，有效期 {duration}。"
        "满足条件且通过风控后提交 IOC，成交以持仓记录为准"
    )


def _orders(row, cmd, orders, cancel, volume):
    if cmd.get("action") == "MANAGE":
        # Never average entry and exit prices or imply acceptance equals a fill.
        detail = [_management(cmd)]
        for action, name in (("ADD", "加仓"), ("REDUCE", "减仓")):
            qty = sum(o.filled for o in orders if o.action == action)
            if qty:
                detail.append(f"{name}实成 {_amount(qty)} BTC")
        if active := sum(o.active for o in orders):
            detail.append(f"{active} 笔委托仍有效")
        return "。".join(detail)
    if cmd.get("action") == "CANCEL" and cancel:
        # Report the observed canceled remainder, not the entire original size.
        row.update(price=_amount(cancel.limit_px), execution=cancel.execution)
        if row["outcome"] == "已执行":
            row["outcome"] = {"CANCEL_PENDING": "撤单中", "CANCELED": "已撤销", "FILLED": "已成交"}.get(
                cancel.status, "已执行"
            )
            if cancel.status == "CANCELED":
                row["qty"] = _amount(cancel.canceled)
        return ""
    if cmd.get("action") not in ("OPEN", "ADD", "REDUCE", "CLOSE"):
        return ""
    legs = cmd.get("legs", [cmd])
    qty = sum(Decimal(leg["qty"]) for leg in legs)
    routes = {leg["execution"] for leg in legs}
    row.update(
        qty=_amount(qty),
        execution=routes.pop() if len(routes) == 1 else None,
        price=legs[0]["limit_px"] if len(legs) == 1 else None,
    )
    detail = []
    if cmd.get("trigger") and row["outcome"] == "已执行":
        detail.append(_entry_condition(cmd["trigger"]))
    if len(legs) > 1:
        detail.append(
            "分笔委托 "
            + "、".join(f"{leg['execution']} {leg['qty']} BTC @ ${leg['limit_px']}" for leg in legs)
        )
    if not orders:
        return "。".join(detail)
    filled = sum(o.filled for o in orders)
    if any(o.status == "CANCEL_PENDING" for o in orders):
        row["outcome"] = "撤单中"
    elif any(o.awaiting_trigger for o in orders):
        row["outcome"] = "待触发"
    elif any(o.active for o in orders):
        row["outcome"] = (
            "部分成交"
            if filled
            else "待提交"
            if all(o.status == "PENDING" for o in orders)
            else "已挂单"
        )
    elif filled:
        enough = (
            cmd.get("complete_entry") and len(legs) == 1
            and filled * 10 >= qty * 9
        )
        row["outcome"] = "已成交" if filled >= qty else "建仓完成" if enough else "部分成交"
    else:
        row["outcome"] = "已撤销" if any(o.can_rest for o in orders) else "未成交"
    if any(o.origin == "EXPIRY" for o in orders):
        detail.append("撤单确认后按余量转 IOC 补单")
    if filled:
        avg = round(volume / filled, 2)
        detail.append(f"实成 {_amount(filled)} BTC，均价 ${avg:,.2f}")
    detail.extend(dict.fromkeys(_REASONS[o.reason] for o in orders if o.reason in _REASONS))
    return "。".join(detail)


def _month(now):
    date = datetime.fromtimestamp(now / 1000, _ZONE)
    month = date.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    next_month = (month + timedelta(days=32)).replace(day=1)
    return int(month.timestamp()) * 1000, int(next_month.timestamp()) * 1000


def _month_usage(tokens, start, now):
    # Count confirmed input + output only, including subsequently settled calls.
    first, through = _month(now)
    elapsed = now - max(first, start)
    projected = tokens + round(tokens * (through - now) / elapsed) if elapsed >= _DAY else None
    return dict(monthTokens=tokens, projected=projected)


def _usage_totals(rows, start, now):
    first, through = _month(now)
    complete = [r for r in rows if r["action"] != "PENDING" and r["source"] == "AI"]
    reviews = sum(r["action"] == "REVIEW" for r in complete)
    delayed = [r["latency"] for r in complete if r["action"] != "REVIEW" and r["latency"] is not None]

    def total(key):
        return sum(r[key] for r in complete if r[key] is not None)

    monthly = [r["tokens"] for r in complete if first <= r["time"] < through]
    return dict(
        count=len(complete) - reviews,
        reviews=reviews,
        tokens=total("tokens"),
        inputTokens=total("inputTokens"),
        outputTokens=total("outputTokens"),
        **_month_usage(sum(v for v in monthly if v is not None), start, now),
        avgLatency=round(sum(delayed) / len(delayed)) if delayed else None,
    )


def _decision(cid, frame, state, locate, result, late, costs):
    pending = not result
    action = result.get("action")
    if action not in _ACTIONS:
        action = "PENDING" if pending else "ERROR"
    code = result.get("reason")
    label = _REASON.get(code)
    rejected = result.get("outcome") == "REJECTED"
    if pending:
        outcome = "思考中"
    elif rejected:
        outcome = "超时" if code == "REPLY_TIMEOUT" else "已拒绝"
    else:
        outcome = "已执行"
    notes = result.get("notes", {})
    why = _text(notes.get("why")) or label or ("等待模型回复" if pending else "未记录判断依据")
    row = _record(
        cid,
        frame["time"],
        frame["trigger"],
        action,
        outcome,
        why,
        latency=result.get("delay_ms") if code != "INTERRUPTED" else None,
        nextMin=result.get("next_min"),
    )
    wake_note = _wake_detail(frame["touch"], frame["idle"], result)
    if neutral := _neutral_result(result):
        display, reason, detail = neutral
        row.update(action=display, outcome="未执行", reason=reason, detail=detail + wake_note)
        _bill(row, {"model": frame["model"], **result, **late}, costs)
        return row
    if issue := _reply_error(result):
        row.update(reason=issue[0], detail=issue[1] + wake_note)
        _bill(row, {"model": frame["model"], **result, **late}, costs)
        return row
    cmd = json.loads(state.identities.get("command/" + cid, "{}"))
    status = _orders(row, cmd, *locate(row, cmd, frame))
    details = [row["detail"]] if row["detail"] else []
    if rejected and why != label:
        details.append(label or "指令未通过校验")
    if status:
        details.append(status)
    for key, title in (("invalid_if", "失效条件"), ("review", "复核条件")):
        if value := _text(notes.get(key)):
            details.append(title + "为" + value)
    if row["action"] == "OPEN":
        if valid_entry_reference("basis_tf", notes.get("basis_tf")):
            details.append("判断周期 " + notes["basis_tf"])
        if valid_entry_reference("horizon_min", notes.get("horizon_min")):
            details.append(f"计划持有 {notes['horizon_min']} 分钟")
        if px := cmd.get("plan", {}).get("take_profit", {}).get("limit_px"):
            details.append("预挂止盈 $" + str(px))
        if levels := cmd.get("plan", {}).get("take_profits"):
            details.append(f"计划分 {len(levels)} 档止盈")
    if wake_note:
        details.append(wake_note)
    row["detail"] = "。".join(details) or None
    _bill(row, {"model": frame["model"], **result, **late}, costs)
    return row


def collect(store, cp, out, *, state=None):
    """Join compact decision evidence, execution, activation and receipts on stable IDs."""
    if state is None:
        state = store.state
    locate = _by_plan(state, store.db)
    frames, results, late, applied, styles = {}, {}, {}, {}, {}
    deferred = None
    for batch, entry in store.decision_log():
        previous, deferred = deferred, _deferred_wake(batch, entry)
        if item := entry.get("review_applied"):
            applied["review-" + item["id"]] = item
        if receipt := entry.get("late_receipt"):
            late[receipt["command_id"]] = receipt
        if result := entry.get("result"):
            results[result["command_id"]] = _display_result(store.db, batch, result)
        if cid := entry.get("request_id"):
            frame = entry["frame"]
            if (
                frame.get("session") != cp["recorder"]["session"]
                or not re.fullmatch(r"d-[0-9a-f]{64}", cid)
                or cid != "d-" + frame["snapshot_hash"]
                or cid in frames
            ):
                raise ValueError("WRONG_DASHBOARD_SESSION")
            wake = entry["wake"]
            trigger, touch = _display_wake(batch, entry, previous)
            frames[cid] = dict(
                time=wake["at_ms"],
                trigger=trigger,
                touch=touch,
                idle=not frame["held"] and bool(frame.get("idle_wait")),
                held=frame["held"],
                model=entry["model"],
                config_version=frame["config_version"],
            )
            # Only the dedicated, hashed user guidance slot can supply prior
            # and revised text. Never emit the system or market messages.
            messages = frame.get("messages") or []
            if (
                len(messages) == 3
                and messages[1].get("role") == "user"
                and frame["style_hash"] not in styles
            ):
                raw = messages[1]["content"]
                for header in (ROOT_PROMPT_HEADER, LEGACY_STYLE_HEADER):
                    if raw.startswith(header) and digest(raw) == frame["style_hash"]:
                        styles[frame["style_hash"]] = _text(raw[len(header) :], 8192) or None
    rows = []
    empty = set()
    out = Path(out)
    with ExitStack() as stack:
        costs = _costs(stack, cp, out)
        for cid, frame in frames.items():
            result = results.get(cid, {})
            if not result and cid != (cp.get("in_flight") or {}).get("command_id"):
                raise ValueError("MISSING_DASHBOARD_RESULT")
            if result and (
                cid != "d-" + result["snapshot_id"]
                or frame["model"] != result["model"]
                or frame["time"] != result["snapshot_ms"]
            ):
                raise ValueError("MISMATCHED_DASHBOARD_RESULT")
            if _empty_reply(result):
                empty.add(cid)
            row = _decision(cid, frame, state, locate, result, late.get(cid, {}), costs)
            rows.append(row)
        rows.extend(_reviews(out, cp, applied, styles, costs, empty))
        try:
            totals = token_totals.read(out, costs) if costs is not None else None
        except (sqlite3.Error, ValueError, KeyError, TypeError, OSError, OverflowError):
            totals = None
    _, since = history_scope.boundary(store.db, out, cp["recorder"]["session"])
    rows = [r for r in rows if r["time"] >= since]
    rows.sort(key=lambda item: item["time"], reverse=True)
    first = store.db.execute("SELECT recv_ms FROM batches ORDER BY id LIMIT 1").fetchone()[0]
    usage = _usage_totals(rows, first, cp["now"])
    if totals is not None:
        usage.update(_month_usage(totals.get(_month(cp["now"])[0], 0), first, cp["now"]))
    return dict(decisions=[r for r in rows if r["id"] not in empty], usage=usage)
