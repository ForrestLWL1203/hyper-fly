"""Atomic offline journal and typed, data-only checkpoints.

Hyper-Echo f0fb9c37 hyper/execution/mirror/schema.py:206–223 and
delivery.py:158–165 informed the single active round, unique fills and
explicit collision evidence. There are no wallet or live execution tables.
"""

import fcntl
import json
import sqlite3
from copy import copy, deepcopy
from dataclasses import asdict, fields
from decimal import Decimal, localcontext
from hashlib import sha256
from itertools import zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory

from . import diagnostics, engine
from .ledger import Account
from .matching import Book
from .model import Config, Event, JournalConfig, RETIRED_ORDER_KEY, check
from .orders import Order, Plan
from .precision import CONTEXT
from .sqlite_tx import configure_connection, immediate
from .state import State

_TYPES = {t.__name__: t for t in (State, Account, Config, Event, Book, Plan, Order)}
_EXTENSIONS = {
    Config: {"strategy", "first_multiple", "adverse_limit"},
    Plan: {
        "protection_version",
        "initial_stop",
        "profit_floor",
        "adverse_intents",
        "opening_notional",
        "risk_lots",
        "protection_hold",
        "settled_net",
    },
    Order: {"add_kind", "opening", "entry_risk", "entry_stop"},
}


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _encode(value):
    """Explicit tags keep Decimal precision, dictionary order, and queue types."""
    cls = type(value)
    if value is None or cls in (bool, int, str):
        return value
    if cls is Decimal and value.is_finite():
        return ["decimal", str(value)]
    if cls is dict:
        return ["map", [[_encode(k), _encode(v)] for k, v in value.items()]]
    if cls in (list, tuple, set):
        items = [_encode(v) for v in value]
        return [cls.__name__, sorted(items, key=_json) if cls is set else items]
    if cls in _TYPES.values() or cls is JournalConfig:
        data = {f.name: _encode(getattr(value, f.name)) for f in fields(cls)}
        if cls is JournalConfig:
            cls = Config  # Retain the historical type tag and checkpoint digest.
        if cls is State and value.execution_version == 1:
            # Existing checkpoints and their per-batch replay hashes must stay byte-identical.
            del data["execution_version"]
        if cls in (Order, Plan) and value.leverage is None:
            # Preserve the exact checkpoint bytes and hashes of fixed-leverage journals.
            del data["leverage"]
        if cls is Order and value.reduce_floor is None:
            del data["reduce_floor"]
        if cls is Order and value.venue_revision is None:
            del data["venue_revision"]
        if cls is Order and value.original_target_qty is None:
            del data["original_target_qty"]
        if cls is Order and not value.complete_entry:
            del data["complete_entry"]
        if cls is Order and value.trigger is None and not value.trigger_step and value.triggered_ms is None:
            del data["trigger"], data["trigger_step"], data["triggered_ms"]
        if cls is Plan and value.trigger_mark is None:
            del data["trigger_mark"]
        if cls is Plan and value.increase_cut_ms is None:
            del data["increase_cut_ms"]
        if cls is Plan and value.exit_book_after_ms is None:
            del data["exit_book_after_ms"]
        if cls is Plan and value.mark_gap_evidence is None:
            del data["mark_gap_evidence"]
        if cls is Plan and value.validity == "valid":
            del data["validity"]  # Keep pre-guard checkpoint digests unchanged.
        if cls is Plan and value.validity_command_id is None:
            del data["validity_command_id"]
        if cls is Plan:
            # Policy 11 also exists without proposal authorization. Never
            # change a historical digest or infer authority from a version.
            if value.mandate is None:
                del data["mandate"]
            for field in ("adjustment", "ladder", "restored", "trim", "position_policy"):
                if not getattr(value, field):
                    del data[field]
        if (
            (cls is Config and value.strategy is None)
            or (cls is Plan and not value.protection_version)
            or (cls is Order and not (value.opening or value.add_kind))
        ):
            # Preserve legacy v1/v2 typed payloads and per-batch replay hashes.
            for name in _EXTENSIONS[cls]:
                del data[name]
        return [cls.__name__, data]
    raise ValueError("UNSUPPORTED_STATE_TYPE")


def _decode(value):
    if value is None or type(value) in (bool, int, str):
        return value
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("INVALID_STATE_ENCODING")
    tag, data = value
    if tag == "decimal" and isinstance(data, str):
        number = Decimal(data)
        if number.is_finite():
            return number
    if isinstance(data, list):
        if tag == "map":
            return {_decode(k): _decode(v) for k, v in data}
        if tag in ("list", "tuple", "set"):
            return {"list": list, "tuple": tuple, "set": set}[tag](_decode(v) for v in data)
    if isinstance(data, dict) and tag in _TYPES:
        cls = _TYPES[tag]
        if cls is Config and RETIRED_ORDER_KEY in data:
            check(type(data[RETIRED_ORDER_KEY]) is bool, "INVALID_STATE_ENCODING")
            cls = JournalConfig
        if cls is State and "execution_version" not in data:
            data = dict(data, execution_version=1)
        if cls in (Order, Plan) and "leverage" not in data:
            data = dict(data, leverage=None)
        if cls is Order and "reduce_floor" not in data:
            data = dict(data, reduce_floor=None)
        if cls is Order and "venue_revision" not in data:
            data = dict(data, venue_revision=None)
        if cls is Order and "original_target_qty" not in data:
            data = dict(data, original_target_qty=None)
        if cls is Order and "complete_entry" not in data:
            data = dict(data, complete_entry=False)
        if cls is Order and not {"trigger", "trigger_step", "triggered_ms"}.intersection(data):
            data = dict(data, trigger=None, trigger_step=0, triggered_ms=None)
        if cls is Plan and "trigger_mark" not in data:
            data = dict(data, trigger_mark=None)
        if cls is Plan:
            data = {"ladder": None, "adjustment": None, "restored": ["decimal", "0"],
                    "trim": None, "position_policy": 0, "increase_cut_ms": None,
                    "exit_book_after_ms": None, "mark_gap_evidence": None,
                    "validity": "valid", "validity_command_id": None, "mandate": None, **data}
        names = {f.name for f in fields(cls)}
        extensions = _EXTENSIONS.get(Config if cls is JournalConfig else cls, set())
        if set(data) == names or set(data) == names - extensions:
            return cls(**{k: _decode(v) for k, v in data.items()})
    raise ValueError("INVALID_STATE_ENCODING")


