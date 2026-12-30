"""Hyper-Echo f0fb9c37 hyper/sqlite_tx.py:36–55,105–172.

Keep BEGIN IMMEDIATE before the body. Remove global configuration and replay
helpers, require a durable file-backed WAL and foreign key enforcement.
"""

import sqlite3
import time
from contextlib import contextmanager


def configure_connection(db: sqlite3.Connection, *, busy_timeout_ms=500):
    db.execute(f"PRAGMA busy_timeout={max(0, int(busy_timeout_ms))}")
    if db.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() != "wal":
        raise RuntimeError("WAL_REQUIRED")
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA foreign_keys=ON")
    return db


def begin_immediate(db: sqlite3.Connection, *, attempts=3, base_delay_s=0.01):
    if db.in_transaction:
        raise RuntimeError("NESTED_TRANSACTION")
    if attempts < 1 or base_delay_s < 0:
        raise ValueError("INVALID_RETRY_POLICY")
    for attempt in range(attempts):
        try:
            db.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as exc:
            # Extended result codes preserve the primary code in the low byte.
            code = getattr(exc, "sqlite_errorcode", 0) & 255
            if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or attempt + 1 == attempts:
                raise
            time.sleep(base_delay_s * 2**attempt)


@contextmanager
def immediate(db: sqlite3.Connection, *, attempts=3, base_delay_s=0.01):
    begin_immediate(db, attempts=attempts, base_delay_s=base_delay_s)
    try:
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
