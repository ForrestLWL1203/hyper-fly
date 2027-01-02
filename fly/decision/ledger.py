"""Read-only decision facts from one committed paper state and its event delta."""

from collections import defaultdict
from dataclasses import replace
from decimal import Decimal, InvalidOperation, localcontext

from fly.add_guard import FRACTION, WINDOW_MS, allowance
from fly.ledger import Account, round_prices, value_account
from fly.margin import liquidation_price, max_leverage
from fly.execution_plan import pending_change, restore_room
from fly.matching import match_ioc
from fly.orders import ENTRY_WAIT_MS
from fly.precision import CONTEXT, ZERO, lot
from fly.risk import assess, closes_at_loss
from fly.state import State
from fly.valuation import exit_estimate, protection_estimate, stress_net
from .compact_orders import order_runs, remaining_targets


_MODE = {"RUNNING": "运行正常", "PAUSED": "暂停", "STOPPING": "平仓停机中", "STOPPED": "已停止"}
# Sizing guidance only. The matching engine always checks actual authorized prices.
_ENTRY_PRICE_ROOM = Decimal("0.005")
_ACTION = {
    "MANAGE": "组合调仓",
    "OPEN": "开仓",
    "ADD": "加仓",
    "REDUCE": "减仓",
    "CLOSE": "平仓",
    "IMMEDIATE_CLOSE": "立即全平",
    "IMMEDIATE_REDUCE": "立即减仓",
    "DEFENSIVE_TRIM": "防御减仓",
    "CANCEL": "撤单",
    "WAIT": "等待",
    "ADVERSE_ADD": "逆势加仓",
    "TREND_ADD": "顺势加仓",
    "TP": "止盈",
    "EXPOSURE_CORRECTION": "超限减仓",
    "MANUAL": "人工退出",
    "STYLE_SWITCH": "切换交易风格",
    "STOP": "止损",
    "PROTECT": "收紧保护",
    "LIQUIDATION": "强平",
    "FLAT": "仓位归零",
}
_REASONS = {
    "INVALID_LEVERAGE": "首仓杠杆须为正整数",
    "LEVERAGE_LIMIT": "杠杆超过合约分档上限",
    "LEVERAGE_MISMATCH": "撤换首仓须沿用本回合杠杆",
    "INVALID_ENTRY_TRIGGER": "条件开仓参数无效",
    "INVALID_FUNDING_RATE": "资金费率格式无效，未登记委托",
    "INVALID_TRIGGER_WINDOW": "条件开仓有效期无效",
    "TRIGGER_LIMIT": "限价未覆盖最终触发价",
    "TRIGGER_ALREADY_MET": "首个开仓条件已满足，未登记",
    "TRIGGER_EXPIRED": "条件开仓已到期",
    "TRIGGER_INVALIDATED": "条件开仓保护价已失效",
    "REPLAN": "组合调仓",
    "FILL_DURING_CANCEL": "撤单期间仓位变化",
    "CANCEL_UNCONFIRMED": "撤单未确认",
    "RESTORE_LIMIT": "超可重新授权的已减量",
    "PLAN_PENDING": "调仓待撤妥",
    "ENTRY_COMPLETION_ACTIVE": "首成自动补齐档仅可撤单",
    "RISK_BUDGET": "超预算",
    "APPROVED_IN_BUFFER": "动用缓冲",
    "REDUCE_LIMIT": "超过可减量",
    "IMMEDIATE_REDUCE": "主动减仓调整挂单",
    "TRIM_SATISFIED": "其他成交已满足减仓目标",
    "ADD_LIMIT": "超过加仓量",
    "ADD_NOT_ALLOWED": "加仓未授权",
    "PLAN_INVALID": "计划失效",
    "PLAN_UNKNOWN": "计划依据待确认，已冻结增仓",
    "ENTRY_CLOSE_CONFLICT": "入场收盘条件与计划失效条件冲突",
    "MISSING_PLAN_STATE": "缺少明确的计划有效性判断",
    "EXPOSURE_LIMIT": "敞口超限",
    "MARGIN_SHORTFALL": "保证金不足",
    "MIN_NOTIONAL": "低于最小名义额",
    "LOSS_EXIT_BLOCKED": "亏损全平受阻",
    "INCREASE_BLOCKED": "禁止增仓",
    "EXIT_PENDING": "待退出",
    "ORDER_CAPACITY": "委托总量超出处理容量，减少档数",
    "RECONCILING": "待核验或冻结",
    "PAUSE": "暂停",
    "NOT_RUNNING": "未运行",
    "USER": "主动撤单",
    "MANUAL_CANCEL": "人工撤单",
    "STALE_DECISION": "版本过期",
    "STALE_CONFIG": "配置过期",
    "EXPIRED": "已过期",
    "STALE_BOOK": "盘口失效",
    "STALE_MARK": "标记失效",
    "TRADE_GAP": "逐笔断流",
    "IDENTITY_CONFLICT": "编号冲突",
    "QUEUE_UNCERTAIN": "排队不明",
    "DATA_GAP": "断流",
    "IOC_REMAINDER": "IOC余量",
    "EXPIRY": "到期",
    "ENTRY_TIMEOUT": "首成满30秒",
    "ENTRY_ENOUGH": "已成至少90%，不补余量",
    "ENTRY_PRICE_MOVED": "补单超出限价或深度不足",
    "ENTRY_REDUCED": "已有减仓，取消补单",
    "AUTH_EXPIRED": "授权过期",
    "AUTH_REVOKED": "授权撤销",
    "RESIZE_TP": "调整止盈",
    "POST_ONLY_WOULD_TAKE": "挂单会吃单",
    "SELF_CROSS": "自成交冲突",
    "BOOK_UNAVAILABLE": "无盘口",
    "NOT_ACTIVE": "委托已失效",
    "FLAT": "空仓",
    "ROUND_ACTIVE": "回合未结束",
    "INVALID_TAKE_PROFIT": "止盈无效",
    "INVALID_STOP": "止损无效",
    "SIZE_ROUNDS_TO_ZERO": "数量不足一步",
    "INVALID_AUTH_WINDOW": "授权时限无效",
    "REUSED_PLAN": "回合编号已用",
    "PLAN_MISMATCH": "回合不符",
    "DUPLICATE_INTENT": "意图重复",
    "DUPLICATE_ORDER": "委托重复",
    "INVALID_STOP_DISTANCE": "止损距离无效",
    "INVALID_REPLACEMENT": "不能替换",
    "ALREADY_REPLACED": "已替换",
    "NO_REMAINDER": "无余量",
    "REPLACEMENT_TOO_LARGE": "替换量超限",
    "INVALID_PRICE": "价格无效",
    "FIRST_LIMIT": "首仓超限",
    "STOP_MARGIN": "保护前保证金不足",
    "ADVERSE_LIMIT": "逆势次数超限",
    "ADVERSE_PACE": "逆势加仓超出滚动额度",
    "MIXED_EXIT_INCREASE": "立即减仓不能同时增仓",
    "INVENTORY_PENDING": "待减仓或撤增仓单确认",
    "TRIM_TRIGGERED": "触发防御减仓",
    "DEFENSIVE_TRIM": "防御减仓",
    "TRIM_PENDING": "防御减仓执行中",
    "INVALID_TRIM": "防御触发价或减仓量无效",
    "ADD_PATH_CHANGED": "加仓方向条件已变",
    "PROFIT_FLOOR": "未守住利润底线",
    "PROFIT_REQUIRED": "滚仓需回合及余仓均净赚",
    "PROFIT_UNKNOWN": "退出利润未知",
    "PROFIT_DILUTION": "滚仓削弱利润保护",
    "STOP_NOT_TIGHTER": "保护价未收紧",
    "STOP_PRECISION": "保护价精度无效",
    "STOP_CROSSED": "已穿保护价",
    "RISK_CAP": "计划亏损超风格上限",
    "STOP_CONFLICT": "保护与委托冲突",
    "PROTECTION_LOST": "保护失效",
    "INVALID_MIN_PROFIT": "利润底线无效",
    "MISSING_STOP": "缺少有效保护价",
    "MISSING_RISK": "缺少有效计划预算",
}
_TRIGGERS = {
    "STOP_TRIGGERED": "止损触发",
    "LIQUIDATION_TRIGGERED": "强平触发",
    "ENTRY_INVALIDATED": "入场失效",
}
_ORDER_EVENTS = {
    "ENTRY_TRIGGERED": "条件开仓已触发，进入IOC校验",
    "EXPIRY_WAIT": "补单待核验",
    "RECONCILING": "回执待核验",
    "RECONCILED": "回执已核验",
    "AUTH_REVOKED": "补单授权已撤",
    "QUEUE_UNCERTAIN": "排队不明",
}
_EVENTS = {
    "EXIT_PENDING": "保护待退出",
    "LIQUIDATION_UNRESOLVED": "强平待退出",
    "CONFLICT": "编号冲突冻结",
    "RESUME_BLOCKED": "恢复失败",
    "TP_PENDING": "止盈待挂",
    "WAIT": "等待",
}


