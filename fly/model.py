"""Strict offline input contract. Prices, quantities and rates are decimal strings."""

from copy import deepcopy
from dataclasses import dataclass, fields
from decimal import Decimal, localcontext

from .precision import CONTEXT, ZERO, decimal, lot, positive
from .strategies import STRATEGIES

# Commands retain their admission and matching semantics during journal replay.
CURRENT_POSITION_POLICY = 11
# Readers must also understand proposal.1 mandates, including close-gated entries.
# This is a release compatibility fence, never a new accepted command policy.
LEDGER_REVISION = 13
MODEL_REQUEST_BYTES = 256 * 1024
# Keep half the model envelope for facts/history and allow 512 bytes per
# uncompressed working order, including its references and pending receipt.
ORDER_WORKSPACE = MODEL_REQUEST_BYTES // 2 // 512

# Only these fields may change when the operator replaces a flat trader.
# Fees, starting capital, venue limits and latency belong to the same account.
STRATEGY_FIELDS = (
    "strategy",
    "first_multiple",
    "exposure_target",
    "exposure_hard",
    "risk_target",
    "risk_buffer",
    "adverse_limit",
)

# Style edits cannot override venue rules or change an existing round's leverage.
RISK_PROFILE_FIELDS = (
    "strategy", "first_multiple", "exposure_target", "exposure_hard", "risk_target"
)


def supports_policy(fields, since=1):
    """Frozen model frames and exact commands may predate a policy feature."""
    version = fields.get("position_policy")
    return type(version) is int and since <= version <= CURRENT_POSITION_POLICY


def check(ok, code):
    if not ok:
        raise ValueError(code)


def keys(obj, required="", optional=""):
    check(isinstance(obj, dict), "EXPECTED_OBJECT")
    missing = set(required.split()) - obj.keys()
    extra = obj.keys() - set((required + " " + optional).split())
    if missing:
        raise ValueError("MISSING_FIELD:" + min(missing))
    if extra:
        raise ValueError("UNKNOWN_FIELD:" + min(extra))


def entry_leverage(value, limit=None):
    """A new round must explicitly choose an integer, never inherit its ceiling."""
    check(type(value) is int and value >= 1, "INVALID_LEVERAGE")
    if limit is not None:
        check(value <= limit, "LEVERAGE_LIMIT")
    return value


def validate_tiers(tiers, *, whole):
    check(isinstance(tiers, list) and tiers, "MISSING_TIERS")
    last, leverage = None, None
    for tier in tiers:
        keys(tier, "lowerBound maxLeverage")
        low = decimal(tier["lowerBound"])
        high = positive(tier["maxLeverage"])
        if whole:
            check(high == int(high), "INVALID_TIERS")
        check(low == 0 if last is None else low > last and high <= leverage, "INVALID_TIERS")
        last, leverage = low, high


def integer(value, *, minimum=0):
    check(type(value) is int and minimum <= value < 2**63, "INVALID_INTEGER")
    return value


def identifier(value):
    check(
        isinstance(value, str)
        and 0 < len(value) <= 160
        and all(c.isalnum() or c in "._:-" for c in value),
        "INVALID_ID",
    )


MANUAL_ACTIONS = {"close": "MANUAL_CLOSE", "cancel": "MANUAL_CANCEL"}

# Old Init payloads are immutable evidence. This key is no longer a setting.
RETIRED_ORDER_KEY = "allow_multiple_resting_orders"


def same_initial(left, right):
    """A retired boolean may be absent or different. Compare every other input."""
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False

    def active(raw):
        if RETIRED_ORDER_KEY in raw:
            check(type(raw[RETIRED_ORDER_KEY]) is bool, "INVALID_SWITCH")
        return {k: v for k, v in raw.items() if k != RETIRED_ORDER_KEY}

    return active(left) == active(right)


