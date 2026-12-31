"""
engine/replay/options_ablation.py
─────────────────────────────────
Staged detector ablation and option Greek barrier evaluation decomposed from ``engine/options_replay.py``.
"""

from __future__ import annotations

import logging
from typing import Any, Optional, Sequence

import numpy as np
import pandas as pd

from analysis.technical import atr_array
from config.constants import (
    AblationStage,
    AblationVerdict,
    DataAvailabilityStatus,
    is_bullish_direction,
)
from engine.charges import calculate_transaction_charges
from engine.replay.options_triple_barrier import (
    _compute_option_cost_be_price,
    evaluate_triple_barrier_outcomes,
    purged_walk_forward_score,
)

logger = logging.getLogger("engine.options_replay")


def run_detector_ablation_comparison(
    bars: pd.DataFrame,
    baseline_entries: Sequence[int],
    enriched_entries: Sequence[int],
    *,
    direction: str = "BULLISH",
    horizon_bars: int = 12,
    pt_r: float = 2.0,
    sl_r: float = 1.0,
    segment: str = "FNO",
    slippage_bps: float = 5.0,
    quantity: int = 1,
) -> dict[str, Any]:
    """Compare baseline price-only entries vs enriched/filtered entries via Triple-Barrier outcomes."""
    base_res = evaluate_triple_barrier_outcomes(
        bars,
        baseline_entries,
        direction=direction,
        horizon_bars=horizon_bars,
        pt_r=pt_r,
        sl_r=sl_r,
        segment=segment,
        slippage_bps=slippage_bps,
        quantity=quantity,
    )
    enr_res = evaluate_triple_barrier_outcomes(
        bars,
        enriched_entries,
        direction=direction,
        horizon_bars=horizon_bars,
        pt_r=pt_r,
        sl_r=sl_r,
        segment=segment,
        slippage_bps=slippage_bps,
        quantity=quantity,
    )
    both_calibrated = base_res["status"] == "CALIBRATED" and enr_res["status"] == "CALIBRATED"
    delta_r = (
        round(float(enr_res["net_expectancy_r"]) - float(base_res["net_expectancy_r"]), 4)
        if base_res.get("net_expectancy_r") is not None
        and enr_res.get("net_expectancy_r") is not None
        else None
    )
    return {
        "status": "CALIBRATED" if both_calibrated else "UNCALIBRATED",
        "baseline": {k: v for k, v in base_res.items() if k != "outcomes"},
        "enriched": {k: v for k, v in enr_res.items() if k != "outcomes"},
        "expectancy_delta_r": delta_r,
        "improved": bool(both_calibrated and delta_r is not None and delta_r > 0),
    }


def _compute_causal_rvol_array(bars: pd.DataFrame) -> np.ndarray:
    """Strictly causal expanding time-of-day median (or rolling 20-bar) RVOL ratio."""
    import bisect

    n = len(bars)
    if n == 0 or "volume" not in bars.columns:
        return np.zeros(n, dtype=float)
    vol_arr = bars["volume"].to_numpy(dtype=float)
    vol_s = pd.Series(vol_arr)
    ma20 = vol_s.rolling(20, min_periods=5).mean().replace(0.0, np.nan)
    base_arr = (vol_s / ma20).fillna(1.0).to_numpy(dtype=float)
    if not isinstance(bars.index, pd.DatetimeIndex):
        return base_arr

    tod_vals = np.empty(n, dtype=float)
    by_time: dict[Any, list[float]] = {}
    for i, (t_val, v_val) in enumerate(zip(bars.index.time, vol_arr)):
        b_i = float(base_arr[i])
        pos = by_time.get(t_val)
        if pos and v_val > 0:
            m = len(pos)
            mid = m // 2
            med = pos[mid] if (m & 1) else 0.5 * (pos[mid - 1] + pos[mid])
            ratio = float(v_val / med)
            tod_vals[i] = ratio if ratio > b_i else b_i
        else:
            tod_vals[i] = b_i
        if v_val > 0:
            if pos is None:
                by_time[t_val] = [float(v_val)]
            else:
                bisect.insort(pos, float(v_val))
    return tod_vals


