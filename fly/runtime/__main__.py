"""Run or resume a BTC paper session with public market data. No exchange orders."""

import argparse
import asyncio
from contextlib import ExitStack, closing
from decimal import localcontext
import getpass
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
from threading import current_thread, main_thread
import time
import warnings

from fly import diagnostics
from fly.decision.context import ROOT, Texts
from fly.decision.protocol import DEFAULT_TIMEOUT_MS
from fly.decision.session import export
from fly.market.collector import collect, wall_ms
from fly.model import Event, check, integer, keys, same_initial
from fly.models.budget import Budget, warn_daily_limit
from fly.models.catalog import DEFAULT, KEYS, load
from fly.news.schedule import bootstrap_calendar, refresh_calendar
from fly.precision import CONTEXT, positive
from fly.replay import load_json
from fly.store import Store, _COMPACT_ID
from .accounting import verify_receipts
from .preferences import WAVE_MODES
from .session import LiveSession
from . import status
from .settings import SessionSettings
from .switch import SwitchFile
from .worker import IdleWorker, Worker

EXAMPLE = ROOT / "fly/runtime/default.json"


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # Unknown arguments can include a pasted credential.
        self.exit(2, "runtime: INVALID_ARGUMENTS (see --help)\n")


def _args(argv):
    cli = Parser(prog="python3.11 -m fly.runtime", description=__doc__, allow_abbrev=False)
    cli.add_argument(
        "--out",
        type=Path,
        required=True,
        help="session directory (new unless --resume)",
    )
    cli.add_argument("--resume", action="store_true", help="recover this live paper ledger in place")
    cli.add_argument("--plan-mode", action="store_true",
                     help="use proposal.1 for a new strategy ledger (use fly.runtime.mode to migrate)")
    cli.add_argument("--wave-mode", choices=WAVE_MODES,
                     help="optional BTC wave evidence in plan mode (default OFF or resume saved mode)")
    run = cli.add_mutually_exclusive_group(required=True)
    run.add_argument("--duration", type=int, help="collection time in whole seconds")
    run.add_argument("--follow", action="store_true", help="run until SIGINT or SIGTERM")
    cli.add_argument("--init", type=Path, help="v2 Init JSON (resume uses the original ledger Init)")
    cli.add_argument("--news-db", type=Path, help=argparse.SUPPRESS)
    cli.add_argument("--no-history", action="store_true", help="skip market history backfill")
    cli.add_argument(
        "--trader",
        choices=("proactive", "baseline"),
        help="default proactive or saved trader",
    )
    cli.add_argument("--style", type=Path, help="optional local root prompt file")
    paid = cli.add_argument_group(
        "Model API",
        "Use --send and --provider to enable billing. A fresh run needs --init. No daily spending limit.",
    )
    mode = paid.add_mutually_exclusive_group()
    mode.add_argument(
        "--send",
        action="store_true",
        help="allow billable requests (default local WAIT)",
    )
    mode.add_argument(
        "--mock",
        action="store_true",
        help="explicitly resume API history in local WAIT mode",
    )
    paid.add_argument(
        "--switch-file",
        type=Path,
        help="optional model selection file for --follow --send",
    )
    paid.add_argument("--provider", choices=tuple(KEYS), help="uses the provider's environment key")
    paid.add_argument(
        "--ask-key",
        action="store_true",
        help="read the selected API key once from a hidden terminal prompt",
    )
    paid.add_argument("--daily-limit", help="deprecated and ignored, no daily spending limit")
    paid.add_argument("--call-limit", help="optional positive maximum per reservation")
    paid.add_argument("--config", type=Path, help="optional model catalog TOML without keys")
    paid.add_argument("--db", type=Path, help="shared API ledger (default run/models/costs.sqlite)")
    return cli.parse_args(argv)


def _ask_key(args, stack):
    check(args.send and args.provider, "SEND_REQUIRES_INIT_AND_PROVIDER")
    check(sys.stdin.isatty(), "HIDDEN_TERMINAL_REQUIRED")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            key = getpass.getpass(f"{args.provider} API key (hidden): ")
        except (EOFError, OSError, getpass.GetPassWarning):
            raise ValueError("HIDDEN_TERMINAL_REQUIRED") from None
    name = KEYS[args.provider]
    if name in os.environ:
        stack.callback(os.environ.__setitem__, name, os.environ[name])
    else:
        stack.callback(os.environ.pop, name, None)
    os.environ[name] = key


