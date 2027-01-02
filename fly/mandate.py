"""Reducer hooks for the lifetime of one explicitly admitted proposal.1."""
from .market.candles import WINDOW_MS
from .model import check, integer
from .precision import decimal


TIMERS = ("MANDATE_BAR", "MANDATE_HORIZON", "MANDATE_EXIT", "MANDATE_ADD", "MANDATE_GAP")


def _boundary(r, reason, *, invalid=True, **facts):
    plan = r.s.plan
    decision = plan.mandate["proposal"]["id"]
    r.record("MANDATE_BOUNDARY", plan_id=plan.plan_id, decision_id=decision, reason=reason, **facts)
    r.freeze_plan(dict(plan_state="invalid" if invalid else "unknown", command_id=decision))


def revision(r, plan):
    """Link effective changes, never a preview or a partial fill, to the parent."""
    if not plan.mandate:
        return {}
    m = plan.mandate
    previous = m["revision"]
    m["revision"] = previous + 1
    return dict(proposal_id=m["proposal"]["id"], revision=m["revision"],
                parent_revision=previous, evidence_seq=r.s.seq)


def accepted(r, command_id):
    s, plan = r.s, r.s.plan
    m = plan.mandate
    r.record("MANDATE_ACCEPTED", command_id=command_id, plan_id=plan.plan_id,
             decision_id=m["proposal"]["id"], seal=m["seal"], revision=m["revision"],
             parent_revision=None, evidence_seq=s.seq, evidence_ms=m["context"]["now"])
    rule = m["conditions"]["invalidation"]
    if rule["metric"] == "CLOSE":
        width = WINDOW_MS[rule["tf"]]
        end = (s.now // width + 1) * width
        m["close_ms"] = end
        f = m["context"]
        stamp = m["trade_stamp"]
        if (stamp["status"] == "ok" and end - width <= s.trade_ms == stamp["exchange_ms"]
                and f["last_trade"]):
            m["close_px"] = f["last_trade"]
        r.schedule("MANDATE_BAR", plan.plan_id, end)


def first_fill(r):
    plan = r.s.plan
    until = integer(plan.started_ms + plan.mandate["proposal"]["horizon_min"] * 60_000)
    plan.mandate["horizon_ms"] = until
    # Market facts win ties. An agreed exit preempts a pending add arrival,
    # whereas a review should see any final fill first.
    kind = "MANDATE_EXIT" if plan.mandate["proposal"]["on_horizon"] == "EXIT" else "MANDATE_HORIZON"
    r.schedule(kind, plan.plan_id, until)


def _bar(r):
    """Finalize the last sequenced HL print belonging to this UTC bar."""
    s, plan = r.s, r.s.plan
    m = plan.mandate
    rule = m["conditions"]["invalidation"]
    end = m["close_ms"]
    close = m.pop("close_px", None)
    if close is None:
        _boundary(r, "CLOSE_UNAVAILABLE", invalid=False, end_ms=end)
    elif plan.side * (decimal(close) - decimal(rule["value"])) <= 0:
        _boundary(r, "CLOSE", px=close, end_ms=end)
    else:
        m["close_ms"] += WINDOW_MS[rule["tf"]]
        r.schedule("MANDATE_BAR", plan.plan_id, m["close_ms"])


def trade(r, px):
    """A print at the cut belongs to the next bar, never to both."""
    s, plan = r.s, r.s.plan
    m = plan.mandate
    if "close_ms" not in m or plan.exit_reason or plan.validity != "valid":
        return
    if s.trade_ms >= m["close_ms"]:
        _bar(r)
        if plan.validity != "valid":
            return
    width = WINDOW_MS[m["conditions"]["invalidation"]["tf"]]
    start = m["close_ms"] - width
    if s.trade_ms < start:
        # For a working order or position the guard still runs at the UTC
        # cut. A fresh, in-order tail print can revoke but never restore it.
        # Never use that print to seed the next bar.
        rule = m["conditions"]["invalidation"]
        if (not rule.get("sequenced_close") or s.trade_ms < start - width
                or s.now - s.trade_ms > s.config.stale_ms):
            _boundary(r, "LATE_CLOSE", invalid=False, trade_ms=s.trade_ms)
        elif plan.side * (px - decimal(rule["value"])) <= 0:
            _boundary(r, "CLOSE", px=format(px, "f"), end_ms=start)
    else:
        m["close_px"] = format(px, "f")


def guard(r):
    s, plan = r.s, r.s.plan
    if plan.exit_reason or plan.validity != "valid":
        s.timers.pop("MANDATE_BAR/" + plan.plan_id, None)
        return
    rule = plan.mandate["conditions"]["invalidation"]
    if rule["metric"] == "MARK" and s.fresh("Mark") and plan.side * (s.mark - decimal(rule["value"])) <= 0:
        _boundary(r, "MARK", px=s.mark, mark_ms=s.mark_ms)


def timer(r, kind, owner):
    s, plan = r.s, r.s.plan
    check(plan and plan.mandate and plan.plan_id == owner, "ORPHAN_MANDATE_TIMER")
    if kind == "MANDATE_GAP":
        _boundary(r, "RECONNECT_TIMEOUT", invalid=False)
    elif kind == "MANDATE_BAR":
        m = plan.mandate
        rule = m["conditions"]["invalidation"]
        if (rule.get("sequenced_close") and m["close_ms"] == s.now
                and plan.started_ms is None and not s.account.qty
                and any(o.awaiting_trigger and not o.trigger_step
                        and o.trigger.get("close_tf") == rule["tf"] for o in s.live())):
            # Nothing can enter until the first print of the next bar.
            # Let that same print seal both rules, even if the final tick
            # crosses the local clock boundary in transit. Never stretch TTL.
            r.schedule("MANDATE_BAR", owner, s.now + s.config.stale_ms)
            return
        _bar(r)
    elif kind in ("MANDATE_HORIZON", "MANDATE_EXIT") and s.account.qty and not plan.exit_reason:
        m = plan.mandate
        leaving = m["proposal"]["on_horizon"] == "EXIT"
        r.record("MANDATE_EXIT_DUE" if leaving else "MANDATE_REVIEW_DUE",
                 decision_id=m["proposal"]["id"], plan_id=owner, qty=s.account.qty)
        if leaving:
            plan.exit_reason = "HORIZON"
        m["horizon_due"] = True
        r.dirty = True
    # MANDATE_ADD just brings guard() forward to the expiry of a trend leg.


def ended(r):
    s, plan = r.s, r.s.plan
    m = plan.mandate
    for kind in TIMERS:
        s.timers.pop(kind + "/" + plan.plan_id, None)
    r.record("MANDATE_ENDED", plan_id=plan.plan_id, decision_id=m["proposal"]["id"],
             revision=m["revision"], entry_reason=m.get("entry_reason"),
             reason=plan.exit_reason or m["revoked"] or ("COMPLETE" if plan.started_ms is not None else "NO_FILL"),
             filled=plan.started_ms is not None)


def check_owner(s):
    """Pending orders and a live position must retain one owner on recovery."""
    plan = s.plan
    m = plan.mandate
    p, f = m["proposal"], m["context"]
    retry = f["retry"]
    previous = f["retry_plan_id"] if retry and retry["direction"] == p["direction"] else None
    check(s.execution_version == 2 and plan.position_policy == 11
          and f["schema"] == "proposal.1" and f["plan_version"] == 1
          and p["id"] == f["id"] and plan.plan_id == (previous or p["id"])
          and plan.leverage == p["leverage"] and p["direction"] == ("LONG" if plan.side > 0 else "SHORT")
          and plan.side * (plan.stop - decimal(p["stop_mark_px"])) >= 0
          and len(set(m["add_ids"])) == len(m["add_ids"]) <= len(p["adds"]),
          "INVALID_MANDATE_OWNER")