def order_refs(state: State) -> dict[str, str]:
    """Order insertion order is append-only and preserved by the checkpoint."""
    return {oid: f"o{i}" for i, oid in enumerate(state.orders, 1)}


def addition_history(state: State, plan_id=None):
    """Protected runs count intents. Legacy runs retain the command grouping."""
    additions, by_order, last = {}, {}, {}
    for oid, order in state.orders.items():
        if plan_id is not None and order.plan_id != plan_id:
            continue
        if order.parent:
            # Repricing and authorized expiry IOC belong to the source order.
            # Completing a partially filled OPEN never counts as a new ADD.
            row = by_order.get(order.parent)
            if row is None:
                continue
        elif order.origin == "AI" and order.action == "ADD":
            key = (order.plan_id, order.intent_id) if state.config.strategy else order.command_id
            row = additions.get(key)
            if row is None:
                previous = last.get(order.plan_id)
                prior_px = previous["mark"] if previous else order.entry_px
                row = dict(
                    plan_id=order.plan_id,
                    command_id=order.command_id,
                    at_ms=order.created_ms,
                    mark=order.reference_px,
                    adverse=order.usage == "ADVERSE_ADD",
                    interval_ms=order.created_ms - previous["at_ms"] if previous else None,
                    move_since_prior_add_bps=(
                        (order.reference_px / prior_px - 1) * 10000 if previous and prior_px else None
                    ),
                    requested=ZERO,
                    filled=ZERO,
                    remaining=ZERO,
                )
                if state.config.strategy:
                    row["intent_id"] = order.intent_id
                additions[key] = last[order.plan_id] = row
            row["requested"] += order.qty
        else:
            continue
        row["filled"] += order.filled
        row["remaining"] += order.remaining
        by_order[oid] = row
    return list(additions.values())


def _ago(ms):
    if ms < 1000:
        return f"{ms}ms前"
    if ms < 60_000:
        return f"{ms // 1000}秒前"
    if ms < 3_600_000:
        return f"{ms // 60_000}分钟前"
    return f"{ms // 3_600_000}小时{ms // 60_000 % 60}分钟前"


def _last_entry_fill(state):
    """Use ledger order for same-ms sweeps. A later reduction is not an entry."""
    plan = state.plan
    for fill in reversed(state.fills):
        if fill["plan_id"] != plan.plan_id:
            break
        if fill["side"] != plan.side:
            continue
        order = state.orders.get(fill.get("order_id"))
        action = "入场" if order is None else "加仓" if plan.counts_as_add(order) else "开仓"
        px = fill.get("px")
        if not px or not plan.started_ms <= fill["time_ms"] <= state.now:
            break
        text = f"上笔{action}成交{_n(px)} {_ago(state.now - fill['time_ms'])}"
        if state.fresh("Mark"):
            delta = (state.mark / px - 1) * 10000
            text += f" 标记较成交{'+' if delta > 0 else ''}{_n(delta, 2)}bp"
        return text
    return "本回合开加仓成交价未知"


def _additions(state):
    history = addition_history(state, state.plan.plan_id)
    if not history:
        return None
    last = history[-1]
    adverse = sum(row["adverse"] for row in history)
    text = f"独立加仓已批{len(history)}次(提交时逆势{adverse})"
    age = state.now - last["at_ms"]
    progress = f"已成{_n(last['filled'])}/{_n(last['requested'])} BTC"
    if state.config.strategy:
        return f"{text} 末档申报标记{_n(last['mark'])} {_ago(age)} {progress}"
    text += f" 上次{age}ms前 标记{_n(last['mark'])} {progress}"
    if state.fresh("Mark") and last["mark"]:
        text += f" 至今标记变动{_n((state.mark / last['mark'] - 1) * 10000, 2)}bp"
    return text


def can_cancel(order) -> bool:
    """A canceled resting order can still carry a revocable instruction during reconciliation."""
    if order.active:
        return order.status != "CANCEL_PENDING" or order.fallback_px is not None
    return order.status == "CANCELED" and order.reason == "EXPIRY" and order.fallback_px is not None


def _n(value, places=8):
    # Excursions can arrive as canonical JSON. Only emit formatted numbers.
    if type(value) not in (Decimal, str, int):
        return "未知"
    try:
        number = Decimal(value)
    except InvalidOperation:
        return "未知"
    if not number.is_finite() or number.adjusted() > CONTEXT.prec:
        return "未知"
    if not number:
        return "0"
    text = format(number, f".{places}f").rstrip("0").rstrip(".")
    if text in ("0", "-0"):
        return format(number, ".2E")
    return text


def _use(order):
    if order.origin in ("TP", "TP_LADDER"):
        return "止盈"
    label = _ACTION.get(order.usage or order.action, "委托")
    return label + {"EXPIRY": "到期补单", "REPLACE": "替换单"}.get(order.origin, "")