def _profile(args):
    check(
        not args.switch_file or (args.follow and args.send),
        "SWITCH_REQUIRES_FOLLOW_API",
    )
    if not args.send:
        check(
            all(
                opt is None
                for opt in (
                    args.provider,
                    args.daily_limit,
                    args.call_limit,
                    args.config,
                )
            )
            and (args.db is None or args.resume),
            "API_OPTIONS_REQUIRE_SEND",
        )
        return None
    check((args.init or args.resume) and args.provider, "SEND_REQUIRES_INIT_AND_PROVIDER")
    if args.daily_limit is not None:
        positive(args.daily_limit, "INVALID_DAILY_LIMIT")
    if args.call_limit is not None:
        positive(args.call_limit, "INVALID_CALL_LIMIT")
    _, profiles = load(args.config or DEFAULT)
    profile = profiles[args.provider]
    key = os.environ.get(KEYS[profile.provider], "")
    check(
        key and key.isascii() and key.isprintable() and not any(c.isspace() for c in key),
        "MISSING_OR_INVALID_KEY",
    )
    return profile


def _payload(path):
    try:
        row = load_json(path.read_text(encoding="utf-8"))
        keys(row, "kind payload")
        check(row["kind"] == "Init", "INVALID_INIT")
        event = Event.parse(dict(row, event_id="paper-init", seq=1, recv_ms=0))
    except (ValueError, ArithmeticError, RecursionError):
        raise ValueError("INVALID_INIT") from None
    check(event.payload.get("execution_version") == 2, "PROTOCOL_VERSION")
    return event.payload


async def _pulse(session):
    while True:
        await asyncio.sleep(0.010)
        session.pulse(wall_ms())


def _task_failure(loop, context):
    # asyncio's fallback handler prints raw exceptions, including those from
    # cleanup after a child task interrupts the loop. This loop is CLI-owned.
    exc = context.get("exception")
    if isinstance(exc, BaseException):
        diagnostics.failure("ASYNC_TASK_FAILED", exc)
    else:
        diagnostics.emit("ASYNC_TASK_FAILED", "ERROR")


async def _calendar_updates(calendar):
    # Startup uses only local facts. Network failures never cancel the feed,
    # timer, risk checks or worker in the enclosing TaskGroup.
    await asyncio.sleep(1)
    while True:
        delay = 86400
        try:
            result = await refresh_calendar(calendar.path)
            now = wall_ms()
            calendar.updated(now)
            if result.get("next_due_ms"):
                delay = max(60, (result["next_due_ms"] - now) / 1000)
            for reason in result["errors"]:
                event = "CALENDAR_CACHED" if result.get("cached") and not result.get("coverage_missing") else "CALENDAR_INCOMPLETE"
                diagnostics.emit(event, "WARNING", reason=reason)
        except Exception as exc:
            diagnostics.failure("CALENDAR_UPDATE_FAILED", exc)
        await asyncio.sleep(delay)


