"""Bind optional range instructions once to the exact orders in a frozen paper cut."""

from fly.execution_plan import check_capacity
from fly.model import check, supports_policy
from fly.precision import decimal
from .range_legs import expand, validate_spec


# Set to 0 to stop offering ranges on new snapshots. Already admitted commands
# consist entirely of ordinary legs and need no feature switch for recovery.
VERSION = 1


def capability(p, actions, *, held, resting):
    if not (VERSION and p.get("strategy") and p.get("execution_plan") == 1
            and supports_policy(p, 2) and p.get("order_plan") and resting):
        return None
    kinds = []
    if "OPEN" in actions:
        kinds.append("TP")
    if held and (("ADD" in actions and not p["add_replacement_only"])
                 or ("MANAGE" in actions and p.get("can_increase"))):
        kinds.append("ADD")
    if held and ("REDUCE" in actions or "MANAGE" in actions):
        kinds.append("REDUCE")
    return {"v": VERSION, "kinds": kinds} if kinds else None


def offered(p):
    """Only the capability recorded at issue time can be used or advertised."""
    if (p.get("strategy") and p.get("execution_plan") == 1 and p.get("order_plan") == 1
            and supports_policy(p, 2)):
        return p.get("range_plan")
    return None


def validate_range(item, kind, spec, *, path="legs"):
    """Check shape on the provider boundary. Only the ledger owner expands it."""
    cap = item.get("range_plan") or {}
    check(item.get("strategy") and item.get("execution_plan") == 1 and isinstance(cap, dict)
          and cap.get("v") == 1 and kind in cap.get("kinds", ()), "NOT_ALLOWED")
    fields = spec.copy()
    if kind in ("ADD", "REDUCE"):
        if "mode" in fields:
            check(fields.pop("mode") in ("APPEND", "REPLACE"), "INVALID_RANGE_MODE")
        if "targets" in fields:
            refs = fields.pop("targets")
            check(isinstance(refs, list) and all(
                isinstance(ref, str) and ref and ref.isascii() and ref.isprintable()
                for ref in refs), "INVALID_RANGE_TARGET")
    validate_spec(fields, attached=kind == "TP", path=path,
                  position_exit=item.get("position_targets") == 1 and kind in ("TP", "REDUCE"))


def _targets(spec, kind, f, state, data):
    """Resolve only echoed short IDs. Never infer a replacement from a price."""
    p = f["protocol"]
    active = {
        o.order_id for o in state.live() if o.plan_id == f["plan_id"] and o.can_rest
        and o.origin != "GUARD"
        and (o.reduce_only if kind == "REDUCE" else state.plan.counts_as_add(o))
    }
    mode = spec.pop("mode", None)
    check(mode or not active, "RANGE_MODE_REQUIRED")
    if mode != "REPLACE":
        check("targets" not in spec, "INVALID_RANGE_TARGET")
        check(not any(p["cancel"].get(ref) in active for ref in data.get("cancel", ())),
              "RANGE_APPEND_CONFLICT")
        return mode or "NEW", []
    check(data["action"] == "MANAGE", "RANGE_REPLACE_NEEDS_MANAGE")
    check(spec.get("targets"), "RANGE_TARGET_REQUIRED")
    groups = f["ledger"].get("order_groups", {})
    ids, seen = [], set()
    for target in spec.pop("targets"):
        for ref in groups.get(target, (target,)):
            oid = p["cancel"].get(ref)
            check(oid in active and state.orders[oid].status != "CANCEL_PENDING", "INVALID_RANGE_TARGET")
            check(oid not in seen, "DUPLICATE_ORDER")
            ids.append(ref)
            seen.add(oid)
    # validate_command also checks overlap with explicit cancel and replace
    # after all refs have been resolved. No cancellation is sent during binding.
    data.setdefault("cancel", []).extend(ids)
    return mode, [p["cancel"][ref] for ref in ids]


def bind_ranges(data, f, state):
    """Convert one range per purpose to a list, retaining compact audit evidence."""
    action = data["action"]
    groups = []
    if action == "MANAGE":
        groups.extend(((data, "add", "ADD"), (data, "reduce", "REDUCE")))
    elif action == "OPEN":
        groups.append((data["plan"], "take_profits", "TP"))
    elif action in ("ADD", "REDUCE"):
        groups.append((data, "legs", action))
    pending = []
    for owner, field, kind in groups:
        spec = owner.get(field)
        if not isinstance(spec, dict):
            continue
        if action == "OPEN":
            long = data["direction"] == "LONG"
            mode, targets = "NEW", []
        else:
            long = decimal(f["protocol"]["position"]) > 0
            mode, targets = _targets(spec, kind, f, state, data)
        pending.append((owner, field, kind, mode, targets, long if kind == "ADD" else not long))
    if "order_workspace" in f["protocol"]:
        check_capacity(state, data, refs=f["protocol"]["cancel"])
    notes = []
    for owner, field, kind, mode, targets, buy in pending:
        spec = owner[field]
        owner[field] = expand(
            spec, is_buy=buy, sz_decimals=f["protocol"]["sz_decimals"], attached=kind == "TP",
            position_exit=f["protocol"].get("position_targets") == 1 and kind in ("TP", "REDUCE"),
        )
        notes.append(dict(spec, v=1, kind=kind, mode=mode, targets=targets,
                          execution=spec.get("execution", "GTC")))
    return notes
