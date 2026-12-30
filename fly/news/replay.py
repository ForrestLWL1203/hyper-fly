"""Batch rollback on malformed lines. Verify using persisted rule outputs, never today's news."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from fly.sqlite_tx import immediate

from .model import decode, prepare, require
from .store import Store, wall_ms


def ingest(store, path, *, manual=False):
    with open(path, encoding="utf-8") as stream, immediate(store.db):
        before = store.last()[0]
        for n, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                raw = decode(line)
                if manual:
                    # Older verification times are evidence, never a retroactive arrival time.
                    require(isinstance(raw, dict) and "available_ms" not in raw, "manual envelope")
                    raw["recv_ms"] = wall_ms()
                item = prepare(raw)
                if manual:
                    require(
                        item["kind"] == "schedule" and item["source"] == "manual",
                        "expected manual schedule",
                    )
                store._save(item)
            except (ValueError, TypeError, KeyError, OverflowError) as exc:
                raise ValueError(f"line {n} — {exc}") from exc
        end = store.last()[0]
    return {"written": end - before, "through_cursor": end}


def verify(store):
    require(store.db.execute("PRAGMA quick_check").fetchone()[0] == "ok", "SQLite integrity")
    end = store.last()[0]
    with TemporaryDirectory() as tmp, Store(Path(tmp) / "check.sqlite", create=True) as target:
        with immediate(target.db):
            for row in store.db.execute("SELECT * FROM receipts WHERE seq<=? ORDER BY seq", (end,)):
                seq = target._save(json.loads(row["body"]))
                other = target.db.execute("SELECT * FROM receipts WHERE seq=?", (seq,)).fetchone()
                require(tuple(row) == tuple(other), f"mismatch at {seq}")
            for db in (store.db, target.db):
                require(not db.execute("PRAGMA foreign_key_check").fetchone(), "broken reference")
            q = "SELECT * FROM reviews WHERE seq<=? ORDER BY seq,event_id,version,reason"
            original = store.db.execute(q, (end,)).fetchall()
            require(original == target.db.execute(q, (end,)).fetchall(), "review mismatch")
    return {
        "verified": True,
        "through_cursor": end,
        "reviews": len(original),
        "basis": "persisted_features",
    }
