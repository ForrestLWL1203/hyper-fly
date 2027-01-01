"""Hyper-Echo f0fb9c37 hyper/execution/mirror/worker.py:1876–1908,1942–1949
and margin.py:60–78. Retain settle and cross-equity arithmetic for one signed
BTC position. Keep remaining cost rather than a rounded average. No DB or I/O.
"""

from dataclasses import dataclass
from decimal import Decimal, localcontext

from .margin import maintenance
from .precision import CONTEXT, ZERO, decimal, positive

# Round only recurring allocations, retaining 22 digits of integer headroom.
# The final close releases the actual remaining cost, including any residual.
_COST_QUANTUM = Decimal("1e-28")


def round_prices(trades):
    """Side-weighted execution prices of one complete, non-seeded round."""
    if not trades:
        return {}
    with localcontext(CONTEXT):
        side = trades[0]["side"]
        in_qty = out_qty = opening = closing = ZERO
        for fill in trades:
            qty = fill["qty"]
            if fill["side"] == side:
                in_qty += qty
                opening += qty * fill["px"]
            else:
                out_qty += qty
                closing += qty * fill["px"]
        if not in_qty or in_qty != out_qty:
            return {}
        return dict(entry_avg=opening / in_qty, exit_avg=closing / out_qty, entry_btc=in_qty)


@dataclass
class Account:
    initial_cash: Decimal
    cash: Decimal | None = None
    qty: Decimal = ZERO
    cost: Decimal = ZERO
    fees: Decimal = ZERO
    realized: Decimal = ZERO
    funding: Decimal = ZERO
    expenses: Decimal = ZERO

    def __post_init__(self):
        self.initial_cash = positive(self.initial_cash)
        self.cash = self.initial_cash if self.cash is None else decimal(self.cash)
        self.qty, self.cost = decimal(self.qty), decimal(self.cost)
        self.fees, self.realized = decimal(self.fees), decimal(self.realized)
        self.funding, self.expenses = decimal(self.funding), decimal(self.expenses)
        if self.cost < 0 or bool(self.qty) != bool(self.cost):
            raise ValueError("INVALID_POSITION_COST")

    @property
    def entry_px(self) -> Decimal:
        with localcontext(CONTEXT):
            return self.cost / abs(self.qty) if self.qty else ZERO

    def unrealized(self, mark: Decimal) -> Decimal:
        with localcontext(CONTEXT):
            if not self.qty:
                return ZERO
            return self.qty * positive(mark) - self.cost.copy_sign(self.qty)

    def equity(self, mark: Decimal) -> Decimal:
        with localcontext(CONTEXT):
            return self.cash + self.unrealized(mark)


def apply_fill(account: Account, signed_qty: Decimal, px: Decimal, fee: Decimal) -> Decimal:
    """Book one already verified fill, returning gross realized PnL."""
    signed_qty, px, fee = decimal(signed_qty), positive(px), decimal(fee)
    if not signed_qty:
        raise ValueError("ZERO_FILL")
    with localcontext(CONTEXT):
        current = account.qty
        quantity = abs(signed_qty)
        remaining = current + signed_qty
        realized = ZERO
        if current and (current > 0) != (signed_qty > 0):
            if quantity > abs(current):
                raise ValueError("POSITION_REVERSAL")
            released = account.cost
            if remaining:
                released = (account.cost * quantity / abs(current)).quantize(_COST_QUANTUM)
            cost = account.cost - released
            realized = quantity * px - released
            if current < 0:
                realized = -realized
        else:
            cost = account.cost + quantity * px
        # Re-evaluate the cash identity in a single, fixed order. Updating a
        # separate running balance rounds recurring cost fractions twice.
        gross, fees = account.realized + realized, account.fees + fee
        cash = account.initial_cash + gross - fees + account.funding
        account.realized, account.fees = gross, fees
        account.qty, account.cost, account.cash = remaining, cost, cash
        return realized


def apply_funding(
    account: Account, signed_qty_at_settlement: Decimal, oracle_px: Decimal, rate: Decimal
) -> Decimal:
    """The position at settlement may differ from the current one."""
    with localcontext(CONTEXT):
        flow = -decimal(signed_qty_at_settlement) * positive(oracle_px) * decimal(rate)
        funding = account.funding + flow
        account.cash = account.initial_cash + account.realized - account.fees + funding
        account.funding = funding
        return flow


def value_account(
    account: Account, mark: Decimal, leverage: Decimal, tiers: list, reserved: Decimal = ZERO
) -> dict[str, Decimal]:
    """Cross-margin valuation. Negative headroom must remain visible to risk."""
    mark, leverage, reserved = positive(mark), positive(leverage), decimal(reserved)
    if reserved < ZERO:
        raise ValueError("INVALID_RESERVE")
    with localcontext(CONTEXT):
        notional = abs(account.qty) * mark
        margin = notional / leverage
        unrealized = account.unrealized(mark)
        equity = account.cash + unrealized
        return {
            "equity": equity,
            "unrealized": unrealized,
            "notional": notional,
            "margin": margin,
            "maintenance": maintenance(notional, tiers),
            "available": equity - margin - reserved,
            "net_after_costs": equity - account.initial_cash - account.expenses,
        }
