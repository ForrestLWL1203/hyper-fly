"""One immutable, compressed sequence per experiment. No phase-one or news tables."""

from collections import Counter, deque
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
import sqlite3
import zlib

from fly.model import check, integer
from fly.replay import load_json
from fly.sqlite_tx import configure_connection, immediate
from .core import Market
from .model import SCHEMA, Policy, canonical, digest
from .reviews import priority

APP_ID = 0x464C594D
MAX_ROW = 1024**2
MAX_BLOCK = 4 * MAX_ROW
DDL = """
CREATE TABLE settings (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL);
CREATE TABLE blocks (
  first_seq INTEGER PRIMARY KEY, last_seq INTEGER UNIQUE NOT NULL,
  start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
  packed BLOB NOT NULL, fingerprint TEXT NOT NULL
);
CREATE INDEX end_time ON blocks(end_ms);
CREATE TABLE reviews (seq INTEGER PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE tail (id INTEGER PRIMARY KEY CHECK(id=1),seq INTEGER, fingerprint TEXT);
"""


def unpack(data):
    codec = zlib.decompressobj()
    raw = codec.decompress(data, MAX_BLOCK + 1)
    check(len(raw) <= MAX_BLOCK and codec.eof and not codec.unused_data, "CORRUPT_BLOCK")
    return load_json(raw)


class _LegacyFlowPolicy(Policy):
    """Reproduce recorded volume alerts from before socket-based coverage."""

    legacy_flow = True


