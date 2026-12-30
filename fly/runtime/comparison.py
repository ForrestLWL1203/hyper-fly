"""Offline comparison of independent paper portfolios. Never feeds either model."""

from collections import Counter
from decimal import Decimal, localcontext
from pathlib import Path

from fly.decision.prompt import style_message
from fly.market.model import digest
from fly.model import check
from fly.precision import CONTEXT, ZERO, positive
from fly.store import Store
from fly.strategies import STRATEGIES
from .audit import audit


def _plain(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (tuple, list)):
        return [_plain(x) for x in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    return value


def _quality(rounds, observations):
    """Settled rounds only. Use ledger net including late funding corrections."""
    planned = net = gains = best = multiples = ZERO
    exceeded = samples = positive_peaks = 0
    giveback = peak_total = ZERO
    reasons = Counter()
    for row in rounds:
        risk = positive(row["risk_usd"])
        result = row["net"]
        planned += risk
        net += result
        multiples += result / risk
        exceeded += -result > risk
        gains += max(result, ZERO)
        best = max(best, result)
        reasons[row["reason"]] += 1
        peak = observations.get(row["plan_id"], {}).get("peak_exit_usd")
        if peak is not None:
            samples += 1
            if peak > 0:
                positive_peaks += 1
                peak_total += peak
                giveback += max(ZERO, peak - result)
    return dict(
        planned_risk_usd=planned,
        net_per_planned_usd=net / planned if planned else None,
        mean_round_r=multiples / len(rounds) if rounds else None,
        actual_loss_over_budget=exceeded,
        largest_win_share_pct=100 * best / gains if gains else None,
        closed_by_reason=dict(reasons),
        liquidations=reasons["LIQUIDATION"],
        quoted_rounds=samples,
        profitable_exit_peaks=positive_peaks,
        exit_giveback_usd=giveback if peak_total else None,
        exit_giveback_pct=100 * giveback / peak_total if peak_total else None,
    )


def _read(out, name, fx):
    path = out / "paper.sqlite"
    check(path.is_file() and not path.is_symlink() and not out.is_symlink(), "NO_SESSION")
    bill = out / "costs.sqlite"
    check(not bill.is_symlink(), "INVALID_BUDGET")
    # Run once after collection or on explicit request, never per market tick.
    result = audit(out, db=bill if bill.is_file() else None, cny_per_usd=fx)
    with Store(path, readonly=True) as store:
        state, cp = store.state, store.decision_checkpoint()
        rt = cp["runtime"]
        init = next(store.history())[0]
        check(
            store.last_batch == result["through_batch"] and state.now == result["through_ms"],
            "ACCOUNT_MOVED",
        )
        check(
            state.config.strategy == name == rt["trader"] == init.payload.get("strategy"),
            "STRATEGY_MISMATCH",
        )
        closed = result["review"]["closed"] | _quality(state.rounds, cp["rounds"])
        decision = result["review"]["decisions"]
        rejects = Counter()
        rested = set()
        for rec in store.records():
            if rec["kind"] == "REJECTED":
                rejects[rec["reason"]] += 1
            elif rec["kind"] == "RESTING":
                rested.add(rec["order_id"])
        limit_orders = [
            o for o in state.orders.values() if o.order_id in rested and o.origin in ("AI", "REPLACE")
        ]
        decision.update(
            program_rejected=sum(rejects.values()),
            rejection_reasons=dict(rejects),
            resting_unfilled_ended=sum(not o.filled and not o.active for o in limit_orders),
            resting_unfilled_active=sum(not o.filled and o.active for o in limit_orders),
            resting_partial=sum(ZERO < o.filled < o.qty for o in limit_orders),
        )
        providers = sorted({x["provider"] for x in result["timeline"] if "command_id" in x})
        inputs = {
            k: v
            for k, v in init.payload.items()
            if k
            not in (
                "strategy",
                "first_multiple",
                "exposure_target",
                "exposure_hard",
                "risk_target",
                "adverse_limit",
            )
        }
        cfg = state.config
        return dict(
            status="ok",
            replay_verified=True,
            start_ms=init.recv_ms,
            through_ms=state.now,
            model=cp["model"],
            providers=providers,
            binding={k: v for k, v in rt["binding"].items() if k != "budget_id"},
            common_config=digest(inputs),
            market_policy=digest(rt["policy"]),
            market_cursor=cp["cursor"],
            wake_policy=digest(cp["scheduler"]["policy"]),
            templates_used=len({x["template"] for x in result["timeline"] if "command_id" in x}),
            styles_used=len({x["style"] for x in result["timeline"] if "command_id" in x}),
            style_hash=digest(style_message(cp["style"], None)[0]),
            config_version=state.config_version,
            limits=dict(
                first=cfg.first_multiple,
                target=cfg.exposure_target,
                hard=cfg.exposure_hard,
                risk_fraction=cfg.risk_target["value"],
                adverse_intents=cfg.adverse_limit,
            ),
            decisions=decision,
            closed=closed,
            account=result["review"]["account"],
            equity_usd=result["equity_usd"],
            model_costs=result["budget"],
            review_costs=result["review_budget"],
            after_costs=result["combined"],
            in_flight=result["in_flight"],
            restarts=rt["restarts"],
        )


def compare(root, *, cny_per_usd=None):
    """Audit each side in isolation. Missing evidence never turns into zero PnL."""
    if cny_per_usd is not None:
        positive(cny_per_usd, "INVALID_FX")
    with localcontext(CONTEXT):
        accounts = {}
        for name in STRATEGIES:
            try:
                accounts[name] = _read(Path(root) / name, name, cny_per_usd)
            except Exception as exc:
                # Independent quarantine. Never include credentials or raw SQL in the report.
                accounts[name] = dict(status="unavailable", error=type(exc).__name__)
        left, right = accounts.values()
        warnings = []
        if any(side["status"] != "ok" for side in accounts.values()):
            warnings.append("INCOMPLETE_PAIR")
        else:
            for field in (
                "start_ms",
                "through_ms",
                "model",
                "providers",
                "binding",
                "common_config",
                "market_policy",
                "market_cursor",
                "wake_policy",
                "restarts",
            ):
                if left[field] != right[field]:
                    warnings.append("MISMATCH_" + field.upper())
            for name, side in accounts.items():
                if side["in_flight"]:
                    warnings.append(name + ":IN_FLIGHT")
                if not side["closed"]["rounds"]:
                    warnings.append(name + ":NO_CLOSED_ROUNDS")
                if side["closed"]["uncertain_rounds"]:
                    warnings.append(name + ":UNCERTAIN_ROUNDS")
                if side["after_costs"]["reason"]:
                    warnings.append(name + ":" + side["after_costs"]["reason"])
                if side["model_costs"]["mode"] == "mixed":
                    warnings.append(name + ":MIXED_MODEL_MODE")
                if side["model"] == "mock":
                    warnings.append(name + ":MOCK")
        return _plain(dict(scope="independent_paper_profiles", accounts=accounts, warnings=warnings))
