"""Restore committed paper decisions without deserializing any authorization or request."""

from dataclasses import asdict
from uuid import uuid4

from fly import diagnostics
from fly.market.model import Policy, digest
from fly.market.paper import _observe
from fly.model import check, integer, same_initial
from fly.wake import WakePolicy
from .recovery import commit_gap, handoff


# Pin known unreviewed predecessors followed by the target seed. A template
# edit alone must never replace durable account memory on restart.
_INTRADAY_SEEDS = {
    "aggressive": (
        "032f2020824da44dbca08485bbc4630c35be66162ba36cfc1fd858f3989cfebc",
        "b7eb225a401ef42de34cfa2665231003b0898e257d5305c698ab06ba21647836",
        "0a80642a9991f7dedc333f99ac2731f703c9ff4bbe69e7cedb7f64a1c95fe587",
        "80bdd668361525523785b3ebceeee01102fa99d7b483d0736edaa2ceab6826c7",
    ),
    "conservative": (
        "bfa42ff4e0a02d574c650ce5cd2b5c65438e2baaafaabe9c771bc7479504cded",
        "f092aa1d6069f8e8b34dc927526ea9968ca625baa88826f77b3c39144e4f1999",
        "2a002b0d36b778a8fa45030f12b3e370a892d1dfb359e11d1af1762ba862a413",
    ),
}


def upgrade_seed(texts, trader, review):
    if (trader not in _INTRADAY_SEEDS or review.get("rollback")
            or review.get("end_ms") is not None):
        return texts
    *previous, current = _INTRADAY_SEEDS[trader]
    if digest(texts.style) not in previous:
        return texts
    from fly.decision.context import Texts

    candidate = Texts.read(trader=trader)
    return candidate if digest(candidate.style) == current else texts


def checkpoint(store, *, resume, start_ms, payload, model, binding, allow_mock):
    """Check input continuity before the first recovery write, including legacy dry runs."""
    if not resume:
        check(store.state is None, "FRESH_SESSION_REQUIRED")
        return None
    check(store.compact and store.session_mode and store.state is not None, "NO_LIVE_SESSION")
    cp = store.decision_checkpoint()
    check(cp.get("sources") == "live" and "runtime" in cp, "NO_LIVE_SESSION")
    rt = cp["runtime"]
    check(
        integer(start_ms) > cp["now"] + 1 and start_ms > rt.get("resumed_ms", 0), "LIVE_CLOCK_REVERSED"
    )
    initial = next(store.history())[0]
    check(initial.kind == "Init" and same_initial(initial.payload, payload), "INIT_MISMATCH")
    saved = rt.get("binding", {})
    if saved.get("budget_id"):
        check(saved["budget_id"] == binding.get("budget_id"), "BUDGET_IDENTITY_MISMATCH")
    if cp["model"] != "mock" and model == "mock":
        check(allow_mock, "EXPLICIT_MOCK_REQUIRED")
    previous = cp["recorder"]["previous"]
    check(
        previous["market"] <= cp["cursor"] and previous["batch"] <= store.last_batch,
        "INVALID_RECORDER_CURSOR",
    )
    return cp


def settings(cp, policy, wake_policy):
    if cp is None:
        return policy or Policy(), wake_policy or WakePolicy(), uuid4().hex
    previous_market = Policy.parse(cp["runtime"].get("policy", {}))
    previous_wake = WakePolicy.parse(cp["scheduler"]["policy"])
    check(policy is None or policy == previous_market, "MARKET_POLICY_CHANGED")
    check(wake_policy is None or wake_policy == previous_wake, "WAKE_POLICY_CHANGED")
    return previous_market, previous_wake, cp["recorder"]["session"]


def interrupted(actor, old, now):
    """The previous process may have sent, received or even paid for this call.

    Its ticket was process-local. No guessed refund, fabricated choice or read acknowledgement.
    """
    actor.recorder.resolve(
        old["snapshot_ms"],
        dict(command_id=old["command_id"], action="REPLY"),
        {},
        False,
        batch=actor.store.last_batch,
        precheck="INTERRUPTED",
    )
    return dict(
        old,
        action=None,
        outcome="REJECTED",
        reason="INTERRUPTED",
        actual=None,
        usage=None,
        response_ms=None,
        delay_ms=now - old["snapshot_ms"],
        billing_status="NO_RECEIPT",
    )


def signature(actor):
    return dict(
        model=actor.model,
        trader=actor.trader,
        model_name=actor.binding.get("model_name"),
        thinking=actor.binding.get("thinking"),
        currency=actor.binding.get("currency"),
        texts=actor.text_digest,
    )


