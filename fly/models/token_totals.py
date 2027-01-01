"""Rebuildable monthly token totals for the deployed account's dedicated cost ledger."""

from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3

from fly.model import check, integer
from fly.sqlite_tx import immediate


FILE = "token-usage.sqlite"
_ZONE = timezone(timedelta(hours=8))


def _month(ms):
    dt = datetime.fromtimestamp(ms // 1000, _ZONE)
    return int(dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()) * 1000


def _path(root):
    path = Path(root) / FILE
    for suffix in ("", "-journal", "-wal", "-shm"):
        file = path.with_name(FILE + suffix)
        check(not file.is_symlink(), "UNSAFE_TOKEN_LEDGER")
    if path.exists():
        check(path.is_file() and path.stat().st_nlink == 1, "UNSAFE_TOKEN_LEDGER")
    return path


def _delta(source, cursor, pending):
    """Each cost row is appended once and only RESERVED rows can still change."""
    changes = defaultdict(lambda: [0, 0])
    unresolved = set()
    query = "SELECT rowid,now_ms,status,usage FROM model_calls_v1 WHERE rowid"

    def add(row):
        key, when, status, raw = row
        if status == "RESERVED":
            unresolved.add(key)
        elif raw is not None:
            usage = json.loads(raw)
            count = changes[_month(when)]
            count[0] += integer(usage["input_tokens"], minimum=1)
            count[1] += integer(usage["output_tokens"])

    for key in pending:
        row = source.execute(query + "=?", (key,)).fetchone()
        check(row is not None, "MISSING_BUDGET_CLAIM")
        add(row)
    for row in source.execute(query + ">? ORDER BY rowid", (cursor,)):
        cursor = row[0]
        add(row)
    return changes, cursor, unresolved


def _progress(db, identity):
    row = db.execute("SELECT through FROM progress WHERE budget=?", (identity,)).fetchone()
    pending = {r[0] for r in db.execute("SELECT claim FROM pending WHERE budget=?", (identity,))}
    return (row[0] if row else 0), pending


def sync(root, budget):
    """Serialize projections only after cost commit. Retry after a crash from the last cursor."""
    path = _path(root)
    if not path.exists():
        path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0.3)) as db, immediate(db):
        db.execute("CREATE TABLE IF NOT EXISTS progress(budget TEXT PRIMARY KEY, through INTEGER NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS pending(budget TEXT, claim INTEGER, PRIMARY KEY(budget,claim))")
        db.execute("CREATE TABLE IF NOT EXISTS monthly(budget TEXT, month_ms INTEGER, "
                   "input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, PRIMARY KEY(budget,month_ms))")
        previous, pending = _progress(db, budget.identity)
        changes, cursor, unresolved = _delta(budget.db, previous, pending)
        if previous and previous == cursor and pending == unresolved:
            return
        db.executemany(
            "INSERT INTO monthly VALUES(?,?,?,?) ON CONFLICT(budget,month_ms) DO UPDATE SET "
            "input_tokens=input_tokens+excluded.input_tokens,output_tokens=output_tokens+excluded.output_tokens",
            ((budget.identity, month, *counts) for month, counts in changes.items()),
        )
        db.executemany(
            "DELETE FROM pending WHERE budget=? AND claim=?",
            ((budget.identity, key) for key in pending - unresolved),
        )
        db.executemany(
            "INSERT INTO pending VALUES(?,?)", ((budget.identity, key) for key in unresolved - pending)
        )
        db.execute("INSERT OR REPLACE INTO progress VALUES(?,?)", (budget.identity, cursor))


def read(root, budget):
    """Include the unprojected tail if a worker died immediately after settling a bill."""
    totals, cursor, pending = {}, 0, set()
    try:
        path = _path(root)
        if path.exists():
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                db.execute("BEGIN")
                cursor, pending = _progress(db, budget.identity)
                totals = dict(db.execute(
                    "SELECT month_ms,input_tokens+output_tokens FROM monthly WHERE budget=?",
                    (budget.identity,),
                ))
    except (OSError, sqlite3.Error, ValueError):
        # The immutable cost receipts are sufficient even during a projection outage.
        totals, cursor, pending = {}, 0, set()
    changes, _, _ = _delta(budget.db, cursor, pending)
    for month, counts in changes.items():
        totals[month] = totals.get(month, 0) + sum(counts)
    return totals
