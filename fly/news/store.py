"""One durable news receipt and all of its effects per SQLite transaction."""

import json
from pathlib import Path
import sqlite3
import time
import uuid

from fly.sqlite_tx import configure_connection, immediate
from . import calendar, events
from .model import VERSION, decision, digest, encode, number, prepare, require

APP_ID = 0x464C594E
SCHEMA = """
CREATE TABLE receipts(
 seq INTEGER PRIMARY KEY, receipt_id TEXT UNIQUE NOT NULL, recv INTEGER NOT NULL,
 available INTEGER NOT NULL, source TEXT NOT NULL, kind TEXT NOT NULL,
 body TEXT NOT NULL, fingerprint TEXT NOT NULL, event_id TEXT, version INTEGER,
 outcome TEXT NOT NULL, reason TEXT NOT NULL, disposition TEXT NOT NULL, fact TEXT,
 uid TEXT, origin TEXT, canonical TEXT, group_key TEXT, feed TEXT, checkpoint TEXT,
 UNIQUE(event_id,version));
CREATE INDEX received ON receipts(available,seq);
CREATE INDEX ids ON receipts(uid,seq);
CREATE INDEX originals ON receipts(origin,seq);
CREATE INDEX links ON receipts(canonical,seq);
CREATE INDEX groups ON receipts(group_key,seq);
CREATE INDEX health ON receipts(feed,seq);
CREATE INDEX health_status ON receipts(feed,reason,seq) WHERE feed IS NOT NULL;
CREATE INDEX story_versions ON receipts(seq,event_id) WHERE kind='story' AND version IS NOT NULL;
CREATE INDEX cursors ON receipts(source,seq) WHERE checkpoint IS NOT NULL;
CREATE TABLE reviews(
 seq INTEGER NOT NULL REFERENCES receipts(seq), event_id TEXT NOT NULL, version INTEGER NOT NULL,
 reason TEXT NOT NULL, PRIMARY KEY(event_id,version,reason),
 FOREIGN KEY(event_id,version) REFERENCES receipts(event_id,version));
CREATE INDEX review_seq ON reviews(seq);
"""


def wall_ms():
    return time.time_ns() // 1_000_000


