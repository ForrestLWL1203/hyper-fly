"""Resident single-account service. Starts market and model tasks only on trading intent."""

from contextlib import ExitStack
import os
from pathlib import Path
import signal
import sys
import time
from tempfile import TemporaryDirectory
from threading import Event, current_thread, main_thread

from fly import control, diagnostics
from fly.credentials import KEYS
from fly.model import check
from fly import model_access as access
from fly.runtime import __main__ as cli
from fly.runtime.availability import Availability, PROTECTION_ONLY
from fly.runtime.control import TradingRun
from fly.runtime.session import LiveSession
from fly.runtime.worker import IdleWorker
from fly.store import Store
from fly.strategies import STRATEGIES, payload


def _settings(root, saved):
    settings = access.runtime_config(root)
    strategy = saved or settings.get("strategy", "conservative")
    provider = settings.get("provider")
    if not provider:
        return strategy, [], None
    args = ["--send", "--provider", provider]
    if "config" in settings:
        args.extend(["--config", str(root.parent / settings["config"])])
    return strategy, args, provider


def _committed(root):
    strategy, mode, _ = _ledger(root)
    return strategy, mode


def _ledger(root):
    if root.is_symlink() or root.parent.is_symlink():
        raise ValueError("INVALID_SESSION_DIRECTORY")
    path = root / "paper.sqlite"
    if not path.exists():
        if path.is_symlink() or (root.exists() and any(root.iterdir())):
            raise ValueError("INVALID_SESSION_DIRECTORY")
        return None, "STOPPED", None
    cli._resume_path(path)
    with Store(path, readonly=True) as store:
        state = store.state
        check(state is not None and state.config.strategy in STRATEGIES, "INVALID_ACCOUNT")
        if state.mode == "STOPPED":
            check(
                not state.account.qty and not state.plan and not state.live() and not state.receipts,
                "INCOMPLETE_FLATTEN",
            )
        runtime = store.decision_checkpoint()["runtime"]
        check(not runtime.get("plan_clock", {}).get("baseline"), "OFFLINE_BASELINE_ONLY")
        return state.config.strategy, state.mode, runtime.get("rejected_credential")


def _credentials(stack, root, provider):
    key = access.provider_key(root, provider)
    var = KEYS[provider]
    if var in os.environ:
        stack.callback(os.environ.__setitem__, var, os.environ[var])
    else:
        stack.callback(os.environ.pop, var, None)
    os.environ[var] = key
    return key


def _initialize(root, strategy):
    """Publish a complete stopped ledger, never a partially created database."""
    with TemporaryDirectory(dir=root.parent, prefix=".account-init-") as tmp:
        staged = Path(tmp) / "account"
        staged.mkdir(mode=0o700)
        path = staged / "paper.sqlite"
        path.touch(mode=0o600)
        with Store(path, compact=True) as store:
            now = cli.wall_ms()
            actor = LiveSession(store, IdleWorker(), start_ms=now, payload=payload(strategy))
            actor.control("stop", now)
            actor.close(now)
            check(store.state.mode == "STOPPED", "INVALID_INITIAL_STATE")
        # A crash before this rename cannot create an unrecoverable empty ledger.
        staged.rename(root)


def _args(root, options):
    args = cli._args(["--out", str(root), "--follow", "--resume", *options])
    if args.send or (root / "costs.sqlite").exists():
        args.db = root / "costs.sqlite"
    return args


def _finish_switch(root, mailbox, row):
    """Recoverable even if interrupted between the journal and mailbox commits."""
    target = row["target"]
    paused = row["origin"] == "PAUSED"
    check(target in STRATEGIES and row["pending"] == "switch", "INVALID_SWITCH")
    saved, mode = _committed(root)
    if saved is None:
        check(row["origin"] == "STOPPED", "MISSING_ACCOUNT")
        saved = row["strategy"]
        _initialize(root, saved)
    if saved != target:
        from fly.runtime.strategy import switch_strategy

        check(saved == row["strategy"] and mode == "STOPPED", "INCOMPLETE_FLATTEN")
        stamp = switch_strategy(root, target, now=cli.wall_ms(), paused=paused)
        # Start the next live receive boundary after the strategy event and
        # the mandatory recovery gap. Never reuse quotes from before the switch.
        lag = stamp + 2 - cli.wall_ms()
        if lag > 0:
            check(lag <= 4, "LIVE_CLOCK_REVERSED")
            time.sleep(lag / 1000)
    saved, mode = _committed(root)
    check((saved, mode) == (target, "PAUSED" if paused else "STOPPED"), "INVALID_SWITCH")
    mailbox.switched(row["revision"], saved, mode)