def validate_manual(payload):
    """Only the operator's Control channel accepts these scoped requests."""
    action = payload.get("action")
    check(action in MANUAL_ACTIONS.values(), "INVALID_CONTROL")
    cancel = action == "MANUAL_CANCEL"
    keys(payload, "action account_version plan_id" + (" order_id" if cancel else ""))
    identifier(payload["plan_id"])
    integer(payload["account_version"])
    if cancel:
        # A multi-leg ID can contain two identifiers. Attached targets use ~tp/...
        oid = payload["order_id"]
        check(
            isinstance(oid, str)
            and 0 < len(oid) <= 321
            and all(c.isalnum() or c in "._:-/~" for c in oid),
            "INVALID_ORDER",
        )


def validate_leg(p, batch=False, *, position_exit=False):
    if batch:
        keys(p, "qty limit_px execution intent_id", "rest_ttl_ms on_expiry")
        identifier(p["intent_id"])
    keys_required = ("qty", "execution", "limit_px")
    check(all(k in p for k in keys_required), "MISSING_LEG_FIELDS")
    positive(p["qty"])
    positive(p["limit_px"])
    check(p["execution"] in ("ALO", "IOC", "GTC"), "INVALID_EXECUTION")
    if p["execution"] == "IOC":
        check("rest_ttl_ms" not in p and "on_expiry" not in p, "INVALID_IOC_EXPIRY")
        return
    if position_exit and "rest_ttl_ms" not in p:
        check("on_expiry" not in p, "INVALID_EXPIRY")
        return
    integer(p.get("rest_ttl_ms"), minimum=1)
    expiry = p.get("on_expiry", {"action": "CANCEL_WAIT"})
    keys(expiry, "action", "limit_px until_ms")
    if expiry["action"] == "IOC_REMAINDER":
        positive(expiry.get("limit_px"))
        integer(expiry.get("until_ms"), minimum=1)
    else:
        check(expiry == {"action": "CANCEL_WAIT"}, "INVALID_EXPIRY")


MANAGEMENT_FIELDS = "cancel replace add reduce stop_mark_px restore_qty min_profit_usd trim"


def _nonempty(items):
    check(isinstance(items, list) and items, "INVALID_LEGS")
    return items


class NestedFieldError(ValueError):
    """Keep the failing group and index separate from the validator code."""

    def __init__(self, path, cause):
        super().__init__(str(cause))
        self.path = path


def _nested_keys(path, obj, required, optional=""):
    try:
        keys(obj, required, optional)
    except ValueError as exc:
        raise NestedFieldError(path, exc) from None


def validate_management(p, *, range_validator=None, position_targets=False):
    check(any(k in p for k in ("cancel", "replace", "add", "reduce", "stop_mark_px", "trim")), "EMPTY_PLAN")
    if p.get("trim") is not None:
        _nested_keys("trim", p["trim"], "mark_px qty")
        for value in p["trim"].values():
            check(isinstance(value, str), "INVALID_TRIM")
            positive(value, "INVALID_TRIM")
    refs = list(_nonempty(p["cancel"])) if "cancel" in p else []
    if "replace" in p:
        for index, leg in enumerate(_nonempty(p["replace"])):
            _nested_keys(f"replace.{index}", leg, "order_id execution limit_px", "rest_ttl_ms")
            check(leg["execution"] in ("ALO", "GTC"), "INVALID_REPLACEMENT")
            positive(leg["limit_px"])
            if "rest_ttl_ms" in leg or not position_targets:
                integer(leg.get("rest_ttl_ms"), minimum=1)
            refs.append(leg["order_id"])
    check(all(isinstance(ref, str) and ref for ref in refs), "INVALID_ORDER")
    check(len(refs) == len(set(refs)), "DUPLICATE_ORDER")
    for group in ("add", "reduce"):
        if group in p:
            # Only the model wire layer can supply a compact leg validator.
            # Commands accepted by the engine must always contain exact legs.
            if range_validator and isinstance(p[group], dict):
                range_validator(group.upper(), p[group])
                continue
            for index, leg in enumerate(_nonempty(p[group])):
                _nested_keys(f"{group}.{index}", leg, "qty execution limit_px", "rest_ttl_ms")
                validate_leg(leg, position_exit=position_targets and group == "reduce")
    for field in ("stop_mark_px", "restore_qty", "min_profit_usd"):
        if field in p:
            positive(p[field])
            check(field == "stop_mark_px" or "add" in p, "ADD_REQUIRED")


