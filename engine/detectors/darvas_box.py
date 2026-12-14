"""
engine/detectors/darvas_box.py — Institutional Darvas Box Breakout/Breakdown Detector
====================================================================================
Wraps `analysis.darvas_box.detect_darvas_boxes` cleanly across FNO_INDEX,
FNO_STOCK, and EQUITY segments with:
  - Strict anti-FOMO chase rejection (`is_chased` drops runaway breakouts)
  - Volume/delta honesty (`volume_verified` checked on real OHLCV/CVD volume)
  - Option contract resolution via `resolve_option_contract` + spot-anchored overlay
  - Causal deterministic alert identity (`generate_alert_id`)
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import TYPE_CHECKING, Any, Optional, Union
from zoneinfo import ZoneInfo

import pandas as pd

from analysis.darvas_box import detect_darvas_boxes
from engine.alert_identity import canonical_alert_symbol, generate_alert_id
from engine.alert_model import AutoAlert
from engine.option_resolver import (
    build_spot_anchored_option_overlay,
    is_index_symbol,
    resolve_option_contract,
)
from engine.position_sizer import get_lot_size

if TYPE_CHECKING:
    from engine.detection_context import DetectionContext

logger = logging.getLogger("chanakya.detectors.darvas_box")
IST = ZoneInfo("Asia/Kolkata")


def detect_darvas_box_setups(
    ctx_or_symbol: Union[DetectionContext, str],
    df: Optional[pd.DataFrame] = None,
    ltp: float = 0.0,
    exchange: str = "NSE",
    timeframe: str = "15m",
    quotes_map: Optional[dict[str, Any]] = None,
) -> list[AutoAlert]:
    """Scan for accepted or tightly coiling Darvas Box continuation setups."""
    if not isinstance(ctx_or_symbol, str):
        ctx = ctx_or_symbol
        clean_sym = canonical_alert_symbol(ctx.canonical_symbol or ctx.symbol)
        exchange = ctx.exchange
        ltp = float(ctx.ltp or 0.0)
        df = (
            ctx.candles_15m
            if ctx.candles_15m is not None and len(ctx.candles_15m) >= 15
            else (
                ctx.candles_5m
                if ctx.candles_5m is not None and len(ctx.candles_5m) >= 15
                else ctx.candles_daily
            )
        )
    else:
        clean_sym = canonical_alert_symbol(ctx_or_symbol)

    is_test = (
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or "PYTEST_CURRENT_TEST" in os.environ
    )

    if (df is None or len(df) < 15) and not is_test:
        try:
            from engine.market_data_bus import get_ohlcv_cached_first

            is_intra = timeframe in ("5m", "15m", "1h", "intraday")
            df = get_ohlcv_cached_first(
                clean_sym,
                exchange=exchange,
                interval=timeframe,
                days=7 if is_intra else 120,
                min_bars=15,
            )
        except Exception as e_hist:
            logger.debug(f"[darvas_box] OHLCV fetch failed for {clean_sym}: {e_hist}")
            return []

    if df is None or len(df) < 15:
        return []

    if ltp <= 0:
        try:
            ltp = float(df["close"].iloc[-1])
        except Exception:
            return []

    if ltp <= 0:
        return []

    boxes = detect_darvas_boxes(df, symbol=clean_sym)
    alerts: list[AutoAlert] = []
    now_iso = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    is_idx = is_index_symbol(clean_sym)
    stock_lot = get_lot_size(clean_sym)

    for dir_key in ("BULLISH", "BEARISH"):
        rep = boxes.get(dir_key)
        if rep is None:
            continue

        # Enforce anti-FOMO chase block and valid R:R
        if rep.is_chased or rep.risk_reward_ratio < 1.8:
            continue

        is_bull = dir_key == "BULLISH"
        accepted_state = "BOX_BREAKOUT_ACCEPTED" if is_bull else "BOX_BREAKDOWN_ACCEPTED"
        if rep.state == accepted_state:
            stage = "CONFIRMED"
            conf = 82 + min(10, rep.stacked_box_count * 3 + (4 if rep.cvd_aligned else 0))
        elif rep.state == "BOX_COILING" and rep.is_tight_box and rep.stacked_box_count >= 1:
            stage = "EARLY_WARNING"
            conf = 74 + (4 if rep.volume_verified else 0)
        else:
            continue

        stop_loss = round(rep.trailing_stop, 2)
        target = round(rep.target_1, 2)
        trigger = round(rep.box_top if is_bull else rep.box_bottom, 2)
        if is_bull and not (target > ltp > stop_loss):
            continue
        if (not is_bull) and not (target < ltp < stop_loss):
            continue

        resolved_opt = None
        if is_idx or stock_lot > 1:
            try:
                resolved_opt = resolve_option_contract(
                    symbol=clean_sym,
                    spot=ltp,
                    direction=dir_key,
                    underlying_sl=stop_loss,
                    underlying_target=target,
                    prefer_options=True,
                    require_listed_contract=True,
                )
            except Exception as e_opt:
                logger.debug(f"[darvas_box] Option resolution failed for {clean_sym}: {e_opt}")

        has_opt = resolved_opt is not None and getattr(resolved_opt, "entry_premium", 0) > 0
        metrics: dict[str, Any] = {
            "spot": ltp,
            "darvas_state": rep.state,
            "box_top": rep.box_top,
            "box_bottom": rep.box_bottom,
            "box_height_pct": rep.box_height_pct,
            "stacked_box_count": rep.stacked_box_count,
            "trailing_stop": stop_loss,
            "target_1": rep.target_1,
            "target_2": rep.target_2,
            "risk_reward_ratio": rep.risk_reward_ratio,
            "volume_ratio": rep.volume_ratio,
            "volume_verified": rep.volume_verified,
            "cvd_aligned": rep.cvd_aligned,
            "timeframe": timeframe,
        }

        act_plan = None
        if has_opt:
            opt_metrics, act_plan = build_spot_anchored_option_overlay(
                resolved_opt,
                clean_sym=clean_sym,
                spot=ltp,
                spot_sl=stop_loss,
                spot_target=target,
            )
            metrics.update(opt_metrics)
            headline = (
                f"📦 DARVAS {rep.state}: {resolved_opt.contract_symbol} @ ₹{resolved_opt.entry_premium:,.1f} "
                f"(Box ₹{rep.box_bottom:,.1f}–₹{rep.box_top:,.1f}, {rep.stacked_box_count}x stack)"
            )
        else:
            headline = (
                f"📦 DARVAS {rep.state}: {clean_sym} {'LONG' if is_bull else 'SHORT'} @ ₹{ltp:,.1f} "
                f"(Box ₹{rep.box_bottom:,.1f}–₹{rep.box_top:,.1f}, T1 ₹{target:,.1f})"
            )

        alerts.append(
            AutoAlert(
                alert_id=generate_alert_id(
                    clean_sym,
                    "DARVAS_BOX",
                    variant="bull" if is_bull else "bear",
                ),
                symbol=clean_sym,
                exchange=exchange,
                alert_type="DARVAS_BOX",
                direction=dir_key,
                stage=stage,
                ltp=ltp,
                underlying_spot=ltp,
                trigger_level=trigger,
                stop_loss=stop_loss,
                target_level=target,
                confidence=min(96, conf),
                headline=headline,
                summary=rep.summary,
                created_at=now_iso,
                metrics=metrics,
                actionable_plan=act_plan,
            )
        )

    return alerts


class DarvasBoxDetector:
    """Class wrapper conforming to BaseDetector protocol."""

    detector_slug: str = "darvas_box"
    detector_name: str = "Institutional Symmetric Darvas Box Detector"
    supported_segments: tuple[str, ...] = ("FNO_INDEX", "FNO_STOCK", "EQUITY")

    def detect(self, ctx: DetectionContext) -> list[AutoAlert]:
        return detect_darvas_box_setups(ctx)
