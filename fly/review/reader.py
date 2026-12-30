"""Read-only range verification for review. Full startup and audit still use Store."""

from fly.model import check
from fly.state import State
from fly.store import Store
from . import cuts


def anchor(store, start, session):
    cut = cuts.before(store.db, start, session)
    if seal := store.replay_boundary():
        check(cut and cut[0] >= seal["batch"], "OUTSIDE_REPLAY_HISTORY")
    if cut:
        batch, seed = cut
        store.check_replay_cut(batch, seed["state"])
        store._verify_decisions(after_batch=batch, chain=seed["chain"])
    return cut


class ReviewReader(Store):
    def __init__(self, path):
        super().__init__(path, readonly=True)

    def _recover(self):
        if not self.review_cuts:
            return super()._recover()
        row = self.db.execute("SELECT batch,payload FROM checkpoint").fetchone()
        check(row and row[0] == self.last_batch, "CORRUPT_CHECKPOINT")
        state = self._unpack_state(row[1])
        check(isinstance(state, State), "INVALID_CHECKPOINT")
        self.check_replay_cut(row[0], state)
        return state

    def review_start(self, start, session):
        if not self.review_cuts:
            return None
        cut = anchor(self, start, session)
        if not cut:
            # No usable boundary, e.g. the first window of a migrated session.
            super()._recover()
            return None
        return cut
