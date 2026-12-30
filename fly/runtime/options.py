"""Strict, session-scoped operator options. No credentials or trading authority."""

from dataclasses import dataclass, replace
import os
from pathlib import Path
import stat
from uuid import uuid4

from fly.model import check, integer, keys
from fly.replay import load_json
from fly.review.brief import boundary
from fly.review.cadence import Cadence


def read_private_json(path):
    # Never follow a link, block on a pipe, or accept settings writable by another user.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        check(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and not info.st_mode & 0o022
            and info.st_nlink == 1,
            "UNSAFE_SWITCH_FILE",
        )
        raw = os.read(fd, 2049)
        check(0 < len(raw) <= 2048, "INVALID_SWITCH_FILE")
        return load_json(raw.decode("utf-8"))
    finally:
        os.close(fd)


_REVIEW_FIELDS = "enabled mode hours rounds min_hours"


@dataclass(frozen=True)
class ReviewOptions:
    enabled: bool = False
    mode: str = "hybrid"
    hours: int = Cadence.hours
    rounds: int = Cadence.rounds
    min_hours: int = Cadence.min_hours
    ask_ai: bool = False

    def __post_init__(self):
        check(type(self.enabled) is bool and type(self.ask_ai) is bool, "INVALID_REVIEW_SWITCH")
        check(self.mode in ("fixed", "hybrid"), "INVALID_REVIEW_MODE")
        self.cadence()
        if self.mode == "fixed":
            boundary(0, self.hours)

    def cadence(self):
        return Cadence(self.hours, self.rounds, self.min_hours)


@dataclass(frozen=True)
class RetentionOptions:
    enabled: bool = False

    def __post_init__(self):
        check(type(self.enabled) is bool, "INVALID_RETENTION_SWITCH")


@dataclass(frozen=True)
class Options:
    session: str
    revision: int = 0
    review: ReviewOptions = ReviewOptions()
    # An off/on cycle revokes unapplied suggestions, including after restart.
    review_epoch: str | None = None
    retention: RetentionOptions = RetentionOptions()

    def patched(self, changes):
        keys(changes, optional="review retention")
        check(changes, "EMPTY_SETTINGS")
        values = changes.get("review", {})
        keys(values, optional=_REVIEW_FIELDS + " ask_ai")
        maintenance = changes.get("retention", {})
        if "retention" in changes:
            keys(maintenance, "enabled")
        retention = replace(self.retention, **maintenance)
        updated = replace(self.review, **values)
        if updated == self.review and retention == self.retention:
            return self
        epoch = self.review_epoch
        if self.review.enabled != updated.enabled:
            epoch = uuid4().hex if updated.enabled else None
        return Options(self.session, integer(self.revision + 1), updated, epoch, retention)


def read_options(out, session):
    row = read_private_json(Path(out) / "settings.json")
    if row is None:
        return Options(session)
    keys(row, "session revision review review_epoch", "retention")
    if "retention" in row:
        keys(row["retention"], "enabled")
    retention = RetentionOptions(**row.get("retention", {}))
    check(row["session"] == session, "WRONG_SESSION")
    keys(row["review"], _REVIEW_FIELDS, "ask_ai")
    review = ReviewOptions(**row["review"])
    epoch = row["review_epoch"]
    if review.enabled:
        check(
            type(epoch) is str and len(epoch) == 32 and all(c in "0123456789abcdef" for c in epoch),
            "INVALID_REVIEW_EPOCH",
        )
    else:
        check(epoch is None, "INVALID_REVIEW_EPOCH")
    return Options(session, integer(row["revision"], minimum=1), review, epoch, retention)
