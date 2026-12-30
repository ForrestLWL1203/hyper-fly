"""Optional operator-selected provider changes. Selection contains no keys or endpoints."""

import asyncio
from dataclasses import dataclass
import os
import sqlite3

from fly import diagnostics
from fly.model import check, integer, keys
from fly.models.budget import Budget, warn_daily_limit
from fly.models.catalog import DEFAULT, KEYS, load
from fly.precision import positive
from .options import read_private_json
from .worker import Worker


@dataclass(frozen=True)
class Selection:
    revision: int
    profile: object
    call_limit: str | None
    legacy_limit: bool


class SwitchFile:
    """A missing, stale or invalid selection does not interrupt the current model."""

    def __init__(self, path, *, config, db, budget_id):
        self.path, self.config, self.db = path, config or DEFAULT, db
        self.budget_id = budget_id

    def _selection(self, session_id, revision, now):
        row = read_private_json(self.path)
        if row is None:
            return None
        keys(row, "session revision provider call_limit", "daily_limit thinking review_thinking")
        check(row["session"] == session_id, "WRONG_SESSION")
        if integer(row["revision"], minimum=1) <= revision:
            return None
        provider = row["provider"]
        check(provider in KEYS, "INVALID_PROVIDER")
        _, catalog = load(self.config)
        modes = {k: row[k] for k in ("thinking", "review_thinking") if k in row}
        check(all(type(v) is str for v in modes.values()), "INVALID_THINKING")
        profile = catalog[provider].with_modes(**modes)
        key = os.environ.get(KEYS[provider], "")
        check(
            key and key.isascii() and key.isprintable() and not any(c.isspace() for c in key),
            "MISSING_OR_INVALID_KEY",
        )
        if "daily_limit" in row:
            positive(row["daily_limit"], "INVALID_DAILY_LIMIT")
        single = row["call_limit"]
        if single is not None:
            positive(single, "INVALID_CALL_LIMIT")
        # Check the ledger identity before retiring the previous worker.
        # No previous provider's daily cap constrains a handover.
        with Budget(self.db, expected_identity=self.budget_id):
            return Selection(row["revision"], profile, single, "daily_limit" in row)

    async def poll(self, session, clock):
        if session.stopping or session.switching:
            return
        try:
            selection = await asyncio.to_thread(
                self._selection, session.recorder.session, session.revision, clock()
            )
        except (OSError, ValueError, TypeError, ArithmeticError, RecursionError, sqlite3.Error) as exc:
            # Do not interpolate any file content or arbitrary exception message.
            reason = exc.args[0] if type(exc) is ValueError and exc.args else None
            if reason not in (
                "WRONG_SESSION",
                "INVALID_PROVIDER",
                "INVALID_THINKING",
                "MISSING_OR_INVALID_KEY",
                "INVALID_DAILY_LIMIT",
                "INVALID_CALL_LIMIT",
                "BUDGET_IDENTITY_MISMATCH",
                "UNSAFE_SWITCH_FILE",
            ):
                reason = "INVALID_SWITCH_FILE"
            diagnostics.emit("HANDOVER_REJECTED", "WARNING", reason=reason, throttle=True)
            return
        if selection is None or session.stopping or session.switching:
            return
        profile = selection.profile
        if selection.legacy_limit:
            warn_daily_limit("switch-file daily_limit", profile.currency)
        worker = Worker(
            profile,
            self.db,
            call_limit=selection.call_limit,
            expected_identity=self.budget_id,
        )
        try:
            session.handover(
                worker,
                model=profile.provider,
                timeout_ms=profile.timeout_ms,
                revision=selection.revision,
                now=clock(),
                binding=dict(
                    budget_id=self.budget_id,
                    model_name=profile.model,
                    thinking=profile.thinking,
                    currency=profile.currency,
                ),
            )
        except BaseException:
            worker.close()
            raise

    async def run(self, session, clock):
        while True:
            await self.poll(session, clock)
            await asyncio.sleep(1)