def validate_entry_trigger(trigger, *, mandate=False, diagnostics=False):
    """An explicit order mandate. A watch or a free text note is never one."""
    def invalid(key):
        return "INVALID_ENTRY_TRIGGER" + (":" + key if diagnostics else "")

    zone = isinstance(trigger, dict) and "zone" in trigger
    if zone:
        keys(trigger, "zone ttl_ms", "min_flow_pct")
    else:
        keys(trigger, "operator value ttl_ms", "then min_flow_pct" + (" close_tf on_close" if mandate else ""))
        if "close_tf" in trigger or "on_close" in trigger:
            check(trigger.get("close_tf") in ("5m", "15m", "1h") and (
                  ("then" in trigger and "on_close" not in trigger) or
                  ("then" not in trigger and trigger.get("on_close") is True)),
                  "INVALID_ENTRY_TRIGGER:close_tf")
    if "min_flow_pct" in trigger:
        pct = trigger["min_flow_pct"]
        check(type(pct) is int and 1 <= pct <= 100, invalid("min_flow_pct"))
    check(60_000 <= integer(trigger["ttl_ms"]) <= 3_600_000, "INVALID_TRIGGER_WINDOW")
    if zone:
        bounds = trigger["zone"]
        check(type(bounds) is list and len(bounds) == 2 and all(type(x) is str for x in bounds)
              and positive(bounds[0]) < positive(bounds[1]), invalid("zone"))
        return
    check(trigger["operator"] in (">=", "<="), invalid("operator"))
    check(type(trigger["value"]) is str, invalid("value"))
    previous = positive(trigger["value"])
    if "then" in trigger:
        steps = trigger["then"]
        check(type(steps) is list and 1 <= len(steps) <= 2, invalid("then"))
        down = trigger["operator"] == ">="
        for raw in steps:
            check(type(raw) is str, invalid("then"))
            level = positive(raw)
            check(level < previous if down else level > previous, invalid("then"))
            previous, down = level, not down


