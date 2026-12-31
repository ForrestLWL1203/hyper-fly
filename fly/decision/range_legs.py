"""Expand a single authorized range into ordinary, unbound exact order legs."""

from decimal import localcontext

from fly.market.model import canonical
from fly.model import MODEL_REQUEST_BYTES, check, integer
from fly.precision import CONTEXT, lot, positive, quantize_perp_price

from .field_issue import check_fields
from .legs import _price, _size


_FIELDS = {"lo", "hi", "qty", "count", "rest_ttl_ms"}
# Match the model gateway's input byte budget without importing the gateway
# (which itself depends on the decision protocol). This is per expansion.
_MAX_BYTES = MODEL_REQUEST_BYTES


def validate_spec(spec, *, attached=False, position_exit=False, path="legs") -> None:
    """Validate the wire fields alone, without assuming an instrument or side."""
    check(type(attached) is bool, "INVALID_FIELDS")
    fields = _FIELDS if attached else _FIELDS | {"execution"}
    if position_exit and (attached or isinstance(spec, dict) and "rest_ttl_ms" not in spec):
        fields = fields - {"rest_ttl_ms"}
    check_fields(spec, fields, path, exact=True)
    integer(spec["count"], minimum=2)
    if "rest_ttl_ms" in spec:
        integer(spec["rest_ttl_ms"], minimum=1)
    if not attached:
        check(spec["execution"] in ("GTC", "ALO"), "INVALID_EXECUTION")
    check(isinstance(spec["lo"], str) and isinstance(spec["hi"], str), "INVALID_PRICE")
    lo = positive(spec["lo"], "INVALID_PRICE")
    hi = positive(spec["hi"], "INVALID_PRICE")
    check(lo < hi, "INVALID_RANGE")
    check(isinstance(spec["qty"], str), "INVALID_SIZE")
    positive(spec["qty"], "INVALID_SIZE")


def expand(spec, *, is_buy, sz_decimals, attached=False, position_exit=False) -> list[dict]:
    """Return aggressive price first. is_buy describes the legs, including attached TPs.

    No book, account or clock is read here. The caller still validates the entire
    resulting group, including available quantity, timing and admission risk.
    """
    check(type(is_buy) is bool, "INVALID_FIELDS")
    validate_spec(spec, attached=attached, position_exit=position_exit)
    count = spec["count"]
    common = {"rest_ttl_ms": spec["rest_ttl_ms"]} if "rest_ttl_ms" in spec else {}
    if not attached:
        common["execution"] = spec["execution"]

    # All fields are ASCII. A comma per leg plus one byte accounts for both
    # brackets. Check the shortest possible list before doing any per-leg work.
    overhead = len(canonical(dict(limit_px="", qty="", **common))) + 1
    size = 1 + count * overhead
    check(size + 2 * count <= _MAX_BYTES, "RANGE_TOO_LARGE")

    with localcontext(CONTEXT):
        unit = lot(sz_decimals)
        lo = _price(spec["lo"], sz_decimals, is_buy=is_buy)
        hi = _price(spec["hi"], sz_decimals, is_buy=is_buy)
        total = _size(spec["qty"], sz_decimals)
        base, extra = divmod(int(total / unit), count)
        check(base > 0, "RANGE_SIZE")

        width, steps = hi - lo, count - 1
        # Tick sizes never decrease as price increases. If even the first
        # interval contains no higher tick, there cannot be enough prices.
        check(quantize_perp_price(lo + width / steps, sz_decimals, is_buy=True) > lo,
              "RANGE_PRICE_COLLISION")
        previous = None
        legs = []
        for rank in range(count):
            i = steps - rank if is_buy else rank
            raw = lo + width * i / steps
            px = quantize_perp_price(raw, sz_decimals, is_buy=is_buy)
            check(lo <= px <= hi and px != previous, "RANGE_PRICE_COLLISION")
            previous = px
            price = format(px.normalize(), "f")
            qty = format((unit * (base + (rank < extra))).normalize(), "f")
            size += len(price) + len(qty)
            check(size <= _MAX_BYTES, "RANGE_TOO_LARGE")
            legs.append(dict(limit_px=price, qty=qty, **common))
        return legs
