"""Serialize Dashboard commands with feed callbacks, clock ticks and model replies."""

import json

from fly import diagnostics
from fly.engine import manual_matches
from fly.model import MANUAL_ACTIONS, check


_MANUAL_ERROR = {
    "STALE": "仓位或委托已变化，请刷新后重新确认",
    "FILLED": "撤单前已全部成交，请核对持仓",
    "DONE": None,
}


class TradingRun:
    """The actor stays the only writer. This adapter never changes ledger state."""

    def __init__(self, mailbox, profile, shutdown):
        self.mailbox = mailbox
        self.profile = profile
        self.shutdown = shutdown
        self.dispatched = None
        self.availability = None

    def recovery_close(self):
        row = self.mailbox.read()
        if row["pending"] == "close":
            return json.loads(row["manual"])
        return None

    def attach(self, session, stopped, now):
        self.session, self.stopped = session, stopped
        self._before(now)
        return self

    def _before(self, now):
        if self.stopped.done():
            return
        row = self.mailbox.read()
        action = row["pending"]
        if action is None or self.dispatched is not None:
            return
        self.dispatched = row["revision"]
        if action in MANUAL_ACTIONS:
            request = json.loads(row["manual"])
            if self.session.manual and self.session.manual["request"] == request:
                # This command reached the journal before an interrupted ACK.
                # Never apply it twice or redirect it to a later round.
                return
            if not manual_matches(self.session.state, request):
                self.mailbox.publish(self.dispatched, self.session.state.mode, _MANUAL_ERROR["STALE"])
                self.dispatched = None
                return
            self.session.control(action, now, request=request)
        elif action == "switch":
            # This phase has exactly the same execution and cancellation rules
            # as stop. Never load new prompts while an old order can still fill.
            if self.session.state.mode not in ("STOPPING", "STOPPED"):
                self.session.control("switch", now)
        else:
            self.session.control(action, now)

    def _after(self):
        if self.stopped.done():
            return
        session = self.session
        state = session.state
        if state is None or session.control_pending:
            return
        mode = state.mode
        row = self.mailbox.read()
        if row["pending"] and row["revision"] != self.dispatched:
            # HTTP queued a command during this tick. It has not reached the ledger yet.
            return
        if row["pending"] == "switch":
            check(mode in ("STOPPING", "STOPPED"), "SWITCH_EXIT_NOT_COMMITTED")
            if row["mode"] != "STOPPING":
                self.dispatched = self.mailbox.switching(self.dispatched)
                diagnostics.emit(
                    "TRADE_CONTROL", time_ms=state.now, reason="SWITCH", batch=session.store.last_batch
                )
        elif self.dispatched is not None and row["pending"] in MANUAL_ACTIONS:
            status = session.manual["status"]
            check(row["mode"] == mode and status in _MANUAL_ERROR, "MANUAL_NOT_COMMITTED")
            self.mailbox.publish(self.dispatched, mode, _MANUAL_ERROR[status])
            session.manual = self.dispatched = None
            diagnostics.emit(
                "TRADE_CONTROL",
                time_ms=state.now,
                reason=row["pending"].upper(),
                status=status,
                batch=session.store.last_batch,
            )
        elif self.dispatched is not None:
            action = row["pending"]
            expected = dict(start="RUNNING", resume="RUNNING", pause="PAUSED", stop="STOPPING")[action]
            if action == "stop" and mode not in ("STOPPING", "STOPPED"):
                raise ValueError("STOP_NOT_COMMITTED")
            ok = mode == expected or (action == "stop" and mode == "STOPPED")
            error = None if ok else "操作未生效，请检查主行情、挂单和未确认回执"
            # Keep the stop state visible until shutdown of all trading tasks.
            visible = "STOPPING" if action == "stop" else mode
            self.mailbox.publish(self.dispatched, visible, error)
            self.dispatched = None
            diagnostics.emit(
                "TRADE_CONTROL",
                time_ms=state.now,
                reason=action.upper(),
                batch=session.store.last_batch,
            )
        if mode == "STOPPED":
            check(
                not state.account.qty and not state.live() and not state.receipts and not state.plan,
                "INCOMPLETE_FLATTEN",
            )
            session.request_stop()
            self.stopped.set_result("CONTROL")
        elif mode != row["mode"] and not row["pending"]:
            self.mailbox.publish(row["revision"], mode)

    def set_contract_tiers(self, tiers, recv_ms):
        if not self.stopped.done():
            self.session.set_contract_tiers(tiers, recv_ms)

    def pulse(self, now):
        self._before(now)
        self.session.pulse(now)
        self._after()

    def add(self, row):
        self._before(row["recv_ms"])
        result = self.session.add(row)
        self._after()
        return result

    def report(self):
        return self.session.report()

    def flush(self):
        self.session.flush()