def run_staged_detector_ablation(
    bars: pd.DataFrame,
    raw_entries: Sequence[int],
    *,
    symbol: Optional[str] = None,
    direction: str = "BULLISH",
    horizon_bars: int = 12,
    pt_r: float = 2.0,
    sl_r: float = 1.0,
    segment: str = "FUTURES",
    slippage_bps: float = 5.0,
    quantity: Optional[int] = None,
    n_folds: int = 4,
    embargo_bars: Optional[int] = None,
    min_rvol: float = 1.25,
    max_vpin: float = 0.85,
    min_er: float = 0.20,
    event_elevated_mask: Optional[Sequence[bool]] = None,
    expiry_date: Optional[Any] = None,
) -> dict[str, Any]:
    """Evaluate marginal causal filter lift across 4 staged feature ablations with Purged WF + DSR.

    Stages (cumulative):
      0. STAGE_0_PRICE_BASELINE: raw price triggers only.
      1. STAGE_1_PARTICIPATION: Stage 0 + causal TOD/rolling volume RVOL >= `min_rvol`.
      2. STAGE_2_MICROSTRUCTURE: Stage 1 + causal `vpin_bar <= max_vpin` & aligned `ofi_bar`.
      3. STAGE_3_REGIME_AND_CONTEXT: Stage 2 + causal `er_12 >= min_er`, HTF EMA alignment & event mask.
    """
    from engine.feature_bus import compute_causal_bar_microstructure

    eff_qty = int(quantity) if quantity is not None else 0
    if eff_qty <= 0 and symbol:
        try:
            from market.instruments import get_fno_lot_size

            eff_qty = int(get_fno_lot_size(str(symbol), expiry_date=expiry_date) or 0)
        except Exception as exc_lot:
            logger.debug("[OptionsReplay] Lot resolution skipped for %s: %s", symbol, exc_lot)
            eff_qty = 0
    eff_qty = max(1, eff_qty)

    n = len(bars) if bars is not None else 0
    if bars is None or n < 5:
        return {
            "status": DataAvailabilityStatus.UNCALIBRATED.value,
            "stages": {},
            "recommended_stage": None,
            "keep_feature_verdict": AblationVerdict.INSUFFICIENT_SAMPLE.value,
        }

    dir_u = str(direction or "BULLISH").upper()
    is_bull = is_bullish_direction(dir_u)
    clean_raw = sorted({int(i) for i in raw_entries if 0 <= int(i) < n})
    micro = compute_causal_bar_microstructure(bars)
    rvol_arr = _compute_causal_rvol_array(bars)
    has_vol = (
        "volume" in bars.columns
        and float(pd.to_numeric(bars["volume"], errors="coerce").fillna(0.0).sum()) > 0
    )
    vpin_arr = micro.get("vpin_bar", np.zeros(n, dtype=float))
    ofi_arr = micro.get("ofi_bar", np.zeros(n, dtype=float))
    er_arr = micro.get("er_12", np.full(n, 0.5, dtype=float))
    htf_arr = micro.get("htf_ema_diff_atr", np.zeros(n, dtype=float))
    evt_arr = (
        [bool(x) for x in event_elevated_mask]
        if event_elevated_mask is not None and len(event_elevated_mask) == n
        else None
    )

    stage_0 = clean_raw
    stage_1 = [i for i in stage_0 if (not has_vol or float(rvol_arr[i]) >= float(min_rvol))]
    stage_2 = [
        i
        for i in stage_1
        if (
            not has_vol
            or (
                float(vpin_arr[i]) <= float(max_vpin)
                and (float(ofi_arr[i]) >= -0.05 if is_bull else float(ofi_arr[i]) <= 0.05)
            )
        )
    ]
    stage_3 = [
        i
        for i in stage_2
        if float(er_arr[i]) >= float(min_er)
        and (float(htf_arr[i]) >= -0.25 if is_bull else float(htf_arr[i]) <= 0.25)
        and (evt_arr is None or not evt_arr[i])
    ]

    stage_defs: list[tuple[str, list[int]]] = [
        (AblationStage.PRICE_BASELINE.value, stage_0),
        (AblationStage.PARTICIPATION.value, stage_1),
        (AblationStage.MICROSTRUCTURE.value, stage_2),
        (AblationStage.REGIME_AND_CONTEXT.value, stage_3),
    ]

    n_trials = len(stage_defs)
    euler_gamma = 0.5772156649
    z_max_exp = float(
        (1.0 - euler_gamma) * np.sqrt(2.0 * np.log(n_trials))
        + euler_gamma / max(1e-6, np.sqrt(2.0 * np.log(n_trials)))
    )

    stages_out: dict[str, dict[str, Any]] = {}
    base_exp_r: Optional[float] = None
    base_oos_r: Optional[float] = None
    base_cal = False

    for stage_name, idxs in stage_defs:
        tb_res = evaluate_triple_barrier_outcomes(
            bars,
            idxs,
            direction=dir_u,
            horizon_bars=horizon_bars,
            pt_r=pt_r,
            sl_r=sl_r,
            segment=segment,
            slippage_bps=slippage_bps,
            quantity=eff_qty,
        )
        eff_embargo = max(1, int(horizon_bars if embargo_bars is None else embargo_bars))
        pwf_res = purged_walk_forward_score(
            bars,
            idxs,
            direction=dir_u,
            n_folds=n_folds,
            horizon_bars=horizon_bars,
            embargo_bars=eff_embargo,
            pt_r=pt_r,
            sl_r=sl_r,
            segment=segment,
            slippage_bps=slippage_bps,
            quantity=eff_qty,
        )
        trades = int(tb_res.get("trades") or 0)
        net_exp = tb_res.get("net_expectancy_r")
        oos_exp = pwf_res.get("heldout_expectancy_r")
        cal = tb_res.get("status") == DataAvailabilityStatus.CALIBRATED.value
        r_list = [
            float(o["net_r"])
            for o in (tb_res.get("outcomes") or [])
            if isinstance(o, dict) and o.get("net_r") is not None
        ]
        dsr_prob: Optional[float] = None
        dsr_passes: bool = False
        dsr_z: Optional[float] = None
        if cal and net_exp is not None:
            try:
                from engine.statistical_governance import compute_deflated_sharpe_ratio

                dsr_eval = compute_deflated_sharpe_ratio(r_list, n_trials=n_trials, min_obs=20)
                dsr_prob = dsr_eval.dsr_probability
                dsr_passes = bool(dsr_eval.passes_p05)
                dsr_z = round(float(net_exp) * float(np.sqrt(max(1, trades))) - z_max_exp, 4)
            except Exception:
                dsr_z = round(float(net_exp) * float(np.sqrt(max(1, trades))) - z_max_exp, 4)
        if stage_name == AblationStage.PRICE_BASELINE.value:
            base_exp_r = net_exp
            base_oos_r = oos_exp
            base_cal = cal

        exp_delta = (
            round(float(net_exp) - float(base_exp_r), 4)
            if (net_exp is not None and base_exp_r is not None)
            else None
        )
        oos_delta = (
            round(float(oos_exp) - float(base_oos_r), 4)
            if (oos_exp is not None and base_oos_r is not None)
            else None
        )
        stages_out[stage_name] = {
            "status": (
                DataAvailabilityStatus.CALIBRATED.value
                if cal
                else DataAvailabilityStatus.UNCALIBRATED.value
            ),
            "entry_count": len(idxs),
            "trades": trades,
            "win_rate_pct": tb_res.get("win_rate_pct"),
            "net_expectancy_r": net_exp,
            "heldout_expectancy_r": oos_exp,
            "profit_factor": tb_res.get("profit_factor"),
            "deflated_sharpe_z": dsr_z,
            "dsr_probability": dsr_prob,
            "dsr_passes_p05": dsr_passes,
            "expectancy_delta_vs_baseline_r": exp_delta,
            "heldout_delta_vs_baseline_r": oos_delta,
        }

    calibrated_filtered = [
        (name, info)
        for name, info in stages_out.items()
        if name != AblationStage.PRICE_BASELINE.value
        and info["status"] == DataAvailabilityStatus.CALIBRATED.value
    ]
    all_calibrated = [
        (name, info)
        for name, info in stages_out.items()
        if info["status"] == DataAvailabilityStatus.CALIBRATED.value
    ]
    if not base_cal or not calibrated_filtered:
        recommended_stage = all_calibrated[-1][0] if all_calibrated else None
        verdict = AblationVerdict.INSUFFICIENT_SAMPLE.value
        any_cal = bool(all_calibrated)
    else:
        any_cal = True
        best_stage, best_info = max(
            all_calibrated,
            key=lambda kv: (
                float(
                    kv[1]["heldout_expectancy_r"]
                    if kv[1]["heldout_expectancy_r"] is not None
                    else -999.0
                ),
                float(
                    kv[1]["net_expectancy_r"] if kv[1]["net_expectancy_r"] is not None else -999.0
                ),
                float(
                    kv[1]["deflated_sharpe_z"] if kv[1]["deflated_sharpe_z"] is not None else -999.0
                ),
            ),
        )
        recommended_stage = best_stage
        best_filtered = max(
            calibrated_filtered,
            key=lambda kv: (
                float(kv[1]["heldout_delta_vs_baseline_r"] or 0.0),
                float(kv[1]["expectancy_delta_vs_baseline_r"] or 0.0),
            ),
        )
        oos_d = float(best_filtered[1].get("heldout_delta_vs_baseline_r") or 0.0)
        exp_d = float(best_filtered[1].get("expectancy_delta_vs_baseline_r") or 0.0)
        best_dsr = float(best_filtered[1].get("deflated_sharpe_z") or -999.0)
        if (
            best_stage != AblationStage.PRICE_BASELINE.value
            and oos_d > 0.0
            and exp_d > 0.0
            and best_dsr > 0.0
        ):
            verdict = AblationVerdict.KEEP.value
        elif oos_d < -0.05 and exp_d < -0.05:
            verdict = AblationVerdict.PRUNE.value
        else:
            verdict = AblationVerdict.NEUTRAL.value

    return {
        "status": (
            DataAvailabilityStatus.CALIBRATED.value
            if any_cal
            else DataAvailabilityStatus.UNCALIBRATED.value
        ),
        "direction": dir_u,
        "stages": stages_out,
        "recommended_stage": recommended_stage,
        "keep_feature_verdict": verdict,
    }


