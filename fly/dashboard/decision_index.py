"""One dashboard account, one compact index of decisions and program receipts.

The immutable paper log is the source of truth. A cold start verifies it once,
including archived frames. No prompt, model envelope or trading object survives
projection. Subsequent reads seek past the last verified batch. Only the
latest 100 visible entries participate in category indexes and page counts.
"""

from bisect import bisect_left, insort
from collections import defaultdict
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
import json
from pathlib import Path
import re
import sqlite3
from threading import RLock

from fly.decision import history_scope
from fly.decision.ledger import trigger_path
from fly.decision.proposal import BASIS_TFS
from fly.model import check
from fly.models import token_totals
from fly.precision import decimal
from fly.review.history import _path, _tables
from fly.review.protocol import parse_reply
from fly.review.retention import _read as review_totals
from fly.runtime.accounting import billing_fields
from fly.runtime.log_archive import expand_record
from fly.store import _digest, _json, _unpack
from .inventory import entry_end, entry_status
from .decisions import (
    _ACTIONS, _REASON, _bill, _costs, _deferred_wake, _display_result, _display_wake, _management,
    _config_leverage, _duration, _empty_reply, _entry_condition, _month, _month_usage, _opening_leverage, _reply_error,
    _neutral_result, _text, _wake_detail, _REVIEW_COLUMNS, _review_reason,
)


_PAGE = 20
_RECENT_LIMIT = 100
_APPLIED = {"TRY": "已更新交易准则", "KEEP": "已保留现有交易准则", "REVERT": "已恢复上一版交易准则"}
_RESULTS = {
    "HOLD": "保持已有仓位，未提交新指令。",
    "WAIT": "继续观察，未提交新指令。",
    "PROTECT": "已更新止损条件。",
    "CANCEL": "已受理撤单指令。",
    "OPEN": "已受理开仓指令。",
    "ADD": "已受理加仓指令。",
    "REDUCE": "已受理减仓指令。",
    "CLOSE": "已受理平仓指令。",
    "MANAGE": "已受理调仓指令。",
}
_REVIEW_ID = re.compile(r"review-[0-9a-f]{64}")
_DECISION_ID = re.compile(r"d-[0-9a-f]{64}")
_PROPOSAL_ID = re.compile(r"proposal-[0-9a-f]{24}")
_PLAN_GROUPS = ("PLAN", "HOLD", "CLOSE", "PROGRAM", "SKIP")
_ORDER_ENDS = ("SELECT batch,ordinal,payload FROM events INDEXED BY order_end_receipts "
               "WHERE kind='ORDER_END' AND batch>? ORDER BY batch,ordinal")
_METHODS = {"PULLBACK": "趋势回撤", "BREAKOUT": "突破延续", "RANGE": "区间交易"}
_PASSIVE = ("WAIT", "SKIP", "PREVIEW", "REVISE", "ACK", "ERROR")
_PLAN_FIELDS = {
    "counter": "反证", "why": "判断依据", "method": "交易方法", "anchor": "结构锚点",
    "opposite_anchor": "区间另一端", "invalidation": "失效条件", "invalidation.ref": "失效依据",
    "invalidation.confirm": "失效确认条件", "basis_tf": "判断周期", "structure_tf": "结构周期",
    "horizon_min": "计划持有时长", "on_horizon": "到期处理方式", "no_add_reason": "不加仓理由",
    "early_exit": "提前退出条件", "repeat_if": "再次入场条件", "qty": "首仓数量",
}


def _planning_issue(issue):
    """Never echo arbitrary response paths, field names, or provider text."""
    if issue.get("reason") == "UNKNOWN_FIELD":
        return "计划包含多余字段 type" if issue.get("path") == "type" else "计划包含未定义字段"
    field = _PLAN_FIELDS.get(issue.get("path"))
    if field and issue.get("kind") == "missing":
        return "计划缺少" + field
    return _REASON.get(issue.get("reason")) or ("计划字段无效 · " + field if field else None)


def _method(proposal):
    """Only project validated categories and the intended duration, never the proposal."""
    method = _METHODS.get(proposal.get("method"))
    basis, minutes = proposal.get("basis_tf"), proposal.get("horizon_min")
    if method and basis in BASIS_TFS and type(minutes) is int and minutes > 0:
        return method, basis, minutes
    return None


