"""
brokers/base.py
───────────────
Unified broker abstraction. Every broker (Zerodha, Groww, …) must
implement BrokerAPI so the rest of the platform never needs to know
which broker is active.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import logging
import os

logger = logging.getLogger("brokers.base")
import time
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional


def save_secure_token(
    token_file: Path | str, content: str, encoding: str = "utf-8", **kwargs: Any
) -> None:
    """Save broker token file with restricted 0600 permissions (BRK-12)."""
    p = Path(token_file)
    p.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    mode = 0o600

    last_err: Optional[Exception] = None
    for attempt in range(5):
        try:
            fd = os.open(str(p), flags, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
            try:
                os.chmod(p, 0o600)
            except Exception as e_chmod:
                logger.debug(f"[brokers.base] chmod 0600 not supported on this platform: {e_chmod}")
            return
        except (PermissionError, OSError) as exc:
            last_err = exc
            time.sleep(0.08 * (attempt + 1))
    if last_err:
        raise last_err


# ── Shared dataclasses ────────────────────────────────────────────────────────


@dataclass(slots=True)
class UserProfile:
    user_id: str
    name: str
    email: str
    broker: str  # "ZERODHA" | "GROWW" | "PAPER"
    is_prime: Optional[bool] = None


@dataclass(slots=True)
class Funds:
    available_cash: float  # Cash available to trade
    used_margin: float  # Margin currently blocked
    total_balance: float  # Net account value
    currency: str = "INR"


@dataclass(slots=True)
class Holding:
    """A long-term delivery (CNC) position in the portfolio."""

    symbol: str
    exchange: str  # NSE | BSE
    quantity: int
    avg_price: float
    last_price: float
    pnl: float  # Unrealised P&L in INR
    pnl_pct: float  # Unrealised P&L as %
    day_change: float = 0.0  # Today's change in INR
    day_change_pct: float = 0.0


@dataclass(slots=True)
class Position:
    """An open intraday or F&O position."""

    symbol: str
    exchange: str  # NSE | BSE | NFO | MCX
    product: str  # CNC | MIS | NRML
    quantity: int  # Positive = long, negative = short
    avg_price: float
    last_price: float
    pnl: float
    instrument_type: str = "EQ"  # EQ | CE | PE | FUT
    expiry: Optional[str] = None  # For F&O: "YYYY-MM-DD"
    strike: Optional[float] = None  # For options
    lot_size: int = 1


@dataclass(slots=True)
class Quote:
    """Market snapshot with source and freshness evidence.

    Existing adapters can populate only price fields, but the market boundary
    enriches every quote before it reaches decision or execution code.
    """

    symbol: str
    last_price: float
    open: Optional[float] = None
    high: Optional[float] = None
    low: Optional[float] = None
    close: Optional[float] = None
    volume: int = 0  # Previous close / day volume
    oi: Optional[int] = None  # Open Interest (F&O only)
    bid: Optional[float] = None
    ask: Optional[float] = None
    change: float = 0.0  # Change from prev close in INR
    change_pct: float = 0.0  # Change as %
    vwap: Optional[float] = None  # Intraday Volume-Weighted Average Price
    upper_circuit: Optional[float] = None  # Price upper band / circuit limit
    lower_circuit: Optional[float] = None  # Price lower band / circuit limit
    reference_price: Optional[float] = None  # CAS / Call Auction reference price
    indicative_price: Optional[float] = None  # CAS / Pre-open equilibrium price
    imbalance: Optional[float] = None  # Call auction order imbalance
    mkt_imbalance: Optional[float] = None  # Market-order call auction imbalance
    provider: str = "UNKNOWN"
    source: str = "UNKNOWN"  # STREAM | REST | EOD_SNAPSHOT | FALLBACK | CACHE
    data_state: str = "UNAVAILABLE"  # LIVE | DELAYED | EOD | DEGRADED | UNAVAILABLE
    canonical_instrument_id: Optional[str] = None
    provider_symbol: Optional[str] = None
    exchange_timestamp: Optional[str] = None
    received_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    received_monotonic_ns: int = field(default_factory=time.monotonic_ns)
    sequence: Optional[str] = None
    quality_flags: tuple[str, ...] = ()
    correlation_id: Optional[str] = None
    rvol: Optional[float] = None
    force_live_eval: bool = False

    @property
    def ltp(self) -> float:
        """Convenience alias for last_price used across quant models and scanners."""
        return self.last_price

    @property
    def age_seconds(self) -> Optional[float]:
        """Age since local receipt, never request round-trip duration."""
        try:
            received = datetime.fromisoformat(self.received_at.replace("Z", "+00:00"))
            if received.tzinfo is None:
                received = received.replace(tzinfo=timezone.utc)
            return max(0.0, (datetime.now(timezone.utc) - received).total_seconds())
        except (AttributeError, TypeError, ValueError):
            return None


@dataclass(slots=True)
class OptionsContract:
    """A single row in the options chain."""

    symbol: str  # Trading symbol e.g. NIFTY24APR22800CE
    underlying: str  # e.g. NIFTY
    expiry: str  # "YYYY-MM-DD"
    strike: float
    option_type: str  # CE | PE
    last_price: float
    oi: int  # Open interest
    oi_change: int  # OI change vs prev day
    volume: int
    iv: Optional[float] = None  # Implied Volatility (%)
    delta: Optional[float] = None  # Option Delta
    gamma: Optional[float] = None  # Option Gamma
    theta: Optional[float] = None  # Option Theta
    vega: Optional[float] = None  # Option Vega
    bid: Optional[float] = None
    ask: Optional[float] = None
    bid_qty: int = 0
    ask_qty: int = 0
    total_buy_qty: int = 0
    total_sell_qty: int = 0
    pchange: Optional[float] = None
    pchange_oi: Optional[float] = None
    lot_size: int = 1
    exchange: str = "NFO"
    open: Optional[float] = None
    high: Optional[float] = None
    low: Optional[float] = None
    close: Optional[float] = None

    @property
    def ltp(self) -> float:
        """Convenience alias for last_price across option chain cache overlays."""
        return self.last_price


@dataclass(slots=True)
class OrderRequest:
    """Parameters for placing an order."""

    symbol: str
    exchange: str  # NSE | BSE | NFO | MCX
    transaction_type: str  # BUY | SELL
    quantity: int
    order_type: str  # MARKET | LIMIT | SL | SL-M
    product: str  # CNC | MIS | NRML
    price: Optional[float] = None  # Required for LIMIT / SL
    trigger_price: Optional[float] = None  # Required for SL / SL-M
    validity: str = "DAY"  # DAY | IOC
    tag: Optional[str] = None  # Custom tag for tracking


@dataclass(slots=True)
class OrderResponse:
    """Result of placing an order."""

    order_id: str
    status: str  # OPEN | COMPLETE | REJECTED | CANCELLED | SUBMITTED
    message: str = ""
    average_price: Optional[float] = None
    filled_quantity: int = 0
    raw: Optional[dict] = None

    def __getitem__(self, item: str) -> Any:
        if item in ("s",):
            return "ok" if self.status in ("OPEN", "SUBMITTED", "COMPLETE") else "error"
        if item in ("id", "order_id"):
            return self.order_id
        if item == "status":
            return self.status
        if item == "message":
            return self.message
        if self.raw and isinstance(self.raw, dict) and item in self.raw:
            return self.raw[item]
        if hasattr(self, item):
            return getattr(self, item)
        raise KeyError(item)


@dataclass(slots=True)
class Order:
    """A historical or in-flight order."""

    order_id: str
    symbol: str
    exchange: str
    transaction_type: str
    quantity: int
    order_type: str
    product: str
    status: str
    price: Optional[float] = None
    average_price: Optional[float] = None
    filled_quantity: int = 0
    placed_at: Optional[str] = None
    tag: Optional[str] = None


@dataclass(slots=True)
class GTTLeg:
    """A single conditional trigger leg (Stop Loss or Profit Target)."""

    price: float
    trigger_price: float
    quantity: int
    order_type: Optional[str] = (
        None  # Optional: "LIMIT" (1) or "MARKET" (2) per Fyers Nov-2026 spec
    )


@dataclass(slots=True)
class GTTRequest:
    """Request to place a server-side Good-Till-Triggered (GTT) or One-Cancels-Other (OCO) order."""

    symbol: str
    exchange: str
    transaction_type: str  # "BUY" or "SELL"
    trigger_type: str  # "SINGLE" or "OCO"
    product: str  # "CNC", "MIS", "NRML"
    leg1: GTTLeg  # Primary trigger leg (typically Stop Loss)
    leg2: Optional[GTTLeg] = None  # Secondary trigger leg (Target for OCO bracket)


@dataclass(slots=True)
class GTTResponse:
    """Result of placing or updating a server-side GTT order."""

    gtt_id: str
    status: str  # "ACTIVE", "REJECTED", "CANCELLED", "TRIGGERED"
    message: str = ""
    raw: Optional[dict[str, Any]] = None


# ── Abstract broker interface ─────────────────────────────────────────────────


class BrokerAPI(ABC):
    """
    Every broker must implement this interface.
    The rest of the platform only talks to BrokerAPI — never to a
    specific broker class directly (except through brokers/session.py).
    """

    # ── Authentication ────────────────────────────────────────

    @abstractmethod
    def get_login_url(self) -> str:
        """Return the OAuth / login URL to open in the browser."""
        ...

    @abstractmethod
    def complete_login(self, **kwargs) -> UserProfile:
        """
        Exchange the auth code / request token for an access token.
        Kwargs vary by broker:
          Zerodha -> request_token: str
          Groww   -> auth_code: str
        Saves the token locally and returns the user profile.
        """
        ...

    @abstractmethod
    def is_authenticated(self) -> bool:
        """True if a valid session token is present and not expired."""
        ...

    @abstractmethod
    def logout(self) -> None:
        """Invalidate the session and delete the local token file."""
        ...

    # ── Account ───────────────────────────────────────────────

    @abstractmethod
    def get_profile(self) -> UserProfile:
        """Return the logged-in user's profile."""
        ...

    @abstractmethod
    def get_funds(self) -> Funds:
        """Return available cash, used margin, and total balance."""
        ...

    # ── Portfolio ─────────────────────────────────────────────

    @abstractmethod
    def get_holdings(self) -> list[Holding]:
        """Return all long-term delivery holdings."""
        ...

    @abstractmethod
    def get_positions(self) -> list[Position]:
        """Return all open intraday and F&O positions."""
        ...

    # ── Market Data ───────────────────────────────────────────

    @abstractmethod
    def get_quote(self, instruments: list[str], **kwargs: Any) -> dict[str, Quote]:
        """
        Return live quotes for a list of instruments.
        Instrument format: "EXCHANGE:SYMBOL" e.g. "NSE:RELIANCE"
        Returns dict keyed by the same instrument strings.
        """
        ...

    @abstractmethod
    def get_options_chain(
        self,
        underlying: str,
        expiry: Optional[str] = None,
    ) -> list[OptionsContract]:
        """
        Return the full options chain for an underlying.
        underlying: e.g. "NIFTY", "BANKNIFTY", "RELIANCE"
        expiry: "YYYY-MM-DD" -- if None, returns nearest expiry.
        """
        ...

    def get_market_depth(self, symbol: str) -> dict[str, Any]:
        """
        Return Level 2 market depth (5-depth or 20-depth order book).
        Standardized across all broker implementations:
          {
             "symbol": str,
             "bids": [{"price": float, "quantity": int, "orders": int}, ...],
             "asks": [{"price": float, "quantity": int, "orders": int}, ...],
             "spread": float,
             "total_buy_qty": int,
             "total_sell_qty": int,
             "status": str ("LIVE_L2" | "UNAVAILABLE")
          }
        """
        return {
            "symbol": symbol,
            "bids": [],
            "asks": [],
            "spread": 0.0,
            "total_buy_qty": 0,
            "total_sell_qty": 0,
            "status": "UNAVAILABLE",
        }

    # ── Orders ────────────────────────────────────────────────

    @abstractmethod
    def place_order(self, order: OrderRequest) -> OrderResponse:
        """Place a new order. Raises on failure."""
        ...

    @abstractmethod
    def get_orders(self) -> list[Order]:
        """Return all orders placed today."""
        ...

    def get_order_status(self, order_id: str) -> Optional[Order]:
        """Return canonical status for a single order ID (used by marketable-limit chase)."""
        target = str(order_id or "").strip()
        if not target:
            return None
        for ord_obj in self.get_orders():
            if str(getattr(ord_obj, "order_id", "") or "").strip() == target:
                return ord_obj
        return None

    @abstractmethod
    def cancel_order(self, order_id: str) -> bool:
        """Cancel a pending order. Returns True on success."""
        ...

    def modify_order(
        self,
        order_id: str,
        price: Optional[float] = None,
        qty: Optional[int] = None,
        trigger_price: Optional[float] = None,
        order_type: Optional[str] = None,
    ) -> OrderResponse:
        """
        Modify an active pending/resting order on the broker.
        Subclasses with order modification capabilities should override this.
        """
        raise NotImplementedError(f"{self.__class__.__name__} does not support order modification")

    # ── Good-Till-Triggered (GTT) Orders ───────────────────────

    def place_gtt(self, req: GTTRequest) -> GTTResponse:
        """
        Place a server-side Good-Till-Triggered (GTT) or One-Cancels-Other (OCO) order.
        Subclasses override if the broker supports native server-side conditional orders.
        """
        raise NotImplementedError(f"{self.__class__.__name__} does not support native GTT orders")

    def get_gtts(self) -> list[dict[str, Any]]:
        """Fetch active server-side GTT orders."""
        return []

    def cancel_gtt(self, gtt_id: str) -> bool:
        """Cancel an active server-side GTT order."""
        return False

    # ── Historical Data ────────────────────────────────────────

    def get_historical_data(
        self,
        symbol: str,
        exchange: str = "NSE",
        interval: str = "day",
        from_date: Optional[datetime] = None,
        to_date: Optional[datetime] = None,
    ) -> list[dict]:
        """
        Return historical OHLCV candles as list of dicts.

        Each dict: {date, open, high, low, close, volume}

        Override in broker subclasses that support historical data.
        Falls back to NotImplementedError so the caller can use mock data.
        """
        raise NotImplementedError(f"{self.__class__.__name__} does not support historical data")

    # ── Convenience helpers (non-abstract, shared by all) ─────

    def get_ltp(self, instrument: str) -> float:
        """Quick last traded price for a single instrument."""
        try:
            quotes = self.get_quote([instrument])
            if isinstance(quotes, dict):
                q = quotes.get(instrument) or next(iter(quotes.values()), None)
                return float(getattr(q, "last_price", 0.0) or 0.0)
            return float(getattr(quotes, "last_price", 0.0) or 0.0)
        except Exception:
            return 0.0

    def get_net_pnl(self) -> float:
        """Sum of unrealised P&L across holdings + positions."""
        holdings_pnl = sum(h.pnl for h in self.get_holdings())
        positions_pnl = sum(p.pnl for p in self.get_positions())
        return round(holdings_pnl + positions_pnl, 2)
