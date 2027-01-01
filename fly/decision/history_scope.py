"""Account-local analysis boundary. The engine's hash-linked recovery journal remains intact."""

import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from fly.model import check, integer
from fly.runtime.log_archive import expand


FILE = "decision-history.json"
_ERROR = "INVALID_HISTORY_BOUNDARY"


def _anchor(db, session, batch, key):
    row = db.execute("SELECT payload FROM decision_log WHERE batch=?", (batch,)).fetchone()
    check(row and isinstance(key, str) and re.fullmatch(r"d-[0-9a-f]{64}", key), _ERROR)
    log = json.loads(expand(row[0]))
    check(log.get("request_id") == key and log["frame"]["session"] == session
          and key == "d-" + log["frame"]["snapshot_hash"], _ERROR)
    return integer(log["wake"]["at_ms"])


def boundary(db, root, session):
    path = Path(root) / FILE
    check(not path.is_symlink(), _ERROR)
    if not path.exists():
        return 0, 0
    check(path.is_file() and path.stat().st_nlink == 1 and path.stat().st_size <= 1024, _ERROR)
    data = json.loads(path.read_bytes())
    check(isinstance(data, dict) and data.keys() == {"session", "batch", "request_id"}, _ERROR)
    if data["session"] != session:
        return 0, 0
    batch = integer(data["batch"], minimum=1)
    return batch, _anchor(db, session, batch, data["request_id"])


def for_store(store, session=None):
    main = store.db.execute("PRAGMA database_list").fetchone()[2]
    if not main or Path(main).name != "paper.sqlite":
        return 0, 0
    root = Path(main).parent
    if not (root / FILE).exists():
        return 0, 0
    return boundary(store.db, root, session or store.decision_checkpoint()["recorder"]["session"])


def retain_from(db, root, session, batch, request_id):
    """Operator-only maintenance. Pin to a real request, never a wall-clock estimate."""
    batch = integer(batch, minimum=1)
    at = _anchor(db, session, batch, request_id)
    check(batch >= boundary(db, root, session)[0], _ERROR)
    path = Path(root) / FILE
    with NamedTemporaryFile(mode="w", dir=root, delete=False) as pending:
        json.dump(dict(session=session, batch=batch, request_id=request_id), pending)
        pending.flush()
        os.fsync(pending.fileno())
    os.replace(pending.name, path)
    return at
