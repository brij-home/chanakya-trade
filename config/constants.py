"""
config/constants.py
───────────────────
Centralized constants for ChanakyaTrade.

Import from here instead of defining locally in each module.
Prevents duplication of IST timezone, market hours, and path constants
across the codebase (historically defined in 8+ separate files).
"""

from __future__ import annotations

import os

from datetime import datetime, timezone, timedelta
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

# ── Timezone ─────────────────────────────────────────────────────────────────

#: Indian Standard Time (UTC+5:30) offset
IST = timezone(timedelta(hours=5, minutes=30))

#: Indian Standard Time IANA ZoneInfo instance
IST_ZONE = ZoneInfo("Asia/Kolkata")


def now_ist() -> datetime:
    """Canonical truth timestamp in Indian Standard Time (IST, UTC+05:30)."""
    return datetime.now(IST)


# ── NSE/BSE Market Hours (HHMM integers for fast comparison) ──────────────────

#: Pre-open session start: 9:00 IST
PRE_OPEN_START_HHMM: int = 900

#: Regular session open: 9:15 IST
MARKET_OPEN_HHMM: int = 915

#: Regular session close: 15:30 IST
MARKET_CLOSE_HHMM: int = 1530

#: Post-close / after-market session end: 16:00 IST
AFTER_MARKET_CLOSE_HHMM: int = 1600

# ── MCX Commodity Market Hours ────────────────────────────────────────────────

#: MCX morning open: 9:00 IST
MCX_OPEN_HHMM: int = 900

#: MCX agri / early close: 17:00 IST
MCX_AGRI_CLOSE_HHMM: int = 1700

#: MCX non-agri / evening close: 23:30 IST
MCX_EVENING_CLOSE_HHMM: int = 2330

#: MCX crude oil / extended close: 23:55 IST
MCX_EXTENDED_CLOSE_HHMM: int = 2355

# ── Data Directory ────────────────────────────────────────────────────────────

#: Environment variable name for custom data directory
TRADING_PLATFORM_DATA_ENV: str = "TRADING_PLATFORM_DATA"

#: Default data directory name under user home
DEFAULT_DATA_DIR_NAME: str = ".trading_platform"

# ── F&O Lot Sizes (Official NSE/BSE Master — Dec 2026 active; Jan 2027+ SENSEX=25 via effective_lot_size) ─

NIFTY_LOT_SIZE: int = 65
BANKNIFTY_LOT_SIZE: int = 30
FINNIFTY_LOT_SIZE: int = 60
MIDCPNIFTY_LOT_SIZE: int = 120
SENSEX_LOT_SIZE: int = (
    20  # Dec 2026 expiries = 20; Jan 2027+ expiries = 25 (BSE Notice 20260930-58)
)
BANKEX_LOT_SIZE: int = 30


# ── Session Focus & Workload Prioritization ────────────────────────────────────

#: Default operational focus mode during live trading sessions.
#: 'FNO_ONLY': Strict domestic F&O discovery; preserve existing-exposure monitoring.
#: 'FNO_PRIORITY': Prioritize NSE/BSE F&O while keeping cash/multi-asset discovery active.
#: 'BALANCED': Standard multi-asset operation across all segments.
SESSION_FOCUS_MODE: str = "FNO_ONLY"

#: Default focus profile during live PAPER burn-in and Stage-1 Live execution.
PAPER_BURN_IN_FOCUS_MODE: str = "INDEX_GG4_DESK"

#: Core domestic derivative index universe under `INDEX_GG4_DESK` (zero 214-stock F&O churn).
GG4_INDEX_SLEEVES: tuple[str, ...] = (
    "S1_0DTE_BO_EMA",
    "S2_PM_PB_CR",
    "S3_0DTE_GEX_FLY",
    "S4_0DTE_CONDOR_COMB",
)
INDEX_GG4_DESK_ROOTS: tuple[str, ...] = ("NIFTY", "BANKNIFTY", "SENSEX")
INDEX_GG4_DESK_CONTEXT_ROOTS: tuple[str, ...] = ("NIFTY", "BANKNIFTY", "SENSEX", "INDIAVIX")
INDEX_GG4_DESK_WS_SYMBOLS: tuple[str, ...] = (
    "NSE:NIFTY50-INDEX",
    "NSE:NIFTYBANK-INDEX",
    "BSE:SENSEX-INDEX",
    "NSE:INDIAVIX-INDEX",
)
INDEX_GG4_DESK_DETECTORS: frozenset[str] = frozenset(
    {
        "index_micro_scalp",
        "mtf_ote_stoch_scalp",
        "0dte_gamma_unpin",
        "smt_sweeps",
        "index_calls",
        "index_puts",
        "opening_drives",
        "index_contagion",
        "afternoon_thrusts",
        "order_book_thrusts",
        "initial_balance",
        "defined_risk_neutral",
        "index_positional",
        "order_flow_divergence",
    }
)

