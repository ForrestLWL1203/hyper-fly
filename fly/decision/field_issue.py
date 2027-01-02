"""Bounded, non-executable diagnostics for rejected decision objects."""

from hashlib import sha256
import re


_ACTIONS = frozenset("WAIT OPEN ADD REDUCE CLOSE CANCEL PROTECT MANAGE".split())
_NAMES = frozenset("""
    id action why review next_min watch style_use review_vote plan_state ttl_ms
    direction plan invalid_if basis_tf horizon_min trigger operator value then zone close_tf on_close min_flow_pct setup change cancel_other metric check venue
    legs qty limit_px execution rest_ttl_ms on_expiry until_ms replaces_order_id
    allow_adverse_add max_added_qty take_profit take_profits stop_mark_px risk_usd min_profit_usd
    lo hi count mode targets order_id review_after_cancel cancel replace add reduce trim
    restore_qty mark_px symbol side leverage price size stop_loss stop_px type reduce_only
""".split())
_KINDS = dict(extra="多余字段", missing="缺少字段", object="应为对象", text="应为字符串",
              integer="应为整数", range="超出允许范围", invalid="字段无效", conflict="字段冲突")


def field_name(name):
    # Unrecognized keys may contain private data or instructions. Keep only a
    # stable identifier so repeated appearances can still be correlated.
    if name in _NAMES:
        return name
    return "other_" + sha256(name.encode("utf-8", "surrogatepass")).hexdigest()[:12]


class FieldError(ValueError):
    """Preserve the validator's public error code, never its untrusted input."""

    def __init__(self, code, kind, path):
        super().__init__(code)
        self.kind = kind
        self.path = path


class ExitCorrection(ValueError):
    """A correctly bound single IOC whose size or price needs new authorization."""

    @property
    def issue(self):
        return "CLOSE:invalid:limit_px" if str(self) == "PRICE_PRECISION" else "CLOSE:invalid:qty"


def nested_error(exc, path, *, code=None):
    """Translate model.keys failures before they cross the provider boundary."""
    cause, _, name = str(exc).partition(":")
    code = code or cause
    if cause == "EXPECTED_OBJECT":
        return FieldError(code, "object", path)
    if cause in ("UNKNOWN_FIELD", "MISSING_FIELD"):
        kind = "extra" if cause == "UNKNOWN_FIELD" else "missing"
        return FieldError(code, kind, path + "." + field_name(name))
    return FieldError(code, "invalid", path)


def check_fields(obj, allowed, path="", *, exact=False):
    if not isinstance(obj, dict):
        raise FieldError("INVALID_FIELDS", "object", path)
    prefix = path + "." if path else ""
    if extra := obj.keys() - allowed:
        raise FieldError("INVALID_FIELDS", "extra", prefix + field_name(min(extra)))
    if exact and (missing := allowed - obj.keys()):
        raise FieldError("INVALID_FIELDS", "missing", prefix + min(missing))


def describe(issue, *, feedback=False):
    """Validate even on reads from the journal. Array indices are zero-based."""
    if not isinstance(issue, str) or not 0 < len(issue) <= 120:
        return None
    action, _, rest = issue.partition(":")
    kind, _, path = rest.partition(":")
    if action not in _ACTIONS or kind not in _KINDS or not path:
        return None
    label = action
    for part in path.split("."):
        if part in _NAMES:
            label += "." + part
        elif re.fullmatch(r"[0-9]{1,6}", part):
            label += "[" + part + "]"
        elif re.fullmatch("other_[a-f0-9]{12}", part):
            label += ".未知字段" + ("" if feedback else "#" + part[6:])
        else:
            return None
    return f"{_KINDS[kind]} {label}"


def leg_issue(obj, executions, *, position_exit=False):
    """Shared by the initial shape check and diagnostics for the same reply."""
    legs = obj.get("legs", [obj])
    if not isinstance(legs, list) or not legs:
        return "invalid", "legs"
    for index, leg in enumerate(legs):
        prefix = f"legs.{index}." if "legs" in obj else ""
        if not isinstance(leg, dict):
            return "object", f"legs.{index}"
        if leg.get("execution") not in executions:
            return ("invalid" if "execution" in leg else "missing"), prefix + "execution"
        for key in ("qty", "limit_px"):
            if not isinstance(leg.get(key), str):
                return ("text" if key in leg else "missing"), prefix + key
        if leg["execution"] in ("ALO", "GTC") and type(leg.get("rest_ttl_ms")) is not int:
            if position_exit and "rest_ttl_ms" not in leg and "on_expiry" not in leg:
                continue
            return ("integer" if "rest_ttl_ms" in leg else "missing"), prefix + "rest_ttl_ms"
    return None


def diagnose(error, obj):
    """Only called after the gateway's full raw and decoded credential scans."""
    code = str(error)
    if isinstance(error, FieldError):
        kind, path = error.kind, error.path
    elif code == "MISSING_LEG":
        kind, path = leg_issue(obj, ("IOC", "ALO", "GTC")) or ("invalid", "legs")
    elif code == "MISSING_OPEN":
        path = "direction" if obj.get("direction") not in ("LONG", "SHORT") else "plan"
        kind = ("invalid" if path == "direction" else "object") if path in obj else "missing"
    elif code in ("MISSING_STOP", "MISSING_RISK", "MISSING_ORDER", "INVALID_STOP", "INVALID_RISK"):
        key = {"STOP": "stop_mark_px", "RISK": "risk_usd", "ORDER": "order_id"}[code.split("_")[1]]
        nested = obj.get("action") == "OPEN"
        path = ("plan." if nested else "") + key
        parent = obj.get("plan") if nested else obj
        if not isinstance(parent, dict):
            return None
        kind = "missing" if key not in parent else "invalid" if isinstance(parent[key], str) else "text"
    elif code in ("MISSING_PLAN_STATE", "INVALID_NEXT_MIN", "MISSING_TTL"):
        path = {"MISSING_PLAN_STATE": "plan_state", "INVALID_NEXT_MIN": "next_min",
                "MISSING_TTL": "ttl_ms"}[code]
        kind = "invalid" if path in obj else "missing"
        if code == "INVALID_NEXT_MIN" and path in obj:
            kind = "range" if type(obj[path]) is int else "integer"
    elif code == "MISSING_TEXT":
        extra = {"OPEN": ["invalid_if"], "WAIT": ["review"]}.get(obj.get("action"), [])
        path = next((k for k in ["why", *extra] if not isinstance(obj.get(k), str) or not obj[k].strip()), None)
        if not path:
            return None
        kind = "missing" if path not in obj else "invalid" if isinstance(obj[path], str) else "text"
    else:
        return None
    issue = f"{obj.get('action')}:{kind}:{path}"
    return issue if describe(issue) else None