async def _run(session, args, *, switch=None, monitor_fn=None, controller=None):
    # Signal callbacks run on the same event loop as the writer, never inside
    # a ledger transaction. Stop admission before collector cleanup can emit.
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(_task_failure)
    stopped = loop.create_future()

    def stop(sig):
        if stopped.done():
            return
        try:
            session.request_stop()
        except Exception as exc:
            stopped.set_exception(exc)
        else:
            diagnostics.emit("STOP_REQUESTED", reason=sig.name)
            stopped.set_result(sig.name)

    with ExitStack() as handlers:
        if current_thread() is main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous = signal.getsignal(sig)
                loop.add_signal_handler(sig, stop, sig)
                handlers.callback(signal.signal, sig, previous)
                handlers.callback(loop.remove_signal_handler, sig)

        if controller is not None and controller.shutdown.is_set():
            stop(signal.SIGTERM)
            session.close(wall_ms())
            return dict(session.report(), stopped=stopped.result())
        source = session if controller is None else controller.attach(session, stopped, wall_ms())
        async with asyncio.TaskGroup() as tasks:
            availability = getattr(controller, "availability", None)
            model_watch = (
                tasks.create_task(availability.run(session, wall_ms)) if availability else None
            )
            balance_watch = None
            if availability:
                from fly.models import balance
                balance_watch = tasks.create_task(balance.monitor(session, wall_ms))
            reviewer = tasks.create_task(session.settings.run(wall_ms))
            maintenance = tasks.create_task(session.settings.maintenance())
            preferences = (
                tasks.create_task(session.settings.watch_preferences()) if controller else None
            )
            calendar = tasks.create_task(_calendar_updates(session.calendar))
            timer = tasks.create_task(_pulse(source))
            monitor = (
                tasks.create_task((monitor_fn or status.monitor)(args.out, session, wall_ms))
                if args.follow
                else None
            )
            watcher = tasks.create_task(switch.run(session, wall_ms)) if switch else None
            feed = tasks.create_task(
                collect(source, duration=args.duration, with_history=not args.no_history)
            )
            await asyncio.wait((feed, stopped), return_when=asyncio.FIRST_COMPLETED)
            if stopped.done():
                stopped.result()  # propagate failures from the callback through the task group
                feed.cancel()
            else:
                stopped.cancel()
                session.request_stop()
            timer.cancel()
            reviewer.cancel()
            maintenance.cancel()
            if preferences:
                preferences.cancel()
            calendar.cancel()
            if watcher:
                watcher.cancel()
            if model_watch:
                model_watch.cancel()
            if balance_watch:
                balance_watch.cancel()
            if monitor:
                monitor.cancel()

        # A cancellation not requested by a signal must not look like success.
        if stopped.cancelled():
            report = feed.result()
        else:
            report = dict(session.report(), stopped=stopped.result())
        session.close(wall_ms())
        if review := session.settings.reviewer:
            try:
                await review.mirror(session)
            except OSError as exc:
                diagnostics.failure("REVIEW_MIRROR_FAILED", exc)
        return report


def _resume_path(path):
    # Store opens fresh empty files for writers, so reject them read-only first.
    check(
        path.is_file()
        and not path.is_symlink()
        and path.stat().st_size > 0
        and path.stat().st_nlink == 1,
        "NO_SESSION_TO_RESUME",
    )
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        check(
            db.execute("PRAGMA application_id").fetchone()[0] == _COMPACT_ID
            and db.execute("PRAGMA user_version").fetchone()[0] == 2,
            "NOT_LIVE_SESSION",
        )


def _restore_options(store, args, payload, *, protection_only=False):
    check(store.session_mode and store.state is not None, "NOT_LIVE_SESSION")
    cp = store.decision_checkpoint()
    runtime = cp.get("runtime")
    check(cp.get("sources") == "live" and isinstance(runtime, dict), "NOT_LIVE_SESSION")
    initial = next(store.history())[0]
    check(initial.kind == "Init", "NOT_LIVE_SESSION")
    check(payload is None or same_initial(payload, initial.payload), "INIT_MISMATCH")
    budget_id = runtime.get("binding", {}).get("budget_id")
    if cp["model"] != "mock":
        check(budget_id, "MISSING_BUDGET_IDENTITY")
        check(args.send or args.mock or protection_only, "EXPLICIT_MODE_REQUIRED")
    check(args.send or budget_id or args.db is None, "API_OPTIONS_REQUIRE_SEND")
    trader = args.trader or runtime.get("trader", "proactive")
    if initial.payload.get("strategy"):
        check(
            trader == store.state.config.strategy and args.style is None,
            "STRATEGY_MISMATCH",
        )
    texts = Texts.read(args.style, trader=trader, saved_style=cp["style"])
    return initial.payload, budget_id, trader, texts


def _start_ms(store, resume):
    now = wall_ms()
    if resume:
        last = store.state.now
        check(now >= last, "LIVE_CLOCK_REVERSED")
        if now <= last + 1:
            # Leave one distinct millisecond for invalidating pre-stop quotes.
            time.sleep(0.002)
            now = wall_ms()
            check(now > last + 1, "LIVE_CLOCK_REVERSED")
    return now


