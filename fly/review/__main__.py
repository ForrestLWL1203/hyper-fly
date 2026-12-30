"""Read-only review prompt inspector. Does not run models or publish revisions."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys

from .history import hybrid_preview, prepare


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--out", type=Path, required=True, help="paper session directory")
    cli.add_argument("--hours", type=int, choices=range(1, 25), help="fixed window inspection only")
    which = cli.add_mutually_exclusive_group()
    which.add_argument("--preview", action="store_true", help="inspect current unfinished window")
    which.add_argument(
        "--hybrid-preview", action="store_true", help="preview since last review attempt"
    )
    which.add_argument("--end-ms", type=int, help="earlier completed Beijing boundary in Unix ms")
    args = cli.parse_args(argv)
    if args.hybrid_preview and args.hours is not None:
        cli.error("--hours is only for fixed window inspection")
    try:
        if args.hybrid_preview:
            result = hybrid_preview(args.out)
        else:
            result = prepare(args.out, hours=args.hours or 12, end_ms=args.end_ms, preview=args.preview)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, ArithmeticError, sqlite3.Error) as exc:
        reason = str(exc)
        if reason not in (
            "EMPTY_REVIEW_WINDOW",
            "INCOMPLETE_REVIEW_WINDOW",
            "INVALID_REVIEW_PERIOD",
            "REVIEW_INPUT_LIMIT",
            "NO_DECISION_SESSION",
        ):
            reason = "REVIEW_UNAVAILABLE"
        print("review: " + reason, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