def trigger_path(trigger):
    """Only the authorized, alternating price comparisons, in observation order."""
    if "zone" in trigger:
        low, high = trigger["zone"]
        path = f"进入[${_n(low)},${_n(high)}]"
    else:
        up = trigger["operator"] == ">="
        prices = (trigger["value"], *trigger.get("then", ()))
        path = "→".join(
            ("≥" if up == (i % 2 == 0) else "≤") + "$" + _n(price)
            for i, price in enumerate(prices)
        )
        if "close_tf" in trigger:
            path = trigger["close_tf"] + "收盘" + path.replace("→", "→逐笔", 1)
    pct = trigger.get("min_flow_pct")
    if type(pct) is int:
        path += f" 且5m同向主动成交≥{pct}%"
    return path + ("，确认后提交" if trigger.get("on_close") else "")


def _pending_terms(state, o):
    if o.awaiting_trigger:
        t = o.trigger
        left = max(0, o.created_ms + t["ttl_ms"] - state.now)
        return (
            f"本地待触发，HL成交价依次{trigger_path(t)}，已达{o.trigger_step}/{1 + len(t.get('then', ()))}"
            f"，余{left}ms，未提交可撤，触发且通过风控后自动提交IOC"
        )
    arrive = state.timers["ARRIVE/" + o.order_id][0]
    text = f"在途{arrive - state.now}ms 截止余{o.valid_until_ms - state.now}ms"
    if o.trigger:
        if (state.now >= o.triggered_ms + state.config.order_latency_ms
                and (state.book is None or state.book_ms <= o.triggered_ms)):
            return f"条件已达，等待触发后的新盘口，最迟余{arrive - state.now}ms"
        text = "条件已达 " + text
    return text + (" 随仓有效" if o.position_bound else f" 挂{o.ttl}ms" if o.can_rest else "")


def _resting_terms(order, now):
    if order.position_bound:
        return "随仓有效，待恢复排队" if order.reason == "QUEUE_PAUSED" else "随仓有效"
    return f"挂单余{order.accepted_ms + order.ttl - now}ms"


def _order(state, order, ref):
    o, now = order, state.now
    side = "买" if o.side > 0 else "卖"
    text = f"{ref} {_use(o)} {o.execution}{side}余{_n(o.remaining)}@{_n(o.limit_px)}"
    if o.filled:
        text += f" 已成{_n(o.filled)}"
    if o.status == "PENDING":
        text += " " + _pending_terms(state, o)
    elif o.status == "CANCEL_PENDING":
        cancel = state.timers["CANCEL/" + o.order_id][0]
        text += f" 撤单在途{cancel - now}ms"
    else:
        text += " " + _resting_terms(o, now)
    if (
        o.can_rest and o.filled and o.primary_entry(state.plan)
        and (o.reason == "ENTRY_TIMEOUT" or (
            o.status == "PARTIAL" and o.accepted_ms + o.ttl == state.plan.started_ms + ENTRY_WAIT_MS
        ))
    ):
        text += " 首成30秒撤妥后不足90%尝试一次IOC补差"
        if o.fallback_px is not None:
            text += f" 限价{_n(o.fallback_px)}"
    elif o.fallback_px is not None and now < o.fallback_until:
        text += f" 到期撤余可转IOC@{_n(o.fallback_px)} 授权余{o.fallback_until - now}ms"
    elif o.can_rest and not o.position_bound:
        text += " 到期撤余" if o.status != "CANCEL_PENDING" else " 无补单"
    return text


def _compact_orders(state, live, refs):
    lines, groups = [], {}
    for batch in order_runs(state, live, refs):
        first = batch[0]
        ids = [refs[o.order_id] for o in batch]
        if len(batch) == 1 or not all(can_cancel(o) for o in batch):
            lines.extend(_order(state, o, ref) for o, ref in zip(batch, ids))
            continue
        name = "g" + ids[0][1:]
        groups[name] = ids
        side = "买" if first.side > 0 else "卖"
        step = batch[1].limit_px - first.limit_px
        terms = (_pending_terms(state, first) if first.status == "PENDING"
                 else _resting_terms(first, state.now))
        if not first.position_bound:
            terms += " 到期撤余"
        lines.append(
            f"{name}({ids[0]}–{ids[-1]}含首尾) {_use(first)} {first.execution}{side}"
            f"{len(batch)}档各余{_n(first.remaining)}@{_n(first.limit_px)}至{_n(batch[-1].limit_px)}"
            f"步{_n(step)} {terms}"
        )
    return lines, groups


def _exit(state):
    if not state.fresh("Book"):
        return "盘口失效，退出无法试算"
    a, plan, book = state.account, state.plan, state.book
    levels = book.bids if a.qty > 0 else book.asks
    fills = match_ioc(book, -plan.side, abs(a.qty), levels[-1][0], consume=False)
    qty = sum((q for _, q in fills), ZERO)
    total = sum((px * q for px, q in fills), ZERO)
    fee = total * state.config.taker_rate
    side = "卖" if a.qty > 0 else "买"
    text = f"盘口全平试算{side}{_n(qty)}"
    if qty:
        text += f"@{_n(total / qty, 6)} 费{_n(fee)}"
    if qty < abs(a.qty):
        return text + f" 深度缺{_n(abs(a.qty) - qty)} BTC"
    net = plan.side * (total - a.cost) - plan.entry_fees_left - fee
    text += f" 余仓净{_n(net)}"
    if (
        state.execution_version == 1
        and not plan.exit_reason
        and closes_at_loss(a, plan, fills, state.config.taker_rate)
    ):
        text += " 当前IOC亏损全平受阻"
    return text


def _observation(state, excursions):
    plan = state.plan
    item = next((r for r in excursions if r.get("plan_id") == plan.plan_id), None)
    if item:
        times = (item.get(k) for k in ("peak_net_ms", "mfe_ms", "mae_ms", "peak_exit_ms"))
        if item.get("closed_ms") is not None or any(
            t is not None and (type(t) is not int or t > state.now) for t in times
        ):
            return None
    return item


def _performance(state, item, floating):
    plan = state.plan
    text = f"浮盈亏{_n(floating)}" if state.fresh("Mark") else "浮盈亏未知"
    if item is None:
        # With no observation series, recover only this open round's bookings.
        # A cash delta may contain late settlements from earlier rounds.
        realized = fees = ZERO
        for fill in reversed(state.fills):
            if fill["plan_id"] != plan.plan_id:
                break
            realized += fill["realized"]
            fees += fill["fee"]
        funding = sum((f["amount"] for f in state.funding if f["plan_id"] == plan.plan_id), ZERO)
        net = realized - fees + funding + floating if state.fresh("Mark") else None
        return text + f" 回合净{_n(net)} 手续费{_n(fees)} 资金费净{_n(funding)} 峰谷及回吐未知"
    net = item.get("net_usd") if state.fresh("Mark") else None
    giveback = item.get("giveback_usd") if state.fresh("Mark") else None
    return (
        text + f" 浮盈亏高/低{_n(item.get('mfe_usd'))}/{_n(item.get('mae_usd'))}"
        f" 回合净{_n(net)} 峰{_n(item.get('peak_net_usd'))} 回吐{_n(giveback)}"
        f" 手续费{_n(item.get('fees'))} 资金费净{_n(item.get('funding'))}"
    )


