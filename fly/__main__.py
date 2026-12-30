"""Offline BTC simulation CLI. No wall-clock scheduling or network access."""

import json
import sqlite3
import sys
from argparse import ArgumentParser
from decimal import Decimal
from pathlib import Path

from fly import diagnostics
from .model import check
from .replay import load_events, load_json, local_event, replay
from .report import summary
from .store import Store


def parser():
    app = ArgumentParser(prog="python3.11 -m fly", description="BTC 永续离线模拟与回放")
    group = app.add_subparsers(dest="cmd", required=True)
    for name in (
        "replay",
        "append",
        "status",
        "order",
        "verify",
        "control",
        "configure",
        "events",
        "clock",
    ):
        sub = group.add_parser(name)
        sub.add_argument("--db", type=Path, required=True)
        if name in ("replay", "append"):
            sub.add_argument("input", type=Path)
        if name == "order":
            sub.add_argument("order_id")
        if name == "events":
            sub.add_argument("--after-batch", type=int)
        if name == "control":
            sub.add_argument("action", choices=["pause", "resume", "flatten-stop"])
        if name == "configure":
            sub.add_argument("patch")
        if name in ("control", "configure", "clock"):
            sub.add_argument("--at-ms", type=int, required=name == "clock")
    return app


def execute(args):
    write = args.cmd in ("replay", "append", "configure", "control", "clock")
    if args.cmd == "replay":
        check(not args.db.exists(), "DB_EXISTS")
    else:
        check(args.db.is_file(), "DB_NOT_FOUND")
    if args.cmd in ("replay", "append"):
        inputs = load_events(args.input)
        if args.cmd == "replay":
            check(inputs[0].kind == "Init", "INIT_REQUIRED")
            args.db.parent.mkdir(exist_ok=True, parents=True)
            args.db.touch(exist_ok=False)
    with Store(args.db, readonly=not write) as db:
        if args.cmd == "verify":
            return {"verified": db.verify()}
        if args.cmd == "events":
            if args.after_batch is not None:
                return {
                    "through_batch": db.last_batch,
                    "events": list(db.records(after_batch=args.after_batch)),
                }
            return list(db.records())
        if args.cmd in ("replay", "append"):
            replay(db, inputs)
        if args.cmd in ("control", "configure", "clock"):
            kind, payload = "Clock", {}
            if args.cmd == "control":
                kind, payload = "Control", {"action": args.action.upper().replace("-", "_")}
            if args.cmd == "configure":
                kind, payload = "ConfigChanged", load_json(args.patch)
            db.apply_once(local_event(db.state, kind, payload, args.at_ms))
        state = db.state
        check(state is not None, "EMPTY_LEDGER")
        report = summary(state, db.records())
        report["through_batch"] = db.last_batch
        if args.cmd == "order":
            check(args.order_id in report["order_details"], "UNKNOWN_ORDER")
            return report["order_details"][args.order_id]
        return report


def serialize(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    raise TypeError(type(value).__name__)


def main(argv=None):
    try:
        args = parser().parse_args(argv)
        target = None if args.cmd in ("events", "order", "status") else args.db
        with diagnostics.trace(target, "ledger", args.cmd):
            result = execute(args)
        print(json.dumps(result, ensure_ascii=False, default=serialize, indent=2, sort_keys=True))
        return 0
    except (ValueError, OSError, RuntimeError, ArithmeticError, sqlite3.Error) as exc:
        print(f"fly: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
