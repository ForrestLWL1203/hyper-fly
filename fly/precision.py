"""Hyper-Echo f0fb9c37 execution/orders.py:118-175 and mirror/engine.py:15-57.

No float tolerance. Integer perp quotes remain valid above five digits.
"""

import re
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, Context, Decimal

CONTEXT = Context(prec=50)
ZERO = Decimal(0)
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?\Z")


def decimal(value, code="INVALID_DECIMAL"):
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, str) and len(value) <= 40 and _NUMBER.fullmatch(value):
        number = Decimal(value)
    else:
        raise ValueError(code)
    if not number.is_finite() or number.adjusted() > 18:
        raise ValueError(code)
    return number


def positive(value, code="MUST_BE_POSITIVE"):
    number = decimal(value, code)
    if number <= 0:
        raise ValueError(code)
    return number


def lot(sz_decimals):
    if type(sz_decimals) is not int or not 0 <= sz_decimals <= 6:
        raise ValueError("INVALID_SZ_DECIMALS")
    return Decimal(1).scaleb(-sz_decimals)


def quantize_size(size, sz_decimals):
    rounded = positive(size, "INVALID_SIZE").quantize(lot(sz_decimals), rounding=ROUND_DOWN)
    if not rounded:
        raise ValueError("SIZE_ROUNDS_TO_ZERO")
    return rounded


def quantize_perp_price(price, sz_decimals, *, is_buy):
    value = positive(price, "INVALID_PRICE")
    lot(sz_decimals)
    if value == value.to_integral_value():
        return value
    exponent = min(0, max(value.adjusted() - 4, sz_decimals - 6))
    quantum = Decimal(1).scaleb(exponent)
    result = value.quantize(quantum, rounding=ROUND_FLOOR if is_buy else ROUND_CEILING)
    if result <= 0:
        raise ValueError("PRICE_ROUNDS_TO_ZERO")
    return result
