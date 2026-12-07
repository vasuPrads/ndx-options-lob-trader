"""Shared data types and the gateway interface the engine talks to."""
from __future__ import annotations

import queue
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

MULT = 100  # option contract multiplier


@dataclass
class Quote:
    bid: float = 0.0
    ask: float = 0.0
    bid_size: float = 0.0
    ask_size: float = 0.0
    last: float = 0.0
    close: float = 0.0
    ts: float = 0.0  # time of last update

    @property
    def valid(self) -> bool:
        return self.bid > 0 and self.ask > 0 and self.ask >= self.bid

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2 if self.valid else self.last

    @property
    def spread(self) -> float:
        return self.ask - self.bid if self.valid else 0.0

    def fresh(self, now: float, max_age: float) -> bool:
        return self.valid and (now - self.ts) <= max_age


@dataclass
class Book:
    """Aggregated limit order book, best level first."""
    bids: list = field(default_factory=list)  # [(price, size), ...] descending
    asks: list = field(default_factory=list)  # [(price, size), ...] ascending
    ts: float = 0.0


@dataclass(frozen=True)
class OptionSpec:
    symbol: str
    right: str          # "C" | "P"
    expiry: str         # YYYYMMDD
    strike: float
    con_id: int = 0
    min_tick: float = 0.01
    local_symbol: str = ""

    @property
    def key(self) -> str:
        return f"{self.symbol} {self.expiry} {self.strike:g}{self.right}"

    @property
    def label(self) -> str:
        e = self.expiry
        return f"{self.symbol} {e[4:6]}/{e[6:8]} {self.strike:g}{self.right}"


@dataclass(frozen=True)
class FxSpec:
    """A spot FX pair on IDEALPRO, e.g. "USD.JPY" (base USD, quote JPY). Quantity is in base units."""
    symbol: str
    con_id: int = 0
    min_tick: float = 0.00005     # IB price increment for orders (0.005 for JPY pairs)

    @property
    def base(self) -> str:
        return self.symbol.split(".")[0]

    @property
    def quote(self) -> str:
        return self.symbol.split(".")[1]

    @property
    def key(self) -> str:
        return self.symbol

    @property
    def label(self) -> str:
        return self.symbol


def price_decimals(symbol: str) -> int:
    """Display precision: options/stocks 2, JPY pairs 3, other FX pairs 5."""
    if "." not in symbol:
        return 2
    return 3 if symbol.endswith(".JPY") else 5


@dataclass
class OrderReq:
    oid: int
    spec: "OptionSpec | FxSpec"
    action: str              # BUY | SELL
    qty: int
    limit: float | None      # None = market
    tag: str = ""


@dataclass
class OrderEvent:
    kind: str                # status | fill | commission | error
    oid: int
    status: str = ""
    qty: float = 0.0
    price: float = 0.0
    commission: float = 0.0
    code: int = 0
    msg: str = ""
    ccy: str = "USD"         # currency of `commission`


class Gateway(ABC):
    """Everything the engine needs from a broker / feed."""

    underlying: dict   # symbol -> Quote
    options: dict      # OptionSpec.key -> Quote
    books: dict        # symbol -> Book (only for symbols with depth active)
    events: "queue.Queue[OrderEvent]"
    depth_available: bool = False

    @abstractmethod
    def start(self) -> None: ...

    @abstractmethod
    def stop(self) -> None: ...

    @abstractmethod
    def status(self) -> dict: ...

    @abstractmethod
    def account_info(self) -> dict: ...

    @abstractmethod
    def resolve_options(self, symbol: str, spot: float) -> list: ...

    def resolve_fx(self, symbol: str) -> "FxSpec | None":
        """FX mode: contract details for a pair (min tick, conId)."""
        raise NotImplementedError

    def resubscribe(self) -> None:
        """Re-request quote streams after the broker cut them. Optional."""

    @abstractmethod
    def subscribe_option(self, spec: OptionSpec) -> None: ...

    @abstractmethod
    def unsubscribe_option(self, spec: OptionSpec) -> None: ...

    @abstractmethod
    def set_depth(self, symbols: list) -> None: ...

    @abstractmethod
    def next_oid(self) -> int: ...

    @abstractmethod
    def place(self, req: OrderReq) -> None: ...

    @abstractmethod
    def cancel(self, oid: int) -> None: ...