def _pack(value):
    return _json(_encode(value))


def _unpack(payload):
    try:
        return _decode(json.loads(payload))
    except (TypeError, ValueError, ArithmeticError, RecursionError) as exc:
        raise ValueError("INVALID_STATE_ENCODING") from exc


def _digest(payload):
    return sha256(payload.encode("utf-8")).hexdigest()


_VERSION = 1
_SCHEMA = """
CREATE TABLE batches (
    id INTEGER PRIMARY KEY, recv_ms INTEGER NOT NULL, inputs_hash TEXT NOT NULL,
    records_hash TEXT NOT NULL, state_hash TEXT NOT NULL
);
CREATE TABLE inputs (
    event_id TEXT PRIMARY KEY, batch INTEGER REFERENCES batches, ordinal INTEGER,
    seq INTEGER, kind TEXT NOT NULL, payload TEXT NOT NULL, UNIQUE(batch,ordinal)
);
CREATE TABLE redeliveries (
    event_id TEXT REFERENCES inputs, batch INTEGER REFERENCES batches, ordinal INTEGER,
    seq INTEGER, kind TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(batch,ordinal)
);
CREATE INDEX redelivery_identity ON redeliveries(event_id);
CREATE TABLE events (
    batch INTEGER REFERENCES batches, ordinal INTEGER, kind TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(batch,ordinal)
);
CREATE TABLE checkpoint (
    id INTEGER PRIMARY KEY CHECK(id=1), batch INTEGER REFERENCES batches, payload TEXT NOT NULL
);
CREATE TABLE config_versions (
    version INTEGER PRIMARY KEY, batch INTEGER REFERENCES batches, event_id TEXT REFERENCES inputs
);
CREATE TABLE account (
    id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER, cash TEXT, qty TEXT, cost TEXT,
    realized TEXT, fees TEXT, funding TEXT, expenses TEXT, payload TEXT NOT NULL
);
CREATE TABLE orders (
    order_id TEXT PRIMARY KEY, plan_id TEXT, intent_id TEXT, command_id TEXT, status TEXT,
    qty TEXT, filled TEXT, canceled TEXT, payload TEXT NOT NULL
);
CREATE TABLE fills (
    fill_id TEXT PRIMARY KEY, order_id TEXT, time_ms INTEGER, side INTEGER, qty TEXT, px TEXT,
    fee TEXT, payload TEXT NOT NULL
);
CREATE TABLE rounds (
    ordinal INTEGER PRIMARY KEY, plan_id TEXT, active INTEGER NOT NULL, payload TEXT NOT NULL
);
CREATE UNIQUE INDEX one_active_round ON rounds(active) WHERE active=1;
CREATE TABLE funding (settlement_ms INTEGER PRIMARY KEY, amount TEXT, payload TEXT NOT NULL);
CREATE TABLE costs (source TEXT, item_id TEXT, amount TEXT, payload TEXT NOT NULL, PRIMARY KEY(source,item_id));
CREATE TABLE market_state (id INTEGER PRIMARY KEY CHECK(id=1), mark TEXT, payload TEXT NOT NULL);
CREATE TABLE timers (timer_id TEXT PRIMARY KEY, due_ms INTEGER, payload TEXT NOT NULL);
"""
_TABLES = tuple(
    statement.split()[2]
    for statement in _SCHEMA.split(";")
    if statement.lstrip().startswith("CREATE TABLE ")
)
_SESSION_TABLES = {"decision_log", "decision_state"}

# A different checkpoint representation must never be replayed as a legacy
# journal. Leave user_version for the existing ledger / decision distinction.
_COMPACT_ID = 0x464C5943  # FLYC
_COMPACT_SCHEMA = """
CREATE TABLE market_keys (
    identity TEXT PRIMARY KEY, batch INTEGER NOT NULL, ordinal INTEGER NOT NULL,
    FOREIGN KEY(batch,ordinal) REFERENCES inputs(batch,ordinal)
) WITHOUT ROWID
"""


def _market_key(event):
    return engine._identity(event) if event.kind in ("Book", "Trade") else None


def _compact_identities(state):
    # The journal indexes individual arrivals, book IDs and prints. Stable
    # command, funding and expense identities stay in the checkpoint.
    state.identities = {
        k: v for k, v in state.identities.items() if not k.startswith(("event/", "book/", "trade/"))
    }


