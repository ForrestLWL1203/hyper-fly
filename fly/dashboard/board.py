"""Single-account read cache. No HTTP client owns a ledger connection or pinned WAL."""

from copy import copy
from decimal import localcontext
import logging
from pathlib import Path
from secrets import token_hex
from threading import BoundedSemaphore, Lock
from time import monotonic, time_ns

from fly.ledger import Account
from fly.model import Config, check
from fly.precision import CONTEXT, decimal
from fly.runtime.compact_state import is_compact
from fly.state import State
from fly.store import _digest, _json, _unpack
from fly.strategies import STRATEGIES, payload
from . import mapper, settings
from .decision_index import DecisionIndex
from .decisions import _text
from .inventory import Inventory
from .incremental import Rebuild, restore
from .reader import _View, _health, _model, _plain, validated_path

log = logging.getLogger(__name__)
DAY = 86_400_000
ZONE = 8 * 3600_000


class _Read(_View):
    """Pin a read transaction. Only account changes require restoring all projections."""

    def _recover(self):
        check(self.readonly and self.session_mode and self.compact, "INVALID_PAPER_SESSION")

    def checkpoint(self):
        row = self.db.execute("SELECT batch,payload,checksum FROM decision_state WHERE id=1").fetchone()
        last = self.db.execute("SELECT chain FROM decision_log ORDER BY batch DESC LIMIT 1").fetchone()
        check(
            row
            and row[0] == self.last_batch
            and row[2] == _digest(_json([last[0] if last else "", row[0], row[1]])),
            "CORRUPT_DECISION_STATE",
        )
        return _unpack(row[1])

    def inventory(self, prior=None, previous=None):
        row = self.db.execute("SELECT batch,payload FROM checkpoint WHERE id=1").fetchone()
        check(row and row[0] == self.last_batch, "INVALID_CHECKPOINT")
        if prior is not None and is_compact(row[1]):
            try:
                state = restore(self.db, row[1], prior)
                self.check_replay_cut(row[0], state)
            except (ValueError, Rebuild):
                # A cold rebuild is never allowed to bypass the digest or the ledger checks.
                log.info("dashboard.rebuild batch=%d", row[0])
            else:
                return state, Inventory(state, self.leverages(), previous=previous)
        state = self._unpack_state(row[1])
        self.check_replay_cut(row[0], state)
        return state, Inventory(state, self.leverages())

    def quote(self, state, now):
        # Neither a mark nor a book tick changes the account revision. The price,
        # channel gaps and risk clock must still come from this same commit.
        row = self.db.execute("SELECT mark,payload FROM market_state WHERE id=1").fetchone()
        s = copy(state)
        s.now, s.mark = now, decimal(row[0])
        s.book, s.book_ms, s.mark_ms, s.trade_ms, s.gaps, _ = _unpack(row[1])
        return s


def _files(out):
    result = []
    for name in ("paper.sqlite", "review/history.sqlite", "costs.sqlite", "token-usage.sqlite", "decision-history.json"):
        for suffix in ("", "-wal"):
            try:
                stat = (out / (name + suffix)).stat(follow_symlinks=False)
                result.append((stat.st_ino, stat.st_mtime_ns, stat.st_size))
            except FileNotFoundError:
                result.append(None)
    return result


