"""
web/services/portfolio_service.py
─────────────────────────────────
Broker authentication status matrix, multi-broker portfolio aggregation,
and broker session file map extracted from web/api.py.
"""

from __future__ import annotations

import concurrent.futures as _cf
import logging
import os
from typing import Optional

from config.paths import app_data_path
from engine.shared_executors import get_io_executor as _get_health_hub_executor
from market.single_flight_cache import SingleFlightCache
from web.services.auth_oauth_service import (
    _angelone_auth,
    _env,
    _flattrade_auth,
    _fyers_auth,
    _groww_auth,
    _has_angelone,
    _has_flattrade,
    _has_fyers,
    _has_groww,
    _has_kotak,
    _has_mstock,
    _has_shoonya,
    _has_stoxkart,
    _has_upstox,
    _has_zerodha,
    _kotak_auth,
    _mstock_auth,
    _shoonya_auth,
    _stoxkart_auth,
    _upstox_auth,
    _zerodha_auth,
)

logger = logging.getLogger("chanakya.web.portfolio")

_PORTFOLIO_SF_CACHE: SingleFlightCache[Optional[dict]] = SingleFlightCache(
    soft_ttl=2.0,
    hard_ttl=2.0,
    max_size=8,
    name="portfolio_summary",
    flight_timeout=15.0,
    negative_ttl=0.5,
    is_negative_fn=lambda v: v is None,
)


def invalidate_portfolio_cache() -> int:
    """Clear short-TTL portfolio summary cache (call after order/position mutations)."""
    return _PORTFOLIO_SF_CACHE.clear()


reset_all = invalidate_portfolio_cache

_BROKER_SESSION_FILES = {
    "zerodha": app_data_path("zerodha.json"),
    "groww": app_data_path("groww.json"),
    "angel_one": app_data_path("angelone.json"),
    "upstox": app_data_path("upstox.json"),
    "fyers": app_data_path("fyers.json"),
    "stoxkart": app_data_path("stoxkart.json"),
    "shoonya": app_data_path("shoonya.json"),
    "mstock": app_data_path("mstock.json"),
    "flattrade": app_data_path("flattrade.json"),
}


def compute_status_sync() -> dict:
    """Compute configured/authenticated/role dictionary across all supported brokers."""
    from brokers.session import get_broker_role
    from web.routers.broker_status_helpers import (
        compute_fyers_token_expiry_meta,
        resolve_broker_rtt_ms,
    )

    fyers_tok_meta = compute_fyers_token_expiry_meta()
    fyers_rtt = resolve_broker_rtt_ms("fyers")
    flattrade_rtt = resolve_broker_rtt_ms("flattrade")

    return {
        "zerodha": {
            "configured": _has_zerodha(),
            "authenticated": _zerodha_auth(),
            "role": get_broker_role("zerodha"),
        },
        "groww": {
            "configured": _has_groww(),
            "authenticated": _groww_auth(),
            "role": get_broker_role("groww"),
        },
        "angel_one": {
            "configured": _has_angelone(),
            "authenticated": _angelone_auth(),
            "role": get_broker_role("angelone"),
        },
        "upstox": {
            "configured": _has_upstox(),
            "authenticated": _upstox_auth(),
            "role": get_broker_role("upstox"),
        },
        "fyers": {
            "configured": _has_fyers(),
            "authenticated": _fyers_auth(),
            "role": get_broker_role("fyers"),
            "rtt_ms": fyers_rtt,
            **fyers_tok_meta,
        },
        "stoxkart": {
            "configured": _has_stoxkart(),
            "authenticated": _stoxkart_auth(),
            "role": get_broker_role("stoxkart"),
        },
        "shoonya": {
            "configured": _has_shoonya(),
            "authenticated": _shoonya_auth(),
            "role": get_broker_role("shoonya"),
        },
        "mstock": {
            "configured": _has_mstock(),
            "authenticated": _mstock_auth(),
            "role": get_broker_role("mstock"),
        },
        "kotak": {
            "configured": _has_kotak(),
            "authenticated": _kotak_auth(),
            "role": get_broker_role("kotak"),
        },
        "flattrade": {
            "configured": _has_flattrade(),
            "authenticated": _flattrade_auth(),
            "role": get_broker_role("flattrade"),
            "rtt_ms": flattrade_rtt,
        },
    }


def compute_portfolio_sync(
    source: str = "auto",
    *,
    force_refresh: bool = False,
    use_cache: Optional[bool] = None,
) -> Optional[dict]:
    """Aggregate holdings, positions, and funds across connected brokers or paper simulator."""
    src = (source or "auto").strip().lower()
    is_test_env = bool(
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )
    should_cache = (not is_test_env) if use_cache is None else bool(use_cache)
    if not should_cache:
        return _compute_portfolio_uncached(src)
    return _PORTFOLIO_SF_CACHE.get_or_fetch_sync(
        src,
        lambda: _compute_portfolio_uncached(src),
        force_refresh=force_refresh,
    )


