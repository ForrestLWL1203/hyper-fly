"""Recent, replaceable decision views. These files are never a recovery input."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from fly import diagnostics
from fly.decision import history_scope
from fly.market.model import digest
from fly.model import check
from fly.replay import load_json
from fly.runtime.log_archive import expand


DAYS = 30
MAX_FRAMES = 1000
MAX_ROWS = 4096
_SCHEMA = "runtime-export.1"
_FRAME = re.compile(r"[0-9]{4,19}-[0-9a-f]{12}(?:-[0-9a-f]{32})?\.json")
_READ_CAP = 2_000_000


def recent_log(store, now):
    """Seek from the latest recorded decision. A resume row can fence an earlier gap."""
    threshold = max(0, now - DAYS * 86_400_000)
    batch_floor, since = history_scope.for_store(store)
    first = store.db.execute("SELECT id,recv_ms FROM batches ORDER BY id LIMIT 1").fetchone()
    # Keep decision_log as the outer loop. There may be millions of market-only batches.
    cursor = store.db.execute(
        "SELECT d.batch,b.recv_ms,d.payload FROM decision_log AS d CROSS JOIN batches AS b "
        "ON b.id=d.batch WHERE d.batch>=? ORDER BY d.batch DESC LIMIT ?",
        (batch_floor, MAX_ROWS + 1),
    )
    rows = []
    frames = 0
    reason = None
    for batch, at, raw in cursor:
        if len(rows) == MAX_ROWS:
            reason = "ROW_LIMIT"
            break
        row = json.loads(expand(raw))
        at = max(at, row.get("transition", {}).get("at_ms", at))
        if at < threshold:
            reason = "AGE_LIMIT"
            break
        if "frame" in row:
            if frames == MAX_FRAMES:
                reason = "FRAME_LIMIT"
                break
            frames += 1
        rows.append((batch, at, row))
    if not reason and (first[0] != 1 or first[1] < threshold):
        reason = "HISTORY_LIMIT" if first[0] != 1 else "AGE_LIMIT"
    if batch_floor and not reason:
        reason = "HISTORY_LIMIT"
    rows.reverse()
    scope = dict(
        truncated=bool(reason),
        reason=reason,
        days=DAYS,
        max_frames=MAX_FRAMES,
        max_rows=MAX_ROWS,
        since_ms=rows[0][1]
        if rows and reason in ("FRAME_LIMIT", "ROW_LIMIT")
        else max(threshold, first[1], since),
        first_log_ms=rows[0][1] if rows else None,
        first_log_batch=rows[0][0] if rows else None,
        through_ms=now,
        account="current",
        order_history="omitted" if reason else "session",
    )
    return ((batch, row) for batch, _, row in rows), scope


def linked_records(results, permissions, samples, scope):
    """A result and lead/lag observation can straddle the left edge of an export."""
    linked = [r for r in results if r["command_id"] in permissions]
    starts = {r["event_id"] for r in samples if r["kind"] == "start"}
    complete = [r for r in samples if r["kind"] == "gap" or r.get("event_id") in starts]
    scope["unlinked_results"] = len(results) - len(linked)
    scope["unlinked_observations"] = len(samples) - len(complete)
    return linked, complete


def _read(path):
    """Only inspect a small, regular, private file, never follow links or block on a FIFO."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(fd)
            if (
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.geteuid()
                and info.st_nlink == 1
                and info.st_size <= _READ_CAP
            ):
                raw = file.read(_READ_CAP + 1)
                if len(raw) == info.st_size:
                    return raw
    except OSError:
        pass
    return None


def _owned(out, session):
    """The old unversioned, offline and user-edited manifests do not authorize cleanup."""
    raw = _read(out / "index.json")
    if not raw:
        return {}
    try:
        index = load_json(raw)
        if (
            not isinstance(index, dict)
            or index.get("schema") != _SCHEMA
            or index.get("session") != session
        ):
            return {}
        checksum = index.pop("checksum", None)
        if checksum != digest(index):
            return {}
        frames = index.get("frames")
        if type(frames) is not list or len(frames) > MAX_FRAMES:
            return {}
        return {
            f["cut"]["batch"]: (f["file"], f["checksum"])
            for f in frames
            if _FRAME.fullmatch(f["file"]) and type(f["checksum"]) is str
        }
    except (ValueError, TypeError, KeyError, RecursionError):
        return {}


class RuntimeFrames:
    """Artifacts are immutable. Reuse identical copies and preserve any user edits."""

    def __init__(self, out, session):
        self.out = Path(out)
        self.session = session
        self.old = _owned(self.out, session)

    def emit(self, batch, frame):
        fid = frame["id"]
        check(
            re.fullmatch("[a-f0-9]{12}", fid)
            and frame["session"] == self.session
            and frame["cut"]["batch"] == batch,
            "INVALID_EXPORT_FRAME",
        )
        data = (json.dumps(frame, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode()
        checksum = sha256(data).hexdigest()
        previous = self.old.get(batch)
        if previous and previous[1] == checksum and _read(self.out / previous[0]) == data:
            del self.old[batch]
            return dict(file=previous[0], checksum=checksum)
        base = f"{batch:04d}-{fid}"
        name = base + ".json"
        try:
            fd = os.open(self.out / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            # Includes legacy exports, user files, hard links, and symlinks.
            name = f"{base}-{uuid4().hex}.json"
            fd = os.open(self.out / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as dest:
            dest.write(data)
        return dict(file=name, checksum=checksum)

    def seal(self, index, scope):
        index.update(schema=_SCHEMA, session=self.session, scope=scope)
        index["checksum"] = digest(index)

    def retire(self, index):
        # Only after publication, and never from a directory glob or a bare file name.
        current = {row["file"] for row in index["frames"]}
        for batch, (name, checksum) in self.old.items():
            if name in current:
                continue
            path = self.out / name
            data = _read(path)
            if data is None or sha256(data).hexdigest() != checksum:
                continue
            try:
                frame = load_json(data)
                if (
                    frame["session"] == self.session
                    and frame["cut"]["batch"] == batch
                    and name.split(".")[0].split("-")[:2] == [f"{batch:04d}", frame["id"]]
                ):
                    path.unlink()
            except (ValueError, TypeError, KeyError, RecursionError):
                continue
            except OSError as exc:
                diagnostics.failure("EXPORT_CLEANUP_FAILED", exc)
