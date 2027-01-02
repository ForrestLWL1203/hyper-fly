"""Dashboard ledger reads always use one pinned, read-only transaction."""

from decimal import Decimal, localcontext
from itertools import groupby
import json
from pathlib import Path
import re
from time import time_ns

from fly.decision.wire import _UNSAFE
from fly.ledger import Account
from fly.model import Config, check
from fly.precision import CONTEXT
from fly.state import State
from fly.store import Store, _digest, _json, _unpack
from fly.strategies import STRATEGIES, payload
from . import decisions
from .positions import project


_CHANNEL = {"ok": "正常", "stale": "过期", "gap": "断流"}


class _View(Store):
    """Verify projected ledger and decisions, without replaying every market tick.

    A separate offline audit remains responsible for input history and market keys.
    This store only supports a read-only, already initialized live paper account.
    """

    def __init__(self, path):
        super().__init__(path, readonly=True)

    def _recover(self):
        check(
            self.readonly and self.session_mode and self.compact,
            "INVALID_PAPER_SESSION",
        )
        row = self.db.execute(
            "SELECT batch,payload FROM checkpoint WHERE id=1"
        ).fetchone()
        check(row and row[0] == self.last_batch, "INVALID_CHECKPOINT")
        state = self._unpack_state(row[1])
        self.check_replay_cut(row[0], state)
        self._verify_decisions()
        return state

    def verified_records(self):
        fills = iter(self._state.fills)
        rows = self.db.execute("""SELECT e.batch,e.payload,b.records_hash
            FROM events e JOIN batches b ON b.id=e.batch ORDER BY e.batch,e.ordinal""")
        for _, batch in groupby(rows, key=lambda x: x[0]):
            data = list(batch)
            check(_digest(_json([r[1] for r in data])) == data[0][2], "INVALID_EVENTS")
            for _, body, _ in data:
                record = _unpack(body)
                if record["kind"] == "FILL":
                    expected = next(fills, None)
                    check(
                        expected and record == dict(expected, kind="FILL"),
                        "INVALID_FILL",
                    )
                yield record
        check(next(fills, None) is None, "MISSING_FILL")

    def leverages(self):
        return dict(decisions._leverages(self.db))

    def monitor_since(self, cp):
        # A restart keeps the session ID. On first boot there is no resume
        # boundary, so use the initial ledger cut (one primary-key lookup).
        return cp["runtime"].get("resumed_ms") or self.db.execute(
            "SELECT recv_ms FROM batches ORDER BY id LIMIT 1"
        ).fetchone()[0]


def _status(path, session, now, *, since=0):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 256_000:
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        if (
            isinstance(data, dict)
            and data.get("session") == session
            and type(data.get("updated_ms")) is int
            and data["updated_ms"] >= since
            and 0 <= now - data["updated_ms"] <= 15_000
        ):
            return data
    except (ValueError, OSError, RecursionError):
        pass
    return {}


def _feed_health(monitor):
    """Subscription health is sampled from the live market, independently of matching.

    A print can consume the simulated book immediately. Flat accounts also
    coalesce quotes. Neither event describes the state of a subscription.
    """
    def channel(key):
        value = monitor.get(key)
        if monitor.get("running") is True and isinstance(value, str):
            return _CHANNEL.get(value, "未知")
        return "未知"

    return dict(book=channel("hl_book"), mark=channel("hl_mark"), binance=channel("binance_book"))


def _calendar_health(cp, calendar):
    if not cp.get("calendar_state"):
        return "未启用"
    if not isinstance(calendar, dict) or calendar.get("coverage_missing") is None:
        return "未知"
    if calendar["coverage_missing"]:
        return "缺失"
    return "缓存" if calendar.get("cached") else "正常"


def _health(out, cp, s, now, *, since):
    info = _status(out / "status.json", cp["recorder"]["session"], now, since=since)
    stopped = cp["runtime"]["closing"] or s.mode == "STOPPED"
    running = not stopped and (
        0 <= now - s.now <= 15_000 or info.get("running") is True
    )
    inactive = "已停止" if stopped else "失联"
    calendar_text = _calendar_health(cp, info.get("calendar"))

    if not running:
        ai = inactive
    elif (
        s.frozen
        or s.receipts
        or not (s.mode == "RUNNING" or (s.mode == "PAUSED" and s.account.qty))
        or (cp["runtime"].get("paused_until") or 0) > now
    ):
        ai = "暂停"
    elif cp.get("in_flight"):
        ai = "决策中"
    else:
        ai = "待机"
    health = _feed_health(info) if running else dict.fromkeys(("book", "mark", "binance"), inactive)
    health.update(ai=ai, calendar=calendar_text if running else "已停止")
    # Preserve a clean stop's final mark. An interrupted writer cannot
    # keep a live valuation fresh simply by leaving its last clock frozen.
    mark_valid = stopped or (running and now - s.mark_ms <= s.config.stale_ms)
    return running, health, mark_valid, info


