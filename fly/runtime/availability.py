"""Keep one deployed paper actor alive while its selected model is unavailable."""

import asyncio
from dataclasses import dataclass, field
import os

from fly import diagnostics, model_access as access
from fly.credentials import KEYS
from fly.models import catalog
from .worker import Worker


PROTECTION_ONLY = "仅风控 · AI 不可用"


@dataclass(frozen=True)
class _Ready:
    profile: object
    ref: str = field(repr=False)
    secret: str = field(repr=False)


class Availability:
    """Check local receipts only. Never probe a provider on the trading thread."""

    def __init__(self, root, mailbox, stack, *, ref, offline, rejected=None):
        self.root, self.mailbox, self.stack = root, mailbox, stack
        self.ref, self.offline = ref, offline
        self._recovering = None
        self.rejected = rejected
        self._managed_vars = set()

    def _inspect(self, failed_at):
        with access.locked(self.root, shared=not failed_at):
            config = access.runtime_config(self.root)
            provider = config.get("provider")
            if not provider:
                return None
            path = self.root.parent / config["config"] if "config" in config else catalog.DEFAULT
            profile = catalog.load(path)[1][provider]
            secret = access.provider_key(self.root, provider)
            ref = access.identity(profile, secret)
            record = access.verification(self.root, provider, ref)
            if failed_at and self.ref == ref and (not record or record["at"] <= failed_at):
                if not record or record["verified"]:
                    # Never invalidate a replacement key or a newer successful probe.
                    path = access.proof_path(self.root, provider)
                    path.parent.mkdir(mode=0o700, exist_ok=True)
                    access.write(path, [dict(ref=ref, verified=False, at=failed_at)])
                return None
            if record and record["verified"]:
                return _Ready(profile, ref, secret)
            return None

    def _selected(self, failed_at):
        try:
            return self._inspect(failed_at)
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError, RecursionError) as exc:
            diagnostics.failure("MODEL_SETTINGS_UNAVAILABLE", exc, throttle=True)
            return None

    def standby_ref(self):
        failed_at = self.rejected["at"] if self.rejected and self.rejected["ref"] == self.ref else None
        selected = self._selected(failed_at)
        return selected.ref if selected else None

    def _publish(self, model, ref):
        row = self.mailbox.read()
        if (row["model"], row["model_ref"]) == (model, ref):
            return True
        return self.mailbox.set_model(model, ref)

    async def poll(self, actor, clock):
        if actor.stopping or actor.failed or actor.switching:
            return
        if self._recovering and not actor.protection_only:
            model, ref = self._recovering
            if not self._publish(model, ref):
                return
            self._recovering = None
            self.offline = False
            diagnostics.emit("MODEL_RESTORED", model=actor.model, time_ms=clock())
        offline = actor.protection_only
        if offline:
            self.offline = True
            self._publish(PROTECTION_ONLY, None)
        result = await asyncio.to_thread(self._selected, actor.auth_failure_ms)
        if actor.stopping or actor.failed or actor.switching or actor.protection_only != offline:
            return
        if not result:
            if not offline:
                actor.suspend_model("MODEL_VERIFICATION_REQUIRED")
                self.offline = True
                self._publish(PROTECTION_ONLY, None)
            return
        if (
            (not offline and result.ref == self.ref) or actor.control_pending
            or (offline and (actor.worker.busy or actor.pending))
            or self.mailbox.read()["pending"] or actor.state.mode not in ("RUNNING", "PAUSED")
        ):
            return
        profile = result.profile
        var = KEYS[profile.provider]
        if var not in self._managed_vars:
            if var in os.environ:
                self.stack.callback(os.environ.__setitem__, var, os.environ[var])
            else:
                self.stack.callback(os.environ.pop, var, None)
            self._managed_vars.add(var)
        os.environ[var] = result.secret
        identity = actor.binding["budget_id"]
        worker = Worker(profile, actor.costs_path, expected_identity=identity)
        try:
            actor.handover(
                worker, model=profile.provider, timeout_ms=profile.timeout_ms,
                revision=actor.revision + 1, now=clock(),
                binding=dict(budget_id=identity, model_name=profile.model,
                             thinking=profile.thinking, currency=profile.currency),
            )
        except BaseException:
            worker.close()
            raise
        self._recovering = profile.model, result.ref
        self.ref = actor.credential_ref = result.ref

    async def run(self, actor, clock):
        while True:
            try:
                await self.poll(actor, clock)
            except Exception as exc:
                if actor.failed:
                    raise
                diagnostics.failure("MODEL_WATCH_FAILED", exc, throttle=True)
            await asyncio.sleep(0.1 if self._recovering else 2)
