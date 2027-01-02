"""Freeze the decision boundary after commit. No model or execution capabilities."""

from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import localcontext
from functools import lru_cache
from pathlib import Path
import re

from fly.market.model import canonical, digest
from fly.market.reviews import MARKET_SHOCKS, WATCH_CHECKS
from fly.model import check, integer, supports_policy
from fly.news.snapshot import snapshot as news_snapshot
from fly.precision import CONTEXT, decimal
from fly.replay import load_json
from fly.strategies import STRATEGIES
from fly.wake import WakePolicy
from fly.wake.scheduler import IDLE_WAIT, idle_account
from . import protocol
from .entry_memory import cadence, comparison_line, setup_line, snapshot as entry_snapshot
from .entry_quotes import entry_quote_hint
from .add_preview import preview
from .field_issue import describe
from .ledger import _ACTION, _REASONS, can_cancel, first_size_hint, order_refs, project
from .market import market_lines
from .mandate_management import management, management_system, mandate_lines
from .missed_entry import describe_miss, missed_order
from .news import _TOPIC, news_lines
from .prompt import MAX_ROOT_BYTES
from .ranges import capability

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = "decision.1"
TRIGGERS = {
    "ALO_FILLED": "挂单全成",
    "ALO_NEAR_MISS": "挂单接近后跑开",
    "ALO_STALLED": "部分成交停滞",
    "ALO_CANCELED": "撤单确认",
    "ENTRY_RESULT": "首仓执行结束",
    "STOP_RESULT": "止损后复核",
    "TRIM_RESULT": "防御减仓",
    "REDUCE_RESULT": "减仓成交",
    "EXIT_INCOMPLETE": "退出未完成",
    "ENTRY_MISSED": "开仓未成交",
    "PLAN_ABORTED": "组合调仓后续未执行",
    "PLAN_ENTRY": "首仓实成汇报",
    "PLAN_HORIZON": "预计兑现时点",
    "PLAN_HOURLY": "持仓检查有新证据",
    "PLAN_BOUNDARY": "原计划边界变化",
    "PLAN_MANUAL": "人工操作结果",
    "PLAN_CLOSE": "回合已平仓",
    "PLAN_EVIDENCE": "候选证据已收盘",
    "PLAN_STRUCTURE": "15m放量收盘越过原小时区间",
    "PLAN_REASSESS": "原开仓条件已失效",
    "PLAN_SUPPLEMENT": "同一规划补充",
    "PLAN_MISS": "上次授权零成交",
    "mid_10s_bps": "10秒中价异动",
    "mid_1m_bps": "1分钟中价异动",
    "binance_shock": "中价急变",
    "POSITION_RISK": "持仓风险急升",
    "SCHEDULED": "预约到期",
    "STARTUP": "实验启动",
    "RETRY": "重取最新快照",
    "HANDOVER": "模型或root prompt调整",
    "BUDGET_RESET": "每日预算重置",
    "RECOVERY": "恢复后复核",
    "CALENDAR_APPROACHING": "临近",
    "CALENDAR_RELEASE": "官方公布",
    "NEWS_URGENT": "重大突发",
    "NEWS_CORRECTION": "新闻更正或来源变化",
    "watch": "条件命中",
}


@lru_cache(maxsize=len(STRATEGIES))
def _strategy_system(trader):
    """Only package-owned templates set the protocol and fixed experiment identity."""
    check(trader in STRATEGIES, "INVALID_TRADER")
    folder = ROOT / "prompts/btc"
    return "\n".join(
        (folder / name).read_text(encoding="utf-8").strip()
        for name in ("protected.md", f"{trader}.md")
    )


@dataclass(frozen=True)
class Texts:
    system: str
    style: str

    def __post_init__(self):
        check(self.system.strip(), "EMPTY_SYSTEM_PROMPT")
        check(
            type(self.style) is str
            and self.style.strip()
            and self.style.isprintable()
            and len(self.style.encode("utf-8")) <= MAX_ROOT_BYTES,
            "INVALID_STYLE",
        )
        check(
            not re.search(r"https?://|[<>\x60]|sk-[\w-]{12,}|\]\(", self.style, re.I),
            "UNSAFE_STYLE",
        )

    @classmethod
    def read(cls, style_path=None, *, trader="baseline", saved_style=None):
        check(trader in ("baseline", "proactive", *STRATEGIES), "INVALID_TRADER")
        folder = ROOT / "prompts/btc"
        system = (
            _strategy_system(trader)
            if trader in STRATEGIES
            else (folder / "system.md").read_text(encoding="utf-8").strip()
        )
        if trader == "proactive":
            # Only the project template has authority. The optional style stays user data.
            system += "\n" + (folder / "proactive.md").read_text(encoding="utf-8").strip()
        # Restoring a checkpoint must not silently pick up a changed local file.
        style = saved_style
        if style_path is not None or style is None:
            name = f"{trader}.md" if trader in STRATEGIES else "current.md"
            style = Path(style_path or ROOT / "memory" / name).read_text(encoding="utf-8").strip()
        return cls(system, style)


