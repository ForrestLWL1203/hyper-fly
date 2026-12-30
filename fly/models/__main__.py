"""Inspect models, price a v2 decision frame, or send one explicitly authorized probe."""

import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

from fly import diagnostics
from fly.model import check
from fly.precision import positive
from fly.replay import load_json
from .budget import Budget, warn_daily_limit
from .catalog import DEFAULT, KEYS, load
from .gateway import call, preview, utc_ms

_DB = Path("run/models/costs.sqlite")


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        # Never echo an unexpected command-line argument, even on a copy/paste mistake.
        self.exit(2, "models: INVALID_ARGUMENTS (see --help)\n")


def _args(argv):
    cli = Parser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="show profiles and key availability only")
    probe = commands.add_parser("probe", help="fresh-day preview by default, never submits an order")
    summary = commands.add_parser("summary", help="show daily totals by currency and model")
    receipt = commands.add_parser("receipt", help="show one billing record")
    for cmd in (listing, probe):
        cmd.add_argument("--config", type=Path, default=DEFAULT, help="TOML catalog without keys")
    for cmd in (probe, summary, receipt):
        cmd.add_argument(
            "--db", type=Path, default=_DB, help="shared cost ledger (default run/models/costs.sqlite)"
        )
    receipt.add_argument("request_id")
    probe.add_argument("frame", type=Path, help="one reviewed decision.2 snapshot JSON")
    probe.add_argument(
        "--provider", choices=tuple(KEYS), help="override the selected provider for this probe"
    )
    probe.add_argument("--thinking", help="override the selected model's thinking level")
    probe.add_argument("--call-limit", help="optional maximum amount to reserve for one request")
    probe.add_argument(
        "--daily-limit",
        help="deprecated and ignored, no daily spending limit",
    )
    probe.add_argument(
        "--send",
        action="store_true",
        help="send one billable request using the provider environment variable",
    )
    return cli.parse_args(argv)


def _read_frame(path):
    with path.open("rb") as f:
        raw = f.read(1_048_577)
    check(len(raw) <= 1_048_576, "FRAME_TOO_LARGE")
    try:
        return load_json(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError("INVALID_FRAME") from None


def execute(args):
    if args.command in ("summary", "receipt"):
        check(args.db.is_file(), "NO_BUDGET_DB")
        with Budget(args.db) as db:
            if args.command == "summary":
                return db.summary()
            record = db.receipt(args.request_id)
            check(record is not None, "UNKNOWN_REQUEST")
            return record

    selected, profiles = load(args.config)
    if args.command == "list":
        now = utc_ms()
        return dict(
            selected=selected,
            profiles=[
                dict(p.describe(now), key_present=bool(os.environ.get(KEYS[p.provider])))
                for p in profiles.values()
            ],
        )
    profile = profiles[args.provider or selected]
    if args.thinking is not None:
        profile = profile.with_modes(thinking=args.thinking)
    item = _read_frame(args.frame)
    if args.daily_limit is not None:
        positive(args.daily_limit, "INVALID_DAILY_LIMIT")
    if not args.send:
        if args.daily_limit is not None:
            warn_daily_limit("--daily-limit", profile.currency)
        return preview(profile, item, call_limit=args.call_limit)
    with diagnostics.trace(args.db, "models", "probe"), Budget(args.db) as ledger:
        if args.daily_limit is not None:
            warn_daily_limit("--daily-limit", profile.currency)
        return call(profile, item, ledger, call_limit=args.call_limit).report()


def main(argv=None):
    args = _args(argv)
    try:
        out = execute(args)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        if args.command == "probe":
            return 0 if (out.get("action") if args.send else out["allowed"]) else 1
        return 0
    except KeyboardInterrupt:
        print("models: INTERRUPTED", file=sys.stderr)
        return 130
    except (OSError, ArithmeticError, ValueError, RuntimeError, sqlite3.Error) as err:
        code = err.args[0] if type(err) is ValueError and err.args else None
        if not isinstance(code, str) or not re.fullmatch("[A-Z][A-Z_0-9]{0,63}", code):
            code = "MODEL_IO_ERROR"
        print("models: " + code, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
