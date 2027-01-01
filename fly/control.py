"""Bounded, durable mailbox between the Dashboard and a single paper actor.

The ledger, not this mailbox, proves execution. Only the service owns the
lease, commits a new mode and acknowledges commands after an actor tick.
"""

from contextlib import closing, contextmanager, nullcontext
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import stat
import time

from fly.model import MANUAL_ACTIONS, validate_manual
from fly.strategies import STRATEGIES

_ALLOWED = {
    "STOPPED": ("start", "switch"),
    "RUNNING": ("pause", "switch", *MANUAL_ACTIONS),
    "PAUSED": ("resume", "stop", "switch", *MANUAL_ACTIONS),
    "STOPPING": (),
}
_OFFLINE = "交易服务离线，请在 Launcher 检查模拟引擎"
MODEL_REQUIRED = "请先在账户设置中验证 API Key 并启用模型"
# The read side also understands pre-switch services (no target column).
_SELECT = "SELECT * FROM control WHERE id=1"


def _paths(root):
    root = Path(root).absolute()
    return root.with_name(root.name + ".control.sqlite"), root.with_name(root.name + ".control.lock")


def _valid(path):
    if path.is_symlink():
        raise ValueError("控制路径无效")
    if path.exists():
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
            raise ValueError("控制文件无效")


def _db(path, mode):
    for suffix in ("", "-wal", "-shm", "-journal"):
        _valid(Path(str(path) + suffix))
    db = sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=1, isolation_level=None)
    db.row_factory = sqlite3.Row
    return db


def _online(lock):
    _valid(lock)
    try:
        with lock.open("rb") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return abs(time.time() - os.fstat(f.fileno()).st_mtime) < 12
    except FileNotFoundError:
        pass
    return False


def _status(row, online):
    # Old services replace the singleton without writing the new column,
    # even on a database which once ran a newer version. Keep NULL as the
    # legacy marker and never send command targets to status readers.
    status = dict(row, online=online)
    if status.pop("manual", None) is not None:
        status["manual"] = True
    return status


def view(root):
    path, lock = _paths(root)
    online = _online(lock)
    if path.exists():
        try:
            with closing(_db(path, "ro")) as db:
                row = db.execute(_SELECT).fetchone()
                if row:
                    return _status(row, online)
        except sqlite3.Error:
            if online:
                raise ValueError("交易服务状态暂不可用") from None
    return dict(
        mode="STOPPED",
        online=False,
        revision=0,
        pending=None,
        error=_OFFLINE,
        strategy="conservative",
        model="—",
    )


def require_stopped(root):
    """Check the offline mailbox under the service lease. Never assume unreadable means idle."""
    path, _ = _paths(root)
    _valid(path)
    if not path.exists():
        return  # Standalone sessions have no mailbox.
    with closing(_db(path, "ro")) as db:
        row = db.execute(_SELECT).fetchone()
        if not row or row["pending"] or row["mode"] != "STOPPED":
            raise ValueError("MODE_CONTROL_PENDING")


