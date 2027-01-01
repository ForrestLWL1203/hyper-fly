"""Insert-only review history. No changes to the paper or risk ledgers."""

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3

from fly.decision.prompt import LEGACY_STYLE_HEADER, ROOT_PROMPT_HEADER
from fly.market.model import canonical, digest
from fly.model import check, integer
from fly.replay import load_json
from fly.runtime.options import read_options
from fly.sqlite_tx import configure_connection, immediate
from .reader import ReviewReader
from .brief import HOUR, boundary, is_comparable, window
from .evidence import comparison_issue, confirmed_stats, insufficient_evidence, window_issue
from .prompt import render
from .protocol import parse_reply, style_for

_SCHEMA = """CREATE TABLE IF NOT EXISTS reviews_v1(
    session TEXT NOT NULL, end_ms INTEGER NOT NULL, recorded_ms INTEGER NOT NULL,
    request_id TEXT NOT NULL UNIQUE, brief TEXT NOT NULL, request TEXT NOT NULL, reply TEXT NOT NULL,
    owner TEXT NOT NULL,
    PRIMARY KEY(session, end_ms)
)"""
_ATTEMPTS = """CREATE TABLE IF NOT EXISTS attempts_v1(
    session TEXT NOT NULL, end_ms INTEGER NOT NULL, request_id TEXT NOT NULL UNIQUE,
    claimed_ms INTEGER,
    PRIMARY KEY(session, end_ms)
)"""


def _path(out):
    return Path(out) / "review" / "history.sqlite"


