"""Explicit hand-off from a completed proposal session into the paper journal.

Only the local planner builds these commands. The model never supplies the
envelope. Its checksum detects inconsistent copies, it is not a credential.
"""
from copy import deepcopy
from dataclasses import asdict, replace
from decimal import Decimal

from fly.market.model import canonical, digest
from fly.model import check, integer, keys, validate_command
from fly.precision import decimal
from .planning import PLAN_CONTEXT, Planning, wave_proposal_id
from .proposal import BASELINES, SCHEMA, conditions, validate
from .plan_cost import quote
from .protocol import aligned
from .wave_evidence import validate_packet, validate_use


_CONTEXT = [*PLAN_CONTEXT, "id", "trade_ms", "last_trade", "funding_rate"]


def _trade_stamp(hl, proposal):
    """Bind exact 5m amounts at this cut only. Never infer them from a rounded percentage."""
    stamp = hl.get("health", {}).get("trade", {})
    result = {k: stamp.get(k) for k in ("status", "exchange_ms")}
    path = proposal.get("trigger", {})
    if "min_flow_pct" in path and "then" not in path and "close_tf" not in path:
        bucket = hl.get("flow", {}).get("seconds", {}).get("300", {})
        if bucket.get("full_history") is True and "buy_btc" in bucket and "sell_btc" in bucket:
            buy, sell = decimal(bucket["buy_btc"]), decimal(bucket["sell_btc"])
            if buy >= 0 and sell >= 0 and (buy or sell):
                result["flow5"] = [format(v, "f") for v in (buy, sell)]
    return result


def _cut(state, seq):
    """Bind the command to the actual cut, including non-versioned price events."""
    return digest(dict(seq=seq, execution=state.execution_version, config=asdict(state.config),
                       account=asdict(state.account), gaps=sorted(state.gaps),
                       mark=state.mark, mark_ms=state.mark_ms, trade_ms=state.trade_ms,
                       book=asdict(state.book) if state.book else None, book_ms=state.book_ms))


def _command(proof):
    p, f = proof["proposal"], proof["context"]
    retry = f["retry"]
    plan_id = f["retry_plan_id"] if retry and retry["direction"] == p["direction"] else None
    snapshot = proof["delivery_id"][2:] if "delivery_id" in proof else f["market_id"]
    return dict(command_id=proof.get("delivery_id", "p1." + f["id"]), decision_id=f["id"], snapshot_id=snapshot,
                account_version=proof.get("funding_version", f["account_version"]), config_version=f["config_version"],
                valid_until_ms=f["now"] + p["ttl_ms"], action="OPEN", position_policy=11,
                plan_id=plan_id or f["id"], complete_entry=True,
                plan=dict(stop_mark_px=p["stop_mark_px"], mandate=proof),
                **{k: p[k] for k in ("direction", "qty", "leverage", "limit_px", "execution",
                                      "rest_ttl_ms", "trigger") if k in p})


def validate_envelope(command):
    try:
        proof = command["plan"]["mandate"]
        keys(proof, "proposal context references conditions received_ms trade_stamp cut_hash request_hash quote_hash seal",
             "delivery_id funding_version")
        if "delivery_id" in proof:
            cid = proof["delivery_id"]
            check(type(cid) is str and cid.startswith("d-") and len(cid) == 66
                  and all(c in "0123456789abcdef" for c in cid[2:]), "INVALID_MANDATE")
        f, p = proof["context"], proof["proposal"]
        if "funding_version" in proof:
            check("delivery_id" in proof and integer(proof["funding_version"]) > integer(f["account_version"]),
                  "INVALID_MANDATE")
        keys(f, " ".join(_CONTEXT), "baseline wave wave_basis")
        check("baseline" not in f or f["baseline"] in BASELINES, "INVALID_MANDATE")
        if "wave" in f or "wave_basis" in f:
            check(f.get("baseline") not in ("A", "B"), "INVALID_MANDATE")
            validate_packet(f["wave"], f["market_id"], f["now"])
            check(f["id"] == wave_proposal_id(f), "INVALID_MANDATE")
        if "wave" in p:
            validate_use(p["wave"], f["wave"], p["action"])
        keys(proof["trade_stamp"], "status exchange_ms", "flow5")
        if "flow5" in proof["trade_stamp"]:
            flow = proof["trade_stamp"]["flow5"]
            check(type(flow) is list and len(flow) == 2 and all(
                type(v) is str and decimal(v) >= 0 for v in flow
            ) and any(decimal(v) for v in flow), "INVALID_MANDATE")
        integer(proof["received_ms"])
        integer(f["now"])
        integer(f["deadline_ms"])
        integer(f["plan_version"])
        check(f["schema"] == SCHEMA and f["plan_version"] == 1 and p["action"] == "OPEN"
              and p["id"] == f["id"] and f["id"].startswith("proposal-")
              and f["now"] <= proof["received_ms"] < f["deadline_ms"]
              and digest({k: v for k, v in proof.items() if k != "seal"}) == proof["seal"]
              and canonical(_command(proof)) == canonical(command), "INVALID_MANDATE")
    except (KeyError, TypeError, AttributeError, ArithmeticError, ValueError):
        raise ValueError("INVALID_MANDATE") from None


