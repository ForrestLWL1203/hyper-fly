"""Offline review of decisions, completed paper rounds and open risk. Never used for admission."""

from decimal import Context, Decimal, localcontext
from statistics import median

from fly.precision import ZERO


_REVIEW_CONTEXT = Context(prec=80)


def _text(value):
    text = format(value, "f") if value else "0"
    return text.rstrip("0").rstrip(".") if "." in text else text


def closed_quality(rounds):
    """Use the ledger's current net, including late funding and uncertain rounds.

    Flats count towards win rate and mean net. Loss sizes are positive. An
    unobserved class provides no average, extremum or median holding time.
    """
    with localcontext(_REVIEW_CONTEXT):
        wins, losses = [], []
        gains = lost = best = worst = ZERO
        uncertain = 0
        for row in rounds:
            uncertain += row["uncertain"]
            net = row["net"]
            held = Decimal(row["closed_ms"] - row["opened_ms"])
            if net > 0:
                wins.append(held)
                gains += net
                best = max(best, net)
            elif net < 0:
                losses.append(held)
                lost -= net
                worst = max(worst, -net)

        n, nwon, nlost = len(rounds), len(wins), len(losses)
        total = gains - lost
        return dict(
            scope="all_closed_including_uncertain",
            rounds=n,
            uncertain_rounds=uncertain,
            wins=nwon,
            losses=nlost,
            flats=n - nwon - nlost,
            net_usd=_text(total),
            win_rate_pct=_text(Decimal(nwon) * 100 / n) if n else None,
            avg_net_usd=_text(total / n) if n else None,
            avg_win_usd=_text(gains / nwon) if nwon else None,
            avg_loss_usd=_text(lost / nlost) if nlost else None,
            payoff_ratio=_text(gains * nlost / (lost * nwon)) if nwon and nlost else None,
            profit_factor=_text(gains / lost) if nlost else None,
            max_loss_usd=_text(worst) if nlost else None,
            max_loss_to_avg_win=_text(worst * nwon / gains) if nwon and nlost else None,
            net_without_best_win_usd=_text(total - best) if nwon else None,
            median_win_hold_ms=_text(median(wins)) if nwon else None,
            median_loss_hold_ms=_text(median(losses)) if nlost else None,
        )


def behavior(frames, results, blocked, in_flight):
    """Classify outcomes against the permissions at dispatch, never the closing account.

    Counts are decisions, not independent market opportunities. A denied request
    or an unusable reply is never a decision to stand aside.
    """
    tally = dict(
        blocked=blocked,
        in_flight=int(bool(in_flight)),
        rejected=0,
        accepted=0,
        wait_entry_allowed=0,
        wait_entry_with_watch=0,
        wait_held=0,
        wait_flat_cancelable=0,
        wait_flat_restricted=0,
        opens_approved=0,
        invalid_plan_wait_with_close_allowed=0,
    )
    for result in results:
        if result["outcome"] not in ("APPROVED", "ACCEPTED"):
            tally["rejected"] += 1
            continue
        tally["accepted"] += 1
        held, actions = frames[result["command_id"]]
        if result["action"] == "OPEN":
            tally["opens_approved"] += 1
        if result["action"] != "WAIT":
            continue
        if held:
            tally["wait_held"] += 1
            if "CLOSE" in actions and result["notes"].get("plan_state") == "invalid":
                tally["invalid_plan_wait_with_close_allowed"] += 1
        elif "OPEN" in actions:
            tally["wait_entry_allowed"] += 1
            tally["wait_entry_with_watch"] += int(bool(result.get("watch")))
        elif "CANCEL" in actions:
            tally["wait_flat_cancelable"] += 1
        else:
            tally["wait_flat_restricted"] += 1
    return tally


def review(state, frames, results, blocked, in_flight, *, full_history=True):
    """Export only. The account also covers unfinished positions and paid fees.

    Session model costs have no assumed exchange rate and stay in budget.
    """
    a = state.account
    with localcontext(_REVIEW_CONTEXT):
        booked = a.cash - a.initial_cash
        observable = not a.qty or state.fresh("Mark")
        floating = a.unrealized(state.mark) if observable else None
        # A bounded decision export has no authority to present its subset as a
        # full trade history. Current account amounts are independent of this cut.
        opened = closed = None
        if full_history:
            opened = len({f["plan_id"] for f in state.fills} - {state.seed_plan})
            closed = closed_quality([r for r in state.rounds if r["plan_id"] != state.seed_plan])
        return dict(
            decisions=behavior(frames, results, blocked, in_flight),
            closed=closed,
            account=dict(
                seeded=bool(state.seed_plan),
                opened_plans_filled=opened,
                qty_btc=_text(a.qty),
                gross_realized_usd=_text(a.realized),
                fees_usd=_text(a.fees),
                funding_usd=_text(a.funding),
                booked_net_usd=_text(booked),
                unrealized_usd=_text(floating) if observable else None,
                trading_net_usd=_text(booked + floating) if observable else None,
                observed_max_drawdown_pct=_text(state.max_drawdown * 100),
            ),
        )
