"""Sample flat decisions against observed HL marks, without simulating entries."""

from collections import Counter
from decimal import localcontext
from heapq import heappop, heappush

from fly.market.reviews import WATCH_CHECKS
from fly.precision import CONTEXT
from .proposals import supplement


_HORIZONS = {"after_15m_bps": 900_000, "after_1h_bps": 3_600_000}
INTRADAY_LINES = ("短线结构 ", "短线成交 ", "触价核对 ", "已收ATR14美元 5m/15m/1h=")
_CONTEXT_LINES = (
    "收盘", "已收背景 ", "小时路径", "持有波幅USD ", "滚动1h成交", "OI ", "执行与风控",
    "前5档", "已收量价 ", "60s", "成交缺", *INTRADAY_LINES,
)


def _bps(first, last):
    with localcontext(CONTEXT):
        return round((last - first) * 10_000 / first, 2)


def _watch_sample(watch):
    """Keep at most two complete conditions. Missing history differs from no watch."""
    if watch is None:
        return None
    sample = []
    for item in watch[:2]:
        if not isinstance(item, dict) or not {"metric", "operator", "value"} <= item.keys():
            return None
        hint = f"{item.get('venue', 'hl')}.{item['metric']}{item['operator']}{item['value']}"
        if item.get("then"):
            hint += "→" + "→".join(item["then"])
        if item.get("direction") in ("LONG", "SHORT"):
            hint += " " + item["direction"]
        if isinstance(item.get("check"), str) and item["check"] in WATCH_CHECKS:
            hint += " " + item["check"]
        sample.append(hint)
    return sample


def _examples(rows):
    """Select by hindsight for contrast. Overlapping waits are not independent trials."""
    if not rows:
        return []
    selected = {}

    def keep(row):
        selected[row["command_id"]] = row

    # Reserve the recency slot for a real recheck. A later scheduled WAIT
    # can carry an entirely different watch and says nothing about this hit.
    recheck = next((r for r in reversed(rows) if r.get("triggered_by")), None)
    if recheck:
        keep(recheck)
    declined = next((r for r in reversed(rows) if "declined" in r), None)
    if declined:
        keep(declined)
    # Select contrasts on one horizon. A short-lived spike must not supply a
    # missing sign or a "quiet" example when hourly evidence is available.
    field = "after_1h_bps" if any(r["after_1h_bps"] is not None for r in rows) else "after_15m_bps"
    hits = [r for r in rows if r.get("triggered_by")]
    if len(hits) > 1:
        # Contrast actual rechecks, not the adjacent, earlier reservation.
        for horizon in ("after_1h_bps", "after_15m_bps"):
            measured_hits = [r for r in hits if r[horizon] is not None]
            if measured_hits:
                keep(max(measured_hits, key=lambda r: abs(r[horizon])))
                break
        if len(selected) < 2:
            keep(hits[-2])
    measured = [r for r in rows if r[field] is not None]
    if measured:
        for negative in (False, True):
            group = [r for r in measured if r[field] and r[field].is_signed() == negative]
            if group:
                keep(max(group, key=lambda r: r[field].copy_abs()))
        keep(min(measured, key=lambda r: r[field].copy_abs()))
    else:
        # On short or interrupted runs, contrast the first and last decisions
        # without assigning either a direction.
        keep(rows[0])
    if not recheck:
        keep(rows[-1])
    examples = list(selected.values())
    if field == "after_1h_bps":
        # The largest distinct 15m move may have reversed by 1h. Put it
        # in the first pair the review tries to fit, behind any real recheck.
        short = max(
            (r for r in rows if r["after_15m_bps"] and r["command_id"] not in selected),
            key=lambda r: r["after_15m_bps"].copy_abs(),
            default=None,
        )
        if short:
            examples.insert(2 if len(hits) > 1 else 1, short)
    return examples


