"""Invalidate pre-outage execution evidence before the first overdue paper timer."""

from fly.market.sources.funding import HOUR
from fly.model import Event, check, integer


def handoff(state, reason, *, previous=None, interrupted=False, flattened=False, since=None):
    """One pending handoff, never a transcript. Do not lose an unanswered crash notice."""
    previous = previous or {}
    return dict(
        reason=reason,
        since=state.now if since is None else since,
        held=bool(state.account.qty),
        orders=len(state.live()),
        interrupted=bool(interrupted or previous.get("interrupted")),
        flattened=bool(flattened or previous.get("flattened")),
    )


def handoff_note(info, state):
    """The same cut already includes actual fills, open orders, entry thesis and stop."""
    if not info:
        return None
    reason = {
        "START": "账户启动",
        "RESTART": "停止后重新启动",
        "RESUME": "解除暂停",
        "PAUSE": "暂停开仓和加仓",
        "ENGINE": "引擎重启",
        "CRASH": "异常中断后恢复",
        "STALL": "行情处理停顿后恢复",
        "MODEL": "模型切换",
    }[info["reason"]]
    elapsed = max(0, state.now - info["since"]) // 1000
    details = [reason]
    if elapsed:
        details.append(f"暂停约{elapsed}秒" if info["reason"] == "RESUME" else f"距上次记录{elapsed}秒")
    if info["reason"] in ("ENGINE", "CRASH", "STALL"):
        details.append("离线期间不推定成交")
    if info["interrupted"]:
        details.append("中断时未确认的旧决策已作废")
    if state.account.qty:
        details.append(
            "仍有持仓，按现仓和止损复核原计划" if info["held"] else "已有成交，接管现仓并核对止损"
        )
    elif info["flattened"] or info["held"]:
        details.append("旧仓已平，当前空仓")
    else:
        details.append("当前空仓")
    active = len(state.live())
    if info["orders"] or active:
        details.append(f"活动委托{info['orders']}→{active}笔")
    if state.receipts:
        details.append("尚有待核验回执")
    return "恢复交接｜" + "，".join(details) + "。以本次账本和新盘口为准，勿重发旧指令。"


def _events(state, at, close=None):
    # step_group runs earlier timers *before* its input, and equal-time timers
    # after input. The earliest possible uncommitted millisecond must win.
    seq = state.seq
    # The pending operator confirmation references the last committed version.
    # Latch that exact target before gap cancellations advance its version.
    # All gaps are applied before timers drain, so no pre-restart quote can fill it.
    if close:
        seq += 1
        yield Event(f"recovery-close:{seq}", seq, at, "Control", close)
    for stream in ("Book", "Mark", "Trade"):
        seq += 1
        yield Event(f"recovery-gap:{seq}", seq, at, "Gap", dict(stream=stream, active=True))

    # Gaps revoke increases, timed orders and expiry conversions. Resting
    # position exits lose their queue priority and wait for fresh evidence.
    # An ordinary, pending reduce-only IOC is allowed to survive a transient
    # quote gap. Revoke it too on restart, even if its arrival is still ahead.
    # Program exit protection is a separate latched timer, never canceled here.
    for order in state.live():
        if (
            order.reduce_only
            and order.status == "PENDING"
            and order.execution == "IOC"
            and order.origin != "EXPIRY"
        ):
            seq += 1
            key = f"recovery-cancel:{seq}"
            yield Event(
                key,
                seq,
                at,
                "Command",
                dict(
                    command_id=key,
                    decision_id=key,
                    snapshot_id=f"recovery:{state.seq}",
                    account_version=state.version,
                    config_version=state.config_version,
                    valid_until_ms=at + 1,
                    action="CANCEL",
                    order_id=order.order_id,
                ),
            )


def commit_gap(store, feed, *, start_ms, stage, close=None):
    """Commit the break in evidence and the caller's checkpoint atomically.

    Call only with a cold market and restored original paper start time.
    The caller must discard the actor on any failure. Advance later timers
    after this boundary, before admitting any newly observed market data.
    """
    state = store.state
    check(state is not None and state.execution_version == 2, "RECOVERY_STATE_REQUIRED")
    at = integer(state.now + 1)
    check(integer(start_ms) > at, "LIVE_CLOCK_REVERSED")
    check(all(timer[0] >= at for timer in state.timers.values()), "OVERDUE_CHECKPOINT_TIMER")
    check(all(not venue.stamps for venue in feed.market.venues.values()), "COLD_MARKET_REQUIRED")
    for venue in feed.market.venues.values():
        # Socket bootstrap can include historical data. Do not accept even a
        # technically fresh quote from the blind interval as a new observation.
        venue.floor.update(dict.fromkeys(("book", "trade", "context", "oi"), start_ms))
    feed.print_gap = True

    # Include a rate still pending when the previous process died just after
    # an hour boundary. Recompute from the original start, so repeated crashes
    # never count the same missed settlement twice. No inferred fee or index.
    expected = start_ms // HOUR - feed.start // HOUR
    known = sum(feed.start < t <= start_ms and t % HOUR == 0 for t in feed.settlements)
    feed.diagnostics["unconfirmed_hours_at_resume"] = expected - known

    def checked_stage(after, records):
        check(
            after.book is None
            and {"Book", "Mark", "Trade"} <= after.gaps
            and len(after.fills) == len(state.fills)
            and all(
                order.status == "CANCEL_PENDING" or (
                    order.position_bound and order.reason == "QUEUE_PAUSED"
                    and order.status in ("RESTING", "PARTIAL")
                    and after.plan and order.plan_id == after.plan.plan_id
                    and after.account.qty * order.side < 0
                )
                for order in after.live()
            )
            and not any(after.orders[slot["order_id"]].reason == "QUEUE_PAUSED"
                        for slots in after.queues.values() for slot in slots),
            "UNSAFE_RECOVERY_GAP",
        )
        return stage(after, records)

    return store.apply_group(list(_events(state, at, close)), stage=checked_stage)