def _protection(state, live, add_left, adverse_left, *, compact=False):
    p = state.plan
    if state.config.strategy:
        text = f"保护v{p.protection_version} 标记止损{_n(p.stop)}"
        if state.account.qty and state.fresh("Mark"):
            distance = p.side * (state.mark - p.stop)
            text += f" 距止损{_n(distance)}美元/BTC({_n(distance * 100 / state.mark, 3)}%)"
        if p.first_fill_px is None and not p.exit_reason:
            text += " 待首成生效，先触及则撤入场"
        if p.protection_hold:
            text += f" 暂停增仓({_REASONS.get(p.protection_hold, '保护不足')})"
        if p.profit_floor is not None:
            text += f" 压力利润底线{_n(p.profit_floor)}"
    elif p.first_fill_px is None:
        text = f"预计止损{_n(p.stop)} 未锁定 距首笔{_n(p.stop_distance_usd)} USD/BTC"
    else:
        text = f"硬止损锁定{_n(p.stop)}"
    if p.exit_reason:
        cause = _ACTION.get(p.exit_reason, "保护")
        if p.first_fill_px is None and p.exit_reason == "STOP":
            cause = "入场失效"
        elif p.exit_reason in ("STOP", "LIQUIDATION"):
            cause += "已触发"
        return text + " " + cause + (" 待退出" if state.account.qty else " 待结清")
    if p.first_fill_px is not None:
        text += " 未触发"
        if state.execution_version == 2 and state.account.qty and not state.config.strategy:
            # Same remaining inventory and fee basis as the IOC preview. A
            # comparison at the trigger is hypothetical, never an execution cap.
            a = state.account
            estimate = (
                a.unrealized(p.stop) - p.entry_fees_left - abs(a.qty) * p.stop * state.config.taker_rate
            )
            text += f" 若按硬线成交余仓估净{_n(estimate, 6)}USD(含交易费，未计滑点和资金费)"
    if p.adjustment:
        text += " 组合调仓待撤妥并重验"
    if p.mandate:
        return text + (" 原计划增量已撤权" if p.mandate["revoked"] else " 仅原计划可增仓")
    if compact and p.ladder and (targets := remaining_targets(state, _n)):
        text += targets
    elif p.ladder and p.started_ms is None:
        text += " 首成按实仓依次止盈" + "/".join(
            f"{_n(t['qty'])}@{_n(t['limit_px'])}" for t in p.ladder)
    elif not any(o.origin == "TP" for o in live):
        if not p.tp and not (state.config.strategy and any(o.reduce_only for o in live)):
            text += " 无预设止盈"
        elif p.tp:
            status = "待挂" if p.tp_refresh or p.first_fill_px is None else "未挂"
            text += f" 预设止盈{_n(p.tp['limit_px'])}{status}"
            if compact:
                text += ("随仓有效" if "rest_ttl_ms" not in p.tp else
                         f"余{max(0, p.tp_until - state.now)}ms" if p.tp_until
                         else f"首成起{p.tp['rest_ttl_ms']}ms")
    if p.trim_pending:
        return text + " 防御减仓期间禁增仓"
    if state.config.strategy and pending_change(live):
        return text + " 待减仓或撤单确认，暂禁增仓"
    if p.validity == "invalid":
        return text + " 原计划失效，禁止增仓"
    if p.validity == "unknown":
        return text + " 增仓冻结，额度仅供重新授权试算"
    if p.dynamic_add:
        if state.manage_paused:
            text += " 禁独立加仓"
        elif state.account.qty:
            text += " 逐次核算加仓" + ("" if adverse_left else " 逆势额度已用或预占")
    elif (not state.manage_paused and state.config.strategy and
            add_left < lot(state.config.sz_decimals) and restore_room(state)):
        text += " 原加仓额度已用或预占"
    elif state.manage_paused or add_left < lot(state.config.sz_decimals):
        text += " 禁独立加仓" if state.execution_version == 2 else " 禁加仓"
    else:
        adverse = p.adverse and adverse_left != 0
        text += f" 加仓授权余{_n(add_left)}" + (" 可逆势" if adverse else " 仅顺势")
        if state.account.qty and not adverse and p.side * (state.mark - state.account.entry_px) < 0:
            text += " 当前逆势禁加"
    return text


def _actions(state, available, reducible, add_left, risk, cancelable, adverse_left=None):
    actions = ["WAIT"]
    p, a = state.plan, state.account
    ready = (state.mode == "RUNNING" or state.manage_paused) and not state.frozen and not state.receipts
    closing = any(o.usage in ("IMMEDIATE_CLOSE", "IMMEDIATE_REDUCE") for o in state.live())
    if (
        state.config.strategy
        and ready
        and not closing
        and a.qty
        and not p.exit_reason
        and state.fresh("Mark")
        and not p.triggered(state.mark)
    ):
        actions.append("PROTECT")
    if ready and not closing and state.fresh("Book") and not (p and p.exit_reason):
        increase = (
            state.mode == "RUNNING" and state.fresh("Mark") and state.band == "NORMAL" and available > 0
        )
        if not p and increase and sum(state.config.budget(a.cash)) > state.config.funding_reserve:
            actions.append("OPEN")
        if a.qty:
            if (
                increase
                and not p.mandate
                and p.validity != "invalid"
                and not p.trim_pending
                and not (state.config.strategy and pending_change(state.live()))
                and not p.protection_hold
                and risk.approved
                and (state.config.strategy or risk.used < risk.target + risk.buffer)
                and (p.dynamic_add or add_left >= lot(state.config.sz_decimals))
                and ((p.adverse and adverse_left != 0) or p.side * (state.mark - a.entry_px) >= 0)
            ):
                actions.append("ADD")
            if (reducible > 0 or state.config.strategy) and abs(a.qty) > lot(state.config.sz_decimals):
                actions.append("REDUCE")
            if state.execution_version == 2 or reducible == abs(a.qty):
                actions.append("CLOSE")
    if cancelable:
        actions.append("CANCEL")
    return actions


def _fills(state, order, ref, rows):
    qty = sum(row["qty"] for row in rows)
    avg = sum(row["qty"] * row["px"] for row in rows) / qty
    fee = sum(row["fee"] for row in rows)
    start, end = state.now - rows[0]["time_ms"], state.now - rows[-1]["time_ms"]
    age = f"{start}~{end}" if start != end else str(start)
    role = "maker" if rows[0]["role"] == "maker" else "taker"
    mixed = order.execution == "GTC" and any(row["role"] != role for row in rows)
    if mixed:
        role = "GTC"
    side = "买" if order.side > 0 else "卖"
    status = "全部成交" if order.filled == order.qty else "部分成交"
    text = f"{ref} {_use(order)}{status} {age}ms前 {role}{side}{_n(qty)}@{_n(avg, 6)} 费{_n(fee)}"
    if mixed:
        for kind in ("taker", "maker"):
            part = [row for row in rows if row["role"] == kind]
            text += f" {kind}{_n(sum(r['qty'] for r in part))}费{_n(sum(r['fee'] for r in part))}"
    if qty != order.filled:
        text += f" 累计{_n(order.filled)}"
    if order.reduce_only:
        text += f" 毛盈亏{_n(sum(row['realized'] for row in rows))}"
    return text