def restore_boundary(actor, cp, start_ms, *, stalled=False, recovery_close=None):
    """Commit outage and interrupted decision once, then wait for fresh HL data."""
    rt = cp["runtime"]
    prior = rt.get("binding", {})
    prior_signature = dict(
        model=cp["model"],
        trader=rt.get("trader", "proactive"),
        model_name=prior.get("model_name"),
        thinking=prior.get("thinking"),
        currency=prior.get("currency"),
        texts=rt.get("texts", actor.text_digest),
    )
    changed = prior_signature != signature(actor) or cp["style"] != actor.recorder.texts.style
    actor.resumed_ms = start_ms
    actor.restarts = rt.get("restarts", 0) + int(not stalled)
    actor.stalls = rt.get("stalls", 0) + int(stalled)
    actor.revision = rt.get("revision", 0)
    actor.starting = False
    actor.deferred = True
    actor._resume_reason = "HANDOVER" if changed else "RECOVERY"
    # A timer from the old process must never dispatch before the reconnect.
    # Never inherit a legacy daily budget pause. Billing records and
    # unconfirmed reservations stay in the separate, identity-pinned ledger.
    actor.alarm = None
    actor.paused_until = 0
    actor.cooldown.interrupt()
    # commit_gap bypasses Watch.evaluate. As on a feed gap, a new quote
    # cannot confirm a path that began before observations stopped.
    if actor.scheduler.idle_wait:
        # Recovery will ask once on a fresh snapshot. Neither a queued touch
        # nor the first post-reconnect quote can answer a pre-outage watch.
        actor.watch.replace({"conditions": []}, actor.feed.cursor)
        actor.scheduler.disarm()
    else:
        actor.watch.steps.clear()
    # A strategy switch has a separate journal notice which includes the new
    # identity and whether the previous position was flattened.
    if rt.get("strategy_state", {}).get("since_ms") == cp["now"]:
        actor.handoff = None
    else:
        if stalled:
            reason = "STALL"
        elif actor.state.mode == "STOPPED":
            reason = "RESTART" if cp["index"] or rt.get("stop_flattened") else "START"
        elif not rt.get("closing"):
            reason = "CRASH"
        else:
            reason = "ENGINE"
        actor.handoff = handoff(
            actor.state,
            reason,
            previous=rt.get("handoff"),
            interrupted=actor.orphan is not None,
            flattened=rt.get("stop_flattened", False),
        )

    if recovery_close:
        from fly.engine import manual_matches
        from fly.model import validate_manual

        validate_manual(recovery_close)
        if (
            recovery_close["action"] != "MANUAL_CLOSE"
            or (actor.manual and actor.manual["request"] == recovery_close)
            or not manual_matches(actor.state, recovery_close)
        ):
            recovery_close = None

    def stage(state, records):
        before, actor.state = actor.state, state
        if recovery_close:
            check(state.plan and state.plan.exit_reason == "MANUAL", "MANUAL_NOT_COMMITTED")
            actor.manual = dict(action="close", request=recovery_close, status="PENDING")
            actor.control_pending = "close"
        _observe(actor.rounds, before, state, records)
        log = dict(
            transition=dict(
                kind="STALL" if stalled else "RESUME",
                previous=prior_signature,
                current=signature(actor),
                changed=changed,
                from_ms=before.now,
                at_ms=start_ms,
                revision=actor.revision,
                prior_closed=rt.get("closing", False),
            )
        )
        if rt.get("news") is not None or cp["recorder"]["previous"]["news"]:
            log["retired_news"] = actor.legacy_news
        actor.log = log
        actor._update_cooldown(state, records)
        actor.exit_tracker.interrupt(rt.get("exit_pending", ()), log, start_ms)
        if actor.orphan:
            log["result"] = interrupted(actor, actor.orphan, start_ms)
            actor.orphan = None
        if actor.plan_run:
            actor.plan_run.reset()
            actor.scheduler.disarm()
            actor.watch.replace({"conditions": []}, actor.feed.cursor)
            actor.plan_run.clock.observe(before, state, records, actor.rounds, [], actor.market, log)
            if actor.plan_run.clock.freeze_at is not None:
                actor.plan_run.clock.freeze_at = state.now + 1
            return actor._checkpoint(), log
        request = actor.scheduler.observe(state, records, market=actor.market)
        if request:
            actor._remember(request)
            log["deferred"] = request
        return actor._checkpoint(), log

    orphan = actor.orphan
    commit_gap(actor.store, actor.feed, start_ms=start_ms, stage=stage, close=recovery_close)
    diagnostics.emit(
        "LIVE_STALL" if stalled else "LIVE_RESUMED",
        "WARNING" if stalled else "INFO",
        time_ms=start_ms,
        batch=actor.store.last_batch,
        model=actor.model,
        qty=actor.state.account.qty,
        cursor=actor.feed.cursor,
        in_flight=bool(orphan),
        delay_ms=start_ms - cp["now"],
        reason=actor._resume_reason,
    )
    # One real step drains elapsed paper timers using the already invalidated
    # evidence. The model never visits fictional clocks.
    actor._group.append("resume", "Clock", {})


def runtime_state(actor):
    return dict(
        version=2,
        starting=actor.starting,
        deferred=actor.deferred,
        closing=actor.closing,
        paused_until=actor.paused_until or None,
        policy=asdict(actor.market.policy),
        binding=actor.binding,
        trader=actor.trader,
        texts=actor.text_digest,
        revision=actor.revision,
        restarts=actor.restarts,
        stalls=actor.stalls,
        resumed_ms=actor.resumed_ms,
        news=None,
        legacy_news=actor.legacy_news,
        review=actor.review,
    )


def texts_digest(texts):
    return digest(asdict(texts))