def authorize(session, current, *, at_ms):
    """Return a detached, idempotent command. No orders until engine admission."""
    check(type(session) is Planning, "NOT_PROPOSED")
    audit = session.audit
    attempt = audit["attempts"][-1] if audit["attempts"] else {}
    check(attempt.get("status") == "PROPOSED" and attempt["quote"]["approved"], "NOT_PROPOSED")
    frame, state = current.capture()
    check(canonical(frame) == canonical(audit["frame"]), "PLANNING_CONTEXT_CHANGED")
    if "wave" in frame:
        check(frame["market_hash"] == digest(current.market), "PLANNING_CONTEXT_CHANGED")
    integer(at_ms, minimum=attempt["received_ms"])
    check(at_ms < frame["deadline_ms"], "SNAPSHOT_EXPIRED")
    p = attempt["proposal"]
    check(at_ms + state.config.order_latency_ms < frame["now"] + p["ttl_ms"], "PROPOSAL_EXPIRED")
    basis = p["basis_tf"] + ".close"
    # Do not incorporate the conversion clock. Redelivery of one accepted
    # answer must produce identical command bytes, even after a delay.
    proof = dict(proposal=p, cut_hash=_cut(state, state.seq),
                 trade_stamp=_trade_stamp(current.market["venues"]["hl"], p),
                 context={k: audit["frame"][k] for k in _CONTEXT},
                 references=attempt["references"] | {basis: audit["frame"]["evidence"]["anchors"][basis]},
                 conditions=attempt["conditions"], received_ms=attempt["received_ms"],
                 request_hash=attempt["request_hash"], quote_hash=digest(attempt["quote"]))
    for key in ("baseline", "wave", "wave_basis"):
        if key in frame:
            proof["context"][key] = audit["frame"][key]
    proof["seal"] = digest(proof)
    command = _command(proof)
    validate_command(command)
    return command


def deliver(session, original, state, market, *, at_ms, command_id, funding_version=None):
    """Re-price only the execution cut. The proposal, references and absolute TTL stay fixed."""
    command = authorize(session, original, at_ms=at_ms)
    proof = command["plan"]["mandate"]
    f, p = proof["context"], proof["proposal"]
    if funding_version is not None and funding_version != f["account_version"]:
        # Preserve the exact original context (including the wave binding).
        proof["funding_version"] = funding_version
    check(state.version == proof.get("funding_version", f["account_version"])
          and state.config_version == f["config_version"]
          and state.config == original.state.config and state.account == original.state.account,
          "PLANNING_CONTEXT_CHANGED")
    check(aligned(state, market), "STALE_EXECUTION")
    hl = market["venues"]["hl"]
    proof["trade_stamp"] = _trade_stamp(hl, p)
    last_px = hl.get("flow", {}).get("last_px")
    f.update(trade_ms=state.trade_ms, last_trade=str(last_px) if last_px is not None else None)
    if hl.get("health", {}).get("funding", {}).get("status") == "ok":
        rate = hl.get("context", {}).get("funding")
        # Keep the same fixed-point wire representation as the planning frame.
        # str(Decimal("0.000000761")) would fail the strict decimal parser.
        f["funding_rate"] = format(rate, "f") if isinstance(rate, Decimal) else rate
    trial = quote(state, p, funding_rate=f["funding_rate"])
    check(trial["approved"], trial["reason"])
    proof.update(cut_hash=_cut(state, state.seq), quote_hash=digest(trial), delivery_id=command_id)
    proof.pop("seal")
    proof["seal"] = digest(proof)
    command = _command(proof)
    validate_command(command)
    return command


def admit(s, command, previous_seq):
    """Recheck against actual ledger and executable prices at event delivery."""
    proof = command["plan"]["mandate"]
    f, p = proof["context"], proof["proposal"]
    check(proof["received_ms"] <= s.now < f["deadline_ms"], "SNAPSHOT_EXPIRED")
    check(proof["cut_hash"] == _cut(s, previous_seq), "PLANNING_CONTEXT_CHANGED")
    check(s.now + s.config.order_latency_ms < command["valid_until_ms"], "PROPOSAL_EXPIRED")
    check(f["strategy"] == s.config.strategy, "STALE_DECISION")
    if "trigger" in p:
        check(s.trade_ms == f["trade_ms"], "STALE_EXECUTION")
    hl = dict(health=dict(trade=dict(proof["trade_stamp"], age_ms=s.now - s.trade_ms)),
              flow=dict(last_px=f["last_trade"]))
    frame = dict(f, actions=["OPEN"], evidence=dict(anchors=proof["references"]))
    try:
        # Pre-upgrade commands keep their original next-print-only semantics.
        check_price_now = "at_admission" in proof["conditions"]["entry"]
        frame["check_price_now"] = check_price_now
        resolved = validate(p, frame, s, dict(venues=dict(hl=hl)))
        # Existing sealed paths retain their original hard gap policy.
        legacy = ("pause_before_first_close" not in proof["conditions"]["entry"]
                  and not p.get("trigger", {}).get("on_close"))
        check(conditions(p, resolved, legacy_close=legacy, check_price_now=check_price_now,
                         gtc_book_wait="gtc_book_wait" in proof["conditions"]["entry"],
                         sequenced_close="sequenced_close" in proof["conditions"]["invalidation"])
              == proof["conditions"], "INVALID_MANDATE")
    except (TypeError, KeyError, AttributeError, ArithmeticError):
        raise ValueError("INVALID_MANDATE") from None
    result = quote(s, p, funding_rate=f["funding_rate"])
    check(result["approved"], result.get("reason", "RISK"))
    check(digest(result) == proof["quote_hash"], "QUOTE_CHANGED")
    return dict(deepcopy(proof), revision=1, revoked="", add_ids=[])


def recheck(s):
    """Price the authorized group at actual entry, never re-arm a hit path."""
    m = s.plan.mandate
    trial = {k: v for k, v in m["proposal"].items() if k != "trigger"}
    result = quote(replace(s, plan=None, orders={}), trial, funding_rate=m["context"]["funding_rate"])
    check(result["approved"], result["reason"])