def _copy_live_state(state):
    """Detach even closed rows. Late funding can still amend a closed round.

    Only conditional orders can contain a mutable trigger path. Clone
    *each* row, while avoiding recursive copies of millions of
    immutable Decimal/string fields. Keep generic deepcopy for the plan,
    queues, receipts, book and every other mutable structure.
    """
    memo = {
        id(state.orders): {
            key: deepcopy(order) if order.trigger else copy(order)
            for key, order in state.orders.items()
        },
        id(state.identities): state.identities.copy(),
    }
    for series in (state.fills, state.rounds, state.funding, state.costs):
        memo[id(series)] = [row.copy() for row in series]
    return deepcopy(state, memo)


_SERIES = ("orders", "fills", "rounds", "funding", "costs", "identities")


def _same_series(prior, state, events, records):
    """Only a pure market tick can reuse the last committed serialization.

    Order changes, late funding, settlements, controls or commands force a
    full render. The event gate also excludes equal-valued Decimal rewrites
    with different precision and map reordering, both visible to _pack.
    """
    return (
        prior is not None and not records and state.execution_version == 2
        and state.version == prior.version
        and all(e.kind in ("Book", "Mark", "Trade", "Clock") for e in events)
        and all(getattr(prior, k) == getattr(state, k) for k in _SERIES)
    )


def _pack_series(state):
    return {k: _pack(getattr(state, k)).encode() for k in _SERIES}


def _live_digest(state, packed):
    """Stream the exact v2 _pack(State) bytes, including ordered map entries.

    Recovery, replay and independent readers continue to use the full encoder.
    No digest format change, lossy summary, or mutable object in the cache.
    """
    check(state.execution_version == 2, "INVALID_EXECUTION_VERSION")
    h = sha256()
    h.update(b'["State",{')
    for i, k in enumerate(sorted(f.name for f in fields(State))):
        if i:
            h.update(b",")
        h.update(_json(k).encode() + b":")
        h.update(packed[k] if k in packed else _pack(getattr(state, k)).encode())
    h.update(b"}]")
    return h.hexdigest()


def _projections(s, prior=None, *, same_series=False):
    """Render ledger rows. The immutable series only append in normal operation."""
    a = s.account
    yield (
        "account",
        (
            1,
            s.version,
            str(a.cash),
            str(a.qty),
            str(a.cost),
            str(a.realized),
            str(a.fees),
            str(a.funding),
            str(a.expenses),
            _pack(a),
        ),
    )
    market = (s.book, s.book_ms, s.mark_ms, s.trade_ms, s.gaps, s.queues)
    yield "market_state", (1, str(s.mark), _pack(market))
    for key, task in s.timers.items():
        yield "timers", (key, task[0], _pack(task))
    if same_series:
        if s.plan:
            yield "rounds", (len(s.rounds), s.plan.plan_id, 1, _pack(s.plan))
        return
    for key, order in s.orders.items():
        if prior and prior.orders.get(key) == order:
            continue
        yield (
            "orders",
            (
                key,
                order.plan_id,
                order.intent_id,
                order.command_id,
                order.status,
                str(order.qty),
                str(order.filled),
                str(order.canceled),
                _pack(order),
            ),
        )
    for i, item in enumerate(s.rounds):
        if (
            prior
            and i < len(prior.rounds)
            and item == prior.rounds[i]
            and item["net"].as_tuple() == prior.rounds[i]["net"].as_tuple()
        ):
            continue
        yield "rounds", (i, item["plan_id"], 0, _pack(item))
    if s.plan:
        yield "rounds", (len(s.rounds), s.plan.plan_id, 1, _pack(s.plan))
    for f in s.fills[len(prior.fills) if prior else 0 :]:
        yield (
            "fills",
            (
                f["fill_id"],
                f["order_id"],
                f["time_ms"],
                f["side"],
                str(f["qty"]),
                str(f["px"]),
                str(f["fee"]),
                _pack(f),
            ),
        )
    for f in s.funding[len(prior.funding) if prior else 0 :]:
        yield "funding", (f["settlement_ms"], str(f["amount"]), _pack(f))
    for cost in s.costs[len(prior.costs) if prior else 0 :]:
        yield "costs", (cost["source"], cost["item_id"], str(cost["amount"]), _pack(cost))


class _HistoricalGuard(engine.Reducer):
    """Old quote invalidations, TP expiry and trigger evidence. Replay only."""

    legacy_guard = True


class _HistoricalOrders(_HistoricalGuard):
    """Reproduce pre-upgrade batches only when verifying an existing journal."""

    def config_change(self, current, patch):
        if RETIRED_ORDER_KEY in patch:
            check(patch.keys() <= Config.mutable_fields() | {RETIRED_ORDER_KEY}, "INVALID_PATCH")
            return Config.parse(vars(current) | patch)
        return super().config_change(current, patch)

    def immediate_trim(self, p):
        return p.get("release_reductions") and super().immediate_trim(p)

    def review_inventory(self, orders):
        active = self.s.live()
        first = orders[0]
        if any(o.usage in ("IMMEDIATE_CLOSE", "IMMEDIATE_REDUCE") for o in active):
            return active
        if isinstance(self.s.config, JournalConfig) and not self.s.config.allow_multiple_resting_orders:
            check(len(orders) == 1, "MULTIPLE_DISABLED")
            if first.execution == "ALO":
                check(
                    not any(o.execution == "ALO" and o.reduce_only == first.reduce_only for o in active),
                    "SLOT_OCCUPIED",
                )
        return active


def _cancelling_increase(state):
    # Examine outstanding timers, not every order since inception. An expiry
    # may have started inside this batch or its ACK may end the race here.
    return state is not None and any(
        kind == "CANCEL" and not state.orders[oid].reduce_only
        for _, _, oid, kind in state.timers.values()
    )