@dataclass(frozen=True, slots=True)
class _EmptyCall:
    """Only retain the identity and charge needed to reconcile late receipts."""

    id: str
    at: int
    tokens: int | None = None

    def billed(self, fields):
        usage = dict(action=None)
        _bill(usage, fields, None)
        return replace(self, tokens=usage.get("tokens"))


@dataclass(frozen=True, slots=True)
class _Row:
    id: str
    at: int
    trigger: str
    action: str
    success: bool | None
    reason: str
    result: str
    position: str | None = None
    side: str | None = None
    leverage: str | None = None
    latency: int | None = None
    model: str | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    stage: str | None = None
    approach: tuple | None = None
    conditional: bool = False
    original: str | None = None
    order_state: str | None = None

    @property
    def tokens(self):
        if self.tokens_in is not None and self.tokens_out is not None:
            return self.tokens_in + self.tokens_out

    def billed(self, fields):
        usage = dict(action=self.action)
        _bill(usage, fields, None)
        return replace(
            self,
            latency=usage.get("latency", self.latency),
            model=usage.get("model") or self.model,
            tokens_in=usage.get("inputTokens"),
            tokens_out=usage.get("outputTokens"),
        )

    def groups(self):
        yield "all"
        if self.stage == "PROGRAM":
            yield self.stage
            return
        if self.stage in ("PLAN", "HOLD", "CLOSE"):
            yield self.stage
        if self.action == "SKIP":
            yield "SKIP"
        if self.action == "REVIEW":
            yield "REVIEW"
        elif self.action in ("HOLD", "WAIT", "SKIP", "ACK"):
            yield "WAIT"
        elif self.action not in _PASSIVE:
            yield "trades"
        if self.success is False:
            yield "issues"

    def render(self, *, detail=False):
        result = dict(
            id=self.id,
            at=self.at,
            trigger=self.trigger,
            action=self.action,
            symbol="BTC" if self.action not in (*_PASSIVE, "REVIEW") else None,
            side=self.side,
            leverage=self.leverage,
            success=self.success,
            tokens=self.tokens,
            latency=self.latency,
        )
        if self.stage:
            result["stage"] = self.stage
        if self.approach:
            result["method"] = self.approach[0]
            if detail:
                result.update(basis=self.approach[1], horizonMin=self.approach[2])
        if self.conditional:
            result["conditional"] = True
        if self.order_state:
            result["orderState"] = self.order_state
        if detail:
            result.update(
                reason=self.reason,
                result=self.result,
                model=self.model,
                inputTokens=self.tokens_in,
                outputTokens=self.tokens_out,
                positionId=self.position,
            )
        else:
            result["summary"] = self.reason if len(self.reason) <= 24 else self.reason[:23] + "…"
        return result


def _signature(path):
    """Watch both file and WAL. Never open a symlink or create auxiliary ledgers."""
    if path.parent.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        return None
    result = []
    for suffix in ("", "-wal", "-shm", "-journal"):
        part = Path(str(path) + suffix)
        if part.is_symlink():
            return None
        if suffix in ("", "-wal") and part.is_file():
            stat = part.stat()
            result.append((stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size))
    return tuple(result)


def _command(db, batch, cid):
    # inputs(batch,ordinal) is unique. Seek only the decision's command batch, not
    # the order table: an archived or unfilled entry can have no order there.
    for (raw,) in db.execute("SELECT payload FROM inputs WHERE batch=? AND kind='Command'", (batch,)):
        cmd = _unpack(raw).payload
        if cmd["command_id"] == cid:
            return cmd
    # A pre-submission rejection may leave an action but no authorized command.
    return {}


def _entry(db, batch, cid, legacy_leverage):
    cmd = _command(db, batch, cid)
    if not cmd:
        return None, None, None, None, None, None
    check(cmd["action"] == "OPEN" and cmd["direction"] in ("LONG", "SHORT"), "INVALID_OPEN")
    plan = cmd["plan_id"]
    proposal = cmd.get("plan", {}).get("mandate", {}).get("proposal")
    alias = None
    if proposal:
        alias = cmd["decision_id"]
        check(_PROPOSAL_ID.fullmatch(alias) and proposal.get("id") == alias, "INVALID_PROPOSAL_ID")
    check(_DECISION_ID.fullmatch(plan) or (alias and _PROPOSAL_ID.fullmatch(plan)), "INVALID_PLAN_ID")
    return (plan, cmd["direction"], _opening_leverage(cmd, legacy_leverage), cmd.get("trigger"),
            alias, _method(proposal) if proposal else None)