def validate_command(p):
    base = "command_id decision_id account_version config_version snapshot_id valid_until_ms action"
    # Guarded decisions can also manage rounds opened under an older order
    # policy. Their explicit state is always bound to the observed round.
    if "plan_state" in p:
        check(p.get("action") != "OPEN" and "plan_id" in p
              and p["plan_state"] in ("valid", "unknown", "invalid"), "BAD_PLAN_STATE")
        base += " plan_state plan_id"
    if "revoke_only" in p:
        check(p["revoke_only"] is True and p.get("action") in ("ADD", "MANAGE")
              and p.get("plan_state") in ("invalid", "unknown"), "BAD_PLAN_STATE")
        base += " revoke_only"
    keys(
        p,
        base,
        "order_id direction plan plan_id batch_id legs qty limit_px execution trigger leverage "
        "rest_ttl_ms on_expiry replaces_order_id intent_id release_reductions complete_entry position_policy " + MANAGEMENT_FIELDS,
    )
    for name in ("command_id", "decision_id", "snapshot_id", "plan_id", "intent_id", "batch_id"):
        if name in p:
            identifier(p[name])
    for name in ("account_version", "config_version", "valid_until_ms"):
        integer(p[name])
    action = p["action"]
    if "revoke_only" in p:
        keys(p, base)
        return
    if "position_policy" in p:
        check(supports_policy(p), "INVALID_POSITION_POLICY")
    if action == "MANAGE":
        keys(p, base + " plan_id", MANAGEMENT_FIELDS + " position_policy")
        check(not supports_policy(p, 10) or "restore_qty" not in p, "RESTORE_LIMIT")
        validate_management(p, position_targets=supports_policy(p, 5))
        return
    if action == "PROTECT":
        keys(p, base + " stop_mark_px")
        positive(p["stop_mark_px"])
        return
    if action in ("WAIT", "CANCEL"):
        keys(p, base + (" order_id" if action == "CANCEL" else ""))
        if action == "CANCEL":
            check(isinstance(p["order_id"], str) and p["order_id"], "INVALID_ORDER")
        return
    check(action in ("OPEN", "ADD", "REDUCE", "CLOSE"), "INVALID_ACTION")
    opt = "plan_id position_policy"
    if action == "REDUCE" and "release_reductions" in p:
        # A server-bound market trim can displace resting targets. Old journal
        # commands, ladders, replacement legs and expiry children cannot.
        check(
            p["release_reductions"] is True
            and p.get("execution") == "IOC"
            and "legs" not in p
            and "replaces_order_id" not in p,
            "INVALID_MARKET_REDUCTION",
        )
        opt += " release_reductions"
    if action == "ADD":
        opt += " stop_mark_px min_profit_usd"
        for name in ("stop_mark_px", "min_profit_usd"):
            if name in p:
                positive(p[name])
    if action == "OPEN":
        opt += " direction plan"
        if supports_policy(p, 6):
            opt += " leverage"
            entry_leverage(p.get("leverage"))
        if "trigger" in p:
            opt += " trigger"
            check(supports_policy(p, 4) and p.get("execution") == "IOC"
                  and not {"legs", "on_expiry", "rest_ttl_ms", "replaces_order_id"}.intersection(p),
                  "INVALID_ENTRY_TRIGGER")
            validate_entry_trigger(p["trigger"], mandate=(
                supports_policy(p, 11) and isinstance(p.get("plan"), dict) and "mandate" in p["plan"]
            ))
            check("min_flow_pct" not in p["trigger"] or supports_policy(p, 8), "INVALID_ENTRY_TRIGGER")
            check("zone" not in p["trigger"] or supports_policy(p, 9), "INVALID_ENTRY_TRIGGER")
        if "complete_entry" in p:
            check(p["complete_entry"] is True, "INVALID_ENTRY_POLICY")
            opt += " complete_entry"
        if supports_policy(p, 3):
            check(p.get("complete_entry"), "INVALID_ENTRY_POLICY")
            check("legs" not in p or (isinstance(p["legs"], list) and len(p["legs"]) == 1),
                  "SINGLE_ENTRY_REQUIRED")
        check(p.get("direction") in ("LONG", "SHORT"), "INVALID_DIRECTION")
        plan = p.get("plan")
        if supports_policy(p, 10):
            if isinstance(plan, dict) and "mandate" in plan:
                from .decision.authorization import validate_envelope
                keys(plan, "stop_mark_px mandate")
                validate_envelope(p)
            else:
                keys(plan, "stop_mark_px", "take_profit take_profits")
        else:
            keys(plan, "allow_adverse_add max_added_qty", "take_profit take_profits stop_mark_px risk_usd")
            check(
                type(plan["allow_adverse_add"]) is bool and decimal(plan["max_added_qty"]) >= 0,
                "INVALID_ADD_PLAN",
            )
        if "take_profits" in plan:
            check("take_profit" not in plan and "stop_mark_px" in plan, "INVALID_TAKE_PROFIT")
            for tp in _nonempty(plan["take_profits"]):
                keys(tp, "qty limit_px", "rest_ttl_ms")
                positive(tp["qty"])
                positive(tp["limit_px"])
                if "rest_ttl_ms" in tp or not supports_policy(p, 5):
                    integer(tp.get("rest_ttl_ms"), minimum=1)
        if "stop_mark_px" in plan or "risk_usd" in plan:
            positive(plan.get("stop_mark_px"))
            if supports_policy(p, 5):
                check("risk_usd" not in plan, "UNEXPECTED_RISK")
            else:
                positive(plan.get("risk_usd"))
        if "take_profit" in plan:
            tp = plan["take_profit"]
            keys(tp, "limit_px", "rest_ttl_ms")
            positive(tp["limit_px"])
            if "rest_ttl_ms" in tp or not supports_policy(p, 5):
                integer(tp.get("rest_ttl_ms"), minimum=1)
    position_exit = action in ("REDUCE", "CLOSE") and supports_policy(p, 5)
    if "legs" in p:
        keys(p, base + " plan_id batch_id legs", opt)
        check(isinstance(p["legs"], list) and p["legs"], "INVALID_LEGS")
        for leg in p["legs"]:
            validate_leg(leg, True, position_exit=position_exit)
        check(len({leg["intent_id"] for leg in p["legs"]}) == len(p["legs"]), "DUPLICATE_INTENT")
    else:
        keys(
            p,
            base + " qty limit_px execution",
            opt + " intent_id rest_ttl_ms on_expiry replaces_order_id",
        )
        validate_leg(p, position_exit=position_exit)
        if "replaces_order_id" in p:
            check(isinstance(p["replaces_order_id"], str) and p["replaces_order_id"], "INVALID_ORDER")