def _funding(state, row):
    # Resolve only settlements in the delta. An old round can receive a
    # settlement after the subsequent round has already started.
    pid = row["plan_id"]
    if not row["qty"]:
        owner = "空仓"
    elif state.plan and state.plan.plan_id == pid:
        owner = "本回合"
    else:
        index = next(
            (len(state.rounds) - i for i, r in enumerate(reversed(state.rounds)) if r["plan_id"] == pid),
            None,
        )
        owner = f"已结束回合{index}" if index else "旧回合"
    return owner + ("迟到" if row["late"] else "") + f"资金费净{_n(row['amount'])}"


def _changes(state, records, refs):
    # Emit each interval total at its last fill, in ledger order. A cancel
    # request or trigger between two prints must still remain visible.
    groups = defaultdict(list)
    for row in records:
        if row["kind"] == "FILL":
            groups[row["order_id"]].append(row)

    changes, reported = [], set()
    for row in records:
        kind, oid, code = row["kind"], row.get("order_id"), row.get("reason")
        ref = refs.get(oid)
        reason = _REASONS.get(code, _ACTION.get(code, "原因未知"))
        text = None
        if kind == "FILL" and row is groups[oid][-1]:
            text = _fills(state, state.orders[oid], ref, groups[oid])
        elif kind == "PLAN_VALIDITY":
            text = f"计划状态{row['previous']}→{row['validity']}"
        elif kind == "MANDATE_BOUNDARY":
            text = f"原计划边界触发 {code}" + (f" 观察价{_n(row['px'])}" if "px" in row else "")
        elif kind == "MANDATE_REVOKED":
            text = f"原计划增量已撤权 {code}"
        elif kind == "ENTRY_UNCONFIRMED":
            cause = {"FLOW_BELOW_MIN": "同向主动成交不足", "FLOW_UNAVAILABLE": "主动成交缺测",
                     "CLOSE_UNAVAILABLE": "缺少有效收盘", "ZONE_SKIPPED": "跳过区间"}.get(code)
            if cause:
                text = f"{ref} 条件途中{cause}，当时成交价{_n(row['observed'])}"
        elif kind == "PLAN_ABORTED":
            text = f"调仓后续未下单({reason})，已撤及已收紧有效"
        elif kind == "PLAN_APPLIED":
            text = "调仓已受理，按实际委托与成交复核"
        elif kind == "ORDER_END" and row["canceled"]:
            order = state.orders[oid]
            text = f"{ref} {_use(order)}已撤{_n(row['canceled'])}({reason})"
            if order.trigger and not order.filled:
                steps = 1 + len(order.trigger.get("then", ()))
                text += (f" 原授权{trigger_path(order.trigger)}，已达{order.trigger_step}/{steps}，"
                         f"限价{_n(order.limit_px)}，未成交，授权已结束")
        elif kind == "CANCEL_REQUEST":
            text = f"{ref} 申请撤单({reason})"
        elif kind == "CLOSE_RESIZED":
            text = f"{ref} 抵达时按余仓调整全平量{_n(row['requested'])}→{_n(row['qty'])}"
        elif kind == "TARGET_RESIZED":
            text = f"{ref} {_use(state.orders[oid])}按余仓缩量，余挂{_n(row['remaining'])}BTC"
        elif kind == "REJECTED":
            text = f"{_ACTION.get(row.get('action'), '委托')}被拒({reason})"
            if code == "ADVERSE_PACE" and "available" in row:
                text += f" 申请{_n(row['requested'])} 当时逆势可加至多{_n(row['available'])}BTC"
            elif "available" in row:
                text += f" 当时可减{_n(row['available'])}"
            if state.config.strategy and "max_qty" in (row.get("risk") or {}):
                text += f" 按原方案当时最多{_n(row['risk']['max_qty'])} BTC，重试须复核"
        elif kind == "APPROVED" and code == "APPROVED_IN_BUFFER":
            text = f"审批动用缓冲{_n(row['risk']['buffer_used'])}"
        elif kind == "PROTECTION_LOST":
            text = f"保护复核未通过({reason})，暂停增仓"
        elif kind == "PROTECTION_RESTORED":
            text = "保护复核通过，解除本项限制"
        elif kind == "PROTECTION_TIGHTENED":
            text = (
                f"标记止损已收紧{_n(row['prior_stop'])}→{_n(row['stop'])}"
                f" 保护v{_n(row['protection_version'])}"
            )
        elif kind in _TRIGGERS:
            text = f"{_TRIGGERS[kind]} 标记{_n(row['mark'])} 止损{_n(row['stop'])} 净仓{_n(row['qty'])}"
        elif kind == "MARK_GAP_STOP":
            text = (f"标记价缺失，HL盘口持续越过止损{_n(row['stop'])}，"
                    f"按可成交侧{_n(row['best_px'])}触发保护退出")
        elif kind == "ROUND_CLOSED":
            reported.clear()
            text = f"回合已结束({_ACTION.get(code, '未知')}) 净{_n(row['net'])} USD"
            if row["uncertain"]:
                text += " 含数据缺口"
        elif kind == "FUNDING":
            text = _funding(state, row)
        elif kind == "EXPENSE":
            text = f"另计成本{_n(row['amount'])}"
        elif kind == "CONTROL":
            text = _MODE.get(row["mode"], "运行状态未知")
        elif kind == "STRATEGY_CHANGED":
            name = "保守型" if row["strategy"] == "conservative" else "积极型"
            status = "旧仓已平，当前空仓" if row["flattened"] else "当前空仓"
            text = f"已切换至{name}，{status}。旧决策和交易计划已失效，请根据新盘口独立判断。"
        elif kind == "CONFIG":
            text = f"配置更新v{row['version']}"
        elif kind == "TP_UNAVAILABLE":
            text = f"止盈失败({reason})"
        elif kind == "EXPIRY_SKIPPED":
            text = f"{ref} 到期补单跳过({reason})"
        elif kind == "RESTING" and row.get("note") == "QUEUE_UNKNOWN":
            text = f"{ref} 排队位置未知"
        elif kind in _ORDER_EVENTS:
            text = f"{ref} {_ORDER_EVENTS[kind]}"
        elif kind in _EVENTS and kind not in reported:
            text = _EVENTS[kind]
            if kind in ("EXIT_PENDING", "LIQUIDATION_UNRESOLVED", "TP_PENDING"):
                reported.add(kind)
        if text:
            changes.append(text)
    return changes


