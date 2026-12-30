"""Bounded live market storage. Only the in-process Market can price a new order."""

from collections import deque
from contextlib import closing, ExitStack
from copy import deepcopy
from dataclasses import asdict, dataclass
import fcntl
from hashlib import sha256
from heapq import merge
from pathlib import Path
import sqlite3
import zlib

from fly.model import check, integer, keys
from fly.replay import load_json
from fly.sqlite_tx import configure_connection, immediate
from .cache_bars import BARS_SQL, prune_bars, read_bars, save_bars
from .candles import DAY, MINUTE, HOUR
from .core import Market, compact_venues
from .journal import Archive, unpack, with_reviews
from .model import Policy, canonical
from .reviews import priority

CACHE_ID = 0x464C5943
SCHEMA_VERSION = 1
DDL = (
    BARS_SQL
    + """
CREATE TABLE latest(id INTEGER PRIMARY KEY CHECK(id=1), packed BLOB NOT NULL, checksum TEXT NOT NULL);
CREATE TABLE signals(seq INTEGER PRIMARY KEY, recv_ms INTEGER NOT NULL, body TEXT NOT NULL);
CREATE INDEX signals_time ON signals(recv_ms);
"""
)


@dataclass(frozen=True)
class Retention:
    """Housekeeping only. These settings never change the observation windows."""

    minute_days: int = 7
    hour_days: int = 30
    review_days: int = 3
    max_reviews: int = 10000
    cleanup_minutes: int = 60
    snapshot_seconds: int = 30

    def __post_init__(self):
        for days in (self.minute_days, self.hour_days, self.review_days):
            check(integer(days) <= 3650, "INVALID_RETENTION_DAYS")
        check(integer(self.max_reviews, minimum=1) <= 1_000_000, "INVALID_REVIEW_LIMIT")
        check(integer(self.cleanup_minutes, minimum=1) <= 1440, "INVALID_CLEANUP_INTERVAL")
        check(integer(self.snapshot_seconds, minimum=1) <= 3600, "INVALID_SNAPSHOT_INTERVAL")

    @classmethod
    def parse(cls, values):
        keys(values, "", " ".join(cls.__annotations__))
        return cls(**values)


def open_reader(path):
    """Auto-detect the two formats. A cache must never masquerade as a full event archive."""
    url = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(url, uri=True)) as db:
        cache = db.execute("PRAGMA application_id").fetchone()[0] == CACHE_ID
    return MarketCache(path) if cache else Archive(path)