@dataclass(frozen=True)
class Event:
    event_id: str
    seq: int
    recv_ms: int
    kind: str
    payload: dict
    exchange_ms: int | None = None

    @classmethod
    def parse(cls, row, *, _archived=False):
        keys(row, "event_id seq recv_ms kind payload", "exchange_ms")
        identifier(row["event_id"])
        for k in ("recv_ms", "seq", "exchange_ms"):
            if k in row:
                integer(row[k])
        p, kind = row["payload"], row["kind"]
        check(isinstance(p, dict), "INVALID_PAYLOAD")
        if kind == "Command":
            validate_command(p)
        elif kind == "Init":
            Config.initial(p)
            if "position" in p:
                pos = p["position"]
                keys(pos, "qty entry_px")
                check(decimal(pos["qty"]) != ZERO, "ZERO_POSITION")
                positive(pos["entry_px"])
        elif kind == "ConfigChanged" and "contract_tiers" in p:
            keys(p, "contract_tiers")
            validate_tiers(p["contract_tiers"], whole=True)
        elif kind == "ConfigChanged" and "risk_profile" in p:
            keys(p, "risk_profile")
            keys(p["risk_profile"], " ".join(RISK_PROFILE_FIELDS))
        elif kind == "ConfigChanged":
            allowed = Config.mutable_fields()
            if _archived:
                allowed.add(RETIRED_ORDER_KEY)
            keys(p, "", " ".join(allowed))
            check(p, "EMPTY_CHANGE")
        elif kind == "StrategyChanged":
            keys(p, "previous preset paused flattened")
            keys(p["preset"], " ".join(STRATEGY_FIELDS))
            check(
                p["previous"] in STRATEGIES
                and p["preset"]["strategy"] in STRATEGIES
                and p["previous"] != p["preset"]["strategy"]
                and type(p["paused"]) is bool
                and type(p["flattened"]) is bool,
                "INVALID_STRATEGY_CHANGE",
            )
        elif kind == "Book":
            keys(p, "book_id bids asks")
            identifier(p["book_id"])
            for levels in (p["bids"], p["asks"]):
                check(isinstance(levels, list) and levels, "EMPTY_BOOK")
                for level in levels:
                    check(isinstance(level, list) and len(level) == 2, "INVALID_LEVEL")
                    positive(level[0])
                    positive(level[1])
        elif kind == "Mark":
            keys(p, "mark")
            positive(p["mark"])
        elif kind == "Trade":
            keys(p, "coin block_time tid aggressor px qty", "flow5")
            if "flow5" in p:
                flow = p["flow5"]
                check(type(flow) is list and len(flow) == 2 and all(
                    type(v) is str and decimal(v) >= 0 for v in flow
                ) and any(decimal(v) for v in flow), "INVALID_TRADE_FLOW")
            check(p["coin"] == "BTC" and p["aggressor"] in ("BUY", "SELL"), "INVALID_TRADE")
            identifier(p["tid"])
            integer(p["block_time"])
            positive(p["px"])
            positive(p["qty"])
        elif kind == "FundingSettled":
            keys(p, "settlement_ms oracle_px rate")
            integer(p["settlement_ms"])
            check(p["settlement_ms"] <= row["recv_ms"], "FUTURE_FUNDING")
            positive(p["oracle_px"])
            decimal(p["rate"])
        elif kind == "Gap":
            keys(p, "stream active", "conflict transport")
            if "transport" in p:
                check(p["active"] and "conflict" not in p and (
                    p["transport"] in ("CONNECTIONCLOSEDOK", "CONNECTIONCLOSEDERROR") or
                    (p["stream"] == "Trade" and p["transport"] == "PRECONNECT_TRADES")
                ), "INVALID_STREAM")
            check(
                (
                    p["stream"] in ("Mark", "Book", "Trade")
                    or (p["stream"] == "FundingSettled" and p.get("conflict") is True)
                )
                and type(p["active"]) is bool,
                "INVALID_STREAM",
            )
            if "conflict" in p:
                check(p["conflict"] is True and p["active"], "INVALID_CONFLICT")
        elif kind == "Control" and p.get("action") in MANUAL_ACTIONS.values():
            validate_manual(p)
        elif kind == "Control" and p.get("action") == "REVIEW_EXPIRED":
            keys(p, "action plan_id")
            identifier(p["plan_id"])
        elif kind == "Control":
            keys(p, "action")
            check(
                p["action"] in ("PAUSE", "RESUME", "FLATTEN_STOP", "FLATTEN_SWITCH", "MODEL_OFFLINE"),
                "INVALID_CONTROL",
            )
        elif kind == "Expense":
            keys(p, "source item_id amount")
            identifier(p["source"])
            identifier(p["item_id"])
            positive(p["amount"])
        elif kind == "Receipt":
            keys(p, "order_id cumulative_qty", "fill_id qty px fee")
            check(
                isinstance(p["order_id"], str) and decimal(p["cumulative_qty"]) >= 0, "INVALID_RECEIPT"
            )
            if "fill_id" in p:
                check(isinstance(p["fill_id"], str), "INVALID_RECEIPT")
                positive(p.get("qty"))
                positive(p.get("px"))
                decimal(p.get("fee"))
            else:
                keys(p, "order_id cumulative_qty")
        elif kind == "Clock":
            keys(p)
        else:
            raise ValueError("INVALID_EVENT")
        return cls(**deepcopy(row))


