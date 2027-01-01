"""A small optional review question carried by an ordinary trading decision."""

from decimal import Decimal, localcontext

from fly.decision.ledger import _n
from fly.market.model import digest
from fly.model import check, integer
from fly.precision import CONTEXT, ZERO
from .evidence import confirmed_stats


def _value(value):
    return format(value, "f") if isinstance(value, Decimal) else value


def summary(brief):
    """Use completed rounds for concentration. Keep open risk in the live snapshot."""
    stats = confirmed_stats(brief)
    versions = brief.get("versions", [])
    labels = ("model", "model_name", "thinking", "template_hash", "style_hash", "config_version")
    version = digest([versions[0].get(k) for k in labels]) if len(versions) == 1 else None
    gains = best = ZERO
    forced = 0
    cross_window = uncertain = False
    with localcontext(CONTEXT):
        for row in brief["rounds"]:
            uncertain |= row["uncertain"]
            if row["closed_ms"] is None or row["seeded"] or row["uncertain"]:
                continue
            cross_window |= row["cross_window"]
            forced += row["exit_reason"] in ("STOP", "LIQUIDATION")
            net = Decimal(row["net_usd"])
            if net > 0:
                gains += net
                best = max(best, net)
        share = best * 100 / gains if gains else None
    return dict(
        session=brief["session"],
        version=version,
        mixed=len(versions) > 1,
        start_ms=brief["start_ms"],
        end_ms=brief["end_ms"],
        closed=stats["closed"],
        **({"ledger_closed": stats["ledger_closed"]} if stats.get("excluded_closed") else {}),
        wins=stats["wins"],
        losses=stats["losses"],
        net_closed_usd=_value(stats["net_closed_usd"]),
        equity_change_usd=_value(stats["equity_change_usd"]),
        max_drawdown_pct=_value(stats["max_drawdown_pct"]),
        fees_usd=_value(stats["fees_usd"]),
        top_win_pct=format(share, ".2f") if share is not None else None,
        forced=forced,
        wait_entry_allowed=(brief.get("opportunities") or {}).get("wait_entry_allowed"),
        cross_window=cross_window,
        incomplete=bool(
            stats.get("partial")
            or stats.get("missing_funding_rounds")
            or stats["uncertain"]
            or uncertain
            or brief.get("schedule", {}).get("omitted_before_ms")
        ),
    )


def _row(row, version):
    """Only numbers and fixed flags are projected, never prior prose or model instructions."""
    elapsed = integer(row["end_ms"]) - integer(row["start_ms"])
    check(elapsed > 0, "INVALID_REVIEW_PERIOD")
    wins, losses = integer(row["wins"]), integer(row["losses"])
    flat = integer(row["closed"], minimum=wins + losses) - wins - losses
    values = (
        _n(Decimal(elapsed) / 3_600_000, 2),
        f"{wins}/{losses}/{flat}",
        _n(row["net_closed_usd"], 4),
        _n(row["equity_change_usd"], 4),
        _n(row["max_drawdown_pct"], 3),
        _n(row["fees_usd"], 4),
        _n(row["top_win_pct"], 2) if wins else "—",
        integer(row["forced"]),
        _n(row["wait_entry_allowed"]),
    )
    flags = (" 跨窗整单" if row["cross_window"] else "") + (" 数据不全" if row["incomplete"] else "")
    if "ledger_closed" in row:
        flags += f" 账本已平{integer(row['ledger_closed'])}，其中可核实{row['closed']}"
    if row.get("mixed"):
        flags += " 多版本"
    elif row.get("version") != version:
        flags += " 版本不同"
    return " ".join(map(str, values)) + flags


def question(current, previous=(), *, nonce=None, expires_ms=None):
    """Previous summaries are oldest first. Stop at gaps or a session boundary."""
    selection = [current]
    for row in reversed(previous):
        if (
            len(selection) == 3
            or row["session"] != current["session"]
            or row["end_ms"] != selection[-1]["start_ms"]
        ):
            break
        selection.append(row)
    end = integer(current["end_ms"])
    if expires_ms is None:
        expires_ms = end + (end - integer(current["start_ms"]))
    with localcontext(CONTEXT):
        return dict(
            id=digest(["review-vote.1", nonce, selection, expires_ms]),
            session=current["session"],
            end_ms=end,
            expires_ms=integer(expires_ms, minimum=end + 1),
            summary=current,
            rows=[_row(row, current.get("version")) for row in reversed(selection)],
        )


def offer(question, state, session):
    """Risk and exposure reflect the dispatch time, not an earlier closed window."""
    if question["session"] != session or not question["end_ms"] <= state.now < question["expires_ms"]:
        return None
    with localcontext(CONTEXT):
        a = state.account
        floating = exposure = None
        if not a.qty or state.fresh("Mark"):
            floating = a.unrealized(state.mark)
            equity = a.cash + floating
            if equity > 0:
                exposure = abs(a.qty) * state.mark / equity
        lag = (state.now - question["end_ms"]) // 60_000
        cutoff = f"，截至{lag}分钟前" if lag else ""
        return dict(
            id=question["id"],
            line=(
                f"复盘候选窗(旧至新，USD{cutoff}) 小时 胜/负/平 已平净 权益变化 最大回撤% 手续费 最大盈利单占总盈利% 硬止损或强平数 可开仓等待数\n"
                + "\n".join(question["rows"])
                + f"\n当前浮盈亏{_n(floating, 4)} 持仓名义/权益{_n(exposure, 3)}倍。"
                "可选review_vote=SKIP或REVIEW，仅决定是否另做深度复盘。表现稳定无新问题可跳过，"
                "留意扛亏、盈利集中、费用磨损和反复等待。WAIT仍须给review"
            ),
        )


def vote(result, question):
    """Consume only the server-bound vote of an admitted decision for this question."""
    if not question or not result or result.get("outcome") not in ("APPROVED", "ACCEPTED"):
        return None
    notes = result.get("notes") or {}
    snapshot, at, answered = (
        result.get("snapshot_id"),
        result.get("snapshot_ms"),
        result.get("response_ms"),
    )
    if (
        not isinstance(notes, dict)
        or notes.get("review_window") != question["id"]
        or not isinstance(snapshot, str)
        or result.get("command_id") != "d-" + snapshot
        or type(at) is not int
        or type(answered) is not int
        or not question["end_ms"] <= at <= answered < question["expires_ms"]
    ):
        return None
    return "SKIP" if notes.get("review_vote") == "SKIP" else "REVIEW"