class Archive:
    """One writer per file. Queries open an immutable read transaction on committed blocks."""

    def __init__(self, path, *, create=False, policy=None, max_bytes=None):
        self.path = Path(path).resolve()
        self.writing = create
        self.max_bytes = max_bytes
        self.pending = []
        self.pending_bytes = 0
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.touch(exist_ok=False, mode=0o600)
        self.db = sqlite3.connect(
            self.path.as_uri() + ("?mode=rw" if create else "?mode=ro"), uri=True, isolation_level=None
        )
        try:
            if create:
                configure_connection(self.db)
                policy = policy or Policy()
                opts = {"schema": SCHEMA, "policy": asdict(policy)}
                if not policy.legacy_flow:
                    opts["flow_version"] = 2
                self.db.executescript(f"BEGIN IMMEDIATE; PRAGMA application_id={APP_ID};" + DDL)
                self.db.execute("INSERT INTO settings VALUES (1,?)", (canonical(opts),))
                self.db.execute("INSERT INTO tail VALUES (1,0,?)", (digest(opts),))
                self.db.commit()
            else:
                self.db.execute("BEGIN")
                check(
                    self.db.execute("PRAGMA application_id").fetchone()[0] == APP_ID,
                    "NOT_A_MARKET_ARCHIVE",
                )
            opts = load_json(self.db.execute("SELECT body FROM settings").fetchone()[0])
            check(opts["schema"] == SCHEMA, "UNSUPPORTED_ARCHIVE")
            self.policy = Policy.parse(opts["policy"])
            version = integer(opts.get("flow_version", 1))
            check(version in (1, 2), "UNSUPPORTED_FLOW_VERSION")
            if version == 1:
                self.policy = _LegacyFlowPolicy(**asdict(self.policy))
            self.initial = digest(opts)
            self.end, self.fingerprint = self.db.execute("SELECT seq,fingerprint FROM tail").fetchone()
            self.market = Market(self.policy)
            self.page_size = self.db.execute("PRAGMA page_size").fetchone()[0]
        except BaseException:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if self.writing and not exc_type:
                self.flush()
        finally:
            self.db.close()

    def add(self, row):
        check(self.writing, "READ_ONLY_ARCHIVE")
        event = dict(row)
        event.setdefault("seq", self.market.seq + 1)
        event.setdefault("exchange_ms", None)
        encoded = canonical(event).encode()
        length = len(encoded)
        check(length <= MAX_ROW, "RECORD_TOO_LARGE")
        # Producers can reuse mutable depth buffers after emit returns.
        event = load_json(encoded)
        if self.pending and (self.pending_bytes + length > MAX_ROW or len(self.pending) >= 256):
            self.flush()
        reason, hits = self.market.step(event)
        self.pending.append([event, reason, hits])
        self.pending_bytes += length
        if hits:
            self.flush()
        return reason, hits

    def flush(self):
        if not self.pending:
            return
        data = canonical(self.pending).encode()
        check(len(data) <= MAX_BLOCK, "BLOCK_TOO_LARGE")
        packed = zlib.compress(data, 3)
        first, last = self.pending[0][0], self.pending[-1][0]
        fingerprint = sha256(self.fingerprint.encode() + packed).hexdigest()
        with immediate(self.db):
            self.db.execute(
                "INSERT INTO blocks VALUES(?,?,?,?,?,?)",
                (first["seq"], last["seq"], first["recv_ms"], last["recv_ms"], packed, fingerprint),
            )
            self.db.executemany(
                "INSERT INTO reviews VALUES(?,?)",
                ((row["seq"], canonical(hits)) for row, _, hits in self.pending if hits),
            )
            self.db.execute("UPDATE tail SET seq=?,fingerprint=?", (last["seq"], fingerprint))
        self.end = last["seq"]
        self.fingerprint = fingerprint
        self.pending.clear()
        self.pending_bytes = 0

    def size(self):
        return self.db.execute("PRAGMA page_count").fetchone()[0] * self.page_size

    def full(self):
        return self.max_bytes is not None and self.size() >= self.max_bytes

    def records(self, through=None, as_of=None):
        limit = self.end if through is None else integer(through)
        check(limit <= self.end, "PAST_END")
        if as_of is not None:
            integer(as_of)
        previous = self.initial
        cursor = 0
        for a, b, t0, t1, packed, checksum in self.db.execute(
            "SELECT * FROM blocks ORDER BY first_seq"
        ):
            if cursor >= limit and limit < self.end:
                return
            check(sha256(previous.encode() + packed).hexdigest() == checksum, "BLOCK_MISMATCH")
            previous = checksum
            entries = unpack(packed)
            check(
                entries
                and a == cursor + 1
                and entries[0][0]["recv_ms"] == t0
                and b == a + len(entries) - 1
                and entries[-1][0]["recv_ms"] == t1,
                "BLOCK_RANGE",
            )
            for row, reason, reviews in entries:
                cursor += 1
                check(row["seq"] == cursor, "SEQUENCE_GAP")
                if cursor > limit or (as_of is not None and row["recv_ms"] > as_of):
                    return
                yield row, reason, reviews
        check(cursor == self.end and previous == self.fingerprint, "ARCHIVE_TRUNCATED")

    def rebuild(self, through=None, as_of=None, *, audit=False):
        market = Market(self.policy)
        if audit:
            stored = iter(self.db.execute("SELECT seq,body FROM reviews ORDER BY seq"))
        for row, reason, hits in self.records(through, as_of):
            current, new = market.step(row)
            check(
                current == reason and canonical(hits) == canonical(new), f"REPLAY_MISMATCH_{row['seq']}"
            )
            if hits and audit:
                check(next(stored, None) == (row["seq"], canonical(hits)), "REVIEW_MISMATCH")
        if audit:
            check(next(stored, None) is None, "EXTRA_REVIEW")
        return market

    def reviews(self, after_cursor=0, through=None):
        limit = self.end if through is None else integer(through)
        check(integer(after_cursor) <= limit <= self.end, "INVALID_CURSOR")
        for seq, body in self.db.execute(
            "SELECT seq,body FROM reviews WHERE seq>? AND seq<=? ORDER BY seq", (after_cursor, limit)
        ):
            observations = load_json(body)
            yield {"seq": seq, "priority": priority(observations), "observations": observations}

    def snapshot(self, *, after_cursor=0, through=None, as_of=None, compact=False):
        if self.writing:
            self.flush()
        # In-process consumers can read the live projection without replaying
        # a growing archive. Explicit historical cutoffs always use replay.
        if self.writing and through is None and as_of is None:
            market = self.market
        else:
            market = self.rebuild(through, as_of)
        return self._view(market, after_cursor, as_of, compact)

    def _view(self, market, after_cursor=0, as_of=None, compact=False):
        data = market.snapshot(as_of, compact)
        return with_reviews(data, self.reviews(after_cursor, market.seq), after_cursor, compact)

    def verify(self):
        if self.writing:
            self.flush()
        check(self.db.execute("PRAGMA quick_check").fetchone()[0] == "ok", "SQLITE_MISMATCH")
        state = self.rebuild(audit=True)
        return dict(
            verified=True,
            through_cursor=state.seq,
            archive_hash=self.fingerprint,
            snapshot_id=self._view(state)["snapshot_id"],
            reviews=self.db.execute("SELECT count(*) FROM reviews").fetchone()[0],
        )

    def paper_rows(self, through=None, as_of=None, *, preserve_rejections=False):
        """Replay raw observations only to a consumer that reapplies the archive policy.

        Legacy ledger-only callers cannot check rejections, so keep sending
        clock ticks in place of rejected quotes and prints by default.
        """
        for row, reason, _ in self.records(through, as_of):
            if reason is None or preserve_rejections:
                yield row
            else:
                # A rejected observation still establishes elapsed time and cursor.
                yield dict(
                    seq=row["seq"],
                    recv_ms=row["recv_ms"],
                    venue="system",
                    kind="clock",
                    exchange_ms=None,
                    payload={},
                )

    def report(self):
        if self.writing:
            self.flush()
        market = self.market if self.writing else self.rebuild()
        count = self.db.execute("SELECT count(*) FROM reviews").fetchone()[0]
        start = self.db.execute("SELECT min(start_ms) FROM blocks").fetchone()[0]
        return {
            "through_cursor": market.seq,
            "start_ms": start,
            "end_ms": market.now,
            "counts": dict(market.counts),
            "bytes": self.size(),
            "review_groups": count,
            "archive_hash": self.fingerprint,
            "health": {k: v["health"] for k, v in market.snapshot()["venues"].items()},
        }