def _compute_portfolio_uncached(src: str = "auto") -> Optional[dict]:
    holdings: list[dict] = []
    positions: list[dict] = []
    total_cash = total_margin = total_balance = 0.0
    active_brokers: list[str] = []

    _BROKER_TIMEOUT = 8.0

    def _try(name: str, factory):
        nonlocal total_cash, total_margin, total_balance

        def _fetch():
            b = factory()
            if not b.is_authenticated():
                return None
            f = b.get_funds()
            h_list = []
            for h in b.get_holdings():
                h_list.append(
                    {
                        "broker": name,
                        "symbol": h.symbol,
                        "qty": h.quantity,
                        "avg_price": h.avg_price,
                        "ltp": h.last_price,
                        "pnl": h.pnl,
                        "current_value": round(h.last_price * h.quantity, 2),
                    }
                )
            p_list = []
            for p in b.get_positions():
                p_list.append(
                    {
                        "broker": name,
                        "symbol": p.symbol,
                        "product": p.product,
                        "qty": p.quantity,
                        "avg_price": p.avg_price,
                        "ltp": p.last_price,
                        "pnl": p.pnl,
                    }
                )
            return (f, h_list, p_list)

        try:
            future = _get_health_hub_executor().submit(_fetch)
            try:
                result = future.result(timeout=_BROKER_TIMEOUT)
            except _cf.TimeoutError:
                future.cancel()
                return
            if result is None:
                return
            f, h_list, p_list = result
            active_brokers.append(name)
            total_cash += f.available_cash
            total_margin += f.used_margin
            total_balance += f.total_balance
            holdings.extend(h_list)
            positions.extend(p_list)
        except Exception as e_suppressed:
            logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    if src != "paper":
        if _has_zerodha():
            from brokers.zerodha import ZerodhaAPI

            _try("zerodha", lambda: ZerodhaAPI(_env("KITE_API_KEY"), _env("KITE_API_SECRET")))
        if _has_groww():
            from brokers.groww import GrowwAPI

            _try("groww", lambda: GrowwAPI(_env("GROWW_CLIENT_ID"), _env("GROWW_CLIENT_SECRET")))
        if _has_angelone():
            from brokers.angelone import AngelOneAPI

            _try(
                "angel_one",
                lambda: AngelOneAPI(
                    _env("ANGEL_API_KEY"),
                    _env("ANGEL_CLIENT_CODE"),
                    _env("ANGEL_PASSWORD"),
                    _env("ANGEL_TOTP_SECRET"),
                ),
            )
        if _has_upstox():
            from brokers.upstox import UpstoxAPI

            _try("upstox", lambda: UpstoxAPI(_env("UPSTOX_API_KEY"), _env("UPSTOX_API_SECRET")))
        if _has_fyers():
            from brokers.fyers import FyersAPI

            _try("fyers", lambda: FyersAPI(_env("FYERS_APP_ID"), _env("FYERS_SECRET_KEY")))
        if _has_shoonya():
            from brokers.shoonya import ShoonyaAPI

            _try("shoonya", ShoonyaAPI)
        if _has_mstock():
            from brokers.mstock import MStockAPI

            _try("mstock", MStockAPI)
        if _has_kotak():
            from brokers.kotak import KotakNeoAPI

            _try("kotak", KotakNeoAPI)
        if _has_flattrade():
            from brokers.flattrade import FlattradeAPI

            _try("flattrade", FlattradeAPI)

    if src == "paper" or (src == "auto" and not active_brokers):
        try:
            from engine.paper import PaperBroker

            paper = PaperBroker()
            active_brokers.append("Paper Simulator")
            f = paper.get_funds()
            total_cash += f.available_cash
            total_margin += f.used_margin
            total_balance += f.total_balance
            for h in paper.get_holdings():
                holdings.append(
                    {
                        "broker": "Paper",
                        "symbol": h.symbol,
                        "qty": h.quantity,
                        "avg_price": h.avg_price,
                        "ltp": h.last_price,
                        "pnl": h.pnl,
                        "current_value": round(h.last_price * h.quantity, 2),
                    }
                )
            for p in paper.get_positions():
                positions.append(
                    {
                        "broker": "Paper",
                        "symbol": p.symbol,
                        "product": p.product,
                        "qty": p.quantity,
                        "avg_price": p.avg_price,
                        "ltp": p.last_price,
                        "pnl": p.pnl,
                    }
                )
        except Exception as e_suppressed:
            logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    if not active_brokers:
        return None

    total_pnl = sum(h["pnl"] for h in holdings) + sum(p["pnl"] for p in positions)
    return {
        "brokers": active_brokers,
        "source": "paper" if "Paper Simulator" in active_brokers else "broker",
        "has_paper": True,
        "funds": {
            "available_cash": round(total_cash, 2),
            "used_margin": round(total_margin, 2),
            "total_balance": round(total_balance, 2),
            "currency": "INR",
        },
        "holdings": holdings,
        "positions": positions,
        "total_pnl": round(total_pnl, 2),
        "holding_count": len(holdings),
        "position_count": len(positions),
    }