def execute(args, *, controller=None):
    with localcontext(CONTEXT), ExitStack() as stack:
        if args.duration is not None:
            integer(args.duration, minimum=1)
        if args.ask_key:
            _ask_key(args, stack)
        profile = _profile(args) if controller is None else controller.profile
        availability = getattr(controller, "availability", None)
        protection_only = bool(getattr(controller, "protection_only", False))
        if controller is not None:
            check(args.resume and bool(profile) == args.send, "INVALID_CONTROL_STATE")
        payload = _payload(args.init) if args.init else None
        path = args.out / "paper.sqlite"
        if args.switch_file:
            check(
                not args.switch_file.resolve().is_relative_to(args.out.resolve()),
                "SWITCH_PATH_CONFLICT",
            )
        if args.resume:
            _resume_path(path)
        else:
            payload = payload or _payload(EXAMPLE)
            check(not getattr(args, "plan_mode", False) or payload.get("strategy"), "PLAN_MODE_UNAVAILABLE")
            check(getattr(args, "plan_mode", False) or getattr(args, "wave_mode", None) in (None, "OFF"),
                  "WAVE_REQUIRES_PLAN_MODE")
            trader = args.trader or payload.get("strategy", "proactive")
            if payload.get("strategy"):
                check(
                    trader == payload["strategy"] and args.style is None,
                    "STRATEGY_MISMATCH",
                )
            texts = Texts.read(args.style, trader=trader)
            args.out.mkdir(mode=0o700, parents=True, exist_ok=False)
            path.touch(mode=0o600, exist_ok=False)
        stack.enter_context(diagnostics.trace(path, "runtime", "resume" if args.resume else "collect"))
        store = stack.enter_context(Store(path, compact=True))
        budget_id = None
        if args.resume:
            payload, budget_id, trader, texts = _restore_options(
                store, args, payload, protection_only=protection_only,
            )
        costs = None
        if args.news_db:
            diagnostics.emit("NEWS_DB_IGNORED", "WARNING")
        if profile or budget_id or availability:
            if availability and args.db is None:
                args.db = args.out / "costs.sqlite"
            db = (args.db or Path("run/models/costs.sqlite")).resolve()
            check(
                not db.is_relative_to((args.out / "review").resolve()),
                "BUDGET_PATH_CONFLICT",
            )
            # Export must never replace a billing database, even on a misconfigured path.
            if db.parent.exists() and db.parent.samefile(args.out):
                check(
                    not db.name.lower().startswith("paper.sqlite") and db.suffix.lower() != ".json",
                    "BUDGET_PATH_CONFLICT",
                )
            costs = stack.enter_context(Budget(db, expected_identity=budget_id))
        if args.resume:
            verify_receipts(store, costs)
        binding = dict(
            budget_id=costs.identity if costs else None,
            model_name=profile.model if profile else None,
            thinking=profile.thinking if profile else None,
            currency=profile.currency if profile else None,
        )
        switch = None
        if args.switch_file:
            switch = SwitchFile(args.switch_file, config=args.config, db=db, budget_id=costs.identity)
        if profile:
            if args.daily_limit is not None:
                warn_daily_limit("--daily-limit", profile.currency)
            worker = Worker(
                profile,
                db,
                call_limit=args.call_limit,
                expected_identity=costs.identity,
            )
        else:
            worker = IdleWorker()
        session = None
        try:
            start_ms = _start_ms(store, args.resume)
            calendar_path = args.out / "calendar.json"
            try:
                bootstrap_calendar(calendar_path, as_of_ms=start_ms)
            except Exception as exc:
                diagnostics.failure("CALENDAR_SEED_FAILED", exc)
            session = LiveSession(
                store,
                worker,
                start_ms=start_ms,
                payload=payload,
                calendar_path=calendar_path,
                texts=texts,
                model=profile.provider if profile else "mock",
                timeout_ms=profile.timeout_ms if profile else DEFAULT_TIMEOUT_MS,
                clock=wall_ms,
                resume=args.resume,
                binding=binding,
                trader=trader,
                allow_mock=args.mock or protection_only,
                recovery_close=controller.recovery_close() if controller else None,
                plan_mode=getattr(args, "plan_mode", False),
                wave_mode=getattr(args, "wave_mode", None),
            )
            session.costs_path = db if costs is not None else None
            session.protection_only = protection_only
            if availability:
                session.supervised_model = True
                session.protection_only = availability.offline
                session.credential_ref = availability.ref
                if not availability.offline:
                    session.rejected_credential = None
                elif session.rejected_credential:
                    session.auth_failure_ms = session.rejected_credential["at"]
                if not args.no_history:
                    session.wait_for_history(start_ms)
            session.settings = SessionSettings(session, args.out, controlled=controller is not None)
            if controller is None:
                market = asyncio.run(_run(session, args, switch=switch))
            else:
                market = asyncio.run(_run(session, args, controller=controller))
        except BaseException:
            if session is None:
                worker.close()
            else:
                session.abort()
            raise
        # asyncio.run drains outstanding executor writes before this final status.
        status.publish(
            args.out,
            status.snapshot(session, wall_ms(), stopped=market.get("stopped", "duration")),
            **status.storage_sources(session),
        )
        index = export(store, args.out, trader=trader, costs=costs, bounded=True)
        return dict(
            mode="mock" if session.model == "mock" else "api",
            trader=trader,
            model=session.model,
            market=market,
            frames=len(index["frames"]),
            decisions=index["decisions"],
        )