def _reserves(state, live):
    """A revoked resting order may still have an authorized, reconciling IOC remainder."""
    if not state.config.strategy or not state.receipts:
        return live
    result = list(live)
    for o in state.orders.values():
        if (
            not o.active
            and not o.reduce_only
            and can_cancel(o)
            and o.canceled
            and state.now < o.fallback_until
        ):
            result.append(
                replace(
                    o,
                    status="PENDING",
                    execution="IOC",
                    limit_px=o.fallback_px,
                    fallback_px=None,
                    canceled=ZERO,
                )
            )
    return result


def _last_exit(state, last):
    """Facts survive subsequent WAITs and expired entry authorizations."""
    if not last.get("plan_id") or last["plan_id"] == state.seed_plan:
        return None
    trades = []
    for fill in reversed(state.fills):
        if fill["plan_id"] != last["plan_id"]:
            break
        trades.append(fill)
    trades.reverse()
    prices = round_prices(trades)
    if not prices:
        return None
    final = state.orders[trades[-1]["order_id"]]
    reason = last["reason"]
    if reason == "FLAT":
        reason = "TP" if final.origin in ("TP", "TP_LADDER") else final.usage or final.action
    side = "多" if trades[0]["side"] > 0 else "空"
    fees = sum((f["fee"] for f in trades), ZERO)
    text = (
        f"上轮{side}仓{_ACTION.get(reason, '退出')} 距今{(state.now - last['closed_ms']) // 60000}分钟"
        f" 加权进出均价{_n(prices['entry_avg'], 6)}→{_n(prices['exit_avg'], 6)}"
        f" 全程手续费{_n(fees)} 账本净{_n(last['net'])}USD"
    )
    if last.get("uncertain"):
        text += "（行情有缺口，不作绩效比较）"
    if reason == "TP":
        text += " 同向重开说明新增依据，核算再次进出成本，勿机械追回"
    return text


def _last_stop(state):
    """Describe just the preceding stopped round, using the fills known now."""
    if not state.rounds or state.rounds[-1]["reason"] != "STOP":
        return None
    last = state.rounds[-1]
    paid = total = qty = ZERO
    for row in reversed(state.fills):
        if row["plan_id"] != last["plan_id"]:
            break
        paid += row["fee"]
        order = state.orders[row["order_id"]]
        if order.usage == "STOP":
            side = "多" if row["side"] < 0 else "空"
            total += row["qty"] * row["px"]
            qty += row["qty"]
    if not qty:
        return None
    avg = total / qty
    move = (state.mark / avg - 1) * 10000 if state.fresh("Mark") else None
    trigger = f" 触发价{_n(last['stop'])}" if "stop" in last else ""
    closed = last.get("closed_ms")
    age = ""
    if type(closed) is int and 0 <= closed <= state.now:
        age = f" 距今{(state.now - closed) // 60000}分钟"
    return (
        f"上轮{side}仓止损{trigger} 成交均价{_n(avg, 6)} 全程手续费{_n(paid)}"
        f" 此后标记较成交价{_n(move, 2)}bp{age}，同向重入须有新依据"
    )


def _exit_lines(state, trial, item, floating):
    """Never subtract a book exit from a peak measured at the mark."""
    net, qty = trial["round_net"], trial["filled_qty"]
    result = f"浮盈亏{_n(floating if state.fresh('Mark') else None)}(标记)"
    result += (
        f" 本轮已入账净{_n(trial['booked'])}"
        f" (含手续费{_n(trial['fees'])} 已结资金费净{_n(trial['funding'])})"
    )
    if item:
        result += f" 浮盈亏高/低{_n(item.get('mfe_usd'))}/{_n(item.get('mae_usd'))}"
        if item.get("peak_exit_ms") is None and item.get("peak_net_ms") is not None:
            result += f" 标记净峰{_n(item.get('peak_net_usd'))}"
    if not state.fresh("Book"):
        return result + " 盘口失效，即平净/回吐未知"
    result += f" 即平可成{_n(qty)}"
    if qty:
        result += f"@{_n(trial['avg_px'], 6)} 费{_n(trial['fee'])}"
    if net is None:
        return result + f" 深度缺{_n(abs(state.account.qty) - qty)} BTC，整回合即平净/回吐未知"
    result += (
        f" 余仓净{_n(trial['remaining_net'])} 回合即平净{_n(net)}"
        f" 即平后累计{_n(trial['closed_net'] + net)}"
    )
    if item and item.get("peak_exit_ms") is not None and _n(item.get("peak_exit_usd")) != "未知":
        peak = max(net, Decimal(item["peak_exit_usd"]))
        result += f" 即平峰{_n(peak)} 回吐{_n(peak - net)}"
    else:
        result += " 即平峰/回吐未知"
    return result


