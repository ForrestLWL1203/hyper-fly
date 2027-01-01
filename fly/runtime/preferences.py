"""Atomic settings shared by the Dashboard and one paper service.

Like the control mailbox, the file lives beside the ledger. It can exist before
first start without creating an account or preventing its atomic installation.
"""

from dataclasses import asdict, dataclass, field, replace
import fcntl
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile
from uuid import NAMESPACE_URL, uuid4, uuid5

from fly.model import check, integer, keys
from fly.strategies import STRATEGIES
from .options import RetentionOptions, ReviewOptions, read_private_json
from .risk_settings import risk_preset


WAVE_MODES = ("OFF", "RECORD", "ASSIST")


@dataclass(frozen=True)
class Preferences:
    revision: int = 0
    profiles: dict = field(default_factory=dict)
    review: ReviewOptions | None = None
    epoch: str | None = None
    # Unspecified keeps a ledger's explicit mode, including after an upgrade.
    wave_mode: str | None = None

    def __post_init__(self):
        check(self.wave_mode is None or self.wave_mode in WAVE_MODES, "INVALID_WAVE_MODE")

    def effective(self, legacy):
        # Existing explicit review preferences take precedence over the default.
        review = self.review or (legacy.review if legacy.revision else ReviewOptions(enabled=True))
        epoch = self.epoch or legacy.review_epoch
        if review.enabled and not epoch:
            epoch = uuid5(NAMESPACE_URL, "hyperfly-review/" + legacy.session).hex
        return replace(
            legacy,
            revision=self.revision,
            review=review,
            review_epoch=epoch if review.enabled else None,
            retention=RetentionOptions(enabled=True),
        )


def preference_path(root):
    out = Path(root)
    check(not out.is_symlink() and not out.parent.is_symlink(), "INVALID_SESSION_DIRECTORY")
    return out.with_name(out.name + ".preferences.json")


def read_preferences(root):
    row = read_private_json(preference_path(root))
    if row is None:
        return Preferences()
    keys(row, "revision profiles review epoch", "wave_mode")
    keys(row["profiles"], "", " ".join(STRATEGIES))
    for style, values in row["profiles"].items():
        risk_preset(style, values)
    review = None
    if row["review"] is not None:
        keys(row["review"], "enabled mode hours rounds min_hours ask_ai")
        review = ReviewOptions(**row["review"])
    epoch = row["epoch"]
    if review and review.enabled:
        check(
            isinstance(epoch, str) and len(epoch) == 32 and all(c in "0123456789abcdef" for c in epoch),
            "INVALID_REVIEW_EPOCH",
        )
    else:
        check(epoch is None, "INVALID_REVIEW_EPOCH")
    return Preferences(integer(row["revision"], minimum=1), row["profiles"], review, epoch, row.get("wave_mode"))


def _write(path, data):
    row = asdict(data)
    if data.wave_mode is None:
        del row["wave_mode"]
    raw = json.dumps(row, separators=(",", ":"), allow_nan=False).encode()
    check(len(raw) <= 2048, "INVALID_SETTINGS")
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        try:
            temp.write(raw)
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)


def save_preferences(root, revision, *, profiles, review, wave_mode=None):
    """Compare and swap across Dashboard restarts, independent of trading control revisions."""
    path = preference_path(root)
    lock = path.with_suffix(".lock")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+b") as handle:
        info = os.fstat(fd)
        check(
            stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
            and not info.st_mode & 0o022,
            "INVALID_SETTINGS_LOCK",
        )
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = read_preferences(root)
        check(integer(revision) == current.revision, "STALE_SETTINGS")
        keys(profiles, "", " ".join(STRATEGIES))
        for style, values in profiles.items():
            risk_preset(style, values)
        updated = current.profiles | profiles
        review = review or current.review
        check(review is None or isinstance(review, ReviewOptions), "INVALID_REVIEW")
        if wave_mode is None:
            wave_mode = current.wave_mode
        if updated == current.profiles and review == current.review and wave_mode == current.wave_mode:
            return current
        epoch = (current.epoch or uuid4().hex) if review and review.enabled else None
        new = Preferences(integer(revision + 1), updated, review, epoch, wave_mode)
        _write(path, new)
        return new
