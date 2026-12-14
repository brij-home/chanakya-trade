"""
brokers/stoxkart.py
───────────────────
Stoxkart (SMC Global Securities) BrokerAPI implementation.

Stoxkart provides a free REST + WebSocket API for algorithmic trading,
live quotes, market depth, positions, and order routing.

Credentials needed (stored in OS keychain via `credentials setup` or .env):
    STOXKART_API_KEY      — API Key from Stoxkart / SMC Developer Portal
    STOXKART_API_SECRET   — API Secret
    STOXKART_CLIENT_CODE  — Your Stoxkart trading login ID / Client Code
    STOXKART_PASSWORD     — Your Stoxkart trading password
    STOXKART_TOTP_SECRET  — (Optional) Base32 TOTP secret for automated 2FA login

Session token is persisted to ~/.trading_platform/stoxkart.json and auto-restored.
"""

from __future__ import annotations
import logging

logger = logging.getLogger("brokers.stoxkart")


import json
import os
import time
from datetime import datetime
from typing import Optional

import httpx

from brokers.base import (
    save_secure_token,
    BrokerAPI,
    UserProfile,
    Funds,
    Holding,
    Position,
    Quote,
    OptionsContract,
    OrderRequest,
    OrderResponse,
    Order,
)

from config.paths import app_data_path

TOKEN_FILE = app_data_path("stoxkart.json")

STOXKART_BASE_URL = os.environ.get("STOXKART_BASE_URL", "https://api.stoxkart.com")
STOXKART_MARKET_URL = os.environ.get("STOXKART_MARKET_URL", "https://marketdata.stoxkart.com")

# Exchange mapping
_EXCHANGE_MAP = {
    "NSE": "NSECM",
    "BSE": "BSECM",
    "NFO": "NSEFO",
    "BFO": "BSEFO",
    "MCX": "MCXCOMM",
    "CDS": "NSECD",
}

# Reverse exchange mapping
_REV_EXCHANGE_MAP = {v: k for k, v in _EXCHANGE_MAP.items()}

# Order Type mapping
_ORDER_TYPE_MAP = {
    "MARKET": "MARKET",
    "LIMIT": "LIMIT",
    "SL": "STOP_LOSS",
    "SL-M": "STOP_LOSS_MARKET",
}

# Product Type mapping
_PRODUCT_MAP = {
    "CNC": "CNC",
    "MIS": "MIS",
    "NRML": "NRML",
    "CO": "CO",
    "BO": "BO",
}


