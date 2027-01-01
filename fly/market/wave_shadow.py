"""Read-only wave recording alongside a replay of a local BTC market archive."""

import argparse

from fly.model import check
from .core import Market
from .journal import Archive
from .model import canonical
from .waves import WaveBook, may_change


def replay(archive, *, through=None, as_of=None, width=2):
    """Yield independent evidence versions on change, plus the requested final cut."""
    market = Market(archive.policy)
    book = WaveBook(width=width)
    emitted = 0
    for row, expected, hits in archive.records(through=through, as_of=as_of):
        reason, actual = market.step(row)
        check(reason == expected and canonical(hits) == canonical(actual),
              f"REPLAY_MISMATCH_{market.seq}")
        if may_change(row, reason, book) and book.project(market):
            emitted = market.seq
            yield book.snapshot()
    if book.cursor < market.seq:
        book.project(market)
    if as_of is not None and as_of > market.now:
        yield book.snapshot_at(market, as_of)
    elif market.seq > emitted:
        yield book.snapshot()


def record(snapshot):
    """Keep a reference reproducible from the same archive without copying its history."""
    out = {k: snapshot[k] for k in ("id", "version", "source", "symbol", "width",
                                    "as_of_ms", "cursor", "summary")}
    out["coverage"] = {tf: frame["diagnostics"] for tf, frame in snapshot["frames"].items()}
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("--through", type=int, help="inclusive market cursor")
    parser.add_argument("--as-of", type=int, help="inclusive receipt cutoff in milliseconds")
    parser.add_argument("--width", type=int, default=2)
    parser.add_argument("--full", action="store_true", help="include bars and all alternatives")
    args = parser.parse_args()
    with Archive(args.archive) as source:
        for snapshot in replay(source, through=args.through, as_of=args.as_of, width=args.width):
            print(canonical(snapshot if args.full else record(snapshot)))


if __name__ == "__main__":
    main()
