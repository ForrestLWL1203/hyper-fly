"""Inspect a strategy ledger or switch its scheduler offline, without a model call."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from fly import control, diagnostics
from fly.decision.context import Cut, Texts
from fly.decision.proposal import SCHEMA
from fly.decision.recorder import Recorder
from fly.market.model import digest
from fly.market.reviews import Watch
from fly.model import Event, LEDGER_REVISION, check
from fly.store import Store
from fly.strategies import STRATEGIES
from fly.wake import WakePolicy, WakeScheduler
from . import __main__ as cli
from .session import LiveSession
from .worker import IdleWorker


def _describe(store):
    cp = store.decision_checkpoint()
    state = store.state
    rt = cp.get("runtime", {})
    check(cp.get("sources") == "live" and state and cp["now"] == state.now, "NOT_LIVE_SESSION")
    strategy = state.config.strategy
    check(strategy in STRATEGIES and strategy == rt.get("trader"), "PLAN_MODE_UNAVAILABLE")
    plan = "plan_clock" in rt or bool(state.plan and state.plan.mandate)
    memory = {}
    inactive = rt.get("strategy_state", {}).get("inactive", {})
    for name in STRATEGIES:
        seed = Texts.read(trader=name)
        style = cp["style"] if name == strategy else inactive.get(name, {}).get("style")
        memory[name] = dict(
            active=name == strategy, seed=digest(seed.style), saved=digest(style) if style else None,
            # Report known old grammar for inspection. Never edit prose by regex.
            legacy_fields=[key for key in ("WAIT.watch", "next_min", "restore_qty", "risk_usd",
                                           "allow_adverse_add", "max_added_qty")
                           if key in (style or "")],
        )
    return dict(mode="plan" if plan else "legacy", strategy=strategy, state=state.mode,
                ledger_revision=LEDGER_REVISION, protocol=SCHEMA if plan else "legacy",
                baseline=rt.get("plan_clock", {}).get("baseline"), memory=memory, batch=store.last_batch)


def _settled(state, cp):
    check(not cp["runtime"].get("plan_clock", {}).get("baseline"), "BASELINE_LOCKED")
    check(not cp["in_flight"], "MODE_REQUEST_IN_FLIGHT")
    check(not (state.account.qty or state.plan or state.live() or state.receipts
               or state.next_config or state.frozen), "MODE_REQUIRES_SETTLED")
    check(state.mode == "STOPPED", "MODE_REQUIRES_STOPPED")
    check(cp["runtime"].get("manual", {}).get("status") != "PENDING", "MODE_CONTROL_PENDING")


def _apply(store, target, before):
    cp = store.decision_checkpoint()
    _settled(store.state, cp)
    seq = store.state.seq + 1
    # The migration is a local sequencing boundary, not a market observation.
    event = Event(f"scheduler:{seq}", seq, store.state.now + 1, "Clock", {})

    def stage(state, records):
        _settled(state, cp)
        check(not records, "MODE_RECOVERY_FAILED")
        rt = cp["runtime"]
        if target == "plan":
            rt["plan_clock"] = {}
        else:
            rt.pop("plan_clock", None)
        # Retain the applied review, both styles, safety locks, identity and
        # accounting. Retire any uncommitted review, prompt cursor and watches.
        rt["control_epoch"] = rt.get("control_epoch", 0) + 1
        recorder = Recorder(None, texts=Texts.read(trader=rt["trader"], saved_style=cp["style"]),
                            session=cp["recorder"]["session"])
        recorder.previous = Cut(batch=store.last_batch, market=cp["cursor"])
        watch = Watch()
        watch.replace({"conditions": []}, cp["cursor"])
        scheduler = WakeScheduler(WakePolicy.parse(cp["scheduler"]["policy"]))
        for key in ("entry_reference", "idle_extended", "idle_pending"):
            cp.pop(key, None)
        cp.update(now=state.now, alarm=None, attempt=0, recorder=recorder.to_dict(),
                  scheduler=scheduler.to_dict(), watch=watch.to_dict())
        return cp, dict(scheduler_changed=dict(before, target=target, at_ms=state.now))

    store.apply_group([event], stage=stage)


def _probe(store, target, before):
    """Run the actual restore on a consistent, private SQLite backup before writing."""
    with TemporaryDirectory(prefix="fly-mode-") as tmp, diagnostics.quiet():
        path = Path(tmp) / "paper.sqlite"
        with closing(sqlite3.connect(path)) as copy:
            store.db.backup(copy)
        with Store(path, compact=True) as trial:
            _apply(trial, target, before)
        with Store(path, compact=True) as trial:
            cp = trial.decision_checkpoint()
            at = max(cp["now"] + 2, cp["runtime"].get("resumed_ms", 0) + 1)
            actor = LiveSession(trial, IdleWorker(), start_ms=at, resume=True,
                                payload=next(trial.history())[0].payload, model=cp["model"],
                                binding=cp["runtime"]["binding"])
            actor.close(at)
            check(_describe(trial)["mode"] == target and trial.state.mode == "STOPPED"
                  and not actor.pending and trial.verify(), "MODE_RECOVERY_FAILED")


def _migrate(path, target):
    with Store(path, compact=True) as store:
        before = _describe(store)
        _settled(store.state, store.decision_checkpoint())
        if before["mode"] != target:
            _probe(store, target, before)
            _apply(store, target, before)
        return _describe(store)


def scheduler(root, target=None, *, create=False):
    root = Path(root).absolute()
    path = root / "paper.sqlite"
    check(not root.is_symlink() and not root.parent.is_symlink(), "NO_SESSION_TO_RESUME")
    if create:
        # The resident owner normally creates its ledger only on first START.
        # Use the very same stopped initialization, without starting a session
        # against public data or loading any provider credential.
        from fly import deployed, model_access

        check(target == "plan" and root.parent.is_dir(), "PLAN_MODE_UNAVAILABLE")
        with control.lease(root), model_access.locked(root, shared=True):
            control.require_stopped(root)
            if root.exists() or root.is_symlink():
                raise FileExistsError
            strategy, _, _ = deployed._settings(root, None)
            with TemporaryDirectory(dir=root.parent, prefix=".plan-init-") as tmp:
                staged = Path(tmp) / "account"
                deployed._initialize(staged, strategy)
                result = _migrate(staged / "paper.sqlite", target)
                staged.rename(root)
                return result
    cli._resume_path(path)
    if target is None:
        with Store(path, readonly=True) as store:
            return _describe(store)
    check(target in ("plan", "legacy"), "PLAN_MODE_UNAVAILABLE")
    with control.lease(root):
        control.require_stopped(root)
        return _migrate(path, target)


def main(argv=None):
    parser = cli.Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--set", choices=("plan", "legacy"), help="omit to inspect only")
    parser.add_argument("--create", action="store_true", help="with --set plan, initialize an absent account stopped")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(scheduler(args.out, args.set, create=args.create), sort_keys=True))
        return 0
    except Exception as exc:
        print("scheduler: " + cli._error(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
