"""Fyers profile, funds, portfolio, killswitch status, and capability probes mixin."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from brokers.base import Funds, Holding, Position, UserProfile
from brokers.fyers_parts import transport as _tr
from market.fyers_circuit_breaker import CircuitPlane
from market.fyers_rate_gate import FyersCallCategory

logger = logging.getLogger("brokers.fyers")


class FyersAccountMixin:
    """Profile, funds, holdings, positions, killswitch, and data-token helpers."""

    def get_profile(self) -> UserProfile:
        if self._profile and not self._is_token_expired(self._token_ts):
            return self._profile
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            self._profile = None
            raise PermissionError(
                "Fyers circuit breaker is OPEN. Profile requests blocked to avoid dead-session rate exhaustion."
            )
        if not self.is_authenticated():
            self._profile = None
            raise PermissionError(
                "Fyers session is expired or unauthenticated. Please login via /fyers/login."
            )

        if not _tr._facade_rate_limiter().acquire(
            category=FyersCallCategory.TX_AUX
        ):  # read-only positions query uses TX_AUX
            raise PermissionError("Fyers rate gate denied permit for profile.")
        fyers = self._get_fyers()
        if not fyers:
            self._profile = None
            raise PermissionError("Fyers SDK instance unavailable (missing or expired token).")

        req_token_ts = getattr(self, "_token_ts", 0.0)
        data = fyers.get_profile()
        if _tr._is_fyers_auth_error(data):
            logger.warning(
                f"[FyersAPI] Profile API auth rejection ({data.get('message')}). Retrying after auto-reauth..."
            )
            if self._handle_auth_failure(failed_ts=req_token_ts):
                fyers = self._get_fyers()
                if fyers and _tr._facade_rate_limiter().acquire(
                    category=FyersCallCategory.ORDER
                ):  # _fyers_rate_limiter.acquire
                    data = fyers.get_profile()

        if not isinstance(data, dict) or data.get("s") != "ok" or not data.get("data"):
            self._profile = None
            err_msg = _tr._extract_fyers_error_message(data)
            _tr._record_fyers_failure_if_applicable(
                data, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.EXECUTION
            )
            raise PermissionError(f"Fyers profile request rejected: {err_msg}")

        _tr._facade_circuit_breaker().record_success(CircuitPlane.EXECUTION)

        payload = data.get("data", {})
        raw_is_prime = payload.get("is_prime")
        is_prime_flag = bool(raw_is_prime) if isinstance(raw_is_prime, bool) else None
        if is_prime_flag is not None:
            try:
                from datetime import datetime
                from config.constants import IST
                from config.paths import app_data_path
                from engine.storage.atomic_json import atomic_write_json

                atomic_write_json(
                    app_data_path("fyers_profile_meta.json"),
                    {
                        "is_prime": is_prime_flag,
                        "checked_at_ist": datetime.now(IST).isoformat(),
                        "source": "FYERS_PROFILE_API",
                    },
                    indent=2,
                    fsync=False,
                )
            except Exception as exc_pm:
                logger.debug("[FyersAPI] Could not cache is_prime metadata: %s", exc_pm)
        self._profile = UserProfile(
            user_id=payload.get("fy_id", ""),
            name=payload.get("name", ""),
            email=payload.get("email_id", ""),
            broker="Fyers",
            is_prime=is_prime_flag,
        )
        return self._profile

    def invalidate_portfolio_caches(self) -> None:
        """Invalidate in-RAM funds, holdings, and positions caches immediately."""
        with getattr(self, "_portfolio_cache_lock", threading.Lock()):
            self._funds_cache = None
            self._holdings_cache = None
            self._positions_cache = None

    def get_funds(self, bypass_cache: bool = False) -> Funds:
        if not bypass_cache and self._funds_cache:
            ts, cached_funds = self._funds_cache
            if time.time() - ts < 3.0:
                return cached_funds
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            raise PermissionError(
                "Fyers circuit breaker is OPEN. Funds requests blocked to avoid dead-session rate exhaustion."
            )
        if not self.is_authenticated():
            raise PermissionError("Fyers session is expired or unauthenticated.")
        if not _tr._facade_rate_limiter().acquire(
            category=FyersCallCategory.TX_AUX
        ):  # read-only positions query uses TX_AUX
            raise PermissionError("Fyers rate gate denied permit for funds.")
        fyers = self._get_fyers()
        if not fyers:
            raise PermissionError("Fyers SDK instance unavailable.")
        req_token_ts = getattr(self, "_token_ts", 0.0)
        data = fyers.funds()
        if _tr._is_fyers_auth_error(data):
            logger.warning(
                f"[FyersAPI] Funds API auth rejection ({data.get('message')}). Retrying after auto-reauth..."
            )
            if self._handle_auth_failure(failed_ts=req_token_ts):
                fyers = self._get_fyers()
                if fyers and _tr._facade_rate_limiter().acquire(
                    category=FyersCallCategory.ORDER
                ):  # _fyers_rate_limiter.acquire
                    data = fyers.funds()

        if not isinstance(data, dict) or data.get("s") != "ok":
            err_msg = _tr._extract_fyers_error_message(data)
            _tr._record_fyers_failure_if_applicable(
                data, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.EXECUTION
            )
            raise RuntimeError(f"Fyers funds request failed: {err_msg}")

        _tr._facade_circuit_breaker().record_success(CircuitPlane.EXECUTION)

        payload = data.get("fund_limit", [])
        cash = next((float(x.get("equityAmount", 0)) for x in payload if x.get("id") == 10), 0.0)
        margin = next((float(x.get("equityAmount", 0)) for x in payload if x.get("id") == 12), 0.0)
        total = next((float(x.get("equityAmount", 0)) for x in payload if x.get("id") == 1), 0.0)
        funds_res = Funds(
            available_cash=cash,
            used_margin=margin,
            total_balance=total,
        )
        with self._portfolio_cache_lock:
            self._funds_cache = (time.time(), funds_res)
        return funds_res

    def get_holdings(self, bypass_cache: bool = False) -> list[Holding]:
        if not bypass_cache and self._holdings_cache:
            ts, cached_holdings = self._holdings_cache
            if time.time() - ts < 15.0:
                return list(cached_holdings)
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return []
        if not _tr._facade_rate_limiter().acquire(
            category=FyersCallCategory.TX_AUX
        ):  # _fyers_rate_limiter.acquire
            _tr._log_rate_gate_denied("holdings query", default_level=logging.WARNING)
            return []
        fyers = self._get_fyers()
        if not fyers:
            return []
        req_token_ts = getattr(self, "_token_ts", 0.0)
        data = fyers.holdings()
        if _tr._is_fyers_auth_error(data):
            logger.warning(f"[FyersAPI] Holdings API auth rejection ({data.get('message')}).")
            if self._handle_auth_failure(failed_ts=req_token_ts):
                fyers = self._get_fyers()
                if fyers and _tr._facade_rate_limiter().acquire(
                    category=FyersCallCategory.TX_AUX
                ):  # _fyers_rate_limiter.acquire
                    data = fyers.holdings()

        if not isinstance(data, dict) or data.get("s") != "ok":
            err_msg = data.get("message", "") if isinstance(data, dict) else str(data)
            _tr._record_fyers_failure_if_applicable(
                data, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.EXECUTION
            )
            return []

        _tr._facade_circuit_breaker().record_success(CircuitPlane.EXECUTION)

        holdings = []
        for item in data.get("holdings", []):
            qty = int(item.get("quantity", 0))
            avg_px = float(item.get("costPrice", 0))
            ltp = float(item.get("ltp", avg_px))
            symbol = item.get("symbol", "")
            raw_body = symbol.split(":", 1)[-1] if ":" in symbol else symbol
            ticker = (
                raw_body.rsplit("-", 1)[0]
                if raw_body.endswith(("-EQ", "-BE", "-BZ", "-SM", "-ST", "-BL", "-INDEX"))
                else raw_body
            )
            pnl = float(item.get("pl", 0))
            pnl_pct = ((ltp - avg_px) / avg_px * 100) if avg_px else 0.0
            exch_out = symbol.split(":", 1)[0].upper() if ":" in symbol else "NSE"
            holdings.append(
                Holding(
                    symbol=ticker,
                    exchange=exch_out,
                    quantity=qty,
                    avg_price=avg_px,
                    last_price=ltp,
                    pnl=pnl,
                    pnl_pct=round(pnl_pct, 2),
                    day_change=0.0,
                    day_change_pct=0.0,
                )
            )
        with self._portfolio_cache_lock:
            self._holdings_cache = (time.time(), list(holdings))
        return holdings

    def get_positions(self, bypass_cache: bool = False) -> list[Position]:
        if not bypass_cache and self._positions_cache:
            ts, cached_positions = self._positions_cache
            if time.time() - ts < 3.0:
                return list(cached_positions)
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return []
        if not self.is_authenticated():
            return []
        if not _tr._facade_rate_limiter().acquire(
            category=FyersCallCategory.TX_AUX
        ):  # read-only positions query uses TX_AUX
            _tr._log_rate_gate_denied("positions query", default_level=logging.WARNING)
            return []
        fyers = self._get_fyers()
        if not fyers:
            return []
        req_token_ts = getattr(self, "_token_ts", 0.0)
        data = fyers.positions()
        if _tr._is_fyers_auth_error(data):
            logger.warning(f"[FyersAPI] Positions API auth rejection ({data.get('message')}).")
            if self._handle_auth_failure(failed_ts=req_token_ts):
                fyers = self._get_fyers()
                if fyers and _tr._facade_rate_limiter().acquire(
                    category=FyersCallCategory.ORDER
                ):  # _fyers_rate_limiter.acquire
                    data = fyers.positions()

        if not isinstance(data, dict) or data.get("s") != "ok":
            err_msg = data.get("message", "") if isinstance(data, dict) else str(data)
            _tr._record_fyers_failure_if_applicable(
                data, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.EXECUTION
            )
            return []

        _tr._facade_circuit_breaker().record_success(CircuitPlane.EXECUTION)

        positions = []
        for item in data.get("netPositions", []):
            qty = int(item.get("netQty", 0))
            if qty == 0:
                continue
            avg = float(item.get("avgPrice", 0))
            ltp = float(item.get("ltp", avg))
            symbol = item.get("symbol", "")
            raw_body = symbol.split(":", 1)[-1] if ":" in symbol else symbol
            ticker = (
                raw_body.rsplit("-", 1)[0]
                if raw_body.endswith(("-EQ", "-BE", "-BZ", "-SM", "-ST", "-BL", "-INDEX"))
                else raw_body
            )
            exch_pos = str(
                item.get("exchange") or (symbol.split(":", 1)[0] if ":" in symbol else "NSE")
            ).upper()
            inst_type = (
                "OPT"
                if ticker.endswith(("CE", "PE")) and any(ch.isdigit() for ch in ticker)
                else (
                    "FUT" if ticker.endswith("FUT") and any(ch.isdigit() for ch in ticker) else "EQ"
                )
            )
            positions.append(
                Position(
                    symbol=ticker,
                    exchange=exch_pos,
                    product=item.get("productType", "CNC"),
                    quantity=qty,
                    avg_price=avg,
                    last_price=ltp,
                    pnl=float(item.get("pl", 0)),
                    instrument_type=inst_type,
                )
            )
        with self._portfolio_cache_lock:
            self._positions_cache = (time.time(), list(positions))
        return positions

    def get_killswitch_status(self) -> dict[str, Any]:
        """Retrieve broker-level Kill Switch status, open positions, and pending orders count."""
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"status": "UNAVAILABLE", "message": "Fyers circuit breaker OPEN"}
        if not _tr._facade_rate_limiter().acquire(
            category=FyersCallCategory.TX_AUX
        ):  # read-only positions query uses TX_AUX
            return {"status": "UNAVAILABLE", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers or not _tr._is_real_sdk_method(fyers, "get_killswitch_status"):
            return {
                "status": "UNAVAILABLE",
                "message": "Fyers get_killswitch_status SDK method unavailable",
            }
        try:
            res = fyers.get_killswitch_status()
            if not isinstance(res, dict) or res.get("s") != "ok":
                _tr._record_sdk_outcome(res, plane=CircuitPlane.EXECUTION)
                return {
                    "status": "ERROR",
                    "message": res.get("message", "Failed to query killswitch status")
                    if isinstance(res, dict)
                    else str(res),
                    "raw": res,
                }
            _tr._facade_circuit_breaker().record_success(CircuitPlane.EXECUTION)
            data = res.get("data", res) if isinstance(res.get("data"), dict) else res
            return {
                "status": "ok",
                "killswitch_active": bool(data.get("killswitch", False)),
                "open_positions": int(
                    data.get("openPositions", data.get("open_positions", 0)) or 0
                ),
                "pending_orders": int(
                    data.get("pendingOrders", data.get("pending_orders", 0)) or 0
                ),
                "raw": res,
            }
        except Exception as exc:
            return {"status": "ERROR", "message": str(exc)}

    def generate_data_token(self, app_id_hash: str = "", refresh_token: str = "") -> dict[str, Any]:
        """Generate a read-only data token via Fyers SDK generate_data_token when supported."""
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"status": "UNAVAILABLE", "message": "Fyers circuit breaker OPEN"}
        if not _tr._facade_rate_limiter().acquire(
            category=FyersCallCategory.TX_AUX
        ):  # _fyers_rate_limiter.acquire
            return {"status": "UNAVAILABLE", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers or not _tr._is_real_sdk_method(fyers, "generate_data_token"):
            return {
                "status": "UNAVAILABLE",
                "message": "Fyers generate_data_token SDK method unavailable",
            }
        payload: dict[str, Any] = {}
        if app_id_hash:
            payload["appIdHash"] = app_id_hash
        if refresh_token:
            payload["refresh_token"] = refresh_token
        try:
            res = fyers.generate_data_token(payload)
            if isinstance(res, dict) and res.get("s") == "ok":
                _tr._facade_circuit_breaker().record_success(CircuitPlane.EXECUTION)
            return (
                res if isinstance(res, dict) else {"status": "error", "message": "Invalid response"}
            )
        except Exception as exc:
            return {"status": "error", "message": str(exc)}

    def get_fyers_capability_status(self) -> dict[str, Any]:
        """Return honest live entitlement, SDK capability, RateGate, WS, and TBT diagnostic snapshot."""
        from brokers.fyers_parts.transport import _GLOBAL_QUOTES_V2_BLOCKED_UNTIL

        fyers = self._fyers
        is_auth = bool(self._access_token and not self._is_token_expired(self._token_ts))
        sdk_cls = None
        if fyers is None:
            try:
                from fyers_apiv3.fyersModel import FyersModel as _SDKModel

                sdk_cls = _SDKModel
            except Exception:
                sdk_cls = None
        probe_target = fyers if fyers is not None else sdk_cls

        def _cap_ready(method_name: str) -> bool:
            if fyers is not None:
                return bool(_tr._is_real_sdk_method(fyers, method_name))
            return bool(sdk_cls is not None and callable(getattr(sdk_cls, method_name, None)))

        gate_diag = _tr._facade_rate_limiter().get_diagnostics()
        transports: dict[str, bool] = {}
        try:
            import importlib.util
            import market.fyers_socket_patch  # noqa: F401

            for sub in ("data_ws", "tbt_ws", "order_ws"):
                transports[sub] = (
                    importlib.util.find_spec(f"fyers_apiv3.FyersWebsocket.{sub}") is not None
                )
        except Exception:
            transports = {"data_ws": False, "tbt_ws": False, "order_ws": False}

        order_ws_active = False
        try:
            from market.fyers_order_stream import fyers_order_stream

            order_ws_active = bool(getattr(fyers_order_stream, "is_connected", False))
        except Exception:
            order_ws_active = False

        ws_arbiter_status: dict[str, Any] = {}
        try:
            from market.fyers_ws_arbiter import get_fyers_ws_arbiter

            ws_arbiter_status = get_fyers_ws_arbiter().get_status()
        except Exception:
            ws_arbiter_status = {}

        span_ready = bool(is_auth and probe_target is not None)
        return {
            "authenticated": is_auth,
            "sdk_available": probe_target is not None,
            "plan": gate_diag.get("plan", "UNKNOWN"),
            "quotes_v2_ready": bool(is_auth and _cap_ready("quotes_v2")),
            "quotes_v2_blocked": time.monotonic()
            < max(
                float(getattr(self, "_quotes_v2_blocked_until", 0.0) or 0.0),
                float(_GLOBAL_QUOTES_V2_BLOCKED_UNTIL or 0.0),
            ),
            "span_margin_ready": span_ready,
            "futures_chain_ready": bool(is_auth and _cap_ready("futures_chain")),
            "expiry_dates_ready": bool(is_auth and _cap_ready("expiry_dates")),
            "fno_historical_ready": bool(is_auth and _cap_ready("fno_historical_data")),
            "expired_contracts_ready": bool(is_auth and _cap_ready("history_underlying_symbols")),
            "screeners_v3_ready": bool(is_auth and _cap_ready("screeners_standard")),
            "killswitch_status_ready": bool(is_auth and _cap_ready("get_killswitch_status")),
            "smart_orderbook_ready": bool(is_auth and _cap_ready("smart_orderbook_with_filter")),
            "orderhistory_ready": bool(is_auth and _cap_ready("orderhistory")),
            "data_token_note": "fyersModel.generate_data_token targets legacy TrueData vendor plugin, not a REST quota bypass.",
            "order_socket_active": order_ws_active,
            "order_socket_paused": bool(ws_arbiter_status.get("order_socket_paused", False)),
            "order_socket_policy": str(ws_arbiter_status.get("order_socket_policy", "UNKNOWN")),
            "ws_arbiter": ws_arbiter_status,
            "transports": transports,
            "rate_gate": {
                "status": gate_diag.get("status"),
                "daily_requests": gate_diag.get("daily_requests"),
                "daily_data_requests": gate_diag.get("daily_data_requests"),
                "daily_tx_requests": gate_diag.get("daily_tx_requests"),
                "daily_budget_remaining": gate_diag.get("daily_budget_remaining"),
                "data_remaining_min_budget": gate_diag.get("data_remaining_min_budget"),
                "tx_remaining_min_budget": gate_diag.get("tx_remaining_min_budget"),
                "tx_max_per_min": gate_diag.get("tx_max_per_min"),
                "screener_daily_cap": gate_diag.get("screener_daily_cap"),
                "daily_429_strikes": gate_diag.get("daily_429_strikes"),
                "daily_429_strikes_data": gate_diag.get("daily_429_strikes_data"),
                "daily_429_strikes_tx": gate_diag.get("daily_429_strikes_tx"),
                "minute_shield_active": gate_diag.get("minute_shield_active"),
                "rest_of_day_block_risk": gate_diag.get("rest_of_day_block_risk"),
                "aimd_scale_data": gate_diag.get("aimd_scale_data"),
                "aimd_scale_tx": gate_diag.get("aimd_scale_tx"),
                "quotes_chunk_size": gate_diag.get("quotes_chunk_size"),
            },
        }