@dataclass(frozen=True)
class Cut:
    batch: int = 0
    market: int = 0
    news: int = 0


@dataclass(frozen=True)
class Frozen:
    """Canonical data is detached even from nested mutable input projections."""

    body: str

    @property
    def facts(self):
        return load_json(self.body)

    @property
    def fingerprint(self):
        return digest(self.facts)


def _shock(event):
    # A busy worker can delay dispatch. Preserve the trigger's evidence separately
    # from the new snapshot, even if the reference has already recovered or gone offline.
    move = decimal(event["observed"])
    seconds = decimal(str(event["span_ms"])) / 1000
    parts = [f"Binance {seconds:f}s{TRIGGERS['binance_shock']}{move:+.1f}bp"]
    if "depth_loss_pct" in event:
        side = "买" if move < 0 else "卖"
        parts.append(f"{side}侧前5档金额10s降{decimal(event['depth_loss_pct']):.1f}%")
    if "volume_multiple" in event:
        side = "卖" if move < 0 else "买"
        share = 50 + abs(decimal(event["flow_imbalance_pct"])) / 2
        parts.append(f"60s成交额{decimal(event['volume_multiple']):.1f}倍 主{side}{share:.1f}%")
    return " ".join(parts)


def _trigger(request, refs, now, *, entry_prices=None):
    if not request:
        return ["主动复核"]
    check(request["at_ms"] == now, "WAKE_TIME_MISMATCH")
    lines = []
    for event in request["observations"]:
        reason = event["reason"]
        label = TRIGGERS[reason]
        if reason.startswith("PLAN_") and reason != "PLAN_ABORTED":
            check(integer(event["at_ms"]) <= now, "FUTURE_OBSERVATION")
            line = label
            if event.get("detail"):
                line += " " + event["detail"]
        elif reason.startswith("ALO_"):
            name = refs[event["order_id"]]
            line = f"{name}{label} 已成{event['filled']}"
            if reason == "ALO_CANCELED":
                line += f" 实撤{event['canceled']}"
            if reason == "ALO_NEAR_MISS":
                line += f" 对手价最近{event['closest_px']}→{event['current_px']}"
            if reason == "ALO_STALLED":
                line += f" 已停{now - event['last_fill_ms']}ms"
            if "ioc_preview" in event:
                p = event["ioc_preview"]
                if p is None:
                    line += " 暂无可靠吃单报价"
                else:
                    line += (
                        f" 试吃{p['fillable_btc']}@{p['avg_px'] or '未知'} 缺{p['shortfall_btc']}"
                        f" 相对原价多付{p['adverse_usd']}USD 费{p['taker_fee_usd']}"
                        f" 多付费{p['extra_fee_usd']}USD"
                    )
        elif reason == "ENTRY_RESULT":
            line = f"{label} 实成{event['filled']}/{event['requested']}BTC 含吃单{event['taker']}，按实仓管理"
            if decimal(event["filled"]) < decimal(event["requested"]):
                line += "，余量已撤勿重复补单"
        elif reason == "REDUCE_RESULT":
            check(integer(event["at_ms"]) <= now, "FUTURE_OBSERVATION")
            line = (f"{label}合计{event['filled']}BTC，当时净仓{event['position']}BTC，"
                    "按最新余仓和挂单复核止盈覆盖及止损")
        elif reason == "TRIM_RESULT":
            check(integer(event["at_ms"]) <= now, "FUTURE_OBSERVATION")
            line = f"{label}本次实成{event['filled']}BTC，当时净仓{event['position']}BTC"
            if decimal(event["remaining"]):
                line += f"，当时待程序续减{event['remaining']}BTC，以最新状态为准"
            else:
                line += "，目标已完成"
        elif reason in ("EXIT_INCOMPLETE", "ENTRY_MISSED"):
            at = integer(event["at_ms"])
            check(at <= now, "FUTURE_OBSERVATION")
            action = _ACTION[event["action"]]
            causes = "、".join(_REASONS.get(c, "其他") for c in event["causes"])
            line = (
                f"{action}IOC实成{event['filled']}/{event['requested']}BTC 余量已撤({causes})"
                f" 当时净仓{event['position']}BTC，按最新仓位和盘口复核，不自动补单"
            )
            if at < now:
                line = f"({now - at}ms前)" + line
        elif reason in {
            "SCHEDULED", "STARTUP", "RETRY", "HANDOVER", "BUDGET_RESET", "RECOVERY", "PLAN_ABORTED", "STOP_RESULT",
        }:
            check(integer(event["at_ms"]) <= now, "FUTURE_OBSERVATION")
            line = label
        elif reason.startswith(("CALENDAR_", "NEWS_")):
            check(
                integer(event["available_ms"]) <= integer(event["at_ms"]) <= now,
                "FUTURE_OBSERVATION",
            )
            # The event itself comes from the frozen snapshot. Never interpolate
            # external story text, source names or receipt IDs into the trigger.
            if reason.startswith("CALENDAR_"):
                if event.get("change") == "REVISION":
                    label = "官方修订"
                line = _TOPIC.get(event["topic"], "日历事件") + label
            else:
                line = label
            if line in lines:
                continue
        else:
            check(event["recv_ms"] <= now, "FUTURE_OBSERVATION")
            line = f"{event['venue']} {label}"
            if reason == "binance_shock":
                line = _shock(event)
            elif reason == "watch":
                line += f" {event['metric']}{event['operator']}{event['threshold']} 当时{event['observed']}"
                if event.get("path"):
                    line += " 已依次触达" + "→".join(event["path"])
                if event.get("direction") in ("LONG", "SHORT"):
                    line += " 原候选" + ("做多" if event["direction"] == "LONG" else "做空")
                if evidence := WATCH_CHECKS.get(str(event.get("check"))):
                    line += " 待核对" + evidence
                    if link := event.get("candidate"):
                        line += f" {link['root']}v{link['rev']}"
                    if entry_prices is not None and event["venue"] == "hl":
                        # The trigger may precede dispatch. Preserve the observed
                        # touch; compare with the same feed at the current cut.
                        metric = event["metric"]
                        line += f" 现{metric}={entry_prices.get(metric, '未知')}"
            else:
                line += f" {event['observed']}bp"
            if event["recv_ms"] < now:
                line += f" ({now - event['recv_ms']}ms前)"
        lines.append(line)
    for event in request.get("unconfirmed", ()):
        # These are past observations, never a new wake or a current IOC quote.
        at = integer(event["at_ms"] if "at_ms" in event else event["recv_ms"])
        check(at <= now, "FUTURE_OBSERVATION")
        detail = _trigger(dict(at_ms=at, observations=[event]), refs, at)[0]
        count = event["count"]
        times = f"同类{count}次末次" if count > 1 else ""
        lines.append(f"未确认历史{times}({now - at}ms前){detail}")
    return lines


