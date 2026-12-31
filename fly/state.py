"""All mutable business state lives in one replayable snapshot."""

from dataclasses import dataclass, field
from decimal import Decimal

from .ledger import Account
from .matching import Book
from .model import Config
from .orders import Order, Plan
from .precision import ZERO


@dataclass
class State:
    config: Config
    account: Account
    now: int
    seq: int = -1
    version: int = 0
    config_version: int = 1
    next_config: Config | None = None
    mode: str = "RUNNING"
    band: str = "NORMAL"
    frozen: bool = False
    mark: Decimal = ZERO
    mark_ms: int = -1
    book: Book | None = None
    book_ms: int = -1
    trade_ms: int = -1
    gaps: set = field(default_factory=set)
    plan: Plan | None = None
    orders: dict[str, Order] = field(default_factory=dict)
    fills: list[dict] = field(default_factory=list)
    rounds: list[dict] = field(default_factory=list)
    funding: list[dict] = field(default_factory=list)
    costs: list[dict] = field(default_factory=list)
    timers: dict = field(default_factory=dict)
    queues: dict = field(default_factory=dict)
    identities: dict = field(default_factory=dict)
    receipts: dict = field(default_factory=dict)
    high_water: Decimal = ZERO
    max_drawdown: Decimal = ZERO
    day: int = -1
    day_start: Decimal = ZERO
    daily: dict = field(default_factory=dict)
    seed_qty: Decimal = ZERO
    seed_plan: str = ""
    serial: int = 0
    last_guard: str = ""
    execution_version: int = 1

    @property
    def effective_leverage(self):
        """Flat valuation has zero notional. Pending entries already have an owner."""
        return self.plan.margin_leverage(self.config) if self.plan else self.config.leverage

    @property
    def manage_paused(self):
        """A paused v2 account may only manage its existing exposure."""
        return self.execution_version == 2 and self.mode == "PAUSED" and bool(self.account.qty)

    def live(self):
        return [order for order in self.orders.values() if order.active]

    def fresh(self, stream):
        if stream == "Book" and self.book is None:
            return False
        last = self.mark_ms if stream == "Mark" else self.book_ms
        return stream not in self.gaps and last >= 0 and self.now - last <= self.config.stale_ms

    def next_serial(self):
        self.serial += 1
        return self.serial