def _serve(root, mailbox, strategy, options, shutdown, *, profile=None, exit_only=False):
    fresh = not (root / "paper.sqlite").exists()
    watch = getattr(mailbox, "availability", None)
    next_check = 0
    while not shutdown.is_set():
        row = mailbox.read()
        if row["pending"] == "switch" and (row["mode"] == "STOPPED" or row["strategy"] == row["target"]):
            _finish_switch(root, mailbox, row)
            fresh = False
            if exit_only:
                return True
            continue
        if row["mode"] == "STOPPED":
            starting = row["pending"] == "start"
            if watch and (starting or time.monotonic() >= next_check):
                # Only the resident owner can acknowledge a new selection.
                # Recheck even between two background checks on every start.
                current = watch.standby_ref()
                if current != row["model_ref"]:
                    if starting:
                        mailbox.publish(row["revision"], "STOPPED", "模型配置已变化，请重新确认启动")
                    return True
                next_check = time.monotonic() + 0.5
            if not starting:
                shutdown.wait(0.1)
                continue
            if not profile and not options:
                mailbox.publish(row["revision"], "STOPPED", control.MODEL_REQUIRED)
                continue
        if fresh:
            check(
                row["mode"] == "STOPPED" and row["pending"] == "start",
                "MISSING_ACCOUNT",
            )
            _initialize(root, strategy)
            fresh = False
        if shutdown.is_set():
            return
        args = _args(root, options)
        run = TradingRun(mailbox, profile, shutdown)
        run.availability = watch
        run.protection_only = exit_only or bool(watch and watch.offline)
        result = cli.execute(args, controller=run)
        if result["market"]["stopped"] != "CONTROL":
            # OS stop/restart never creates a flatten instruction.
            return
        row = mailbox.read()
        if row["pending"] == "switch":
            _finish_switch(root, mailbox, row)
        elif row["mode"] == "STOPPING":
            mailbox.publish(row["revision"], "STOPPED")
        if exit_only or watch:
            return True


def serve(root, shutdown=None):
    with ExitStack() as stack, control.lease(root) as held:
        shutdown = shutdown or Event()
        if current_thread() is main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous = signal.signal(sig, lambda *_: shutdown.set())
                stack.callback(signal.signal, sig, previous)
        while not shutdown.is_set():
            with ExitStack() as connection:
                if not _resident(root, held, shutdown, connection):
                    return


def _resident(root, held, shutdown, connection):
    saved, mode, rejected = _ledger(root)
    last = control.view(root)
    pending = last["pending"]
    exiting = (
        mode == "STOPPING" or (mode == "PAUSED" and pending == "stop") or pending == "switch"
    )
    offline = False
    if exiting:
        # Neither a missing key nor a broken profile can block an accepted exit.
        strategy, options, provider = saved or last["strategy"], [], None
        profile = model_ref = None
    else:
        provider = None
        try:
            with access.locked(root, shared=True):
                strategy, options, provider = _settings(root, saved)
                secret = _credentials(connection, root, provider) if provider else None
                profile = cli._profile(_args(root, options))
                model_ref = access.loaded_ref(root, profile, secret) if profile else None
                if model_ref and rejected and rejected["ref"] == model_ref:
                    proof = access.verification(root, provider, model_ref)
                    check(
                        proof and proof["verified"] and proof["at"] > rejected["at"],
                        "MODEL_VERIFICATION_REQUIRED",
                    )
        except (ValueError, OSError, TypeError, KeyError, RecursionError, ArithmeticError) as exc:
            if not saved and not provider:
                raise
            # A missing or invalid key cannot strand existing positions,
            # nor prevent a new operator from fixing the account settings.
            connection.close()
            strategy, options, profile, model_ref = saved or strategy, [], None, None
            offline = True
            diagnostics.failure("MODEL_PROTECTION_ONLY", exc)
    if mode != "STOPPED" and not profile:
        offline = True
    with control.owner(
        root,
        mode=mode,
        strategy=strategy,
        model=PROTECTION_ONLY if offline else profile.model if profile else "未启用模型",
        held=held,
        model_ref=model_ref,
    ) as mailbox:
        if not exiting:
            mailbox.availability = Availability(
                root, mailbox, connection,
                ref=model_ref or (rejected and rejected["ref"]), offline=offline, rejected=rejected,
            )
        return _serve(
            root,
            mailbox,
            strategy,
            options,
            shutdown,
            profile=profile,
            exit_only=exiting,
        )


def main(argv=None):
    parser = cli.Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path, required=True)
    root = parser.parse_args(argv).root.absolute()
    try:
        serve(root)
        return 0
    except (Exception, BaseExceptionGroup) as exc:
        print("deployed: " + cli._error(exc), file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
