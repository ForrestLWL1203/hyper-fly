"""Two independent BTC paper ledgers driven by one public market collector."""

import asyncio
from contextlib import ExitStack, contextmanager
from contextvars import copy_context
from decimal import localcontext
import fcntl
import json
import os
from pathlib import Path
import stat
import sys
import time

from fly import diagnostics
from fly.decision.context import Texts
from fly.decision.protocol import DEFAULT_TIMEOUT_MS
from fly.decision.session import _write, export
from fly.model import check, integer
from fly.models.budget import Budget
from fly.models.catalog import KEYS
from fly.news.schedule import bootstrap_calendar
from fly.precision import CONTEXT, decimal
from fly.store import Store
from fly.strategies import STRATEGIES, payload
from . import __main__ as cli, status
from .accounting import verify_receipts
from .session import LiveSession
from .settings import SessionSettings
from .worker import IdleWorker, Worker


class _Services:
    """Adapter for the standard runner. Scheduling and options belong to each actor."""

    reviewer = None  # Child reviewers mirror only their own committed text.

    def __init__(self, pair):
        self.pair = pair
        self.path = pair.root / "calendar.json"

    def updated(self, now):
        for name, session in self.pair.sessions.items():
            try:
                session.calendar.updated(now)
            except Exception as exc:
                diagnostics.failure("CALENDAR_UPDATE_FAILED", exc, source=name)

    async def _each(self, operation):
        async def isolated(name, session):
            try:
                await operation(name, session)
            except Exception as exc:
                # Optional maintenance or a failed mirror cannot stop either risk loop.
                diagnostics.failure("PAIRED_BACKGROUND_FAILED", exc, source=name)

        async with asyncio.TaskGroup() as tasks:
            for name, session in self.pair.sessions.items():
                task = tasks.create_task(
                    isolated(name, session), context=self.pair.contexts[name].copy()
                )
                self.pair.jobs[name].append(task)

    async def maintenance(self):
        await self._each(lambda name, session: session.settings.maintenance())

    async def run(self, clock):
        await self._each(lambda name, session: session.settings.run(clock))

    @staticmethod
    async def monitor(root, pair, clock):
        await pair.settings._each(lambda name, session: status.monitor(root / name, session, clock))


class PairedSession:
    """Fan out the very same stamped observations. Never share orders or decisions."""

    def __init__(self, root):
        self.root = root
        self.sessions = {}
        self.contexts = {}
        self.costs = {}
        self.jobs = {name: [] for name in STRATEGIES}
        self.failed = {}
        self.settings = self.calendar = _Services(self)

    def _failed(self, name, exc):
        self.failed[name] = cli._error(exc)
        diagnostics.failure("PAIRED_ACCOUNT_FAILED", exc, source=name)
        for task in self.jobs[name]:
            if not task.done():
                task.cancel()
        actor = self.sessions.pop(name, None)
        if actor is not None:
            actor.failed = True
            try:
                actor.request_stop()
            except Exception as error:
                diagnostics.failure("PAIRED_STOP_FAILED", error, source=name)
            # Never block the healthy actor on a failed side's in-flight HTTP.
            # The owning ExitStack drains both workers after collection stops.

    def _dispatch(self, method, *args):
        results = []
        for name, session in tuple(self.sessions.items()):
            try:
                results.append(self.contexts[name].run(getattr(session, method), *args))
            except Exception as exc:
                self._failed(name, exc)
                if not self.sessions:
                    raise
        return results

    def add(self, row):
        # LiveSession.add copies the source before assigning its private cursor.
        # Funding observes a packet once if any active account accepted it.
        results = self._dispatch("add", row)
        return next((item for item in results if not item[0]), results[0])

    def set_contract_tiers(self, tiers, recv_ms):
        self._dispatch("set_contract_tiers", tiers, recv_ms)

    def pulse(self, now):
        self._dispatch("pulse", now)

    def flush(self):
        self._dispatch("flush")

    def request_stop(self):
        self._dispatch("request_stop")

    def close(self, now):
        self.request_stop()
        self._dispatch("close", now)

    def report(self):
        return dict(
            accounts={name: session.report() for name, session in self.sessions.items()},
            failed=dict(self.failed),
        )

    def finalize(self, stopped):
        """Run after all model and review threads have settled."""
        for name, actor in tuple(self.sessions.items()):
            try:
                out = self.root / name
                status.publish(
                    out,
                    status.snapshot(actor, cli.wall_ms(), stopped=stopped),
                    **status.storage_sources(actor),
                )
                export(actor.store, out, trader=name, costs=self.costs[name], bounded=True)
            except Exception as exc:
                self._failed(name, exc)
                if not self.sessions:
                    raise
        return dict(self.report(), stopped=stopped)