def evaluate_option_greek_barrier_outcomes(
    spot_bars: pd.DataFrame,
    entry_indices: Sequence[int],
    *,
    expired_option_bars: Optional[pd.DataFrame] = None,
    direction: str = "BULLISH",
    horizon_bars: int = 24,
    pt_r: float = 2.0,
    sl_r: float = 1.0,
    quantity: int = 65,
    exchange: str = "NFO",
    delta_init: float = 0.55,
    gamma_coeff: float = 0.00035,
    bid_ask_spread_bps: float = 25.0,
    breakeven_trigger_r: Optional[float] = 1.15,
    is_0dte: bool = False,
) -> dict[str, Any]:
    """Option barrier evaluator with Delta/Gamma curvature, intraday Charm bleed,
    bid-ask spread friction, Apr-2026 0.15% Option STT, and delayed cost-aware breakeven lock.

    Uses authentic expired/recorded option OHLC directly when available (`EXPIRED_OPTION_TAPE`),
    otherwise annotates research proxy outputs explicitly (`RESEARCH_PROXY_DELTA_GAMMA_CHARM`).
    """
    if expired_option_bars is not None and len(expired_option_bars) >= 30:
        tape_res = evaluate_triple_barrier_outcomes(
            expired_option_bars,
            entry_indices,
            direction="BULLISH",
            horizon_bars=horizon_bars,
            pt_r=pt_r,
            sl_r=sl_r,
            segment="OPTIONS",
            slippage_bps=max(bid_ask_spread_bps * 0.5, 10.0),
            quantity=quantity,
            breakeven_trigger_r=breakeven_trigger_r,
            cost_aware_be=True,
            exchange=exchange,
        )
        tape_res["provenance"] = str(
            expired_option_bars.attrs.get("provenance") or "EXPIRED_OPTION_TAPE"
        )
        return tape_res

    if spot_bars is None or len(spot_bars) < 20 or not entry_indices:
        return {
            "status": "UNCALIBRATED",
            "provenance": "UNAVAILABLE",
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate_pct": None,
            "net_expectancy_r": None,
            "outcomes": [],
        }

    cols = {str(c).lower(): c for c in spot_bars.columns}
    close_arr = spot_bars[cols["close"]].to_numpy(dtype=np.float64)
    high_arr = spot_bars[cols["high"]].to_numpy(dtype=np.float64)
    low_arr = spot_bars[cols["low"]].to_numpy(dtype=np.float64)
    n_bars = len(close_arr)

    atr_arr = atr_array(high_arr, low_arr, close_arr, period=14, smoothing="wilder", min_periods=1)
    risk_arr = np.maximum(atr_arr * 2.2, close_arr * 0.0018)

    is_short = str(direction).upper() in ("BEARISH", "SHORT", "SELL")
    spread_frac = max(0.0, float(bid_ask_spread_bps)) / 10_000.0
    ch_exch = "BSE" if str(exchange).upper() in ("BSE", "BFO") else "NSE"

    outcomes: list[dict[str, Any]] = []
    last_exit = -1
    has_dt_idx = isinstance(spot_bars.index, pd.DatetimeIndex)

    for raw_idx in sorted(set(int(i) for i in entry_indices)):
        if raw_idx <= last_exit or raw_idx < 0 or raw_idx >= n_bars - 1:
            continue
        spot_0 = float(close_arr[raw_idx])
        spot_risk = float(risk_arr[raw_idx])
        if spot_0 <= 0 or spot_risk <= 0:
            continue

        prem_0 = max(20.0, spot_0 * 0.01)
        eff_entry = prem_0 * (1.0 + 0.5 * spread_frac)
        opt_unit_risk = max(2.0, delta_init * spot_risk)
        opt_sl = eff_entry - sl_r * opt_unit_risk
        opt_pt = eff_entry + pt_r * opt_unit_risk
        cost_be = _compute_option_cost_be_price(
            eff_entry, quantity, exchange=exchange, tick_buffer=1
        )
        active_sl = opt_sl
        be_locked = False
        end_b = min(n_bars - 1, raw_idx + max(1, int(horizon_bars)))
        exit_b = end_b
        raw_exit_prem = eff_entry
        barrier_hit = "TIME_STOP"

        for b in range(raw_idx + 1, end_b + 1):
            fav_spot = float(spot_0 - low_arr[b]) if is_short else float(high_arr[b] - spot_0)
            adv_spot = float(high_arr[b] - spot_0) if is_short else float(spot_0 - low_arr[b])
            cls_spot = float(spot_0 - close_arr[b]) if is_short else float(close_arr[b] - spot_0)

            bars_held = b - raw_idx
            # True afternoon window: 13:30 IST onward (previously missed 14:00-14:29 and 15:00-15:29!)
            is_pm = bool(
                has_dt_idx
                and (
                    (spot_bars.index[b].hour == 13 and spot_bars.index[b].minute >= 30)
                    or spot_bars.index[b].hour >= 14
                )
            )
            charm_mult = 2.2 if (is_0dte or is_pm) else 1.0
            theta_drag = prem_0 * 0.00055 * charm_mult * bars_held

            def _map_opt_px(d_s: float, _drag: float = theta_drag) -> float:
                gamma_term = 0.5 * gamma_coeff * (d_s * abs(d_s)) * (prem_0 / 150.0)
                return max(0.05, prem_0 + delta_init * d_s + gamma_term - _drag)

            hi_prem = _map_opt_px(fav_spot)
            lo_prem = _map_opt_px(-adv_spot)
            cls_prem = _map_opt_px(cls_spot)

            if lo_prem <= active_sl:
                exit_b, raw_exit_prem = b, active_sl
                barrier_hit = "BE_TRAIL_HIT" if be_locked else "SL_HIT"
                break
            if hi_prem >= opt_pt:
                exit_b, raw_exit_prem = b, opt_pt
                barrier_hit = "PT_HIT"
                break
            if breakeven_trigger_r is not None and not be_locked:
                if hi_prem >= eff_entry + float(breakeven_trigger_r) * opt_unit_risk:
                    active_sl = max(active_sl, cost_be)
                    be_locked = True
            raw_exit_prem = cls_prem

        last_exit = exit_b
        eff_exit = max(0.05, raw_exit_prem * (1.0 - 0.5 * spread_frac))
        gross_pnl = (eff_exit - eff_entry) * quantity
        charges = float(
            calculate_transaction_charges(
                price=eff_entry, quantity=quantity, segment="OPTIONS", side="BUY", exchange=ch_exch
            ).total_charges
            + calculate_transaction_charges(
                price=eff_exit, quantity=quantity, segment="OPTIONS", side="SELL", exchange=ch_exch
            ).total_charges
        )
        net_pnl = gross_pnl - charges
        net_r = net_pnl / max(opt_unit_risk * quantity, 1e-9)
        outcomes.append(
            {
                "entry_idx": raw_idx,
                "exit_idx": exit_b,
                "barrier": barrier_hit,
                "net_r": round(float(net_r), 4),
                "charges": round(charges, 4),
                "be_locked": be_locked,
            }
        )

    r_vals = [o["net_r"] for o in outcomes]
    n_trades = len(r_vals)
    wins = sum(1 for r in r_vals if r > 0)
    losses = sum(1 for r in r_vals if r <= 0)
    status = "UNCALIBRATED" if (n_trades < 30 or (losses == 0 and wins > 0)) else "CALIBRATED"
    return {
        "status": status,
        "provenance": "RESEARCH_PROXY_DELTA_GAMMA_CHARM",
        "trades": n_trades,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round((wins / n_trades) * 100.0, 2) if n_trades > 0 else None,
        "net_expectancy_r": round(float(np.mean(r_vals)), 4) if n_trades > 0 else None,
        "outcomes": outcomes,
    }