def submit(root, action, revision, *, strategy=None, plan_id=None, account_version=None, order_id=None):
    path, lock = _paths(root)
    if type(action) is not str or type(revision) is not int or revision < 0:
        raise ValueError("指令格式无效")
    if (action == "switch" and strategy not in STRATEGIES) or (
        action != "switch" and strategy is not None
    ):
        raise ValueError("交易风格无效")
    if action in MANUAL_ACTIONS:
        manual = dict(action=MANUAL_ACTIONS[action], plan_id=plan_id, account_version=account_version)
        if order_id is not None:
            manual["order_id"] = order_id
        try:
            validate_manual(manual)
        except ValueError:
            raise ValueError("仓位或委托参数无效") from None
    elif any(value is not None for value in (plan_id, account_version, order_id)):
        raise ValueError("指令格式无效")
    if not path.is_file() or not _online(lock):
        raise ValueError(_OFFLINE)
    try:
        with closing(_db(path, "rw")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(_SELECT).fetchone()
            if not row or row["revision"] != revision or row["pending"]:
                raise ValueError("状态已变化或有待处理的指令，请刷新后确认")
            if action not in _ALLOWED.get(row["mode"], ()):
                raise ValueError("当前状态不允许该操作")
            if not _online(lock):
                raise ValueError(_OFFLINE)
            if action in ("start", "resume") and ("model_ref" not in row.keys() or not row["model_ref"]):
                raise ValueError(MODEL_REQUIRED)
            if action in MANUAL_ACTIONS:
                if "manual" not in row.keys() or row["manual"] is None:
                    raise ValueError("请先更新交易引擎")
                db.execute(
                    """UPDATE control SET revision=revision+1,pending=?,manual=?,error=NULL
                       WHERE id=1""",
                    (action, json.dumps(manual, separators=(",", ":"))),
                )
            elif action == "switch":
                if "target" not in row.keys():
                    raise ValueError("请先更新交易引擎")
                if strategy == row["strategy"]:
                    raise ValueError("当前已使用该风格")
                # Preserve the pre-switch mode even if the actor crashes mid-close.
                db.execute(
                    """UPDATE control SET revision=revision+1,pending='switch',
                       target=?,origin=mode,error=NULL WHERE id=1""",
                    (strategy,),
                )
            else:
                db.execute(
                    "UPDATE control SET revision=revision+1,pending=?,error=NULL WHERE id=1",
                    (action,),
                )
            return _status(db.execute(_SELECT).fetchone(), True)
    except sqlite3.Error:
        raise ValueError("控制服务繁忙，请刷新查看结果") from None


@contextmanager
def lease(root):
    """Exclude other services before reading either the ledger or the last command."""
    path, lock = _paths(root)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _valid(lock)
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as handle:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("WRITER_ALREADY_ACTIVE") from None
        os.utime(fd, (0, 0))  # not online until reconstruction has committed
        yield handle


@contextmanager
def owner(root, *, mode, strategy, model, held=None, model_ref=None):
    """Publish committed state and preserve only compatible unconsumed intent."""
    if mode not in _ALLOWED or strategy not in STRATEGIES:
        raise ValueError("INVALID_CONTROL_STATE")
    path, _ = _paths(root)
    with lease(root) if held is None else nullcontext(held) as handle:
        _valid(path)
        if not path.exists():
            path.touch(mode=0o600, exist_ok=False)
        with closing(_db(path, "rw")) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS control(
                        id INTEGER PRIMARY KEY CHECK(id=1), mode TEXT NOT NULL,
                        revision INTEGER NOT NULL, pending TEXT, error TEXT,
                        strategy TEXT NOT NULL, model TEXT NOT NULL)""")
            with db:
                db.execute("BEGIN IMMEDIATE")
                columns = {c["name"] for c in db.execute("PRAGMA table_info(control)")}
                if "target" not in columns:
                    db.execute("ALTER TABLE control ADD COLUMN target TEXT")
                    db.execute("ALTER TABLE control ADD COLUMN origin TEXT")
                if "manual" not in columns:
                    db.execute("ALTER TABLE control ADD COLUMN manual TEXT")
                if "model_ref" not in columns:
                    db.execute("ALTER TABLE control ADD COLUMN model_ref TEXT")
                if "profile_leverage" not in columns:
                    db.execute("ALTER TABLE control ADD COLUMN profile_leverage INTEGER")
                if "wave_settings" not in columns:
                    db.execute("ALTER TABLE control ADD COLUMN wave_settings INTEGER")
                row = db.execute(_SELECT).fetchone()
                pending = row["pending"] if row and row["pending"] in _ALLOWED[mode] else None
                error = None
                manual = row["manual"] if pending in MANUAL_ACTIONS else ""
                if pending in MANUAL_ACTIONS and (
                    not manual or (row["mode"], row["strategy"]) != (mode, strategy)
                ):
                    pending, manual = None, ""
                    error = "账户状态已变化，请重新确认操作"
                origin = target = None
                if row and row["pending"] == "switch":
                    origin, target = row["origin"], row["target"]
                    if origin not in ("STOPPED", "RUNNING", "PAUSED") or target not in STRATEGIES:
                        raise ValueError("INVALID_SWITCH")
                    pending = "switch"
                    # Keep the original display identity throughout recovery. A paid
                    # model change is checked again on the implicit start command.
                    model = row["model"]
                    model_ref = row["model_ref"]
                if pending in ("start", "resume") and (
                    row["strategy"],
                    row["model"],
                    row["model_ref"],
                ) != (strategy, model, model_ref):
                    pending = None
                    error = "模型或交易风格已变更，请重新确认操作"
                rev = (row["revision"] if row else 0) + 1
                db.execute(
                    """INSERT OR REPLACE INTO control
                       (id,mode,revision,pending,error,strategy,model,target,origin,manual,model_ref,
                        profile_leverage,wave_settings)
                       VALUES(1,?,?,?,?,?,?,?,?,?,?,2,1)""",
                    (mode, rev, pending, error, strategy, model, target, origin, manual, model_ref),
                )
            try:
                yield Mailbox(db, handle)
            finally:
                os.utime(handle.fileno(), (0, 0))


class Mailbox:
    def __init__(self, db, handle):
        self.db = db
        self.lock = handle
        self.last_beat = None
        self.read()

    def read(self):
        now = time.monotonic()
        if self.last_beat is None or now - self.last_beat >= 2:
            os.utime(self.lock.fileno(), None)
            self.last_beat = now
        return self.db.execute(_SELECT).fetchone()

    def set_model(self, model, ref):
        # Do not invalidate an operator action that has already been accepted.
        # Previous screen revisions must be confirmed again after a change.
        return self.db.execute(
            """UPDATE control SET model=?,model_ref=?,revision=revision+1
               WHERE id=1 AND pending IS NULL AND mode IN ('RUNNING','PAUSED')""",
            (model, ref),
        ).rowcount == 1

    def publish(self, revision, mode, error=None):
        if mode not in _ALLOWED:
            raise ValueError("INVALID_CONTROL_STATE")
        # Reject a stale or repeated acknowledgement, even across a service restart.
        result = self.db.execute(
            """UPDATE control SET mode=?,revision=revision+1,pending=NULL,manual='',error=?
               WHERE id=1 AND revision=? AND target IS NULL""",
            (mode, error, revision),
        )
        if result.rowcount != 1:
            raise ValueError("CONTROL_CONFLICT")

    def switching(self, revision):
        result = self.db.execute(
            """UPDATE control SET mode='STOPPING',revision=revision+1
               WHERE id=1 AND revision=? AND pending='switch'""",
            (revision,),
        )
        if result.rowcount != 1:
            raise ValueError("CONTROL_CONFLICT")
        return revision + 1

    def switched(self, revision, strategy, mode):
        """Commit the handoff only once the journal contains the new flat preset."""
        if strategy not in STRATEGIES or mode not in ("PAUSED", "STOPPED"):
            raise ValueError("INVALID_SWITCH")
        result = self.db.execute(
            """UPDATE control SET mode=?,strategy=target,revision=revision+1,
               pending=CASE WHEN origin='RUNNING' THEN 'start' ELSE NULL END,
               origin=NULL,target=NULL,error=NULL
               WHERE id=1 AND revision=? AND pending='switch' AND target=?
               AND (origin='PAUSED')=(?='PAUSED')""",
            (mode, revision, strategy, mode),
        )
        if result.rowcount != 1:
            raise ValueError("CONTROL_CONFLICT")