def _repeat_hold(state, request, prior, records):
    """Only lengthen a routine follow-up of an unchanged, protected position."""
    plan = state.plan
    if (not state.account.qty or not plan or not request or request.get("reasons") != ["SCHEDULED"]
            or not prior or prior.get("action") != "WAIT" or prior.get("plan_state") != "valid"
            or state.mode != "RUNNING" or state.band != "NORMAL"
            or state.gaps or state.frozen or state.receipts or plan.exit_reason
            or plan.trim_pending or plan.adjustment or plan.protection_hold):
        return False
    if any(r["kind"] != "WAIT" for r in records):
        return False
    if any(not o.position_bound or o.status not in ("RESTING", "PARTIAL") or o.reason
           for o in state.live()):
        return False
    # Preserve the requested interval inside the configured exit slippage allowance.
    return plan.side * (state.mark - plan.stop) * 10000 > state.mark * state.config.exit_slippage_bps


def freeze(
    store,
    market,
    *,
    texts,
    news=None,
    news_view=None,
    calendar_view=None,
    risk_note=None,
    block_increase=False,
    strategy_since=0,
    previous=Cut(),
    intercepted=(),
    request=None,
    excursions=(),
    prior=None,
    entry_reference=None,
    idle_extended=False,
    opening=None,
    policy=None,
    session="paper",
    timeout_ms=protocol.DEFAULT_TIMEOUT_MS,
):
    """Supply the in-process market projection at the ledger clock, never a saved cache."""
    with localcontext(CONTEXT):
        batch = store.last_batch
        state = store.state
        now = state.now
        check(market.get("source") != "cached_observation", "CACHED_MARKET")
        check(market["as_of_ms"] == now, "MARKET_TIME_MISMATCH")
        cursor = integer(market["through_cursor"], minimum=previous.market)
        if request:
            check(
                request["account_version"] == state.version
                and request["config_version"] == state.config_version,
                "WAKE_VERSION_MISMATCH",
            )
            check(
                request.get("through_batch", batch) == batch
                and request.get("through_cursor", cursor) == cursor,
                "WAKE_CURSOR_MISMATCH",
            )
        if news_view is not None:
            check(
                news is not None
                and news_view["as_of_ms"] == now
                and news_view["after_cursor"] == previous.news
                and news_view["through_cursor"] >= previous.news,
                "NEWS_CUT_MISMATCH",
            )
            events = news_view
        elif news is None:
            check(previous.news == 0, "NEWS_CURSOR_LOST")
            events = None
        else:
            events = news_snapshot(news, as_of=now, after_cursor=previous.news, current=True)
        cut = Cut(batch, cursor, events["through_cursor"] if events else 0)
        records = list(store.records(after_batch=previous.batch))
        check(store.last_batch == batch, "LEDGER_MOVED")
        view = project(state, records, excursions, compact=True, strategy_since=strategy_since)
        feedback = (
            Counter(intercepted).items()
            if state.execution_version == 2
            else ((item, 1) for item in intercepted)
        )
        for (action, reason), count in feedback:
            if action == "REPLY" and reason.startswith("FIELD:"):
                if issue := describe(reason[6:], feedback=True):
                    view["changes"].append(f"上轮未执行（{issue}），按本轮动作校对字段层级")
                    continue
            if reason == "RISK_PROFILE_CHANGED":
                view["changes"].append("风控参数已更新，旧决策未执行，按本轮上限和最新报价重新评估")
                continue
            why = {
                "STALE_SNAPSHOT_MARK": "标记过期",
                "STALE_SNAPSHOT_BOOK": "盘口过期",
                "STALE_DECISION": "账户已变更",
                "SETTINGS_UNAVAILABLE": "当时无法核对风控参数",
                "SINGLE_ENTRY_REQUIRED": "OPEN仅一笔首仓，实成后另用ADD加仓",
                "RANGE_MODE_REQUIRED": "已有同类委托，区间须选APPEND或REPLACE",
                "RANGE_TARGET_REQUIRED": "替换须指定目标编号",
                "RANGE_APPEND_CONFLICT": "追加不能同时撤同类委托，重建请用REPLACE",
                "RANGE_REPLACE_NEEDS_MANAGE": "区间替换须用MANAGE",
                "INVALID_RANGE_TARGET": "目标编号非同类可撤挂单",
                "RANGE_PRICE_COLLISION": "区间内有效报价不足或舍入重价",
                "RANGE_SIZE": "总量不足以按最小单位分档",
                "RANGE_TOO_LARGE": "展开超出消息容量",
                "ORDER_CAPACITY": "委托总量超出处理容量，减少档数",
                "REPLY_NOT_OBJECT": "只回单个JSON对象",
                "REPLY_ID_MISSING": "漏填id，复制本轮id",
                "REPLY_ID_INVALID": "id格式错误，复制本轮id",
                "REPLY_ID_MISMATCH": "id不符，复制本轮id",
                "REPLY_FIELDS": "字段与动作不符，勿混填不同动作的字段",
                "REPLY_ORDER": "核对委托价量、执行方式及有效期",
            }.get(reason, reason)
            label = "回复" if action == "REPLY" else action
            view["changes"].append(f"{label}提交前被拒({why})" + (f"×{count}" if count > 1 else ""))
        aligned = protocol.aligned(state, market)
        if not aligned:
            view["actions"] = [a for a in view["actions"] if a not in ("OPEN", "ADD")]
            view["lines"].append("执行盘口或标记缺失、过期或未对齐，禁增风险")
            market = {**market, "execution": {**market["execution"], "executable": False}}
        elif state.execution_version == 2 and any(
            fill["role"] == "taker" and fill["source"] == state.book.book_id
            for fill in reversed(state.fills)
        ):
            # The public depth snapshot has no knowledge of our local fills.
            # Retain its flow statistics but explicitly show the executable remainder.
            best = [
                next(([price, qty] for price, qty in levels if qty), None)
                for levels in (state.book.bids, state.book.asks)
            ]
            market = {**market, "execution": {**market["execution"], "paper_best": best}}
        if risk_note:
            view["lines"].append(risk_note)
        if block_increase:
            view["actions"] = [a for a in view["actions"] if a not in ("OPEN", "ADD")]
        refs = order_refs(state)
        owner = state.plan.plan_id if state.plan else None
        manage = management(state, market, request)
        if manage and manage["reason"] == "CLOSE":
            view["actions"] = ["WAIT"]
        elif manage:
            if choice := manage.get("choice"):
                allow = ("WAIT", "PROTECT" if choice == "PROTECT_OR_HOLD" else "REDUCE")
                view["actions"] = [a for a in view["actions"] if a in allow]
            view["lines"].extend(mandate_lines(state))
            if wave := (request or {}).get("wave_update"):
                from .wave_evidence import management_lines
                lines, wave_refs = management_lines(state.plan.mandate, wave, market["snapshot_id"], now)
                view["lines"].extend(lines)
                manage["wave_refs"] = wave_refs
        focus = None
        if state.config.strategy in STRATEGIES:
            managing = bool(state.account.qty or state.plan or state.live())
            focus = "manage" if managing else "entry"
            if not managing and "OPEN" in view["actions"]:
                view["lines"].append(first_size_hint(state))
                if hint := entry_quote_hint(state, market):
                    view["lines"].append(hint)
        idle = focus == "entry" and not manage and idle_account(state)
        # The accepted decision cursor survives retries and restarts. Only a
        # closure since that cursor warrants the one-turn comparison, never
        # the mere presence of an old stop in the account history.
        closed = next((r for r in reversed(records) if r["kind"] == "ROUND_CLOSED"), None) if idle else None
        stopped = closed is not None and closed["reason"] == "STOP"
        missed = None
        hits = []
        if stopped and request:
            # Paused stops have no STOP_RESULT wake. A resumed session must
            # not present an unanswered fill/watch as a still-live position.
            request = dict(request, unconfirmed=[
                event for event in request.get("unconfirmed", ())
                if event["reason"] == "STOP_RESULT" and event["plan_id"] == closed["plan_id"]
            ])
        elif idle and request:
            hits = [e for e in request["observations"] if e["reason"] == "watch"]
            if "OPEN" in view["actions"] and opening:
                missed = missed_order(state, opening, request)
                if missed:
                    view["lines"].append(describe_miss(state, opening, missed))
        system = texts.system
        if state.config.strategy:
            system = (management_system if manage else _strategy_system)(state.config.strategy)
        data = {
            "schema": SCHEMA,
            "session": session,
            "now": now,
            "utc": datetime.fromtimestamp(now // 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S")
            + f".{now % 1000:03d}Z",
            "previous": asdict(previous),
            "cut": asdict(cut),
            "account_version": state.version,
            "config_version": state.config_version,
            "market_id": market["snapshot_id"],
            "news_id": digest(events) if events else None,
            "plan_id": owner,
            "policy": asdict(policy or WakePolicy()),
            "order_ids": {
                short: oid
                for oid, short in refs.items()
                if state.orders[oid].active or can_cancel(state.orders[oid])
            },
            "wake": _trigger(request, refs, now, entry_prices=entry_snapshot(market) if hits else None),
            "ledger": view,
            "prior": None if manage else prior,
            "opening": opening if not manage and owner and opening and opening["plan_id"] == owner else None,
            "held": bool(state.account.qty),
            "alo": "Trade" not in state.gaps and not (
                state.plan and state.plan.exit_book_after_ms is not None
            ),
            "market": market_lines(market, focus=focus, flow_check=any(e.get("check") == "flow" for e in hits)),
            "news": news_lines(events),
            # Keep the historical decision.1 fingerprint reproducible. Decision
            # messages always use the selected market projection above.
            "market_short": [] if focus else market_lines(market, compact=True),
            "news_short": news_lines(events, compact=True),
            "system": system,
            "style": texts.style,
        }
        baseline = (request or {}).get("baseline")
        if manage and state.plan and state.plan.mandate:
            original = state.plan.mandate["context"].get("baseline")
            check(baseline is None or baseline == original, "BASELINE_LOCKED")
            baseline = original
        if baseline is not None:
            from .proposal import BASELINES
            check(baseline in BASELINES, "INVALID_BASELINE")
            data["baseline"] = baseline
        if focus:
            data["market_focus"] = focus
            data["entry_timing"] = 1
            data["compact_guidance"] = 1
            if idle:
                if stopped:
                    data["stop_review"] = (
                        opening["notes"] if opening and opening["plan_id"] == closed["plan_id"] else None
                    )
                elif entry_reference and (prior or {}).get("action") == "WAIT":
                    progress = (request or {}).get("watch_progress", {})
                    view["lines"].append(comparison_line(entry_reference, now, hits, progress,
                                                         plan=(request or {}).get("purpose") == "PLAN"))
                data["idle_wait"] = dict(
                    min_minutes=IDLE_WAIT.min_minutes, max_minutes=IDLE_WAIT.max_minutes,
                    default_minutes=IDLE_WAIT.default_minutes,
                    price_path=2, field_rules=1, path_rules=1, setup_rules=1, cadence_hint=1,
                )
                if not stopped:
                    for hit in hits:
                        if original := hit.get("candidate", {}).get("review"):
                            if original != (prior or {}).get("review"):
                                view["lines"].append(f"候选原约定 {hit.get('direction')} {original}")
                    retry = (request or {}).get("retry_setups", [])
                    if retry:
                        view["lines"].append("上次触价回复未采纳，按新盘口核对原条件，旧触价不代表当前达标。")
                        data["idle_wait"]["reviewed"] = sorted({c["direction"] for c in retry})
                    setups = hits or retry or (entry_reference or {}).get("paths", [])
                    current = entry_snapshot(market) if hits or retry else None
                    for candidate in setups:
                        if "setup" in candidate:
                            view["lines"].append(setup_line(candidate, state.config, current))
                            if hits or retry:
                                data["idle_wait"]["review_setup"] = 1
                if "OPEN" in view["actions"] and not closed:
                    data["idle_wait"].update(cadence(market, request, entry_reference, idle_extended))
                if hits:
                    data["recheck_entry"] = True
                    # Bind the reviewed side to the actual trigger, never to
                    # prose, an old unconfirmed observation or the new reply.
                    data["idle_wait"]["reviewed"] = sorted({
                        e["direction"] for e in hits if e.get("direction") in ("LONG", "SHORT")
                    })
        if calendar_view is not None and events is None:
            # In calendar-only sessions an empty window consumes no prompt tokens.
            data["news"] = []
            data["news_short"] = []
        if calendar_view and calendar_view["lines"]:
            check(calendar_view["as_of_ms"] == now, "CALENDAR_CUT_MISMATCH")
            data["calendar"] = calendar_view
        if state.execution_version == 2:
            if not focus and request and any(
                e["reason"] in MARKET_SHOCKS for e in request.get("observations", ())
            ):
                data["shock"] = True
            data["schema"] = protocol.SCHEMA
            data["protocol"] = protocol.permissions(
                state,
                refs,
                records,
                view["actions"],
                executable=aligned and not block_increase,
                timeout_ms=timeout_ms,
            )
            if manage:
                data["protocol"]["management"] = manage
                data["protocol"].pop("held_wait_timer", None)
                if data.get("baseline") in ("A", "B", "C"):
                    # Keep required exits, never offer a dynamic leg or a protection change.
                    view["actions"] = [a for a in view["actions"] if a in ("WAIT", "CLOSE")]
                    data["protocol"].pop("defensive_trim", None)
            elif focus and supports_policy(data["protocol"], 9):
                p = data["protocol"]
                if p.get("entry_trigger") or p.get("awaiting_trigger"):
                    # Approval expiry is an execution deadline, not a request to reauthorize.
                    p["trigger_review_min"] = data["policy"]["max_minutes"]
                if (not block_increase and aligned and not feedback
                        and _repeat_hold(state, request, prior, records)):
                    p["repeat_hold_min"] = min(10, data["policy"]["max_minutes"])
            if idle and supports_policy(data["protocol"], 9):
                # Only explicit OPEN may arm a new idle price path. Keep the
                # previous protocol in frozen requests for offline inspection.
                rules = data["idle_wait"]
                rules["timer_only"] = True
                if missed and missed.leverage:
                    rules["retry"] = dict(direction="LONG" if missed.side > 0 else "SHORT",
                                          leverage=missed.leverage)
                    data["protocol"]["retry_plan_id"] = missed.plan_id
            cap = capability(data["protocol"], view["actions"], held=data["held"], resting=data["alo"])
            if cap:
                data["protocol"]["range_plan"] = cap
            if (data["protocol"].get("can_increase") and "ADD" in view["actions"]
                    and not data["protocol"]["add_replacement_only"]):
                if sample := preview(state):
                    view["lines"].append(sample)
        return Frozen(canonical(data))