def _check_files(out):
    # Never let a replaced directory or a linked database route a worker's
    # invoices, review history or recovery writes into the other account.
    check(out.is_dir() and not out.is_symlink(), "INVALID_ACCOUNT_DIRECTORY")
    check(not (out / "review").is_symlink(), "INVALID_REVIEW_DIRECTORY")
    for path in (out / "costs.sqlite", out / "review/history.sqlite"):
        check(
            not path.is_symlink()
            and (not path.exists() or (path.is_file() and path.stat().st_nlink == 1)),
            "INVALID_ACCOUNT_DB",
        )


def _prepare(stack, out, name, resume, profile, allow_mock):
    path = out / "paper.sqlite"
    if not resume:
        out.mkdir(mode=0o700)
        path.touch(mode=0o600, exist_ok=False)
    _check_files(out)
    if resume:
        cli._resume_path(path)
    stack.enter_context(diagnostics.trace(path, "runtime", "paired"))
    store = stack.enter_context(Store(path, compact=True))
    budget_id = saved_style = None
    if resume:
        cp = store.decision_checkpoint()
        initial = next(store.history())[0].payload
        check(cp["runtime"]["trader"] == name, "INIT_MISMATCH")
        budget_id = cp["runtime"]["binding"].get("budget_id")
        if cp["model"] != "mock":
            check(budget_id, "MISSING_BUDGET_IDENTITY")
            check(profile or allow_mock, "EXPLICIT_MODE_REQUIRED")
        saved_style = cp["style"]
    else:
        initial = payload(name)
    check(
        initial.get("strategy") == name
        and decimal(initial["initial_cash"]) == 5000
        and "position" not in initial,
        "INIT_MISMATCH",
    )
    texts = Texts.read(trader=name, saved_style=saved_style)
    costs = None
    if profile or budget_id:
        db = out / "costs.sqlite"
        check(budget_id or not db.exists(), "BUDGET_IDENTITY_MISMATCH")
        costs = stack.enter_context(Budget(db, expected_identity=budget_id))
    if resume:
        verify_receipts(store, costs)
    return store, initial, texts, costs


def _start(stack, pair, name, ready, start_ms, clock, resume, profile, call_limit, factory, allow_mock):
    store, initial, texts, costs = ready
    out = pair.root / name
    db = out / "costs.sqlite"
    binding = dict(
        budget_id=costs.identity if costs else None,
        model_name=profile.model if profile else None,
        thinking=profile.thinking if profile else None,
        currency=profile.currency if profile else None,
    )
    if factory:
        worker = factory(name, store)
        check(all(other.worker is not worker for other in pair.sessions.values()), "SHARED_WORKER")
    elif profile:
        worker = Worker(profile, db, call_limit=call_limit, expected_identity=costs.identity)
    else:
        worker = IdleWorker()
    try:
        actor = LiveSession(
            store,
            worker,
            start_ms=start_ms,
            payload=initial,
            calendar_path=pair.calendar.path,
            texts=texts,
            model=profile.provider if profile else "mock",
            timeout_ms=profile.timeout_ms if profile else DEFAULT_TIMEOUT_MS,
            clock=clock,
            resume=resume,
            binding=binding,
            trader=name,
            allow_mock=allow_mock,
        )
    except BaseException:
        worker.close()
        raise
    stack.callback(_drain, actor)
    actor.costs_path = db if costs else None
    actor.settings = SessionSettings(actor, out)
    pair.costs[name] = costs
    pair.sessions[name] = actor


def _drain(actor):
    if not actor.closing:
        try:
            actor.abort()
        except Exception as exc:
            diagnostics.failure("PAIRED_DRAIN_FAILED", exc, source=actor.trader)
            try:
                actor.worker.close()
            except Exception as error:
                diagnostics.failure("PAIRED_WORKER_CLOSE_FAILED", error, source=actor.trader)


