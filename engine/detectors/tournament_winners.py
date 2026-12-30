"""
engine/detectors/tournament_winners.py
──────────────────────────────────────
Live, strictly causal, symmetric (Bull/Bear) wrappers around the top-ranked
purged walk-forward tournament pullback & trap-fade detectors:
  1. ``VWAP_PULLBACK`` (+0.043R OOS, n=167)
  2. ``GAME_THEORY_TRAP_FADE`` (+0.012R OOS, n=406)

Zero duplicated signal math: delegates directly to ``engine.detector_tournament``
causal signal generators and SSOT ``analysis.technical.atr_array`` / ``market.ohlcv_utils``.
Prefix-invariant: checks ONLY the latest completed/current bar ``len(df) - 1``.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any, Optional

import numpy as np
import pandas as pd

from analysis.technical import atr_array
from config.constants import IST_ZONE as IST
from engine.alert_identity import canonical_alert_symbol, generate_alert_id
from engine.alert_model import AutoAlert
from engine.option_resolver import (
    build_spot_anchored_option_overlay,
    is_index_symbol,
    resolve_option_contract,
)
from market.ohlcv_utils import normalize_ohlcv_df

logger = logging.getLogger("chanakya.detectors.tournament_winners")


def _is_test_env() -> bool:
    return bool(
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or "PYTEST_CURRENT_TEST" in os.environ
    )


def _prepare_bars(df: Optional[pd.DataFrame], min_bars: int) -> Optional[pd.DataFrame]:
    if df is None or len(df) < min_bars:
        return None
    norm = normalize_ohlcv_df(df)
    if norm is None or len(norm) < min_bars:
        return None
    req = ("open", "high", "low", "close")
    if any(c not in norm.columns for c in req):
        return None
    if "volume" not in norm.columns:
        return None
    return norm


def _latest_atr(bars: pd.DataFrame, period: int = 14) -> float:
    arr = atr_array(
        bars["high"].to_numpy(dtype=float),
        bars["low"].to_numpy(dtype=float),
        bars["close"].to_numpy(dtype=float),
        period=period,
    )
    if arr is None or len(arr) == 0:
        return 0.0
    val = float(arr[-1])
    return val if np.isfinite(val) and val > 0 else 0.0


def _build_winner_alert(
    *,
    alert_type: str,
    symbol: str,
    direction: str,
    exchange: str,
    timeframe: str,
    ltp: float,
    stop_loss: float,
    atr: float,
    summary: str,
    headline_prefix: str,
    confidence: int,
    now_dt: datetime,
    extra_metrics: Optional[dict[str, Any]] = None,
) -> Optional[AutoAlert]:
    is_bull = direction == "BULLISH"
    if (is_bull and stop_loss >= ltp) or (not is_bull and stop_loss <= ltp):
        return None
    risk = abs(ltp - stop_loss)
    if risk <= 0:
        return None

    t1 = round(ltp + (2.0 * risk if is_bull else -2.0 * risk), 2)
    t2 = round(ltp + (4.0 * risk if is_bull else -4.0 * risk), 2)
    t3 = round(ltp + (6.0 * risk if is_bull else -6.0 * risk), 2)
    no_chase = round(ltp + (0.35 * risk if is_bull else -0.35 * risk), 2)

    clean_sym = canonical_alert_symbol(symbol)
    is_idx = is_index_symbol(clean_sym)
    resolved_opt = None
    if is_idx:
        try:
            resolved_opt = resolve_option_contract(
                symbol=clean_sym,
                spot=ltp,
                direction=direction,
                underlying_sl=stop_loss,
                underlying_target=t1,
                prefer_options=True,
                require_listed_contract=not _is_test_env(),
            )
        except Exception as exc_opt:
            logger.debug(
                "[%s] Option resolution skipped for %s: %s", alert_type, clean_sym, exc_opt
            )

    metrics: dict[str, Any] = {
        "spot": round(ltp, 2),
        "atr_14": round(atr, 2),
        "timeframe": timeframe,
        "risk_reward_ratio": 2.0,
        "target_1": t1,
        "target_2": t2,
        "target_3": t3,
        "no_chase_limit": no_chase,
        "signals": [alert_type, direction],
        "trigger_confirmed": True,
        "has_flow": False,
        "provenance": "TEST" if _is_test_env() else "LIVE",
    }
    if extra_metrics:
        metrics.update(extra_metrics)

    act_plan: dict[str, Any] = {
        "action": "BUY_PULLBACK"
        if alert_type == "VWAP_PULLBACK" and is_bull
        else (
            "SELL_PULLBACK"
            if alert_type == "VWAP_PULLBACK"
            else ("FADE_BEAR_TRAP" if is_bull else "FADE_BULL_TRAP")
        ),
        "entry_price": round(ltp, 2),
        "stop_loss": round(stop_loss, 2),
        "target_1": t1,
        "target_2": t2,
        "target_3": t3,
        "no_chase_boundary": no_chase,
        "risk_reward": "1:2.0",
    }
    if resolved_opt is not None and getattr(resolved_opt, "entry_premium", 0) > 0:
        opt_m, opt_plan = build_spot_anchored_option_overlay(
            resolved_opt,
            clean_sym=clean_sym,
            spot=ltp,
            spot_sl=stop_loss,
            spot_target=t1,
        )
        metrics.update(opt_m)
        act_plan = opt_plan

    is_test = _is_test_env()
    return AutoAlert(
        alert_id=generate_alert_id(clean_sym, alert_type, variant=direction.lower()[:4]),
        alert_type=alert_type,
        stage="CONFIRMED",
        symbol=clean_sym,
        exchange="BFO"
        if (is_idx and clean_sym in ("SENSEX", "BANKEX"))
        else ("NFO" if is_idx else exchange),
        segment="FNO_INDEX" if is_idx else "FNO_STOCK",
        direction=direction,
        headline=f"{headline_prefix}: {clean_sym} {direction} @ ₹{ltp:,.1f} (SL ₹{stop_loss:,.1f}, T1 ₹{t1:,.1f})",
        summary=summary,
        ltp=round(ltp, 2),
        underlying_spot=round(ltp, 2),
        trigger_level=round(ltp, 2),
        stop_loss=round(stop_loss, 2),
        target_level=t1,
        no_chase_boundary=no_chase,
        confidence=confidence,
        created_at=now_dt.strftime("%Y-%m-%d %H:%M:%S IST"),
        triggered_at=now_dt.strftime("%Y-%m-%d %H:%M:%S IST"),
        is_live=not is_test,
        environment="TEST" if is_test else "LIVE",
        metrics=metrics,
        actionable_plan=act_plan,
    )


def detect_vwap_pullback(
    symbol: str,
    df: Optional[pd.DataFrame],
    ltp: float,
    exchange: str = "NSE",
    *,
    timeframe: str = "5m",
    now_dt: Optional[datetime] = None,
) -> list[AutoAlert]:
    """Symmetric causal session-VWAP + EMA20 pullback reclaim on the latest bar only."""
    if ltp <= 0:
        return []
    bars = _prepare_bars(df, min_bars=25)
    if bars is None:
        return []
    from engine.detector_tournament import _signals_vwap_pullback

    last_idx = len(bars) - 1
    atr = _latest_atr(bars)
    if atr <= 0:
        return []
    ref_dt = now_dt or datetime.now(IST)
    alerts: list[AutoAlert] = []
    for direction in ("BULLISH", "BEARISH"):
        hits = _signals_vwap_pullback(bars, direction=direction)
        if not hits or hits[-1] != last_idx:
            continue
        is_bull = direction == "BULLISH"
        anchor = (
            float(bars["low"].iloc[-2:].min()) if is_bull else float(bars["high"].iloc[-2:].max())
        )
        sl = round(anchor - 0.35 * atr if is_bull else anchor + 0.35 * atr, 2)
        alert = _build_winner_alert(
            alert_type="VWAP_PULLBACK",
            symbol=symbol,
            direction=direction,
            exchange=exchange,
            timeframe=timeframe,
            ltp=float(ltp),
            stop_loss=sl,
            atr=atr,
            headline_prefix="VWAP PULLBACK RECLAIM",
            summary=(
                f"Causal session-VWAP + EMA20 pullback reclaim ({direction}) on {canonical_alert_symbol(symbol)} "
                f"({timeframe}); structural SL ₹{sl:,.1f} (beyond 2-bar pivot + 0.35x ATR)."
            ),
            confidence=82,
            now_dt=ref_dt,
        )
        if alert is not None:
            alerts.append(alert)
    return alerts


def detect_game_theory_trap_fade(
    symbol: str,
    df: Optional[pd.DataFrame],
    ltp: float,
    exchange: str = "NSE",
    *,
    timeframe: str = "5m",
    now_dt: Optional[datetime] = None,
) -> list[AutoAlert]:
    """Symmetric causal trapped-breakout fade on the latest bar only."""
    if ltp <= 0:
        return []
    bars = _prepare_bars(df, min_bars=16)
    if bars is None:
        return []
    from engine.detector_tournament import _signals_game_theory_trap_fade

    last_idx = len(bars) - 1
    atr = _latest_atr(bars)
    if atr <= 0:
        return []
    ref_dt = now_dt or datetime.now(IST)
    alerts: list[AutoAlert] = []
    # Restrict evaluation to the trailing window ending at last_idx for O(1) latency
    tail_bars = bars.iloc[max(0, len(bars) - 32) :]
    tail_last = len(tail_bars) - 1
    for direction in ("BULLISH", "BEARISH"):
        hits = _signals_game_theory_trap_fade(tail_bars, direction=direction)
        if not hits or hits[-1] != tail_last:
            continue
        is_bull = direction == "BULLISH"
        sweep_ext = (
            float(bars["low"].iloc[last_idx]) if is_bull else float(bars["high"].iloc[last_idx])
        )
        sl = round(sweep_ext - 0.25 * atr if is_bull else sweep_ext + 0.25 * atr, 2)
        alert = _build_winner_alert(
            alert_type="GAME_THEORY_TRAP_FADE",
            symbol=symbol,
            direction=direction,
            exchange=exchange,
            timeframe=timeframe,
            ltp=float(ltp),
            stop_loss=sl,
            atr=atr,
            headline_prefix="TRAP FADE REVERSAL",
            summary=(
                f"Causal game-theory trapped-breakout fade ({direction}) on {canonical_alert_symbol(symbol)} "
                f"({timeframe}); SL ₹{sl:,.1f} beyond sweep extreme + 0.25x ATR."
            ),
            confidence=80,
            now_dt=ref_dt,
        )
        if alert is not None:
            alerts.append(alert)
    return alerts
