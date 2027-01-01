"""Replace a stopped paper trader inside one verified journal transaction."""

from pathlib import Path

from fly.decision.context import Cut, Texts
from fly.decision.recorder import Recorder
from fly.market.reviews import Watch
from fly.model import STRATEGY_FIELDS, Event, check, integer
from fly.store import Store
from fly.strategies import STRATEGIES, payload
from fly.wake import WakePolicy, WakeScheduler
from .continuation import texts_digest, upgrade_seed
from .exit_observations import ExitTracker
from .risk_settings import risk_preset


def _checkpoint(cp, event, batch):
    """Keep account history and global safety locks. Drop all trading authority."""
    rt = cp["runtime"]
    previous = event.payload["previous"]
    target = event.payload["preset"]["strategy"]
    at = event.recv_ms
    # Only an activated Root Prompt and its own rollback survive a switch.
    # There is at most one inactive profile while the other lives in cp["style"].
    saved = rt.get("strategy_state", {}).get("inactive", {})
    texts = Texts.read(trader=target, saved_style=saved.get(target, {}).get("style"))
    texts = upgrade_seed(texts, target, saved.get(target, {}))
    retired = dict(style=cp["style"], rollback=rt.get("review", {}).get("rollback"))
    rt.update(
        strategy_state=dict(since_ms=at, inactive={previous: retired}),
        trader=target,
        texts=texts_digest(texts),
        control_epoch=rt.get("control_epoch", 0) + 1,
        review=dict(processed_end_ms=at, rollback=saved.get(target, {}).get("rollback")),
        observations={},
        starting=False,
        deferred=False,
        closing=True,
    )
    rt.pop("stop_flattened", None)
    rt.pop("handoff", None)
    rt.pop("paused_since", None)
    if "plan_clock" in rt:
        # Only the shared evidence mode survives. No old questions or trade receipts.
        clock = rt["plan_clock"]
        rt["plan_clock"] = {"wave_mode": clock["wave_mode"]} if "wave_mode" in clock else {}
    # The last acknowledged batch is the one immediately *before* the
    # StrategyChanged event. Its notice persists until a fresh decision
    # acknowledges it, even across a crash or an unanswered prompt.
    recorder = Recorder(None, texts=texts, session=cp["recorder"]["session"])
    recorder.previous = Cut(batch=batch - 1, market=cp["cursor"])
    scheduler = WakeScheduler(WakePolicy.parse(cp["scheduler"]["policy"]))
    watch = Watch()
    watch.replace({"conditions": []}, cp["cursor"])
    cp.pop("entry_reference", None)
    cp.pop("idle_extended", None)
    cp.pop("idle_pending", None)
    cp.update(
        now=at,
        style=texts.style,
        recorder=recorder.to_dict(),
        scheduler=scheduler.to_dict(),
        watch=watch.to_dict(),
        attempt=0,
        alarm=None,
    )
    log = dict(strategy_changed=dict(at_ms=at, **event.payload))
    ExitTracker().interrupt(rt.pop("exit_pending", ()), log, at)
    return cp, log


def switch_strategy(root: Path, strategy: str, *, now: int, paused: bool) -> int:
    """Commit one switch after the writer has stopped. Return the ledger timestamp.

    A restart needs its usual recovery millisecond between this cut and the
    actor start. There is no model, market, or worker in this transaction.
    """
    check(type(paused) is bool, "INVALID_SWITCH")
    integer(now)
    check(strategy in STRATEGIES, "INVALID_STRATEGY")
    path = Path(root) / "paper.sqlite"
    check(path.is_file() and not path.is_symlink() and path.stat().st_size, "NO_LIVE_SESSION")
    with Store(path, compact=True) as store:
        state = store.state
        check(store.session_mode and state is not None, "NO_LIVE_SESSION")
        cp = store.decision_checkpoint()
        rt = cp.get("runtime", {})
        check(cp.get("sources") == "live" and cp["now"] == state.now, "NO_LIVE_SESSION")
        check(not rt.get("plan_clock", {}).get("baseline"), "BASELINE_LOCKED")
        check(not cp["in_flight"], "STRATEGY_REQUEST_IN_FLIGHT")
        previous = state.config.strategy
        check(previous and previous == rt.get("trader"), "STRATEGY_MISMATCH")
        check(
            not (state.account.qty or state.live() or state.plan or state.receipts or state.frozen),
            "STRATEGY_REQUIRES_SETTLED_ACCOUNT",
        )
        # Crash after COMMIT, before acknowledging the external intent.
        if previous == strategy:
            check(state.mode == ("PAUSED" if paused else "STOPPED"), "STRATEGY_MODE_MISMATCH")
            return state.now
        check(state.mode == "STOPPED", "STRATEGY_REQUIRES_STOPPED")
        # Read after the previous actor has exited. A malformed preference
        # must fail closed rather than silently falling back to larger limits.
        from .preferences import read_preferences

        values = read_preferences(root).profiles.get(strategy)
        if values is None:
            # Match the Dashboard's fallback for an account created with
            # custom initial limits before the settings page existed.
            initial = next(store.history())[0].payload
            if initial.get("strategy") == strategy:
                values = dict(
                    first_multiple=initial["first_multiple"],
                    exposure_multiple=initial["exposure_target"],
                    risk_fraction=initial["risk_target"]["value"],
                )
        defaults = payload(strategy) if values is None else risk_preset(strategy, values)
        at = integer(max(now, state.now + 1))
        seq = state.seq + 1
        event = Event(
            f"strategy:{seq}",
            seq,
            at,
            "StrategyChanged",
            dict(
                previous=previous,
                preset={key: defaults[key] for key in STRATEGY_FIELDS},
                paused=paused,
                flattened=rt.get("stop_flattened", False),
            ),
        )

        def stage(changed, records):
            check(changed.config.strategy == strategy, "STRATEGY_MISMATCH")
            return _checkpoint(cp, event, store.last_batch)

        store.apply_group([event], stage=stage)
        return at
