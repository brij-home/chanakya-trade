"""
brokers/fyers.py
─────────────────
Fyers API v3 BrokerAPI facade composing modular `brokers/fyers_parts/*` mixins.

Docs: https://myapi.fyers.in/docsv3
"""

from __future__ import annotations

import logging
import threading
import time  # noqa: F401

from brokers.base import (  # noqa: F401
    BrokerAPI,
    Funds,
    Holding,
    OptionsContract,
    Order,
    OrderRequest,
    OrderResponse,
    Position,
    Quote,
    UserProfile,
)
from brokers.fyers_parts.account import FyersAccountMixin
from brokers.fyers_parts.analytics import FyersAnalyticsMixin
from brokers.fyers_parts.auth import FyersAuthMixin
from brokers.fyers_parts.gtt_and_smart import FyersGttAndSmartMixin
from brokers.fyers_parts.history import FyersHistoryMixin
from brokers.fyers_parts.margin import FyersMarginMixin
from brokers.fyers_parts.market_data import FyersMarketDataMixin
from brokers.fyers_parts.options_chain import FyersOptionsChainMixin
from brokers.fyers_parts.orders import FyersOrdersMixin
from brokers.fyers_parts.session_client import (  # noqa: F401
    TOKEN_EXPIRY,
    TOKEN_FILE,
    FyersSessionClientMixin,
)
from brokers.fyers_parts.symbols import (  # noqa: F401
    _FYERS_INDEX_MAP,
    _INDEX_PREFIXES,
    _MONTH_MAP,
    _REVERSE_WEEKLY_MONTH_MAP,
    _WEEKLY_MONTH_MAP,
    _get_fyers_contract_lot_size,
    _parse_expiry_from_fyers_symbol,
    _resolve_commodity_contract,
    _resolve_currency_contract,
    _resolve_default_tick,
    _to_fyers_symbol,
    format_fyers_option_symbol,
    round_price_to_tick,
    round_qty_to_lot,
    to_fyers_symbol,
    validate_lot_qty,
)
from brokers.fyers_parts.transport import (  # noqa: F401
    _FYERS_AUTH_RECOVERY_TLS,
    _FYERS_SDK_TLS,
    _GLOBAL_FYERS_AUTH_LOCK,
    _FyersApiProbeNoiseFilter,
    _ThreadLocalErrorResp,
    _attach_safe_json_hook,
    _begin_fyers_inflight,
    _call_sdk_read_with_transient_retry,
    _cb_is_tripped,
    _end_fyers_inflight,
    _extract_fy_id_from_token,
    _extract_fyers_error_message,
    _extract_retry_after_seconds,
    _get_auth_backoff_remaining,
    _get_sdk,
    _is_fyers_auth_error,
    _is_fyers_rate_limit_error,
    _is_fyers_transport_error,
    _is_fyers_transport_error_resp,
    _is_real_fyers_model,
    _is_real_sdk_method,
    _log_rate_gate_denied,
    _pace_screener_call,
    _patch_fyers_rest_service,
    _push_screener_backoff,
    _record_fyers_failure_if_applicable,
    _record_sdk_outcome,
    _replay_sdk_log_records,
    _reset_auth_backoff,
    _resolve_fyers_rest_timeout,
    _resolve_order_proxy_url,
    _warn_circuit_breaker_open,
    FyersRateLimiter,
)
from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker  # noqa: F401
from market.fyers_rate_gate import (  # noqa: F401
    FyersCallCategory,
    OrderActionPriority,
    UnifiedFyersRateGate,
    get_fyers_rate_gate,
)

logger = logging.getLogger(__name__)

_fyers_rate_limiter = get_fyers_rate_gate()
_GLOBAL_QUOTES_V2_LOCK = threading.Lock()
_GLOBAL_QUOTES_V2_BLOCKED_UNTIL: float = 0.0
_GLOBAL_SCREENER_NEXT_SLOT_MONO: float = 0.0


class FyersAPI(
    FyersSessionClientMixin,
    FyersAuthMixin,
    FyersAccountMixin,
    FyersMarketDataMixin,
    FyersOptionsChainMixin,
    FyersOrdersMixin,
    FyersGttAndSmartMixin,
    FyersHistoryMixin,
    FyersAnalyticsMixin,
    FyersMarginMixin,
    BrokerAPI,
):
    """Fyers API v3 broker composed from focused `<750L` domain mixins."""
