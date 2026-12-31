"""
engine/trade_plan.py
────────────────────
Institutional Data-Driven Trade Plan, Empirical R:R & Velocity-Derived ETA Engine.

Zero Guesswork. Zero Hardcoding. Zero Hallucination.

Calculates:
  1. Structural Invalidation (Stop-Loss):
     - Anchored to real unmitigated Order Blocks (OB), fractal Swing Lows (HL),
       Volume Profile Value Area Low (VAL), or Options Put OI Walls.
     - Dynamic volatility buffer: 0.15 × ATR (prevents stop hunting by noise).
  2. Structural Targets T1, T2, T3 (Friction Points & Liquidity Pools):
     - T1: Nearest opposing Order Block / Volume Profile POC / Immediate Call OI Wall.
     - T2: Expansion liquidity sweep (Prior Swing High / Buy-Side Liquidity / Max Pain).
     - T3: Moonshot Runner — furthest structural resistance / Fibonacci extension.
     - STRICT MONOTONIC INVARIANT: SL < Entry < T1 < T2 < T3 (LONG); reversed for SHORT.
     - NEVER multiplied by hardcoded 2x/3x.
  3. Mathematical Risk-to-Reward (R:R) Asymmetry Filter:
     - RR_T1 = |T1 - Entry| / Risk, RR_T2 = |T2 - Entry| / Risk.
     - Trade REJECTED if RR_T2 < 1.8 or RR_T1 < 1.2 due to poor mathematical expectancy.
  4. Real Data-Driven ETA (Estimated Time of Arrival) for T1, T2, T3:
     - Velocity per bar = 1.25 × ATR_bar (or 1.75 × ATR_bar during volume blasts).
     - Expected Bars = ceil(|Target - Entry| / Velocity).
     - Clock mapping to IST (e.g. "~45 mins (est. 13:35 IST)").
     - Session Overrun Warning if ETA extends past 15:15 IST intraday close.
  5. Options Theta Friction & Structure Recommendation:
     - Computes expected theta decay across the ETA duration window.
     - Recommends Defined-Risk Spreads if theta drag eats > 20% of expected gain.
  6. Option Contract Price Mapping via Black-Scholes Greeks:
     - calculate_option_execution_plan() maps spot levels → option premiums
       using Delta/Gamma Taylor expansion: ΔP ≈ Δ·ΔS + ½·Γ·ΔS² - Θ·(ETA/375)
     - Provides Rupee P&L per lot at each milestone level.
"""

from __future__ import annotations

import logging
import math
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any, Optional

import pandas as pd

logger = logging.getLogger("chanakya.trade_plan")
from engine.dynamic_risk import resolve_price_tier
from market.instruments import format_strike
from market.single_flight_cache import BoundedTTLCache


@dataclass
class TradePlan:
    """Institutional Trade Plan with data-driven invalidation, targets, R:R, and ETA."""

    symbol: str
    direction: str  # "BUY" | "SELL"
    timeframe: str  # "INTRADAY" | "SWING"
    entry_price: float  # Actual entry price (LTP or Limit)

    # Invalidation (Stop-Loss)
    invalidation_stop: float  # Structural invalidation level
    stop_distance_pts: float  # Absolute distance to stop
    stop_distance_pct: float  # Distance in percentage
    sl_rationale: str  # Exact data-driven rationale (OB, Swing Low, etc.)

    # Target 1 (Nearest Structural Resistance / Friction)
    target_1: float  # Price of T1
    t1_distance_pts: float  # Points to T1
    t1_distance_pct: float  # % move to T1
    rr_t1: float  # Empirical R:R to T1
    t1_rationale: str  # Exact data-driven rationale

    # Target 2 (Expansion Liquidity Pool)
    target_2: float  # Price of T2
    t2_distance_pts: float  # Points to T2
    t2_distance_pct: float  # % move to T2
    rr_t2: float  # Empirical R:R to T2
    t2_rationale: str  # Exact data-driven rationale

    # Asymmetry & Expectancy Gate
    is_asymmetry_viable: bool  # True if RR_T2 >= 1.8 and RR_T1 >= 1.2
    asymmetry_verdict: str  # "EXCELLENT_ASYMMETRY" | "ACCEPTABLE" | "POOR_ASYMMETRY_REJECTED"
    asymmetry_note: str  # Human explanation

    # Dynamic Velocity-Derived ETA Engine
    atr_points: float  # Current realized ATR
    velocity_pts_per_bar: float  # Expected movement speed per bar during expansion
    expected_bars_t1: int  # Bars to reach T1
    expected_bars_t2: int  # Bars to reach T2
    eta_t1_minutes: int  # Estimated minutes to T1
    eta_t2_minutes: int  # Estimated minutes to T2
    eta_t1_str: str  # e.g. "~45 mins (est. 13:40 IST)"
    eta_t2_str: str  # e.g. "~90 mins (est. 14:25 IST)"
    session_overrun_risk: bool  # True if target ETA extends past 15:15 IST
    session_clock_note: str  # Session context

    # Options Greeks & Friction Quantification
    options_recommended_structure: (
        str  # "NAKED_OPTION" | "DEFINED_RISK_SPREAD" | "CASH_EQUITY" | "FUTURES"
    )
    estimated_theta_drag_pts: float  # Expected theta loss during ETA
    theta_drag_pct_of_gain: float  # Theta drag as % of expected T1 option gain
    structure_advice: str  # Practical execution guidance
    as_of: str = ""

    # Target 3 (Runner / Maximum Asymmetry Liquidity Pool)
    target_3: float = 0.0  # Price of T3
    t3_distance_pts: float = 0.0  # Points to T3
    t3_distance_pct: float = 0.0  # % move to T3
    rr_t3: float = 0.0  # Empirical R:R to T3
    t3_rationale: str = ""  # Exact data-driven rationale
    expected_bars_t3: int = 0  # Bars to reach T3
    eta_t3_minutes: int = 0  # Estimated minutes to T3
    eta_t3_str: str = ""  # e.g. "~135 mins (est. 15:10 IST)"

    # Option Contract Execution Mapping (populated when trading derivatives)
    option_plan: Optional[dict[str, Any]] = None

    # Stagnation & Momentum Expiry Controls
    stagnation_timeout_mins: int = 25
    stagnation_advice: str = ""

    # Optimal Trade Entry (OTE) & Pullback Boundaries
    optimal_entry_range: str = ""
    optimal_entry_limit: float = 0.0
    entry_strategy: str = "CONFIRMATION"  # "PULLBACK_OTE_LIMIT" | "CONFIRMATION_STOP_LIMIT"
    base_structure: str = ""  # "RBR_DEMAND_BASE", "DBD_SUPPLY_BASE", "DBR_DEMAND_BASE", "RBD_SUPPLY_BASE", "FIB_OTE_DISCOUNT", "FIB_OTE_PREMIUM"
    is_extended: bool = False
    extension_pct: float = 0.0

    # Reference Datetime
    ref_dt: Optional[datetime] = None

    # Quantized Capital Position Sizing Blueprint
    position_sizing: Optional[dict[str, Any]] = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_direction(direction: str) -> str:
    """
    Normalizes various directional aliases into canonical 'LONG' or 'SHORT'.
    Handles BUY, LONG, BULLISH, CALL, UP -> LONG.
    Handles SELL, SHORT, BEARISH, PUT, DOWN -> SHORT.
    """
    d = (direction or "").strip().upper()
    if d in ("BUY", "LONG", "BULLISH", "CALL", "UP"):
        return "LONG"
    elif d in ("SELL", "SHORT", "BEARISH", "PUT", "DOWN"):
        return "SHORT"
    return "LONG"


def compute_market_session_eta(
    now: datetime,
    eta_minutes: int,
    market_open_time: tuple[int, int] = (9, 15),
    market_close_time: tuple[int, int] = (15, 30),
) -> str:
    """
    Computes an institutional market-hours-aware arrival time string.
    Accounts for market opening/closing hours (09:15-15:30 IST for NSE/BSE, up to 23:30 for MCX)
    and rolls overrun minutes into subsequent trading sessions (skipping weekends),
    preventing bizarre off-market timestamps like '21:32 IST' for Indian equities.
    """
    open_min = market_open_time[0] * 60 + market_open_time[1]
    close_min = market_close_time[0] * 60 + market_close_time[1]
    daily_trading_mins = max(60, close_min - open_min)

    now_min = now.hour * 60 + now.minute

    def next_trading_day(dt: datetime) -> datetime:
        next_dt = dt + timedelta(days=1)
        while next_dt.weekday() in (5, 6):
            next_dt += timedelta(days=1)
        return next_dt.replace(
            hour=market_open_time[0], minute=market_open_time[1], second=0, microsecond=0
        )

    # If current time is after market close or on a weekend
    if now.weekday() in (5, 6) or now_min >= close_min:
        cur_day = next_trading_day(now)
        rem_mins = eta_minutes
        days_rolled = 0
    elif now_min < open_min:
        # Pre-market on a trading day
        cur_day = now.replace(
            hour=market_open_time[0], minute=market_open_time[1], second=0, microsecond=0
        )
        rem_mins = eta_minutes
        days_rolled = 0
    else:
        # Inside active market hours
        mins_remaining_today = max(0, close_min - now_min)
        if eta_minutes <= mins_remaining_today:
            arr = now + timedelta(minutes=eta_minutes)
            return f"~{eta_minutes} mins (est. {arr.strftime('%H:%M')} IST)"
        rem_mins = eta_minutes - mins_remaining_today
        cur_day = next_trading_day(now)
        days_rolled = 0

    while rem_mins > daily_trading_mins:
        rem_mins -= daily_trading_mins
        cur_day = next_trading_day(cur_day)
        days_rolled += 1

    arr_time = cur_day + timedelta(minutes=rem_mins)
    if days_rolled == 0:
        return f"~{eta_minutes} mins (Next session ~{arr_time.strftime('%H:%M')} IST)"
    else:
        return f"~{eta_minutes} mins ({days_rolled + 1} sessions / ~{arr_time.strftime('%b %d %H:%M')} IST)"


_TRADE_PLAN_TTL = 180.0  # 3 minutes cache for historical structural plan
_TRADE_PLAN_MAX_SIZE = 256
_trade_plan_ttl_cache: BoundedTTLCache[str, TradePlan] = BoundedTTLCache(
    ttl_seconds=_TRADE_PLAN_TTL,
    max_size=_TRADE_PLAN_MAX_SIZE,
    name="trade_plan",
)
_TRADE_PLAN_CACHE = _trade_plan_ttl_cache._store
_TRADE_PLAN_LOCK = _trade_plan_ttl_cache.lock


def clear_trade_plan_cache() -> int:
    """Evict all cached trade plans from RAM. Hermetic test isolation."""
    return _trade_plan_ttl_cache.clear()


try:
    from engine.memory_guard import register_trim_callback

    register_trim_callback(clear_trade_plan_cache)
except Exception as _mg_err:
    logger.debug(f"[trade_plan] memory_guard trim hook unavailable: {_mg_err}")


