"""Only the page's filters cross the wire. Page sizes are fixed by the server."""

import re
from urllib.parse import parse_qs
from fly.strategies import STRATEGIES

ROUTES = {
    "dashboard": {"strategy"},
    "status": {"view"},
    "events": {"view"},
    "settings": set(),
    "account": set(),
    "credential-wrap-key": set(),
    "root-prompt": {"strategy"},
    "exposure": set(),
    "position": {"id"},
    "decision": {"id"},
    "positions": {"kind", "page", "days", "side", "focus"},
    "decisions": {"kind", "page", "days", "until"},
}


def filters(route, raw, controlled):
    if len(raw) > 1024:
        raise ValueError
    values = parse_qs(raw, strict_parsing=True, keep_blank_values=True, max_num_fields=5)
    if set(values) - ROUTES[route] or any(len(v) != 1 for v in values.values()):
        raise ValueError
    fields = {k: v[0] for k, v in values.items()}
    if fields.get("view", "positions") not in ("positions", "decisions", "settings", "account"):
        raise ValueError
    if route == "root-prompt":
        if fields.get("strategy") not in STRATEGIES:
            raise ValueError
    elif "strategy" in fields and (controlled or fields["strategy"] not in STRATEGIES):
        raise ValueError
    if route in ("position", "decision") and "id" not in fields:
        raise ValueError
    for key in ("id", "focus"):
        if key in fields and not re.fullmatch(r"[\w.:\-]{1,200}", fields[key]):
            raise ValueError
    if "focus" in fields and len(fields) != 1:
        raise ValueError
    if "page" in fields and not re.fullmatch("[1-9][0-9]{0,5}", fields["page"]):
        raise ValueError
    if "until" in fields and not re.fullmatch("[1-9][0-9]{0,14}", fields["until"]):
        raise ValueError
    if fields.get("days", "0") not in ("0", "1", "7", "30"):
        raise ValueError
    if "side" in fields and fields["side"] not in ("LONG", "SHORT"):
        raise ValueError
    kinds = (
        ("all", "active", "closed")
        if route == "positions"
        else ("all", "trades", "WAIT", "REVIEW", "issues", "PLAN", "HOLD", "CLOSE", "PROGRAM", "SKIP")
    )
    if fields.get("kind", "all") not in kinds:
        raise ValueError
    return fields