def _tables(db):
    # A failed first transaction can leave a valid SQLite file with no schema.
    # Do not infer an empty history from an unrelated or unreadable database.
    tables = {
        name
        for (name,) in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    check(not tables or tables.intersection({"attempts_v1", "reviews_v1"}), "UNKNOWN_REVIEW_SCHEMA")
    return tables


@contextmanager
def _write(out):
    path = _path(out)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if not path.exists():
        path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        configure_connection(db)
        with immediate(db):
            _tables(db)
            db.execute(_SCHEMA)
            db.execute(_ATTEMPTS)
            if not _claim_clock(db):
                db.execute("ALTER TABLE attempts_v1 ADD COLUMN claimed_ms INTEGER")
            yield db


def _claim_clock(db):
    return any(c[1] == "claimed_ms" for c in db.execute("PRAGMA table_info(attempts_v1)"))


def _last_attempt(db, session):
    tables = _tables(db)
    if "attempts_v1" in tables:
        fields = "end_ms,COALESCE(claimed_ms,end_ms)" if _claim_clock(db) else "end_ms,end_ms"
        row = db.execute(
            f"SELECT {fields} FROM attempts_v1 WHERE session=? ORDER BY end_ms DESC LIMIT 1",
            (session,),
        ).fetchone()
        if row:
            return row
    if "reviews_v1" in tables:
        # For a legacy session the receipt is a conservative lower bound
        # for the next request time. Never synthesize a billing record.
        return db.execute(
            "SELECT end_ms,recorded_ms FROM reviews_v1 WHERE session=? ORDER BY end_ms DESC LIMIT 1",
            (session,),
        ).fetchone()


def last_attempt(out, session):
    """Recover the duplicate-send fence and billing cooldown, independent of review success."""
    path = _path(out)
    if not path.is_file():
        return (0, 0)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
        return _last_attempt(db, session) or (0, 0)


def hybrid_preview(out, cadence=None):
    """Inspect unconsumed evidence. A preview can neither claim nor activate a proposal."""
    with ReviewReader(Path(out) / "paper.sqlite") as store:
        check(store.session_mode and store.state is not None, "NO_DECISION_SESSION")
        cp = store.decision_checkpoint()
        if cadence is None:
            # Dashboard review overrides live beside the account. A risk-only
            # edit leaves the legacy schedule intact, as does a standalone run.
            from fly.runtime.preferences import read_preferences

            root = Path(out).absolute()
            saved = None
            if not root.is_symlink() and not root.parent.is_symlink():
                saved = read_preferences(root).review
            review = saved or read_options(out, cp["recorder"]["session"]).review
            cadence = review.cadence()
        session = cp["recorder"]["session"]
        attempt, claimed = last_attempt(out, session)
        last = (latest(out, session) or {}).get("end_ms", 0)
        applied = cp.get("runtime", {}).get("review", {}).get("processed_end_ms", 0)
        skipped = cp.get("runtime", {}).get("observations", {}).get("skipped_ms", 0)
        origin = max(next(store.history())[0].recv_ms, last, applied, skipped)
        start = max(origin, cp["now"] - 24 * HOUR)
        progress = cadence.progress(store.state, start=origin, claimed_ms=claimed)
        brief = window(store, hours=cadence.hours, start_ms=start, preview=True)
    brief["schedule"] = cadence.details("PREVIEW")
    if start < attempt:
        brief["schedule"]["unreviewed_end_ms"] = attempt
    if start > origin:
        brief["schedule"]["omitted_before_ms"] = start
        brief["stats"]["partial"] = True
    return dict(_prepare_brief(out, brief), review_schedule=progress)


def _last(out, session, *, before=None):
    path = _path(out)
    if not path.is_file():
        return None
    query = "SELECT end_ms,recorded_ms,request_id,reply,brief,owner FROM reviews_v1 WHERE session=?"
    params = (session,)
    if before is not None:
        query += " AND end_ms<? AND recorded_ms<?"
        params += (before, before)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
        if "reviews_v1" not in _tables(db):
            return None
        return db.execute(query + " ORDER BY end_ms DESC LIMIT 1", params).fetchone()


def prepare(out, *, hours=12, end_ms=None, preview=False, start_ms=None, schedule=None, billing=None):
    with ReviewReader(Path(out) / "paper.sqlite") as store:
        brief = window(store, hours=hours, end_ms=end_ms, preview=preview, start_ms=start_ms)
    if schedule is not None:
        check(start_ms is not None and schedule["mode"] == "hybrid", "INVALID_REVIEW_PERIOD")
        brief["schedule"] = schedule
        if "omitted_before_ms" in schedule:
            brief["stats"]["partial"] = True
    if billing:
        # Pin the original budget, never attribute another trader's calls or
        # infer a zero cost from an old, unlabelled receipt.
        from fly.models.budget import Budget
        from fly.runtime.accounting import usage_window

        path, identity = billing
        with Budget(path, expected_identity=identity, readonly=True) as costs:
            usage = usage_window(costs, session=brief["session"], trader=brief.get("strategy") or "baseline",
                                 start_ms=brief["start_ms"], end_ms=brief["end_ms"])
        if usage:
            brief["model_usage"] = usage
    return _prepare_brief(out, brief)


def _prepare_brief(out, brief):
    last = _last(out, brief["session"], before=brief["end_ms"])
    previous = None
    if last and last[0] == brief["start_ms"]:
        previous = parse_reply(last[3], review_id=last[2])
        prior = load_json(last[4])
        check(
            prior["session"] == brief["session"]
            and prior["end_ms"] == brief["start_ms"]
            and prior.get("strategy") == brief.get("strategy"),
            "WRONG_REVIEW_WINDOW",
        )
        # One small comparison baseline. Never recursively embed prompts or reviews.
        prior_stats = confirmed_stats(prior)
        previous["baseline"] = {
            k: prior_stats[k]
            for k in (
                "closed",
                "wins",
                "losses",
                "fees_usd",
                "net_closed_usd",
                "equity_change_usd",
                "max_drawdown_pct",
                "wait_flat",
                "partial",
                "uncertain",
                "style_observations",
            )
        }
        if prior_stats.get("excluded_closed"):
            previous["baseline"].update(ledger_closed=prior_stats["ledger_closed"],
                                        excluded_closed=prior_stats["excluded_closed"])
            # Repair contradicted legacy claims without erasing useful
            # findings about decisions that were independent of the gap.
            if insufficient_evidence(previous["evidence"], traded=True):
                previous["evidence"] = prior.get("activity_summary") or (
                    f"账本已平{prior_stats['ledger_closed']}回合，"
                    f"其中{prior_stats['excluded_closed']}回合有缺口。"
                )
        elif prior.get("activity_summary") and insufficient_evidence(
            previous["evidence"], traded=prior_stats.get("activity", {}).get("fills")
        ):
            previous["evidence"] = prior["activity_summary"]
        previous["duration_ms"] = prior["end_ms"] - prior["start_ms"]
        previous["mode"] = prior.get("schedule", {}).get("mode", "fixed")
        previous["baseline_issue"] = window_issue(prior)
        if "adoption" in prior["stats"]:
            previous["baseline"]["applied_closed_rounds"] = prior["stats"]["adoption"][
                "applied_closed_rounds"
            ]
        previous["version"] = prior["versions"][0] if len(prior["versions"]) == 1 else None
    stats = brief["stats"]
    skip = None
    observations = (stats["accepted"] or brief["rounds"] or stats.get("activity", {}).get("open_rejected")
                    or brief.get("plan_cases"))
    if not brief["current_style"] or not observations:
        skip = "NO_OBSERVATIONS"
    elif (
        stats.get("uncertain")
        and all(r["closed_ms"] is not None and r["uncertain"] for r in brief["rounds"])
        and not stats.get("activity", {}).get("fills")
        and not brief.get("opportunities", {}).get("wait_entry_allowed")
    ):
        # No independently observed entry opportunity or reliable position
        # to review. Reuse the existing empty-window cooldown without a bill.
        skip = "NO_OBSERVATIONS"
    request = render(brief, previous) if not skip else None
    issue = comparison_issue(brief, previous)
    return dict(
        brief=brief,
        previous=previous,
        request=request,
        skip=skip,
        comparable=issue is None,
        comparison_issue=issue,
    )


def validate(prepared, raw):
    brief, request = prepared["brief"], prepared["request"]
    check(request is not None and not brief["preview"], "NO_REVIEW_AUTHORITY")
    if "strategy" in brief:
        check(request["binding"].get("strategy") == brief["strategy"], "WRONG_REVIEW_STRATEGY")
    reply = parse_reply(raw, review_id=request["id"])
    if brief.get("activity_summary") and (reply["action"] != "KEEP" or "planning" in brief["stats"]):
        check(not insufficient_evidence(reply["evidence"], traded=brief["stats"]["activity"]["fills"]),
              "INVALID_REVIEW_NOTE")
    if reply["assessment"] != "UNVERIFIED":
        check(is_comparable(brief, prepared["previous"]), "REVIEW_NOT_COMPARABLE")
    if reply["action"] == "TRY":
        if "strategy" in brief:
            style_for(reply["guidance"], strategy=brief["strategy"])
        check(reply["guidance"] != brief["current_style"], "REVIEW_NO_CHANGE")
    return reply


def claim(out, prepared, *, applied_end, now_ms=None, retired=None):
    """Fence this send before HTTP. Only a completed review consumes evidence."""
    brief, request = prepared["brief"], prepared["request"]
    check(request and not brief["preview"], "NO_REVIEW_AUTHORITY")
    session, end = brief["session"], brief["end_ms"]
    now = end if now_ms is None else integer(now_ms)
    check(now >= end, "INVALID_REVIEW_TIME")
    with _write(out) as db:
        prev = db.execute(
            "SELECT end_ms,reply FROM reviews_v1 WHERE session=? ORDER BY end_ms DESC LIMIT 1",
            (session,),
        ).fetchone()
        if prev and (
            prev[0] >= end
            or (
                prev[0] > max(applied_end, brief["start_ms"]) and load_json(prev[1])["action"] != "KEEP"
            )
        ):
            return False
        latest = _last_attempt(db, session)
        if latest:
            if latest[0] >= end:
                return False
            if latest[0] > brief.get("start_ms", end):
                schedule = brief.get("schedule") or {}
                # Only a strictly later hybrid window may carry failed evidence.
                # Compare under the write lock against both durable cursors.
                if (schedule.get("mode") != "hybrid"
                        or schedule.get("unreviewed_end_ms") != latest[0]
                        or (prev and prev[0] > brief["start_ms"])):
                    return False
            if schedule := brief.get("schedule"):
                if now < latest[1] + schedule["min_hours"] * HOUR:
                    return False
        # A UI update may have retired this schedule while SQLite waited for the writer.
        if retired is not None and retired.is_set():
            return False
        db.execute(
            "INSERT INTO attempts_v1(session,end_ms,request_id,claimed_ms) VALUES(?,?,?,?)",
            (session, end, "review-" + request["id"], now),
        )
        return True


def expires(brief):
    end = brief["end_ms"]
    if schedule := brief.get("schedule"):
        return end + integer(schedule["hours"], minimum=1) * HOUR
    return end + (end - brief["start_ms"])


def commit(out, prepared, raw, *, now_ms, owner):
    """A late answer may be billed but cannot replace another window's style."""
    brief, request = prepared["brief"], prepared["request"]
    reply = validate(prepared, raw)
    end, session = brief["end_ms"], brief["session"]
    check(end <= integer(now_ms) < expires(brief), "STALE_REVIEW")
    if "schedule" not in brief:
        hours = (end - brief["start_ms"]) // HOUR
        check(boundary(now_ms, hours) == end, "STALE_REVIEW")
    with _write(out) as db:
        current = db.execute(
            "SELECT end_ms,request_id FROM attempts_v1 WHERE session=? ORDER BY end_ms DESC LIMIT 1",
            (session,),
        ).fetchone()
        check(current == (end, "review-" + request["id"]), "STALE_REVIEW")
        written = db.execute(
            "INSERT OR IGNORE INTO reviews_v1 VALUES (?,?,?,?,?,?,?,?)",
            (
                session,
                end,
                integer(now_ms),
                request["id"],
                canonical(brief),
                canonical(request),
                canonical(reply),
                owner,
            ),
        )
        check(written.rowcount == 1, "DUPLICATE_REVIEW")


def latest(out, session):
    """Return only the fields needed to stage a reviewed style in the paper loop."""
    row = _last(out, session)
    if not row:
        return None
    end, recorded, rid, raw, body, owner = row
    check(integer(recorded) >= integer(end), "INVALID_REVIEW_TIME")
    brief = load_json(body)
    check(
        brief["session"] == session and brief["end_ms"] == end and not brief["preview"],
        "WRONG_REVIEW_WINDOW",
    )
    reply = parse_reply(raw, review_id=rid)
    check(
        any(
            digest(h + brief["current_style"]) == brief["style_hash"]
            for h in (ROOT_PROMPT_HEADER, LEGACY_STYLE_HEADER)
        ),
        "REVIEW_STYLE_MISMATCH",
    )
    return dict(
        id=rid,
        owner=owner,
        **({"strategy": brief["strategy"]} if "strategy" in brief else {}),
        expires_ms=expires(brief),
        session=session,
        end_ms=end,
        recorded_ms=recorded,
        from_hash=brief["style_hash"],
        action=reply["action"],
        guidance=reply["guidance"],
    )