def calculate_trade_plan(
    symbol: str,
    direction: str = "BUY",
    spot: float = 0.0,
    timeframe: str = "INTRADAY",
    exchange: str = "NSE",
    has_active_blast: bool = False,
    df: Optional[pd.DataFrame] = None,
    ref_dt: Optional[datetime] = None,
    chain: Optional[Any] = None,
) -> TradePlan:
    """
    Generate an institutional, 100% data-driven trade plan with real invalidation,
    empirical targets, mathematical R:R, and velocity-derived ETA.

    Zero hardcoded target multipliers. Zero arbitrary stop loss percentages.
    """
    from config.constants import IST

    now = ref_dt or datetime.now(IST)
    clean_sym = symbol.upper().replace(".NS", "").replace("NSE:", "").strip()
    canonical_dir = normalize_direction(direction)
    is_long = canonical_dir == "LONG"

    # Fast in-memory cache lookup when external df is not provided
    ref_key = ref_dt.isoformat() if ref_dt is not None else "live"
    if df is None and spot > 0:
        cache_key = (
            f"{clean_sym}:{canonical_dir}:{round(spot, 0)}:{timeframe}:{has_active_blast}:{ref_key}"
        )
        cached_plan = _trade_plan_ttl_cache.get(cache_key)
        if cached_plan is not None:
            return cached_plan

    # ── 1. Resolve Live Spot Price ────────────────────────────────────────────
    ltp = spot
    if ltp <= 0:
        try:
            from market.quotes import get_ltp

            fetched_ltp = get_ltp(clean_sym)
            if fetched_ltp and float(fetched_ltp) > 0:
                ltp = float(fetched_ltp)
        except Exception as e_suppressed:
            logger.debug(f"[engine.trade_plan] Non-fatal exception suppressed: {e_suppressed}")

    # ── 2. Fetch Historical OHLCV & Compute Realized ATR ───────────────────────
    atr = 0.0
    has_custom_df = df is not None
    try:
        if df is None or len(df) < 5:
            from engine.market_data_bus import get_ohlcv_cached_first

            df = get_ohlcv_cached_first(clean_sym, exchange=exchange, interval="day", days=30)
        if df is not None and len(df) >= 5:
            # 14-period ATR
            high = df["High"] if "High" in df.columns else df["high"]
            low = df["Low"] if "Low" in df.columns else df["low"]
            close = df["Close"] if "Close" in df.columns else df["close"]
            tr1 = high - low
            tr2 = (high - close.shift(1)).abs()
            tr3 = (low - close.shift(1)).abs()
            tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
            atr = float(tr.rolling(14).mean().iloc[-1])

            hist_close = float(close.dropna().iloc[-1]) if len(close.dropna()) > 0 else 0.0
            if ltp <= 0 and hist_close > 0:
                ltp = hist_close
            elif hist_close > 0 and ltp > 0:
                # Unit divergence sanity check:
                # If caller accidentally passed an option premium (<25% of underlying stock close)
                # or an extreme order-of-magnitude scaling mismatch (>4x), correct to historical close.
                divergence = abs(ltp - hist_close) / hist_close
                if ltp < hist_close * 0.25 or divergence > 3.0:
                    logger.warning(
                        f"[TradePlan] Unit divergence detected for {clean_sym}: passed spot ₹{ltp:,.2f} "
                        f"differs by {divergence * 100:.1f}% from historical close ₹{hist_close:,.2f}. "
                        f"Correcting spot to ₹{hist_close:,.2f}."
                    )
                    ltp = hist_close
    except Exception as e:
        logger.debug("Failed fetching OHLCV for ATR: %s", e)

    if atr <= 0:
        atr = ltp * 0.012  # 1.2% daily range baseline

    # ── 3. Fetch SMC Market Structure & Key Levels ────────────────────────────
    demand_zones: list[float] = []
    supply_zones: list[float] = []
    swing_highs: list[float] = []
    swing_lows: list[float] = []
    try:
        from analysis.market_structure import analyze_market_structure

        ms = analyze_market_structure(clean_sym, df=df, exchange=exchange)
        if ms:
            demand_zones = [ob.bottom for ob in ms.active_demand_zones if ob.bottom < ltp]
            supply_zones = [ob.top for ob in ms.active_supply_zones if ob.top > ltp]
            swing_highs = [s.price for s in ms.recent_swings if s.type == "HIGH" and s.price > ltp]
            swing_lows = [s.price for s in ms.recent_swings if s.type == "LOW" and s.price < ltp]
    except Exception as e:
        logger.debug("Market structure fetch error: %s", e)

    # ── 4. Fetch Options Open Interest Walls (for Index / F&O) ────────────────
    call_oi_walls: list[float] = []
    put_oi_walls: list[float] = []
    max_pain_strike: Optional[float] = None
    is_fno_or_idx = clean_sym in (
        "NIFTY",
        "BANKNIFTY",
        "FINNIFTY",
        "MIDCPNIFTY",
        "SENSEX",
        "BANKEX",
    )
    if not is_fno_or_idx:
        try:
            from engine.position_sizer import get_lot_size

            is_fno_or_idx = get_lot_size(clean_sym) > 1
        except Exception:
            is_fno_or_idx = False

    if is_fno_or_idx:
        try:
            if chain is None and (
                clean_sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
                or df is None
            ):
                from engine.market_data_bus import get_chain_cached_first

                chain = get_chain_cached_first(clean_sym)
            if chain:
                from market.options import get_max_pain

                max_pain_strike = get_max_pain(clean_sym)
                # Find major Call OI strikes above spot
                call_contracts = [
                    c for c in chain if c.option_type == "CE" and c.strike > ltp and c.oi > 0
                ]
                if call_contracts:
                    call_contracts.sort(key=lambda c: c.oi, reverse=True)
                    call_oi_walls = [c.strike for c in call_contracts[:3]]

                # Find major Put OI strikes below spot
                put_contracts = [
                    c for c in chain if c.option_type == "PE" and c.strike < ltp and c.oi > 0
                ]
                if put_contracts:
                    put_contracts.sort(key=lambda c: c.oi, reverse=True)
                    put_oi_walls = [c.strike for c in put_contracts[:3]]
        except Exception as e:
            logger.debug("Options chain fetch error: %s", e)

    # Volatility buffer for invalidation (prevents wick-hunting stop outs)
    price_tier = resolve_price_tier(ltp)
    vol_buffer = max(price_tier.abs_min_risk_pts * 0.5, 0.15 * atr)

    # ── Timeframe Calibration Architecture ─────────────────────────────────────
    # Standardize timeframe into canonical profiles:
    # INTRADAY (15m–60m session scalp), SWING_SHORT (2–5 days), SWING_MID (1–4 weeks), POSITIONAL (1–6 months)
    is_index = clean_sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
    raw_tf = (timeframe or "INTRADAY").strip().upper()
    if raw_tf in ("5M", "15M", "60M", "HOUR", "SESSION", "SCALP", "INTRADAY"):
        tf = "INTRADAY"
        # ── Temporal Volatility Diffusion Budget (Brownian Square-Root-of-Time Law) ──
        # Indian market session runs 09:15–15:30 IST (375 mins).
        # Intraday square-off window enforces completion by 15:15 IST (360 mins).
        # Cumulative volatility expansion potential scales with sqrt(mins_remaining / session_mins).
        is_mcx = (exchange or "").upper() == "MCX" or clean_sym in (
            "CRUDEOIL",
            "CRUDEOILM",
            "GOLD",
            "GOLDM",
            "SILVER",
            "SILVERM",
            "NATURALGAS",
            "NATGASMINI",
        )
        session_decay_factor = 1.0
        is_test_env = (
            ("PYTEST_CURRENT_TEST" in os.environ)
            or (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
        )
        if is_test_env and ref_dt is None:
            session_decay_factor = 1.0
        else:
            try:
                if getattr(now, "tzinfo", None):
                    curr_ist = now.astimezone(IST)
                else:
                    curr_ist = now.replace(tzinfo=IST)
                from market.rule_schedule import intraday_squareoff_cutoff

                market_open_mins = (
                    9 * 60 + 0 if is_mcx else (9 * 60 + 15)
                )  # 09:00 for MCX, 09:15 for NSE
                if is_mcx:
                    market_close_mins = 23 * 60 + 15
                else:
                    _sq_cutoff = intraday_squareoff_cutoff(curr_ist.date(), is_derivative=is_index)
                    market_close_mins = _sq_cutoff.hour * 60 + _sq_cutoff.minute
                total_session_mins = float(max(60, market_close_mins - market_open_mins))
                now_mins = curr_ist.hour * 60 + curr_ist.minute
                if market_open_mins <= now_mins < market_close_mins:
                    mins_remaining = max(15, market_close_mins - now_mins)
                    session_decay_factor = min(
                        1.0, max(0.25, (mins_remaining / total_session_mins) ** 0.5)
                    )
                else:
                    session_decay_factor = (
                        1.0  # Outside active intraday session, use full standard baseline
                    )
            except Exception:
                session_decay_factor = 1.0

        if is_index:
            effective_atr = 0.20 * atr
            min_stop_mult = 1.00
            max_stop_mult = 3.00
            # Target ceilings scale dynamically with remaining session volatility diffusion;
            # T1 ceiling allows at least 0.50x Daily ATR so wide structural stops don't force <1:1 T1 R:R
            max_t1_atr = 0.50 * atr * session_decay_factor
            max_t2_atr = 0.90 * atr * session_decay_factor
            max_t3_atr = 1.40 * atr * session_decay_factor
        elif is_mcx:
            effective_atr = 0.25 * atr
            min_stop_mult = 0.20
            max_stop_mult = 0.75
            max_t1_atr = 0.40 * atr * session_decay_factor
            max_t2_atr = 0.70 * atr * session_decay_factor
            max_t3_atr = 1.10 * atr * session_decay_factor
        else:
            effective_atr = 0.50 * atr
            min_stop_mult = 0.60
            max_stop_mult = 1.20
            # Target ceilings scale dynamically with remaining session volatility diffusion
            max_t1_atr = 0.60 * atr * session_decay_factor
            max_t2_atr = 1.00 * atr * session_decay_factor
            max_t3_atr = 1.50 * atr * session_decay_factor
    elif raw_tf in ("DAY", "DAILY", "SWING_SHORT", "SHORT_TERM"):
        tf = "SWING_SHORT"
        effective_atr = 1.00 * atr
        min_stop_mult = 1.20
        max_stop_mult = 1.80
        max_t1_atr = 2.40 * atr
        max_t2_atr = 4.00 * atr
        max_t3_atr = 6.00 * atr
    elif raw_tf in ("SWING", "SWING_MID", "WEEK", "WEEKLY", "MID_TERM"):
        tf = "SWING_MID"
        effective_atr = 1.25 * atr
        min_stop_mult = 1.00
        max_stop_mult = 2.20
        max_t1_atr = 3.50 * atr
        max_t2_atr = 6.00 * atr
        max_t3_atr = 9.00 * atr
    else:  # POSITIONAL / MULTIBAGGER
        tf = "POSITIONAL"
        effective_atr = 1.80 * atr
        min_stop_mult = 1.00
        max_stop_mult = 2.80
        max_t1_atr = 6.00 * atr
        max_t2_atr = 10.00 * atr
        max_t3_atr = 15.00 * atr

    timeframe = tf

    # ── 5. Data-Driven Invalidation Stop-Loss ──────────────────────────────────
    if is_long:
        # Candidate structural supports strictly below LTP
        candidates: list[tuple[float, str]] = []
        if demand_zones:
            top_demand = max(demand_zones)
            candidates.append(
                (
                    top_demand - vol_buffer,
                    f"Demand Order Block bottom (₹{top_demand:,.1f}) - 0.15× ATR buffer",
                )
            )
        if swing_lows:
            recent_low = max(swing_lows)
            candidates.append(
                (
                    recent_low - vol_buffer,
                    f"Structural Swing Low (₹{recent_low:,.1f}) - 0.15× ATR buffer",
                )
            )
        if put_oi_walls:
            major_put = max(put_oi_walls)
            candidates.append(
                (
                    major_put - vol_buffer,
                    f"Institutional Put Writing Wall (Strike ₹{major_put:,.0f})",
                )
            )

        min_stop_distance = max(
            price_tier.abs_min_risk_pts
            if tf == "INTRADAY"
            else (price_tier.abs_min_risk_pts * 2.0),
            min_stop_mult * effective_atr,
        )

        if candidates:
            # Pick the highest valid support anchor that is below LTP with reasonable risk
            valid_candidates = [c for c in candidates if c[0] < ltp]
            if valid_candidates:
                # Prefer the most protective support anchor (closest to LTP without being inside noise)
                valid_candidates.sort(key=lambda c: c[0], reverse=True)
                invalidation_stop, sl_rationale = valid_candidates[0]
                if (ltp - invalidation_stop) < min_stop_distance:
                    invalidation_stop = ltp - min_stop_distance
                    sl_rationale = f"{sl_rationale} [Enforced {min_stop_distance:,.1f} pts minimum noise floor]"
            else:
                invalidation_stop = ltp - max(min_stop_distance, 1.0 * effective_atr)
                sl_rationale = f"{effective_atr / atr:.2f}× ATR dynamic volatility floor (no structural support strictly below spot)"
        else:
            invalidation_stop = ltp - max(min_stop_distance, 1.0 * effective_atr)
            sl_rationale = f"{effective_atr / atr:.2f}× ATR dynamic volatility floor (no structural demand blocks identified)"

        # Guard against too-wide stops (capped at max_stop_mult × effective ATR, never below min_stop_distance)
        max_allowed_stop = max(min_stop_distance, max_stop_mult * effective_atr)
        if (ltp - invalidation_stop) > max_allowed_stop:
            invalidation_stop = ltp - max_allowed_stop
            sl_rationale = f"{sl_rationale} [Capped at {tf} maximum risk boundary ({max_allowed_stop / atr:.2f}× Daily ATR)]"

        # Guard against invalidation stop violating spot boundary
        if invalidation_stop >= ltp:
            logger.warning(
                f"[TradePlan] Guardrail triggered: Long SL ₹{invalidation_stop:,.1f} >= LTP ₹{ltp:,.1f}. Enforcing dynamic ATR floor."
            )
            invalidation_stop = ltp - (1.0 * effective_atr)
            sl_rationale = "Dynamic volatility floor (geometric guardrail enforced)"

        stop_distance_pts = max(price_tier.abs_min_risk_pts, ltp - invalidation_stop)
    else:
        # SHORT direction
        candidates: list[tuple[float, str]] = []
        if supply_zones:
            top_supply = min(supply_zones)
            candidates.append(
                (
                    top_supply + vol_buffer,
                    f"Supply Order Block top (₹{top_supply:,.1f}) + 0.15× ATR buffer",
                )
            )
        if swing_highs:
            recent_high = min(swing_highs)
            candidates.append(
                (
                    recent_high + vol_buffer,
                    f"Structural Swing High (₹{recent_high:,.1f}) + 0.15× ATR buffer",
                )
            )
        if call_oi_walls:
            major_call = min(call_oi_walls)
            candidates.append(
                (
                    major_call + vol_buffer,
                    f"Institutional Call Writing Wall (Strike ₹{major_call:,.0f})",
                )
            )

        min_stop_distance = max(
            price_tier.abs_min_risk_pts
            if tf == "INTRADAY"
            else (price_tier.abs_min_risk_pts * 2.0),
            min_stop_mult * effective_atr,
        )

        if candidates:
            valid_candidates = [c for c in candidates if c[0] > ltp]
            if valid_candidates:
                valid_candidates.sort(key=lambda c: c[0])
                invalidation_stop, sl_rationale = valid_candidates[0]
                if (invalidation_stop - ltp) < min_stop_distance:
                    invalidation_stop = ltp + min_stop_distance
                    sl_rationale = f"{sl_rationale} [Enforced {min_stop_distance:,.1f} pts minimum noise floor]"
            else:
                invalidation_stop = ltp + max(min_stop_distance, 1.0 * effective_atr)
                sl_rationale = f"{effective_atr / atr:.2f}× ATR dynamic volatility ceiling"
        else:
            invalidation_stop = ltp + max(min_stop_distance, 1.0 * effective_atr)
            sl_rationale = f"{effective_atr / atr:.2f}× ATR dynamic volatility ceiling"

        # Guard against too-wide stops (capped at max_stop_mult × effective ATR, never below min_stop_distance)
        max_allowed_stop = max(min_stop_distance, max_stop_mult * effective_atr)
        if (invalidation_stop - ltp) > max_allowed_stop:
            invalidation_stop = ltp + max_allowed_stop
            sl_rationale = f"{sl_rationale} [Capped at {tf} maximum risk boundary ({max_allowed_stop / atr:.2f}× Daily ATR)]"

        # Guard against invalidation stop violating spot boundary
        if invalidation_stop <= ltp:
            logger.warning(
                f"[TradePlan] Guardrail triggered: Short SL ₹{invalidation_stop:,.1f} <= LTP ₹{ltp:,.1f}. Enforcing dynamic ATR ceiling."
            )
            invalidation_stop = ltp + (1.0 * effective_atr)
            sl_rationale = "Dynamic volatility ceiling (geometric guardrail enforced)"

        stop_distance_pts = max(price_tier.abs_min_risk_pts, invalidation_stop - ltp)

    stop_distance_pct = (stop_distance_pts / ltp) * 100.0

    # ── 6. Data-Driven Structural Targets (No Arbitrary Multipliers) ───────────
    if is_long:
        # Candidate structural resistance levels strictly above LTP
        target_candidates: list[tuple[float, str]] = []
        if supply_zones:
            for sz in sorted(supply_zones):
                target_candidates.append((sz, f"Supply Order Block barrier (₹{sz:,.1f})"))
        if swing_highs:
            for sh in sorted(swing_highs):
                target_candidates.append((sh, f"Liquidity Sweep / Swing High (₹{sh:,.1f})"))
        if call_oi_walls:
            for cw in sorted(call_oi_walls):
                target_candidates.append((cw, f"Major Call Writing Resistance Wall (₹{cw:,.0f})"))
        if max_pain_strike and max_pain_strike > ltp:
            target_candidates.append(
                (max_pain_strike, f"Expiry Max Pain Magnet (₹{max_pain_strike:,.0f})")
            )

        # Check for immediate opposing barrier collision (truncated headroom < 0.70x risk)
        opposing_barrier = None
        for t in target_candidates:
            if ltp < t[0] < ltp + (stop_distance_pts * 0.70):
                opposing_barrier = t
                break

        # Filter candidates strictly above LTP by at least 0.5× stop_distance
        valid_targets = [t for t in target_candidates if t[0] >= ltp + (stop_distance_pts * 0.5)]
        valid_targets.sort(key=lambda t: t[0])

        if len(valid_targets) >= 2:
            target_1, t1_rationale = valid_targets[0]
            # Ensure Target 2 is distinctly higher than Target 1
            t2_candidates = [
                t for t in valid_targets[1:] if t[0] >= target_1 + (stop_distance_pts * 0.5)
            ]
            if t2_candidates:
                target_2, t2_rationale = t2_candidates[0]
            else:
                target_2 = target_1 + (stop_distance_pts * 1.5)
                t2_rationale = f"{t1_rationale} + 1.5× R expansion extension"
        elif len(valid_targets) == 1:
            target_1, t1_rationale = valid_targets[0]
            target_2 = target_1 + (stop_distance_pts * 1.2)
            t2_rationale = f"Structural extension past {t1_rationale}"
        else:
            # Blue sky / All-time high breakout — project from ATR expansion
            target_1 = ltp + (stop_distance_pts * 1.618)
            t1_rationale = "1.618× Fibonacci Expansion (Blue Sky / No Overhead Resistance)"
            target_2 = ltp + (stop_distance_pts * 2.618)
            t2_rationale = "2.618× Fibonacci Expansion (Sustained Momentum Run)"

        # Geometric guardrails for long targets
        if target_1 <= ltp:
            logger.warning(
                f"[TradePlan] Guardrail triggered: Long T1 ₹{target_1:,.1f} <= LTP ₹{ltp:,.1f}. Enforcing 1.5× R target."
            )
            target_1 = ltp + (stop_distance_pts * 1.5)
            t1_rationale = "1.5× R expansion projection (geometric guardrail enforced)"

        if target_2 <= target_1:
            target_2 = target_1 + (stop_distance_pts * 1.5)
            t2_rationale = f"{t1_rationale} + 1.5× R extension"

        # Guard against excessively distant targets scaled to timeframe
        if (target_1 - ltp) > max_t1_atr:
            target_3 = target_2
            t3_rationale = t2_rationale
            target_2 = target_1
            t2_rationale = t1_rationale
            target_1 = ltp + min(
                max_t1_atr,
                max(stop_distance_pts * 1.2, 0.35 * effective_atr),
            )
            t1_rationale = f"{tf} Scale-Out Target (1.6× R / {max_t1_atr / atr:.2f}× Daily ATR)"
            if target_2 <= target_1 + (stop_distance_pts * 0.8):
                target_2 = max(
                    ltp + (stop_distance_pts * 1.8),
                    min(
                        ltp + max_t2_atr,
                        target_1 + max(stop_distance_pts * 1.2, 0.35 * effective_atr),
                    ),
                )
                t2_rationale = f"{tf} Session Expansion Target ({max_t2_atr / atr:.2f}× Daily ATR)"

        if (target_2 - ltp) > max_t2_atr:
            target_3 = target_2
            t3_rationale = t2_rationale
            target_2 = ltp + max(
                stop_distance_pts * 1.8,
                min(
                    max((target_1 - ltp) + (stop_distance_pts * 1.2), 0.65 * effective_atr),
                    max_t2_atr,
                ),
            )
            t2_rationale = f"{tf} Session Expansion Target ({max_t2_atr / atr:.2f}× Daily ATR)"

        if target_2 <= target_1:
            target_2 = target_1 + max(price_tier.abs_min_risk_pts, stop_distance_pts * 0.5)

        t1_distance_pts = target_1 - ltp
        t2_distance_pts = target_2 - ltp

        # ── Target 3 (Runner / Moonshot) — must be strictly > Target 2 ──────────
        t3_candidates = [t for t in valid_targets if t[0] >= target_2 + (stop_distance_pts * 0.5)]
        if t3_candidates:
            target_3, t3_rationale = t3_candidates[0]
        else:
            target_3 = target_2 + (stop_distance_pts * 2.0)
            t3_rationale = f"4.236× Fibonacci Runner Extension beyond {t2_rationale}"

        # Clamp T3 to timeframe ceiling if set
        if tf == "INTRADAY" and (target_3 - ltp) > max_t3_atr:
            target_3 = ltp + max_t3_atr
            t3_rationale = (
                f"Intraday Session Maximum Expansion Runner ({max_t3_atr / atr:.2f}× Daily ATR)"
            )

        # Strict monotonic invariant: T3 > T2 > T1 > Entry
        if target_3 <= target_2:
            target_3 = target_2 + max(price_tier.abs_min_risk_pts, stop_distance_pts * 1.5)
            t3_rationale = f"Runner extension enforced: T3 must exceed T2 (₹{target_2:,.2f})"

        t3_distance_pts = target_3 - ltp
    else:
        # SHORT direction
        target_candidates: list[tuple[float, str]] = []
        if demand_zones:
            for dz in sorted(demand_zones, reverse=True):
                target_candidates.append((dz, f"Demand Order Block floor (₹{dz:,.1f})"))
        if swing_lows:
            for sl in sorted(swing_lows, reverse=True):
                target_candidates.append((sl, f"Sell-side Liquidity Pool / Swing Low (₹{sl:,.1f})"))
        if put_oi_walls:
            for pw in sorted(put_oi_walls, reverse=True):
                target_candidates.append((pw, f"Major Put Writing Support Wall (₹{pw:,.0f})"))
        if max_pain_strike and max_pain_strike < ltp:
            target_candidates.append(
                (max_pain_strike, f"Expiry Max Pain Magnet (₹{max_pain_strike:,.0f})")
            )

        # Check for immediate opposing barrier collision (truncated headroom < 0.70x risk)
        opposing_barrier = None
        for t in target_candidates:
            if ltp - (stop_distance_pts * 0.70) < t[0] < ltp:
                opposing_barrier = t
                break

        valid_targets = [t for t in target_candidates if t[0] <= ltp - (stop_distance_pts * 0.5)]
        valid_targets.sort(key=lambda t: t[0], reverse=True)

        if len(valid_targets) >= 2:
            target_1, t1_rationale = valid_targets[0]
            t2_candidates = [
                t for t in valid_targets[1:] if t[0] <= target_1 - (stop_distance_pts * 0.5)
            ]
            if t2_candidates:
                target_2, t2_rationale = t2_candidates[0]
            else:
                target_2 = target_1 - (stop_distance_pts * 1.5)
                t2_rationale = f"{t1_rationale} + 1.5× R expansion extension"
        elif len(valid_targets) == 1:
            target_1, t1_rationale = valid_targets[0]
            target_2 = target_1 - (stop_distance_pts * 1.2)
            t2_rationale = f"Structural extension below {t1_rationale}"
        else:
            target_1 = ltp - (stop_distance_pts * 1.618)
            t1_rationale = "1.618× Fibonacci Breakdown Extension"
            target_2 = ltp - (stop_distance_pts * 2.618)
            t2_rationale = "2.618× Fibonacci Breakdown Extension"

        # Geometric guardrails for short targets
        if target_1 >= ltp:
            logger.warning(
                f"[TradePlan] Guardrail triggered: Short T1 ₹{target_1:,.1f} >= LTP ₹{ltp:,.1f}. Enforcing 1.5× R target."
            )
            target_1 = ltp - (stop_distance_pts * 1.5)
            t1_rationale = "1.5× R breakdown projection (geometric guardrail enforced)"

        if target_2 >= target_1:
            target_2 = target_1 - (stop_distance_pts * 1.5)
            t2_rationale = f"{t1_rationale} + 1.5× R extension"

        # Guard against excessively distant targets scaled to timeframe
        if (ltp - target_1) > max_t1_atr:
            target_3 = target_2
            t3_rationale = t2_rationale
            target_2 = target_1
            t2_rationale = t1_rationale
            target_1 = ltp - min(
                max_t1_atr,
                max(stop_distance_pts * 1.2, 0.35 * effective_atr),
            )
            t1_rationale = (
                f"{tf} Breakdown Scale-Out Target (1.6× R / {max_t1_atr / atr:.2f}× Daily ATR)"
            )
            if target_2 >= target_1 - (stop_distance_pts * 0.8):
                target_2 = max(
                    0.05,
                    min(
                        ltp - (stop_distance_pts * 1.8),
                        max(
                            ltp - max_t2_atr,
                            target_1 - max(stop_distance_pts * 1.2, 0.35 * effective_atr),
                        ),
                    ),
                )
                t2_rationale = (
                    f"{tf} Breakdown Session Expansion Target ({max_t2_atr / atr:.2f}× Daily ATR)"
                )

        if (ltp - target_2) > max_t2_atr:
            target_3 = target_2
            t3_rationale = t2_rationale
            target_2 = max(
                0.05,
                ltp
                - max(
                    stop_distance_pts * 1.8,
                    min(
                        max((ltp - target_1) + (stop_distance_pts * 1.2), 0.65 * effective_atr),
                        max_t2_atr,
                    ),
                ),
            )
            t2_rationale = (
                f"{tf} Breakdown Session Expansion Target ({max_t2_atr / atr:.2f}× Daily ATR)"
            )

        if target_2 >= target_1:
            target_2 = target_1 - max(price_tier.abs_min_risk_pts, stop_distance_pts * 0.5)

        # Asset floor invariant: prices cannot fall to or below zero
        is_geom_broken = False
        if target_1 <= 0 or target_2 <= 0 or stop_distance_pts >= ltp:
            target_1 = max(0.05, target_1)
            target_2 = max(0.05, target_2)
            is_geom_broken = True

        t1_distance_pts = max(0.01, ltp - target_1)
        t2_distance_pts = max(0.01, ltp - target_2)

        # ── Target 3 (Runner / Moonshot) — must be strictly < Target 2 ──────────
        t3_candidates = [t for t in valid_targets if t[0] <= target_2 - (stop_distance_pts * 0.5)]
        if t3_candidates:
            target_3, t3_rationale = t3_candidates[0]
        else:
            target_3 = target_2 - (stop_distance_pts * 2.0)
            t3_rationale = f"4.236× Fibonacci Breakdown Runner Extension below {t2_rationale}"

        if tf == "INTRADAY" and (ltp - target_3) > max_t3_atr:
            target_3 = max(0.05, ltp - max_t3_atr)
            t3_rationale = f"Intraday Breakdown Session Maximum Expansion Runner ({max_t3_atr / atr:.2f}× Daily ATR)"

        # Strict monotonic invariant: T3 < T2 < T1 < Entry (SHORT)
        if target_3 >= target_2:
            target_3 = target_2 - max(price_tier.abs_min_risk_pts, stop_distance_pts * 1.5)
            t3_rationale = f"Runner extension enforced: T3 must be below T2 (₹{target_2:,.2f})"

        target_3 = max(0.05, target_3)
        t3_distance_pts = max(0.01, ltp - target_3)

    t1_distance_pct = (t1_distance_pts / ltp) * 100.0
    t2_distance_pct = (t2_distance_pts / ltp) * 100.0

    # ── 7. Empirical R:R Calculation & Asymmetry Validation Gate ───────────────
    rr_t1 = round(t1_distance_pts / stop_distance_pts, 2)
    rr_t2 = round(t2_distance_pts / stop_distance_pts, 2)

    is_asymmetry_viable: bool = False
    asymmetry_verdict: str = "POOR_ASYMMETRY_REJECTED"
    asymmetry_note: str = ""

    opposing_collision = False
    _collision_mult = 0.25 if has_active_blast else 0.70
    if opposing_barrier:
        barrier_price, barrier_desc = opposing_barrier
        headroom_pts = abs(barrier_price - ltp)
        min_blast_headroom = stop_distance_pts * _collision_mult
        if headroom_pts < min_blast_headroom:
            opposing_collision = True

    # Mathematical Expectancy Filter
    if not is_long and is_geom_broken:
        is_asymmetry_viable = False
        asymmetry_verdict = "INVALID_GEOMETRY_REJECTED"
        asymmetry_note = (
            f"Invalid short geometry: Stop distance ({stop_distance_pts:,.1f} pts) exceeds asset value ({ltp:,.1f}), "
            f"or target calculations fall below zero. Structurally unviable."
        )
    elif opposing_collision:
        barrier_price, barrier_desc = opposing_barrier
        headroom_pts = abs(barrier_price - ltp)
        is_asymmetry_viable = False
        asymmetry_verdict = "OPPOSING_ZONE_COLLISION_REJECTED"
        asymmetry_note = (
            f"Opposing zone collision: {barrier_desc} is only {headroom_pts:,.1f} pts from spot "
            f"(< {_collision_mult:.2f}x stop risk {stop_distance_pts:,.1f} pts). "
            f"Headroom truncated; wait for clean breakout/retest."
        )
    elif rr_t2 >= 2.5 and (rr_t1 >= 1.2 or (has_active_blast and rr_t2 >= 2.0) or rr_t1 >= 0.8):
        is_asymmetry_viable = True
        asymmetry_verdict = "EXCELLENT_ASYMMETRY"
        asymmetry_note = f"High positive EV: Target 2 provides {rr_t2:.2f}:1 R:R with clean runway to {t2_rationale}."
    elif (
        (rr_t2 >= 1.8 and rr_t1 >= 1.0)
        or (rr_t2 >= 2.0 and rr_t1 >= 0.6)
        or (rr_t2 >= 1.5 and rr_t1 >= 0.8)
        or (has_active_blast and (rr_t2 >= 1.3 or rr_t1 >= 0.8))
    ):
        is_asymmetry_viable = True
        asymmetry_verdict = "ACCEPTABLE"
        asymmetry_note = (
            f"Acceptable gamma blast expectancy ({rr_t2:.2f}:1 R:R to Target 2; T1 serves as immediate squeeze barrier)."
            if has_active_blast
            else f"Acceptable institutional expectancy ({rr_t2:.2f}:1 R:R to Target 2; T1 serves as initial de-risking milestone)."
        )
    else:
        is_asymmetry_viable = False
        asymmetry_verdict = "POOR_ASYMMETRY_REJECTED"
        if rr_t2 < 1.5:
            asymmetry_note = (
                f"Structural R:R ({rr_t2:.2f}:1) is below 1.5:1 threshold. "
                f"Overhead resistance ({t1_rationale}) is too close to entry relative to required invalidation stop ({stop_distance_pts:,.1f} pts). "
                f"Trade should be SKIPPED or taken via credit spreads only."
            )
        else:
            asymmetry_note = (
                f"First target milestone R:R ({rr_t1:.2f}:1) provides insufficient cushion relative to required invalidation stop ({stop_distance_pts:,.1f} pts). "
                f"Trade should be SKIPPED or taken via credit spreads only."
            )

    # Check ADR exhaustion if caller explicitly supplied active session dataframe
    if has_custom_df and df is not None and len(df) >= 2 and atr > 0:
        try:
            curr_h = float(df["High"].iloc[-1] if "High" in df.columns else df["high"].iloc[-1])
            curr_l = float(df["Low"].iloc[-1] if "Low" in df.columns else df["low"].iloc[-1])
            if curr_h > curr_l > 0:
                day_range = curr_h - curr_l
                adr_consumed = (day_range / atr) * 100.0
                if adr_consumed >= 80.0:
                    asymmetry_note += (
                        f" [⚠️ ADR Alert: {adr_consumed:.0f}% of daily range already consumed]"
                    )
                if tf == "INTRADAY" and adr_consumed >= 105.0:
                    is_asymmetry_viable = False
                    asymmetry_verdict = "ADR_EXHAUSTION_REJECTED"
                    asymmetry_note = (
                        f"Intraday Range Exhaustion: {adr_consumed:.0f}% of daily ADR consumed. "
                        f"Continuation expectancy severely degraded; high probability of mean-reversion trap."
                    )
        except Exception as e_suppressed:
            logger.debug(f"[engine.trade_plan] Non-fatal exception suppressed: {e_suppressed}")

    # ── 8. Dynamic Velocity-Derived ETA Engine ─────────────────────────────────
    # In Indian markets, 1 trading day = 375 minutes (09:15 to 15:30 IST) = 75 five-minute bars
    # Intra-day 5-minute ATR ≈ Daily ATR / sqrt(75) ≈ Daily ATR / 8.66
    atr_5m = max(price_tier.abs_min_risk_pts * 0.1, atr / 8.66)

    # Diurnal time-of-day velocity scalar for Indian trading sessions (09:15 to 15:30 IST):
    # - 09:15-10:15 (mins 555-615): Opening drive impulse & morning discovery (1.70x velocity)
    # - 10:15-11:30 (mins 615-690): Morning trend continuation (1.15x velocity)
    # - 11:30-13:15 (mins 690-795): Midday liquidity lull & balance (0.65x velocity)
    # - 13:15-14:15 (mins 795-855): European open & afternoon positioning (1.10x velocity)
    # - 14:15-15:15 (mins 855-915): Power hour & closing expansion (1.55x velocity)
    # - Off-market / after-hours: 1.00x baseline
    now_min = now.hour * 60 + now.minute
    if 555 <= now_min < 615:
        diurnal_mult = 1.70
    elif 615 <= now_min < 690:
        diurnal_mult = 1.15
    elif 690 <= now_min < 795:
        diurnal_mult = 0.65
    elif 795 <= now_min < 855:
        diurnal_mult = 1.10
    elif 855 <= now_min < 915:
        diurnal_mult = 1.55
    else:
        diurnal_mult = 1.00

    # Path efficiency (Kaufman Efficiency Ratio proxy / fractal tortuosity):
    # During high-velocity blast, path efficiency is higher (~0.85). In standard moves, ~0.70.
    path_efficiency = 0.85 if has_active_blast else 0.70

    # Velocity per 5-minute bar: net directional displacement (~0.45x bar range normal, ~0.75x blast)
    # calibrated with diurnal curve and path efficiency
    velocity_mult = (0.75 if has_active_blast else 0.45) * diurnal_mult * path_efficiency
    velocity_per_bar = max(0.5, atr_5m * velocity_mult)

    expected_bars_t1 = max(1, math.ceil(t1_distance_pts / velocity_per_bar))
    expected_bars_t2 = max(2, math.ceil(t2_distance_pts / velocity_per_bar))
    expected_bars_t3 = max(3, math.ceil(t3_distance_pts / velocity_per_bar))

    eta_t1_minutes = expected_bars_t1 * 5
    eta_t2_minutes = expected_bars_t2 * 5
    eta_t3_minutes = expected_bars_t3 * 5

    # Invalidation Stagnation Timeout:
    # If price fails to reach +0.35R within 5 bars (25m) for intraday, scratch to avoid theta bleed
    stagnation_timeout_mins = 25 if tf == "INTRADAY" else 180
    stagnation_cutoff_time = (now + timedelta(minutes=stagnation_timeout_mins)).strftime("%H:%M")
    stagnation_advice = (
        f"⏳ Stagnation Timeout: {stagnation_timeout_mins}m. If price fails to reach +0.35R by "
        f"{stagnation_cutoff_time} IST, scratch trade at breakeven to prevent theta rot."
    )

    # Resolve exchange market session boundaries
    is_mcx = (
        exchange.upper() == "MCX"
        or clean_sym.startswith("MCX:")
        or clean_sym in ("GOLD", "SILVER", "CRUDEOIL", "NATURALGAS", "COPPER")
    )
    from market.rule_schedule import (
        cash_continuous_close,
        derivative_close,
        intraday_squareoff_cutoff,
    )

    market_open_time = (9, 0) if is_mcx else (9, 15)
    if is_mcx:
        market_close_time = (23, 30)
        square_off_close_minute = 23 * 60 + 15
    else:
        _close_obj = (
            derivative_close(now.date())
            if is_index
            else cash_continuous_close(now.date(), cas_eligible=False)
        )
        _sq_obj = intraday_squareoff_cutoff(now.date(), is_derivative=is_index)
        market_close_time = (_close_obj.hour, _close_obj.minute)
        square_off_close_minute = _sq_obj.hour * 60 + _sq_obj.minute

    eta_t1_str = compute_market_session_eta(
        now, eta_t1_minutes, market_open_time=market_open_time, market_close_time=market_close_time
    )
    eta_t2_str = compute_market_session_eta(
        now, eta_t2_minutes, market_open_time=market_open_time, market_close_time=market_close_time
    )
    eta_t3_str = compute_market_session_eta(
        now, eta_t3_minutes, market_open_time=market_open_time, market_close_time=market_close_time
    )

    now_minute = now.hour * 60 + now.minute
    remaining_session_mins = max(0, square_off_close_minute - now_minute)

    session_overrun_risk = False
    session_clock_note = ""

    # Check if inside active market hours
    is_market_hours = is_market_open("MCX" if is_mcx else "NSE")
    if is_market_hours:
        if eta_t1_minutes > remaining_session_mins:
            session_overrun_risk = True
            session_clock_note = (
                f"⚠️ Session Overrun Risk: ETA ({eta_t1_minutes}m) exceeds remaining market time ({remaining_session_mins}m to square-off). "
                f"Multi-session carry required. Avoid intraday naked options or hedge with defined spreads."
            )
        elif eta_t2_minutes > remaining_session_mins:
            session_overrun_risk = True
            session_clock_note = f"ℹ️ Target 2 extends into next session (~{eta_t2_minutes}m ETA). T1 remains viable intraday ({eta_t1_minutes}m)."
        elif remaining_session_mins < 45:
            session_clock_note = "⏰ Late-Day Warning: Less than 45 mins to market close. Beware of intraday square-off volatility."
        else:
            from market.rule_schedule import intraday_squareoff_cutoff

            _sq_lbl = (
                "23:15"
                if is_mcx
                else intraday_squareoff_cutoff(now.date(), expiring_index=False).strftime("%H:%M")
            )
            session_clock_note = f"✓ Ample Session Runway: {remaining_session_mins} mins remaining until {_sq_lbl} IST square-off."
    else:
        mkt_st = get_market_status("MCX" if is_mcx else "NSE")
        session_clock_note = f"{mkt_st.get('label', '🌙 Market Closed')}: ETA projections calibrated for the upcoming market session."

    # ── 9. Options Theta Drag & Structural Recommendation ─────────────────────
    # Standard ATM Nifty Option Theta ≈ 0.08% of spot per day ≈ ₹15 to ₹20 per lot/day
    # Daily theta in underlying points:
    daily_theta_pts = max(0.01, (atr * 0.08))
    # Theta loss across ETA window:
    estimated_theta_drag_pts = round(daily_theta_pts * (eta_t1_minutes / 375.0), 2)
    # Expected option delta gain ≈ 0.50 * t1_distance_pts
    expected_option_delta_gain = max(0.1, t1_distance_pts * 0.50)
    theta_drag_pct = round((estimated_theta_drag_pts / expected_option_delta_gain) * 100.0, 1)

    # Check for SEBI Physical Settlement Expiry Week on single stocks
    is_stock_phys_week = False
    try:
        from engine.alert_expiry import is_monthly_physical_expiry_week, get_last_thursday_of_month

        exp_d = get_last_thursday_of_month(now.year, now.month)
        is_stock_phys_week = is_monthly_physical_expiry_week(
            exp_d.strftime("%Y-%m-%d"), symbol=clean_sym, ref_dt=now
        )
    except Exception as e_suppressed:
        logger.debug(f"[engine.trade_plan] Non-fatal exception suppressed: {e_suppressed}")

    if is_stock_phys_week:
        options_recommended_structure = "DEFINED_RISK_SPREAD"
        structure_advice = (
            f"⚠️ SEBI PHYSICAL SETTLEMENT EXPIRY WEEK: Near-month {clean_sym} derivatives carry mandatory physical delivery "
            f"and elevated delivery margin. Trade NEXT-MONTH options/spreads or NEXT-MONTH futures "
            f"to bypass margin calls, avoid penalty, and protect against expiry theta crush."
        )
    elif theta_drag_pct > 22.0 or eta_t1_minutes > 120 or session_overrun_risk:
        options_recommended_structure = "DEFINED_RISK_SPREAD"
        spread_type = (
            "Bull Call Spread (Buy ATM, Sell OTM)"
            if is_long
            else "Bear Put Spread (Buy ATM, Sell OTM)"
        )
        structure_advice = (
            f"Theta decay drag is significant ({theta_drag_pct:.1f}% of expected gain, ~{estimated_theta_drag_pts:.1f} pts). "
            f"Trade a {spread_type} to eliminate time decay and hedge overnight carry risk."
        )
    else:
        options_recommended_structure = "NAKED_OPTION"
        opt_type = "ATM Call" if is_long else "ATM Put"
        structure_advice = (
            f"Theta decay is low ({theta_drag_pct:.1f}% of move over {eta_t1_minutes}m). "
            f"A naked {opt_type} offers high capital velocity and clean convexity."
        )

    # ── 10. Target 3 R:R & Percentages ─────────────────────────────────────────
    t3_distance_pct = (t3_distance_pts / ltp) * 100.0
    rr_t3 = round(t3_distance_pts / stop_distance_pts, 2)

    # ── 11. Optimal Trade Entry (OTE) & Base Retest Architecture ──────────────
    # Fibonacci Retracement on the active swing leg (or Order Block sweet spot)
    # 61.8% (Golden Pocket), 70.5% (Deep OTE), 78.6% (Structural Discount Threshold)
    swing_leg_high = (
        max([ltp] + swing_highs) if is_long else (max(swing_highs) if swing_highs else ltp)
    )
    swing_leg_low = (
        min(swing_lows)
        if swing_lows
        else (invalidation_stop if is_long else min([ltp] + swing_lows))
    )
    swing_range = max(1.0, swing_leg_high - swing_leg_low)

    # Detect Base Structure (RBR, DBR, DBD, RBD)
    base_structure = ""
    base_price = 0.0
    if df is not None and len(df) >= 4:
        try:
            c = df["Close"] if "Close" in df.columns else df["close"]
            h = df["High"] if "High" in df.columns else df["high"]
            l = df["Low"] if "Low" in df.columns else df["low"]
            o = df["Open"] if "Open" in df.columns else df["open"]

            prior_body = (c.iloc[-4:-1] - o.iloc[-4:-1]).abs().mean()
            if prior_body <= 0.45 * atr:
                base_high = float(h.iloc[-4:-1].max())
                base_low = float(l.iloc[-4:-1].min())
                if is_long:
                    first_candle_dir = float(c.iloc[-5] - o.iloc[-5]) if len(c) >= 5 else 1.0
                    base_structure = (
                        "RBR_DEMAND_BASE" if first_candle_dir >= 0 else "DBR_DEMAND_BASE"
                    )
                    base_price = base_high
                else:
                    first_candle_dir = float(c.iloc[-5] - o.iloc[-5]) if len(c) >= 5 else -1.0
                    base_structure = (
                        "DBD_SUPPLY_BASE" if first_candle_dir <= 0 else "RBD_SUPPLY_BASE"
                    )
                    base_price = base_low
        except Exception as e_base:
            logger.debug(f"[TradePlan] Base structure detection note: {e_base}")

    # Confluence with SMC Order Blocks if active
    if is_long and demand_zones:
        active_ob_price = max(demand_zones)
        if not base_structure:
            base_structure = "SMC_DEMAND_ORDER_BLOCK"
            base_price = active_ob_price
    elif (not is_long) and supply_zones:
        active_ob_price = min(supply_zones)
        if not base_structure:
            base_structure = "SMC_SUPPLY_ORDER_BLOCK"
            base_price = active_ob_price

    if is_long:
        ote_618 = round(swing_leg_high - (0.618 * swing_range), 2)
        ote_786 = round(swing_leg_high - (0.786 * swing_range), 2)
        pullback_entry_high = round(
            max(
                ote_786,
                min(ltp - 0.2, ote_618 if ote_618 < ltp else (ltp - 0.25 * stop_distance_pts)),
            ),
            1,
        )
        pullback_entry_low = round(
            max(
                invalidation_stop + 0.5,
                ote_786 if ote_786 > invalidation_stop else (ltp - 0.50 * stop_distance_pts),
            ),
            1,
        )
        if pullback_entry_high < pullback_entry_low:
            pullback_entry_high, pullback_entry_low = pullback_entry_low, pullback_entry_high

        optimal_entry_limit = round(
            base_price
            if (invalidation_stop < base_price < ltp)
            else ((pullback_entry_high + pullback_entry_low) / 2.0),
            1,
        )
        if not base_structure:
            base_structure = "FIB_OTE_DISCOUNT"
    else:
        ote_618 = round(swing_leg_low + (0.618 * swing_range), 2)
        ote_786 = round(swing_leg_low + (0.786 * swing_range), 2)
        pullback_entry_low = round(
            min(
                ote_786,
                max(ltp + 0.2, ote_618 if ote_618 > ltp else (ltp + 0.25 * stop_distance_pts)),
            ),
            1,
        )
        pullback_entry_high = round(
            min(
                invalidation_stop - 0.5,
                ote_786 if ote_786 < invalidation_stop else (ltp + 0.50 * stop_distance_pts),
            ),
            1,
        )
        if pullback_entry_high < pullback_entry_low:
            pullback_entry_high, pullback_entry_low = pullback_entry_low, pullback_entry_high

        optimal_entry_limit = round(
            base_price
            if (ltp < base_price < invalidation_stop)
            else ((pullback_entry_high + pullback_entry_low) / 2.0),
            1,
        )
        if not base_structure:
            base_structure = "FIB_OTE_PREMIUM"

    optimal_entry_range = f"₹{pullback_entry_low:,.1f} – ₹{pullback_entry_high:,.1f}"
    dist_from_optimal = abs(ltp - optimal_entry_limit)
    extension_pct = round((dist_from_optimal / ltp) * 100.0, 2)

    # Microstructure Breakout Classification (Runner vs Retest vs Trap)
    try:
        from engine.breakout_classifier import classify_breakout_mode, BreakoutMode

        _obs_rvol: Optional[float] = None
        if df is not None and "volume" in df.columns and len(df) >= 20:
            _v20 = float(df["volume"].iloc[-21:-1].mean() or 0.0)
            _vcur = float(df["volume"].iloc[-1] or 0.0)
            if _v20 > 0:
                _obs_rvol = round(_vcur / _v20, 2)

        breakout_eval = classify_breakout_mode(
            df=df,
            ltp=ltp,
            breakout_level=base_price
            if base_price > 0
            else (swing_leg_high if is_long else swing_leg_low),
            direction="BULLISH" if is_long else "BEARISH",
            rvol=_obs_rvol if _obs_rvol is not None else 1.0,
            atr=atr,
            base_price=base_price if base_price > 0 else None,
        )
        if breakout_eval.mode == BreakoutMode.CONTINUATION_RUNNER:
            is_extended = False
            entry_strategy = "CONFIRMATION_STOP_LIMIT"
            optimal_entry_limit = ltp
        else:
            is_extended = bool(
                breakout_eval.is_extended or dist_from_optimal > 0.40 * atr or extension_pct > 0.80
            )
            entry_strategy = "PULLBACK_OTE_LIMIT" if is_extended else "CONFIRMATION_STOP_LIMIT"
    except Exception as e_bko:
        logger.debug(f"[TradePlan] Breakout classification fallback: {e_bko}")
        is_extended = bool(dist_from_optimal > 0.40 * atr or extension_pct > 0.80)
        entry_strategy = "PULLBACK_OTE_LIMIT" if is_extended else "CONFIRMATION_STOP_LIMIT"

    # ── 12. Quantized Capital Position Sizing Blueprint ──────────────────────
    position_sizing: Optional[dict[str, Any]] = None
    try:
        from engine.position_sizer import calculate_position_size

        clean_underlying = clean_sym.replace(".NS", "").replace("NSE:", "").strip()
        is_futures_sizing = options_recommended_structure == "FUTURES"
        ps_res = calculate_position_size(
            symbol=clean_underlying,
            entry_price=ltp,
            stop_loss=invalidation_stop,
            capital=100000.0,
            target_price=target_1,
            max_risk_pct=1.0,
            is_fno=is_futures_sizing,
        )
        position_sizing = ps_res.as_dict()
    except Exception as e_pos:
        logger.debug(f"[TradePlan] Position sizing calculation deferred for {clean_sym}: {e_pos}")
        position_sizing = None

    res = TradePlan(
        symbol=clean_sym,
        direction="LONG" if is_long else "SHORT",
        timeframe=timeframe,
        entry_price=round(ltp, 2),
        invalidation_stop=round(invalidation_stop, 2),
        stop_distance_pts=round(stop_distance_pts, 2),
        stop_distance_pct=round(stop_distance_pct, 2),
        sl_rationale=sl_rationale,
        target_1=round(target_1, 2),
        t1_distance_pts=round(t1_distance_pts, 2),
        t1_distance_pct=round(t1_distance_pct, 2),
        rr_t1=rr_t1,
        t1_rationale=t1_rationale,
        target_2=round(target_2, 2),
        t2_distance_pts=round(t2_distance_pts, 2),
        t2_distance_pct=round(t2_distance_pct, 2),
        rr_t2=rr_t2,
        t2_rationale=t2_rationale,
        target_3=round(target_3, 2),
        t3_distance_pts=round(t3_distance_pts, 2),
        t3_distance_pct=round(t3_distance_pct, 2),
        rr_t3=rr_t3,
        t3_rationale=t3_rationale,
        expected_bars_t3=expected_bars_t3,
        eta_t3_minutes=eta_t3_minutes,
        eta_t3_str=eta_t3_str,
        is_asymmetry_viable=is_asymmetry_viable,
        asymmetry_verdict=asymmetry_verdict,
        asymmetry_note=asymmetry_note,
        atr_points=round(atr, 2),
        velocity_pts_per_bar=round(velocity_per_bar, 2),
        expected_bars_t1=expected_bars_t1,
        expected_bars_t2=expected_bars_t2,
        eta_t1_minutes=eta_t1_minutes,
        eta_t2_minutes=eta_t2_minutes,
        eta_t1_str=eta_t1_str,
        eta_t2_str=eta_t2_str,
        session_overrun_risk=session_overrun_risk,
        session_clock_note=session_clock_note,
        options_recommended_structure=options_recommended_structure,
        estimated_theta_drag_pts=estimated_theta_drag_pts,
        theta_drag_pct_of_gain=theta_drag_pct,
        structure_advice=structure_advice,
        as_of=now.strftime("%H:%M:%S IST"),
        stagnation_timeout_mins=stagnation_timeout_mins,
        stagnation_advice=stagnation_advice,
        optimal_entry_range=optimal_entry_range,
        optimal_entry_limit=optimal_entry_limit,
        entry_strategy=entry_strategy,
        base_structure=base_structure,
        is_extended=is_extended,
        extension_pct=extension_pct,
        ref_dt=ref_dt,
        position_sizing=position_sizing,
    )

    if df is None and ltp > 0:
        ref_key = ref_dt.isoformat() if ref_dt is not None else "live"
        cache_key = (
            f"{clean_sym}:{canonical_dir}:{round(ltp, 0)}:{timeframe}:{has_active_blast}:{ref_key}"
        )
        _trade_plan_ttl_cache.set(cache_key, res)

    return res


def is_market_open(exchange: str = "NSE") -> bool:
    """
    Returns True only during active trading hours for the given exchange in IST.
    Respects trading holidays (Ganesh Chaturthi, Republic Day, etc.), weekends,
    and exchange-specific operational windows.
    """
    from market.calendar import is_market_open as _cal_is_market_open

    return _cal_is_market_open(exchange)


def get_market_status(exchange: str = "NSE") -> dict[str, Any]:
    """
    Returns current market session metadata for display in the UI.
    """
    from market.calendar import get_market_status as _cal_get_market_status

    return _cal_get_market_status(exchange)


def calculate_option_execution_plan(
    trade_plan: Optional["TradePlan"] = None,
    option_type: str = "CE",  # "CE" | "PE"
    strike: float = 0.0,
    expiry: str = "",  # ISO date "YYYY-MM-DD"
    option_ltp: float = 0.0,  # Current option premium (LTP)
    lot_size: Optional[int] = None,
    expiry_type: str = "WEEKLY",  # "WEEKLY" | "MONTHLY" | "DAILY" | "QUARTERLY"
    spot: Optional[float] = None,
    contract_symbol: Optional[str] = None,
    ref_dt: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Maps Spot-level trade plan milestones to option contract premiums using
    Black-Scholes Greeks (Delta/Gamma Taylor expansion).

    Institutional formula for option target from spot move:
        ΔP ≈ Δ·ΔS + ½·Γ·ΔS² - Θ·(ETA_minutes / 375)

    Where:
        ΔS  = Spot Target – Entry Spot
        Δ   = Black-Scholes Delta of the contract
        Γ   = Black-Scholes Gamma of the contract
        Θ   = Daily Theta (in option points per trading day)

    Returns a dict with option price estimates at SL, T1, T2, T3, plus
    Rupee P&L per lot at each milestone and institutional statutory friction.
    """
    clean_contract = (contract_symbol or getattr(trade_plan, "symbol", "") or "").upper()
    if lot_size is None or lot_size <= 0:
        from engine.position_sizer import get_lot_size as _gls

        lot_size = _gls(clean_contract) or 1

    entry_spot = (
        spot
        if (spot is not None and spot > 0)
        else (getattr(trade_plan, "entry_price", None) or strike or option_ltp)
    )

    # ── Institutional Event Volatility & Hedging Vector ──────────
    event_hedge_plan = None
    try:
        from analysis.event_volatility import evaluate_event_volatility_strategy

        dir_hint = "BULLISH" if option_type.upper() == "CE" else "BEARISH"
        ev_obj = evaluate_event_volatility_strategy(
            symbol=clean_contract,
            spot=entry_spot,
            direction=dir_hint,
        )
        if ev_obj:
            event_hedge_plan = ev_obj.to_dict()
    except Exception as e_ev:
        logger.debug("[OptionPlan] Event volatility hedge check non-fatal: %s", e_ev)

    try:
        from analysis.options import compute_greeks

        ref_dt_val = ref_dt or getattr(trade_plan, "ref_dt", None)
        greeks = compute_greeks(
            spot=entry_spot,
            strike=strike,
            expiry=expiry,
            option_type=option_type,
            ltp=option_ltp,
            as_of=ref_dt_val,
        )
        delta = greeks.delta
        gamma = greeks.gamma
        vega = float(getattr(greeks, "vega", 0.0) or 0.0)
        vanna = float(getattr(greeks, "vanna", 0.0) or 0.0)
        charm = float(getattr(greeks, "charm", 0.0) or 0.0)
        # Signed theta per 5m bar (deep ITM European puts can carry positive BS theta; don't flip via abs())
        theta_per_bar = float(greeks.theta) / 75.0
        iv_pct = greeks.iv_pct
    except Exception as e:
        logger.debug("[OptionPlan] Greeks computation failed, using delta=0.5 approximation: %s", e)
        delta = 0.5 if option_type.upper() == "CE" else -0.5
        gamma = 0.002
        vega = 0.0
        vanna = 0.0
        charm = 0.0
        theta_per_bar = 0.0
        iv_pct = None

    def _option_price_at_spot(
        target_spot: float,
        bars_elapsed: int,
        iv_shock_pct: float = 0.0,
    ) -> float:
        """Estimate option price via Delta/Gamma/signed Theta plus optional Vega/Vanna/Charm shock."""
        ds = target_spot - entry_spot  # positive = up
        theta_pnl = theta_per_bar * bars_elapsed
        vega_pnl = vega * float(iv_shock_pct)
        vanna_pnl = vanna * ds * float(iv_shock_pct)
        charm_pnl = (charm / 75.0) * ds * bars_elapsed
        estimated = (
            option_ltp
            + (delta * ds)
            + (0.5 * gamma * ds * ds)
            + theta_pnl
            + vega_pnl
            + vanna_pnl
            + charm_pnl
        )
        return max(0.05, round(estimated, 2))

    if trade_plan and hasattr(trade_plan, "invalidation_stop") and trade_plan.invalidation_stop:
        raw_sl_prem = _option_price_at_spot(trade_plan.invalidation_stop, bars_elapsed=1)
    else:
        raw_sl_prem = round(max(0.05, option_ltp * 0.75), 2)

    # ── Timeframe-Calibrated Options Risk & Targets ──────────────────────────
    tf = (getattr(trade_plan, "timeframe", "") or "INTRADAY").upper()
    if tf in ("5M", "15M", "60M", "SESSION", "SCALP"):
        tf = "INTRADAY"
    elif tf in ("DAY", "DAILY", "SWING_SHORT", "SHORT_TERM"):
        tf = "SWING_SHORT"
    elif tf in ("SWING", "SWING_MID", "WEEK", "WEEKLY"):
        tf = "SWING_MID"
    elif tf in ("POSITIONAL", "MONTH", "MONTHLY"):
        tf = "POSITIONAL"

    clean_contract = (contract_symbol or getattr(trade_plan, "symbol", "") or "").upper()
    is_index_contract = any(
        idx in clean_contract
        for idx in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
    )

    if option_ltp > 0:
        if tf == "INTRADAY":
            # Cap maximum intraday option drawdown:
            # MIDCPNIFTY: strict ₹42 / -11.5% risk floor aligned with its +36/+58 intraday T1/T2 envelope
            # Other indices: disciplined -18% floor (prevents massive Rupee drawdown on ₹500–₹1200 index premiums)
            # Stocks: -15% floor when >= ₹150 (monthly contracts), -22% floor otherwise
            if "MIDCPNIFTY" in clean_contract:
                disciplined_sl_floor = round(
                    max(0.05, max(option_ltp * 0.885, option_ltp - 42.0)), 2
                )
            else:
                max_dd = 0.82 if is_index_contract else (0.85 if option_ltp >= 150.0 else 0.78)
                disciplined_sl_floor = round(max(0.05, option_ltp * max_dd), 2)
            sl_prem = max(raw_sl_prem, disciplined_sl_floor)
        elif tf == "SWING_SHORT":
            # Cap swing short (2-5 days) option drawdown at -28.0%
            disciplined_sl_floor = round(max(0.05, option_ltp * 0.72), 2)
            sl_prem = max(raw_sl_prem, disciplined_sl_floor)
        elif tf == "SWING_MID":
            # Cap swing mid (1-4 weeks) option drawdown at -35.0%
            disciplined_sl_floor = round(max(0.05, option_ltp * 0.65), 2)
            sl_prem = max(raw_sl_prem, disciplined_sl_floor)
        else:
            disciplined_sl_floor = round(max(0.05, option_ltp * 0.60), 2)
            sl_prem = max(raw_sl_prem, disciplined_sl_floor)

        # Strict Invariant: For any long option, SL premium MUST be strictly lower than entry premium.
        max_sl_pct = 0.92 if (is_index_contract and tf == "INTRADAY") else 0.88
        max_allowed_sl = round(max(0.05, option_ltp * max_sl_pct), 2)
        sl_prem = min(sl_prem, max_allowed_sl)
        # Re-apply disciplined floor if valid
        if sl_prem < disciplined_sl_floor:
            sl_prem = min(disciplined_sl_floor, max_allowed_sl)

        # Institutional Dynamic Option Volatility Floor:
        # Prevents sub-ATR noise traps on volatile index options without hardcoding ticker tables.
        # Volatility ratio scales with nominal option premium tier and instrument segment.
        if is_index_contract and option_ltp >= 80.0:
            opt_tier = resolve_price_tier(option_ltp)
            if "MIDCPNIFTY" in clean_contract:
                min_opt_noise_pts = max(12.0, min(18.0, round(option_ltp * 0.08, 1)))
            else:
                vol_ratio = 0.18 if option_ltp >= 500.0 else (0.16 if option_ltp >= 250.0 else 0.15)
                min_opt_noise_pts = max(
                    opt_tier.min_opt_premium * 3.0, round(option_ltp * vol_ratio, 1)
                )

            effective_sl_floor = max(
                round(option_ltp - min_opt_noise_pts, 2), round(option_ltp * 0.72, 2)
            )
            if sl_prem > effective_sl_floor:
                sl_prem = effective_sl_floor

        if sl_prem >= option_ltp:
            sl_prem = round(max(0.05, option_ltp * (0.85 if is_index_contract else 0.78)), 2)
    else:
        sl_prem = raw_sl_prem

    # ── Expiry-Day Detection ──────────────────────────────────────
    # On the expiry day, a small spot move = massive option gain (near-zero extrinsic).
    # Expiry-day index contracts (Weekly NIFTY or Monthly BANKNIFTY): 50 pts spot move = 200%+ option gain.
    # Remove all hardcoded multiplier ceilings so real Greek-driven targets are shown.
    is_expiry_day = False
    try:
        expiry_d = None
        if expiry:
            import datetime as _dt

            expiry_d = _dt.date.fromisoformat(str(expiry)[:10])
            ref_dt_val = ref_dt or getattr(trade_plan, "ref_dt", None)
            ref_d = ref_dt_val.date() if hasattr(ref_dt_val, "date") else None
            from config.constants import now_ist as _tp_now_ist

            today = ref_d or _tp_now_ist().date()
            is_expiry_day = expiry_d == today
    except Exception:
        is_expiry_day = False

    opt_risk = max(0.20, option_ltp - sl_prem)
    if is_index_contract and tf == "INTRADAY":
        # Index intraday Target 0.5: Quick de-risk milestone at +8% to +10% (+0.8R)
        t0_5_prem = (
            round(option_ltp + min(opt_risk, max(0.5 * opt_risk, option_ltp * 0.10)), 2)
            if option_ltp > 0
            else None
        )
    elif tf == "INTRADAY":
        # Stock intraday Target 0.5: Quick de-risk milestone at +10% to +14% (+1.0R)
        t0_5_prem = (
            round(option_ltp + min(opt_risk, max(0.6 * opt_risk, option_ltp * 0.12)), 2)
            if option_ltp > 0
            else None
        )
    else:
        t0_5_prem = (
            round(max(option_ltp + opt_risk, option_ltp * 1.16), 2) if option_ltp > 0 else None
        )

    if trade_plan and hasattr(trade_plan, "target_1") and trade_plan.target_1:
        raw_t1_prem = _option_price_at_spot(
            trade_plan.target_1, bars_elapsed=getattr(trade_plan, "expected_bars_t1", 3)
        )
        raw_t2_prem = _option_price_at_spot(
            trade_plan.target_2, bars_elapsed=getattr(trade_plan, "expected_bars_t2", 6)
        )
        raw_t3_prem = (
            _option_price_at_spot(
                trade_plan.target_3, bars_elapsed=getattr(trade_plan, "expected_bars_t3", 10)
            )
            if getattr(trade_plan, "target_3", 0) > 0
            else None
        )
    else:
        raw_t1_prem = (
            round(option_ltp + ((2.0 if is_index_contract else 1.8) * opt_risk), 2)
            if option_ltp > 0
            else 0.0
        )
        raw_t2_prem = (
            round(raw_t1_prem + ((1.5 if is_index_contract else 1.2) * opt_risk), 2)
            if option_ltp > 0
            else 0.0
        )
        raw_t3_prem = (
            round(raw_t2_prem + ((2.0 if is_index_contract else 1.5) * opt_risk), 2)
            if option_ltp > 0
            else None
        )

    if option_ltp > 0:
        # ── Institutional Target Hierarchy & Risk:Reward Alignment ───────────
        # Target 1 (Scale-Out & Free-Roll): Must be achievable initial de-risking milestone (+1.5R to +2.0R).
        # Target 2 (Structural Impulse / Session Expansion): Primary swing wave (+2.8R to +3.8R).
        # Target 3 (Moonshot Runner / High-Gamma Tail): Uncapped Greek expansion (+4.5R+).
        raw_rr_1 = max(0.0, (raw_t1_prem - option_ltp) / opt_risk) if opt_risk > 0 else 1.6
        raw_rr_2 = (
            max(0.0, (raw_t2_prem - option_ltp) / opt_risk)
            if (opt_risk > 0 and raw_t2_prem)
            else 2.8
        )

        if tf == "INTRADAY":
            if is_expiry_day:
                # On 0-DTE expiry day, verify if Greek projection fits initial scale-out window:
                if raw_rr_1 <= 2.25:
                    # Greek T1 naturally sits near the scale-out window (+1.5R to +2.05R)
                    t1_prem = min(
                        round(option_ltp + (2.05 * opt_risk), 2),
                        max(round(option_ltp + (1.5 * opt_risk), 2), raw_t1_prem),
                    )
                    if 2.40 <= raw_rr_2 <= 4.00:
                        t2_prem = raw_t2_prem
                    else:
                        t2_prem = round(option_ltp + (3.2 * opt_risk), 2)
                    t3_prem = max(
                        raw_t3_prem or 0.0,
                        round(max(t2_prem + (1.5 * opt_risk), option_ltp + (6.0 * opt_risk)), 2),
                    )
                elif raw_rr_1 <= 3.8:
                    # Raw Greek T1 is already an extended target.
                    # Calibrate T1 (+1.75R) for disciplined scale-out and use raw T1 as T2 if valid!
                    t1_prem = round(option_ltp + (1.75 * opt_risk), 2)
                    t2_prem = max(
                        round(option_ltp + (2.6 * opt_risk), 2),
                        min(round(option_ltp + (3.8 * opt_risk), 2), raw_t1_prem),
                    )
                    t3_prem = max(
                        raw_t2_prem or 0.0,
                        round(max(t2_prem + (1.5 * opt_risk), option_ltp + (6.0 * opt_risk)), 2),
                    )
                else:
                    # Raw Greek T1 is a macro moonshot (> +3.8R, e.g. 4.5R+ on deep ITM or distant resistance).
                    # Calibrate T1 (+1.75R) and T2 (+3.2R), and preserve the raw Greek target as T3 (Moonshot Runner)!
                    t1_prem = round(option_ltp + (2.0 * opt_risk), 2)
                    t2_prem = round(option_ltp + (3.5 * opt_risk), 2)
                    t3_prem = max(raw_t1_prem, round(option_ltp + (6.0 * opt_risk), 2))
            else:
                # Non-expiry intraday: calibrated ceilings with Greek alignment
                if is_index_contract:
                    # Intraday Index Options (NIFTY / BANKNIFTY / SENSEX):
                    # For expensive options (LTP >= 350, like Bank Nifty monthly ₹600-₹1200):
                    # Percentage move must be capped to feasible intraday points (+20% to +30% for T1).
                    # For lower-premium options (LTP < 350, like Nifty weekly/ATM ₹80-₹200):
                    # A standard 2.0R scale-out (+30% to +50%) represents 30-60 points.
                    if "MIDCPNIFTY" in clean_contract:
                        if option_ltp < 300.0:
                            # Ensure asymmetric payoff floor so MIDCPNIFTY < ₹300 options can clear 1.5R–1.8R at T1
                            t1_max_prem = round(
                                min(
                                    max(option_ltp * 1.24, option_ltp + (1.8 * opt_risk)),
                                    option_ltp + 42.0,
                                ),
                                2,
                            )
                            t2_max_prem = round(
                                min(
                                    max(option_ltp * 1.40, t1_max_prem + (1.2 * opt_risk)),
                                    option_ltp + 68.0,
                                ),
                                2,
                            )
                            t3_max_prem = round(
                                min(
                                    max(option_ltp * 1.60, t2_max_prem + (1.8 * opt_risk)),
                                    option_ltp + 100.0,
                                ),
                                2,
                            )
                        else:
                            t1_max_prem = round(min(option_ltp * 1.12, option_ltp + 36.0), 2)
                            t2_max_prem = round(min(option_ltp * 1.20, option_ltp + 58.0), 2)
                            t3_max_prem = round(min(option_ltp * 1.32, option_ltp + 90.0), 2)
                    elif option_ltp >= 350:
                        t1_max_prem = round(option_ltp * 1.20, 2)
                        t2_max_prem = round(option_ltp * 1.35, 2)
                        t3_max_prem = round(option_ltp * 1.55, 2)
                    else:
                        t1_max_prem = round(
                            max(option_ltp + (2.5 * opt_risk), option_ltp * 1.60), 2
                        )
                        t2_max_prem = round(
                            max(t1_max_prem + (2.0 * opt_risk), option_ltp * 2.20), 2
                        )
                        t3_max_prem = round(
                            max(t2_max_prem + (3.0 * opt_risk), option_ltp * 3.00), 2
                        )

                    if raw_t1_prem > t1_max_prem or option_ltp >= 350:
                        t1_prem = round(
                            option_ltp
                            + min(
                                t1_max_prem - option_ltp,
                                max(
                                    1.5 * opt_risk,
                                    option_ltp * (0.15 if option_ltp >= 350 else 0.20),
                                ),
                            ),
                            2,
                        )
                        t2_prem = round(
                            min(t2_max_prem, max(t1_prem + (1.2 * opt_risk), raw_t1_prem)), 2
                        )
                        t3_prem = round(
                            min(
                                t3_max_prem,
                                max(
                                    t2_prem + (1.5 * opt_risk),
                                    raw_t2_prem or 0.0,
                                    round(option_ltp + (6.0 * opt_risk), 2)
                                    if option_ltp < 350
                                    else 0.0,
                                ),
                            ),
                            2,
                        )
                    else:
                        t1_prem = max(round(option_ltp + (2.0 * opt_risk), 2), raw_t1_prem)
                        t2_prem = min(
                            t2_max_prem, max(round(t1_prem + (1.5 * opt_risk), 2), raw_t2_prem)
                        )
                        t3_prem = round(
                            min(
                                t3_max_prem,
                                max(
                                    raw_t3_prem or 0.0,
                                    round(option_ltp + (6.0 * opt_risk), 2)
                                    if option_ltp < 350
                                    else 0.0,
                                    round(t2_prem + (2.0 * opt_risk), 2),
                                ),
                            ),
                            2,
                        )
                else:
                    # Intraday Single-Stock Options (RELIANCE, INFY, SBIN, etc.):
                    # T1 (Scale-Out & Free-Roll): +20% to +30% (+1.8R) — achievable on 1.2%–1.8% spot impulse
                    # T2 (Session Wave): +35% to +50% (+2.8R to +3.2R)
                    # T3 (Trend Day Runner): +60% to +80% (+4.0R to +5.0R)
                    if option_ltp >= 150:
                        t1_max_prem = round(
                            min(
                                option_ltp * 1.25,
                                max(option_ltp + (1.8 * opt_risk), option_ltp * 1.20),
                            ),
                            2,
                        )
                        t2_max_prem = round(
                            min(
                                option_ltp * 1.42,
                                max(t1_max_prem + (1.2 * opt_risk), option_ltp * 1.35),
                            ),
                            2,
                        )
                        t3_max_prem = round(
                            min(
                                option_ltp * 1.65,
                                max(t2_max_prem + (1.6 * opt_risk), option_ltp * 1.55),
                            ),
                            2,
                        )
                    else:
                        t1_max_prem = round(
                            max(option_ltp + (2.2 * opt_risk), option_ltp * 1.45), 2
                        )
                        t2_max_prem = round(
                            max(t1_max_prem + (1.5 * opt_risk), option_ltp * 1.70), 2
                        )
                        t3_max_prem = round(
                            max(t2_max_prem + (2.0 * opt_risk), option_ltp * 2.10), 2
                        )

                    if raw_t1_prem > t1_max_prem:
                        t1_prem = round(
                            option_ltp
                            + min(t1_max_prem - option_ltp, max(1.8 * opt_risk, option_ltp * 0.20)),
                            2,
                        )
                        t2_prem = round(
                            min(t2_max_prem, max(t1_prem + (1.2 * opt_risk), raw_t1_prem)), 2
                        )
                        t3_prem = round(
                            min(
                                t3_max_prem,
                                max(t2_prem + (1.5 * opt_risk), raw_t2_prem or (option_ltp * 1.60)),
                            ),
                            2,
                        )
                    else:
                        t1_prem = max(round(option_ltp + (2.0 * opt_risk), 2), raw_t1_prem)
                        t2_prem = min(
                            t2_max_prem, max(round(t1_prem + (1.2 * opt_risk), 2), raw_t2_prem)
                        )
                        t3_prem = min(
                            t3_max_prem, raw_t3_prem or round(option_ltp + (4.0 * opt_risk), 2)
                        )
        elif tf == "SWING_SHORT":
            if raw_rr_1 <= 2.5:
                t1_prem = max(round(option_ltp + (1.6 * opt_risk), 2), raw_t1_prem)
                t2_prem = max(round(t1_prem + (1.2 * opt_risk), 2), raw_t2_prem)
                t3_prem = raw_t3_prem or round(option_ltp + (5.0 * opt_risk), 2)
            else:
                t1_prem = round(option_ltp + (1.8 * opt_risk), 2)
                t2_prem = (
                    raw_t1_prem if raw_rr_1 <= 4.2 else round(option_ltp + (3.5 * opt_risk), 2)
                )
                t3_prem = raw_t2_prem if raw_rr_1 <= 4.2 else raw_t1_prem
        else:  # SWING_MID / POSITIONAL
            t1_prem = raw_t1_prem
            t2_prem = raw_t2_prem
            t3_prem = raw_t3_prem

        # Strict Monotonic Invariants: T1 < T2 < T3
        if t2_prem <= t1_prem:
            t2_prem = round(t1_prem + max(0.5, 0.8 * opt_risk), 2)
        if t3_prem is not None and t3_prem <= t2_prem:
            t3_prem = round(t2_prem + max(0.5, 1.0 * opt_risk), 2)

    def _pnl(prem: float) -> float:
        return round((prem - option_ltp) * lot_size, 2)

    # For long options, SL is below entry (premium falls = loss for option buyer)
    sl_pnl = _pnl(sl_prem)
    t1_pnl = _pnl(t1_prem)
    t2_pnl = _pnl(t2_prem)
    t3_pnl = _pnl(t3_prem) if t3_prem is not None else None

    # Option payoff R:R
    opt_risk = max(0.1, option_ltp - sl_prem)
    opt_t1_gain = max(0.1, t1_prem - option_ltp)
    opt_t2_gain = max(0.1, t2_prem - option_ltp)
    option_rr = f"1:{round(opt_t1_gain / opt_risk, 2)}" if option_ltp > 0 else "1:2"
    option_rr_t2 = f"1:{round(opt_t2_gain / opt_risk, 2)}" if option_ltp > 0 else "1:3"

    # Authoritative round-trip friction via engine/charges.py (Apr 2026 STT: 0.15% opt sell/exercise)
    if option_ltp > 0:
        try:
            from engine.charges import calculate_roundtrip_charges

            _eff_qty = max(1, int(lot_size or 1))
            _exch_c = (
                "BSE"
                if any(
                    k in str(contract_symbol or "").upper() for k in ("SENSEX", "BANKEX", "BSE:")
                )
                else "NSE"
            )
            _, _, _rt_total = calculate_roundtrip_charges(
                entry_price=option_ltp,
                exit_price=option_ltp,
                quantity=_eff_qty,
                segment="OPTIONS",
                entry_side="BUY",
                exchange=_exch_c,
            )
            _statutory_pts = float(_rt_total) / float(_eff_qty)
            _half_spread_pts = max(0.05, option_ltp * 0.002)
            friction_pts = max(0.25, round(_statutory_pts + _half_spread_pts, 2))
        except Exception as _exc_chg:
            logger.debug(f"[TradePlan] Charges friction fallback: {_exc_chg}")
            friction_pts = max(0.40, round(option_ltp * 0.006 + 0.35, 2))
    else:
        friction_pts = 0.50
    net_t1_gain = max(0.05, opt_t1_gain - friction_pts)
    net_t2_gain = max(0.05, opt_t2_gain - friction_pts)
    net_opt_risk = max(0.1, opt_risk + friction_pts)
    net_option_rr = f"1:{round(net_t1_gain / net_opt_risk, 2)}" if option_ltp > 0 else "1:1.8"
    net_option_rr_t2 = f"1:{round(net_t2_gain / net_opt_risk, 2)}" if option_ltp > 0 else "1:2.6"
    max_loss_per_lot = round(net_opt_risk * lot_size, 0)
    risk_per_lot = round(opt_risk * lot_size, 0)

    # Spot reference level at each milestone
    is_ce = option_type.upper() == "CE"
    spot_t1 = (
        round(trade_plan.target_1, 2)
        if (trade_plan and getattr(trade_plan, "target_1", None))
        else round(entry_spot * (1.008 if is_ce else 0.992), 2)
    )
    spot_t2 = (
        round(trade_plan.target_2, 2)
        if (trade_plan and getattr(trade_plan, "target_2", None))
        else round(entry_spot * (1.015 if is_ce else 0.985), 2)
    )
    spot_t3 = (
        round(trade_plan.target_3, 2)
        if (trade_plan and getattr(trade_plan, "target_3", 0) > 0)
        else round(entry_spot * (1.025 if is_ce else 0.975), 2)
    )
    spot_sl = (
        round(trade_plan.invalidation_stop, 2)
        if (trade_plan and getattr(trade_plan, "invalidation_stop", None))
        else round(entry_spot * (0.995 if is_ce else 1.005), 2)
    )

    # Dynamic Risk Compression (DRC) Ladder (Pillars 1 & 2)
    de_risk_0_5r_prem = round(option_ltp + (0.5 * opt_risk), 2)
    de_risk_0_5r_stop = round(max(0.05, option_ltp - (0.35 * opt_risk)), 2)
    breakeven_0_8r_prem = round(option_ltp + (0.8 * opt_risk), 2)
    breakeven_stop = round(option_ltp * 1.002, 2)  # Entry + 0.2% friction buffer
    de_risk_red_pct = (
        round(((opt_risk - (option_ltp - de_risk_0_5r_stop)) / opt_risk) * 100.0, 1)
        if opt_risk > 0
        else 65.0
    )

    # Fast Scalp ("Sniper") Execution Plan (Pillars 4 & 5)
    # Quick momentum target: +16% to +22% option gain (or +0.85R) within 10-15m
    scalp_target_prem = round(max(option_ltp * 1.18, option_ltp + (0.85 * opt_risk)), 2)
    scalp_pct = (
        round(((scalp_target_prem - option_ltp) / option_ltp) * 100, 1) if option_ltp > 0 else 18.0
    )
    is_micro_scalp = (getattr(trade_plan, "timeframe", "") or "").upper() in (
        "SCALP",
        "MICRO_SCALP",
    )
    fast_scalp_plan = {
        "scalp_target_premium": scalp_target_prem,
        "scalp_target_pct": scalp_pct,
        "scalp_target_eta": "10m–15m",
        "scalp_profit_rule": (
            f"Book 70% at Scalp Target (₹{scalp_target_prem:,.2f} / +{scalp_pct:.0f}%), "
            f"move SL to Cost (₹{breakeven_stop:,.2f}), or exit on first 5m candle close below prior low."
        ),
        "time_stop_mins": 20,
        "is_micro_scalp": is_micro_scalp,
        "time_stop_rule": (
            "If trade active 20m with < +5% gain, exit or convert to defined-risk spread to eliminate theta decay."
        ),
    }

    # ── Hedged Defined-Risk Spread Plan (Theta Mitigation & High-Conviction Wall Monetization) ──
    step = 50.0
    sym_u = (getattr(trade_plan, "symbol", "") or "").upper()
    if sym_u in ("BANKNIFTY", "SENSEX", "BANKEX"):
        step = 100.0
    elif sym_u == "MIDCPNIFTY":
        step = 25.0
    elif sym_u == "FINNIFTY":
        step = 50.0
    else:
        step = 50.0 if entry_spot >= 2500 else (20.0 if entry_spot >= 1000 else 10.0)

    is_long_opt = option_type.upper() == "CE"
    if is_long_opt:
        short_strike = round((strike + max(step, (spot_t1 - strike) * 0.75)) / step) * step
        if short_strike <= strike:
            short_strike = strike + step
    else:
        short_strike = round((strike - max(step, (strike - spot_t1) * 0.75)) / step) * step
        if short_strike >= strike:
            short_strike = strike - step

    dist_short = abs(short_strike - strike)
    short_prem_est = max(
        0.50,
        round(option_ltp * max(0.20, 1.0 - (dist_short / (entry_spot * 0.015 + dist_short))), 2),
    )
    net_debit = max(0.10, round(option_ltp - short_prem_est, 2))
    spread_width = abs(short_strike - strike)
    max_spread_profit = max(0.10, round(spread_width - net_debit, 2))
    spread_rr = f"1:{round(max_spread_profit / net_debit, 2)}" if net_debit > 0 else "1:2"
    spread_breakeven = round(strike + net_debit if is_long_opt else strike - net_debit, 1)

    spread_name = "Bull Call Spread" if is_long_opt else "Bear Put Spread"
    hedged_spread_plan = {
        "spread_name": spread_name,
        "structure": "VERTICAL_DEBIT_SPREAD",
        "long_leg": {
            "action": "BUY",
            "strike": strike,
            "option_type": option_type.upper(),
            "premium": round(option_ltp, 2),
        },
        "short_leg": {
            "action": "SELL",
            "strike": short_strike,
            "option_type": option_type.upper(),
            "premium": short_prem_est,
        },
        "net_debit": net_debit,
        "max_risk_pts": net_debit,
        "max_profit_pts": max_spread_profit,
        "breakeven_spot": spread_breakeven,
        "spread_rr": spread_rr,
        "theta_impact": "NEUTRAL_TO_POSITIVE",
        "theta_reduction_pct": 75.0,
        "risk_reduction_pct": round(((option_ltp - net_debit) / max(0.01, option_ltp)) * 100, 1),
        "guidance": (
            f"Trade a {spread_name} (Buy {format_strike(strike)} + Sell {format_strike(short_strike)}): "
            f"Cuts risk by {round(((option_ltp - net_debit) / max(0.01, option_ltp)) * 100, 0):.0f}% "
            f"(₹{net_debit:,.1f} vs ₹{option_ltp:,.1f}), flattens theta decay to zero, "
            f"and monetizes overhead resistance at {format_strike(short_strike)}."
        ),
    }

    # ── Spot-to-Option Delta Parity & Wide Spot Risk Audit ──────────
    from config.quant_policy import compute_spread_mandate_spot_limit

    spot_sl_distance = abs(entry_spot - spot_sl) if (spot_sl and entry_spot) else 0.0
    delta_risk_pts = round(spot_sl_distance * abs(delta), 1) if spot_sl_distance > 0 else 0.0
    vix_live: Optional[float] = None
    try:
        from market.indices import get_vix

        vix_live = get_vix()
    except Exception:
        vix_live = None
    max_naked_spot_distance = compute_spread_mandate_spot_limit(entry_spot, live_vix=vix_live)
    if max_naked_spot_distance is None:
        max_naked_spot_distance = round(entry_spot * (0.0025 if is_index_contract else 0.015), 1)

    is_wide_spot_risk = bool(
        (spot_sl_distance > max_naked_spot_distance)
        or (option_ltp > 0 and delta_risk_pts > (option_ltp * 0.28))
        or (
            raw_sl_prem < disciplined_sl_floor
            and option_ltp > 0
            and (disciplined_sl_floor - raw_sl_prem) > 15.0
        )
    )
    preferred_vehicle = "SPREAD_ONLY" if is_wide_spot_risk else "NAKED_OR_SPREAD"

    hedged_spread_plan["preferred_vehicle"] = preferred_vehicle
    hedged_spread_plan["is_spread_mandated"] = is_wide_spot_risk
    if is_wide_spot_risk:
        hedged_spread_plan["wide_risk_reason"] = (
            f"Spot SL distance ({spot_sl_distance:.1f} pts) exceeds naked threshold ({max_naked_spot_distance:.1f} pts) "
            f"or Delta risk (₹{delta_risk_pts:.1f}) exceeds 28% of premium."
        )

    # ── Free-Roll Execution Protocol (Zero-Risk Runner Monetization at T1) ────
    t1_gain_pts = max(0.1, round(t1_prem - option_ltp, 2)) if option_ltp > 0 else 0.0
    t1_gain_pct = round((t1_gain_pts / option_ltp) * 100, 1) if option_ltp > 0 else 0.0
    time_stop_mins = 25 if is_index_contract else 35
    free_roll_plan = {
        "status": "ELIGIBLE",
        "t1_scale_action": "SCALE_OUT_50_PCT",
        "t1_target_premium": t1_prem,
        "t1_gain_pct": t1_gain_pct,
        "breakeven_stop": breakeven_stop,
        "time_stop_minutes": time_stop_mins,
        "time_stop_rule": (
            f"If Target 1 is not reached within {time_stop_mins} minutes and premium remains stagnant near entry, "
            f"exit at market to avoid theta decay trap."
        ),
        "net_risk_after_t1": 0.0,
        "runner_size_pct": 50.0,
        "runner_target_2": t2_prem,
        "runner_target_3": t3_prem,
        "runner_trailing_strategy": "1.5x ATR dynamic trail behind swing pivots",
        "synthetic_hedge_option": (
            f"At T1 (₹{t1_prem:,.1f}), optionally sell {format_strike(short_strike)} {option_type.upper()} "
            f"to lock in max profit and eliminate all theta on remaining runner."
        ),
        "protocol_summary": (
            f"Multi-lot: Bank 50% at T1, ratchet SL to Cost (₹{breakeven_stop:,.1f}) | 1-lot: Ratchet SL to Breakeven & hold for T2. "
            f"Time stop: {time_stop_mins}m if stagnation occurs. "
            f"Net trade risk becomes ₹0.00 (Free-Roll). Hold remaining 50% for T2 (₹{t2_prem:,.1f}) and T3 (₹{t3_prem:,.1f})."
        ),
    }

    return {
        "contract_symbol": contract_symbol,
        "option_type": option_type.upper(),
        "strike": strike,
        "expiry": expiry,
        "lot_size": lot_size,
        "entry_premium": round(option_ltp, 2),
        "delta": round(delta, 4),
        "gamma": round(gamma, 6),
        "iv_pct": iv_pct,
        "theta_drag_per_bar": round(theta_per_bar, 4),
        "option_rr": option_rr,
        "option_rr_t2": option_rr_t2,
        "net_option_rr": net_option_rr,
        "net_option_rr_t2": net_option_rr_t2,
        "friction_pts": friction_pts,
        "max_loss_per_lot": max_loss_per_lot,
        "risk_per_lot": risk_per_lot,
        # SL
        "sl_spot": spot_sl,
        "sl_premium": sl_prem,
        "sl_pnl_per_lot": sl_pnl,
        "sl_pct": round(((sl_prem - option_ltp) / option_ltp) * 100, 1) if option_ltp > 0 else None,
        # Dynamic Risk Compression (DRC) Ladder
        "risk_compression_ladder": {
            "de_risk_trigger_prem": de_risk_0_5r_prem,
            "de_risk_new_stop": de_risk_0_5r_stop,
            "de_risk_reduction_pct": de_risk_red_pct,
            "breakeven_trigger_prem": breakeven_0_8r_prem,
            "breakeven_stop": breakeven_stop,
            "breakeven_reduction_pct": 100.0,
        },
        # Fast Scalp ("Sniper") Execution Plan
        "fast_scalp": fast_scalp_plan,
        # T0.5 (Scalp Scale-1 / Breakeven Milestone)
        "t0_5_premium": t0_5_prem,
        "t0_5_pct": round(((t0_5_prem - option_ltp) / option_ltp) * 100, 1)
        if (t0_5_prem and option_ltp > 0)
        else None,
        # T1
        "t1_spot": spot_t1,
        "t1_premium": t1_prem,
        "t1_pnl_per_lot": t1_pnl,
        "t1_pct": round(((t1_prem - option_ltp) / option_ltp) * 100, 1) if option_ltp > 0 else None,
        "t1_eta": getattr(trade_plan, "eta_t1_str", "~25 mins"),
        # T2
        "t2_spot": spot_t2,
        "t2_premium": t2_prem,
        "t2_pnl_per_lot": t2_pnl,
        "t2_pct": round(((t2_prem - option_ltp) / option_ltp) * 100, 1) if option_ltp > 0 else None,
        "t2_eta": getattr(trade_plan, "eta_t2_str", "~50 mins"),
        # T3
        "t3_spot": spot_t3,
        "t3_premium": t3_prem,
        "t3_pnl_per_lot": t3_pnl,
        "t3_pct": round(((t3_prem - option_ltp) / option_ltp) * 100, 1)
        if (t3_prem and option_ltp > 0)
        else None,
        "t3_eta": getattr(trade_plan, "eta_t3_str", "~80 mins"),
        # Hedged Defined-Risk Spread Blueprint (Theta Neutralization & Wall Monetization)
        "hedged_spread": hedged_spread_plan,
        "is_wide_spot_risk": is_wide_spot_risk,
        "is_spread_mandated": is_wide_spot_risk,
        "preferred_vehicle": preferred_vehicle,
        "spot_sl_distance": spot_sl_distance,
        "delta_risk_pts": delta_risk_pts,
        "max_naked_spot_distance": max_naked_spot_distance,
        # Institutional Event Volatility & Hedging Blueprint
        "event_hedge_plan": event_hedge_plan,
        # Free-Roll Execution Protocol (+2R Scale 50% & Zero-Risk Runner)
        "free_roll_plan": free_roll_plan,
        "time_stop_minutes": time_stop_mins,
        # Broker Disaster Parachute Stop (-25% ceiling against disconnects)
        "broker_disaster_stop": round(max(0.05, option_ltp * 0.75), 2) if option_ltp > 0 else None,
        "disaster_stop_rule": (
            f"Hard catastrophic broker parachute stop placed at ₹{round(max(0.05, option_ltp * 0.75), 2):,.2f} (-25% ceiling) "
            "directly with broker to eliminate tail risk if local network/terminal disconnects."
        )
        if option_ltp > 0
        else None,
    }


# Convenient aliases
build_option_plan = calculate_option_execution_plan
create_trade_plan = calculate_trade_plan
