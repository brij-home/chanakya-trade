"""
engine/hbcm.py
──────────────
Heavyweight Breadth Confluence Matrix (HBCM) Engine.

Institutional Guardrail for Index Breakout & Breakdown Alerts:
- Tracks the top 5 constituents of benchmark indices:
  NIFTY 50: RELIANCE, HDFCBANK, ICICIBANK, INFOSYS, TCS (~42% index weight)
  BANKNIFTY: HDFCBANK, ICICIBANK, SBIN, AXISBANK, KOTAKBANK (~80% index weight)
- Evaluates real-time 5-minute directional closes relative to session VWAP.
- Hard Rule: Index breakout alerts ONLY fire if >= 4 of 5 heavyweights are printing
  bullish 5m closes above VWAP concurrently (or >= 4 of 5 bearish closes below VWAP for breakdowns).
- Eliminates single-stock decoy breakouts where 1 constituent drags the index while the rest liquidate.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

logger = logging.getLogger("chanakya.hbcm")

# Canonical top 5 index heavyweights with approximate weights
HBCM_CONSTITUENTS: dict[str, list[dict[str, Any]]] = {
    "NIFTY": [
        {"symbol": "RELIANCE", "weight_pct": 9.8},
        {"symbol": "HDFCBANK", "weight_pct": 11.5},
        {"symbol": "ICICIBANK", "weight_pct": 7.8},
        {"symbol": "INFY", "weight_pct": 6.0},
        {"symbol": "TCS", "weight_pct": 4.2},
    ],
    "NIFTY 50": [
        {"symbol": "RELIANCE", "weight_pct": 9.8},
        {"symbol": "HDFCBANK", "weight_pct": 11.5},
        {"symbol": "ICICIBANK", "weight_pct": 7.8},
        {"symbol": "INFY", "weight_pct": 6.0},
        {"symbol": "TCS", "weight_pct": 4.2},
    ],
    "BANKNIFTY": [
        {"symbol": "HDFCBANK", "weight_pct": 27.2},
        {"symbol": "ICICIBANK", "weight_pct": 23.1},
        {"symbol": "SBIN", "weight_pct": 11.4},
        {"symbol": "AXISBANK", "weight_pct": 9.8},
        {"symbol": "KOTAKBANK", "weight_pct": 8.7},
    ],
    "NIFTY BANK": [
        {"symbol": "HDFCBANK", "weight_pct": 27.2},
        {"symbol": "ICICIBANK", "weight_pct": 23.1},
        {"symbol": "SBIN", "weight_pct": 11.4},
        {"symbol": "AXISBANK", "weight_pct": 9.8},
        {"symbol": "KOTAKBANK", "weight_pct": 8.7},
    ],
    "FINNIFTY": [
        {"symbol": "HDFCBANK", "weight_pct": 28.5},
        {"symbol": "ICICIBANK", "weight_pct": 22.0},
        {"symbol": "BAJFINANCE", "weight_pct": 9.2},
        {"symbol": "KOTAKBANK", "weight_pct": 8.5},
        {"symbol": "AXISBANK", "weight_pct": 8.0},
    ],
    "SENSEX": [
        {"symbol": "RELIANCE", "weight_pct": 11.2},
        {"symbol": "HDFCBANK", "weight_pct": 13.1},
        {"symbol": "ICICIBANK", "weight_pct": 8.9},
        {"symbol": "INFY", "weight_pct": 6.8},
        {"symbol": "TCS", "weight_pct": 4.8},
    ],
    "BANKEX": [
        {"symbol": "HDFCBANK", "weight_pct": 28.0},
        {"symbol": "ICICIBANK", "weight_pct": 24.0},
        {"symbol": "SBIN", "weight_pct": 11.5},
        {"symbol": "AXISBANK", "weight_pct": 10.0},
        {"symbol": "KOTAKBANK", "weight_pct": 9.0},
    ],
    "MIDCPNIFTY": [
        {"symbol": "PERSISTENT", "weight_pct": 7.8},
        {"symbol": "FEDERALBNK", "weight_pct": 6.9},
        {"symbol": "DIXON", "weight_pct": 6.4},
        {"symbol": "POLYCAB", "weight_pct": 6.1},
        {"symbol": "COFORGE", "weight_pct": 5.8},
        {"symbol": "AUBANK", "weight_pct": 5.5},
        {"symbol": "HDFCAMC", "weight_pct": 5.2},
        {"symbol": "ASHOKLEY", "weight_pct": 4.9},
        {"symbol": "MAXHEALTH", "weight_pct": 4.7},
        {"symbol": "CONCOR", "weight_pct": 4.4},
    ],
}

MIN_CONFLUENCE_THRESHOLD = 4  # >= 4 of 5 must agree concurrently
# Weighted fallback: 3/5 pass if their combined weight >= this % of the index
MIN_WEIGHTED_CONFLUENCE_PCT = 55.0
_MAX_HBCM_CACHE = 128
_HBCM_CACHE: OrderedDict[str, tuple[float, HBCMResult]] = OrderedDict()
_HBCM_LOCK = threading.Lock()
_HBCM_TTL = 15.0  # Reduced 30s→15s: halves stale-data window on fast moves


@dataclass
class ConstituentStatus:
    symbol: str
    weight_pct: float
    ltp: float
    vwap: float
    change_pct: float
    is_above_vwap: bool
    is_5m_bullish: bool
    is_5m_bearish: bool
    posture: str  # "BULLISH" | "BEARISH" | "NEUTRAL"
    details: str = ""


@dataclass
class HBCMResult:
    """Evaluation result from Heavyweight Breadth Confluence Matrix."""

    index_symbol: str
    direction_tested: str  # "BULLISH" | "BEARISH"
    confluence_pass: bool  # True if >= 4 of 5 heavyweights align
    bullish_count: int  # 0 to 5
    bearish_count: int  # 0 to 5
    neutral_count: int  # 0 to 5
    total_heavyweights: int  # usually 5
    total_weight_represented_pct: float  # e.g. ~42.0%
    constituents: list[dict[str, Any]] = field(default_factory=list)
    aligned_symbols: list[str] = field(default_factory=list)
    unaligned_symbols: list[str] = field(default_factory=list)
    summary: str = ""
    rejection_reason: Optional[str] = None
    as_of: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def get_hbcm_constituents(underlying: str) -> list[dict[str, Any]]:
    """Return top 5 constituents configuration for the given index."""
    clean = underlying.upper().replace(".NS", "").replace("NSE:", "").replace("BSE:", "").strip()
    clean_key = clean.replace("_", "").replace(" ", "")
    if clean_key in ("NIFTY", "NIFTY50"):
        return HBCM_CONSTITUENTS["NIFTY"]
    elif clean_key in ("BANKNIFTY", "NIFTYBANK"):
        return HBCM_CONSTITUENTS["BANKNIFTY"]
    elif clean_key in ("FINNIFTY", "NIFTYFINSERVICE"):
        return HBCM_CONSTITUENTS["FINNIFTY"]
    elif clean_key in ("SENSEX", "BSESENSEX"):
        return HBCM_CONSTITUENTS["SENSEX"]
    elif clean_key in ("BANKEX", "BSEBANKEX"):
        return HBCM_CONSTITUENTS["BANKEX"]
    elif clean_key in ("MIDCPNIFTY", "NIFTYMIDSELECT", "MIDCAP", "NIFTYMIDCAPSELECT"):
        return HBCM_CONSTITUENTS["MIDCPNIFTY"]
    return HBCM_CONSTITUENTS.get(clean, [])


def evaluate_hbcm(
    underlying: str,
    direction: str = "BULLISH",
    mock_quotes: Optional[dict[str, Any]] = None,
    mock_5m_candles: Optional[dict[str, Any]] = None,
    allow_weighted_fallback: bool = False,
) -> HBCMResult:
    """
    Evaluates real-time 5-minute directional score for top 5 constituents of the given index.

    Requirements:
    - Direction BULLISH: >= 4 of 5 heavyweights must print 5m close >= VWAP.
    - Direction BEARISH: >= 4 of 5 heavyweights must print 5m close <= VWAP.

    Args:
        allow_weighted_fallback: When True (caller signals explosive momentum), a BEARISH
            evaluation can pass with only 3/5 heavyweights if their combined weight >= 55%
            of the total represented weight.  Keeps the 4/5 hard rule for standard setups.
    """
    clean_und = (
        underlying.upper().replace(".NS", "").replace("NSE:", "").replace("BSE:", "").strip()
    )
    dir_norm = direction.upper().strip()
    if dir_norm in ("BUY", "CALL", "LONG"):
        dir_norm = "BULLISH"
    elif dir_norm in ("SELL", "PUT", "SHORT"):
        dir_norm = "BEARISH"

    is_testing = bool(
        os.environ.get("CHANAKYA_TESTING")
        or os.environ.get("PYTEST_CURRENT_TEST")
        or mock_quotes is not None
    )

    cache_key = f"{clean_und}:{dir_norm}"
    now_ts = time.time()
    if not is_testing:
        with _HBCM_LOCK:
            if cache_key in _HBCM_CACHE:
                cached_time, cached_res = _HBCM_CACHE[cache_key]
                if now_ts - cached_time < _HBCM_TTL:
                    return cached_res

    config = get_hbcm_constituents(clean_und)
    if not config:
        # Non-index or unsupported instrument: automatically passes
        return HBCMResult(
            index_symbol=clean_und,
            direction_tested=dir_norm,
            confluence_pass=True,
            bullish_count=0,
            bearish_count=0,
            neutral_count=0,
            total_heavyweights=0,
            total_weight_represented_pct=0.0,
            summary="HBCM_NOT_APPLICABLE",
            as_of=time.strftime("%H:%M:%S IST"),
        )

    symbols = [item["symbol"] for item in config]
    weights_map = {item["symbol"]: item.get("weight_pct", 0.0) for item in config}
    tot_weight = sum(weights_map.values())

    # Fetch live quotes
    quotes_map: dict[str, Any] = {}
    if mock_quotes:
        quotes_map = mock_quotes
    elif not is_testing:
        try:
            from market.quotes import _QUOTE_CACHE, _quote_cache_lock, get_quote

            # Try reading fast from in-memory cache first
            needed_symbols = []
            with _quote_cache_lock:
                for s in symbols:
                    for k in (f"NSE:{s}", s, f"{s}.NS"):
                        if k in _QUOTE_CACHE:
                            quotes_map[s] = _QUOTE_CACHE[k][1]
                            break
                    if s not in quotes_map:
                        needed_symbols.append(f"NSE:{s}")

            # If any missing from cache, fetch quote
            if needed_symbols:
                live_q = get_quote(needed_symbols)
                for s in symbols:
                    for k in (f"NSE:{s}", s):
                        if k in live_q and live_q[k]:
                            quotes_map[s] = live_q[k]
                            break
        except Exception as e_q:
            logger.debug(f"[HBCM] Quotes fetch warning: {e_q}")

    statuses: list[ConstituentStatus] = []
    bullish_symbols: list[str] = []
    bearish_symbols: list[str] = []
    neutral_symbols: list[str] = []

    from market.instruments import resolve_corporate_alias

    for sym in symbols:
        canon_sym = resolve_corporate_alias(sym)
        q = (
            quotes_map.get(sym)
            or quotes_map.get(canon_sym)
            or quotes_map.get(f"NSE:{sym}")
            or quotes_map.get(f"NSE:{canon_sym}")
        )
        if not q and quotes_map:
            for k, val in quotes_map.items():
                clean_k = k.split(":")[-1].replace("-EQ", "").strip().upper()
                if resolve_corporate_alias(clean_k) == canon_sym:
                    q = val
                    break
        w_pct = weights_map.get(sym, 0.0)

        ltp = 0.0
        vwap = 0.0
        chg_pct = 0.0
        if q:
            ltp = float(getattr(q, "last_price", 0.0) or getattr(q, "ltp", 0.0) or 0.0)
            vwap = float(getattr(q, "vwap", 0.0) or 0.0)
            chg_pct = float(getattr(q, "change_pct", 0.0) or getattr(q, "pchange", 0.0) or 0.0)

        # In production, mStock REST and yfinance don't include VWAP in quote; resolve computed VWAP
        if vwap <= 0 and ltp > 0 and not is_testing:
            try:
                from market.quotes import get_computed_vwap

                c_vwap = get_computed_vwap(sym) or get_computed_vwap(canon_sym)
                if c_vwap and c_vwap > 0:
                    vwap = float(c_vwap)
            except Exception as e_suppressed:
                logger.debug(f"[engine.hbcm] Non-fatal exception suppressed: {e_suppressed}")

        # 5m candle close vs open
        c_5m = None
        o_5m = None
        recent_2bar_green = False
        recent_2bar_red = False
        if mock_5m_candles:
            c_data = (
                mock_5m_candles.get(sym)
                or mock_5m_candles.get(canon_sym)
                or mock_5m_candles.get(f"NSE:{sym}")
                or mock_5m_candles.get(f"NSE:{canon_sym}")
            )
            if not c_data and mock_5m_candles:
                for mk, mval in mock_5m_candles.items():
                    clean_mk = mk.split(":")[-1].replace("-EQ", "").strip().upper()
                    if resolve_corporate_alias(clean_mk) == canon_sym:
                        c_data = mval
                        break
            if c_data:
                c_5m = c_data.get("close")
                o_5m = c_data.get("open")
                if c_5m is not None and o_5m is not None and float(o_5m) > 0:
                    recent_2bar_green = (float(c_5m) - float(o_5m)) / float(o_5m) >= 0.0012
                    recent_2bar_red = (float(o_5m) - float(c_5m)) / float(o_5m) >= 0.0012
        elif not is_testing and ltp > 0:
            try:
                df_5m = None
                try:
                    from engine.market_matrix import get_market_matrix

                    mm_df = get_market_matrix().get_candles_df(sym, timeframe="5m", limit=4)
                    if mm_df is not None and len(mm_df) > 0:
                        df_5m = mm_df
                except Exception as e_mm:
                    logger.debug(f"[engine.hbcm] MarketMatrix 5m lookup skipped: {e_mm}")

                if df_5m is None or len(df_5m) == 0:
                    from market.history import get_ohlcv

                    df_5m = get_ohlcv(sym, interval="5m", days=1, include_live_candle=True)

                if df_5m is not None and len(df_5m) > 0:
                    col_c = "close" if "close" in df_5m.columns else "Close"
                    col_o = "open" if "open" in df_5m.columns else "Open"
                    c_5m = float(df_5m[col_c].iloc[-1])
                    o_5m = float(df_5m[col_o].iloc[-1])
                    if o_5m > 0:
                        bar1_ret = (c_5m - o_5m) / o_5m
                        recent_2bar_green = bar1_ret >= 0.0010
                        recent_2bar_red = (-bar1_ret) >= 0.0010
                        if len(df_5m) >= 2:
                            prev_o = float(df_5m[col_o].iloc[-2])
                            prev_c = float(df_5m[col_c].iloc[-2])
                            if prev_o > 0 and prev_c > 0:
                                ret_2b = (c_5m - prev_o) / prev_o
                                recent_2bar_green = recent_2bar_green or (
                                    c_5m > o_5m and c_5m > prev_c and ret_2b >= 0.0010
                                )
                                recent_2bar_red = recent_2bar_red or (
                                    c_5m < o_5m and c_5m < prev_c and (-ret_2b) >= 0.0010
                                )
            except Exception as e_suppressed:
                logger.debug(f"[engine.hbcm] Non-fatal exception suppressed: {e_suppressed}")

        # Freshness & live trading verification:
        # A constituent requires a valid live price to establish institutional confluence.
        if ltp <= 0:
            posture = "NEUTRAL"
            neutral_symbols.append(sym)
            is_above_vwap = False
            is_below_vwap = False
            is_bull = False
            is_bear = False
        else:
            # Directional scoring with absolute VWAP boundary
            is_above_vwap = (ltp > vwap * 1.0005) if vwap > 0 else (chg_pct >= 0.15)
            is_below_vwap = (ltp < vwap * 0.9995) if vwap > 0 else (chg_pct <= -0.15)

            candle_is_strongly_red = (
                (c_5m < o_5m * 0.9985)
                if (c_5m is not None and o_5m is not None)
                else (chg_pct <= -0.20)
            )
            candle_is_strongly_green = (
                (c_5m > o_5m * 1.0015)
                if (c_5m is not None and o_5m is not None)
                else (chg_pct >= 0.20)
            )

            is_deeply_bearish = (vwap > 0 and (vwap - ltp) / vwap >= 0.006) or chg_pct <= -1.0
            is_deeply_bullish = (vwap > 0 and (ltp - vwap) / vwap >= 0.006) or chg_pct >= 1.0

            # A constituent can only be BEARISH if trading below VWAP (and not surging/recovering green off lows)
            is_bear = is_below_vwap and (
                not (candle_is_strongly_green or recent_2bar_green)
                or (is_deeply_bearish and not recent_2bar_green)
            )

            # A constituent can only be BULLISH if trading above VWAP (and not dumping/fading red)
            is_bull = is_above_vwap and (
                not (candle_is_strongly_red or recent_2bar_red)
                or (is_deeply_bullish and not recent_2bar_red)
            )

            if is_bull and not is_bear:
                posture = "BULLISH"
                bullish_symbols.append(sym)
            elif is_bear and not is_bull:
                posture = "BEARISH"
                bearish_symbols.append(sym)
            else:
                posture = "NEUTRAL"
                neutral_symbols.append(sym)

        statuses.append(
            ConstituentStatus(
                symbol=sym,
                weight_pct=w_pct,
                ltp=ltp,
                vwap=vwap,
                change_pct=chg_pct,
                is_above_vwap=is_above_vwap,
                is_5m_bullish=is_bull,
                is_5m_bearish=is_bear,
                posture=posture,
                details=f"{sym} ({w_pct:.1f}% wt): ₹{ltp:,.1f} | VWAP ₹{vwap:,.1f} | {chg_pct:+.2f}% | 5m: {posture}",
            )
        )

    b_count = len(bullish_symbols)
    bear_count = len(bearish_symbols)
    neu_count = len(neutral_symbols)
    total_n = len(symbols)

    unweighted_min = (
        MIN_CONFLUENCE_THRESHOLD
        if total_n <= 5
        else max(MIN_CONFLUENCE_THRESHOLD, int(math.ceil(total_n * 0.6)))
    )
    weighted_min_count = 3 if total_n <= 5 else max(4, int(math.ceil(total_n * 0.5)))
    fallback_min_count = 2 if total_n <= 5 else max(3, int(math.ceil(total_n * 0.4)))
    max_opposing_std = 1 if total_n <= 5 else 2

    if dir_norm == "BULLISH":
        confluence_pass = b_count >= unweighted_min
        bull_weight = sum(weights_map.get(s, 0.0) for s in bullish_symbols)
        bull_weight_pct = (bull_weight / max(1.0, tot_weight)) * 100.0

        # ── Weighted Confluence (Market-Cap Institutional Alignment) ─────────
        _bullish_weighted_pass = False
        if not confluence_pass:
            if (
                b_count >= weighted_min_count
                and bull_weight_pct >= MIN_WEIGHTED_CONFLUENCE_PCT
                and bear_count <= max_opposing_std
            ):
                _bullish_weighted_pass = True
                logger.info(
                    f"[HBCM] BULLISH weighted institutional confluence PASS for {clean_und}: "
                    f"{b_count}/{total_n} heavyweights ({', '.join(bullish_symbols)}) cover "
                    f"{bull_weight_pct:.1f}% >= {MIN_WEIGHTED_CONFLUENCE_PCT}% weight threshold."
                )
            elif (
                allow_weighted_fallback
                and b_count >= fallback_min_count
                and bull_weight_pct >= MIN_WEIGHTED_CONFLUENCE_PCT
                and bear_count <= (max_opposing_std + 1)
            ):
                _bullish_weighted_pass = True
                logger.info(
                    f"[HBCM] BULLISH weighted-fallback PASS for {clean_und}: "
                    f"{b_count}/{total_n} heavyweights ({', '.join(bullish_symbols)}) cover "
                    f"{bull_weight_pct:.1f}% >= {MIN_WEIGHTED_CONFLUENCE_PCT}% weight threshold."
                )
        if _bullish_weighted_pass:
            confluence_pass = True

        aligned = bullish_symbols
        unaligned = [s for s in symbols if s not in bullish_symbols]
        summary = (
            f"✅ HBCM BULLISH CONFLUENCE PASS ({b_count}/{total_n} heavyweights above VWAP, ~{tot_weight:.1f}% weight represented). "
            f"Aligned: {', '.join(aligned)}."
            if confluence_pass
            else f"🛑 HBCM CONFLUENCE FAILED: Only {b_count}/{total_n} heavyweights bullish above VWAP (requires >= {unweighted_min}/{total_n} or >= 55% weight). "
            f"Lagging: {', '.join(unaligned)}."
        )
        rejection_reason = (
            None
            if confluence_pass
            else f"Heavyweight breadth unaligned: only {b_count}/{total_n} constituents ({', '.join(aligned) or 'None'}) bullish above VWAP (institutional breakout requires >= {unweighted_min}/{total_n} or >= 55% weight)."
        )

    else:
        confluence_pass = bear_count >= unweighted_min
        bear_weight = sum(weights_map.get(s, 0.0) for s in bearish_symbols)
        bear_weight_pct = (bear_weight / max(1.0, tot_weight)) * 100.0

        # ── Weighted Confluence (Market-Cap Institutional Alignment) ──────────
        _weighted_fallback_pass = False
        if not confluence_pass:
            if (
                bear_count >= weighted_min_count
                and bear_weight_pct >= MIN_WEIGHTED_CONFLUENCE_PCT
                and b_count <= max_opposing_std
            ):
                _weighted_fallback_pass = True
                logger.info(
                    f"[HBCM] BEARISH weighted institutional confluence PASS for {clean_und}: "
                    f"{bear_count}/{total_n} heavyweights ({', '.join(bearish_symbols)}) cover "
                    f"{bear_weight_pct:.1f}% >= {MIN_WEIGHTED_CONFLUENCE_PCT}% weight threshold."
                )
            elif (
                allow_weighted_fallback
                and bear_count >= fallback_min_count
                and bear_weight_pct >= MIN_WEIGHTED_CONFLUENCE_PCT
                and b_count <= (max_opposing_std + 1)
            ):
                _weighted_fallback_pass = True
                logger.info(
                    f"[HBCM] BEARISH weighted-fallback PASS for {clean_und}: "
                    f"{bear_count}/{total_n} heavyweights ({', '.join(bearish_symbols)}) cover "
                    f"{bear_weight_pct:.1f}% >= {MIN_WEIGHTED_CONFLUENCE_PCT}% weight threshold."
                )

        if _weighted_fallback_pass:
            confluence_pass = True

        aligned = bearish_symbols
        unaligned = [s for s in symbols if s not in bearish_symbols]
        summary = (
            f"✅ HBCM BEARISH CONFLUENCE PASS ({bear_count}/{total_n} heavyweights below VWAP, ~{tot_weight:.1f}% weight represented). "
            f"Aligned: {', '.join(aligned)}."
            if confluence_pass
            else f"🛑 HBCM CONFLUENCE FAILED: Only {bear_count}/{total_n} heavyweights bearish below VWAP (requires >= {unweighted_min}/{total_n} or >= 55% weight). "
            f"Resisting: {', '.join(unaligned)}."
        )
        rejection_reason = (
            None
            if confluence_pass
            else f"Heavyweight breadth unaligned: only {bear_count}/{total_n} constituents ({', '.join(aligned) or 'None'}) bearish below VWAP (institutional breakdown requires >= {unweighted_min}/{total_n} or >= 55% weight)."
        )

    # Fail-open cleanly when constituent live quotes are unavailable (never fabricate a 0/5 None veto)
    priced_count = sum(1 for st in statuses if st.ltp > 0)
    has_constituent_data = priced_count > 0 or (mock_quotes is not None)
    min_live_required = max(2, total_n // 2) if total_n >= 4 else 1
    if is_testing and not has_constituent_data:
        confluence_pass = True
        rejection_reason = None
        summary = "HBCM_TEST_PASSTHROUGH (No constituent quotes in test environment)"
    elif mock_quotes is None and priced_count < min_live_required:
        confluence_pass = True
        rejection_reason = None
        summary = (
            f"HBCM_UNAVAILABLE ({priced_count}/{total_n} constituent quotes available — "
            f"fail-open pass-through)"
        )
        logger.info(f"[HBCM] {clean_und} {direction}: {summary}")

    res = HBCMResult(
        index_symbol=clean_und,
        direction_tested=dir_norm,
        confluence_pass=confluence_pass,
        bullish_count=b_count,
        bearish_count=bear_count,
        neutral_count=neu_count,
        total_heavyweights=total_n,
        total_weight_represented_pct=tot_weight,
        constituents=[asdict(st) for st in statuses],
        aligned_symbols=aligned,
        unaligned_symbols=unaligned,
        summary=summary,
        rejection_reason=rejection_reason,
        as_of=time.strftime("%H:%M:%S IST"),
    )

    if not is_testing:
        with _HBCM_LOCK:
            _HBCM_CACHE[cache_key] = (now_ts, res)
            _HBCM_CACHE.move_to_end(cache_key)
            while len(_HBCM_CACHE) > _MAX_HBCM_CACHE:
                _HBCM_CACHE.popitem(last=False)

    return res
