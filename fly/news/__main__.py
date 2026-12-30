"""python3.11 -m fly.news --help"""

import argparse
from pathlib import Path
import sqlite3
import sys

from fly import diagnostics
from .model import encode, number
from .replay import ingest, verify
from .report import report
from .snapshot import between, explain, lookup, snapshot
from .store import Store


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only news inputs and offline candidate reviews")
    subs = parser.add_subparsers(dest="cmd", required=True)
    queries = {
        "snapshot": snapshot,
        "lookup": lookup,
        "explain": explain,
        "report": report,
        "between": between,
    }
    for name in ("replay", "append", "import-calendar", "import-cpi", "verify", *queries):
        p = subs.add_parser(name)
        p.add_argument("--db", required=True, type=Path)
        if name in ("replay", "append", "import-calendar", "import-cpi"):
            p.add_argument("path", type=Path)
        if name in queries:
            p.add_argument("--as-of", type=int, help="UTC milliseconds, default last availability")
            p.add_argument("--through", type=int)
        if name in ("snapshot", "report"):
            p.add_argument("--after-cursor", type=int, default=0)
        if name == "snapshot":
            p.add_argument("--limit", type=int, default=12)
        if name == "lookup":
            p.add_argument("event_id")
        if name == "explain":
            p.add_argument("receipt_id")
        if name == "between":
            p.add_argument("start_ms", type=int)
            p.add_argument("end_ms", type=int)
    options = vars(parser.parse_args(argv))
    cmd = options.pop("cmd")
    path = options.pop("db")
    try:
        create = cmd == "replay"
        with (
            diagnostics.trace(None if cmd in queries else path, "news", cmd),
            Store(path, readonly=cmd in queries or cmd == "verify", create=create) as store,
        ):
            if cmd in queries:
                result = queries[cmd](store, **options)
            elif cmd == "verify":
                result = verify(store)
            elif cmd == "import-cpi":
                from .sources import bls, http

                with open(options["path"], "rb") as stream:
                    raw = stream.read(http.MAX_BYTES + 1)
                number(len(raw), "CPI page size", http.MAX_BYTES)
                [row] = bls.parse_cpi_page(raw)
                row["ingested_via"] = "saved_page"
                seq = store.emit("release", "bls", row)
                result = {"through_cursor": seq, "period": row["period"], "imported_from": "saved_page"}
            else:
                result = ingest(store, options["path"], manual=cmd == "import-calendar")
                diagnostics.emit(
                    "NEWS_IMPORT", cursor=result["through_cursor"], written=result["written"]
                )
        print(encode(result))
    except (
        ValueError,
        TypeError,
        KeyError,
        OSError,
        sqlite3.Error,
        RuntimeError,
        ExceptionGroup,
    ) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
