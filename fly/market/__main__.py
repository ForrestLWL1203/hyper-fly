"""python3.11 -m fly.market --help"""

import argparse
import asyncio
from builtins import ExceptionGroup
from pathlib import Path
import sqlite3
import sys
import zlib

from fly import diagnostics
from fly.model import check
from fly.replay import load_json
from .cache import MarketCache, Retention, open_reader
from .journal import Archive, replay
from .model import Policy, canonical


def parser():
    main = argparse.ArgumentParser(
        description="BTC market cache and offline archives, no trading or AI access"
    )
    commands = main.add_subparsers(dest="cmd", required=True)
    for name in (
        "replay",
        "collect",
        "snapshot",
        "quote",
        "reviews",
        "report",
        "verify",
        "paper",
        "bars",
    ):
        p = commands.add_parser(name)
        p.add_argument("--db", type=Path, required=True, help="market cache or archive path")
        if name == "bars":
            p.add_argument("--venue", choices=("hl", "binance"), default="hl")
            p.add_argument("--interval", choices=("1m", "1h"), default="1m")
            p.add_argument("--limit", type=int, default=60)
        if name in ("replay", "collect"):
            p.add_argument("--policy", type=Path, help="optional observation thresholds JSON")
        if name == "replay":
            p.add_argument("path", type=Path)
        if name == "collect":
            mode = p.add_mutually_exclusive_group(required=True)
            mode.add_argument("--follow", action="store_true")
            mode.add_argument("--duration", type=int, help="seconds")
            p.add_argument("--watch", type=Path, help="optional watch payload JSON")
            storage = p.add_mutually_exclusive_group()
            storage.add_argument(
                "--archive",
                action="store_true",
                help="opt in to a new full replay archive instead of a rolling cache",
            )
            storage.add_argument(
                "--retention", type=Path, help="rolling cache retention settings (JSON)"
            )
            size = p.add_mutually_exclusive_group()
            size.add_argument("--max-mb", type=int, help="full archive only, decimal MB")
            size.add_argument("--max-mib", type=int, help="full archive only, legacy binary units")
            p.add_argument("--no-history", action="store_true")
        if name in ("quote", "paper", "snapshot", "reviews"):
            p.add_argument("--through", type=int, help="last sequence to include")
        if name in ("quote", "snapshot", "paper"):
            p.add_argument("--as-of", type=int, help="cutoff by receive time, UTC ms")
        if name in ("snapshot", "reviews"):
            p.add_argument("--after-cursor", type=int, default=0)
        if name == "snapshot":
            p.add_argument("--compact", action="store_true")
        if name == "paper":
            p.add_argument("script", type=Path)
            p.add_argument("--paper-db", type=Path, required=True)
            p.add_argument(
                "--wake-policy", type=Path, help="optional review timing and resting-order thresholds JSON"
            )
        if name == "quote":
            p.add_argument("side", choices=["BUY", "SELL"])
            p.add_argument("qty", help="BTC amount, decimal string")
            p.add_argument("--limit-px")
    return main


def execute(a):
    if a.cmd in ("replay", "collect"):
        policy = Policy.parse(load_json(a.policy.read_text(encoding="utf-8"))) if a.policy else None
        if a.cmd == "replay":
            return replay(a.db, a.path, policy)
        from .collector import collect
        from .reviews import validate_watch

        check(a.duration is None or a.duration > 0, "DURATION_POSITIVE")
        check(
            a.archive or (a.max_mb is None and a.max_mib is None),
            "SIZE_LIMIT_REQUIRES_EXPLICIT_ARCHIVE",
        )
        max_bytes = (
            a.max_mb * 1000000
            if a.max_mb is not None
            else (512 if a.max_mib is None else a.max_mib) * 1024**2
        )
        check(max_bytes > 0, "BAD_ARCHIVE_LIMIT")
        retention = (
            Retention.parse(load_json(a.retention.read_text(encoding="utf-8"))) if a.retention else None
        )
        watch = None
        if a.watch:
            watch = load_json(a.watch.read_text(encoding="utf-8"))
            validate_watch(watch, 0)
        try:
            import websockets
        except ImportError:
            raise ValueError("install requirements-market.txt before live collection") from None
        check(websockets.__version__.split(".")[0] == "16", "requires websockets 16")
        target = (
            Archive(a.db, create=True, policy=policy, max_bytes=max_bytes)
            if a.archive
            else MarketCache(a.db, writing=True, policy=policy, retention=retention)
        )
        with target:
            return asyncio.run(
                collect(target, duration=a.duration, watch=watch, with_history=not a.no_history)
            )
    with open_reader(a.db) as archive:
        if a.cmd == "bars":
            check(isinstance(archive, MarketCache), "BARS_REQUIRE_MARKET_CACHE")
            check(1 <= a.limit <= 100000, "INVALID_BAR_LIMIT")
            return archive.bars(a.venue, a.interval, a.limit)
        if a.cmd in ("paper", "quote"):
            check(isinstance(archive, Archive), "FULL_ARCHIVE_REQUIRED")
        if a.cmd == "verify":
            return archive.verify()
        if a.cmd == "report":
            return archive.report()
        if a.cmd == "reviews":
            return list(archive.reviews(a.after_cursor, a.through))
        if a.cmd == "snapshot":
            return archive.snapshot(
                after_cursor=a.after_cursor, through=a.through, as_of=a.as_of, compact=a.compact
            )
        if a.cmd == "quote":
            market = archive.rebuild(a.through, a.as_of)
            return market.quote(a.side, a.qty, a.limit_px, as_of=a.as_of)
        if a.cmd == "paper":
            from fly.wake import WakePolicy
            from .paper import simulate

            return simulate(
                archive.paper_rows(a.through, a.as_of, preserve_rejections=True),
                a.script,
                a.paper_db,
                policy=archive.policy,
                wake_policy=WakePolicy.parse(load_json(a.wake_policy.read_text(encoding="utf-8")))
                if a.wake_policy
                else None,
            )
        raise ValueError("UNKNOWN_COMMAND")


def main(argv=None):
    try:
        args = parser().parse_args(argv)
        target = getattr(args, "paper_db", None) or (
            args.db if args.cmd in ("collect", "replay", "verify") else None
        )
        with diagnostics.trace(target, "market", args.cmd):
            print(canonical(execute(args)))
    except (
        ValueError,
        ArithmeticError,
        OSError,
        KeyError,
        TypeError,
        RuntimeError,
        sqlite3.Error,
        zlib.error,
        ExceptionGroup,
    ) as exc:
        print(str(exc), file=sys.stderr)
        if isinstance(exc, ExceptionGroup):
            for err in exc.exceptions:
                print(str(err), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