def _first_size(state, levels):
    """Shared by size and IOC previews under the decision decimal context."""
    price = next((px for px, size in levels if size > ZERO), None)
    if price is None:
        return None, ZERO
    cfg = state.config
    cap = state.account.cash * min(cfg.first_multiple, cfg.contract_leverage)
    step = lot(cfg.sz_decimals)
    qty = (cap // (price * (1 + _ENTRY_PRICE_ROOM) * step)) * step
    return price, qty


def first_size_hint(state):
    """Size at a higher notional price on either side, including improved short fills."""
    cfg = state.config
    with localcontext(CONTEXT):
        cash = state.account.cash
        examples = []

        def quote(side, levels):
            price, qty = _first_size(state, levels)
            if price is None:
                return f"{side}缺报价"
            if qty * price < cfg.min_notional:
                return f"{side}预留后不足最小名义额"
            notional = qty * price
            fee = notional * cfg.taker_rate
            assumed = Account(cash, cash=cash - fee, qty=qty if side == "多" else -qty, cost=notional)
            liq = liquidation_price(assumed, price, cfg.tiers)
            examples.append(f"{side}{_n(liq, 2) if liq is not None else '无正价'}")
            return f"{side}{_n(qty)}BTC@{_n(price)}"

        text = (
            f"首仓qty参考(按报价上浮{_n(_ENTRY_PRICE_ROOM * 100)}%留量) "
            f"{quote('多', state.book.asks)} {quote('空', state.book.bids)}。"
            "勿再乘杠杆。限价、补单或预计成交价超出预留须缩量，另核止损预算含费用及滑点"
        )
        if examples:
            text += "。假设按上述报价及数量一次吃入(含开仓费、不计滑点)，强平标记价≈" + "/".join(examples)
        if examples and cfg.strategy == "aggressive" and state.fresh("Mark"):
            # The model chooses the stop. Express costs per BTC without
            # anchoring that choice to a fixed stop width or position size.
            fees = state.mark * 2 * cfg.taker_rate
            stress = state.mark * cfg.stress_bps / 10000
            text += (
                f"。按现标记粗估每BTC双吃费{_n(fees, 2)}、止损另计压力滑点{_n(stress, 2)}USD。"
                "风险可开量≈扣预留后预算÷(止损价差+双吃费+压力滑点)，按实际价复算并向下取整至步长"
            )
        return text


def _contract_line(state, view):
    cfg, account = state.config, state.account
    tiers = "、".join(
        f"≥{_n(t['lowerBound'])}限{_n(t['maxLeverage'])}×"
        for t in cfg.tiers
    )
    text = f"HL名义USD分档 {tiers}，维持率=1/(2×档位上限)，跨档累进"
    if not account.qty:
        return text + "。毛盈亏=方向×价差×BTC数量，与所选杠杆无关"
    text += (
        f"。现档上限{_n(max_leverage(view['notional'], cfg.tiers))}×"
        f" 初始保证金{_n(view['margin'], 2)} 维持保证金{_n(view['maintenance'], 2)}"
    )
    if not state.fresh("Mark"):
        return text + " 标记失效，强平距离未知"
    if state.effective_leverage > max_leverage(view["notional"], cfg.tiers):
        text += " 杠杆超出现档，禁增仓，可减仓或退出"
    price = liquidation_price(account, state.mark, cfg.tiers)
    if price is None:
        return text + " 现仓无正数强平价"
    side = 1 if account.qty > 0 else -1
    distance = side * (state.mark - price) / state.mark * 100
    return text + f" 现仓强平标记价≈{_n(price, 2)} 距标记{_n(distance, 2)}%"


def _strategy_lines(state, view, increases, item, strategy_since):
    cfg, a, p = state.config, state.account, state.plan
    trial = exit_estimate(state)
    closed = trial["closed_net"]
    style = "保守型" if cfg.strategy == "conservative" else "积极型"
    text = f"{style} 初始{_n(a.initial_cash)} 已平累计{_n(closed)}"
    if a.expenses:
        text += f" 另计成本{_n(a.expenses)}"
    text += " (不含模型费)"
    recent = [
        row for row in state.rounds[-3:]
        if type(row.get("closed_ms")) is int and 0 <= state.now - row["closed_ms"] <= 12 * 3_600_000
        and row.get("opened_ms", 0) >= strategy_since
    ]
    if recent:
        text += " 12h内最近回合净(旧→新)" + "/".join(
            "未知" if row.get("uncertain", True) else _n(row.get("net"), 4) for row in recent
        )
        if any(row.get("uncertain", True) for row in recent):
            text += " 未知表示行情有缺口，不计绩效比较"
    if p:
        text += f" 回合起始{_n(p.start_equity)}"
        text += f" 首仓≤{_n(cfg.first_multiple)}倍即{_n(p.start_equity * cfg.first_multiple)}"
        if p.opening_notional:
            text += f" 已开{_n(p.opening_notional)}"
        cap = min(cfg.exposure_target, state.effective_leverage) * max(ZERO, view["equity"])
        pending = sum((o.remaining * max(px for px, _ in o.routes(cfg)) for o in increases), ZERO)
        room = max(ZERO, cap - view["notional"] - pending)
        if state.effective_leverage > max_leverage(view["notional"], cfg.tiers):
            room = ZERO
        text += f" 总名义≤{_n(cap, 4)} 待增占{_n(pending)} 理论余{_n(room, 4)}"
    else:
        text += f" 首仓≤{_n(cfg.first_multiple)}倍权益"
    text += f" 逆势上限{cfg.adverse_limit}次"
    adverse_left = None
    if p:
        intents = {o.intent_id for o in increases if o.add_kind == "ADVERSE"}
        if a.qty:
            # Remaining opening legs can become independent adverse fills
            # once the primary opening intent is known.
            for o in increases:
                if p.counts_as_add(o) and (
                    p.side * (state.mark - a.entry_px) < 0
                    or any(p.side * (px - a.entry_px) < 0 for px, _ in o.routes(cfg))
                ):
                    intents.add(o.intent_id)
        reserved = len(intents - p.adverse_intents)
        if not p.primary_intent and not a.qty:
            reserved += max(0, sum(o.opening for o in increases) - 1)
        used = len(p.adverse_intents)
        adverse_left = (max(0, cfg.adverse_limit - used - reserved)
                        if p.adverse and p.validity != "invalid" else 0)
        text += f" 已用{used} 预占{reserved}"
        if not p.mandate:
            text += f" 可用{adverse_left}"
    lines = [text]
    if not p:
        if state.rounds and state.rounds[-1].get("opened_ms", 0) >= strategy_since:
            if stop := _last_stop(state):
                net = state.rounds[-1].get("net")
                lines.append(stop + (f" 账本净{_n(net)}USD" if net is not None else ""))
            elif recent and recent[-1] is state.rounds[-1] and (exit_line := _last_exit(state, recent[-1])):
                lines.append(exit_line)
    elif a.qty:
        lines.append(_exit_lines(state, trial, item, view["unrealized"]))
        if p.trim:
            status = "执行中" if p.trim_pending else "待触发"
            lines.append(f"防御减仓{status} 标记{p.trim['mark_px']} 剩余{p.trim['qty']}BTC")
        if p.adverse and adverse_left and not (p.mandate or p.exit_reason or p.trim_pending) and state.mode == "RUNNING":
            pace = allowance(state, increases)
            lines.append(
                f"近{WINDOW_MS // 60000}分钟逆势已成{_n(pace.filled)} 在途{_n(pace.pending)}"
                f" 合计限{_n(pace.cap)}(现仓扣除窗口逆势成交后×{FRACTION:.0%})"
                f" 可新增≤{_n(pace.remaining)}BTC，另受"
                + ("风控限制" if p.dynamic_add else "总授权和风险限制")
            )
            if not pace.remaining:
                adverse_left = 0
    if p and (a.qty or increases):
        text = ""
        if a.qty:
            estimate = protection_estimate(state, booked=trial["booked"])
            pressure = estimate["stress_net"]
            lines.append(
                f"现仓回合净保本成交价{_n(estimate['break_even'])} 压力保本止损价{_n(estimate['stress_break_even'])}"
                f" 按现止损成交净{_n(estimate['stop_net'], 4)}USD(含已结资金费及交易费)"
            )
            text = f"现仓压力退出回合净{_n(pressure)} 届时累计{_n(closed + pressure)}"
            if trial["round_net"] is not None:
                delta = trial["round_net"] - pressure
                text += f" 较即平{'少' if delta >= 0 else '多'}{_n(abs(delta))}"
        if increases:
            full = stress_net(state, p.stop, increases, all_filled=True)
            text += f" 待增全成压力回合净{_n(full)} 届时累计{_n(closed + full)}"
        if a.qty:
            worst = stress_net(state, p.stop, increases) if increases else pressure
            if increases:
                text += " 含待增风险"
            text += " 压力下" + ("已锁利" if worst > 0 else "仅保本" if not worst else "未保本")
        lines.append(text.strip() + " (估计非保证)")
    return lines, adverse_left


def project(state: State, records, excursions=(), *, compact=False, strategy_since=0) -> dict:
    """Project only current facts and the unacknowledged Store.records interval."""
    with localcontext(CONTEXT):
        cfg, a, p = state.config, state.account, state.plan
        compact = compact and state.execution_version == 2 and bool(cfg.strategy)
        refs = order_refs(state)
        live = state.live()
        # Same account and scenario inputs as fly.report.summary, without
        # auditing every historical execution and command on each wake.
        possible = _reserves(state, live)
        risk = assess(a, cfg, p, state.mark, possible) if p else None
        reserved = risk.reserved if risk else ZERO
        view = value_account(a, state.mark or Decimal(1), state.effective_leverage, cfg.tiers, reserved)
        equity, available = view["equity"], view["available"]
        reducible = max(ZERO, abs(a.qty) - sum((o.remaining for o in live if o.reduce_only), ZERO))
        add_left = ZERO
        if p and not p.dynamic_add:
            pending = sum((o.remaining for o in possible if p.counts_as_add(o)), ZERO)
            add_left = max(ZERO, p.max_added - p.added - pending)

        mode = "运行中" if state.mode == "RUNNING" and state.frozen else _MODE[state.mode]
        if state.manage_paused:
            mode = "暂停开仓与加仓，仅管理现有持仓"
        flags = [mode, f"账户v{state.version} 配置v{state.config_version}"]
        if state.frozen:
            flags.append("冻结")
        if state.band != "NORMAL":
            flags.append({"BUFFER": "敞口缓冲区", "HARD": "超硬限", "LIQUIDATION": "强平区"}[state.band])
        if not state.fresh("Mark"):
            flags.append("标记失效" + ("，沿用旧价估值" if a.qty else ""))
        if not state.fresh("Book"):
            flags.append("盘口失效")
        if "Trade" in state.gaps:
            flags.append("逐笔断流禁ALO/GTC" if cfg.strategy else "逐笔断流禁ALO")
        elif p and p.exit_book_after_ms is not None:
            flags.append("待新盘口恢复排队，暂禁ALO/GTC")
        if p and p.uncertain:
            flags.append("回合含数据缺口")
        if equity == available:
            flags.append(f"权益/可用{_n(equity, 2)}")
        else:
            flags.append(f"权益{_n(equity, 2)} 可用{_n(available, 2)}")
        flags.append(f"预占{_n(reserved, 6)} USD")
        if a.qty:
            side = "多" if a.qty > 0 else "空"
            held = (state.now - p.started_ms) // 1000
            flags.append(f"{side}{_n(abs(a.qty))} BTC 均价{_n(a.entry_px, 6)} 持有{held}秒")
            inventory = "可挂减仓" if cfg.strategy else "可减"
            flags.append(f"名义{_n(view['notional'])} {inventory}{_n(reducible)}")
        else:
            flags.append("空仓")
        if not live:
            flags.append("无挂单/在途" + ("" if state.receipts else "/待核验"))
        if state.receipts:
            flags.append("回执待核验" + "、".join(refs[oid] for oid in state.receipts))
        lines = [" ".join(flags)]
        metadata = {}
        if compact and live and p:
            order_lines, groups = _compact_orders(state, live, refs)
            lines.extend(order_lines)
            if groups:
                metadata = dict(order_groups=groups, order_line_count=len(order_lines))
        else:
            lines.extend(_order(state, o, refs[o.order_id]) for o in live)
        cancelable = any(can_cancel(o) for o in live)
        if state.receipts:
            for o in state.orders.values():
                if not o.active and can_cancel(o):
                    cancelable = True
                    lines.append(
                        f"{refs[o.order_id]} 已撤{_n(o.canceled)} 补单待核验"
                        f" IOC@{_n(o.fallback_px)} 授权余{max(0, o.fallback_until - state.now)}ms"
                    )
        item = _observation(state, excursions) if a.qty else None
        adverse_left = None
        if cfg.strategy:
            increases = [o for o in possible if not o.reduce_only]
            extra, adverse_left = _strategy_lines(state, view, increases, item, strategy_since)
            lines.extend(extra)
        elif a.qty:
            lines.append(_performance(state, item, view["unrealized"]))
        if p:
            lines.append(_protection(state, live, add_left, adverse_left, compact=compact))
            if state.execution_version == 2 and a.qty:
                if additions := _additions(state):
                    lines.append(additions)
                if cfg.strategy:
                    lines.append(_last_entry_fill(state))
        target, buffer = (p.target, p.buffer) if p else cfg.budget(equity)
        if cfg.strategy:
            # Historical rounds and replacement intents can carry a tighter
            # authorization. Present only the amount actually enforceable.
            budget = f"计划亏损上限{_n(target if p else max(ZERO, target))} USD"
        else:
            budget = f"回合预算{_n(target)} 缓冲{_n(buffer)} USD"
        if risk:
            budget += f" 已用{_n(risk.used)} 剩余{_n(target + buffer - risk.used)}"
            if risk.reason != "OK" and not p.exit_reason:
                budget += " " + _REASONS.get(risk.reason, "风险校验未通过")
        elif cfg.funding_reserve:
            budget += f" 剩余{_n(target + buffer - cfg.funding_reserve)}"
        if cfg.funding_reserve or cfg.stress_bps:
            budget += f" 资金费预留{_n(cfg.funding_reserve)} 压力滑点{_n(cfg.stress_bps)}bp"
        if not p and not cfg.strategy:
            budget += f" 硬止损距首笔{_n(cfg.stop_distance_usd)} USD/BTC"
        limits = f"敞口目标/硬限{_n(cfg.exposure_target)}/{_n(cfg.exposure_hard)}倍"
        if cfg.strategy:
            limits += f" HL全仓杠杆1–{cfg.contract_leverage}×"
            if p:
                limits += f" 本回合{_n(state.effective_leverage)}×"
        else:
            limits += f" 杠杆{_n(cfg.leverage)}"
        lines.append(f"{budget} {limits}")
        if cfg.strategy:
            lines.append(_contract_line(state, view))
        prices = "整数价" if cfg.sz_decimals == 6 else f"价整数或≤5有效位且≤{6 - cfg.sz_decimals}位小数"
        lines.append(
            f"增仓最小名义{_n(cfg.min_notional)} 数量步长{_n(lot(cfg.sz_decimals))} {prices}"
            f" maker/taker费{_n(cfg.maker_rate * 10000)}/{_n(cfg.taker_rate * 10000)}bp"
            f" 下单/撤单延迟{cfg.order_latency_ms}/{cfg.cancel_latency_ms}ms"
        )
        if cfg.strategy:
            lines[-1] += f" 双边等名义吃单约{_n(cfg.taker_rate * 20000)}bp"
            if state.fresh("Mark"):
                lines[-1] += f"≈{_n(state.mark * cfg.taker_rate * 2, 2)}美元/BTC"
        elif a.qty:
            lines.append(_exit(state))
        return dict(
            lines=lines,
            changes=_changes(state, list(records), refs),
            actions=_actions(state, available, reducible, add_left, risk, cancelable, adverse_left),
            **metadata,
        )