class DecisionIndex:
    """Refresh with a pinned, read-only SQLite snapshot. No shared DB handles."""

    def __init__(self):
        self._lock = RLock()
        self.version = 0
        self._reset()

    def _reset(self):
        self._identity = None
        self._batch, self._chain = 0, ""
        self._config, self._legacy_leverage = 0, None
        self._started = 0
        self._pending = None
        self._deferred = None
        self._adjustments = {}
        self._plan = (None, None, None)
        self._approach = None
        self._proposals = {}
        self._plan_mode = False
        self._rows = {}
        self._links = {}
        # Reviews are loaded separately, often after a long run of decisions.
        # Keep their time keys separate to avoid inserting every old review
        # into the middle of the full call history during cold start.
        self._calls, self._review_times = [], []
        self._program_times = []
        self._orders_through = 0
        self._order_index = False
        self._keys = None
        self._months = defaultdict(int)
        self._totals = self._totals_stamp = None
        self._first_batch = self._first_ms = 0
        self._empty_reviews = 0
        self._history_stamp = self._cost_stamp = None
        self._attempt_end = self._reply_end = self._bill_cursor = self._archived = -1
        self._reviews = {}
        self._claims = {}
        self._hot = {}
        self._applied = {}
        self._wanted = {}
        self._reserved = set()
        self._lookup = set()

    def _account(self, row, sign):
        if row.tokens:
            self._months[_month(row.at)[0]] += sign * row.tokens

    def _timeline(self, row):
        if row.stage == "PROGRAM":
            return self._program_times
        return self._review_times if row.action == "REVIEW" else self._calls

    def _recent(self):
        if self._keys is None:
            # Either source may own the entire window. A late review or a
            # corrected timestamp can displace or restore its oldest member.
            latest = sorted(self._calls[-_RECENT_LIMIT:] + self._review_times[-_RECENT_LIMIT:]
                            + self._program_times[-_RECENT_LIMIT:])
            keys = {name: [] for name in ("all", "trades", "WAIT", "REVIEW", "issues", *_PLAN_GROUPS)}
            for key in latest[-_RECENT_LIMIT:]:
                for name in self._rows[key[1]].groups():
                    keys[name].append(key)
            self._keys = keys
        return self._keys

    def _put(self, row):
        old = self._rows.get(row.id)
        if old == row:
            return
        if old:
            self._account(old, -1)
        if isinstance(old, _EmptyCall):
            self._empty_reviews -= int(old.id.startswith("review-"))
            old = None
        if isinstance(row, _EmptyCall):
            # A retry has its own id. The empty attempt must never take a
            # history slot, create a link or invalidate the decision feed.
            self._rows[row.id] = row
            self._empty_reviews += int(row.id.startswith("review-"))
            self._account(row, 1)
            return
        if not old or old.at != row.at or self._timeline(old) is not self._timeline(row):
            if old:
                keys = self._timeline(old)
                keys.pop(bisect_left(keys, (old.at, old.id)))
            key = row.at, row.id
            keys = self._timeline(row)
            if not keys or key > keys[-1]:
                keys.append(key)
            else:
                insort(keys, key)
            self._keys = None
        elif tuple(old.groups()) != tuple(row.groups()):
            self._keys = None
        if not old:
            short = row.id[-12:]
            # Never resolve an ambiguous reference to the wrong trade, even
            # when a second ID with the same suffix arrives after page load.
            self._links[short] = row.id if short not in self._links else None
        self._rows[row.id] = row
        self._account(row, 1)
        self.version += 1

    def page(self, kind="all", page=1, since=0, until=None, *, orders=None):
        with self._lock:
            recent = self._recent()
            check(kind in recent and type(page) is int and page >= 1, "INVALID_PAGE")
            bounds = {}
            for name, keys in recent.items():
                start = bisect_left(keys, (since,))
                stop = len(keys) if until is None else bisect_left(keys, (until,))
                bounds[name] = start, max(start, stop)
            counts = {name: b - a for name, (a, b) in bounds.items()
                      if self._plan_mode or name not in _PLAN_GROUPS or name == kind}
            total = counts[kind]
            page = min(page, max(1, (total + _PAGE - 1) // _PAGE))
            start, stop = bounds[kind]
            stop -= (page - 1) * _PAGE
            items = recent[kind][max(start, stop - _PAGE) : stop]
            rows = [self._rows[cid].render() for _, cid in reversed(items)]
            if orders:
                for row in rows:
                    if row.get("conditional") and (o := orders.get(row["id"])) and o.trigger:
                        row["orderState"] = entry_status(o)
            result = dict(rows=rows, counts=counts, page=page, total=total)
            if page == 1 and total > _PAGE and until is None:
                result["until"] = recent["all"][-1][0] + 1
            return result

    def link(self, cid):
        cid = self._proposals.get(cid, cid)
        if isinstance(self._rows.get(cid), _Row):
            short = cid[-12:]
            return short if self._links.get(short) == cid else cid

    def detail(self, cid, *, orders=None):
        with self._lock:
            row = self._rows.get(self._links.get(cid, cid))
            if isinstance(row, _Row):
                item = row.render(detail=True)
                if row.original:
                    item["originalId"] = self.link(row.original)
                if orders and row.action == "OPEN" and row.success:
                    # A conditional entry is a single IOC keyed by its command ID.
                    o = orders.get(row.id)
                    if o and o.trigger:
                        item["orderState"] = entry_status(o)
                        item["result"] += f"已达 {o.trigger_step}/{1 + len(o.trigger.get('then', ()))} 步。"
                        if o.filled:
                            item["result"] += "已全部成交。" if o.filled == o.qty else "部分成交，余量已撤。"
                        elif not o.active:
                            item["result"] += entry_end(o) + "，未成交。"
                return item

    def usage(self, now):
        with self._lock:
            months = self._totals if self._totals is not None else self._months
            tokens = months.get(_month(now)[0], 0)
            reviews = len(self._review_times) + self._empty_reviews
            return dict(
                count=len(self._rows) - reviews - len(self._program_times),
                reviews=reviews,
                **_month_usage(tokens, self._started or now, now),
            )

    def refresh(self, db, cp, out, *, orders=None):
        """A broken batch must never leave a partially usable index."""
        with self._lock:
            try:
                self._sync(db, cp, Path(out))
                if self._plan_mode and orders is not None:
                    self._order_ends(db, orders)
            except Exception:
                self._reset()
                self.version += 1
                raise

    def _sync(self, db, cp, out):
        session = cp["recorder"]["session"]
        budget_id = cp["runtime"]["binding"].get("budget_id")
        identity = (out, session, budget_id, _signature(out / history_scope.FILE))
        previous = db.execute("SELECT chain FROM decision_log WHERE batch=?", (self._batch,)).fetchone()
        if self._identity != identity or self._batch and (not previous or previous[0] != self._chain):
            self._reset()
            self._identity = identity
            self._first_batch, self._first_ms = history_scope.boundary(db, out, session)
            self._attempt_end = self._reply_end = self._first_ms - 1
            self._started = db.execute("SELECT recv_ms FROM batches ORDER BY id LIMIT 1").fetchone()[0]
            self.version += 1
        self._plan_mode = "plan_clock" in cp["runtime"]
        records = db.execute(
            "SELECT batch,payload,chain FROM decision_log WHERE batch>? ORDER BY batch", (self._batch,)
        )
        for batch, payload, chain in records:
            raw, item = expand_record(payload)
            check(_digest(_json([self._chain, batch, raw])) == chain, "CORRUPT_DECISION_LOG")
            if batch < self._first_batch:
                self._batch, self._chain = batch, chain
                continue
            if item is None:
                item = json.loads(raw)
            # A result, activation and a new request can share a single batch.
            if (result := item.get("result")) and (batch != self._first_batch or self._pending):
                self._finish(db, batch, _display_result(db, batch, result), item.get("planning"))
            if late := item.get("late_receipt"):
                cid = late["command_id"]
                if not self._first_batch or cid in self._rows:
                    self._bill(self._rows[cid], late)
            if (change := item.get("review_applied")) and change["end_ms"] >= self._first_ms:
                rid = "review-" + change["id"]
                check(_REVIEW_ID.fullmatch(rid), "INVALID_REVIEW_ID")
                self._applied[rid] = change["action"], change["at_ms"]
                self._review(rid, change["end_ms"])
            if cid := item.get("request_id"):
                frame, wake = item["frame"], item["wake"]
                check(
                    not self._pending
                    and _DECISION_ID.fullmatch(cid)
                    and cid not in self._rows
                    and frame["session"] == session
                    and cid == "d-" + frame["snapshot_hash"],
                    "WRONG_DASHBOARD_SESSION",
                )
                trigger, touch = _display_wake(batch, item, self._deferred)
                self._pending = (
                    cid,
                    wake["at_ms"],
                    trigger,
                    frame["held"],
                    item["model"],
                    frame["config_version"],
                    touch,
                    not frame["held"] and bool(frame.get("idle_wait")),
                    wake.get("purpose"),
                    wake.get("management") == "MANUAL",
                )
            self._deferred = _deferred_wake(batch, item)
            self._batch, self._chain = batch, chain
        check(
            (self._pending and self._pending[0]) == (cp.get("in_flight") or {}).get("command_id"),
            "MISSING_DASHBOARD_RESULT",
        )
        if self._adjustments:
            self._settle_adjustments(db)
        self._history(out, session)
        self._receipts(out, cp)
        if budget_id:
            self._monthly(out, cp)

    def _order_ends(self, db, orders):
        """One terminal receipt per automatic entry cancellation, never a billable call."""
        if not self._order_index:
            # Dashboard may upgrade before the writer installs the partial index.
            # Never fall back to a scan of the entire market event journal.
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='index' "
                              "AND name='order_end_receipts'").fetchone():
                return
            self._order_index = True
        through = db.execute("SELECT MAX(id) FROM batches").fetchone()[0]
        start = max(self._orders_through, self._first_batch - 1)
        for batch, ordinal, body in db.execute(_ORDER_ENDS, (start,)):
            event = _unpack(body)
            if not event["canceled"] or event["reason"] in ("MANUAL_CANCEL", "USER", "MANUAL", "REPLAN"):
                continue
            o = orders.get(event["order_id"])
            if not o or o.active or o.action != "OPEN":
                continue
            parent = self._rows.get(o.command_id)
            if not isinstance(parent, _Row) or parent.action != "OPEN" or not parent.success:
                continue
            reason = entry_end(o)
            if o.reason == "PLAN_UNKNOWN":
                # Seek only the same atomic batch to distinguish a lost feed
                # from an unknown close. Do not infer a gap from the status.
                for kind, raw in db.execute("SELECT kind,payload FROM events WHERE batch=? "
                                            "AND kind IN ('GAP','MANDATE_BOUNDARY')", (batch,)):
                    fact = _unpack(raw)
                    if kind == "GAP":
                        stream = {"Trade": "逐笔成交", "Book": "盘口", "Mark": "标记价"}.get(fact["stream"], "行情")
                        reason = f"HL {stream}中断，已撤销授权"
                        break
                    if fact["reason"] == "RECONNECT_TIMEOUT":
                        reason = "重连未在期限或收盘前补齐行情，撤销授权"
                    elif fact["reason"] == "CLOSE_UNAVAILABLE":
                        reason = "无法核实失效条件所需的收盘价"
                    elif fact["reason"] == "LATE_CLOSE":
                        reason = "上一周期成交在收盘判定后到达，撤销授权"
            elif o.reason == "PLAN_INVALID":
                reason = "已触及计划失效条件"
            progress = detail = ""
            if o.trigger:
                progress = f" · 已达 {o.trigger_step}/{1+len(o.trigger.get('then', ()))} 步"
                if o.reason == "TRIGGER_EXPIRED":
                    reason = "未满足全部条件，授权到期"
                detail = f"原条件 {trigger_path(o.trigger)}，有效期 {_duration(o.trigger['ttl_ms'])}。"
            elif o.can_rest and o.accepted_ms is not None and o.ttl:
                detail = f"{o.execution} 限价挂单，有效期 {_duration(o.ttl)}。"
                if o.reason == "EXPIRY":
                    reason = "限价挂单到期"
            detail += (f"限价 ${o.limit_px:f}，成交 {o.filled:f} / {o.qty:f} BTC，"
                       f"撤销 {event['canceled']:f} BTC。")
            receipt_id = "program-" + _digest(f"{parent.id}/{batch}/{ordinal}")
            self._put(_Row(receipt_id, event["time_ms"], "开仓委托结束",
                           "CANCEL", True, reason + progress, detail, parent.position, parent.side,
                           parent.leverage, stage="PROGRAM", approach=parent.approach,
                           original=parent.id, order_state=entry_status(o)))
        self._orders_through = through

    def _monthly(self, out, cp):
        try:
            stamp = _signature(out / token_totals.FILE), _signature(out / "costs.sqlite")
            if self._totals_stamp == stamp:
                return
            with ExitStack() as stack:
                costs = _costs(stack, cp, out)
                if costs is not None:
                    self._totals = token_totals.read(out, costs)
                    self._totals_stamp = stamp
        except (sqlite3.Error, ValueError, KeyError, TypeError, OSError, OverflowError):
            # Keep the last good total. An auxiliary database cannot hide a position.
            return

    def _settle_adjustments(self, db):
        # A cancellation ACK can arrive in a later batch with no model reply.
        # Seek the events primary key and only inspect the newly committed interval.
        through = db.execute("SELECT MAX(id) FROM batches").fetchone()[0]
        for (body,) in db.execute(
            "SELECT payload FROM events WHERE batch BETWEEN ? AND ? "
            "AND kind IN ('PLAN_APPLIED','PLAN_ABORTED') ORDER BY batch,ordinal",
            (min(self._adjustments.values()), through),
        ):
            event = _unpack(body)
            cid = event["command_id"]
            if self._adjustments.pop(cid, None) is None or event["kind"] == "PLAN_APPLIED":
                continue
            reason = _REASON.get(event["reason"], "后续委托未通过复核")
            row = self._rows[cid]
            self._put(replace(row, success=False, result=f"{row.result}调仓未完成，{reason}。"))
        self._adjustments = dict.fromkeys(self._adjustments, through + 1)

    def _finish(self, db, batch, result, planning=None):
        check(self._pending, "MISSING_DASHBOARD_REQUEST")
        cid, at, trigger, held, model, version, touch, idle, purpose, manual = self._pending
        stage = {"PLAN": "PLAN", "SUPPLEMENT": "PLAN", "HOLD": "HOLD", "CLOSE": "CLOSE"}.get(purpose)
        self._pending = None
        check(
            result["command_id"] == cid == "d-" + result["snapshot_id"]
            and model == result["model"]
            and at == result["snapshot_ms"],
            "MISMATCHED_DASHBOARD_RESULT",
        )
        if _empty_reply(result):
            self._bill(_EmptyCall(cid, at), result)
            return
        action = result.get("action")
        if action not in _ACTIONS:
            action = "ERROR"
        if action == "WAIT" and held:
            action = "HOLD"
        success = action != "ERROR" and result["outcome"] in ("APPROVED", "ACCEPTED")
        code = result.get("reason")
        fail = _REASON.get(code, "指令未通过校验")
        issue = (planning or {}).get("issue") or {}
        if code and code == issue.get("reason"):
            fail = _planning_issue(issue) or fail
        reason = _text(result.get("notes", {}).get("why")) or ("未记录判断依据" if success else fail)
        if neutral := _neutral_result(result):
            # The model may have requested a trade, but there is no submitted
            # order to link to a position. Keep billing and the verified intent.
            action, reason, detail = neutral
            success = None
        else:
            detail = _RESULTS[action] if success else fail
        approach = None
        if action == "WAIT" and success and stage:
            if result.get("notes", {}).get("planning_status") == "SUPPLEMENT":
                if issue or not planning:
                    action, reason = "REVISE", _planning_issue(issue) or "计划需要补充或调整"
                    detail = "本轮允许补充一次，尚未授权交易。"
                else:
                    draft = planning.get("proposal", {})
                    action, reason = "PREVIEW", _text(draft.get("why")) or "已完成计划试算"
                    detail = "仅核算成本与风险，尚未授权交易。"
                    approach = _method(draft)
            elif stage == "CLOSE" and manual:
                action, detail = "ACK", "已反馈平仓结果，本次未申请开仓。"
            elif stage == "CLOSE":
                detail = "已反馈上一回合结果，暂不开启新仓。"
        plan = side = leverage = condition = None
        if action not in _PASSIVE:
            if version != self._config:
                for number, raw in db.execute(
                    """SELECT c.version,i.payload FROM config_versions c JOIN inputs i USING(event_id)
                       WHERE c.version>? AND c.version<=? ORDER BY c.version""",
                    (self._config, version),
                ):
                    config = _unpack(raw).payload
                    self._config = number
                    self._legacy_leverage = format(_config_leverage(config, self._legacy_leverage), "f")
                    if number == 1 and "position" in config:
                        qty = decimal(config["position"]["qty"])
                        self._plan = "seed", "LONG" if qty > 0 else "SHORT", self._legacy_leverage
                check(version == self._config and self._legacy_leverage, "MISSING_DASHBOARD_CONFIG")
            if action == "OPEN":
                plan, side, leverage, condition, alias, approach = _entry(db, batch, cid, self._legacy_leverage)
                if success:
                    check(plan, "MISSING_OPEN_COMMAND")
                    self._plan = plan, side, leverage
                    self._approach = approach
                    if alias:
                        # A retry can reuse the plan id. Only this accepted authorization
                        # owns its proposal's fills, never the preceding trial call.
                        self._proposals[alias] = cid if alias not in self._proposals else None
                else:
                    plan = None
            elif held or action in ("CANCEL", "MANAGE"):
                # The paper engine permits one plan at a time. A waiting entry
                # can be cancelled before even its first fill. A flat WAIT,
                # however, must never inherit the previous round's direction.
                plan, side, leverage = self._plan
                approach = self._approach
        if issue := _reply_error(result):
            reason, detail = issue
        if success and condition:
            detail = _entry_condition(condition) + "。"
        if success and action == "MANAGE":
            cmd = _command(db, batch, cid)
            if parts := _management(cmd):
                detail = f"已受理调仓指令（{parts}）。"
            if cmd.get("replace") or (cmd.get("cancel") and (cmd.get("add") or cmd.get("reduce"))):
                self._adjustments[cid] = batch
        detail += _wake_detail(touch, idle, result)
        row = _Row(
            cid,
            at,
            trigger,
            action,
            success,
            reason,
            detail,
            plan,
            side,
            leverage,
            None if code == "INTERRUPTED" else result.get("delay_ms"),
            stage=stage,
            approach=approach,
            conditional=bool(condition and success),
        )
        self._bill(row, result)

    def _bill(self, row, fields):
        self._put(row.billed(fields))
        if fields.get("model") != "mock" and fields.get("billing_status") in (
            None,
            "NO_RECEIPT",
            "RESERVED",
        ):
            self._wanted[row.id] = fields.get("model")
            self._lookup.add(row.id)
        else:
            self._wanted.pop(row.id, None)
            self._reserved.discard(row.id)
            self._lookup.discard(row.id)

    def _review(self, rid, end, *, status=None):
        self._claims.pop(rid, None)
        old = self._rows.get(rid)
        action, at = self._applied.get(rid, (None, end))
        reply = self._reviews.get(rid)
        complete = bool(action or reply or status == "CANDIDATE")
        if not complete and status == "EMPTY" and not old:
            self._put(_EmptyCall(rid, end))
            return
        if reply:
            recorded, reason, note = reply
            if not action:
                at = recorded
        else:
            reason = "复盘摘要已归档" if complete and end <= self._archived else "暂无可用复盘摘要"
            note = ""
        if action:
            result = _APPLIED[action]
        elif complete:
            # CANDIDATE means the reviewer returned a validated answer.
            # Applying the advice is separate, and can be skipped entirely.
            result = "已完成复盘，交易准则尚未变更"
        else:
            result = _REASON.get(status, "复盘未完成")
            reason = result
        if isinstance(old, _Row):
            row = replace(old, at=at, success=complete, reason=reason, result=result)
        else:
            row = _Row(rid, at, "周期复盘", "REVIEW", complete, reason, result, stage="REVIEW")
            self._wanted[rid] = None
            self._lookup.add(rid)
        if note:
            row = replace(row, result=result + "。后续验证：" + note)
        self._put(row)

    def _history(self, out, session):
        path = _path(out)
        try:
            stamp = _signature(path)
            if stamp is None or stamp == self._history_stamp:
                return
            uri = path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as db:
                db.execute("BEGIN")
                tables = _tables(db)
                if "attempts_v1" in tables:
                    for rid, end in db.execute(
                        """SELECT request_id,end_ms FROM attempts_v1
                           WHERE session=? AND end_ms>? ORDER BY end_ms""",
                        (session, self._attempt_end),
                    ):
                        if _REVIEW_ID.fullmatch(rid) and rid not in self._rows:
                            self._claims[rid] = end
                            self._wanted[rid] = None
                            self._lookup.add(rid)
                        self._attempt_end = end
                if "reviews_v1" in tables:
                    for cid, end, at, raw, facts in db.execute(
                        f"""SELECT {_REVIEW_COLUMNS} FROM reviews_v1
                           WHERE session=? AND end_ms>? ORDER BY end_ms""",
                        (session, self._reply_end),
                    ):
                        rid = "review-" + cid
                        self._reply_end = end
                        if not _REVIEW_ID.fullmatch(rid):
                            continue
                        try:
                            answer = parse_reply(raw, review_id=cid)
                        except ValueError:
                            self._review(rid, end, status="INVALID_REPLY")
                            continue
                        self._reviews[rid] = at, _review_reason(facts, answer["evidence"]), answer["check"]
                        self._review(rid, end)
                        self._hot[end] = rid
                # Retention removes proposals, never claims or activation
                # evidence. Do not keep purged rationale alive until restart.
                if "review_totals_v1" in tables:
                    self._archived = review_totals(db, session)["last_end_ms"]
                    for end in list(self._hot):
                        if end <= self._archived:
                            if db.execute(
                                "SELECT 1 FROM reviews_v1 WHERE session=? AND end_ms=?", (session, end)
                            ).fetchone():
                                continue
                            rid = self._hot.pop(end)
                            self._reviews.pop(rid, None)
                            self._review(rid, end, status="CANDIDATE")
            self._history_stamp = stamp
        except (sqlite3.Error, ValueError, OSError):
            # The next refresh retries. An auxiliary reader must never prevent
            # an already committed paper decision from reaching the screen.
            return

    def _receipts(self, out, cp):
        if not self._wanted:
            return
        try:
            stamp = _signature(out / "costs.sqlite")
            if stamp is None or stamp == self._cost_stamp and not self._lookup:
                return
            with ExitStack() as stack:
                costs = _costs(stack, cp, out)
                if costs is None:
                    return
                # The budget is append-only except for settlement of a reservation.
                # Point-read outstanding reservations and new claims only. A call
                # interrupted before booking may never have a receipt.
                changed = self._lookup | self._reserved
                latest = costs.db.execute("SELECT MAX(rowid) FROM model_calls_v1").fetchone()
                last = latest[0] or 0
                if self._bill_cursor >= 0 and last > self._bill_cursor:
                    for (cid,) in costs.db.execute(
                        "SELECT request_id FROM model_calls_v1 WHERE rowid>?", (self._bill_cursor,)
                    ):
                        if cid in self._wanted:
                            changed.add(cid)
                for cid in changed:
                    receipt = costs.receipt(cid)
                    if not receipt or self._wanted[cid] not in (None, receipt["provider"]):
                        continue
                    if receipt["status"] == "RESERVED":
                        self._reserved.add(cid)
                        continue
                    if cid in self._claims:
                        self._review(cid, self._claims[cid], status=receipt["status"])
                    self._bill(self._rows[cid], billing_fields(receipt))
                self._bill_cursor = last
                self._lookup.clear()
                self._cost_stamp = stamp
        except (sqlite3.Error, ValueError, KeyError, OSError):
            return