#: Option B focus desk: 4 indices (NIFTY, BANKNIFTY, SENSEX, MIDCPNIFTY) + index constituents + top Fyers Screener F&O stocks.
INDEX_SCREENER_DESK_ROOTS: tuple[str, ...] = ("NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY")
INDEX_SCREENER_DESK_CONTEXT_ROOTS: tuple[str, ...] = (
    "NIFTY",
    "BANKNIFTY",
    "SENSEX",
    "MIDCPNIFTY",
    "INDIAVIX",
)
INDEX_SCREENER_DESK_WS_SYMBOLS: tuple[str, ...] = (
    "NSE:NIFTY50-INDEX",
    "NSE:NIFTYBANK-INDEX",
    "BSE:SENSEX-INDEX",
    "NSE:MIDCPNIFTY-INDEX",
    "NSE:INDIAVIX-INDEX",
)
INDEX_SCREENER_SCREENER_CAP: int = 20
INDEX_SCREENER_DESK_DETECTORS: frozenset[str] = INDEX_GG4_DESK_DETECTORS | frozenset(
    {
        "squeeze",
        "sparks",
        "orb",
        "options_momentum",
        "gamma_blasts",
        "trend_pullback",
        "breakout_retest",
        "institutional_reversal",
        "smc_ob_retest",
        "predator_sweeps",
        "turtle_soup",
    }
)

# ── Alert & Analysis TTLs ─────────────────────────────────────────────────────

#: Default analysis cache TTL in seconds (15 minutes)
ANALYSIS_CACHE_TTL_SECONDS: int = 900

# ── Interest Rate & Macro Valuation Benchmarks (SSOT — updated 29 Dec 2026) ────

#: Canonical risk-free rate in decimal form (6.11% 91-day T-bill late Dec 2026; RBI Repo 6.00% eff. 2026-12-04)
RISK_FREE_RATE: float = 0.0611

#: Canonical India 10-year G-Sec risk-free benchmark in percent (CAPM / DCF; 29 Dec 2026 ~7.29%)
RBI_GSEC_YIELD_10Y_PCT: float = 7.29

#: Alert dedup/cooldown window in seconds
ALERT_DEDUP_TTL_SECONDS: int = 90

#: Delisted symbol blacklist TTL in seconds (6 hours)
DELISTED_SYMBOL_TTL_SECONDS: int = 6 * 3600

#: Chat session TTL in seconds (2 hours)
CHAT_SESSION_TTL_SECONDS: int = 2 * 3600

#: Max chat sessions in LRU store
CHAT_SESSION_MAX_SIZE: int = 50

# ── Broker OAuth Redirect URIs & SEBI Network Binding ─────────────────────────

#: Static IPv4 whitelisted with SEBI brokers (configurable via SEBI_WHITELISTED_IP)
DEFAULT_SEBI_WHITELISTED_IP: str = os.environ.get("SEBI_WHITELISTED_IP", "127.0.0.1")

#: Default FastAPI sidecar port
DEFAULT_SIDECAR_PORT: int = 8765

DEFAULT_BROKER_CALLBACK_URLS: dict[str, str] = {
    "fyers": f"http://127.0.0.1:{DEFAULT_SIDECAR_PORT}/fyers/callback",
    "groww": f"http://127.0.0.1:{DEFAULT_SIDECAR_PORT}/groww/callback",
    "upstox": f"http://127.0.0.1:{DEFAULT_SIDECAR_PORT}/upstox/callback",
    "mstock": f"http://{DEFAULT_SEBI_WHITELISTED_IP}:{DEFAULT_SIDECAR_PORT}/mstock/callback",
    "zerodha": f"http://127.0.0.1:{DEFAULT_SIDECAR_PORT}/zerodha/callback",
}


