"""Bounded, private evidence for trading and review replies. Never a source of commands."""

from contextlib import closing
import json
import re
import sqlite3
import stat

from fly import diagnostics
from fly.market.model import canonical
from fly.model import check
from fly.sqlite_tx import immediate


FILE = "decision-replies.sqlite"
MAX_ROWS = 1000
MAX_BYTES = 65536
MAX_AGE_MS = 30 * 86_400_000
_PRIVATE = re.compile(
    r"(?:api[_-]?key|password|secret|access[_-]?token|private[_-]?key|reasoning(?:_content)?|"
    r"thoughtSignature)\b[\s\"']*[:=]|</?(?:think|thinking|reasoning)\b"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}|(?<![a-f0-9])(?:0x)?[a-f0-9]{64}(?![a-f0-9])",
    re.I,
)


def _skip(text, sensitive, request_id=""):
    # The review protocol echoes a public SHA-256 binding. Only exempt that
    # exact digest from the private-key heuristic, never from secret screening.
    binding = re.fullmatch(r"review-([0-9a-f]{64})", request_id)

    def private(value):
        return sensitive(value) or _PRIVATE.search(
            value.replace(binding[1], "review-id") if binding else value
        )

    if len(text.encode()) > MAX_BYTES:
        return "OVERSIZE"
    if private(text):
        return "SENSITIVE"
    if "\\" in text:
        # Inspect escaped strings too, including *all* values under duplicate keys.
        strings = []

        def pairs(fields):
            strings.extend(k + ":" for k, _ in fields)
            return fields

        try:
            decoded = json.loads(text, object_pairs_hook=pairs, parse_float=str, parse_int=str)
        except (ValueError, RecursionError):
            return "UNVERIFIABLE"
        plain = canonical(decoded) + "\n" + "\n".join(strings)
        if private(plain):
            return "SENSITIVE"
    return None


def _write(root, row):
    path = root / FILE
    for suffix in ("", "-wal", "-shm", "-journal"):
        file = root / (FILE + suffix)
        if not suffix:
            try:
                file.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                pass
        try:
            info = file.lstat()
        except FileNotFoundError:
            if suffix:
                continue
            raise
        check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not info.st_mode & 0o077,
              "UNSAFE_REPLY_ARCHIVE")
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0.05)) as db:
        db.execute("PRAGMA secure_delete=ON")
        with immediate(db, attempts=1):
            db.execute("""CREATE TABLE IF NOT EXISTS replies(
                budget TEXT NOT NULL, request_id TEXT NOT NULL, now_ms INTEGER NOT NULL,
                status TEXT NOT NULL, field_issue TEXT, wait_timer TEXT, content TEXT NOT NULL,
                PRIMARY KEY(budget, request_id))""")
            db.execute("CREATE INDEX IF NOT EXISTS replies_time ON replies(now_ms)")
            db.execute("INSERT INTO replies VALUES(?,?,?,?,?,?,?) ON CONFLICT DO NOTHING", row)
            db.execute("DELETE FROM replies WHERE now_ms < ?", (row[2] - MAX_AGE_MS,))
            db.execute("""DELETE FROM replies WHERE rowid IN (
                SELECT rowid FROM replies ORDER BY now_ms DESC, rowid DESC LIMIT -1 OFFSET ?
            )""", (MAX_ROWS,))


def record(budget, request_id, now, status, issue, timer, choice, sensitive):
    """Archive only adapter-selected final text. Failure cannot invalidate a paid call."""
    if getattr(budget, "account_dir", None) is None or not choice:
        return
    try:
        text = choice["message"]["content"]
        if not text.strip():
            return
        reason = _skip(text, sensitive, request_id)
        if reason:
            diagnostics.emit("REPLY_ARCHIVE_SKIPPED", "WARNING", command_id=request_id, reason=reason)
            return
        _write(budget.account_dir, (budget.identity, request_id, now, status, issue,
                                   canonical(timer) if timer else None, text))
    except Exception as exc:
        diagnostics.emit("REPLY_ARCHIVE_FAILED", "WARNING", command_id=request_id,
                         error_type=type(exc).__name__)
