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

    def __init__(self, root, mailbox, stack, *, provider, ref, offline):
        self.root, self.mailbox, self.stack = root, mailbox, stack
        self.provider, self.ref, self.offline = provider, ref, offline
        self.changed = False
        self._recovering = None

    def _inspect(self, offline, failed_at):
        with access.locked(self.root, shared=not failed_at):
            if not offline:
                # Replacing a healthy key is still staged until operator restart.
                # Only explicit revocation of the loaded key suspends it here.
                proof = access.verification(self.root, self.provider, self.ref)
                return bool(proof and not proof["verified"])
            config = access.runtime_config(self.root)
            provider = config.get("provider")
            if not provider or (self.provider and provider != self.provider):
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
            diagnostics.emit("MODEL_RESTORED", model=actor.model, time_ms=clock())
        offline = actor.protection_only
        if offline:
            self.offline = self.changed = True
            self._publish(PROTECTION_ONLY, None)
        try:
            result = await asyncio.to_thread(self._inspect, offline, actor.auth_failure_ms)
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError, RecursionError) as exc:
            diagnostics.failure("MODEL_SETTINGS_UNAVAILABLE", exc, throttle=True)
            return
        if actor.stopping or actor.failed or actor.switching or actor.protection_only != offline:
            return
        if not offline:
            if result:
                actor.suspend_model("MODEL_VERIFICATION_REQUIRED")
                self.offline = self.changed = True
                self._publish(PROTECTION_ONLY, None)
            return
        if (
            not result or actor.worker.busy or actor.pending or actor.control_pending
            or self.mailbox.read()["pending"] or actor.state.mode not in ("RUNNING", "PAUSED")
        ):
            return
        profile = result.profile
        var = KEYS[profile.provider]
        if var in os.environ:
            self.stack.callback(os.environ.__setitem__, var, os.environ[var])
        else:
            self.stack.callback(os.environ.pop, var, None)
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
        self.provider, self.ref = profile.provider, result.ref
        actor.credential_ref = result.ref
        self.changed = True

    async def run(self, actor, clock):
        while True:
            try:
                await self.poll(actor, clock)
            except Exception as exc:
                if actor.failed:
                    raise
                diagnostics.failure("MODEL_WATCH_FAILED", exc, throttle=True)
            await asyncio.sleep(2)
