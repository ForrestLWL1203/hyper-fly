"""Local calendar advice. Only imminent risk with no timely review may add a wake."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from fly import diagnostics
from fly.market.model import digest
from fly.model import check, integer
from .news import _TOPIC


MINUTE = 60_000
LEAD = 240 * MINUTE
IMMINENT = 15 * MINUTE
_FIELDS = (
    "event_id",
    "topic",
    "period",
    "revision",
    "known_ms",
    "source",
    "status",
    "local_time",
    "timezone",
    "scheduled_ms",
)


def _read(path, now):
    from fly.news.schedule import read_calendar

    return read_calendar(path, as_of_ms=now)


def _end(event):
    return event["scheduled_ms"] + (60 if event["topic"] == "POWELL" else 30) * MINUTE


def _utc(at):
    return datetime.fromtimestamp(at // 1000, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _describe(event, now):
    name = _TOPIC[event["topic"]]
    at = event["scheduled_ms"]
    if at is None:
        zone = "美东" if event["timezone"] == "America/New_York" else "UTC"
        return f"{name} {zone}{event['local_time']}，具体时刻待定"
    if now >= at:
        return f"{name}计划时刻{_utc(at)}已到，实际结果未知，观察至{_utc(_end(event))}"
    seconds = (at - now + 999) // 1000
    left = f"{seconds // 60}分{seconds % 60}秒" if seconds % 60 else f"{seconds // 60}分钟"
    return f"{name}预计{_utc(at)}，距今{left}"


def _release(old, current):
    name = _TOPIC[old["topic"]]
    if current["status"] == "CANCELED":
        return name + "原日程已取消"
    if current["status"] == "POSTPONED" or current["scheduled_ms"] is None:
        return name + "原时刻已撤回，新时刻待定"
    if current["scheduled_ms"] != old["scheduled_ms"]:
        return f"{name}已改期至{_utc(current['scheduled_ms'])}，原提示解除"
    return name + "计划风险窗已结束，实际结果未知"


def _advice(phase):
    if phase == "ENDED":
        return "解除不代表盘口稳定。重新评估趋势与净收益空间，盘口用于执行和风控，其他风控仍生效"
    if phase == "IMMINENT":
        return "临近事件，持仓评估减仓、提前退出及撤增险挂单。空仓可等待。计划有效时WAIT不撤单"
    if phase == "OBSERVING":
        return "警惕跳价和反抽，仍可止盈止损。空仓不急于抢反转。计划有效时WAIT不撤单"
    return "持仓评估跨事件风险及未成委托，空仓谨慎追价。计划有效时WAIT不撤单"


class CalendarAlerts:
    """A decision can acknowledge only the exact end notice it actually received.

    The next timer checks the local schedule, never the network. No result,
    price direction, hard permission or model request is inferred from a date.
    """

    def __init__(self, path, *, start_ms, saved=None):
        saved = saved or {}
        self.path = path
        self._now = integer(start_ms)
        self._due = self._now if path is not None else None
        self._revision = saved.get("revision", 0)
        self._checked = saved.get("checked_ms")
        self._missing = path is not None
        self._cached = False
        self._notice = None
        self._sent = dict(saved.get("sent", {}))
        self._shown = {e["event_id"]: dict(e) for e in saved.get("shown", ())}
        self._events = self._shown.copy()
        self._critical = ()

    def checkpoint(self):
        if self.path is None:
            return None
        return dict(
            revision=self._revision,
            checked_ms=self._checked,
            sent=self._sent.copy(),
            shown=[dict(e) for e in self._shown.values()],
        )

    def status(self):
        """Only report what the actor has already seen. No refresh or acknowledgement."""
        return dict(
            enabled=self.path is not None,
            revision=self._revision,
            checked_ms=self._checked,
            coverage_missing=self._missing,
            **({"cached": True} if self._cached else {}),
        )

    @property
    def next_due_ms(self):
        return self._due

    def updated(self, now):
        """Schedule a local re-read after a background write, never a direct AI wake."""
        if self.path is not None:
            self._due = min(self._due, max(self._now + 1, integer(now)))

    def _refresh(self, now, force=False):
        check(integer(now) >= self._now, "CALENDAR_CLOCK_REVERSED")
        self._now = now
        if self.path is None or (not force and now < self._due):
            return
        due = now + MINUTE
        try:
            data = _read(self.path, now)
            next_change = data.get("next_change_ms")
            if next_change is not None and next_change > now:
                due = min(due, next_change)
            events = {
                e["event_id"]: {k: e[k] for k in _FIELDS} for e in data["events"] if e["known_ms"] <= now
            }
            self._missing = data["coverage_missing"]
            self._cached = not self._missing and data.get("cached", False)
            # A broken/missing local file does not revoke a known schedule.
            if events or data["revision"] or not self._missing:
                self._events = events
                self._revision = data["revision"]
                self._checked = data["checked_ms"]
        except Exception as exc:
            self._missing = True
            self._cached = False
            diagnostics.failure("CALENDAR_READ_FAILED", exc, time_ms=now)

        critical = []
        for e in self._events.values():
            at = e["scheduled_ms"]
            if e["status"] == "SCHEDULED" and at is not None and now < at:
                if now < at - IMMINENT:
                    due = min(due, at - IMMINENT)
                else:
                    critical.append(e)
        self._critical = sorted(critical, key=lambda e: (e["scheduled_ms"], e["event_id"]))
        self._sent = {
            k: t
            for k, t in self._sent.items()
            if t > now and self._events.get(k, {}).get("scheduled_ms") == t
        }
        self._due = due

    def _active(self, now):
        timed, undated = [], []
        for e in self._events.values():
            if e["status"] != "SCHEDULED":
                continue
            at = e["scheduled_ms"]
            if at is not None:
                if at - LEAD <= now < _end(e):
                    timed.append(e)
            elif e["local_time"]:
                today = datetime.fromtimestamp(now // 1000, ZoneInfo(e["timezone"])).date()
                if today.isoformat() == e["local_time"]:
                    undated.append(e)
        return sorted(timed, key=lambda e: (e["scheduled_ms"], e["event_id"])), undated

    def _mark_sent(self, timed, now):
        # An overlapping release and press conference get one supplemental wake.
        self._sent.update({e["event_id"]: e["scheduled_ms"] for e in timed if e["scheduled_ms"] > now})

    def poll(self, now, *, exposed=False, next_review_ms=None, force=False):
        self._refresh(now, force)
        if exposed:
            for e in self._critical:
                at = e["scheduled_ms"]
                if at <= now or self._sent.get(e["event_id"]) == at:
                    continue
                if next_review_ms is not None and now <= next_review_ms < at:
                    continue
                self._mark_sent(self._active(now)[0], now)
                return [
                    dict(
                        reason="CALENDAR_APPROACHING",
                        topic=e["topic"],
                        event_id=e["event_id"],
                        version=e["revision"],
                        at_ms=now,
                        available_ms=e["known_ms"],
                        scheduled_ms=at,
                    )
                ]
        return []

    def for_decision(self, now, *, normal=True):
        self._refresh(now)
        result = dict(lines=[], revision=self._revision, notice=None)
        if self.path is None:
            return result
        timed, undated = self._active(now)
        self._notice = None
        if not timed and not undated and not (normal and self._shown):
            return result
        evidence = {e["event_id"]: e for e in timed + undated}
        parts = []
        if timed:
            for e in timed:
                previous = self._shown.get(e["event_id"])
                if previous and previous["scheduled_ms"] != e["scheduled_ms"]:
                    parts.append(_TOPIC[e["topic"]] + "已改期")
            self._shown.update({e["event_id"]: e for e in timed})
            if any(now < e["scheduled_ms"] <= now + IMMINENT for e in timed):
                phase = "IMMINENT"
                self._mark_sent(timed, now)
            elif any(e["scheduled_ms"] <= now for e in timed):
                phase = "OBSERVING"
            else:
                phase = "APPROACHING"
        elif normal and self._shown:
            # Wait for the last overlapping window, including its own post-event duration.
            phase = "ENDED"
            for key, old in self._shown.items():
                event = self._events.get(key, old)
                evidence[key] = event
                parts.append(_release(old, event))
            self._notice = digest([self._shown, evidence])
        else:
            phase = "DATE_ONLY"
        parts.extend(_describe(e, now) for e in timed + undated)
        parts.append(_advice(phase))
        if self._missing:
            parts.append("日历覆盖不全")
        elif self._cached:
            parts.append("按已存日程，最新变更未核实")
        return dict(
            result,
            lines=["经济日历提示 " + "。".join(parts) + "。"],
            as_of_ms=now,
            checked_ms=self._checked,
            coverage_missing=self._missing,
            phase=phase,
            events=[dict(e) for e in evidence.values()],
            notice=self._notice,
        )

    def acknowledge(self, view):
        if self._notice and view and view.get("notice") == self._notice:
            self._shown.clear()
            self._notice = None