class StoxkartAPI(BrokerAPI):
    """
    Stoxkart (SMC) Broker implementation for live data and order execution.
    """

    def __init__(
        self,
        api_key: str = "",
        api_secret: str = "",
        client_code: str = "",
        password: str = "",
        totp_secret: str = "",
    ) -> None:
        self._api_key = api_key or os.environ.get("STOXKART_API_KEY", "")
        self._api_secret = api_secret or os.environ.get("STOXKART_API_SECRET", "")
        self._client_code = client_code or os.environ.get("STOXKART_CLIENT_CODE", "")
        self._password = password or os.environ.get("STOXKART_PASSWORD", "")
        self._totp_secret = totp_secret or os.environ.get("STOXKART_TOTP_SECRET", "")

        self._token: str = ""
        self._refresh_token: str = ""
        self._token_expiry: float = 0.0
        self._user_profile: Optional[UserProfile] = None
        from market.http_pool import get_cached_ssl_context

        self._client = httpx.Client(timeout=10.0, verify=get_cached_ssl_context())

        # Restore saved token session if valid
        self._load_token()

    # ── Token persistence ─────────────────────────────────────

    def _load_token(self) -> bool:
        if not TOKEN_FILE.exists():
            return False
        try:
            data = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
            token = data.get("token", "")
            expiry = data.get("expiry", 0)
            client_code = data.get("client_code", "")

            if token and (client_code == self._client_code or not self._client_code):
                if expiry > time.time():
                    self._token = token
                    self._refresh_token = data.get("refresh_token", "")
                    self._token_expiry = expiry
                    self._client_code = client_code or self._client_code
                    return True
        except Exception as e_suppressed:
            logger.debug(f"[brokers.stoxkart] Non-fatal exception suppressed: {e_suppressed}")
        return False

    def _save_token(self, token: str, expiry_seconds: int = 86400, refresh_token: str = "") -> None:
        try:
            TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "token": token,
                "refresh_token": refresh_token,
                "client_code": self._client_code,
                "expiry": time.time() + expiry_seconds,
                "updated_at": datetime.now().isoformat(),
            }
            save_secure_token(TOKEN_FILE, json.dumps(payload, indent=2), encoding="utf-8")
        except Exception as e_suppressed:
            logger.debug(f"[brokers.stoxkart] Non-fatal exception suppressed: {e_suppressed}")

    # ── Authentication ────────────────────────────────────────

    def authenticate(
        self,
        api_key: str = "",
        api_secret: str = "",
        client_code: str = "",
        password: str = "",
        totp_secret: str = "",
    ) -> bool:
        """
        Authenticate with Stoxkart REST API.
        Uses API key + client credentials + TOTP code if available.
        """
        ak = api_key or self._api_key
        asec = api_secret or self._api_secret
        cc = client_code or self._client_code
        pwd = password or self._password
        totp_s = totp_secret or self._totp_secret

        if not cc or not ak:
            return False

        # Generate TOTP code if secret provided
        totp_code = ""
        if totp_s:
            try:
                import pyotp

                totp_code = pyotp.TOTP(totp_s.strip()).now()
            except Exception as e_suppressed:
                logger.debug(f"[brokers.stoxkart] Non-fatal exception suppressed: {e_suppressed}")

        try:
            url = f"{STOXKART_BASE_URL}/interactive/user/session"
            headers = {"Content-Type": "application/json"}
            payload = {
                "appKey": ak,
                "secretKey": asec,
                "userId": cc,
                "password": pwd,
                "twoFA": totp_code or "",
            }
            resp = self._client.post(url, json=payload, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                result = data.get("result", data)
                token = result.get("token") or result.get("accessToken") or data.get("token", "")
                if token:
                    self._token = token
                    self._client_code = cc
                    self._save_token(token)
                    return True
        except Exception:
            # Authentication failures must not create a local-looking session.
            # Explicit paper mode is the only supported simulation path.
            return False
        return False

    def get_login_url(self) -> str:
        return f"{STOXKART_BASE_URL}/login"

    def complete_login(self, **kwargs) -> UserProfile:
        if not self.authenticate():
            raise RuntimeError(
                "Stoxkart authentication failed; no live or simulated broker session was created. "
                "Verify credentials and connectivity, or use paper mode explicitly."
            )
        return self.get_profile()

    def logout(self) -> None:
        self._token = ""
        if TOKEN_FILE.exists():
            try:
                TOKEN_FILE.unlink()
            except Exception as e_suppressed:
                logger.debug(f"[brokers.stoxkart] Non-fatal exception suppressed: {e_suppressed}")
        if hasattr(self, "_client") and self._client is not None:
            try:
                self._client.close()
            except Exception as e_suppressed:
                logger.debug(f"[brokers.stoxkart] Non-fatal exception suppressed: {e_suppressed}")

    def close(self) -> None:
        """Alias for logout to conform to standard resource close protocol."""
        self.logout()

    def is_authenticated(self) -> bool:
        return bool(self._token)

    # ── User & Account ────────────────────────────────────────

    def get_profile(self) -> UserProfile:
        if self._user_profile:
            return self._user_profile

        profile = UserProfile(
            user_id=self._client_code or "STOXKART_USER",
            name=f"Stoxkart Trader ({self._client_code})",
            email=f"{self._client_code.lower()}@stoxkart.com",
            broker="STOXKART",
        )
        self._user_profile = profile
        return profile

    def get_funds(self) -> Funds:
        if not self._token:
            raise RuntimeError("Stoxkart broker not authenticated. Run login stoxkart.")

        try:
            url = f"{STOXKART_BASE_URL}/interactive/user/balance"
            headers = {"Authorization": self._token}
            resp = self._client.get(url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                res = data.get("result", data)
                available = res.get("availableMargin", res.get("cash"))
                if available is None:
                    raise RuntimeError("Stoxkart funds response omitted available margin.")
                avail = float(available)
                used = float(res.get("usedMargin", res.get("marginUsed", 0.0)))
                return Funds(
                    available_cash=avail,
                    used_margin=used,
                    total_balance=avail + used,
                    currency="INR",
                )
        except Exception as exc:
            raise RuntimeError(f"Stoxkart funds request failed: {exc}") from exc

        raise RuntimeError("Stoxkart funds request failed: broker returned an unexpected response.")

    def get_holdings(self) -> list[Holding]:
        if not self._token:
            raise RuntimeError("Stoxkart broker not authenticated. Run login stoxkart.")

        try:
            url = f"{STOXKART_BASE_URL}/interactive/portfolio/holdings"
            headers = {"Authorization": self._token}
            resp = self._client.get(url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                holdings_raw = data.get("result", data.get("holdings", []))
                res = []
                for h in holdings_raw:
                    qty = int(h.get("quantity", 0))
                    avg = float(h.get("avgPrice", 0.0))
                    ltp = float(h.get("lastPrice", avg))
                    pnl = (ltp - avg) * qty
                    pnl_pct = ((ltp - avg) / avg * 100) if avg else 0.0
                    res.append(
                        Holding(
                            symbol=h.get("symbol", ""),
                            exchange=h.get("exchange", "NSE"),
                            quantity=qty,
                            avg_price=avg,
                            last_price=ltp,
                            pnl=round(pnl, 2),
                            pnl_pct=round(pnl_pct, 2),
                        )
                    )
                return res
        except Exception as e_suppressed:
            logger.debug(f"[brokers.stoxkart] Non-fatal exception suppressed: {e_suppressed}")

        return []

    def get_positions(self) -> list[Position]:
        if not self._token:
            raise RuntimeError("Stoxkart broker not authenticated. Run login stoxkart.")

        try:
            url = f"{STOXKART_BASE_URL}/interactive/portfolio/positions"
            headers = {"Authorization": self._token}
            resp = self._client.get(url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                pos_raw = data.get("result", data.get("positions", []))
                res = []
                for p in pos_raw:
                    qty = int(p.get("netQuantity", 0))
                    avg = float(p.get("avgPrice", 0.0))
                    ltp = float(p.get("lastPrice", avg))
                    pnl = float(p.get("pnl", (ltp - avg) * qty))
                    res.append(
                        Position(
                            symbol=p.get("symbol", ""),
                            exchange=p.get("exchange", "NSE"),
                            product=p.get("productType", "MIS"),
                            quantity=qty,
                            avg_price=avg,
                            last_price=ltp,
                            pnl=round(pnl, 2),
                        )
                    )
                return res
        except Exception as e_suppressed:
            logger.debug(f"[brokers.stoxkart] Non-fatal exception suppressed: {e_suppressed}")

        return []

    # ── Market Data ───────────────────────────────────────────

    def get_quote(self, symbol: str, exchange: str = "NSE") -> Quote:
        sym = symbol.upper().replace(".NS", "").replace(".BO", "")
        exch = exchange.upper()

        if self._token:
            try:
                url = f"{STOXKART_MARKET_URL}/marketdata/instruments/quotes"
                headers = {"Authorization": self._token}
                params = {"symbol": sym, "exchange": _EXCHANGE_MAP.get(exch, "NSECM")}
                resp = self._client.get(url, params=params, headers=headers)
                if resp.status_code == 200:
                    d = resp.json().get("result", resp.json())
                    ltp = float(d.get("lastPrice", d.get("ltp", 0.0)))
                    close = float(d.get("close", d.get("prevClose", ltp)))
                    chg = ltp - close
                    chg_pct = (chg / close * 100) if close else 0.0
                    return Quote(
                        symbol=sym,
                        last_price=ltp,
                        open=float(d.get("open", ltp)),
                        high=float(d.get("high", ltp)),
                        low=float(d.get("low", ltp)),
                        close=close,
                        volume=int(d.get("volume", 0)),
                        oi=d.get("oi"),
                        change=round(chg, 2),
                        change_pct=round(chg_pct, 2),
                    )
            except Exception as e_suppressed:
                logger.debug(f"[brokers.stoxkart] Non-fatal exception suppressed: {e_suppressed}")

        return Quote(symbol=sym, last_price=0.0, open=0.0, high=0.0, low=0.0, close=0.0, volume=0)

    def get_options_chain(
        self,
        underlying: str,
        expiry: Optional[str] = None,
    ) -> list[OptionsContract]:
        from market.options import get_options_chain as _mkt_options

        return _mkt_options(underlying, expiry=expiry)

    # ── Order Execution ───────────────────────────────────────

    def place_order(self, req: OrderRequest) -> OrderResponse:
        if not self._token:
            raise RuntimeError("Stoxkart broker not authenticated. Run login stoxkart.")

        tx_type = getattr(req, "transaction_type", getattr(req, "action", "BUY")).upper()
        try:
            url = f"{STOXKART_BASE_URL}/interactive/orders"
            headers = {
                "Authorization": self._token,
                "Content-Type": "application/json",
            }
            exch_key = (req.exchange or "").upper()
            if exch_key not in _EXCHANGE_MAP:
                raise ValueError(
                    f"Unsupported exchange '{req.exchange}' for Stoxkart. Supported: {list(_EXCHANGE_MAP.keys())}"
                )

            ot_key = (req.order_type or "").upper()
            if ot_key not in _ORDER_TYPE_MAP:
                raise ValueError(
                    f"Unsupported order type '{req.order_type}' for Stoxkart. Supported: {list(_ORDER_TYPE_MAP.keys())}"
                )

            prod_key = (req.product or "").upper()
            if prod_key not in _PRODUCT_MAP:
                raise ValueError(
                    f"Unsupported product '{req.product}' for Stoxkart. Supported: {list(_PRODUCT_MAP.keys())}"
                )

            payload = {
                "symbol": req.symbol.upper(),
                "exchange": _EXCHANGE_MAP[exch_key],
                "transactionType": tx_type,  # BUY | SELL
                "orderType": _ORDER_TYPE_MAP[ot_key],
                "productType": _PRODUCT_MAP[prod_key],
                "quantity": req.quantity,
                "price": req.price or 0.0,
                "triggerPrice": req.trigger_price or 0.0,
                "disclosedQuantity": 0,
                "validity": "DAY",
            }
            resp = self._client.post(url, json=payload, headers=headers)
            if resp.status_code in (200, 201):
                res = resp.json().get("result", resp.json())
                order_id = str(res.get("orderId", ""))
                if not order_id:
                    raise RuntimeError("Stoxkart order response omitted an order ID.")
                return OrderResponse(
                    order_id=order_id,
                    status="PLACED",
                    message="Order submitted successfully via Stoxkart",
                )
        except Exception as exc:
            raise RuntimeError(f"Stoxkart order submission failed: {exc}") from exc

        raise RuntimeError(
            "Stoxkart order submission failed: broker returned an unexpected response."
        )

    def cancel_order(self, order_id: str) -> bool:
        if not self._token:
            return False
        try:
            url = f"{STOXKART_BASE_URL}/interactive/orders/{order_id}"
            headers = {"Authorization": self._token}
            resp = self._client.delete(url, headers=headers)
            return resp.status_code in (200, 204)
        except Exception:
            return False

    def get_orders(self) -> list[Order]:
        if not self._token:
            return []
        try:
            url = f"{STOXKART_BASE_URL}/interactive/orders"
            headers = {"Authorization": self._token}
            resp = self._client.get(url, headers=headers)
            if resp.status_code == 200:
                raw = resp.json().get("result", resp.json())
                orders = []
                for o in raw:
                    orders.append(
                        Order(
                            order_id=str(o.get("orderId")),
                            symbol=o.get("symbol", ""),
                            exchange=o.get("exchange", "NSE"),
                            transaction_type=o.get("transactionType", "BUY"),
                            order_type=o.get("orderType", "LIMIT"),
                            product=o.get("productType", "MIS"),
                            quantity=int(o.get("quantity", 0)),
                            price=float(o.get("price", 0.0)),
                            status=o.get("status", "OPEN"),
                            filled_quantity=int(o.get("filledQty", 0)),
                        )
                    )
                return orders
        except Exception as e_suppressed:
            logger.debug(f"[brokers.stoxkart] Non-fatal exception suppressed: {e_suppressed}")
        return []