@dataclass(frozen=True)
class Config:
    initial_cash: Decimal
    sz_decimals: int
    min_notional: Decimal
    maker_rate: Decimal
    taker_rate: Decimal
    leverage: Decimal
    tiers: list
    exposure_target: Decimal
    exposure_hard: Decimal
    risk_target: dict
    risk_buffer: dict
    stop_distance_usd: Decimal
    stress_bps: Decimal
    funding_reserve: Decimal
    order_latency_ms: int
    cancel_latency_ms: int
    stale_ms: int
    exit_slippage_bps: Decimal
    strategy: str | None = None
    first_multiple: Decimal = ZERO
    adverse_limit: int = 0

    @classmethod
    def initial(cls, payload):
        """Execution policy belongs to the journal, never to mutable strategy settings."""
        version = payload.get("execution_version", 1)
        check(type(version) is int and version in (1, 2), "INVALID_EXECUTION_VERSION")
        options = {k: v for k, v in payload.items() if k not in ("position", "execution_version")}
        if "strategy" in options:
            check(version == 2 and "position" not in payload, "STRATEGY_REQUIRES_FLAT_V2")
            check(options["strategy"] in STRATEGIES, "INVALID_STRATEGY")
        return cls.parse(options), version

    @classmethod
    def mutable_fields(cls):
        # A resumed JournalConfig may have extra read-only evidence.
        return {f.name for f in fields(Config)} - {
            "initial_cash",
            "sz_decimals",
            "tiers",
            "min_notional",
            "strategy",
            "first_multiple",
            "adverse_limit",
        }

    @classmethod
    def parse(cls, data):
        required = [
            f.name for f in fields(Config) if f.name not in ("strategy", "first_multiple", "adverse_limit")
        ]
        keys(data, " ".join(required), "strategy first_multiple adverse_limit " + RETIRED_ORDER_KEY)
        args = deepcopy(data)
        args.setdefault("first_multiple", ZERO)
        if args.get("strategy") is None:
            args.setdefault("adverse_limit", 0)
        else:
            check("adverse_limit" in args, "MISSING_FIELD:adverse_limit")
        for f in fields(Config):
            if f.type is Decimal:
                args[f.name] = decimal(args[f.name])
            elif f.type is int:
                integer(args[f.name])
        if RETIRED_ORDER_KEY in args:
            check(type(args[RETIRED_ORDER_KEY]) is bool, "INVALID_SWITCH")
            cfg = JournalConfig(**args)
        else:
            cfg = Config(**args)
        lot(cfg.sz_decimals)
        check(0 < cfg.exposure_target < cfg.exposure_hard and cfg.leverage > 0, "INVALID_EXPOSURE")
        check(cfg.initial_cash > 0 and cfg.min_notional > 0 and cfg.stale_ms > 0, "INVALID_CONFIG")
        if cfg.strategy is None:
            check(cfg.stop_distance_usd > 0, "INVALID_STOP_DISTANCE")
            check(cfg.first_multiple == 0 and cfg.adverse_limit == 0, "INVALID_STRATEGY")
        else:
            check(cfg.strategy in STRATEGIES, "INVALID_STRATEGY")
            check(0 < cfg.first_multiple <= cfg.exposure_target, "INVALID_FIRST_LIMIT")
            check(cfg.stop_distance_usd == 0, "CONFLICTING_PROTECTION")
        check(0 <= cfg.taker_rate < 1 and -1 < cfg.maker_rate < 1, "INVALID_FEE")
        check(
            0 <= cfg.stress_bps < 10000
            and 0 <= cfg.exit_slippage_bps < 10000
            and cfg.funding_reserve >= 0,
            "INVALID_RESERVE",
        )
        validate_tiers(cfg.tiers, whole=bool(cfg.strategy))
        for obj, mode in [(cfg.risk_target, "equity_fraction"), (cfg.risk_buffer, "target_fraction")]:
            keys(obj, "mode value")
            check(obj["mode"] in ("fixed_usd", mode), "INVALID_RISK_MODE")
            check(decimal(obj["value"]) >= 0, "INVALID_RISK_VALUE")
        positive(cfg.risk_target["value"])
        if cfg.strategy:
            check(
                cfg.risk_target["mode"] == "equity_fraction"
                and positive(cfg.risk_target["value"]) <= 1
                and decimal(cfg.risk_buffer["value"]) == 0,
                "INVALID_STRATEGY_RISK",
            )
        return cfg

    @property
    def contract_leverage(self):
        """Smallest-notional tier. Config.leverage is only for legacy rounds."""
        return int(positive(self.tiers[0]["maxLeverage"]))

    def changed(self, patch):
        keys(patch, "", " ".join(self.mutable_fields()))
        return self.parse(vars(self) | patch)

    def with_risk_profile(self, profile):
        keys(profile, " ".join(RISK_PROFILE_FIELDS))
        check(self.strategy and self.strategy == profile["strategy"], "STRATEGY_MISMATCH")
        changed = Config.parse(vars(self) | profile)
        with localcontext(CONTEXT):
            check(
                changed.exposure_hard == changed.exposure_target * Decimal("1.10"),
                "INVALID_RISK_PROFILE",
            )
        return changed

    def budget(self, equity):
        target = decimal(self.risk_target["value"])
        if self.risk_target["mode"] == "equity_fraction":
            target *= equity
        buffer = decimal(self.risk_buffer["value"])
        if self.risk_buffer["mode"] == "target_fraction":
            buffer *= target
        return target, buffer


@dataclass(frozen=True)
class JournalConfig(Config):
    """Byte-compatible config for old checkpoints only. Never used for live limits."""

    allow_multiple_resting_orders: bool = True
