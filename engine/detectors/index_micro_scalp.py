"""
engine/detectors/index_micro_scalp.py
─────────────────────────────────────
Autonomous 1-Minute & 3-Minute Micro-Breakout Option Scalper for Indian Index Options (NSE/NFO & BSE/BFO).

Detects rapid, high-velocity intraday breakouts directly on index option strikes (NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY, SENSEX):
  1. OPTION_1MIN_BREAKOUT:
     - Option premium breaches horizontal pivot / micro-resistance on expanding volume.
     - 1-minute close confirmation above trigger level (or sub-minute live breakout drive).
     - Invalidation Stop: Pegged tightly to prior 1m/3m swing low / micro base (10–14 pts on NIFTY, 25–40 pts on BANKNIFTY).
  2. SPOT_MICRO_CHUCH_EXPANSION:
     - Spot executes a micro Change-of-Character (CHoCH) slicing prior 1m swing support (PE) or resistance (CE).
     - Instant predatory interception without waiting for lagging 5-minute candle aggregation.
  3. Actionable Multi-Target Blueprint:
     - Clear entry criteria: "Buy above ₹X (1-min close confirmation)"
     - Stop Loss: ₹Y (Strict invalidation floor)
     - Target 1 (+1.0R): Scale 50% & Move SL to Cost (Zero Risk)
     - Target 2 (+2.0R): Scale 25%
     - Target 3 (+3.0R+): Trailing runner via 1m 9-EMA
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, time as dtime
from typing import Any, Optional

import pandas as pd

from engine.alert_identity import generate_alert_id, canonical_alert_symbol
from engine.alert_model import AutoAlert, ActionableBlueprint

from config.constants import FNO_INDEX_ROOTS, IST_ZONE as IST

logger = logging.getLogger("chanakya.detectors.index_micro_scalp")

_INDEX_SYMBOLS = FNO_INDEX_ROOTS


def detect_index_micro_scalp(
    underlying: str,
    spot: float,
    chain: list[Any],
    ohlcv_1m: Optional[pd.DataFrame] = None,
    ohlcv_3m: Optional[pd.DataFrame] = None,
    ohlcv_5m: Optional[pd.DataFrame] = None,
    vwap: Optional[float] = None,
    day_high: Optional[float] = None,
    day_low: Optional[float] = None,
    ref_time: Optional[datetime] = None,
    ignore_time_gate: bool = False,
) -> list[AutoAlert]:
    """
    Scans liquid index ATM/ITM option strikes for high-velocity 1m/3m micro-breakout setups.

    Returns AutoAlert objects with alert_type="INDEX_MICRO_SCALP".
    """
    clean_sym = canonical_alert_symbol(underlying)
    if clean_sym not in _INDEX_SYMBOLS or spot <= 0 or not chain:
        return []

    now_dt = ref_time or datetime.now(IST)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=IST)
    else:
        now_dt = now_dt.astimezone(IST)
    curr_time = now_dt.time()
    session_date = now_dt.strftime("%Y%m%d")

    # Operating Window Gate: 09:18 - 15:15 IST
    is_test_runner = (
        ("PYTEST_CURRENT_TEST" in os.environ)
        or (os.environ.get("CHANAKYA_TESTING") == "1")
        or (os.environ.get("DEPLOY_MODE") == "test")
    )
    if not is_test_runner and not ignore_time_gate:
        from market.rule_schedule import intraday_entry_cutoff

        _ims_cutoff = intraday_entry_cutoff(now_dt.date(), is_derivative=True)
        if curr_time < dtime(9, 16) or curr_time > _ims_cutoff:
            return []
        # Midday Range Chop vs Trend Expansion Gate (11:15 - 13:15 IST):
        # 1-minute and 3-minute option breakouts during midday consolidation suffer high failure rates
        # when trapped inside the morning range.
        # EXEMPTION: Trend day expansions slicing Day Low (PE) or Day High (CE) with institutional thrust
        # are active directional runners and must NOT be blocked.
        if dtime(11, 15) <= curr_time <= dtime(13, 15):
            is_15m_vwap_break = False
            if ohlcv_1m is not None and len(ohlcv_1m) >= 16 and vwap and vwap > 0:
                try:
                    _w15_hi = float(ohlcv_1m["high"].iloc[-16:-1].max())
                    _w15_lo = float(ohlcv_1m["low"].iloc[-16:-1].min())
                    is_15m_vwap_break = bool(
                        (spot > vwap and spot > _w15_hi) or (spot < vwap and spot < _w15_lo)
                    )
                except Exception:
                    is_15m_vwap_break = False
            is_trend_expansion = bool(
                (day_low and day_low > 0 and spot <= day_low * 1.0010)
                or (day_high and day_high > 0 and spot >= day_high * 0.9990)
                or is_15m_vwap_break
            )
            if not is_trend_expansion:
                logger.debug(
                    f"[IndexMicroScalp] Midday chop window active (11:15-13:15 IST) for {clean_sym}. "
                    f"1m micro-scalps within range prohibited to avoid theta bleed."
                )
                return []

        # Wide CPR Range-Chop Guard:
        # If daily CPR is wide (width >= 0.35%) and spot is trapped between Camarilla L3 and H3,
        # 1-minute directional breakouts suffer high false-breakout rates and theta chop.
        try:
            from engine.daily_levels import get_daily_levels

            dl = get_daily_levels(clean_sym)
            if dl:
                cpr = dl.cpr or {}
                cam = dl.camarilla or {}
                is_wide_cpr = cpr.get("is_wide", False) or (
                    float(cpr.get("width_pct", 0.0) or 0.0) >= 0.35
                )
                cam_h3 = float(cam.get("h3", 0.0) or 0.0)
                cam_l3 = float(cam.get("l3", 0.0) or 0.0)
                if is_wide_cpr and cam_h3 > 0 and cam_l3 > 0 and (cam_l3 <= spot <= cam_h3):
                    logger.debug(
                        f"[IndexMicroScalp] Wide CPR chop zone active for {clean_sym} "
                        f"(Spot ₹{spot:,.1f} trapped between L3 ₹{cam_l3:,.1f} and H3 ₹{cam_h3:,.1f}). "
                        f"1m micro-scalp breakout suppressed to avoid range chop."
                    )
                    return []
        except Exception as e_dl:
            logger.debug(f"[IndexMicroScalp] Wide CPR check skipped for {clean_sym}: {e_dl}")

    is_bse = clean_sym in ("SENSEX", "BANKEX")
    opt_exchange = "BFO" if is_bse else "NFO"
    effective_vwap = vwap if (vwap and vwap > 0) else spot

    step_val = (
        25.0
        if clean_sym == "MIDCPNIFTY"
        else (100.0 if clean_sym in ("BANKNIFTY", "SENSEX", "BANKEX") else 50.0)
    )

    # Resolve lot size (effective-dated via active chain expiry)
    _exp_hint = None
    if chain:
        _exp_hint = getattr(chain[0], "expiry", None) or (
            chain[0].get("expiry") if isinstance(chain[0], dict) else None
        )
    try:
        from market.instruments import get_fno_lot_size

        lot_sz = get_fno_lot_size(clean_sym, expiry_date=_exp_hint) or 1
    except Exception:
        from market.rule_schedule import effective_lot_size

        lot_sz = effective_lot_size(
            clean_sym,
            expiry_date=_exp_hint,
            default_lot=(65 if clean_sym == "NIFTY" else (30 if clean_sym == "BANKNIFTY" else 1)),
        )

    # Collect liquid ATM & 1-to-2 strike ITM contracts
    min_vol = 500 if clean_sym in ("MIDCPNIFTY", "FINNIFTY", "SENSEX", "BANKEX") else 1000
    min_oi = 800 if clean_sym in ("MIDCPNIFTY", "FINNIFTY", "SENSEX", "BANKEX") else 2000
    min_prem = 15.0 if clean_sym in ("MIDCPNIFTY", "FINNIFTY") else 25.0

    # Early session liquidity relaxation: In the opening 10-20 minutes, option contracts
    # have not accumulated midday volume/OI yet. Graduate thresholds dynamically:
    _session_minute = (curr_time.hour * 60 + curr_time.minute) - (9 * 60 + 15)
    if _session_minute <= 10:  # 09:15–09:25 IST: early opening momentum
        min_vol = max(50, int(min_vol * 0.20))
        min_oi = max(100, int(min_oi * 0.25))
    elif _session_minute <= 20:  # 09:25–09:35 IST
        min_vol = max(100, int(min_vol * 0.40))
        min_oi = max(200, int(min_oi * 0.50))

    valid_contracts: list[Any] = [
        c
        for c in chain
        if abs(getattr(c, "strike", 0.0) - spot) / max(1.0, spot) <= 0.015
        and getattr(c, "last_price", 0.0) >= min_prem
        and getattr(c, "volume", 0) >= min_vol
        and getattr(c, "oi", 0) >= min_oi
    ]
    if not valid_contracts:
        return []

    # Sort candidates by volume/OI and optimal moneyness (prioritize 1-strike ITM and ATM)
    def _rank_contract(c: Any) -> float:
        c_strk = float(getattr(c, "strike", 0.0) or 0.0)
        c_v = int(getattr(c, "volume", 0) or 0)
        c_o = int(getattr(c, "oi", 0) or 1)
        dist = abs(c_strk - spot)
        v_oi = c_v / max(1, c_o)
        opt_t = getattr(c, "option_type", "")

        # ITM preference bonus
        itm_bonus = 0.0
        if opt_t == "PE" and c_strk > spot and dist <= (step_val * 2.1):
            itm_bonus = 20.0
        elif opt_t == "CE" and c_strk < spot and dist <= (step_val * 2.1):
            itm_bonus = 20.0
        elif dist <= (step_val * 0.6):
            itm_bonus = 15.0

        from engine.detectors.index_directional_core import (
            compute_index_contract_precision_adjustment,
        )

        precision_adj = compute_index_contract_precision_adjustment(
            c, spot=spot, clean_sym=clean_sym, now_dt=ref_time
        )
        return (
            itm_bonus
            + (v_oi * 8.0)
            + (min(10.0, c_v / 1000.0))
            - (dist / max(1.0, step_val) * 5.0)
            + precision_adj
        )

    valid_contracts.sort(key=_rank_contract, reverse=True)

    # Top candidates: up to 2 calls and 2 puts
    top_ces = [c for c in valid_contracts if getattr(c, "option_type", "") == "CE"][:2]
    top_pes = [c for c in valid_contracts if getattr(c, "option_type", "") == "PE"][:2]
    candidate_contracts = top_ces + top_pes

    results: list[AutoAlert] = []

    # Detect spot micro-structure
    spot_chg_from_high = (
        ((day_high - spot) / max(1.0, day_high) * 100.0) if (day_high and day_high > 0) else 0.0
    )
    spot_chg_from_low = (
        ((spot - day_low) / max(1.0, day_low) * 100.0) if (day_low and day_low > 0) else 0.0
    )

    # Spot is flushing only if trading below VWAP with downward velocity, or significantly below VWAP
    is_spot_flushing = bool(
        (effective_vwap > 0 and spot < effective_vwap * 0.9992)
        or (effective_vwap > 0 and spot < effective_vwap and spot_chg_from_high >= 0.25)
    )
    # Spot is surging only if trading above VWAP with upward velocity, or significantly above VWAP
    is_spot_surging = bool(
        (effective_vwap > 0 and spot > effective_vwap * 1.0008)
        or (effective_vwap > 0 and spot > effective_vwap and spot_chg_from_low >= 0.25)
    )

    # Check recent candle momentum if available (1m, 3m, or 5m)
    bars_df = (
        ohlcv_1m
        if (ohlcv_1m is not None and len(ohlcv_1m) >= 2)
        else (
            ohlcv_3m
            if (ohlcv_3m is not None and len(ohlcv_3m) >= 2)
            else (ohlcv_5m if (ohlcv_5m is not None and len(ohlcv_5m) >= 2) else None)
        )
    )
    is_recent_momentum_bullish = False
    is_recent_momentum_bearish = False
    has_two_bar_confirm = False
    is_last_bar_green_reversal = False
    is_last_bar_red_reversal = False
    if bars_df is not None and len(bars_df) >= 2:
        try:
            last_two = bars_df.iloc[-2:]
            o1 = float(last_two.iloc[0]["open"])
            c1, c2 = float(last_two.iloc[0]["close"]), float(last_two.iloc[1]["close"])
            h1, l1 = float(last_two.iloc[0]["high"]), float(last_two.iloc[0]["low"])
            o2, h2, l2 = (
                float(last_two.iloc[1]["open"]),
                float(last_two.iloc[1]["high"]),
                float(last_two.iloc[1]["low"]),
            )
            bar_rng2 = max(0.01, h2 - l2)
            body_ratio2 = abs(c2 - o2) / bar_rng2
            lower_wick2 = (min(o2, c2) - l2) / bar_rng2
            upper_wick2 = (h2 - max(o2, c2)) / bar_rng2
            # Require genuine breakout/follow-through structure (>=30% body breaking prior bar extreme or higher close progression)
            if c2 > o2 and c2 > h1 and body_ratio2 >= 0.30:
                is_recent_momentum_bullish = True
                has_two_bar_confirm = True
            elif c2 > o2 and c2 > c1 and body_ratio2 >= 0.45:
                is_recent_momentum_bullish = True
            elif c2 < o2 and c2 < l1 and body_ratio2 >= 0.30:
                is_recent_momentum_bearish = True
                has_two_bar_confirm = True
            elif c2 < o2 and c2 < c1 and body_ratio2 >= 0.45:
                is_recent_momentum_bearish = True
            is_last_bar_green_reversal = bool(
                (c2 > o2 and c2 >= c1 and (body_ratio2 >= 0.30 or lower_wick2 >= 0.35))
                or (c2 > c1 and c1 > o1 and c2 > o2)
            )
            is_last_bar_red_reversal = bool(
                (c2 < o2 and c2 <= c1 and (body_ratio2 >= 0.30 or upper_wick2 >= 0.35))
                or (c2 < c1 and c1 < o1 and c2 < o2)
            )
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.detectors.index_micro_scalp] Non-fatal exception suppressed: {e_suppressed}"
            )

    _ims_lead_bull: dict[str, Any] = {}
    _ims_lead_bear: dict[str, Any] = {}
    if not is_test_runner and clean_sym in ("NIFTY", "BANKNIFTY"):
        try:
            from engine.feature_bus import evaluate_index_constituent_confluence

            _ims_lead_bull = evaluate_index_constituent_confluence(clean_sym, "BULLISH")
            _ims_lead_bear = evaluate_index_constituent_confluence(clean_sym, "BEARISH")
        except Exception as _e_ims_ll:
            logger.debug(f"[IndexMicroScalp] Constituent lead lookup skipped: {_e_ims_ll}")

    # Institutional Microstructure Layer: VPIN Toxicity + Developing POC Migration + Futures/Index Depth
    _ims_vpin_val: Optional[float] = None
    _ims_vpin_regime: Optional[str] = None
    _ims_vpin_bias: Optional[str] = None
    _ims_poc_mig: Optional[str] = None
    flow_bars = (
        ohlcv_5m
        if (ohlcv_5m is not None and len(ohlcv_5m) >= 6)
        else (bars_df if (bars_df is not None and len(bars_df) >= 6) else None)
    )
    if flow_bars is not None:
        try:
            _vsum = (
                float(flow_bars["volume"].astype(float).sum())
                if "volume" in flow_bars.columns
                else 0.0
            )
            if _vsum <= 0:
                from engine.index_flow_proxy import resolve_index_flow_dataframe

                _aug_ms, _, _ = resolve_index_flow_dataframe(
                    clean_sym, flow_bars, timeframe="5m", allow_rest_futures=False
                )
                if _aug_ms is not None:
                    flow_bars = _aug_ms
            if "volume" in flow_bars.columns and float(flow_bars["volume"].astype(float).sum()) > 0:
                from analysis.order_flow import compute_vpin
                from analysis.volume_profile import compute_developing_poc_migration

                _vp_res = compute_vpin(clean_sym, flow_bars)
                if _vp_res is not None:
                    _ims_vpin_val = round(float(getattr(_vp_res, "vpin", 0.0) or 0.0), 4)
                    _ims_vpin_regime = str(getattr(_vp_res, "toxicity_regime", "") or "")
                    _ims_vpin_bias = str(getattr(_vp_res, "directional_bias", "") or "").upper()
                _poc_res = compute_developing_poc_migration(flow_bars)
                if isinstance(_poc_res, dict) and _poc_res.get("poc_migration"):
                    _ims_poc_mig = str(_poc_res["poc_migration"])
        except Exception as _e_micro:
            logger.debug(
                f"[IndexMicroScalp] VPIN/POC enrichment skipped for {clean_sym}: {_e_micro}"
            )

    for c in candidate_contracts:
        try:
            c_strk = float(getattr(c, "strike", 0.0) or 0.0)
            c_opt = str(getattr(c, "option_type", "")).upper()
            c_ltp = float(getattr(c, "last_price", 0.0) or 0.0)
            c_vol = int(getattr(c, "volume", 0) or 0)
            c_oi = int(getattr(c, "oi", 0) or 1)
            c_pch = float(getattr(c, "pchange", 0.0) or getattr(c, "change_pct", 0.0) or 0.0)
            c_vol_oi = round(c_vol / max(1, c_oi), 2)
            c_sym = getattr(c, "symbol", f"{clean_sym}{int(c_strk)}{c_opt}")
            c_exp = getattr(c, "expiry", None) or getattr(c, "expiry_date", None) or session_date

            # Live Order-Book Spread & OBI Gate on target option / underlying book
            _c_bid = float(getattr(c, "bid", 0.0) or 0.0)
            _c_ask = float(getattr(c, "ask", 0.0) or 0.0)
            _live_spr_pct: Optional[float] = None
            _live_obi_val: Optional[float] = None
            if _c_bid > 0 and _c_ask >= _c_bid:
                _c_mid = (_c_bid + _c_ask) / 2.0
                if _c_mid > 0:
                    _live_spr_pct = round(((_c_ask - _c_bid) / _c_mid) * 100.0, 3)
            try:
                from market.order_book import get_depth_book

                _opt_book = get_depth_book(c_sym)
                _und_book = get_depth_book(clean_sym)
                _bk = (
                    _opt_book
                    if (_opt_book and (_opt_book.total_bid_qty + _opt_book.total_ask_qty) > 0)
                    else _und_book
                )
                if _bk and (_bk.total_bid_qty + _bk.total_ask_qty) > 0:
                    _live_obi_val = round(float(_bk.obi(n=5)), 4)
                    if _live_spr_pct is None and _bk.best_bid > 0 and _bk.best_ask >= _bk.best_bid:
                        _b_mid = (_bk.best_bid + _bk.best_ask) / 2.0
                        if _b_mid > 0:
                            _live_spr_pct = round(
                                ((_bk.best_ask - _bk.best_bid) / _b_mid) * 100.0, 3
                            )
            except Exception as e_suppressed:
                logger.debug(f"[index_micro_scalp] Non-fatal exception suppressed: {e_suppressed}")
            if _live_spr_pct is not None and _live_spr_pct > 2.2:
                continue
            if _live_obi_val is not None and c_vol_oi < 1.5:
                if c_opt == "CE" and _live_obi_val <= -0.45:
                    continue
                if c_opt == "PE" and _live_obi_val >= 0.45:
                    continue
            if (
                _ims_vpin_regime == "EXTREME_TOXICITY"
                and _ims_vpin_val
                and _ims_vpin_val >= 0.80
                and c_vol_oi < 2.0
            ):
                vpin_aligned = (c_opt == "CE" and _ims_vpin_bias == "BUY_DOMINATED") or (
                    c_opt == "PE" and _ims_vpin_bias == "SELL_DOMINATED"
                )
                if not vpin_aligned:
                    continue

            # Directional alignment check with spot
            if c_opt == "PE":
                if _ims_lead_bear.get("opposed"):
                    continue
                # Short-Squeeze / Bear-Trap Guard: Reject Puts if spot is at/above VWAP,
                # bouncing off session lows, printing green reversal bars, or facing bid-dominated STAGNANT_HIGH structure
                _stagnant_high_trap = _ims_poc_mig == "STAGNANT_HIGH" and (
                    (_live_obi_val is not None and _live_obi_val >= 0.12)
                    or (effective_vwap > 0 and spot >= effective_vwap * 0.9995)
                )
                _pe_rebound_confirmed = spot_chg_from_low >= 0.30 or (
                    spot_chg_from_low >= 0.12
                    and (
                        (effective_vwap > 0 and spot >= effective_vwap * 0.9995)
                        or (_live_obi_val is not None and _live_obi_val >= 0.10)
                        or is_last_bar_green_reversal
                        or is_recent_momentum_bullish
                    )
                )
                if (
                    is_spot_surging
                    or _pe_rebound_confirmed
                    or is_recent_momentum_bullish
                    or is_last_bar_green_reversal
                    or _stagnant_high_trap
                    or (effective_vwap > 0 and spot > effective_vwap)
                ):
                    continue
                if not is_spot_flushing and c_pch < 12.0 and c_vol_oi < 1.5:
                    continue
            elif c_opt == "CE":
                # Dynamic V-Reversal / Bottom Bounce Engine:
                # If spot has staged a structural bounce >= 0.28% off session low with bullish momentum,
                # permit the CE micro-breakout even if spot began below VWAP or lagging day constituents!
                is_v_reversal_thrust = (
                    spot_chg_from_low >= 0.28 and is_recent_momentum_bullish
                ) or (
                    effective_vwap > 0
                    and spot >= effective_vwap * 0.9995
                    and is_recent_momentum_bullish
                )
                if _ims_lead_bull.get("opposed") and not (
                    is_v_reversal_thrust and is_recent_momentum_bullish
                ):
                    continue
                _stagnant_low_trap = _ims_poc_mig == "STAGNANT_LOW" and (
                    (_live_obi_val is not None and _live_obi_val <= -0.12)
                    or (effective_vwap > 0 and spot <= effective_vwap * 1.0005)
                )
                _ce_pullback_confirmed = spot_chg_from_high >= 0.30 or (
                    spot_chg_from_high >= 0.15
                    and (
                        (effective_vwap > 0 and spot <= effective_vwap * 1.001)
                        or (_live_obi_val is not None and _live_obi_val <= -0.10)
                        or is_last_bar_red_reversal
                        or is_recent_momentum_bearish
                    )
                )
                if not is_v_reversal_thrust:
                    if (
                        is_spot_flushing
                        or _ce_pullback_confirmed
                        or is_recent_momentum_bearish
                        or is_last_bar_red_reversal
                        or _stagnant_low_trap
                        or (effective_vwap > 0 and spot < effective_vwap * 0.9985)
                    ):
                        continue
                if (
                    not is_spot_surging
                    and not is_v_reversal_thrust
                    and c_pch < 12.0
                    and c_vol_oi < 1.5
                ):
                    continue

            # Net-After-Cost Calibrated Micro-Scalp Levels (Apr-2026 Charges + Spread Check)
            from engine.detectors.index_option_common import (
                score_micro_scalp_confidence,
            )

            pct_risk = 0.09 if clean_sym in ("NIFTY", "FINNIFTY", "MIDCPNIFTY") else 0.085
            min_risk = (
                6.0
                if clean_sym == "MIDCPNIFTY"
                else (10.0 if clean_sym in ("NIFTY", "FINNIFTY") else 24.0)
            )
            from engine.detectors.index_directional_core import compute_coherent_option_risk

            _coh_risk = compute_coherent_option_risk(
                clean_sym=clean_sym,
                direction="BULLISH"
                if str(getattr(c, "option_type", "")).upper() == "CE"
                else "BEARISH",
                spot=spot,
                opt_ltp=c_ltp,
                bid=_c_bid,
                ask=_c_ask,
                opt_delta=getattr(c, "delta", None),
                ohlcv_1m=ohlcv_1m,
                ohlcv_5m=ohlcv_5m,
                vwap=vwap,
                day_high=day_high,
                day_low=day_low,
                lot_sz=lot_sz,
                opt_exchange=opt_exchange,
                pct_risk=pct_risk,
                min_risk=min_risk,
                now_dt=ref_time,
                max_risk_pct=0.24,
            )
            trigger_level = _coh_risk["entry_anchor"]
            _cal_scalp = _coh_risk["cal_scalp"]
            if not _cal_scalp["passes_net_rr"]:
                continue

            sl_level = _cal_scalp["sl_premium"]
            risk_pts = _cal_scalp["calc_risk"]
            no_chase = round(trigger_level + (risk_pts * 0.35), 1)
            tgt0_5 = _cal_scalp["t0_5_premium"]
            tgt1 = _cal_scalp["t1_premium"]
            tgt2 = _cal_scalp["t2_premium"]
            tgt3 = _cal_scalp["t3_premium"]
            if (
                c_ltp <= 0
                or sl_level >= min(c_ltp, trigger_level)
                or tgt1 <= max(c_ltp, trigger_level)
                or (abs(trigger_level - c_ltp) / max(1.0, c_ltp)) > 0.035
            ):
                continue
            rr_val = round((tgt1 - trigger_level) / max(0.1, trigger_level - sl_level), 2)
            net_rr_str = _cal_scalp["net_rr_str"]

            micro_conf = score_micro_scalp_confidence(
                spot_aligned=(is_spot_flushing if c_opt == "PE" else is_spot_surging),
                c_vol_oi=c_vol_oi,
                c_pch=c_pch,
                spread_pct=_live_spr_pct,
                obi_val=_live_obi_val,
                vpin_val=_ims_vpin_val,
                vpin_regime=_ims_vpin_regime,
                poc_mig=_ims_poc_mig,
                constituent_aligned=bool(
                    (_ims_lead_bear if c_opt == "PE" else _ims_lead_bull).get("aligned")
                ),
                two_bar_confirmed=has_two_bar_confirm,
            )

            direction = "BEARISH" if c_opt == "PE" else "BULLISH"
            variant_slug = f"{c_opt.lower()}-{int(c_strk)}"
            alert_id = generate_alert_id(
                clean_sym,
                "index-micro-scalp",
                session_date=now_dt.date(),
                variant=variant_slug,
            )

            # Calculate underlying spot structural anchor (VWAP / swing barrier) + LTF fractal refinement
            if c_opt == "PE":
                # For Put option (bearish spot): Invalidation is spot reclaiming resistance or VWAP
                spot_sl = round(max(spot * 1.0018, effective_vwap), 1)
            else:
                # For Call option (bullish spot): Invalidation is spot dropping below support or VWAP
                spot_sl = round(min(spot * 0.9982, effective_vwap), 1)

            from engine.detectors.index_directional_core import refine_index_fractal_entry

            _fractal_scalp = refine_index_fractal_entry(
                clean_sym=clean_sym,
                direction=direction,
                spot=spot,
                underlying_spot_sl=spot_sl,
                htf_target=(
                    day_low
                    if (c_opt == "PE" and day_low and day_low > 0)
                    else (day_high if (day_high and day_high > 0) else None)
                ),
                df_ltf=bars_df,
                dynamic_spot_sl_floor=spot * 0.0012,
                opt_ltp=c_ltp,
                eff_delta=0.60,
                logger=logger,
            )
            if _fractal_scalp.get("refined_spot_sl", 0.0) > 0:
                spot_sl = _fractal_scalp["refined_spot_sl"]

            opt_action = "BUY PE" if c_opt == "PE" else "BUY CE"
            headline = f"⚡ {clean_sym} {int(c_strk)} {c_opt} 1m Micro Breakout"
            summary = (
                f"{clean_sym} {int(c_strk)} {c_opt} micro breakout ignited at ₹{c_ltp:,.1f}. "
                f"Buy above ₹{trigger_level:,.1f} (1-min close basis). SL ₹{sl_level:,.1f}, "
                f"T1 (+2R) ₹{tgt1:,.1f}, T2 (+3.5R) ₹{tgt2:,.1f}, Runner ₹{tgt3:,.1f}. High-Delta torque."
            )

            disaster_floor = round(max(1.0, trigger_level - (1.8 * risk_pts)), 1)
            actionable_blueprint = ActionableBlueprint(
                action=opt_action,
                entry_range=f"₹{trigger_level:,.1f} – ₹{no_chase:,.1f}",
                trigger_level=trigger_level,
                invalidation_stop=sl_level,
                target_1=tgt1,
                target_2=tgt2,
                runner_target=tgt3,
                risk_reward=f"1:{rr_val:.1f}",
                no_chase_boundary=no_chase,
                execution_style="BREAKOUT_STOP",
                lot_size=lot_sz,
                tactical_sl=f"₹{sl_level:,.1f} (1m close basis)",
                structural_spot_sl=f"{clean_sym} ₹{spot_sl:,.1f} Spot Invalidation",
                disaster_stop_floor=f"₹{disaster_floor:,.1f} (-1.8R hard exit)",
                dual_invalidation={
                    "tactical_option_sl": sl_level,
                    "structural_spot_sl": spot_sl,
                    "underlying_sl": spot_sl,
                    "disaster_floor": disaster_floor,
                },
                when_to_buy=f"Buy above ₹{trigger_level:,.1f} on 1-min candle close confirmation or limit bid on micro-pullback into ₹{trigger_level:,.1f}–₹{no_chase:,.1f}.",
                when_to_wait=f"DO NOT CHASE above ₹{no_chase:,.1f}. If premium exceeds ₹{no_chase:,.1f}, wait for 1m pullback retest into entry zone.",
                profit_rule=f"Institutional Blueprint: Scale 35% at +1.15R (₹{tgt0_5:,.1f}) -> compress risk; Book 40% at Target 1 (+2.0R: ₹{tgt1:,.1f}) -> Cost-BE; Book 25% at T2 (₹{tgt2:,.1f}) [1 lot: trail SL to Cost-BE at +1.15R, exit at T1/T2].",
                segment="FNO_INDEX",
                contract=c_sym,
                strike=c_strk,
                option_type=c_opt,
                expiry_date=str(c_exp),
                extra_details={
                    "micro_timeframe": "1m/3m",
                    "delta_estimate": round(0.60 if c_opt == "CE" else -0.60, 2),
                    "vol_oi_ratio": c_vol_oi,
                    "underlying_spot": spot,
                    "underlying_sl": spot_sl,
                    "structural_spot_sl": spot_sl,
                    "spot_invalidation_anchor": spot_sl,
                    "target_0_5": tgt0_5,
                    "target_3": tgt3,
                    "net_risk_reward": net_rr_str,
                    "fractal_blueprint": _fractal_scalp.get("fractal_blueprint"),
                    "fractal_limit_opt_entry": _fractal_scalp.get("limit_opt_entry"),
                },
            )

            # Build AutoAlert
            now_iso = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
            alert = AutoAlert(
                alert_id=alert_id,
                alert_type="INDEX_MICRO_SCALP",
                stage="IGNITED",
                symbol=clean_sym,
                exchange=opt_exchange,
                direction=direction,
                derivative_type="OPTION",
                is_live=not is_test_runner,
                environment="TEST" if is_test_runner else "LIVE",
                market_status="LIVE",
                headline=headline,
                summary=summary,
                ltp=c_ltp,
                trigger_level=trigger_level,
                target_level=tgt1,
                stop_loss=sl_level,
                initial_entry_premium=trigger_level,
                initial_stop_loss=sl_level,
                confidence=micro_conf,
                created_at=now_iso,
                actionable_plan=actionable_blueprint.to_dict(),
                metrics={
                    "strategy": "INDEX_MICRO_SCALP",
                    "signals": [
                        "OPTION_1MIN_BREAKOUT",
                        f"SPOT_{direction}_MOMENTUM",
                        *(["VWAP_ALIGNMENT"] if effective_vwap > 0 else []),
                        *(["DAY_LOW_BREAKDOWN"] if c_opt == "PE" and day_low > 0 else []),
                        *(["DAY_HIGH_BREAKOUT"] if c_opt == "CE" and day_high > 0 else []),
                        *(["VOL_OI_SURGE"] if c_vol_oi >= 1.2 else []),
                    ],
                    "spot": spot,
                    "vwap": effective_vwap,
                    "contract": c_sym,
                    "strike": c_strk,
                    "option_type": c_opt,
                    "entry_premium": trigger_level,
                    "stop_loss_premium": sl_level,
                    "target_1_premium": tgt1,
                    "target_2_premium": tgt2,
                    "target_3_premium": tgt3,
                    "risk_points": risk_pts,
                    "vol_oi_ratio": c_vol_oi,
                    "option_pchange": c_pch,
                    "underlying_spot": spot,
                    "underlying_sl": spot_sl,
                    "structural_spot_sl": spot_sl,
                    "spot_invalidation_anchor": spot_sl,
                    "lot_size": lot_sz,
                    "is_institutional_thrust": False,
                    "vpin": _ims_vpin_val,
                    "vpin_regime": _ims_vpin_regime,
                    "developing_poc_migration": _ims_poc_mig,
                    "obi_at_ignition": _live_obi_val,
                    "live_spread_pct": _live_spr_pct,
                    "fractal_blueprint": _fractal_scalp.get("fractal_blueprint"),
                    "fractal_entry_type": _fractal_scalp.get("entry_type"),
                    "has_micro_sweep": _fractal_scalp.get("has_micro_sweep"),
                    "has_micro_choch": _fractal_scalp.get("has_micro_choch"),
                    "fractal_limit_opt_entry": _fractal_scalp.get("limit_opt_entry"),
                },
                contract_symbol=c_sym,
                strike=c_strk,
                option_type=c_opt,
                underlying_spot=spot,
                underlying_sl=spot_sl,
                structural_spot_sl=spot_sl,
                tactical_sl=sl_level,
                disaster_stop_floor=disaster_floor,
                option_premium=c_ltp,
                lot_size=lot_sz,
                segment="FNO_INDEX",
                time_horizon="SCALP",
                entry_type="MOMENTUM_STOP_LIMIT",
                no_chase_boundary=no_chase,
            )
            results.append(alert)
        except Exception as e_c:
            logger.debug(
                f"[IndexMicroScalp] Error evaluating contract {getattr(c, 'symbol', '')}: {e_c}"
            )

    return results


def detect_fno_micro_scalp(
    underlying: str,
    spot: float,
    chain: list[Any],
    ohlcv_1m: Optional[pd.DataFrame] = None,
    ohlcv_3m: Optional[pd.DataFrame] = None,
    ohlcv_5m: Optional[pd.DataFrame] = None,
    vwap: Optional[float] = None,
    day_high: Optional[float] = None,
    day_low: Optional[float] = None,
    spot_open: Optional[float] = None,
    spot_change_pct: Optional[float] = None,
    ref_time: Optional[datetime] = None,
    ignore_time_gate: bool = False,
) -> list[AutoAlert]:
    """
    Scans liquid single-stock F&O ATM/ITM option strikes for high-velocity 1m/3m micro-breakout setups.
    Specializes in opening catalyst runners (09:16–09:25 IST) such as Open=Low / Open=High or surge stocks
    (e.g., APOLLOHOSP, POWERINDIA, PNB).

    Returns AutoAlert objects with alert_type="INDEX_MICRO_SCALP" and segment="FNO_STOCK".
    """
    clean_sym = canonical_alert_symbol(underlying)
    if spot <= 0 or not chain:
        return []

    # Verify single-stock F&O qualification
    from engine.position_sizer import get_lot_size

    try:
        lot_sz = get_lot_size(clean_sym) or 1
    except Exception:
        lot_sz = 1

    if lot_sz <= 1:
        return []

    now_dt = ref_time or datetime.now(IST)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=IST)
    else:
        now_dt = now_dt.astimezone(IST)
    curr_time = now_dt.time()

    is_test_runner = (
        ("PYTEST_CURRENT_TEST" in os.environ)
        or (os.environ.get("CHANAKYA_TESTING") == "1")
        or (os.environ.get("DEPLOY_MODE") == "test")
    )
    if not is_test_runner and not ignore_time_gate:
        from market.rule_schedule import intraday_entry_cutoff

        _ims_cutoff = intraday_entry_cutoff(now_dt.date(), is_derivative=True)
        if curr_time < dtime(9, 16) or curr_time > _ims_cutoff:
            return []
        # Midday Chop Gate (11:15 - 13:15 IST)
        if dtime(11, 15) <= curr_time <= dtime(13, 15):
            return []

    # Opening Catalyst Gate: In 09:16-09:25 IST opening tape, require strong catalyst drive
    is_opening_tape = dtime(9, 16) <= curr_time <= dtime(9, 25)
    is_open_low_drive = bool(
        spot_open
        and day_low
        and abs(day_low - spot_open) / max(1.0, spot_open) <= 0.0020
        and (spot_change_pct is None or spot_change_pct >= 0.3)
    )
    is_open_high_drive = bool(
        spot_open
        and day_high
        and abs(day_high - spot_open) / max(1.0, spot_open) <= 0.0020
        and (spot_change_pct is None or spot_change_pct <= -0.3)
    )
    is_surge_mover = bool(spot_change_pct and abs(spot_change_pct) >= 1.5)

    if is_opening_tape and not is_test_runner and not ignore_time_gate:
        if not (is_open_low_drive or is_open_high_drive or is_surge_mover):
            return []

    effective_vwap = vwap if (vwap and vwap > 0) else spot

    # Dynamic strike step resolution
    strikes = sorted(
        {float(getattr(c, "strike", 0.0)) for c in chain if getattr(c, "strike", 0.0) > 0}
    )
    step_val = (strikes[1] - strikes[0]) if len(strikes) >= 2 else max(5.0, round(spot * 0.01, 1))

    # Early session liquidity thresholds
    _session_minute = (curr_time.hour * 60 + curr_time.minute) - (9 * 60 + 15)
    base_vol = 50 if _session_minute <= 10 else 100
    min_prem = max(4.0, spot * 0.004)

    valid_contracts = [
        c
        for c in chain
        if abs(getattr(c, "strike", 0.0) - spot) / max(1.0, spot) <= 0.030
        and getattr(c, "last_price", 0.0) >= min_prem
        and getattr(c, "volume", 0) >= base_vol
    ]
    if not valid_contracts:
        # Fallback to looser volume if top catalyst
        valid_contracts = [
            c
            for c in chain
            if abs(getattr(c, "strike", 0.0) - spot) / max(1.0, spot) <= 0.025
            and getattr(c, "last_price", 0.0) >= min_prem
            and getattr(c, "volume", 0) >= max(10, base_vol // 3)
        ]
    if not valid_contracts:
        return []

    # Sort candidates
    def _rank_stock_contract(c: Any) -> float:
        c_strk = float(getattr(c, "strike", 0.0) or 0.0)
        c_v = int(getattr(c, "volume", 0) or 0)
        c_o = int(getattr(c, "oi", 0) or 1)
        dist = abs(c_strk - spot)
        v_oi = c_v / max(1, c_o)
        opt_t = getattr(c, "option_type", "")

        itm_bonus = 0.0
        if opt_t == "PE" and c_strk > spot and dist <= (step_val * 1.5):
            itm_bonus = 25.0
        elif opt_t == "CE" and c_strk < spot and dist <= (step_val * 1.5):
            itm_bonus = 25.0
        elif dist <= (step_val * 0.6):
            itm_bonus = 20.0

        return (
            itm_bonus + (v_oi * 10.0) + min(15.0, c_v / 100.0) - (dist / max(1.0, step_val) * 4.0)
        )

    valid_contracts.sort(key=_rank_stock_contract, reverse=True)

    top_ces = [c for c in valid_contracts if getattr(c, "option_type", "") == "CE"][:2]
    top_pes = [c for c in valid_contracts if getattr(c, "option_type", "") == "PE"][:2]
    candidate_contracts = top_ces + top_pes

    results: list[AutoAlert] = []

    # Check recent momentum
    bars_df = (
        ohlcv_1m
        if (ohlcv_1m is not None and len(ohlcv_1m) >= 2)
        else (
            ohlcv_3m
            if (ohlcv_3m is not None and len(ohlcv_3m) >= 2)
            else (ohlcv_5m if (ohlcv_5m is not None and len(ohlcv_5m) >= 2) else None)
        )
    )
    is_bullish_mom = is_open_low_drive or (spot_change_pct is not None and spot_change_pct >= 0.8)
    is_bearish_mom = is_open_high_drive or (spot_change_pct is not None and spot_change_pct <= -0.8)
    if bars_df is not None and len(bars_df) >= 2:
        try:
            last_two = bars_df.iloc[-2:]
            c1, c2 = float(last_two.iloc[0]["close"]), float(last_two.iloc[1]["close"])
            o2 = float(last_two.iloc[1]["open"])
            if c2 > o2 and c2 >= c1:
                is_bullish_mom = True
            elif c2 < o2 and c2 <= c1:
                is_bearish_mom = True
        except Exception as e_mom:
            logger.debug(f"[index_micro_scalp] Momentum bar check skipped: {e_mom}")

    for c in candidate_contracts:
        try:
            c_strk = float(getattr(c, "strike", 0.0) or 0.0)
            c_opt = str(getattr(c, "option_type", "")).upper()
            c_ltp = float(getattr(c, "last_price", 0.0) or 0.0)
            c_vol = int(getattr(c, "volume", 0) or 0)
            c_oi = int(getattr(c, "oi", 0) or 1)
            c_pch = float(getattr(c, "pchange", 0.0) or getattr(c, "change_pct", 0.0) or 0.0)
            c_vol_oi = round(c_vol / max(1, c_oi), 2)
            c_sym = getattr(c, "symbol", f"{clean_sym}{int(c_strk)}{c_opt}")

            if c_opt == "PE" and not is_bearish_mom:
                continue
            if c_opt == "CE" and not is_bullish_mom:
                continue

            # Fast Scalp Blueprint:
            # Risk 8% to 10%
            risk_pts = max(1.5, round(c_ltp * 0.09, 1))
            trigger_level = round(c_ltp, 1)
            sl_level = round(max(0.5, trigger_level - risk_pts), 1)
            no_chase = round(trigger_level + (risk_pts * 0.35), 1)
            tgt1 = round(trigger_level + (risk_pts * 1.5), 1)
            tgt2 = round(trigger_level + (risk_pts * 2.8), 1)
            tgt3 = round(trigger_level + (risk_pts * 4.5), 1)

            rr_val = round((tgt1 - trigger_level) / max(0.1, trigger_level - sl_level), 2)
            if rr_val < 1.3:
                continue

            direction = "BEARISH" if c_opt == "PE" else "BULLISH"
            variant_slug = f"{c_opt.lower()}-{int(c_strk)}"
            alert_id = generate_alert_id(
                clean_sym,
                "fno-micro-scalp",
                session_date=now_dt.date(),
                variant=variant_slug,
            )

            # Spot invalidation anchor
            if c_opt == "PE":
                spot_sl = round(max(spot * 1.003, effective_vwap), 1)
            else:
                spot_sl = round(min(spot * 0.997, effective_vwap), 1)

            opt_action = "BUY PE" if c_opt == "PE" else "BUY CE"
            headline = f"⚡ {clean_sym} {int(c_strk)} {c_opt} 1m Micro Scalp"
            summary = (
                f"{clean_sym} {int(c_strk)} {c_opt} opening catalyst scalp ignited at ₹{c_ltp:,.1f}. "
                f"Buy above ₹{trigger_level:,.1f} (1-min close confirmation). SL ₹{sl_level:,.1f}, "
                f"T1 (+1.5R) ₹{tgt1:,.1f}, T2 (+2.8R) ₹{tgt2:,.1f}, Runner ₹{tgt3:,.1f}. High-Delta catalyst torque."
            )

            disaster_floor = round(max(0.5, trigger_level - (1.8 * risk_pts)), 1)
            try:
                from market.instruments import get_instrument_exchange

                _fno_exch = get_instrument_exchange(clean_sym)
                fno_opt_exchange = (
                    "BFO" if str(_fno_exch or "").upper() in ("BSE", "BFO") else "NFO"
                )
            except Exception:
                fno_opt_exchange = "NFO"
            actionable_blueprint = ActionableBlueprint(
                action=opt_action,
                entry_range=f"₹{trigger_level:,.1f} – ₹{no_chase:,.1f}",
                trigger_level=trigger_level,
                invalidation_stop=sl_level,
                target_1=tgt1,
                target_2=tgt2,
                runner_target=tgt3,
                risk_reward=f"1:{rr_val:.1f}",
                no_chase_boundary=no_chase,
                execution_style="BREAKOUT_STOP",
                lot_size=lot_sz,
                tactical_sl=f"₹{sl_level:,.1f} (1m close basis)",
                structural_spot_sl=f"{clean_sym} ₹{spot_sl:,.1f} Spot Invalidation",
                disaster_stop_floor=f"₹{disaster_floor:,.1f} (-1.8R hard exit)",
                dual_invalidation={
                    "tactical_option_sl": sl_level,
                    "structural_spot_sl": spot_sl,
                    "underlying_sl": spot_sl,
                    "disaster_floor": disaster_floor,
                },
                when_to_buy=f"Buy above ₹{trigger_level:,.1f} on 1-min candle close confirmation or limit bid into ₹{trigger_level:,.1f}–₹{no_chase:,.1f}.",
                when_to_wait=f"DO NOT CHASE above ₹{no_chase:,.1f}. Wait for 1m pullback into entry zone.",
                profit_rule=f"Institutional Scalp: Book 50% at Target 1 (+1.5R: ₹{tgt1:,.1f}) and trail SL to Cost-BE. Book 25% at Target 2 (+2.8R: ₹{tgt2:,.1f}). Hold 25% runner on 1m 9-EMA.",
            )

            now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")
            alert = AutoAlert(
                alert_id=alert_id,
                alert_type="FNO_STOCK_MICRO_SCALP",
                stage="IGNITED",
                symbol=clean_sym,
                exchange=fno_opt_exchange,
                direction=direction,
                derivative_type="OPTION",
                is_live=not is_test_runner,
                environment="TEST" if is_test_runner else "LIVE",
                market_status="LIVE",
                headline=headline,
                summary=summary,
                ltp=c_ltp,
                trigger_level=trigger_level,
                target_level=tgt1,
                stop_loss=sl_level,
                initial_entry_premium=trigger_level,
                initial_stop_loss=sl_level,
                confidence=86,
                created_at=now_iso,
                actionable_plan=actionable_blueprint.to_dict(),
                metrics={
                    "strategy": "FNO_STOCK_MICRO_SCALP",
                    "catalyst_type": "OPENING_MICRO_MOMENTUM",
                    "contract": c_sym,
                    "strike": c_strk,
                    "option_type": c_opt,
                    "entry_premium": trigger_level,
                    "stop_loss_premium": sl_level,
                    "target_1_premium": tgt1,
                    "target_2_premium": tgt2,
                    "target_3_premium": tgt3,
                    "risk_points": risk_pts,
                    "vol_oi_ratio": c_vol_oi,
                    "option_pchange": c_pch,
                    "underlying_spot": spot,
                    "underlying_sl": spot_sl,
                    "structural_spot_sl": spot_sl,
                    "spot_invalidation_anchor": spot_sl,
                    "lot_size": lot_sz,
                    "is_institutional_thrust": True,
                },
                contract_symbol=c_sym,
                strike=c_strk,
                option_type=c_opt,
                underlying_spot=spot,
                underlying_sl=spot_sl,
                structural_spot_sl=spot_sl,
                tactical_sl=sl_level,
                disaster_stop_floor=disaster_floor,
                option_premium=c_ltp,
                lot_size=lot_sz,
                segment="FNO_STOCK",
                time_horizon="SCALP",
                entry_type="MOMENTUM_STOP_LIMIT",
                no_chase_boundary=no_chase,
            )
            results.append(alert)
        except Exception as e_c:
            logger.debug(
                f"[FnoMicroScalp] Error evaluating contract {getattr(c, 'symbol', '')}: {e_c}"
            )

    return results