def _committed_step(prior, group, expected, *, compact):
    """Only verified historical batches can use the retired order rules."""
    retired_change = any(e.kind == "ConfigChanged" and RETIRED_ORDER_KEY in e.payload for e in group)
    if retired_change:
        return engine.step_group(prior, group, _reducer=_HistoricalOrders)
    state, records = engine.step_group(prior, group)
    retired_orders = isinstance(state.config, JournalConfig)
    if not (state.config.strategy or retired_orders):
        return state, records

    def matches(candidate, log, *, checkpoint=True):
        if _digest(_json([_pack(r) for r in log])) != expected[0]:
            return False
        if not checkpoint:
            return True
        if compact:
            _compact_identities(candidate)
        return _digest(_pack(candidate)) == expected[1]

    # The old guard could silently clear fallback_px or supersede an entry
    # timeout on CANCEL_PENDING, without a second CANCEL_REQUEST. A legacy
    # IOC trim could likewise log APPROVED but hold different reservations.
    # Compare both digests across these narrow windows, even for an empty log.
    ambiguous = state.config.strategy and (
        _cancelling_increase(prior) or _cancelling_increase(state)
        or (retired_orders and any(
            e.kind == "Command"
            and e.payload.get("action") == "REDUCE"
            and e.payload.get("execution") == "IOC"
            and not e.payload.get("release_reductions")
            for e in group
        ))
    )
    if matches(state, records, checkpoint=ambiguous):
        return state, records
    if state.config.strategy:
        historical = engine.step_group(prior, group, _reducer=_HistoricalGuard)
        if matches(*historical):
            return historical
    if retired_orders:
        historical = engine.step_group(prior, group, _reducer=_HistoricalOrders)
        if matches(*historical):
            return historical
    # The caller verifies the log. A mismatched state with a matching log
    # must also fail here, even if a later batch would erase the difference.
    check(not ambiguous, "REPLAY_MISMATCH:order_authority")
    return state, records