def _error(exc):
    # Do not interpolate paths, exception messages, provider data or group labels.
    if isinstance(exc, BaseExceptionGroup):
        return _error(exc.exceptions[0])
    if isinstance(exc, FileExistsError):
        return "OUTPUT_EXISTS"
    if isinstance(exc, sqlite3.Error):
        return "DATABASE_ERROR"
    if isinstance(exc, OSError):
        return "IO_ERROR"
    code = exc.args[0] if type(exc) in (ValueError, RuntimeError) and exc.args else None
    if type(code) is str and code in {
        "API_OPTIONS_REQUIRE_SEND",
        "NO_SESSION_TO_RESUME",
        "NOT_LIVE_SESSION",
        "NO_LIVE_SESSION",
        "NEWS_REQUIRED_ON_RESUME",
        "NEWS_CURSOR_LOST",
        "NEWS_HISTORY_CHANGED",
        "INVALID_RECORDER_CURSOR",
        "UNSAFE_RECOVERY_GAP",
        "OVERDUE_CHECKPOINT_TIMER",
        "INIT_MISMATCH",
        "EXPLICIT_MODE_REQUIRED",
        "WRITER_ALREADY_ACTIVE",
        "SWITCH_PATH_CONFLICT",
        "SWITCH_REQUIRES_FOLLOW_API",
        "MISSING_BUDGET_IDENTITY",
        "BUDGET_IDENTITY_MISMATCH",
        "BUDGET_RECEIPT_MISMATCH",
        "SEND_REQUIRES_INIT_AND_PROVIDER",
        "INVALID_DAILY_LIMIT",
        "INVALID_CALL_LIMIT",
        "INVALID_INTEGER",
        "BUDGET_PATH_CONFLICT",
        "UNKNOWN_BUDGET_SCHEMA",
        "MISSING_OR_INVALID_KEY",
        "HIDDEN_TERMINAL_REQUIRED",
        "INVALID_CATALOG",
        "INVALID_PROFILE",
        "INVALID_MODEL",
        "INVALID_INIT",
        "PROTOCOL_VERSION",
        "PLAN_MODE_UNAVAILABLE",
        "WAVE_REQUIRES_PLAN_MODE",
        "INVALID_WAVE_MODE",
        "OFFLINE_PLAN_SWITCH_REQUIRED",
        "MODE_REQUIRES_STOPPED",
        "MODE_REQUIRES_SETTLED",
        "MODE_CONTROL_PENDING",
        "MODE_REQUEST_IN_FLIGHT",
        "MODE_RECOVERY_FAILED",
        "BASELINE_LOCKED",
        "OFFLINE_BASELINE_ONLY",
        "SCRIPT_STALENESS_EXCEEDS_MARKET_POLICY",
        "INVALID_STYLE",
        "UNSAFE_STYLE",
        "LIVE_CLOCK_REVERSED",
    }:
        return code
    return "RUNTIME_ERROR"


def main(argv=None):
    args = _args(argv)
    try:
        print(json.dumps(execute(args), ensure_ascii=False, allow_nan=False, indent=2))
        return 0
    except KeyboardInterrupt:
        print("runtime: INTERRUPTED", file=sys.stderr)
        return 130
    except (Exception, asyncio.CancelledError, BaseExceptionGroup, SystemExit) as exc:
        print("runtime: " + _error(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