class Board:
    def __init__(self, root, token=None, *, strategy="aggressive"):
        self.root = Path(root)
        self.token, self.strategy = token, strategy
        self.out = self.root if token else self.root / strategy
        self.streams = BoundedSemaphore(32)
        self.lock = Lock()
        self.expiry = 0
        self.settings_expiry = 0
        self.identity = self.files = self.state = self.cp = self.last_price = None
        self.inventory = None
        self.index = DecisionIndex()
        self.epoch = token_hex(6)
        self.mutation = self.prices = self.pages = 0
        self.last_page = None

    def invalidate(self):
        with self.lock:
            self.expiry = 0
            self.settings_expiry = 0

    def _load(self, info, now):
        out = self.out
        if self.root.is_symlink() or out.is_symlink():
            raise FileNotFoundError
        files = _files(out)
        if not files[0]:
            if not self.token:
                raise FileNotFoundError
            check(
                not self.cp and (info["mode"] == "STOPPED" or info["pending"] == "start"),
                "MISSING_LEDGER",
            )
            if self.state is None or self.state.config.strategy != info["strategy"]:
                cfg, version = Config.initial(payload(info["strategy"]))
                self.state = State(
                    cfg, Account(cfg.initial_cash), now, mode="STOPPED", execution_version=version
                )
                self.inventory = Inventory(self.state, {})
                self.mutation += 1
            return
        path = validated_path(out)
        if self.files != files:
            with _Read(path) as reader:
                cp = reader.checkpoint()
                db = reader.db
                version = db.execute("SELECT version FROM account WHERE id=1").fetchone()[0]
                identity = (files[0][0], cp["recorder"]["session"], version)
                fresh = self.identity != identity or cp["now"] < self.state.now
                if fresh:
                    reuse = (
                        self.identity
                        and self.identity[:2] == identity[:2]
                        and version > self.identity[2]
                    )
                    state, inventory = reader.inventory(
                        self.state if reuse else None, self.inventory if reuse else None
                    )
                    check(state.version == version, "ACCOUNT_VERSION_MISMATCH")
                else:
                    state, inventory = reader.quote(self.state, cp["now"]), self.inventory
                check(
                    cp.get("sources") == "live"
                    and cp["now"] == state.now
                    and cp["runtime"]["trader"] == state.config.strategy
                    and state.config.strategy in STRATEGIES,
                    "MISMATCHED_ACCOUNT",
                )
                self.index.refresh(db, cp, out, orders=state.orders)
                self.monitor_since = reader.monitor_since(cp)
            if fresh:
                self.mutation += 1
            self.files, self.cp, self.identity = files, cp, identity
            self.state, self.inventory = state, inventory
        expected = info["strategy"] if info else self.strategy
        target = info.get("target") if info and info["pending"] == "switch" else None
        check(self.state.config.strategy in (expected, target), "MISMATCHED_ACCOUNT")

    def _sync(self, now):
        info = None
        if self.token:
            from fly import control

            info = control.view(self.root)
        try:
            self._load(info, now)
        except ValueError as exc:
            if not info or str(exc) != "MISMATCHED_ACCOUNT":
                raise
            newer = control.view(self.root)
            if newer["revision"] == info["revision"]:
                raise
            info = newer
            self._load(info, now)
        s = self.state
        if self.cp:
            running, health, valid, monitor = _health(self.out, self.cp, s, now, since=self.monitor_since)
        else:
            running, valid = False, False
            health = dict.fromkeys(("book", "mark", "binance", "ai", "calendar"), "已停止")
        status = dict(strategy=s.config.strategy, now=s.now if self.cp else None, health=health)
        if info:
            status["model"] = _text(info["model"], 96) or "未知"
            status["control"] = mapper.control(info, self.token)
            status["accountVersion"] = s.version
            if not info["online"]:
                health.update(dict.fromkeys(health, "失联"))
                health["calendar"] = "已停止"
            elif info["pending"] in ("stop", "switch") or info["mode"] == "STOPPING":
                health["ai"] = "已停止"
        else:
            status.update(model=_model(self.cp), running=running)
        if self.cp and (info or running):
            mapper.apply_model_alert(status, monitor, self.cp["runtime"])
        self.inventory.revalue(s, valid)
        # Time filters and projected monthly usage roll over even without a new decision.
        day = (now + ZONE) // DAY
        self.midnight = day * DAY - ZONE
        self.usage = self.index.usage(now // 60000 * 60000)
        signature = (self.mutation, self.usage, day)
        if signature != self.last_page:
            self.last_page = signature
            self.pages += 1
        status["versions"] = dict(
            positions=f"{self.epoch}.{self.pages}",
            inventory=f"{self.epoch}.{self.mutation}",
            decisions=f"{self.epoch}.{self.index.version}.{self.mutation}.{day}",
        )
        inv = self.inventory
        # No historical rows cross the stream. Price changes on the current
        # position carry absolute values, so losing an intermediate tick is safe.
        quote = None
        if inv.current:
            row = inv.rows[inv.current]
            quote = dict(
                id=inv.current,
                row={k: row[k] for k in ("price", "pnl", "notional")},
                summary={k: inv.stats[k] for k in ("equity", "available", "unrealized")},
            )
        if quote != self.last_price:
            self.last_price = quote
            self.prices += 1
        self.quote = _plain(dict(quote, seq=self.prices)) if quote else None
        self.status = _plain(status)

    def get(self, path, query=None, *, force=False, now_ms=None):
        with self.lock, localcontext(CONTEXT):
            account_view = path == "status" and (query or {}).get("view") == "account"
            if path == "settings" or account_view or (path == "status" and (query or {}).get("view") == "settings"):
                if self.root.is_symlink() or self.out.is_symlink():
                    raise FileNotFoundError
                if path == "settings":
                    return settings.parameters(self.out)
                if force or monotonic() >= self.settings_expiry:
                    now = time_ns() // 1_000_000 if now_ms is None else now_ms
                    self.settings_header = settings.header(self.out, self.token, now)
                    self.settings_expiry = monotonic() + 1.0
                if account_view:
                    from .accounts import revision
                    try:
                        tag = revision(self.root) if self.token else "readonly"
                    except (OSError, ValueError):
                        # A bad credentials file must not disable the emergency controls.
                        tag = "unavailable"
                    return dict(self.settings_header, versions={"account": tag})
                return self.settings_header
            if force or monotonic() >= self.expiry:
                self.expiry = 0
                start = monotonic()
                self._sync(time_ns() // 1_000_000 if now_ms is None else now_ms)
                elapsed = monotonic() - start
                if elapsed > 0.15:
                    log.warning(
                        "dashboard.slow_sync elapsed_ms=%.1f orders=%d fills=%d",
                        elapsed * 1000,
                        len(self.state.orders),
                        len(self.state.fills),
                    )
                self.expiry = monotonic() + 1.0
            if path in ("status", "dashboard"):
                view = (query or {}).get("view", "positions") if path == "status" else None
                return mapper.status(self.status, self.quote, view)
            return _plain(self._page(path, query or {}))

    def _page(self, path, query):
        kind, page, days = query.get("kind", "all"), int(query.get("page", 1)), int(query.get("days", 0))
        since = self.midnight - (days - 1) * DAY if days else 0
        inv = self.inventory
        if path == "positions":
            result = inv.page(kind, page, query.get("side", ""), since, query.get("focus"))
            return mapper.positions(
                result, self.usage, self.prices, self.status["versions"]["inventory"]
            )
        if path == "decisions":
            until = int(query["until"]) if "until" in query else None
            return mapper.decisions(self.index.page(kind, page, since, until, orders=self.state.orders), self.index)
        if path == "position":
            return mapper.position(
                inv.detail(query["id"], self.state), self.index, self.status["versions"]["inventory"]
            )
        if path == "decision":
            return mapper.decision(self.index.detail(query["id"], orders=self.state.orders), inv.rows)
        if path == "exposure":
            return mapper.exposure(inv, self.state.version)
        raise ValueError("UNSUPPORTED_ROUTE")