class Store:
    def __init__(self, path, *, readonly=False, create=False):
        self.path = Path(path).resolve()
        if create:
            self.path.touch(exist_ok=False, mode=0o600)
        mode = "ro" if readonly else "rw"
        self.db = sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            if create:
                configure_connection(self.db)
                self.db.executescript(
                    f"BEGIN IMMEDIATE; PRAGMA application_id={APP_ID}; PRAGMA user_version=1;"
                    + SCHEMA
                    + "COMMIT;"
                )
            else:
                require(
                    self.db.execute("PRAGMA application_id").fetchone()[0] == APP_ID
                    and self.db.execute("PRAGMA user_version").fetchone()[0] == 1,
                    "not a supported news database",
                )
                if not readonly:
                    configure_connection(self.db)
        except BaseException:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.db.close()

    def latest(self, eid):
        row = self.db.execute(
            "SELECT fact FROM receipts WHERE event_id=? AND version IS NOT NULL ORDER BY version DESC LIMIT 1",
            (eid,),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def confirmations(self, eid, item):
        """An unchanged re-publication can confirm a value without a new fact version."""
        for row in self.db.execute(
            """SELECT body FROM receipts
               WHERE event_id=? AND kind=? AND source=? AND outcome IN ('NEW','UPDATE','DUPLICATE')""",
            (eid, item["kind"], item["source"]),
        ):
            yield json.loads(row[0])["payload"]

    def story_match(self, field, value, since=0):
        require(field in {"uid", "origin", "canonical", "group_key"}, "bad key")
        exclude = (
            "outcome!='STALE'"
            if field == "uid"
            else "outcome NOT IN ('STALE','IGNORED') AND event_id IS NOT NULL"
        )
        row = self.db.execute(
            f"""SELECT event_id,body FROM receipts WHERE {field}=? AND recv>=?
                 AND {exclude} ORDER BY seq DESC LIMIT 1""",
            (value, since),
        ).fetchone()
        if row:
            return {"event_id": row[0], "payload": json.loads(row[1])["payload"]}

    def checkpoint(self, source="reuters"):
        row = self.db.execute(
            """SELECT checkpoint FROM receipts WHERE source=? AND checkpoint IS NOT NULL
                               ORDER BY seq DESC LIMIT 1""",
            (source,),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def last(self):
        row = self.db.execute("SELECT seq,available FROM receipts ORDER BY seq DESC LIMIT 1").fetchone()
        return tuple(row) if row else (0, 0)

    def cut(self, as_of=None, through=None):
        end, now = self.last()
        limit = end if through is None else number(through, "through", end)
        # Availability is monotonic by construction. Use the (available,seq)
        # index even deep in a replay, then apply the independent sequence cap.
        if as_of is None:
            if limit != end:
                row = self.db.execute("SELECT available FROM receipts WHERE seq=?", (limit,)).fetchone()
                now = row[0] if row else 0
            return now, limit
        now = number(as_of)
        row = self.db.execute(
            "SELECT seq FROM receipts WHERE available<=? ORDER BY available DESC,seq DESC LIMIT 1",
            (now,),
        ).fetchone()
        return now, min(row[0], limit) if row else 0

    def facts(self, through, *, agenda=False, story_after=0):
        # Calendar IDs start with an uppercase topic. Their schedules can
        # predate the story window by months. Keep both index ranges separate.
        latest = """SELECT max(seq) AS last_seq FROM receipts
                    WHERE event_id<'story:' AND version IS NOT NULL AND seq<=:end GROUP BY event_id"""
        if not agenda:
            latest += """ UNION ALL
                    SELECT max(seq) FROM receipts
                    WHERE seq>:start AND seq<=:end AND version IS NOT NULL
                      AND kind='story' AND event_id LIKE 'story:%' GROUP BY event_id"""
        rows = self.db.execute(
            f"SELECT fact FROM receipts JOIN ({latest}) ON seq=last_seq ORDER BY seq",
            {"start": story_after, "end": through},
        )
        for row in rows:
            yield json.loads(row[0])

    def record(self, raw):
        item = prepare(raw)
        with immediate(self.db):
            return self._save(item)

    def emit(self, kind, source, payload, checkpoint=None, *, received=None):
        now = wall_ms() if received is None else received
        data = dict(kind=kind, source=source, payload=payload, recv_ms=now, receipt_id=uuid.uuid4().hex)
        if checkpoint is not None:
            data["checkpoint"] = checkpoint
        item = prepare(data)
        with immediate(self.db):
            return self._save(item, live=True)

    def _save(self, item, *, live=False):
        require(item["schema"] == VERSION, "unsupported schema")
        rid = item["receipt_id"]
        existing = self.db.execute(
            "SELECT seq,body FROM receipts WHERE receipt_id=?", (rid,)
        ).fetchone()
        if existing:
            original = existing[1]
            if "calendar_order" in item and "calendar_order" not in json.loads(original):
                item = item.copy()
                item.pop("calendar_order")
            require(original == encode(item), "receipt ID reused with different data")
            return existing[0]
        kind = item["kind"]
        if kind == "story":
            d = events.apply(self, item)
        elif kind in {"schedule", "release"}:
            d = calendar.apply(self, item)
        else:
            d = decision(kind.upper(), item["payload"].get("status", "TICK"))
        if live:
            item["available_ms"] = max(wall_ms(), item["recv_ms"])
        now = item["available_ms"]
        require(now >= self.last()[1], "out of order availability")
        fact = d["fact"]
        eid = d["event_id"]
        if fact:
            old = self.latest(eid) or {}
            fact.update(
                cursor=self.last()[0] + 1,
                event_id=eid,
                version=old.get("version", 0) + 1,
                receipt_id=rid,
                first_received_ms=old.get("first_received_ms", item["recv_ms"]),
                received_ms=item["recv_ms"],
                available_ms=now,
                source=item["source"],
                disposition=d["disposition"],
                reason=d["reason"],
            )
        body = encode(item)
        result = self.db.execute(
            """INSERT INTO receipts(receipt_id,recv,available,source,kind,body,fingerprint,
            event_id,version,outcome,reason,disposition,fact,uid,origin,canonical,group_key,feed,checkpoint)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                rid,
                item["recv_ms"],
                now,
                item["source"],
                kind,
                body,
                digest(body),
                eid,
                fact and fact["version"],
                d["outcome"],
                d["reason"],
                d["disposition"],
                encode(fact) if fact else None,
                *events.keys(item),
                item["payload"].get("feed") if kind == "health" else None,
                encode(item["checkpoint"]) if "checkpoint" in item else None,
            ),
        )
        seq = result.lastrowid
        if fact and d["disposition"] == "URGENT":
            self._review(seq, fact, d["reason"])
        if kind == "clock":
            horizon = item["payload"]["horizon_ms"]
            for scheduled in self.facts(seq, agenda=True):
                if (
                    scheduled["priority"] == "S"
                    and calendar.state(scheduled, now) == "COUNTDOWN"
                    and scheduled["schedule"]["scheduled_ms"] <= now + horizon
                ):
                    self._review(seq, scheduled, "APPROACHING")
        return seq

    def _review(self, seq, fact, reason):
        self.db.execute(
            """INSERT INTO reviews VALUES(?,?,?,?)
                          ON CONFLICT(event_id,version,reason) DO NOTHING""",
            (seq, fact["event_id"], fact["version"], reason),
        )