def replay(path, source, policy=None):
    """Validate the entire input before publishing the result at the requested path."""
    import os
    from tempfile import TemporaryDirectory

    dest = Path(path).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise FileExistsError(str(dest))
    with TemporaryDirectory(dir=dest.parent) as folder:
        tmp = Path(folder) / "staging.sqlite"
        with Archive(tmp, create=True, policy=policy) as out, open(source, "rb") as src:
            for line_no, line in enumerate(src, 1):
                if not line.strip():
                    continue
                try:
                    check(len(line) <= MAX_ROW, "LINE_TOO_LARGE")
                    row = load_json(line)
                    check(isinstance(row, dict), "INVALID_ENVELOPE")
                    out.add(row)
                except (ValueError, TypeError, ArithmeticError) as exc:
                    raise ValueError(f"line {line_no}: {exc}") from exc
            check(out.market.seq, "EMPTY_INPUT")
            out.flush()
            stats = out.report()
            check(out.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0, "BUSY_ARCHIVE")
        os.link(tmp, dest)
    return stats


def with_reviews(data, reviews, after_cursor, compact):
    # A burst of depth changes must not push a sudden price move out of the brief.
    groups = {k: deque(maxlen=4 if compact else None) for k in ("urgent", "condition", "context")}
    counts = Counter()
    for group in reviews:
        key = group["priority"]
        counts[key] += 1
        groups[key].append(group)
    requests = sorted((item for items in groups.values() for item in items), key=lambda g: g["seq"])
    data["after_cursor"] = after_cursor
    data["review_requests"] = requests
    data["review_counts"] = dict(counts)
    data["omitted_groups"] = sum(counts.values()) - len(requests)
    data.pop("snapshot_id")
    data["snapshot_id"] = digest(data)
    return data