def _model(cp):
    binding = cp["runtime"]["binding"]
    model = binding.get("model_name") or cp.get("model")
    if model == "mock":
        return "本地模拟"
    if decisions._text(model, 96) and re.fullmatch(r"[A-Za-z0-9_.:/-]+", model):
        return model
    return "未知"


def _plain(item):
    if isinstance(item, Decimal):
        check(item.is_finite(), "INVALID_NUMBER")
        return format(item, "f")
    if isinstance(item, dict):
        return {k: _plain(v) for k, v in item.items()}
    if isinstance(item, (list, tuple)):
        return [_plain(v) for v in item]
    if isinstance(item, str):
        check(not _UNSAFE.search(item), "UNSAFE_OUTPUT")
    return item


def snapshot(root, strategy, *, now_ms=None):
    """Legacy read-only paired sessions retain their strategy subdirectories."""
    check(strategy in STRATEGIES, "INVALID_STRATEGY")
    return _ledger(Path(root) / strategy, strategy, now_ms)


def account_snapshot(root, status, *, now_ms=None):
    """One service, one account. Do not create a paper database on first page load."""
    out = Path(root)
    strategy = status["strategy"]
    check(strategy in STRATEGIES and not out.is_symlink(), "INVALID_ACCOUNT")
    clock = time_ns() // 1_000_000 if now_ms is None else now_ms
    db = out / "paper.sqlite"
    if db.exists() or db.is_symlink():
        # The ledger commits the new strategy before the mailbox acknowledges it.
        target = status.get("target") if status["pending"] == "switch" else None
        data = _ledger(out, strategy, clock, target=target)
    else:
        # Never report a funded, empty account if a running ledger disappears.
        check(
            status["mode"] == "STOPPED" or status["pending"] == "start",
            "MISSING_LEDGER",
        )
        cfg, version = Config.initial(payload(strategy))
        empty = State(
            cfg,
            Account(cfg.initial_cash),
            clock,
            mode="STOPPED",
            execution_version=version,
        )
        summary, positions = project(empty, (), {})
        data = _plain(
            dict(
                strategy=strategy,
                now=None,
                running=False,
                summary=summary,
                positions=positions,
                decisions=[],
                usage=decisions._usage_totals([], clock, clock),
                health=dict.fromkeys(
                    ("book", "mark", "binance", "ai", "calendar"), "已停止"
                ),
            )
        )
    data["model"] = decisions._text(status["model"], 96) or "未知"
    if not status["online"]:
        data["running"] = False
        data["health"] = dict.fromkeys(data["health"], "失联")
        data["health"]["calendar"] = "已停止"
    elif status["pending"] in ("stop", "switch") or status["mode"] == "STOPPING":
        data["health"]["ai"] = "已停止"
    return data


def validated_path(out):
    """Return a JSON-ready view. Money stays decimal strings until display."""
    path = out / "paper.sqlite"
    if out.is_symlink() or path.is_symlink() or not path.is_file():
        raise FileNotFoundError("NO_ACCOUNT")
    check(
        path.stat().st_nlink == 1
        and not (out / "review").is_symlink()
        and not any(
            (out / (name + suffix)).is_symlink()
            for name in ("paper.sqlite", "review/history.sqlite", "costs.sqlite")
            for suffix in ("", "-wal", "-shm", "-journal")
        ),
        "INVALID_ACCOUNT",
    )
    return path


def _ledger(out, strategy, now_ms, *, target=None):
    path = validated_path(out)
    with localcontext(CONTEXT), _View(path) as store:
        cp = store.decision_checkpoint()
        state = store.state
        check(
            cp.get("sources") == "live"
            and cp["now"] == state.now
            and cp["runtime"]["trader"] == state.config.strategy
            and state.config.strategy in STRATEGIES
            and state.config.strategy in (strategy, target),
            "MISMATCHED_ACCOUNT",
        )
        clock = time_ns() // 1_000_000 if now_ms is None else now_ms
        running, health, mark_valid, _ = _health(out, cp, state, clock, since=store.monitor_since(cp))
        summary, positions = project(
            state, store.verified_records(), store.leverages(), mark_valid=mark_valid
        )
        data = decisions.collect(store, cp, out, state=state)
        return _plain(
            dict(
                strategy=state.config.strategy,
                now=state.now,
                model=_model(cp),
                running=running,
                health=health,
                summary=summary,
                positions=positions,
                decisions=data["decisions"],
                usage=data["usage"],
            )
        )
