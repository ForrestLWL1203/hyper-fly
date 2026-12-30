"""Review closed paper rounds and elapsed time, never fills as independent trades."""

from dataclasses import dataclass

from fly.model import check, integer
from .brief import HOUR


@dataclass(frozen=True)
class Cadence:
    """Times count from the previous cut. Calls also respect the last durable claim."""

    hours: int = 12
    rounds: int = 5
    min_hours: int = 4

    def __post_init__(self):
        integer(self.rounds, minimum=1)
        integer(self.min_hours, minimum=1)
        check(self.min_hours <= integer(self.hours, minimum=1) <= 24, "INVALID_REVIEW_PERIOD")

    def due(self, state, *, start, claimed_ms):
        """Use only committed events strictly before end. Merge a burst into a single review."""
        return self.progress(state, start=start, claimed_ms=claimed_ms)["reason"]

    def progress(self, state, *, start, claimed_ms):
        """Determine eligibility. The projected time assumes no new fills or closes."""
        end = state.now
        cooldown_until = max(start, claimed_ms) + self.min_hours * HOUR
        closed = 0
        for row in reversed(state.rounds):
            if row["closed_ms"] < max(start, end - 24 * HOUR):
                break
            if row["closed_ms"] < end and row["plan_id"] != state.seed_plan:
                closed += 1
        horizon = self.hours * HOUR
        last_fill = next((f["time_ms"] for f in reversed(state.fills) if f["time_ms"] < end), start)
        quiet_at = max(last_fill, start) + horizon
        if closed >= self.rounds:
            eligible_at, trigger = cooldown_until, "ROUND_TARGET"
        else:
            time_limit = start + (2 if closed else 1) * horizon
            eligible_at = max(cooldown_until, min(quiet_at, time_limit))
            if quiet_at <= max(end, eligible_at):
                trigger = "NO_RECENT_FILLS"
            else:
                trigger = "TIME_LIMIT" if closed else "POSITION_REVIEW"
        return dict(
            **self.details(trigger if end >= eligible_at else None),
            start_ms=start,
            end_exclusive_ms=end,
            closed=closed,
            cooldown_until_ms=cooldown_until,
            eligible_if_idle_ms=max(eligible_at, end),
        )

    def details(self, reason):
        return dict(
            mode="hybrid",
            reason=reason,
            rounds=self.rounds,
            hours=self.hours,
            min_hours=self.min_hours,
            max_hours=2 * self.hours,
        )
