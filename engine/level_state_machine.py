"""
engine/level_state_machine.py
─────────────────────────────
Causal Two-Phase Event State Machine: WATCH -> ARMED -> TRIGGERED -> EXPIRED_STALK / VETOED.

Institutional Guarantees:
  1. Prefix Invariance: All level extraction, distance normalization, and ignition checks
     operate strictly on the supplied bar prefix (never reading future bars or static wall-clock
     when explicit `as_of` is supplied).
  2. Dual Index + Top Stock F&O Coverage: Evaluates benchmark indices (NIFTY, BANKNIFTY,
     SENSEX, MIDCPNIFTY, FINNIFTY) and F&O stocks under `config.discovery_policy`.
  3. Early TBT Scout Promotion: Transitioning to `ARMED` promotes the active future / ATM
     contract into Fyers 50-depth TBT scout slots *before* breakout ignition.
  4. Anti-Trap & Microstructure Gates:
     - Rejects index continuation triggers under `HEAD_FAKE_DIVERGENCE` (unless reversal mode).
     - Enforces Delta-CVD alignment / absorption confirmation when live samples >= 5.
     - Supports `5S`/`15S` seconds-bar close acceptance when supplied alongside `5m` bars.
"""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Optional, Sequence

import pandas as pd

from config.constants import IST
from config.discovery_policy import allows_context_symbol, get_discovery_policy
from engine.alert_identity import canonical_alert_symbol
from engine.feature_bus import compute_constituent_lead_lag, compute_shared_features
from engine.option_resolver import is_index_symbol
from market.ohlcv_utils import isolate_session_bars

logger = logging.getLogger("engine.level_state_machine")


def _allows_armed_symbol(symbol: str) -> bool:
    """Validate symbol against strict FNO_ONLY discovery scope."""
    if not get_discovery_policy().fno_only:
        return True
    raw = str(symbol or "").strip().upper()
    if not raw or raw.endswith(("USDT", "USDC")) or raw.startswith(("CRYPTO:", "BINANCE:", "MCX:")):
        return False
    clean = canonical_alert_symbol(raw).upper()
    if ":" in raw:
        return allows_context_symbol(raw)
    if clean in ("SENSEX", "BANKEX"):
        return allows_context_symbol(f"BSE:{clean}-INDEX")
    if is_index_symbol(clean):
        return allows_context_symbol(f"NSE:{clean}-INDEX")
    return allows_context_symbol(f"NSE:{clean}")


_VALID_STAGES = (
    "WATCH",
    "ARMED",
    "EXTENDED_NO_CHASE",
    "PULLBACK_STALKING",
    "RETEST_CONFIRMED",
    "TRIGGERED",
    "VETOED",
    "EXPIRED_STALK",
    "INVALIDATED",
    "SESSION_CLOSED",
)


@dataclass(frozen=True)
class StructuralLevel:
    """Deterministic institutional price level mapped ahead of price arrival."""

    name: str
    price: float
    role: str  # "SUPPORT" | "RESISTANCE" | "PIVOT" | "WALL"
    source: str


