"""
config/taxonomy.py — Single Source of Truth for Asset-Class, Segment & Execution-Vehicle Taxonomy.

Centralizes:
  1. Canonical asset/market segments (`FNO_INDEX`, `FNO_STOCK`, `EQUITY`, `COMMODITY`, `CURRENCY`, `CRYPTO`)
  2. Canonical execution vehicles (`NAKED_CALL`, `NAKED_PUT`, `HEDGED_SPREAD`, `RATIO_SPREAD`, `FUTURES`, `SPOT_CASH`, `CRYPTO_SPOT`)
  3. Canonical instrument symbol sets (Indices, MCX Commodities, CDS Currencies, Crypto)
  4. Default Telegram destination registry (`DEFAULT_TELEGRAM_CHAT_IDS`, `TELEGRAM_CHANNEL_CATALOG`)
  5. Unified classifiers (`is_crypto_alert`, `classify_alert_segment`, `classify_execution_vehicle`, `classify_instrument_profile`)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from config.constants import DEFINED_RISK_SPREAD_ALERT_TYPES, FNO_INDEX_ROOTS
from config.market_universes import (
    CDS_CURRENCY_SYMBOLS as _BASE_CDS_SYMBOLS,
    CRYPTO_SYMBOLS as _BASE_CRYPTO_SYMBOLS,
    INDEX_BENCHMARKS as _BASE_INDEX_BENCHMARKS,
    MCX_COMMODITY_SYMBOLS as _BASE_MCX_SYMBOLS,
)

# ── Canonical Segments & Vehicles ─────────────────────────────────────────────

CANONICAL_SEGMENTS: tuple[str, ...] = (
    "FNO_INDEX",
    "FNO_STOCK",
    "EQUITY",
    "COMMODITY",
    "CURRENCY",
    "CRYPTO",
)

CANONICAL_VEHICLES: tuple[str, ...] = (
    "NAKED_CALL",
    "NAKED_PUT",
    "HEDGED_SPREAD",
    "RATIO_SPREAD",
    "FUTURES",
    "SPOT_CASH",
    "CRYPTO_SPOT",
)

SEGMENT_ALIASES: dict[str, list[str]] = {
    "FNO": ["FNO_INDEX", "FNO_STOCK"],
    "F&O": ["FNO_INDEX", "FNO_STOCK"],
    "DERIVATIVES": ["FNO_INDEX", "FNO_STOCK"],
    "FNO_INDICES": ["FNO_INDEX"],
    "FNO_INDEXES": ["FNO_INDEX"],
    "INDEX_FNO": ["FNO_INDEX"],
    "FNO_STOCKS": ["FNO_STOCK"],
    "STOCK_FNO": ["FNO_STOCK"],
    "MCX": ["COMMODITY"],
    "COMMODITIES": ["COMMODITY"],
    "COMMODITY": ["COMMODITY"],
    "CDS": ["CURRENCY"],
    "CURRENCIES": ["CURRENCY"],
    "CURRENCY": ["CURRENCY"],
    "EQUITIES": ["EQUITY"],
    "STOCKS": ["EQUITY"],
    "CASH": ["EQUITY"],
    "EQUITY": ["EQUITY"],
    "CRYPTO": ["CRYPTO"],
    "CRYPTO_MAJORS": ["CRYPTO"],
    "BITCOIN": ["CRYPTO"],
}

VEHICLE_ALIASES: dict[str, list[str]] = {
    "OPTIONS": ["NAKED_CALL", "NAKED_PUT", "HEDGED_SPREAD", "RATIO_SPREAD"],
    "OPTION": ["NAKED_CALL", "NAKED_PUT"],
    "NAKED": ["NAKED_CALL", "NAKED_PUT"],
    "NAKED_OPTION": ["NAKED_CALL", "NAKED_PUT"],
    "CALL": ["NAKED_CALL"],
    "CE": ["NAKED_CALL"],
    "PUT": ["NAKED_PUT"],
    "PE": ["NAKED_PUT"],
    "HEDGE": ["HEDGED_SPREAD", "RATIO_SPREAD"],
    "HEDGED": ["HEDGED_SPREAD", "RATIO_SPREAD"],
    "SPREAD": ["HEDGED_SPREAD", "RATIO_SPREAD"],
    "SPREADS": ["HEDGED_SPREAD", "RATIO_SPREAD"],
    "SPREAD_ONLY": ["HEDGED_SPREAD"],
    "CREDIT_SPREAD": ["HEDGED_SPREAD"],
    "RATIO": ["RATIO_SPREAD"],
    "RATIO_SPREAD_1X2": ["RATIO_SPREAD"],
    "FUT": ["FUTURES"],
    "FUTURE": ["FUTURES"],
    "FUTURES": ["FUTURES"],
    "EQUITY": ["SPOT_CASH"],
    "CASH": ["SPOT_CASH"],
    "SPOT": ["SPOT_CASH"],
    "CRYPTO": ["CRYPTO_SPOT"],
}

# ── Canonical Instrument Symbol Sets (SSOT) ───────────────────────────────────

MCX_COMMODITY_SYMBOLS: set[str] = set(_BASE_MCX_SYMBOLS) | {
    "MCXBULLDEX",
    "MENTHAOIL",
    "NICKEL",
    "SILMIC",
}

CDS_CURRENCY_SYMBOLS: set[str] = {s for s in _BASE_CDS_SYMBOLS if "/" not in s} | {
    "EURUSD",
    "GBPUSD",
}

INDEX_SYMBOLS: set[str] = (
    set(FNO_INDEX_ROOTS)
    | {
        "CNXAUTO",
        "CNXIT",
        "NIFTYAUTO",
        "NIFTYENERGY",
        "NIFTYIT",
        "NIFTYMETAL",
        "NIFTYNXT50",
        "NIFTYPHARMA",
        "NSEBANK",
        "NSEI",
    }
    | {s for s in _BASE_INDEX_BENCHMARKS if " " not in s}
)

CRYPTO_SYMBOLS: frozenset[str] = _BASE_CRYPTO_SYMBOLS | frozenset(
    {
        "BTC-PERP",
        "ETH-PERP",
        "SOL-PERP",
        "XRP-PERP",
        "DOGE-PERP",
    }
)

CRYPTO_EXCHANGES: frozenset[str] = frozenset({"CRYPTO", "BINANCE", "DERIBIT", "COINBASE"})

ALLOWED_FNO_INDEX_TELEGRAM_SYMBOLS: frozenset[str] = frozenset(
    {"NIFTY", "BANKNIFTY", "MIDCPNIFTY", "SENSEX"}
)

# ── Canonical Default Telegram Routing Registry ───────────────────────────────

DEFAULT_TELEGRAM_CHAT_IDS: dict[str, str] = {
    "FNO_INDEX": "-1004380788314",
    "FREE_INDEX": "-1004298387260",
    "FNO_STOCK": "-1004393392375",
    "COMMODITY": "-1004320002599",
    "CURRENCY": "-1004320002599",
    "EQUITY": "-1003524867091",
    "CRYPTO": "-1004323607372",
}

TELEGRAM_CHANNEL_CATALOG: tuple[dict[str, str], ...] = (
    {
        "segment": "EQUITY",
        "name": "Equity_Premium_Alpha_Vortex",
        "desc": "Cash Equities & High-Momentum SEPA Breakouts",
        "icon": "🏢",
    },
    {
        "segment": "FNO_STOCK",
        "name": "FnO_Stocks_Premium_Alpha_Vortex",
        "desc": "Single-Stock Options (CE/PE) & Hedged Spreads",
        "icon": "🎯",
    },
    {
        "segment": "FNO_INDEX",
        "name": "FnO_Index_Premium_Alpha_Vortex",
        "desc": "Index Options (NIFTY, BANKNIFTY, MIDCP, SENSEX)",
        "icon": "⚡",
    },
    {
        "segment": "FREE_INDEX",
        "name": "Nifty BankNifty Free Signals",
        "desc": "Public Broadcast Index Signals",
        "icon": "📢",
    },
    {
        "segment": "COMMODITY",
        "name": "MCX_Premium_Alpha_Vortex",
        "desc": "Crude Oil, Natural Gas, Gold, Silver & CDS",
        "icon": "🌙",
    },
    {
        "segment": "CRYPTO",
        "name": "Crypto_Premium_Alpha_Vortex",
        "desc": "24x7 Crypto Majors (BTC, ETH, SOL, BNB)",
        "icon": "💎",
    },
)

ASSET_BADGES: dict[str, str] = {
    "FNO_INDEX": "INDEX",
    "FNO_STOCK": "STOCK F&O",
    "EQUITY": "EQUITY",
    "COMMODITY": "MCX",
    "CURRENCY": "CDS",
    "CRYPTO": "CRYPTO",
}

VEHICLE_BADGES: dict[str, str] = {
    "NAKED_CALL": "CALL OPT",
    "NAKED_PUT": "PUT OPT",
    "HEDGED_SPREAD": "HEDGED SPREAD",
    "RATIO_SPREAD": "1x2 RATIO SPREAD",
    "FUTURES": "FUTURES",
    "SPOT_CASH": "SPOT",
    "CRYPTO_SPOT": "24x7 SPOT",
}


@dataclass(frozen=True)
class InstrumentProfile:
    """Canonical asset-class + execution-vehicle profile for an alert or payload."""

    segment: str
    vehicle: str
    asset_badge: str
    vehicle_badge: str
    is_crypto: bool
    is_option: bool
    is_spread: bool
    is_futures: bool
    currency_symbol: str


# ── Normalizers ───────────────────────────────────────────────────────────────


def normalize_segment_list(raw_segments: Any) -> list[str]:
    """Expand aliases (e.g. FNO -> FNO_INDEX + FNO_STOCK) and normalize to canonical segment IDs."""
    if isinstance(raw_segments, str):
        if raw_segments.strip().upper() == "ALL":
            return list(CANONICAL_SEGMENTS)
        tokens = [s.strip().upper() for s in raw_segments.split(",") if s.strip()]
    elif isinstance(raw_segments, (list, set, tuple)):
        tokens = [str(s).strip().upper() for s in raw_segments if str(s).strip()]
    else:
        return list(CANONICAL_SEGMENTS)

    if "ALL" in tokens:
        return list(CANONICAL_SEGMENTS)

    result: list[str] = []
    for t in tokens:
        if t in SEGMENT_ALIASES:
            for exp in SEGMENT_ALIASES[t]:
                if exp not in result:
                    result.append(exp)
        elif t in CANONICAL_SEGMENTS and t not in result:
            result.append(t)
    return result or list(CANONICAL_SEGMENTS)


def normalize_vehicle_list(raw_vehicles: Any) -> list[str]:
    """Expand aliases (e.g. SPREAD -> HEDGED_SPREAD + RATIO_SPREAD) to canonical vehicles."""
    if isinstance(raw_vehicles, str):
        if raw_vehicles.strip().upper() == "ALL":
            return list(CANONICAL_VEHICLES)
        tokens = [s.strip().upper() for s in raw_vehicles.split(",") if s.strip()]
    elif isinstance(raw_vehicles, (list, set, tuple)):
        tokens = [str(s).strip().upper() for s in raw_vehicles if str(s).strip()]
    else:
        return list(CANONICAL_VEHICLES)

    if "ALL" in tokens:
        return list(CANONICAL_VEHICLES)

    result: list[str] = []
    for t in tokens:
        if t in VEHICLE_ALIASES:
            for exp in VEHICLE_ALIASES[t]:
                if exp not in result:
                    result.append(exp)
        elif t in CANONICAL_VEHICLES and t not in result:
            result.append(t)
    return result or list(CANONICAL_VEHICLES)


# ── Field Extraction Helpers ──────────────────────────────────────────────────


def _fget(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _strip_exchange_prefix(sym: str) -> str:
    s = str(sym or "").strip().upper()
    for pfx in ("NSE:", "BSE:", "MCX:", "NFO:", "BFO:", "CDS:", "CRYPTO:", "BINANCE:", "DERIBIT:"):
        if s.startswith(pfx):
            s = s[len(pfx) :]
            break
    if s.endswith(".NS") or s.endswith(".BO"):
        s = s[:-3]
    if s.startswith("^"):
        s = s[1:]
    return s.strip()


def is_fno_index_channel_allowed(symbol: str) -> bool:
    """Return True only for the 4 permitted F&O Index Telegram symbols (NIFTY, BANKNIFTY, MIDCPNIFTY, SENSEX)."""
    if not symbol:
        return False
    clean = re.sub(r"[^A-Za-z0-9]", "", str(symbol)).upper()
    if clean in ("NIFTY", "NIFTY50", "NSEI"):
        return True
    if clean in ("BANKNIFTY", "NIFTYBANK", "NSEBANK"):
        return True
    if clean in ("MIDCPNIFTY", "MIDCP", "MIDCAPNIFTY", "NIFTYMIDSELECT", "MIDCAP"):
        return True
    if clean in ("SENSEX", "BSESENSEX"):
        return True
    if clean.startswith(("MIDCPNIFTY", "MIDCAPNIFTY", "MIDCP", "BANKNIFTY", "NIFTYBANK", "SENSEX")):
        return True
    if clean.startswith("NIFTY") and not clean.startswith(
        ("NIFTYNXT50", "NIFTYIT", "NIFTYAUTO", "NIFTYPHARMA", "NIFTYMETAL", "NIFTYENERGY")
    ):
        return True
    return False


# ── Unified Crypto & Segment Classifiers ──────────────────────────────────────


def is_crypto_alert(alert: Any) -> bool:
    """Single canonical predicate for 24x7 crypto assets across engine, API, and Telegram/milestone cards."""
    if alert is None:
        return False
    sym = str(_fget(alert, "symbol", "") or "").upper()
    exch = str(_fget(alert, "exchange", "") or "").upper()
    metrics = _fget(alert, "metrics", None)
    plan = _fget(alert, "actionable_plan", None)
    seg = str(
        _fget(alert, "segment", None)
        or (metrics.get("segment") if isinstance(metrics, dict) else None)
        or (plan.get("segment") if isinstance(plan, dict) else None)
        or ""
    ).upper()
    contract = str(
        _fget(alert, "contract_symbol", "") or _fget(alert, "contract", "") or ""
    ).upper()
    alt_type = str(_fget(alert, "alert_type", "") or "").upper()
    clean_sym = _strip_exchange_prefix(sym)

    return bool(
        exch in CRYPTO_EXCHANGES
        or seg in ("CRYPTO", "CRYPTO_MAJORS")
        or sym.startswith(("CRYPTO:", "BINANCE:", "DERIBIT:"))
        or contract.startswith(("CRYPTO:", "BINANCE:", "DERIBIT:"))
        or "CRYPTO" in alt_type
        or clean_sym in CRYPTO_SYMBOLS
        or clean_sym.endswith(("USDT", "USDC", "-PERP"))
        or (len(clean_sym) > 3 and clean_sym.endswith("BTC") and clean_sym not in INDEX_SYMBOLS)
    )


def classify_alert_segment(alert: Any) -> str:
    """
    Canonical single-pass segment classifier for an alert or candidate dict.
    Returns one of: 'FNO_INDEX' | 'FNO_STOCK' | 'EQUITY' | 'COMMODITY' | 'CURRENCY' | 'CRYPTO'.
    """
    if alert is None:
        return "EQUITY"

    sym = str(_fget(alert, "symbol", "") or "")
    exch = str(_fget(alert, "exchange", "") or "").upper()
    metrics = _fget(alert, "metrics", None)
    plan = _fget(alert, "actionable_plan", None) or {}
    seg = str(
        _fget(alert, "segment", None)
        or (metrics.get("segment") if isinstance(metrics, dict) else None)
        or (plan.get("segment") if isinstance(plan, dict) else None)
        or ""
    ).upper()
    contract = str(
        _fget(alert, "contract_symbol", "") or _fget(alert, "contract", "") or ""
    ).upper()
    op_type = str(_fget(alert, "option_type", "") or "").upper()
    strike = _fget(alert, "strike", None)
    expiry = _fget(alert, "expiry_date", None) or _fget(alert, "expiry", None)
    alt_type = str(_fget(alert, "alert_type", "") or "").upper()
    deriv_type = str(_fget(alert, "derivative_type", "") or "").upper()

    clean_sym = _strip_exchange_prefix(sym)

    plan_action = ""
    plan_inst = ""
    if isinstance(plan, dict):
        plan_opt = plan.get("option_plan") if isinstance(plan.get("option_plan"), dict) else {}
        if not contract:
            contract = str(
                plan.get("contract")
                or plan.get("contract_symbol")
                or plan.get("instrument")
                or plan_opt.get("contract_symbol")
                or plan_opt.get("contract")
                or ""
            ).upper()
        if not op_type:
            op_type = str(plan.get("option_type") or plan_opt.get("option_type") or "").upper()
        if strike is None:
            strike = (
                plan.get("strike") if plan.get("strike") is not None else plan_opt.get("strike")
            )
        if not expiry:
            expiry = (
                plan.get("expiry_date")
                or plan.get("expiry")
                or plan_opt.get("expiry_date")
                or plan_opt.get("expiry")
            )
        plan_action = str(plan.get("action") or "").upper()
        plan_inst = str(
            plan.get("instrument_type") or plan_opt.get("instrument_type") or ""
        ).upper()

    # 1. Crypto (24x7)
    if is_crypto_alert(alert):
        return "CRYPTO"

    # 2. Commodity (MCX)
    if (
        exch == "MCX"
        or seg in ("MCX", "COMMODITY")
        or alt_type == "COMMODITY_MOMENTUM"
        or sym.upper().startswith("MCX:")
        or clean_sym in MCX_COMMODITY_SYMBOLS
    ):
        return "COMMODITY"

    # 3. Currency (CDS)
    if (
        exch == "CDS"
        or seg in ("CDS", "CURRENCY")
        or alt_type in ("CURRENCY_BREAKOUT", "CURRENCY_BREAKDOWN")
        or sym.upper().startswith("CDS:")
        or clean_sym in CDS_CURRENCY_SYMBOLS
    ):
        return "CURRENCY"

    # 4. Index F&O
    is_index = (
        clean_sym in INDEX_SYMBOLS
        or seg in ("INDEX", "FNO_INDEX", "INDICES")
        or clean_sym.endswith("INDEX")
        or clean_sym.startswith("NIFTY")
    )
    if is_index:
        return "FNO_INDEX"

    # 5. Stock Derivatives (Futures / Options)
    is_fut = bool(
        "FUT" in contract
        or "FUT" in sym.upper()
        or deriv_type == "FUT"
        or alt_type in ("FUTURES", "STOCK_FUTURES")
        or plan_inst in ("FUT", "FUTURE", "FUTURES")
    )
    is_option = bool(
        op_type in ("CE", "PE")
        or (strike is not None and float(strike or 0) > 0)
        or (expiry and contract and contract != clean_sym)
        or any(contract.endswith(sfx) for sfx in ("CE", "PE"))
        or plan_action in ("BUY_CALL", "BUY_PUT", "SELL_CALL", "SELL_PUT")
        or plan_inst in ("OPTION", "OPTIONS", "OPTION_SPREAD", "SPREAD")
    )
    is_deriv_alt = alt_type in ("GAMMA_BLAST", "OPTIONS_MOMENTUM", "OPTION_WRITE")
    has_deriv_contract = bool(
        contract and contract != clean_sym and any(x in contract for x in ("CE", "PE", "FUT"))
    )
    if (
        is_fut
        or is_option
        or is_deriv_alt
        or has_deriv_contract
        or (exch == "NFO" and (has_deriv_contract or is_fut or is_option))
        or seg in ("FNO_STOCK", "STOCK_FNO", "FNO_STOCKS")
    ):
        return "FNO_STOCK"

    # 6. Cash Equity default
    return "EQUITY"


def classify_execution_vehicle(alert: Any) -> str:
    """
    Canonical orthogonal execution-vehicle classifier.
    Returns one of:
      'NAKED_CALL' | 'NAKED_PUT' | 'HEDGED_SPREAD' | 'RATIO_SPREAD' | 'FUTURES' | 'SPOT_CASH' | 'CRYPTO_SPOT'
    """
    if alert is None:
        return "SPOT_CASH"

    plan = _fget(alert, "actionable_plan", None) or {}
    if not isinstance(plan, dict):
        plan = {}
    metrics = _fget(alert, "metrics", None)
    if not isinstance(metrics, dict):
        metrics = {}

    pref_veh = str(
        plan.get("preferred_vehicle") or _fget(alert, "preferred_vehicle", "") or ""
    ).upper()
    mandate = str(
        plan.get("execution_style_mandate")
        or _fget(alert, "execution_style_mandate", "")
        or metrics.get("execution_style_mandate")
        or ""
    ).upper()
    inst_type = str(
        plan.get("instrument_type") or _fget(alert, "instrument_type", "") or ""
    ).upper()
    action = str(plan.get("action") or _fget(alert, "action", "") or "").upper()
    contract = str(
        _fget(alert, "contract_symbol", "")
        or _fget(alert, "contract", "")
        or plan.get("contract")
        or ""
    ).upper()
    sym_u = str(_fget(alert, "symbol", "") or "").upper()
    alt_type = str(_fget(alert, "alert_type", "") or "").upper()
    deriv_type = str(_fget(alert, "derivative_type", "") or "").upper()
    op_type = str(_fget(alert, "option_type", "") or plan.get("option_type") or "").upper()
    direction = str(_fget(alert, "direction", "") or "").upper()

    hp = (
        plan.get("hedge_plan")
        or plan.get("hedged_spread")
        or _fget(alert, "hedge_plan", None)
        or metrics.get("hedge_plan")
    )
    hp_strat = str(hp.get("strategy", "") or "").upper() if isinstance(hp, dict) else ""
    hp_pref = str(hp.get("preferred_vehicle", "") or "").upper() if isinstance(hp, dict) else ""

    # 1. Ratio spread
    if pref_veh == "RATIO_SPREAD_1X2" or hp_pref == "RATIO_SPREAD_1X2" or "RATIO" in hp_strat:
        return "RATIO_SPREAD"

    # 2. Hedged / Defined-Risk / Neutral Spread
    hp_poor_rr = bool(isinstance(hp, dict) and hp.get("is_poor_rr"))
    is_primary_spread = bool(
        (
            not hp_poor_rr
            and (
                pref_veh in ("SPREAD_ONLY", "HEDGED_SPREAD", "CREDIT_SPREAD")
                or hp_pref == "SPREAD_ONLY"
                or mandate == "HEDGED_SPREAD_MANDATORY"
            )
        )
        or inst_type in ("OPTION_SPREAD", "SPREAD")
        or alt_type in DEFINED_RISK_SPREAD_ALERT_TYPES
        or "SPREAD" in action
        or "SPREAD" in contract
        or "/" in contract
    )
    if is_primary_spread:
        return "HEDGED_SPREAD"

    # 3. Direct Futures contracts (MCX / CDS / explicit FUT)
    is_fut = bool(
        "FUT" in contract
        or "FUT" in sym_u
        or deriv_type == "FUT"
        or pref_veh == "FUTURES"
        or inst_type in ("FUT", "FUTURE", "FUTURES")
        or alt_type
        in ("FUTURES", "STOCK_FUTURES", "INDEX_FUTURES", "CURRENCY_BREAKOUT", "CURRENCY_BREAKDOWN")
        or any(tok in action for tok in ("BUY_FUT", "SELL_SHORT_FUT", "BUY FUT", "SHORT FUT"))
    )
    if is_fut:
        return "FUTURES"

    # 4. Option Calls & Puts (Index, Stock, or Commodity Options)
    has_opt = bool(
        op_type in ("CE", "PE")
        or re.search(r"\b(?:CE|PE)\b|\d+(?:CE|PE)$", contract)
        or alt_type in ("GAMMA_BLAST", "OPTIONS_MOMENTUM", "INDEX_CALL_SETUP", "INDEX_PUT_SETUP")
        or pref_veh == "DEFINED_RISK_OPTION"
        or deriv_type == "OPT"
        or any(
            tok in action
            for tok in ("BUY_CALL", "BUY_PUT", "BUY CE", "BUY PE", "SELL_CALL", "SELL_PUT")
        )
    )
    if has_opt:
        if op_type == "PE" or contract.endswith("PE") or re.search(r"\bPE\b|\d+PE$", contract):
            return "NAKED_PUT"
        if op_type == "CE" or contract.endswith("CE") or re.search(r"\bCE\b|\d+CE$", contract):
            return "NAKED_CALL"
        if "PUT" in alt_type or "PUT" in action:
            return "NAKED_PUT"
        if "CALL" in alt_type or "CALL" in action:
            return "NAKED_CALL"
        return "NAKED_PUT" if direction in ("BEARISH", "SHORT", "SELL") else "NAKED_CALL"

    # 5. Segment-level fallback (Crypto vs MCX Futures vs Cash Equity)
    seg = classify_alert_segment(alert)
    if seg == "CRYPTO":
        return "CRYPTO_SPOT"
    if seg in ("COMMODITY", "CURRENCY"):
        return "FUTURES"
    return "SPOT_CASH"


def classify_instrument_profile(alert: Any) -> InstrumentProfile:
    """Resolve full orthogonal `(segment, vehicle)` taxonomy & human-readable badges."""
    seg = classify_alert_segment(alert)
    veh = classify_execution_vehicle(alert)
    is_crypto = seg == "CRYPTO" or is_crypto_alert(alert)
    return InstrumentProfile(
        segment=seg,
        vehicle=veh,
        asset_badge=ASSET_BADGES.get(seg, seg),
        vehicle_badge=VEHICLE_BADGES.get(veh, veh),
        is_crypto=is_crypto,
        is_option=veh in ("NAKED_CALL", "NAKED_PUT", "HEDGED_SPREAD", "RATIO_SPREAD"),
        is_spread=veh in ("HEDGED_SPREAD", "RATIO_SPREAD"),
        is_futures=veh == "FUTURES",
        currency_symbol="$" if is_crypto else "₹",
    )