def validate_callback_url(url: str) -> str:
    """
    Validates that OAuth callback redirect URIs are safe:
    - Loopback hosts (127.0.0.1, localhost, ::1, testserver, testclient) may use HTTP.
    - All non-loopback addresses MUST use HTTPS.
    """
    from urllib.parse import urlparse

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    scheme = (parsed.scheme or "").lower()

    is_loopback = host in ("localhost", "127.0.0.1", "::1", "testserver", "testclient")
    if not is_loopback and host:
        try:
            import ipaddress

            is_loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            is_loopback = False

    if not is_loopback and scheme == "http":
        raise ValueError(
            f"Insecure OAuth callback: Non-loopback redirect URI '{url}' must use HTTPS."
        )
    return url


def get_broker_callback_url(broker_key: str) -> str:
    """
    Returns the authoritative OAuth callback redirect URI for the given broker.
    Resolves environment variable override (e.g. MSTOCK_REDIRECT_URL, OAUTH_CALLBACK_BASE_URL) first,
    falling back to canonical default.
    Enforces HTTPS on non-loopback endpoints.
    """
    k = broker_key.lower().strip()
    env_var = f"{k.upper()}_REDIRECT_URL"
    val = os.environ.get(env_var, "").strip()
    if not val:
        base_url = os.environ.get("OAUTH_CALLBACK_BASE_URL", "").strip().rstrip("/")
        if base_url:
            val = f"{base_url}/{k}/callback"
    if not val:
        val = DEFAULT_BROKER_CALLBACK_URLS.get(
            k, f"http://127.0.0.1:{DEFAULT_SIDECAR_PORT}/{k}/callback"
        )
    return validate_callback_url(val)


# ── Microstructure Risk & Volatility Floors ─────────────────────────────────

#: Minimum option premium stop loss points (tick noise buffer)
MIN_OPTION_PREMIUM_SL_PTS: float = 3.0

#: Minimum option premium stop loss percentage (10% floor)
MIN_OPTION_PREMIUM_SL_PCT: float = 0.10

#: Maximum adverse excursion drawdown percentage for statistical arbitrage / pair trading
DEFAULT_PAIR_MAX_ADVERSE_PCT: float = 5.0

#: Minimum relative volume for thematic sympathy follower qualification (institutional participation floor)
MIN_SYMPATHY_FOLLOWER_RVOL: float = 1.80


# ── Canonical Domain Enums & Shared Sets (SSOT) ──────────────────────────────


class TradeDirection(StrEnum):
    """Canonical directional labels across detectors, scrutiny, and OMS."""

    BULLISH = "BULLISH"
    BEARISH = "BEARISH"
    NEUTRAL = "NEUTRAL"
    LONG = "LONG"
    SHORT = "SHORT"
    BUY = "BUY"
    SELL = "SELL"


class OptionSide(StrEnum):
    """Canonical exchange option contract types."""

    CE = "CE"
    PE = "PE"


class DataAvailabilityStatus(StrEnum):
    """Canonical provenance / calibration availability states (null-honest contracts)."""

    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"
    DEGRADED = "DEGRADED"
    CALIBRATED = "CALIBRATED"
    UNCALIBRATED = "UNCALIBRATED"


class AblationStage(StrEnum):
    """Cumulative stages evaluated in causal staged detector ablation."""

    PRICE_BASELINE = "STAGE_0_PRICE_BASELINE"
    PARTICIPATION = "STAGE_1_PARTICIPATION"
    MICROSTRUCTURE = "STAGE_2_MICROSTRUCTURE"
    REGIME_AND_CONTEXT = "STAGE_3_REGIME_AND_CONTEXT"


class AblationVerdict(StrEnum):
    """Quantitative filter governance recommendation from staged ablation."""

    KEEP = "KEEP"
    NEUTRAL = "NEUTRAL"
    PRUNE = "PRUNE"
    INSUFFICIENT_SAMPLE = "INSUFFICIENT_SAMPLE"
    UNKNOWN_FAMILY = "UNKNOWN_FAMILY"