class Store:
    """A local file has one writer. Readers see a stable committed snapshot."""

    def __init__(self, path, *, readonly=False, compact=False):
        path = Path(path).resolve()
        self.readonly = readonly
        self._lock = self.db = None
        self._packed_series = None
        try:
            if readonly:
                self.db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
                self.db.execute("PRAGMA query_only=ON")
                self.db.execute("BEGIN")
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                self._lock = path.with_name(path.name + ".writer").open("ab")
                try:
                    fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RuntimeError("WRITER_ALREADY_ACTIVE") from exc
                self.db = sqlite3.connect(path, isolation_level=None)
            self._open_schema(compact)
            self._state = self._recover()
        except BaseException:
            self.close()
            raise

    def _open_schema(self, compact):
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        app_id = self.db.execute("PRAGMA application_id").fetchone()[0]
        tables = {row[0] for row in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.session_mode = version == 2
        self.review_cuts = "review_cuts" in tables
        self.can_seal = "journal_seal" in tables
        self.has_archive = "closed_archive" in tables
        if version == 0 and not tables and not self.readonly:
            check(app_id == 0, "UNKNOWN_SCHEMA")
            self.compact = compact
            configure_connection(self.db)
            with immediate(self.db):
                for statement in _SCHEMA.split(";"):
                    if statement.strip():
                        self.db.execute(statement)
                if self.compact:
                    self.db.execute(_COMPACT_SCHEMA)
                    self.db.execute(f"PRAGMA application_id={_COMPACT_ID}")
                self.db.execute(f"PRAGMA user_version={_VERSION}")
        else:
            self.compact = app_id == _COMPACT_ID
            check(self.compact == compact or (self.readonly and not compact), "COMPACT_MODE_MISMATCH")
            expected = set(_TABLES) | (_SESSION_TABLES if self.session_mode else set())
            if self.compact:
                expected.add("market_keys")
                if self.session_mode and self.review_cuts:
                    expected.add("review_cuts")
                    if self.can_seal:
                        expected.update(("journal_seal", "market_pins"))
                        if self.has_archive:
                            expected.add("closed_archive")
            check(version in (_VERSION, 2) and tables == expected, "UNKNOWN_SCHEMA")
            if not self.readonly:
                configure_connection(self.db)
        if self.compact and not self.readonly:
            # Install on writer open, including existing ledgers. A dashboard
            # can then reconcile delayed adjustments in batch order without
            # walking the intervening stream of unrelated market events.
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS plan_receipts ON events(batch,ordinal) "
                "WHERE kind IN ('PLAN_APPLIED','PLAN_ABORTED')"
            )
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS order_end_receipts ON events(batch,ordinal) "
                "WHERE kind='ORDER_END'"
            )

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None
        if self._lock is not None:
            self._lock.close()
            self._lock = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    @property
    def state(self):
        return deepcopy(self._state)

    def _inputs(self, batch):
        rows = self.db.execute(
            """
            SELECT ordinal,payload FROM inputs WHERE batch=?
            UNION ALL SELECT ordinal,payload FROM redeliveries WHERE batch=? ORDER BY ordinal
        """,
            (batch, batch),
        )
        return [payload for _, payload in rows]

    def _records(self, batch):
        rows = self.db.execute("SELECT payload FROM events WHERE batch=? ORDER BY ordinal", (batch,))
        return [payload for (payload,) in rows]

    def history(self, *, after_batch=0, checked=False):
        seal = self.replay_boundary() if self.can_seal else None
        rows = self.db.execute(
            "SELECT id,inputs_hash,records_hash FROM batches WHERE id>? ORDER BY id", (after_batch,)
        )
        for batch, inputs_hash, records_hash in rows:
            if seal and batch > 1 and after_batch < seal["batch"]:
                raise ValueError("OUTSIDE_REPLAY_HISTORY")
            inputs = self._inputs(batch)
            if checked:
                check(batch == after_batch + 1, "BROKEN_REVIEW_RANGE")
                check(inputs_hash == _digest(_json(inputs)), f"CORRUPT_INPUTS:{batch}")
                check(records_hash == _digest(_json(self._records(batch))), f"CORRUPT_EVENTS:{batch}")
            after_batch = batch
            yield [_unpack(p) for p in inputs]

    def replay_committed(self, prior, batch, group):
        """Reduce one verified history group without creating a second writable journal.

        The compact index includes later groups. Restore only identities that
        existed *before* this group. The reducer owns same-ms duplicate handling.
        The prior state must remain unchanged for alternative exit calculations.
        """
        if self.compact and prior is not None:
            prior = copy(prior)
            prior.identities = prior.identities.copy()
            for (payload,) in self.db.execute(
                "SELECT i.payload FROM redeliveries r JOIN inputs i USING(event_id) "
                "WHERE r.batch=? AND i.batch<?",
                (batch, batch),
            ):
                original = _unpack(payload)
                prior.identities["event/" + original.event_id] = engine._canonical(asdict(original))
            for event in group:
                key = _market_key(event)
                if key is not None:
                    row = self.db.execute(
                        "SELECT i.payload FROM market_keys k JOIN inputs i USING(batch,ordinal) "
                        "WHERE k.identity=? AND k.batch<?",
                        (key, batch),
                    ).fetchone()
                    if row:
                        prior.identities[key] = engine.identity_payload(_unpack(row[0]).payload)
        expected = self.db.execute(
            "SELECT records_hash,state_hash FROM batches WHERE id=?", (batch,)
        ).fetchone()
        check(expected, f"REPLAY_MISMATCH:batch={batch}")
        state, records = _committed_step(prior, group, expected, compact=self.compact)
        if self.compact:
            _compact_identities(state)
        check(
            expected[0] == _digest(_json([_pack(r) for r in records])), f"REPLAY_MISMATCH:batch={batch}"
        )
        return state, records

    def check_replay_cut(self, batch, state):
        """Check balances and the exact historical state before using a replay for review."""
        self._check_ledger(state)
        expected = self.db.execute("SELECT state_hash FROM batches WHERE id=?", (batch,)).fetchone()
        check(expected == (_digest(_pack(state)),), f"REPLAY_MISMATCH:batch={batch}")

    @property
    def last_batch(self):
        return self.db.execute("SELECT COALESCE(MAX(id),0) FROM batches").fetchone()[0]

    def records(self, *, after_batch=0):
        check(type(after_batch) is int and 0 <= after_batch <= self.last_batch, "INVALID_BATCH")
        for (payload,) in self.db.execute(
            "SELECT payload FROM events WHERE batch>? ORDER BY batch,ordinal", (after_batch,)
        ):
            yield _unpack(payload)

    def _recover(self):
        check(not self.db.execute("PRAGMA foreign_key_check").fetchone(), "BROKEN_REFERENCE")
        rows = self.db.execute("SELECT id,inputs_hash,records_hash,state_hash FROM batches ORDER BY id")
        latest = None
        for batch, inputs_hash, records_hash, digest in rows:
            check(inputs_hash == _digest(_json(self._inputs(batch))), f"CORRUPT_INPUTS:{batch}")
            check(records_hash == _digest(_json(self._records(batch))), f"CORRUPT_EVENTS:{batch}")
            latest = (batch, digest)
        if self.compact:
            self._check_market_keys()
        if self.session_mode:
            self._verify_decisions()
        if self.can_seal:
            from .runtime.retention import verified_seed

            boundary = self.replay_boundary()
            count = self.db.execute("SELECT COUNT(*) FROM batches").fetchone()[0]
            check(count + (boundary or {}).get("removed", 0) == self.last_batch, "MISSING_BATCH")
            if boundary:
                verified_seed(self.db, self.decision_checkpoint()["recorder"]["session"], boundary)
        row = self.db.execute("SELECT batch,payload FROM checkpoint").fetchone()
        if latest is None:
            for table in _TABLES:
                check(
                    not self.db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone(), "MISSING_JOURNAL"
                )
            return None
        check(row and row[0] == latest[0], "CORRUPT_CHECKPOINT")
        s = self._unpack_state(row[1])
        check(_digest(_pack(s)) == latest[1], "CORRUPT_CHECKPOINT")
        check(isinstance(s, State), "INVALID_CHECKPOINT")
        revisions = self.db.execute("SELECT version FROM config_versions ORDER BY version")
        check([v for (v,) in revisions] == list(range(1, s.config_version + 1)), "CORRUPT_VERSIONS")
        expected = {
            name: []
            for name in (
                "account",
                "market_state",
                "orders",
                "timers",
                "rounds",
                "fills",
                "funding",
                "costs",
            )
        }
        for name, data in _projections(s):
            expected[name].append(data)
        for name, rendered in expected.items():
            actual = self.db.execute(f"SELECT * FROM {name}").fetchall()
            if self.has_archive and name in ("orders", "fills"):
                from .runtime.closed_archive import rows

                actual.extend(rows(self.db, name))
            check(sorted(actual, key=_json) == sorted(rendered, key=_json), "CORRUPT_TABLE:" + name)
        self._check_ledger(s)
        return s

    def _unpack_state(self, payload):
        if self.compact:
            from .runtime.compact_state import unpack

            return unpack(self.db, payload)
        return _unpack(payload)

    def _check_market_keys(self):
        """Every original market input must resolve to its first occurrence.

        Count exact self references to reject both extra keys and keys pointing
        at an unrelated earlier input. Redeliveries never enter the reducer.
        """
        originals = 0
        first_tracked = 0
        if self.can_seal:
            first_tracked = self.db.execute(
                "SELECT COALESCE(MAX(batch),0) FROM market_pins WHERE legacy=1"
            ).fetchone()[0]
        for event_id, seq, kind, payload in self.db.execute(
            "SELECT event_id,seq,kind,payload FROM redeliveries"
        ):
            event = _unpack(payload)
            check(
                (event.event_id, event.seq, event.kind) == (event_id, seq, kind),
                "CORRUPT_TABLE:redeliveries",
            )
        for event_id, batch, ordinal, seq, kind, payload in self.db.execute(
            "SELECT event_id,batch,ordinal,seq,kind,payload FROM inputs"
        ):
            event = _unpack(payload)
            check(
                (event.event_id, event.seq, event.kind) == (event_id, seq, kind), "CORRUPT_TABLE:inputs"
            )
            key = _market_key(event)
            if key is None:
                continue
            row = self.db.execute(
                "SELECT batch,ordinal FROM market_keys WHERE identity=?", (key,)
            ).fetchone()
            check(row and row <= (batch, ordinal), "CORRUPT_TABLE:market_keys")
            if self.can_seal and first_tracked < row[0] < batch:
                check(
                    self.db.execute("SELECT 1 FROM market_pins WHERE batch=?", (row[0],)).fetchone(),
                    "CORRUPT_TABLE:market_pins",
                )
            originals += row == (batch, ordinal)
        count = self.db.execute("SELECT COUNT(*) FROM market_keys").fetchone()[0]
        check(originals == count, "CORRUPT_TABLE:market_keys")

    @staticmethod
    def _check_ledger(s):
        with localcontext(CONTEXT):
            engine.check_state(s)
            a = s.account
            check(a.qty == s.seed_qty + sum(f["side"] * f["qty"] for f in s.fills), "QTY_MISMATCH")
            check(a.fees == sum(f["fee"] for f in s.fills), "FEE_MISMATCH")
            check(a.realized == sum(f["realized"] for f in s.fills), "REALIZED_MISMATCH")
            check(a.funding == sum(f["amount"] for f in s.funding), "FUNDING_MISMATCH")
            check(a.expenses == sum(Decimal(c["amount"]) for c in s.costs), "COST_MISMATCH")
            executed = {}
            for f in s.fills:
                key = f["order_id"]
                check(key in s.orders and s.orders[key].side == f["side"], "FILL_ORDER_MISMATCH")
                executed[key] = executed.get(key, 0) + f["qty"]
            for key, order in s.orders.items():
                check(order.filled == executed.get(key, 0), "ORDER_MISMATCH")

    def apply_once(self, event: Event) -> list[dict]:
        return self.apply_group([event])

    def preview(self, events: list[Event]):
        """Run the exact validation, duplicate handling and reduction without committing."""
        _, state, records = self._reduce(events)
        return state, records

    def _reduce(self, events, expected=None):
        check(events and all(e.recv_ms == events[0].recv_ms for e in events), "INVALID_BATCH_TIME")
        prior = self._state
        if self.compact and prior is not None:
            # step_group itself deep-copies state. Only the identities dict needs
            # to be private while we rehydrate keys relevant to this group.
            prior = copy(prior)
            prior.identities = prior.identities.copy()
        fresh, old, seen = [], {}, set()
        for original in events:
            raw = vars(original).copy()
            if original.exchange_ms is None:
                raw.pop("exchange_ms")
            event = Event.parse(raw, _archived=expected is not None)
            identity = _json(vars(event))
            if identity in seen:
                continue
            seen.add(identity)
            rows = self.db.execute(
                """
                SELECT batch,payload,1 FROM inputs WHERE event_id=?
                UNION ALL SELECT batch,payload,0 FROM redeliveries WHERE event_id=?
            """,
                (event.event_id, event.event_id),
            )
            for batch, payload, first in rows:
                previous = _unpack(payload)
                if previous == event:
                    old[batch] = None
                    break
                if self.compact and first:
                    prior.identities["event/" + event.event_id] = engine._canonical(asdict(previous))
            else:
                fresh.append(event)
        if not fresh:
            return fresh, self.state, [_unpack(p) for batch in old for p in self._records(batch)]
        check(all(a.seq < b.seq for a, b in zip(fresh, fresh[1:])), "INVALID_BATCH_SEQUENCE")
        if self.compact and prior is not None:
            for event in fresh:
                key = _market_key(event)
                if key is not None:
                    row = self.db.execute(
                        "SELECT i.payload FROM market_keys k JOIN inputs i USING(batch,ordinal) "
                        "WHERE k.identity=?",
                        (key,),
                    ).fetchone()
                    if row:
                        prior.identities[key] = engine.identity_payload(_unpack(row[0]).payload)
                elif event.kind == "Init":
                    # The reducer detects a second Init by counting identities.
                    row = self.db.execute(
                        "SELECT payload FROM inputs WHERE batch=1 AND ordinal=0"
                    ).fetchone()
                    initial = _unpack(row[0])
                    prior.identities["event/" + initial.event_id] = engine._canonical(asdict(initial))
        if expected is None:
            state, records = engine.step_group(
                prior, fresh, _clone=_copy_live_state if self.review_cuts else deepcopy
            )
        else:
            state, records = _committed_step(prior, fresh, expected, compact=self.compact)
        if self.compact:
            _compact_identities(state)
        self._check_ledger(state)
        return fresh, state, records

    def apply_group(self, events: list[Event], *, stage=None) -> list[dict]:
        """An optional offline reducer stages memory and evidence in this same commit.

        It may read this transaction's journal but must not deliver an external
        request. Discard the reducer on failure and reload the last checkpoint.
        """
        return self._commit(events, stage=stage)

    def _commit(self, events, *, stage, expected=None):
        if self.readonly:
            raise PermissionError("READ_ONLY")
        check(not (self.session_mode or self.compact) or stage is not None, "SESSION_STAGE_REQUIRED")
        check(stage is None or self.session_mode or self._state is None, "SESSION_INIT_REQUIRED")
        with immediate(self.db):
            fresh, state, records = self._reduce(events, expected)
            if not fresh:
                return records
            packed = None
            if self.review_cuts and _same_series(self._state, state, fresh, records):
                packed = self._packed_series or _pack_series(state)
            batch = self._persist(fresh, state, records, packed)
            if stage is not None:
                detached = _copy_live_state(state) if self.review_cuts else deepcopy(state)
                checkpoint, evidence = stage(detached, deepcopy(records))
                chain = self._stage_decisions(checkpoint, evidence)
                if self.compact and checkpoint.get("sources") == "live":
                    self._review_cut(batch, state, checkpoint, evidence, chain)
        # Never expose the tentative state before COMMIT succeeds.
        self.session_mode = stage is not None
        prior_gaps = self._state.gaps if self._state else set()
        self._state = state
        self._packed_series = packed
        if records or prior_gaps != state.gaps:
            diagnostics.ledger(batch, state, records, prior_gaps)
        if stage is not None and evidence:
            diagnostics.decision(evidence, batch, checkpoint.get("alarm"))
        return deepcopy(records)

    def _review_cut(self, batch, state, cp, evidence, chain):
        from .review import cuts

        # A derived index must never cancel an otherwise valid stop or fill.
        self.db.execute("SAVEPOINT review_index")
        try:
            if not self.can_seal or not self.has_archive:
                cuts.install(self.db)
            cuts.capture(self.db, batch, state, cp, evidence, chain)
        except Exception as exc:
            self.db.execute("ROLLBACK TO review_index")
            diagnostics.failure("REVIEW_INDEX_FAILED", exc, throttle=True)
        else:
            self.review_cuts = self.can_seal = self.has_archive = True
        finally:
            self.db.execute("RELEASE review_index")

    def _stage_decisions(self, checkpoint, evidence):
        if not self.session_mode:
            self.db.execute(
                "CREATE TABLE decision_log (batch INTEGER PRIMARY KEY REFERENCES batches,"
                "payload TEXT NOT NULL, chain TEXT NOT NULL)"
            )
            self.db.execute(
                "CREATE TABLE decision_state (id INTEGER PRIMARY KEY CHECK(id=1),"
                "batch INTEGER REFERENCES batches, payload TEXT NOT NULL, checksum TEXT NOT NULL)"
            )
            self.db.execute("PRAGMA user_version=2")
        batch = self.last_batch
        head = self.db.execute("SELECT chain FROM decision_log ORDER BY batch DESC LIMIT 1").fetchone()
        chain = head[0] if head else ""
        if evidence:
            raw = _json(evidence)
            chain = _digest(_json([chain, batch, raw]))
            self.db.execute("INSERT INTO decision_log VALUES(?,?,?)", (batch, raw, chain))
        raw = _pack(checkpoint)
        stamp = _digest(_json([chain, batch, raw]))
        self.db.execute("INSERT OR REPLACE INTO decision_state VALUES(1,?,?,?)", (batch, raw, stamp))
        return chain

    def _verify_decisions(self, *, after_batch=0, chain=""):
        from .runtime.log_archive import expand

        for batch, raw, expected in self.db.execute(
            "SELECT * FROM decision_log WHERE batch>? ORDER BY batch", (after_batch,)
        ):
            raw = expand(raw)
            chain = _digest(_json([chain, batch, raw]))
            check(chain == expected, "CORRUPT_DECISION_LOG")
        row = self.db.execute("SELECT batch,payload,checksum FROM decision_state").fetchone()
        check(
            row and row[0] == self.last_batch and row[2] == _digest(_json([chain, row[0], row[1]])),
            "CORRUPT_DECISION_STATE",
        )

    def decision_checkpoint(self):
        check(self.session_mode, "NOT_DECISION_SESSION")
        return _unpack(self.db.execute("SELECT payload FROM decision_state").fetchone()[0])

    def replay_boundary(self):
        if not self.can_seal or not self.db.execute("SELECT 1 FROM journal_seal").fetchone():
            return None
        from .runtime.retention import read_seal

        return read_seal(self.db, self.decision_checkpoint()["recorder"]["session"])

    def review_start(self, start, session):
        # Preserve the independent full-history path until the first successful prune.
        if self.replay_boundary():
            from .review.reader import anchor

            return anchor(self, start, session)
        return None

    def decision_log(self, *, after_batch=0):
        from .runtime.log_archive import expand_record

        check(self.session_mode, "NOT_DECISION_SESSION")
        for batch, payload in self.db.execute(
            "SELECT batch,payload FROM decision_log WHERE batch>? ORDER BY batch", (after_batch,)
        ):
            text, item = expand_record(payload)
            yield batch, item if item is not None else json.loads(text)

    def _persist(self, events, state, records, packed=None):
        if packed is None:
            snapshot = _pack(state)
            state_hash = _digest(snapshot)
        else:
            check(self.review_cuts, "COMPACT_MODE_MISMATCH")
            state_hash = _live_digest(state, packed)
        inputs, logs = [_pack(e) for e in events], [_pack(r) for r in records]
        cursor = self.db.execute(
            """
            INSERT INTO batches(recv_ms,inputs_hash,records_hash,state_hash) VALUES(?,?,?,?)
        """,
            (events[0].recv_ms, _digest(_json(inputs)), _digest(_json(logs)), state_hash),
        )
        batch = cursor.lastrowid
        revision = self._state.config_version if self._state else 0
        for pos, (event, payload) in enumerate(zip(events, inputs)):
            args = (event.event_id, batch, pos, event.seq, event.kind, payload)
            cursor = self.db.execute(
                "INSERT INTO inputs VALUES(?,?,?,?,?,?) ON CONFLICT(event_id) DO NOTHING", args
            )
            if not cursor.rowcount:
                self.db.execute("INSERT INTO redeliveries VALUES(?,?,?,?,?,?)", args)
            elif self.compact and (key := _market_key(event)) is not None:
                inserted = self.db.execute(
                    "INSERT INTO market_keys VALUES(?,?,?) ON CONFLICT(identity) DO NOTHING",
                    (key, batch, pos),
                )
                if self.can_seal and not inserted.rowcount:
                    self.db.execute(
                        "INSERT OR IGNORE INTO market_pins(batch) SELECT batch FROM market_keys WHERE identity=?",
                        (key,),
                    )
            elif event.kind in ("Init", "ConfigChanged", "StrategyChanged"):
                # The original request lives in inputs. Retain every revision,
                # including multiple changes delivered at the same timestamp.
                revision += 1
                self.db.execute(
                    "INSERT INTO config_versions VALUES(?,?,?)", (revision, batch, event.event_id)
                )
        check(revision == state.config_version, "CONFIG_VERSION_MISMATCH")
        self.db.executemany(
            "INSERT INTO events VALUES(?,?,?,?)",
            ((batch, i, item["kind"], logs[i]) for i, item in enumerate(records)),
        )
        self.db.execute("DELETE FROM timers")
        self.db.execute("DELETE FROM rounds WHERE active=1")
        for table, data in _projections(state, self._state, same_series=packed is not None):
            verb = "INSERT" if table in ("fills", "funding", "costs") else "INSERT OR REPLACE"
            params = ",".join("?" for _ in data)
            self.db.execute(f"{verb} INTO {table} VALUES({params})", data)
        if self.review_cuts:
            # All projections now describe this same batch. Recovery validates the
            # reassembled state against the original full digest, including order.
            from .runtime.compact_state import pack

            snapshot = pack(state)
        self.db.execute("INSERT OR REPLACE INTO checkpoint VALUES(1,?,?)", (batch, snapshot))

        return batch

    def verify(self):
        """Replay original groups into a fresh temporary DB and compare every logical table."""
        if self.session_mode:
            self._verify_decisions()
        if seal := self.replay_boundary():
            from .runtime.retention import verified_seed

            current = self._recover()
            seed = verified_seed(self.db, self.decision_checkpoint()["recorder"]["session"], seal)
            through = seal["batch"]
            self._verify_decisions(after_batch=through, chain=seed["chain"])
            replay = seed["state"]
            with diagnostics.quiet():
                for through, group in enumerate(
                    self.history(after_batch=through, checked=True), through + 1
                ):
                    replay, _ = self.replay_committed(replay, through, group)
                    self.check_replay_cut(through, replay)
            check(
                through == self.last_batch and _pack(replay) == _pack(current),
                "REPLAY_MISMATCH:checkpoint",
            )
            return True
        with (
            diagnostics.quiet(),
            TemporaryDirectory() as tmp,
            Store(Path(tmp) / "replay.sqlite", compact=self.compact) as other,
        ):
            for batch, group in enumerate(self.history(), 1):
                query = "SELECT * FROM batches WHERE id=?"
                original = self.db.execute(query, (batch,)).fetchone()
                check(original, f"REPLAY_MISMATCH:batch={batch}")
                other._commit(
                    group, stage=(lambda *_: ({}, {})) if self.compact else None, expected=original[3:5]
                )
                check(
                    original == other.db.execute(query, (batch,)).fetchone(),
                    f"REPLAY_MISMATCH:batch={batch}",
                )
            for table in _TABLES + (("market_keys",) if self.compact else ()):
                if self.has_archive and table in ("orders", "fills"):
                    from .runtime.closed_archive import rows

                    query = f"SELECT * FROM {table}"
                    actual = self.db.execute(query).fetchall() + list(rows(self.db, table))
                    check(
                        sorted(actual, key=_json) == sorted(other.db.execute(query), key=_json),
                        "REPLAY_MISMATCH:" + table,
                    )
                    continue
                if table == "checkpoint" and self.review_cuts:
                    row = self.db.execute("SELECT batch,payload FROM checkpoint").fetchone()
                    check(
                        row
                        and row[0] == other.last_batch
                        and _pack(self._unpack_state(row[1])) == _pack(other._state),
                        "REPLAY_MISMATCH:checkpoint",
                    )
                    continue
                order = "identity" if table == "market_keys" else "rowid"
                query = f"SELECT * FROM {table} ORDER BY {order}"
                check(
                    all(a == b for a, b in zip_longest(self.db.execute(query), other.db.execute(query))),
                    "REPLAY_MISMATCH:" + table,
                )
        return True