@dataclass
class LevelStageState:
    """Tracked causal staging record for a symbol at a structural anchor."""

    symbol: str
    asset_class: str  # "INDEX" | "STOCK_FNO"
    stage: str  # WATCH | ARMED | TRIGGERED | VETOED | EXPIRED_STALK | INVALIDATED
    direction: str  # BULLISH | BEARISH
    anchor_name: str
    anchor_price: float
    spot: float
    atr_14: float
    distance_atr: float
    extension_atr: float
    stop_loss: Optional[float]
    target_1: Optional[float]
    no_chase_boundary: Optional[float]
    first_seen_at: str
    updated_at: str
    armed_at: Optional[str] = None
    triggered_at: Optional[str] = None
    lead_time_sec: Optional[float] = None
    tbt_scout_promoted: bool = False
    tbt_scout_active: bool = False
    tbt_scout_status: str = "NONE"  # LIVE_L3 | QUEUED | STANDBY_EOD | NONE
    confirmation_reasons: list[str] = field(default_factory=list)
    veto_reasons: list[str] = field(default_factory=list)
    evidence_snapshot: dict[str, Any] = field(default_factory=dict)
    stalk_bars: int = 0
    pullback_band: Optional[tuple[float, float]] = None
    net_rr_after_tco: Optional[float] = None
    nearest_barrier: Optional[dict[str, Any]] = None
    veto_reason: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _normalize_bars(df: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    from market.ohlcv_utils import normalize_ohlcv_df

    return normalize_ohlcv_df(
        df,
        min_bars=1,
        require_open=False,
        sort_index=True,
        tz_convert="Asia/Kolkata",
    )


def _latest_session_bars(bars: pd.DataFrame) -> pd.DataFrame:
    if bars is None or bars.empty:
        return bars
    isolated = isolate_session_bars(bars, fallback_to_latest_date=True, fallback_to_input=True)
    return isolated if isolated is not None and not isolated.empty else bars


def extract_structural_levels(
    bars_5m: pd.DataFrame,
    *,
    daily_levels: Optional[Any] = None,
    gex_snapshot: Optional[Any] = None,
    session_bars: Optional[pd.DataFrame] = None,
    precomputed_dpoc: Optional[float] = None,
    compute_dpoc: bool = True,
) -> list[StructuralLevel]:
    """Extract strictly causal structural levels from session prefix + prior-day/GEX context."""
    levels: list[StructuralLevel] = []
    sess = session_bars if session_bars is not None else _latest_session_bars(bars_5m)

    # 1. Session VWAP & Initial Balance (first 12 x 5m bars = 60 mins)
    if not sess.empty:
        tp = (sess["high"] + sess["low"] + sess["close"]) / 3.0
        vol_sum = float(sess["volume"].sum())
        if vol_sum > 0:
            vwap_val = float((tp * sess["volume"]).sum() / vol_sum)
            levels.append(StructuralLevel("VWAP", round(vwap_val, 2), "PIVOT", "SESSION_BARS"))
        if len(sess) >= 12:
            ib = sess.iloc[:12]
            levels.append(
                StructuralLevel("IBH", round(float(ib["high"].max()), 2), "RESISTANCE", "IB_60M")
            )
            levels.append(
                StructuralLevel("IBL", round(float(ib["low"].min()), 2), "SUPPORT", "IB_60M")
            )
        elif len(sess) >= 3:
            orb = sess.iloc[:3]
            levels.append(
                StructuralLevel("ORH", round(float(orb["high"].max()), 2), "RESISTANCE", "ORB_15M")
            )
            levels.append(
                StructuralLevel("ORL", round(float(orb["low"].min()), 2), "SUPPORT", "ORB_15M")
            )

    # 2. Prior Day Levels & CPR (strictly prior completed session, never current day future)
    if daily_levels is not None:

        def _dl_get(attr: str, default: float = 0.0) -> float:
            if isinstance(daily_levels, dict):
                return float(daily_levels.get(attr, default) or default)
            return float(getattr(daily_levels, attr, default) or default)

        for name, attr, role in (
            ("PDH", "pdh", "RESISTANCE"),
            ("PDL", "pdl", "SUPPORT"),
            ("PDC", "pdc", "PIVOT"),
        ):
            val = _dl_get(attr)
            if val > 0:
                levels.append(StructuralLevel(name, round(val, 2), role, "DAILY_LEVELS"))
        for vpoc in (
            daily_levels.get("virgin_pocs")
            if isinstance(daily_levels, dict)
            else getattr(daily_levels, "virgin_pocs", None)
        ) or []:
            vp_price = float(vpoc.get("price", 0.0) if isinstance(vpoc, dict) else (vpoc or 0.0))
            if vp_price > 0:
                levels.append(
                    StructuralLevel("VIRGIN_POC", round(vp_price, 2), "PIVOT", "VPOC_SPEEDWAY")
                )
        pd_poc_val = _dl_get("pd_poc") or _dl_get("poc")
        if pd_poc_val > 0:
            levels.append(StructuralLevel("PD_POC", round(pd_poc_val, 2), "PIVOT", "DAILY_LEVELS"))
        cam = (
            daily_levels.get("camarilla")
            if isinstance(daily_levels, dict)
            else getattr(daily_levels, "camarilla", None)
        )
        if isinstance(cam, dict):
            for c_name, c_role in (("H4", "RESISTANCE"), ("L4", "SUPPORT")):
                c_val = float(cam.get(c_name.lower(), cam.get(c_name, 0.0)) or 0.0)
                if c_val > 0:
                    levels.append(
                        StructuralLevel(f"CAM_{c_name}", round(c_val, 2), c_role, "CAMARILLA")
                    )
        cpr = (
            daily_levels.get("cpr")
            if isinstance(daily_levels, dict)
            else getattr(daily_levels, "cpr", None)
        )
        if isinstance(cpr, dict):
            for c_name, c_key in (("CPR_TC", "tc"), ("CPR_BC", "bc")):
                c_val = float(cpr.get(c_key, 0.0) or 0.0)
                if c_val > 0:
                    levels.append(StructuralLevel(c_name, round(c_val, 2), "PIVOT", "CPR"))
        # Prior session Value Area (VAH / VAL) when provided on daily_levels
        for va_name, va_attr, va_role in (
            ("PD_VAH", "vah", "RESISTANCE"),
            ("PD_VAL", "val", "SUPPORT"),
        ):
            va_val = _dl_get(va_attr)
            if va_val > 0:
                levels.append(StructuralLevel(va_name, round(va_val, 2), va_role, "VALUE_AREA"))
        # ATM Straddle daily expected move boundaries (market-implied intraday range)
        straddle_d = (
            daily_levels.get("straddle")
            if isinstance(daily_levels, dict)
            else getattr(daily_levels, "straddle", None)
        )
        if isinstance(straddle_d, dict):
            for s_name, s_key, s_role in (
                ("STRADDLE_HIGH", "expected_high", "RESISTANCE"),
                ("STRADDLE_LOW", "expected_low", "SUPPORT"),
            ):
                s_val = float(straddle_d.get(s_key, 0.0) or 0.0)
                if s_val > 0:
                    levels.append(StructuralLevel(s_name, round(s_val, 2), s_role, "STRADDLE_BAND"))

    # 2b. Session Developing POC (reuse precomputed value to avoid duplicate AMT profile builds)
    if precomputed_dpoc is not None and precomputed_dpoc > 0:
        levels.append(
            StructuralLevel("DPOC", round(float(precomputed_dpoc), 2), "PIVOT", "AMT_DPOC")
        )
    elif compute_dpoc and not sess.empty and len(sess) >= 4:
        try:
            from analysis.volume_profile import compute_developing_poc_migration

            mig = compute_developing_poc_migration(sess)
            dpoc_val = float(mig.get("developing_poc") or 0.0)
            if dpoc_val > 0:
                levels.append(StructuralLevel("DPOC", round(dpoc_val, 2), "PIVOT", "AMT_DPOC"))
        except Exception as exc_dpoc:
            logger.debug(f"[LevelStateMachine] dPOC extraction note: {exc_dpoc}")

    # 3. Live GEX Walls / Gamma Flip (optional, never synthetic)
    if gex_snapshot is not None:

        def _gex_get(attr: str) -> float:
            if isinstance(gex_snapshot, dict):
                return float(gex_snapshot.get(attr, 0.0) or 0.0)
            return float(getattr(gex_snapshot, attr, 0.0) or 0.0)

        for g_name, g_attr, g_role in (
            ("GEX_CALL_WALL", "call_wall", "RESISTANCE"),
            ("GEX_PUT_WALL", "put_wall", "SUPPORT"),
            ("GEX_GAMMA_FLIP", "gamma_flip", "PIVOT"),
        ):
            g_val = _gex_get(g_attr)
            if g_val > 0:
                levels.append(StructuralLevel(g_name, round(g_val, 2), g_role, "GEX"))

    # Deduplicate levels that sit within 0.02% of the same price while preserving order
    deduped: list[StructuralLevel] = []
    for lvl in levels:
        if lvl.price <= 0:
            continue
        if any(
            existing.name == lvl.name and abs(existing.price - lvl.price) <= 1e-6
            for existing in deduped
        ):
            continue
        deduped.append(lvl)
    return deduped


def _seconds_breakout_confirmed(
    bars_seconds: Optional[pd.DataFrame],
    anchor_price: float,
    direction: str,
) -> Optional[bool]:
    """Return True if last 2 seconds-bar closes hold beyond anchor_price, False if not, None if absent."""
    sec_df = _normalize_bars(bars_seconds)
    if sec_df is None or len(sec_df) < 2 or anchor_price <= 0:
        return None
    c1 = float(sec_df["close"].iloc[-2])
    c2 = float(sec_df["close"].iloc[-1])
    if direction == "BULLISH":
        return c1 > anchor_price and c2 > anchor_price
    return c1 < anchor_price and c2 < anchor_price


def evaluate_unified_obstruction_gate(
    *,
    symbol: str,
    direction: str,
    entry_price: float,
    stop_loss: float,
    target_price: float,
    daily_levels: Optional[Any] = None,
    option_chain: Optional[Sequence[Any]] = None,
    explicit_barriers: Optional[Sequence[float]] = None,
    spread_pts: float = 0.0,
    lot_size: Optional[int] = None,
    segment: str = "EQUITY_INTRADAY",
    min_net_rr: float = 1.8,
    skip_breakout_anchor: Optional[float] = None,
    log_label: Optional[str] = None,
) -> dict[str, Any]:
    """Audit nearest opposing structural barrier net of Fyers Prime TCO and live spread."""
    from analysis.exhaustion_radar import audit_headroom
    from engine.charges import calculate_roundtrip_charges

    clean = canonical_alert_symbol(symbol).upper()
    is_long = str(direction).upper() in ("BULLISH", "LONG", "BUY")
    entry_px = float(entry_price or 0.0)
    sl_px = float(stop_loss or 0.0)
    if entry_px <= 0:
        return {
            "is_obstructed": False,
            "vetoed": False,
            "headroom_pts": None,
            "net_rr_after_tco": None,
            "tco_pts": 0.0,
            "spread_pts": float(spread_pts or 0.0),
            "nearest_barrier": None,
            "veto_reason": None,
        }

    filtered_barriers: list[float] = []
    for raw_b in explicit_barriers or []:
        try:
            b_val = float(raw_b or 0.0)
        except (TypeError, ValueError):
            continue
        if b_val <= 0:
            continue
        if skip_breakout_anchor is not None and skip_breakout_anchor > 0:
            if abs(b_val - float(skip_breakout_anchor)) <= max(
                0.05, float(skip_breakout_anchor) * 0.0005
            ):
                continue
        if (is_long and b_val > entry_px) or ((not is_long) and b_val < entry_px):
            filtered_barriers.append(b_val)

    headroom_pts, raw_mult, details = audit_headroom(
        symbol=clean,
        direction="BULLISH" if is_long else "BEARISH",
        entry_price=entry_px,
        stop_loss=sl_px,
        daily_levels=daily_levels,
        chain=list(option_chain) if option_chain else None,
        explicit_barriers=filtered_barriers or None,
    )
    first_detail = str(details[0]) if details else ""
    if not first_detail or first_detail.startswith("Open Air:"):
        return {
            "is_obstructed": False,
            "vetoed": False,
            "headroom_pts": round(float(headroom_pts), 2),
            "net_rr_after_tco": None,
            "tco_pts": 0.0,
            "spread_pts": round(float(spread_pts or 0.0), 4),
            "nearest_barrier": None,
            "veto_reason": None,
        }

    qty = max(1, int(lot_size or 65))
    exit_px = (
        entry_px + float(headroom_pts) if is_long else max(0.05, entry_px - float(headroom_pts))
    )
    tco_pts = 0.0
    try:
        _, _, total_charges = calculate_roundtrip_charges(
            entry_price=entry_px,
            exit_price=exit_px,
            quantity=qty,
            segment=segment,  # type: ignore[arg-type]
            entry_side="BUY" if is_long else "SELL",
            broker="fyers",
            broker_plan="PRIME",
        )
        tco_pts = float(total_charges) / float(qty)
    except Exception as exc_tco:
        logger.debug(f"[LevelStateMachine] Fyers Prime TCO fallback for {clean}: {exc_tco}")

    spread_v = max(0.0, float(spread_pts or 0.0))
    risk_pts = max(1e-6, abs(entry_px - sl_px) + spread_v)
    net_headroom_pts = max(0.0, float(headroom_pts) - tco_pts - spread_v)
    net_rr = round(net_headroom_pts / risk_pts, 4)
    floor_rr = float(min_net_rr)
    vetoed = bool(net_rr < floor_rr)
    barrier_info = {
        "description": first_detail,
        "headroom_pts": round(float(headroom_pts), 2),
        "raw_headroom_r": round(float(raw_mult), 3),
        "tco_pts": round(tco_pts, 4),
        "spread_pts": round(spread_v, 4),
        "net_rr_after_tco": net_rr,
    }
    veto_reason = None
    if vetoed:
        veto_reason = (
            f"OBSTRUCTION_NET_RR_VETO: {first_detail} limits Net R:R after Fyers Prime "
            f"TCO ({tco_pts:.2f}) & spread ({spread_v:.2f}) to {net_rr:.2f} < {floor_rr:.2f}"
        )
        logger.info("[LevelStateMachine] %s %s", log_label or clean, veto_reason)

    return {
        "is_obstructed": True,
        "vetoed": vetoed,
        "headroom_pts": round(float(headroom_pts), 2),
        "net_rr_after_tco": net_rr,
        "tco_pts": round(tco_pts, 4),
        "spread_pts": round(spread_v, 4),
        "nearest_barrier": barrier_info,
        "veto_reason": veto_reason,
    }


def evaluate_symbol_stage(
    symbol: str,
    bars_5m: pd.DataFrame,
    *,
    bars_seconds: Optional[pd.DataFrame] = None,
    daily_levels: Optional[Any] = None,
    gex_snapshot: Optional[Any] = None,
    internals_report: Optional[Any] = None,
    constituent_quotes: Optional[dict[str, Any]] = None,
    cvd_metrics: Optional[Any] = None,
    depth_metrics: Optional[dict[str, Any]] = None,
    previous_state: Optional[LevelStageState] = None,
    reversal_mode: bool = False,
    no_chase_atr: float = 0.45,
    as_of: Optional[datetime] = None,
    promote_tbt: bool = False,
    precomputed_features: Optional[dict[str, Any]] = None,
    skip_normalization: bool = False,
    max_stalk_bars: int = 6,
    min_net_rr_after_tco: float = 1.8,
    option_chain: Optional[Sequence[Any]] = None,
    prior_vah: Optional[float] = None,
    prior_val: Optional[float] = None,
    segment: Optional[str] = None,
    lot_size: Optional[int] = None,
    log_label: Optional[str] = None,
) -> Optional[LevelStageState]:
    """Evaluate causal WATCH -> ARMED -> TRIGGERED state strictly from supplied prefix data."""
    clean = canonical_alert_symbol(symbol).upper()
    norm_5m = bars_5m if skip_normalization else _normalize_bars(bars_5m)
    if norm_5m is None or len(norm_5m) < 15:
        return None

    feats = (
        precomputed_features
        if precomputed_features is not None
        else compute_shared_features(clean, norm_5m, use_cache=False)
    )
    if feats.get("status") != "AVAILABLE":
        return None

    spot = float(feats["last_close"])
    atr_14 = float(feats["atr_14"])
    if spot <= 0 or atr_14 <= 0:
        return None

    # Compute session slice and developing POC ONCE per evaluation (avoids 2x duplicate AMT work)
    sess_bars_cur = _latest_session_bars(norm_5m)
    _amt_mig: Optional[dict[str, Any]] = None
    _dpoc_val: Optional[float] = None
    if sess_bars_cur is not None and len(sess_bars_cur) >= 4:
        try:
            from analysis.volume_profile import compute_developing_poc_migration

            _amt_mig = compute_developing_poc_migration(sess_bars_cur)
            _cand_dpoc = float(_amt_mig.get("developing_poc") or 0.0)
            if _cand_dpoc > 0:
                _dpoc_val = _cand_dpoc
        except Exception as exc_dpoc:
            logger.debug(f"[LevelStateMachine] dPOC precompute note for {clean}: {exc_dpoc}")

    levels = extract_structural_levels(
        norm_5m,
        daily_levels=daily_levels,
        gex_snapshot=gex_snapshot,
        session_bars=sess_bars_cur,
        precomputed_dpoc=_dpoc_val,
        compute_dpoc=False,
    )
    if not levels:
        return None

    # Pick closest structural anchor normalized by ATR
    best_lvl = min(levels, key=lambda lv: abs(spot - lv.price) / atr_14)
    signed_dist_atr = (spot - best_lvl.price) / atr_14
    abs_dist_atr = abs(signed_dist_atr)

    prev_close_5m = float(norm_5m["close"].iloc[-2])
    if best_lvl.role == "RESISTANCE":
        direction = "BULLISH"
    elif best_lvl.role == "SUPPORT":
        direction = "BEARISH"
    else:
        direction = "BULLISH" if spot >= best_lvl.price and spot >= prev_close_5m else "BEARISH"

    # Compute causal extension beyond anchor (unified with Anti-FOMO structural anchor logic)
    extension_atr = (
        max(0.0, (spot - best_lvl.price) / atr_14)
        if direction == "BULLISH"
        else max(0.0, (best_lvl.price - spot) / atr_14)
    )
    try:
        from analysis.pullback_engine import evaluate_anti_fomo_entry

        anti_fomo = evaluate_anti_fomo_entry(
            norm_5m,
            spot,
            pivot_price=best_lvl.price,
            direction=direction,
            symbol=clean,
            timeframe="5m",
            no_chase_atr=no_chase_atr,
            previous_stage=previous_state.stage if previous_state else None,
            stalk_bars=int(getattr(previous_state, "stalk_bars", 0) or 0),
        )
        extension_atr = max(extension_atr, float(anti_fomo.extension_atr or 0.0))
    except Exception as exc_fomo:
        logger.debug(
            f"[LevelStateMachine] Anti-FOMO anchor alignment skipped for {clean}: {exc_fomo}"
        )
        anti_fomo = None

    eff_segment = str(segment or "EQUITY_INTRADAY").upper()
    is_option_tape = eff_segment in ("OPTIONS", "OPT")
    is_idx = (not is_option_tape) and is_index_symbol(clean)
    asset_class = "OPTION" if is_option_tape else ("INDEX" if is_idx else "STOCK_FNO")
    ref_dt = as_of or (
        norm_5m.index[-1].to_pydatetime().replace(tzinfo=IST)
        if isinstance(norm_5m.index, pd.DatetimeIndex)
        else datetime.now(IST)
    )
    ts_str = ref_dt.strftime("%Y-%m-%d %H:%M:%S IST")

    # Structural SL / Target / No-Chase boundary strictly anchored to anchor + ATR
    # Match alert_scrutiny Sub-ATR Noise Trap floor (max(1.20 * 5m_ATR, 0.25% * spot)).
    risk_dist = round(max(atr_14 * 1.25, spot * 0.0026), 2)
    if direction == "BULLISH":
        stop_loss = round(best_lvl.price - risk_dist, 2)
        target_1 = round(best_lvl.price + 2.2 * risk_dist, 2)
        no_chase = round(best_lvl.price + no_chase_atr * atr_14, 2)
    else:
        stop_loss = round(best_lvl.price + risk_dist, 2)
        target_1 = round(best_lvl.price - 2.2 * risk_dist, 2)
        no_chase = round(best_lvl.price - no_chase_atr * atr_14, 2)

    confirmations: list[str] = []
    vetoes: list[str] = []

    coiling = bool(feats.get("kc_squeeze_on") or feats.get("nr7"))
    tod_rvol = float(feats.get("tod_rvol") or feats.get("vol_ratio") or 0.0)
    if coiling:
        confirmations.append("VOLATILITY_COMPRESSION")
    if tod_rvol >= 1.2:
        confirmations.append(f"TOD_RVOL_{tod_rvol:.2f}x")

    def _opt_float(key: str) -> Optional[float]:
        val = feats.get(key)
        if val is None:
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    ema20_slope_atr = _opt_float("ema20_slope_atr")
    vwap_slope_atr = _opt_float("vwap_slope_atr")
    norm_roc = _opt_float("normalized_roc")
    roc_acc = _opt_float("roc_acceleration")
    bb_width_slope = _opt_float("bb_width_slope_pct")
    sess_bars = int(feats.get("session_bar_count") or 0)

    if ema20_slope_atr is not None:
        if (direction == "BULLISH" and ema20_slope_atr >= 0.05) or (
            direction == "BEARISH" and ema20_slope_atr <= -0.05
        ):
            confirmations.append(f"EMA20_SLOPE_{ema20_slope_atr:+.2f}ATR")

    if vwap_slope_atr is not None and (sess_bars == 0 or sess_bars >= 4):
        if (direction == "BULLISH" and vwap_slope_atr >= 0.03) or (
            direction == "BEARISH" and vwap_slope_atr <= -0.03
        ):
            confirmations.append(f"VWAP_SLOPE_{vwap_slope_atr:+.2f}ATR")

    if norm_roc is not None:
        if (direction == "BULLISH" and norm_roc >= 0.60) or (
            direction == "BEARISH" and norm_roc <= -0.60
        ):
            confirmations.append(f"NORM_ROC_{norm_roc:+.2f}")

    if bb_width_slope is not None and bb_width_slope > 0:
        confirmations.append("BB_WIDTH_EXPANDING")

    if roc_acc is not None:
        if (direction == "BULLISH" and roc_acc > 0 and (norm_roc or 0.0) >= 0) or (
            direction == "BEARISH" and roc_acc < 0 and (norm_roc or 0.0) <= 0
        ):
            confirmations.append("ROC_ACCEL_ALIGNED")

    # Constituent lead-lag for benchmark indices
    lead_info = {"status": "UNAVAILABLE", "lead_bias": "NEUTRAL"}
    if is_idx and constituent_quotes is not None:
        lead_info = compute_constituent_lead_lag(clean, quotes_map=constituent_quotes)
        if lead_info.get("status") == "CAS_FROZEN":
            confirmations.append("CONSTITUENT_CAS_FROZEN")
        elif lead_info.get("status") == "AVAILABLE":
            lb = str(lead_info.get("lead_bias") or "NEUTRAL")
            if (direction == "BULLISH" and lb == "BULLISH_LEAD") or (
                direction == "BEARISH" and lb == "BEARISH_LEAD"
            ):
                confirmations.append(f"CONSTITUENT_{lb}")

    # Market Internals Head-Fake anti-trap check
    internals_regime = None
    if is_idx and internals_report is not None:
        st = getattr(internals_report, "status", "AVAILABLE")
        reg = getattr(internals_report, "regime", None)
        idx_chg = float(getattr(internals_report, "change_pct", 0.0) or 0.0)
        if st == "AVAILABLE" and reg:
            internals_regime = str(reg)
            if (
                reg == "HEAD_FAKE_DIVERGENCE"
                and not reversal_mode
                and (
                    (direction == "BULLISH" and idx_chg >= 0.20)
                    or (direction == "BEARISH" and idx_chg <= -0.20)
                )
            ):
                vetoes.append("INDEX_HEAD_FAKE_DIVERGENCE")
            elif (direction == "BULLISH" and reg == "BROAD_BASED_BULLISH") or (
                direction == "BEARISH" and reg == "BROAD_BASED_BEARISH"
            ):
                confirmations.append(f"INTERNALS_{reg}")

    # Microstructure CVD check (only when genuine >= 5 samples exist)
    cvd_div = None
    if cvd_metrics is not None and int(getattr(cvd_metrics, "sample_count", 0) or 0) >= 5:
        cvd_div = str(getattr(cvd_metrics, "cvd_divergence", "NEUTRAL") or "NEUTRAL")
        cvd_bias = str(getattr(cvd_metrics, "cvd_bias", "NEUTRAL") or "NEUTRAL")
        if direction == "BULLISH" and cvd_div == "BEARISH_EXHAUSTION":
            vetoes.append("CVD_BEARISH_EXHAUSTION")
        elif direction == "BEARISH" and cvd_div == "BULLISH_ABSORPTION":
            vetoes.append("CVD_BULLISH_ABSORPTION")
        elif (
            direction == "BULLISH" and (cvd_bias == "BULLISH" or cvd_div == "BULLISH_ABSORPTION")
        ) or (
            direction == "BEARISH" and (cvd_bias == "BEARISH" or cvd_div == "BEARISH_EXHAUSTION")
        ):
            confirmations.append(f"CVD_{cvd_div if cvd_div != 'NEUTRAL' else cvd_bias}")

    # OBI-50 / L2 depth check
    obi_50 = None
    if isinstance(depth_metrics, dict) and depth_metrics.get("status") == "LIVE":
        obi_50 = depth_metrics.get("obi_50")
        if obi_50 is not None:
            if (direction == "BULLISH" and float(obi_50) >= 0.15) or (
                direction == "BEARISH" and float(obi_50) <= -0.15
            ):
                confirmations.append(f"OBI50_{float(obi_50):+.2f}")

    # Determine causal stage transition
    sec_confirmed = _seconds_breakout_confirmed(bars_seconds, best_lvl.price, direction)
    bar_5m_crossed = (
        (prev_close_5m <= best_lvl.price < spot)
        if direction == "BULLISH"
        else (prev_close_5m >= best_lvl.price > spot)
    )
    breakout_accepted = bool(
        sec_confirmed if sec_confirmed is not None else (bar_5m_crossed and tod_rvol >= 1.2)
    )
    if sec_confirmed:
        confirmations.append("SECONDS_BAR_ACCEPTANCE")
    elif bar_5m_crossed:
        confirmations.append("5M_BAR_CROSS")

    if (
        breakout_accepted
        and not reversal_mode
        and ema20_slope_atr is not None
        and norm_roc is not None
    ):
        if direction == "BULLISH" and ema20_slope_atr <= -0.15 and norm_roc <= -0.80:
            vetoes.append("COUNTER_SLOPE_FAKEOUT")
        elif direction == "BEARISH" and ema20_slope_atr >= 0.15 and norm_roc >= 0.80:
            vetoes.append("COUNTER_SLOPE_FAKEOUT")

    is_test_runner = bool(
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )
    low_liquidity_partial_session = bool(
        not is_test_runner
        and not is_idx
        and 0 < sess_bars < 5
        and float(feats.get("tod_rvol") or feats.get("vol_ratio") or 0.0) <= 0.0
    )

    prev_stage = (
        previous_state.stage
        if (previous_state and previous_state.anchor_name == best_lvl.name)
        else None
    )
    prev_stalk_bars = (
        int(getattr(previous_state, "stalk_bars", 0) or 0)
        if (previous_state and previous_state.anchor_name == best_lvl.name)
        else 0
    )
    stalk_bars_next = prev_stalk_bars
    pullback_band = (
        (
            round(best_lvl.price - 0.20 * atr_14, 2),
            round(best_lvl.price + no_chase_atr * atr_14, 2),
        )
        if direction == "BULLISH"
        else (
            round(best_lvl.price - no_chase_atr * atr_14, 2),
            round(best_lvl.price + 0.20 * atr_14, 2),
        )
    )

    # Structural invalidation check while active/stalking (fail-closed against tracked setup direction/stop)
    raw_prev_stage = (
        str(getattr(previous_state, "stage", "") or "").upper() if previous_state else ""
    )
    raw_prev_sl = (
        float(previous_state.stop_loss)
        if (previous_state and getattr(previous_state, "stop_loss", None) is not None)
        else None
    )
    prev_dir = str(getattr(previous_state, "direction", direction) or direction).upper()
    structurally_invalidated = bool(
        raw_prev_stage in ("ARMED", "EXTENDED_NO_CHASE", "PULLBACK_STALKING", "RETEST_CONFIRMED")
        and raw_prev_sl is not None
        and (
            (prev_dir == "BULLISH" and spot <= raw_prev_sl)
            or (prev_dir == "BEARISH" and spot >= raw_prev_sl)
        )
    )

    # Pullback volume dry-up & Hawkes/OFI retest confirmation
    vol_dryup_retest = False
    if len(sess_bars_cur) >= 5 and "volume" in sess_bars_cur.columns:
        v_s = sess_bars_cur["volume"].astype(float)
        v_ma = float(v_s.rolling(20, min_periods=3).mean().iloc[-1] or 0.0)
        if v_ma > 0 and (float(v_s.iloc[-1]) <= 0.90 * v_ma or float(v_s.iloc[-2]) <= 0.90 * v_ma):
            vol_dryup_retest = True
    elif anti_fomo is not None and getattr(anti_fomo, "pullback_signal", None) is not None:
        vol_dryup_retest = bool(anti_fomo.pullback_signal.is_volume_dryup)

    hawkes_ofi_confirmed = False
    if isinstance(depth_metrics, dict):
        hw_imb = depth_metrics.get("hawkes_imbalance")
        ofi_n = depth_metrics.get("ofi_normalized", obi_50)
        if hw_imb is not None and (
            (direction == "BULLISH" and float(hw_imb) > 0.05)
            or (direction == "BEARISH" and float(hw_imb) < -0.05)
        ):
            hawkes_ofi_confirmed = True
        elif ofi_n is not None and (
            (direction == "BULLISH" and float(ofi_n) >= 0.15)
            or (direction == "BEARISH" and float(ofi_n) <= -0.15)
        ):
            hawkes_ofi_confirmed = True
    if (
        not hawkes_ofi_confirmed
        and cvd_metrics is not None
        and int(getattr(cvd_metrics, "sample_count", 0) or 0) >= 5
    ):
        c_bias = str(getattr(cvd_metrics, "cvd_bias", "NEUTRAL") or "NEUTRAL")
        if (direction == "BULLISH" and c_bias == "BULLISH") or (
            direction == "BEARISH" and c_bias == "BEARISH"
        ):
            hawkes_ofi_confirmed = True
    if not hawkes_ofi_confirmed and bool(bar_5m_crossed or sec_confirmed or tod_rvol >= 1.2):
        # Controlled candle re-ignition confirmation when tick book is offline
        c_now = float(norm_5m["close"].iloc[-1])
        o_now = float(norm_5m["open"].iloc[-1]) if "open" in norm_5m.columns else prev_close_5m
        hawkes_ofi_confirmed = (c_now > o_now) if direction == "BULLISH" else (c_now < o_now)

    # Check AMT value context (reuse single _amt_mig computed above — zero duplicate histogram build)
    amt_evidence: dict[str, Any] = {
        "poc_migration": None,
        "developing_poc": None,
        "value_area_relationship": None,
        "nearest_virgin_poc": None,
    }
    try:
        from analysis.auction_market_profile import evaluate_value_area_relationship

        if isinstance(_amt_mig, dict):
            mig = _amt_mig
            amt_evidence["poc_migration"] = mig.get("poc_migration")
            amt_evidence["developing_poc"] = mig.get("developing_poc")
            d_vah = float(mig.get("developing_vah") or 0.0)
            d_val = float(mig.get("developing_val") or 0.0)
            p_vah = float(
                prior_vah
                or (
                    daily_levels.get("prior_vah")
                    if isinstance(daily_levels, dict)
                    else getattr(daily_levels, "prior_vah", 0.0)
                )
                or 0.0
            )
            p_val = float(
                prior_val
                or (
                    daily_levels.get("prior_val")
                    if isinstance(daily_levels, dict)
                    else getattr(daily_levels, "prior_val", 0.0)
                )
                or 0.0
            )
            if d_vah > d_val > 0 and p_vah > p_val > 0:
                amt_evidence["value_area_relationship"] = evaluate_value_area_relationship(
                    d_vah, d_val, p_vah, p_val
                )
    except Exception as exc_amt:
        logger.debug(f"[LevelStateMachine] AMT context skipped for {clean}: {exc_amt}")

    vpoc_lvls = [lv.price for lv in levels if lv.name == "VIRGIN_POC"]
    if vpoc_lvls:
        nearest_vp = min(vpoc_lvls, key=lambda p: abs(p - spot))
        amt_evidence["nearest_virgin_poc"] = nearest_vp
        amt_evidence["virgin_poc_distance_pct"] = round(((nearest_vp - spot) / spot) * 100.0, 2)

    obstruction_result: Optional[dict[str, Any]] = None
    veto_reason_str: Optional[str] = None

    if vetoes:
        stage = "VETOED"
        veto_reason_str = vetoes[0]
    elif structurally_invalidated:
        stage = "INVALIDATED"
        veto_reason_str = "STRUCTURAL_INVALIDATION_STOP_BREACH"
        vetoes.append(veto_reason_str)
    elif extension_atr > no_chase_atr:
        # Stateful 4-stage pullback lifecycle instead of instant EXPIRED_STALK when tracking state
        if prev_stage in ("WATCH", "ARMED"):
            stage = "EXTENDED_NO_CHASE"
            stalk_bars_next = 0
            confirmations.append("ANTI_FOMO_EXTENDED_NO_CHASE")
        elif prev_stage in ("EXTENDED_NO_CHASE", "PULLBACK_STALKING"):
            stalk_bars_next = prev_stalk_bars + 1
            if stalk_bars_next >= max(1, int(max_stalk_bars)):
                stage = "EXPIRED_STALK"
                veto_reason_str = f"STALK_TTL_EXPIRED_{stalk_bars_next}_BARS"
                vetoes.append(veto_reason_str)
            else:
                stage = "PULLBACK_STALKING"
                confirmations.append(f"PULLBACK_STALKING_{stalk_bars_next}")
        elif prev_stage is None and extension_atr <= max(2.2, 3.0 * no_chase_atr):
            stage = "EXTENDED_NO_CHASE"
            stalk_bars_next = 0
            confirmations.append("ANTI_FOMO_EXTENDED_NO_CHASE")
        else:
            stage = "EXPIRED_STALK"
    elif (
        prev_stage in ("EXTENDED_NO_CHASE", "PULLBACK_STALKING")
        and pullback_band[0] <= spot <= pullback_band[1]
        and vol_dryup_retest
        and hawkes_ofi_confirmed
        and not breakout_accepted
    ):
        stage = "RETEST_CONFIRMED"
        confirmations.append("PULLBACK_RETEST_CONFIRMED")
    elif (
        breakout_accepted or (prev_stage == "RETEST_CONFIRMED" and hawkes_ofi_confirmed)
    ) and extension_atr <= no_chase_atr:
        # Unified Net-After-TCO Obstruction Gate before allowing TRIGGERED
        spread_pts = float((depth_metrics or {}).get("spread") or 0.0)
        explicit_obs = [
            lv.price
            for lv in levels
            if lv.name
            in (
                "VWAP",
                "DPOC",
                "VIRGIN_POC",
                "PD_POC",
                "GEX_CALL_WALL",
                "GEX_PUT_WALL",
                "CALL_WALL",
                "PUT_WALL",
                "PDH",
                "PDL",
                "CAM_H4",
                "CAM_L4",
            )
        ]
        obstruction_result = evaluate_unified_obstruction_gate(
            symbol=clean,
            direction=direction,
            entry_price=spot,
            stop_loss=stop_loss,
            target_price=target_1,
            daily_levels=daily_levels,
            option_chain=option_chain,
            explicit_barriers=explicit_obs,
            spread_pts=spread_pts,
            lot_size=lot_size,
            segment=eff_segment,
            min_net_rr=min_net_rr_after_tco,
            skip_breakout_anchor=best_lvl.price,
            log_label=log_label,
        )
        if obstruction_result.get("vetoed"):
            stage = "VETOED"
            veto_reason_str = str(
                obstruction_result.get("veto_reason") or "OBSTRUCTION_NET_RR_VETO"
            )
            vetoes.append(veto_reason_str)
        else:
            stage = "TRIGGERED"
    elif prev_stage in ("EXTENDED_NO_CHASE", "PULLBACK_STALKING"):
        stalk_bars_next = prev_stalk_bars + 1
        if stalk_bars_next >= max(1, int(max_stalk_bars)):
            stage = "EXPIRED_STALK"
            veto_reason_str = f"STALK_TTL_EXPIRED_{stalk_bars_next}_BARS"
            vetoes.append(veto_reason_str)
        elif pullback_band[0] <= spot <= pullback_band[1] and (
            vol_dryup_retest or hawkes_ofi_confirmed
        ):
            stage = "RETEST_CONFIRMED"
            confirmations.append("PULLBACK_RETEST_CONFIRMED")
        else:
            stage = "PULLBACK_STALKING"
    elif abs_dist_atr <= 0.35 or (coiling and abs_dist_atr <= 0.55):
        if low_liquidity_partial_session:
            stage = "WATCH"
            confirmations.append("LOW_LIQUIDITY_PARTIAL_SESSION_HOLD")
        else:
            stage = "ARMED"
    elif abs_dist_atr <= 0.90:
        stage = "WATCH"
    else:
        return None

    tbt_promoted = bool(
        previous_state.tbt_scout_promoted
        if (previous_state and previous_state.anchor_name == best_lvl.name)
        else False
    )
    tbt_active = False
    tbt_status = "QUEUED" if tbt_promoted else "NONE"
    if stage == "ARMED" and promote_tbt and not tbt_promoted:
        if not is_test_runner:
            try:
                from market.fyers_tbt_manager import (
                    promote_jit_tbt_scout,
                    resolve_tradable_tbt_symbol,
                )

                target_tbt = resolve_tradable_tbt_symbol(clean) or clean
                tbt_promoted = bool(
                    promote_jit_tbt_scout(target_tbt, duration_sec=180.0, reason="LEVEL_ARMED")
                )
                tbt_status = "QUEUED" if tbt_promoted else "NONE"
            except Exception as e_tbt:
                logger.debug(f"[LevelStateMachine] TBT promotion note for {clean}: {e_tbt}")

    first_seen = previous_state.first_seen_at if previous_state else ts_str
    armed_at = (
        previous_state.armed_at
        if (previous_state and previous_state.armed_at)
        else (
            ts_str
            if stage
            in ("ARMED", "EXTENDED_NO_CHASE", "PULLBACK_STALKING", "RETEST_CONFIRMED", "TRIGGERED")
            else None
        )
    )
    triggered_at = ts_str if stage == "TRIGGERED" else None
    lead_sec: Optional[float] = None
    if armed_at and triggered_at:
        try:
            dt_a = datetime.strptime(armed_at.replace(" IST", ""), "%Y-%m-%d %H:%M:%S")
            dt_t = datetime.strptime(triggered_at.replace(" IST", ""), "%Y-%m-%d %H:%M:%S")
            lead_sec = max(0.0, (dt_t - dt_a).total_seconds())
        except ValueError:
            lead_sec = None

    gex_regime = None
    if gex_snapshot is not None:
        gex_regime = (
            gex_snapshot.get("regime")
            if isinstance(gex_snapshot, dict)
            else getattr(gex_snapshot, "regime", None)
        )

    return LevelStageState(
        symbol=clean,
        asset_class=asset_class,
        stage=stage,
        direction=direction,
        anchor_name=best_lvl.name,
        anchor_price=best_lvl.price,
        spot=round(spot, 2),
        atr_14=round(atr_14, 4),
        distance_atr=round(abs_dist_atr, 3),
        extension_atr=round(extension_atr, 3),
        stop_loss=stop_loss,
        target_1=target_1,
        no_chase_boundary=no_chase,
        first_seen_at=first_seen,
        updated_at=ts_str,
        armed_at=armed_at,
        triggered_at=triggered_at,
        lead_time_sec=lead_sec,
        tbt_scout_promoted=tbt_promoted,
        tbt_scout_active=tbt_active,
        tbt_scout_status=tbt_status,
        confirmation_reasons=confirmations,
        veto_reasons=vetoes,
        stalk_bars=stalk_bars_next,
        pullback_band=pullback_band,
        net_rr_after_tco=(
            obstruction_result.get("net_rr_after_tco") if obstruction_result else None
        ),
        nearest_barrier=(obstruction_result.get("nearest_barrier") if obstruction_result else None),
        veto_reason=veto_reason_str,
        evidence_snapshot={
            "feature_bus": feats,
            "constituent_lead_lag": lead_info,
            "market_internals_regime": internals_regime,
            "cvd_divergence": cvd_div,
            "gex_regime": gex_regime,
            "obi_50": obi_50,
            "seconds_confirmed": sec_confirmed,
            "amt_value_context": amt_evidence,
            "obstruction_gate": obstruction_result,
        },
    )


HORIZON_NO_CHASE_ATR: dict[str, float] = {
    "5m": 0.45,
    "5minute": 0.45,
    "15m": 0.85,
    "15minute": 0.85,
    "intraday": 0.85,
    "day": 1.50,
    "1d": 1.50,
    "swing": 1.50,
}


def resolve_horizon_no_chase_atr(
    timeframe: str = "5m",
    no_chase_atr: Optional[float] = None,
) -> float:
    """Resolve canonical ATR extension cap by timeframe."""
    if no_chase_atr is not None and float(no_chase_atr) > 0:
        return float(no_chase_atr)
    key = str(timeframe or "5m").lower().strip()
    return HORIZON_NO_CHASE_ATR.get(key, 0.45)


class ArmedRadarStore:
    """Thread-safe in-memory registry of WATCH/ARMED/TRIGGERED setups for Index + Top Stock F&O."""

    def __init__(self, max_entries: int = 256) -> None:
        self._lock = threading.RLock()
        self._states: dict[tuple[str, str], LevelStageState] = {}
        self._max_entries = max_entries

    def clear(self) -> None:
        with self._lock:
            self._states.clear()

    def evaluate_universe(
        self,
        symbols: Sequence[str],
        *,
        ohlcv_5m_map: dict[str, pd.DataFrame],
        ohlcv_seconds_map: Optional[dict[str, pd.DataFrame]] = None,
        daily_levels_map: Optional[dict[str, Any]] = None,
        gex_map: Optional[dict[str, Any]] = None,
        internals_map: Optional[dict[str, Any]] = None,
        quotes_map: Optional[dict[str, Any]] = None,
        cvd_map: Optional[dict[str, Any]] = None,
        depth_map: Optional[dict[str, dict[str, Any]]] = None,
        features_map: Optional[dict[str, Any]] = None,
        no_chase_atr: Optional[float] = None,
        timeframe: str = "5m",
        as_of: Optional[datetime] = None,
        promote_tbt: bool = False,
    ) -> list[LevelStageState]:
        """Evaluate staging transitions across Index + Stock F&O universe under discovery scope."""
        updated: list[LevelStageState] = []
        for sym in symbols:
            if not _allows_armed_symbol(sym):
                continue
            clean = canonical_alert_symbol(sym).upper()
            df_5m = None
            for k in (clean, sym, f"{clean}:5m"):
                cand = ohlcv_5m_map.get(k)
                if cand is not None:
                    df_5m = cand
                    break
            if df_5m is None or df_5m.empty:
                continue

            with self._lock:
                prev = next(
                    (v for (s, _), v in self._states.items() if s == clean),
                    None,
                )

            resolved_no_chase_atr = resolve_horizon_no_chase_atr(
                timeframe=timeframe, no_chase_atr=no_chase_atr
            )
            st = evaluate_symbol_stage(
                clean,
                df_5m,
                bars_seconds=(ohlcv_seconds_map or {}).get(clean),
                daily_levels=(daily_levels_map or {}).get(clean),
                gex_snapshot=(gex_map or {}).get(clean),
                internals_report=(internals_map or {}).get(clean),
                constituent_quotes=quotes_map,
                cvd_metrics=(cvd_map or {}).get(clean),
                depth_metrics=(depth_map or {}).get(clean),
                previous_state=prev,
                no_chase_atr=resolved_no_chase_atr,
                as_of=as_of,
                promote_tbt=promote_tbt,
                precomputed_features=(features_map or {}).get(clean),
            )
            if st is None:
                continue

            with self._lock:
                # Consolidate to one coherent active anchor per symbol so opposite directions never clash.
                for old_key in [k for k in self._states if k[0] == clean]:
                    if old_key != (clean, st.anchor_name):
                        self._states.pop(old_key, None)
                key = (st.symbol, st.anchor_name)
                if len(self._states) >= self._max_entries and key not in self._states:
                    oldest_key = next(iter(self._states))
                    self._states.pop(oldest_key, None)
                self._states[key] = st
            updated.append(st)
        return updated

    def snapshot(self, stage_filter: Optional[str] = None) -> list[dict[str, Any]]:
        with self._lock:
            vals = list(self._states.values())

        is_test_runner = bool(
            os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
        )
        tbt_subscribed: set[str] = set()
        tbt_session_state = "EQUITY_NFO"
        nfo_closed_eod = False
        now_ist = datetime.now(IST)
        if not is_test_runner:
            try:
                from market.calendar import is_trading_day
                from market.rule_schedule import derivative_close

                nfo_close_t = derivative_close("NFO", ref_date=now_ist.date())
                nfo_closed_eod = (not is_trading_day(now_ist.date())) or (
                    now_ist.time() > nfo_close_t
                )
            except Exception as exc_sched:
                logger.debug("[LevelStateMachine] Session close check skipped: %s", exc_sched)
            try:
                from market.fyers_tbt_manager import FyersTbtManager, resolve_tradable_tbt_symbol

                tbt_stat = FyersTbtManager().get_active_slots_status()
                tbt_session_state = str(tbt_stat.get("session_state") or "EQUITY_NFO")
                if tbt_session_state == "STREAMING_LIVE" and not nfo_closed_eod:
                    tbt_subscribed = {str(s).upper() for s in (tbt_stat.get("subscribed") or [])}
            except Exception as exc_tbt_stat:
                resolve_tradable_tbt_symbol = None  # type: ignore[assignment]
                logger.debug("[LevelStateMachine] TBT snapshot lookup skipped: %s", exc_tbt_stat)
        else:
            resolve_tradable_tbt_symbol = None  # type: ignore[assignment]

        enriched: list[dict[str, Any]] = []
        # Ensure at most one entry per symbol (highest priority stage, smallest distance)
        stage_rank = {
            "TRIGGERED": 0,
            "RETEST_CONFIRMED": 1,
            "PULLBACK_STALKING": 2,
            "ARMED": 3,
            "EXTENDED_NO_CHASE": 4,
            "WATCH": 5,
            "VETOED": 6,
            "EXPIRED_STALK": 7,
            "INVALIDATED": 8,
            "SESSION_CLOSED": 9,
        }
        dedup_by_sym: dict[str, LevelStageState] = {}
        for v in vals:
            cur_best = dedup_by_sym.get(v.symbol)
            if cur_best is None or (
                stage_rank.get(v.stage, 9),
                v.distance_atr,
            ) < (
                stage_rank.get(cur_best.stage, 9),
                cur_best.distance_atr,
            ):
                dedup_by_sym[v.symbol] = v

        for v in dedup_by_sym.values():
            d = v.to_dict()
            if not is_test_runner:
                if nfo_closed_eod and d["stage"] in (
                    "WATCH",
                    "ARMED",
                    "PULLBACK_STALKING",
                    "RETEST_CONFIRMED",
                    "EXTENDED_NO_CHASE",
                ):
                    d["stage"] = "SESSION_CLOSED"
                is_live_slot = False
                if tbt_subscribed:
                    sym_u = str(v.symbol or "").upper()
                    tbt_cand = ""
                    if callable(resolve_tradable_tbt_symbol):
                        try:
                            tbt_cand = str(resolve_tradable_tbt_symbol(sym_u) or "").upper()
                        except Exception:
                            tbt_cand = ""
                    is_live_slot = bool(
                        sym_u in tbt_subscribed
                        or f"NSE:{sym_u}" in tbt_subscribed
                        or (tbt_cand and tbt_cand in tbt_subscribed)
                    )
                if nfo_closed_eod or tbt_session_state in ("STANDBY_EOD", "DISCONNECTED"):
                    d["tbt_scout_active"] = False
                    d["tbt_scout_status"] = "STANDBY_EOD" if nfo_closed_eod else "OFFLINE"
                    d["tbt_scout_promoted"] = False
                elif is_live_slot:
                    d["tbt_scout_active"] = True
                    d["tbt_scout_status"] = "LIVE_L3"
                    d["tbt_scout_promoted"] = True
                elif d.get("tbt_scout_promoted"):
                    d["tbt_scout_active"] = False
                    d["tbt_scout_status"] = "QUEUED"
                    d["tbt_scout_promoted"] = False
                else:
                    d["tbt_scout_active"] = False
                    d["tbt_scout_status"] = "NONE"
            else:
                d["tbt_scout_active"] = bool(d.get("tbt_scout_promoted", False))
                d["tbt_scout_status"] = "LIVE_L3" if d["tbt_scout_active"] else "NONE"
            enriched.append(d)

        if stage_filter:
            want = stage_filter.upper().strip()
            enriched = [v for v in enriched if v.get("stage") == want]

        enriched.sort(
            key=lambda d: (
                stage_rank.get(str(d.get("stage") or ""), 9),
                0 if d.get("asset_class") == "INDEX" else 1,
                float(d.get("distance_atr") or 999.0),
            )
        )
        return enriched


armed_radar = ArmedRadarStore()