#: Canonical NSE + BSE F&O option index roots (single source across pipeline & detectors)
NSE_INDEX_OPTION_ROOTS: frozenset[str] = frozenset({"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"})
BSE_INDEX_OPTION_ROOTS: frozenset[str] = frozenset({"SENSEX", "BANKEX"})
FNO_INDEX_ROOTS: frozenset[str] = NSE_INDEX_OPTION_ROOTS | BSE_INDEX_OPTION_ROOTS

#: Extended index keywords without company fundamentals (DCF / Screener.in exclusion guard)
FUNDAMENTAL_INDEX_ALIASES: frozenset[str] = FNO_INDEX_ROOTS | frozenset(
    {"VIX", "MIDCAP", "NIFTY BANK", "NIFTY 50", "INDIA VIX"}
)

#: Direction token sets & normalized predicates
BULLISH_DIRECTIONS: frozenset[str] = frozenset(
    {TradeDirection.BULLISH, TradeDirection.LONG, TradeDirection.BUY}
)
BEARISH_DIRECTIONS: frozenset[str] = frozenset(
    {TradeDirection.BEARISH, TradeDirection.SHORT, TradeDirection.SELL}
)

#: Multi-leg defined-risk neutral / credit spread alert types
DEFINED_RISK_SPREAD_ALERT_TYPES: frozenset[str] = frozenset(
    {"DEFINED_RISK_NEUTRAL", "IRON_CONDOR", "CREDIT_SPREAD"}
)

#: Positional / multi-session time horizons & alert families
SWING_HORIZONS: frozenset[str] = frozenset({"POSITIONAL", "MULTIBAGGER", "LONG_TERM"})
MULTI_SESSION_HORIZONS: frozenset[str] = SWING_HORIZONS | frozenset(
    {"SWING", "SWING_SHORT", "SWING_MID"}
)
SWING_ALERT_TYPES: frozenset[str] = frozenset(
    {"STAGE_1_TO_2_EXPANSION", "MULTIBAGGER", "RRG_SECTOR_ROTATION"}
)


def is_bullish_direction(direction: Any, option_type: Any = None) -> bool:
    """Return True if normalized trade direction or option side represents bullish exposure."""
    if str(option_type or "").upper().strip() == OptionSide.CE:
        return True
    return str(direction or "").upper().strip() in BULLISH_DIRECTIONS


def is_bearish_direction(direction: Any, option_type: Any = None) -> bool:
    """Return True if normalized trade direction or option side represents bearish exposure."""
    if str(option_type or "").upper().strip() == OptionSide.PE:
        return True
    return str(direction or "").upper().strip() in BEARISH_DIRECTIONS


# ── Manual-Alert Reference Capital, Tariff & RR SSOT (Dec 2026 Audit) ────────

#: Default reference capital for manual-alert sizing across Zerodha/Fyers/etc. (ignores live broker balance).
DEFAULT_ALERT_REFERENCE_CAPITAL_INR: float = 200_000.0

#: Conservative flat-fee tariff so alert economics remain valid on Zerodha (INR 20) as well as Fyers Prime (INR 10 API eff. 2026-12-24 / INR 15 web).
DEFAULT_ALERT_BROKER_TARIFF: str = "STANDARD"

#: Maximum roundtrip friction (statutory + brokerage + est. slippage) as fraction of 1R stop risk for naked intraday options.
MAX_FRICTION_TO_STOP_RATIO: float = 0.12

#: Maximum option-premium stop-loss fraction for intraday entries (empirical Dec 2026: SL >= 18% loses across naked, debit, credit & ratio -> STALK_PULLBACK).
MAX_NAKED_OPTION_SL_PCT: float = 0.18

#: Canonical minimum reward:risk thresholds by trade horizon & vehicle (single SSOT).
MIN_RR_BY_HORIZON: dict[str, float] = {
    "INTRADAY_MIN": 1.5,
    "INTRADAY_NAKED": 2.0,
    "INTRADAY_SPREAD": 1.25,
    "SWING_SPREAD": 1.5,
    "POSITIONAL_SPREAD": 1.5,
    "CREDIT_SPREAD": 0.25,
}

#: Core active brokers enabled by default; remaining 9 legacy adapters stay gated behind env flag.
ACTIVE_CORE_BROKERS: frozenset[str] = frozenset({"fyers", "flattrade", "mock"})