class OpportunityProbe:
    """Keep one current mark and two deadlines per prospective entry snapshot."""

    def __init__(self, start_ms, end_ms):
        self.end = end_ms
        self._due, self._samples = [], {}
        self._price = self._stamp = None
        self._through = self._expiry = start_ms
        self._market = dict(
            first_ms=None,
            last_ms=None,
            first=None,
            last=None,
            low=None,
            high=None,
            covered_ms=0,
            segments=0,
        )

    def _advance(self, until):
        """Close [through, until) using only the mark already visible on that interval."""
        stop = min(until, self._expiry)
        self._market["covered_ms"] += max(0, stop - self._through)
        self._through = until
        while self._due and self._due[0][0] < stop:
            _, cid, field = heappop(self._due)
            sample = self._samples[cid]
            # Even a very long freshness policy cannot turn the dispatch mark
            # itself into evidence of zero movement at a later horizon.
            if self._stamp > sample["issued_ms"]:
                sample[field] = _bps(sample["mark"], self._price)

    def observe(self, state, group, dispatched=None):
        now = state.now
        if not self._through <= now < self.end:
            return
        self._advance(now)
        fresh = state.fresh("Mark")
        # A gap followed by a recovery in the same group still ends the old path.
        if (
            not fresh
            or now > self._expiry
            or any(
                e.kind == "Gap" and e.payload["active"] and e.payload["stream"] == "Mark" for e in group
            )
        ):
            self._due.clear()
            self._price = None
        if not fresh:
            self._expiry = now
            return

        price, market = state.mark, self._market
        if self._price is None:
            market["segments"] += 1
        if market["first"] is None:
            market.update(first_ms=now, first=price, low=price, high=price)
        if self._stamp != state.mark_ms or self._price != price:
            market.update(
                last_ms=now,
                last=price,
                low=min(market["low"], price),
                high=max(market["high"], price),
            )
        self._price, self._stamp = price, state.mark_ms
        # State.fresh includes the last millisecond. A new mark at the exact
        # stale timer supersedes the old one before timers drain.
        self._expiry = state.mark_ms + state.config.stale_ms + 1
        self._advance(now + 1)

        if (
            dispatched
            and not dispatched["held"]
            and not state.account.qty
            and not state.plan
            and "OPEN" in dispatched["actions"]
        ):
            cid = dispatched["command_id"]
            self._samples[cid] = dict(issued_ms=now, mark=price, after_15m_bps=None, after_1h_bps=None)
            for field, delay in _HORIZONS.items():
                if now + delay < self.end:
                    heappush(self._due, (now + delay, cid, field))

    def _maker_misses(self, rows, orders, rested):
        """Include only finished, actually resting entries with no fill anywhere on the plan."""
        # A cancel/reprice, a split entry or an expiry IOC can still have opened the trade.
        used = {o.plan_id for o in orders.values() if o.active or o.filled}
        by_plan = {}
        for order in orders.values():
            if (
                order.order_id in rested
                and order.action == "OPEN"
                and order.plan_id not in used
                and order.origin in ("AI", "REPLACE")
            ):
                by_plan[order.plan_id] = order
        if not by_plan:
            return {}
        result = {}
        # Group by the last resting order per missed plan. A reprice changing
        # time-in-force must not turn a single missed entry into two misses.
        for kind in ("ALO", "GTC"):
            missed = [o for o in by_plan.values() if o.execution == kind]
            if not missed:
                continue
            last = max(missed, key=lambda o: (o.accepted_ms, o.accepted_seq))
            result[f"unfilled_{kind.lower()}_plans"] = len(missed)
            result[f"last_unfilled_{kind.lower()}"] = self._miss_example(last, rows)
        return result

    def _miss_example(self, last, rows):
        cid = last.decision_id
        example = dict(
            decision=cid[:12],
            side="BUY" if last.side > 0 else "SELL",
            limit_px=last.limit_px,
            rested_ms=last.accepted_ms,
            reason=last.reason,
        )
        row = next((r for r in reversed(rows) if r.get("proposal_id", r["command_id"]) == cid), None)
        if row:
            example["why"] = (row.get("notes") or {}).get("why")
            cid = row["command_id"]
        example.update(self._samples.get(cid, {}))
        return example

    def finish(self, rows, *, orders=None, rested=None):
        market = dict(self._market, change_bps=None)
        if market["segments"] == 1 and market["first_ms"] < market["last_ms"]:
            market["change_bps"] = _bps(market["first"], market["last"])
        summary = dict(
            wait_entry_allowed=0,
            wait_entry_with_watch=0,
            wait_flat_cancelable=0,
            wait_flat_restricted=0,
            observed_15m=0,
            observed_1h=0,
            hl_mark=market,
        )
        minutes, candidates, outcomes = Counter(), [], Counter()
        checks, revisions = Counter(), Counter()
        for row in rows:
            accepted = row["outcome"] in ("ACCEPTED", "APPROVED")
            if "entry_watch" in row:
                outcomes[row["action"] if accepted else "REJECTED"] += 1
            for step in (row.get("notes") or {}).get("candidates", ()):
                revisions[step["status"]] += 1
            if row["held"] or row["action"] != "WAIT" or not accepted or supplement(row):
                continue
            actions = row.get("actions")
            if not actions:
                # An accepted WAIT must have at least one action. Old snapshots
                # without permissions cannot prove that opening was restricted.
                summary["wait_flat_unknown"] = summary.get("wait_flat_unknown", 0) + 1
                continue
            if "OPEN" not in actions:
                key = "wait_flat_cancelable" if "CANCEL" in actions else "wait_flat_restricted"
                summary[key] += 1
                continue
            watch, delay = row.get("watch"), row.get("next_min")
            summary["wait_entry_allowed"] += 1
            summary["wait_entry_with_watch"] += bool(watch)
            # Count approved reminders (including unsampled paths), not
            # decisions, price legs, hits, or skipped model proposals.
            for item in watch or ():
                key = item.get("check") if isinstance(item, dict) else None
                if isinstance(key, str) and key in WATCH_CHECKS:
                    checks[key] += 1
            if delay is not None:
                minutes[str(delay)] += 1
            # A response can belong to this window even if its snapshot does not.
            sample = self._samples.get(row["command_id"])
            if not sample:
                continue
            summary["observed_15m"] += sample["after_15m_bps"] is not None
            summary["observed_1h"] += sample["after_1h_bps"] is not None
            lines = row.get("market")
            if not lines:
                continue
            notes = row.get("notes") or {}
            candidates.append(
                dict(
                    sample,
                    command_id=row["command_id"],
                    **({"wave": row["wave"]} if "wave" in row else {}),
                    **{k: row[k] for k in ("intent", "declined") if k in row},
                    style_hash=row["style_hash"],
                    why=notes.get("why"),
                    review=notes.get("review"),
                    **({"change": notes["change"]} if notes.get("change") else {}),
                    style_use=notes.get("style_use"),
                    watch_count=len(watch) if watch is not None else None,
                    watch_sample=_watch_sample(watch),
                    next_min=delay,
                    fees=row.get("fees"),
                    **row.get("entry_watch", {}),
                    # Keep the actual dispatch order. Book and flow lines
                    # can follow the trend context or precede it on old frames.
                    market=lines[:1] + [s for s in lines[1:] if s.startswith(_CONTEXT_LINES)],
                )
            )
        summary["next_min_counts"] = dict(minutes)
        if revisions:
            summary["candidate_events"] = dict(revisions)
        if checks:
            summary["watch_checks"] = dict(checks)
        if outcomes:
            summary["entry_watch_results"] = dict(outcomes)
        if orders and rested:
            summary.update(self._maker_misses(rows, orders, rested))
        return dict(summary=summary, cases=_examples(candidates))