class MarketCache:
    def __init__(self, path, *, writing=False, policy=None, retention=None):
        self.path = Path(path).resolve()
        self.writing = writing
        self._stack = ExitStack()
        self.pending = []
        self.background = deque(maxlen=1024)
        self.start_ms = None
        self.synced_ms = None
        self.last_cleanup = None
        self.repairs = False
        self.removed = {"bars": 0, "signals": 0}
        try:
            self._open()
            self.latest = self._load()
            old = self.latest or {}
            self.retention = retention or Retention.parse(old.get("retention", {}))
            self.policy = policy or Policy.parse(old.get("policy", {}))
            self.end = old.get("snapshot", {}).get("through_cursor", 0)
            self.saved_ms = old.get("snapshot", {}).get("as_of_ms")
            self.dropped = old.get("dropped_through", 0)
            if writing:
                # Keep a monotone cursor, but never restore stale execution prices,
                # partial windows, old watch conditions or simulated positions.
                self.market = Market(self.policy)
                self.market.seq = self.start_cursor = self.end
                self.market.now = self.saved_ms or 0
            else:
                check(self.latest is not None, "EMPTY_MARKET_CACHE")
                self.start_cursor = old["start_cursor"]
        except BaseException:
            self._stack.close()
            raise

    def _open(self):
        new = False
        if self.writing:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if not self.path.exists():
                self.path.touch(mode=0o600, exist_ok=False)
                new = True
            # macOS flock() conflicts with SQLite locks on the same inode.
            lock = self._stack.enter_context(self.path.with_name(self.path.name + ".writer").open("ab"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("WRITER_ALREADY_ACTIVE") from exc
        mode = "rw" if self.writing else "ro"
        self.db = db = self._stack.enter_context(
            closing(
                sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True, isolation_level=None)
            )
        )
        if new:
            db.execute("PRAGMA auto_vacuum=FULL")
            db.executescript(
                f"BEGIN IMMEDIATE; PRAGMA application_id={CACHE_ID};"
                f"PRAGMA user_version={SCHEMA_VERSION};" + DDL + "COMMIT;"
            )
        check(db.execute("PRAGMA application_id").fetchone()[0] == CACHE_ID, "NOT_A_MARKET_CACHE")
        check(
            db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION,
            "UNSUPPORTED_MARKET_CACHE",
        )
        if self.writing:
            configure_connection(db)
            db.execute("PRAGMA wal_autocheckpoint=128")
            db.execute("PRAGMA journal_size_limit=1048576")
        else:
            db.execute("BEGIN")

    def _load(self):
        row = self.db.execute("SELECT packed,checksum FROM latest WHERE id=1").fetchone()
        if row:
            check(sha256(row[0]).hexdigest() == row[1], "BAD_CACHE_DIGEST")
            return unpack(row[0])

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if self.writing and not exc_type:
                self.flush()
        finally:
            self._stack.close()

    def add(self, row):
        check(self.writing, "READ_ONLY_CACHE")
        reason, hits = self.market.step(row)
        now = self.market.now
        if self.start_ms is None:
            self.start_ms = now
        if row["kind"] == "seed" and not reason:
            self.repairs = True
        if hits:
            group = dict(seq=self.market.seq, priority=priority(hits), observations=deepcopy(hits))
            if group["priority"] == "context" or not self.retention.review_days:
                self.background.append(group)
            else:
                self.pending.append((self.market.seq, now, canonical(hits)))
        while self.background and self.background[0]["observations"][0]["recv_ms"] < now - HOUR:
            self.background.popleft()
        # The clock drives maintenance even when both network sources stall.
        if (
            self._cleanup_due(now)
            or now - self.saved_ms >= self.retention.snapshot_seconds * 1000
            or (self.pending and (now - self.saved_ms >= 1000 or len(self.pending) >= 128))
        ):
            self.flush()
        return reason, hits

    def _cleanup_due(self, now):
        return (
            self.last_cleanup is None
            or now - self.last_cleanup >= self.retention.cleanup_minutes * MINUTE
        )

    def _prune(self, now, due):
        r = self.retention
        cutoff = self.dropped
        removed = dict(self.removed)
        if due:
            removed["bars"] += prune_bars(self.db, now, r.minute_days, r.hour_days)
            # Receive times and cursors are monotone, so any expired rows form a prefix.
            expired = self.db.execute(
                "SELECT max(seq) FROM signals WHERE recv_ms<=?", (now - r.review_days * DAY,)
            ).fetchone()[0]
            cutoff = max(cutoff, expired or 0)
        if due or self.pending:
            count = self.db.execute("SELECT count(*) FROM signals").fetchone()[0]
            if count > r.max_reviews:
                last = self.db.execute(
                    "SELECT seq FROM signals ORDER BY seq DESC LIMIT 1 OFFSET ?", (r.max_reviews,)
                ).fetchone()[0]
                cutoff = max(cutoff, last)
        if cutoff > self.dropped:
            removed["signals"] += self.db.execute(
                "DELETE FROM signals WHERE seq<=?", (cutoff,)
            ).rowcount
        return cutoff, removed

    def flush(self):
        if not self.writing or self.market.seq == self.end:
            return
        now = self.market.now
        due = self._cleanup_due(now)
        r = self.retention
        sync = self.repairs or self.synced_ms is None or now // MINUTE != self.synced_ms // MINUTE
        view = self.market.snapshot()
        with immediate(self.db):
            self.db.executemany("INSERT INTO signals VALUES(?,?,?)", self.pending)
            dropped, removed = self._prune(now, due)
            if sync:
                save_bars(
                    self.db,
                    self.market,
                    since_ms=None if self.repairs else self.synced_ms,
                    now_ms=now,
                    minute_days=r.minute_days,
                    hour_days=r.hour_days,
                )
            state = dict(
                snapshot=view,
                policy=asdict(self.policy),
                retention=asdict(r),
                start_ms=self.start_ms,
                start_cursor=self.start_cursor,
                counts=dict(self.market.counts),
                dropped_through=dropped,
                last_cleanup_ms=now if due else self.last_cleanup,
                removed=removed,
            )
            packed = zlib.compress(canonical(state).encode(), 3)
            self.db.execute(
                "INSERT OR REPLACE INTO latest VALUES(1,?,?)", (packed, sha256(packed).hexdigest())
            )
        self.end = self.market.seq
        self.dropped, self.removed = dropped, removed
        self.latest = state
        self.saved_ms = now
        self.last_cleanup = state["last_cleanup_ms"]
        if sync:
            self.synced_ms = now
            self.repairs = False
        self.pending.clear()

    def reviews(self, after_cursor=0, through=None):
        if self.writing and self.pending:
            self.flush()
        end = self.market.seq if self.writing else self.end
        limit = end if through is None else integer(through)
        check(integer(after_cursor) <= limit <= end, "INVALID_CURSOR")
        for seq, body in self.db.execute(
            "SELECT seq,body FROM signals WHERE seq>? AND seq<=? ORDER BY seq", (after_cursor, limit)
        ):
            hits = load_json(body)
            yield {"seq": seq, "priority": priority(hits), "observations": hits}

    def snapshot(self, *, after_cursor=0, through=None, as_of=None, compact=False):
        check(through is None and as_of is None, "HISTORICAL_SNAPSHOT_REQUIRES_ARCHIVE")
        if self.writing:
            if self.pending:
                self.flush()
            data = self.market.snapshot(compact=compact)
            data["source"] = "live"
        else:
            data = deepcopy(self.latest["snapshot"])
            if compact:
                compact_venues(data["venues"])
            data["source"] = "cached_observation"
            data["execution"] = {"venue": "hl", "fresh_book_and_mark": False, "executable": False}
        # Old sessions can be inspected via reviews(), never as fresh wakeups.
        start = max(integer(after_cursor), self.start_cursor)
        groups = self.reviews(start)
        if self.writing:
            background = (deepcopy(item) for item in self.background if item["seq"] > start)
            groups = merge(groups, background, key=lambda g: g["seq"])
        data["session_start_cursor"] = self.start_cursor
        data["review_gap"] = start < self.dropped
        return with_reviews(data, groups, start, compact)

    def bars(self, venue, interval, limit):
        return read_bars(self.db, venue, interval, limit)

    def report(self):
        self.flush()
        d = self.latest
        check(d is not None, "EMPTY_MARKET_CACHE")
        view = d["snapshot"]
        size = (
            self.db.execute("PRAGMA page_count").fetchone()[0]
            * self.db.execute("PRAGMA page_size").fetchone()[0]
        )
        return dict(
            storage="cache",
            through_cursor=self.end,
            start_ms=d["start_ms"],
            end_ms=self.saved_ms,
            session_start_cursor=d["start_cursor"],
            counts=d["counts"],
            bytes=size,
            size_mb=round(size / 1_000_000, 4),
            retention=d["retention"],
            bars=self.db.execute("SELECT count(*) FROM bars").fetchone()[0],
            review_groups=self.db.execute("SELECT count(*) FROM signals").fetchone()[0],
            dropped_through=self.dropped,
            last_cleanup_ms=d["last_cleanup_ms"],
            removed=d["removed"],
            health={k: v["health"] for k, v in view["venues"].items()},
        )

    def verify(self):
        self.flush()
        check(self.db.execute("PRAGMA quick_check").fetchone()[0] == "ok", "SQLITE_MISMATCH")
        state = self._load()
        check(state and state["snapshot"]["through_cursor"] == self.end, "BAD_CACHE_CURSOR")
        for seq, t, body in self.db.execute("SELECT seq,recv_ms,body FROM signals"):
            hits = load_json(body)
            check(
                self.dropped < seq <= self.end
                and hits
                and priority(hits) != "context"
                and all(h["seq"] == seq and h["recv_ms"] == t for h in hits),
                "BAD_CACHE_SIGNAL",
            )
        return dict(storage="cache", verified=True, full_replay=False, through_cursor=self.end)
