"""Replay an archive through the paper ledger and save prompt evidence locally."""

import argparse
from contextlib import ExitStack
from dataclasses import asdict
from decimal import localcontext
import json
from pathlib import Path
import sqlite3
import sys

from fly import diagnostics
from fly.market.journal import Archive
from fly.market.model import canonical, digest
from fly.market.paper import simulate
from fly.model import integer
from fly.news.store import Store as NewsStore
from fly.precision import CONTEXT
from fly.replay import load_json
from fly.store import Store
from fly.wake import WakePolicy
from .context import Texts
from .ledger import addition_history
from .prompt import tokenizer
from .protocol import DEFAULT_TIMEOUT_MS
from .recorder import Recorder


def replay(args):
    mode = (
        "resume"
        if getattr(args, "resume", False)
        else "session"
        if getattr(args, "session", False)
        else "replay"
    )
    with diagnostics.trace(args.out, "decision", mode):
        return _replay(args)


def _replay(args):
    count = tokenizer(args.tokenizer) if args.tokenizer else None
    trader = getattr(args, "trader", "baseline")
    if trader != "baseline" and not (getattr(args, "session", False) or getattr(args, "resume", False)):
        raise ValueError("TRADER_REQUIRES_SESSION")
    # A plain replay learns its strategy when the simulator consumes Init.
    # Leave default selection to the recorder instead of forcing legacy text.
    texts = Texts.read(args.style, trader=trader) if args.style or trader != "baseline" else None
    wake_policy = (
        WakePolicy.parse(load_json(args.wake_policy.read_text())) if args.wake_policy else None
    )
    if args.max_input is not None:
        integer(args.max_input, minimum=1)
        if not count:
            raise ValueError("TOKENIZER_REQUIRED_FOR_LIMIT")
    out = args.out
    entries = []

    def save(frame, result):
        name = f"{len(entries) + 1:04d}-{result['id']}.json"
        # No raw book or news feed, wallet, API key or model response.
        (out / name).write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        diagnostics.decision({"frame": result})
        entries.append(
            dict(
                file=name, **{k: result[k] for k in ("as_of", "cut", "body_tokens", "mode", "blocked")}
            )
        )

    with ExitStack() as stack:
        archive = stack.enter_context(Archive(args.db))
        news = stack.enter_context(NewsStore(args.news_db, readonly=True)) if args.news_db else None
        first = next(archive.records(through=1), None) if archive.end else None
        session = digest(dict(first=first, policy=asdict(archive.policy)))[:16]
        recorder = Recorder(
            save,
            news=news,
            texts=texts,
            count=count,
            max_input=args.max_input,
            session=session,
            timeout_ms=integer(getattr(args, "timeout_ms", DEFAULT_TIMEOUT_MS), minimum=1),
        )
        if getattr(args, "session", False) or getattr(args, "resume", False):
            from .session import run_session

            return run_session(args, archive, recorder, wake_policy)
        out.mkdir(mode=0o700, parents=True, exist_ok=False)
        report = simulate(
            archive.paper_rows(through=args.through, preserve_rejections=True),
            args.script,
            out / "paper.sqlite",
            policy=archive.policy,
            wake_policy=wake_policy,
            recorder=recorder,
        )
    index = dict(through=report["through_cursor"], frames=entries)
    if any("delay_ms" in d for d in report["decisions"]):
        for result in report["decisions"]:
            diagnostics.decision({"result": result})
        index["decisions"] = "decisions.json"
        evidence = {k: report[k] for k in ("decisions", "wakeups", "excursions", "next_check_ms")}
        evidence["orders"] = report["status"]["order_details"]
        with Store(out / "paper.sqlite", readonly=True) as ledger, localcontext(CONTEXT):
            evidence["additions"] = addition_history(ledger.state)
        (out / index["decisions"]).write_text(canonical(evidence) + "\n", encoding="utf-8")
    (out / "index.json").write_text(canonical(index) + "\n", encoding="utf-8")
    return index


def main():
    p = argparse.ArgumentParser(
        description="Generate BTC prompts locally. No inference or exchange access."
    )
    p.add_argument("script", type=Path, help="offline paper JSONL")
    p.add_argument("--db", required=True, type=Path, help="market archive")
    p.add_argument("--out", required=True, type=Path, help="new evidence directory")
    p.add_argument(
        "--session", action="store_true", help="run an event-driven, offline Answer scenario"
    )
    p.add_argument(
        "--resume", action="store_true", help="continue an existing offline session at the next group"
    )
    p.add_argument(
        "--trader",
        choices=("baseline", "proactive"),
        default="baseline",
        help="legacy session prompt, strategy presets select their own fixed template",
    )
    p.add_argument("--through", type=int)
    p.add_argument("--news-db", type=Path)
    p.add_argument("--style", type=Path)
    p.add_argument("--wake-policy", type=Path)
    p.add_argument("--tokenizer", type=Path, help="optional local tokenizer.json")
    p.add_argument("--max-input", type=int, help="local token cap including wrapper reserve")
    p.add_argument(
        "--timeout-ms", type=int, default=DEFAULT_TIMEOUT_MS, help="v2 response deadline from snapshot"
    )
    try:
        print(canonical(replay(p.parse_args())))
    except (OSError, ValueError, RuntimeError, ArithmeticError, ImportError, sqlite3.Error) as err:
        print(f"decision: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