@contextmanager
def open_pair(
    root,
    *,
    resume=False,
    start_ms=None,
    profile=None,
    call_limit=None,
    worker_factory=None,
    allow_mock=False,
):
    """An explicit clock and a local worker factory support deterministic paper tests."""
    root = Path(root)
    if not resume:
        root.mkdir(mode=0o700, parents=True, exist_ok=False)
    check(root.is_dir() and not root.is_symlink(), "NO_SESSION_TO_RESUME")
    pair = PairedSession(root)
    with localcontext(CONTEXT), ExitStack() as stack:
        # Acquire the pair as one unit. Two resumptions must not split the accounts.
        fd = os.open(root / "paired.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        stack.callback(os.close, fd)
        check(stat.S_ISREG(os.fstat(fd).st_mode), "INVALID_PAIR_LOCK")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("WRITER_ALREADY_ACTIVE") from None
        stack.enter_context(diagnostics.trace(root / "paired", "runtime", "paired"))
        ready = {}
        for name in STRATEGIES:
            ctx = pair.contexts[name] = copy_context()
            child = ExitStack()
            stack.callback(ctx.run, child.close)
            try:
                ready[name] = (
                    child,
                    ctx.run(_prepare, child, root / name, name, resume, profile, allow_mock),
                )
            except Exception as exc:
                pair._failed(name, exc)
                if len(pair.failed) == len(STRATEGIES):
                    raise
        clock = cli.wall_ms if start_ms is None else None
        if clock:
            start_ms = clock()
            if resume and any(start_ms - data[0].state.now in (0, 1) for _, data in ready.values()):
                time.sleep(0.002)
                start_ms = clock()
        try:
            bootstrap_calendar(pair.calendar.path, as_of_ms=start_ms)
        except Exception as exc:
            diagnostics.failure("CALENDAR_SEED_FAILED", exc)
        for name, (child, prepared) in ready.items():
            try:
                pair.contexts[name].run(
                    _start,
                    child,
                    pair,
                    name,
                    prepared,
                    start_ms,
                    clock,
                    resume,
                    profile,
                    call_limit,
                    worker_factory,
                    allow_mock,
                )
            except Exception as exc:
                pair._failed(name, exc)
                if len(pair.failed) == len(STRATEGIES):
                    raise
        yield pair


def _args(argv):
    parser = cli.Parser(prog="python3.11 -m fly.runtime.paired", description=__doc__, allow_abbrev=False)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    run = parser.add_mutually_exclusive_group(required=True)
    run.add_argument("--duration", type=int)
    run.add_argument("--follow", action="store_true")
    parser.add_argument("--no-history", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--mock", action="store_true", help="use local WAIT on both accounts")
    mode.add_argument("--send", action="store_true", help="bill both accounts for model requests")
    parser.add_argument("--provider", choices=tuple(KEYS))
    parser.add_argument("--ask-key", action="store_true")
    parser.add_argument("--call-limit")
    parser.add_argument("--config", type=Path)
    # Both Init payloads and the two cost ledgers are managed here.
    parser.set_defaults(init=True, db=None, switch_file=None, daily_limit=None)
    return parser.parse_args(argv)


async def _run(pair, args):
    report = await cli._run(pair, args, monitor_fn=_Services.monitor)
    for actor in pair.sessions.values():
        if reviewer := actor.settings.reviewer:
            try:
                await reviewer.mirror(actor)
            except OSError as exc:
                diagnostics.failure("REVIEW_MIRROR_FAILED", exc, source=actor.trader)
    return report


def execute(args, *, worker_factory=None):
    from .comparison import compare

    if args.duration is not None:
        integer(args.duration, minimum=1)
    with ExitStack() as stack:
        if args.ask_key:
            cli._ask_key(args, stack)
        profile = cli._profile(args)
        with open_pair(
            args.out,
            resume=args.resume,
            profile=profile,
            call_limit=args.call_limit,
            allow_mock=args.mock,
            worker_factory=worker_factory,
        ) as pair:
            market = asyncio.run(_run(pair, args))
            report = pair.finalize(market["stopped"])
            comparison = compare(args.out)
            for name, account in comparison["accounts"].items():
                if account["status"] != "ok":
                    report["failed"].setdefault(name, "COMPARISON_UNAVAILABLE")
                if name in report["failed"]:
                    comparison["warnings"].append(name + ":FAILED_SESSION")
            # Publish under the pair lock so an older run cannot overwrite a
            # newer resume. This derived file is never consulted by a worker.
            try:
                _write(args.out / "comparison.json", comparison)
            except OSError as exc:
                diagnostics.failure("COMPARISON_WRITE_FAILED", exc)
                comparison["warnings"].append("COMPARISON_WRITE_FAILED")
    return dict(mode="api" if profile else "mock", **report, comparison=comparison)


def main(argv=None):
    args = _args(argv)
    try:
        result = execute(args)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
        return int(bool(result["failed"]))
    except KeyboardInterrupt:
        print("paired: INTERRUPTED", file=sys.stderr)
        return 130
    except (Exception, asyncio.CancelledError, BaseExceptionGroup, SystemExit) as exc:
        print("paired: " + cli._error(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