def get_alert_reference_capital_inr() -> float:
    """Return validated reference capital (INR) for alert sizing (ignores empty/unfunded broker accounts)."""
    raw = os.environ.get("ALERT_REFERENCE_CAPITAL_INR", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_ALERT_REFERENCE_CAPITAL_INR


def get_alert_broker_tariff() -> str:
    """Return configured alert cost-basis tariff ('STANDARD' | 'PRIME' | 'FLATTRADE')."""
    raw = os.environ.get("ALERT_BROKER_TARIFF", DEFAULT_ALERT_BROKER_TARIFF).strip().upper()
    if raw in ("STANDARD", "PRIME", "FLATTRADE"):
        return raw
    return DEFAULT_ALERT_BROKER_TARIFF


def is_legacy_brokers_enabled() -> bool:
    """Return True only when owner explicitly opts into non-core legacy broker adapters."""
    return os.environ.get("CHANAKYA_ENABLE_LEGACY_BROKERS", "0").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


class BarInterval(StrEnum):
    """Canonical OHLCV bar interval keys used across warehouses, replay, and history."""

    S5 = "5s"
    S10 = "10s"
    S15 = "15s"
    S30 = "30s"
    S45 = "45s"
    M1 = "1m"
    M2 = "2m"
    M3 = "3m"
    M5 = "5m"
    M10 = "10m"
    M15 = "15m"
    M20 = "20m"
    M30 = "30m"
    M60 = "60m"
    DAY = "day"
    WEEK = "week"


EXCHANGE_TOKENS: frozenset[str] = frozenset(
    {"nse", "bse", "nfo", "bfo", "mcx", "cds", "nse_cm", "nse_fo", "bse_fo"}
)

_BAR_INTERVAL_ALIASES: dict[str, str] = {
    "minute": BarInterval.M1.value,
    "1minute": BarInterval.M1.value,
    "1m": BarInterval.M1.value,
    "m": BarInterval.M1.value,
    "2minute": BarInterval.M2.value,
    "2m": BarInterval.M2.value,
    "3minute": BarInterval.M3.value,
    "3m": BarInterval.M3.value,
    "5minute": BarInterval.M5.value,
    "5m": BarInterval.M5.value,
    "5": BarInterval.M5.value,
    "10minute": BarInterval.M10.value,
    "10m": BarInterval.M10.value,
    "15minute": BarInterval.M15.value,
    "15m": BarInterval.M15.value,
    "20minute": BarInterval.M20.value,
    "20m": BarInterval.M20.value,
    "30minute": BarInterval.M30.value,
    "30m": BarInterval.M30.value,
    "60minute": BarInterval.M60.value,
    "60m": BarInterval.M60.value,
    "1h": BarInterval.M60.value,
    "day": BarInterval.DAY.value,
    "1d": BarInterval.DAY.value,
    "d": BarInterval.DAY.value,
    "week": BarInterval.WEEK.value,
    "1w": BarInterval.WEEK.value,
    "w": BarInterval.WEEK.value,
    "5s": BarInterval.S5.value,
    "5second": BarInterval.S5.value,
    "5seconds": BarInterval.S5.value,
    "10s": BarInterval.S10.value,
    "10second": BarInterval.S10.value,
    "10seconds": BarInterval.S10.value,
    "15s": BarInterval.S15.value,
    "15second": BarInterval.S15.value,
    "15seconds": BarInterval.S15.value,
    "30s": BarInterval.S30.value,
    "30second": BarInterval.S30.value,
    "30seconds": BarInterval.S30.value,
    "45s": BarInterval.S45.value,
    "45second": BarInterval.S45.value,
    "45seconds": BarInterval.S45.value,
}


def normalize_bar_interval(interval: str) -> str:
    """Normalize bar interval aliases to canonical BarInterval keys; reject exchange tokens."""
    raw = str(interval or "").strip().lower()
    if not raw or raw in EXCHANGE_TOKENS:
        raise ValueError(
            f"Invalid bar interval '{interval}' (exchange name or empty value rejected)"
        )
    if raw in _BAR_INTERVAL_ALIASES:
        return _BAR_INTERVAL_ALIASES[raw]
    return raw.replace("minute", "m")
