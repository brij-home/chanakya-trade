"""
research/gg4_session.py
───────────────────────
Single-session causal chain snapshot indexing, strike selection, spread settlement,
and 4-sleeve (S1, S2, S3, S4) signal/exit evaluation helpers for ``research/gg4_replay.py``.
"""

from __future__ import annotations

import bisect
import math
import uuid
from dataclasses import dataclass, field
from datetime import date, time as dt_time
from typing import Any, Optional, Sequence

import numpy as np
import pandas as pd

from alpha.meta_model import LGBMPurgedMetaArtifact
from alpha.vrp import compute_realized_vol_20d
from config.constants import IST_ZONE, NSE_INDEX_OPTION_ROOTS
from config.quant_policy import S2_SL_CREDIT_MULT
from engine.spread_tco_gate import evaluate_credit_spread_tco_gate
from engine.feature_store import ema_values
from engine.order_lifecycle import record_execution_tco
from market.instruments import get_fno_lot_size, round_to_tick
from market.rule_schedule import intraday_squareoff_cutoff
from research.accelerated_replay import (
    ReplayTradeRecord,
    SleeveCalibrationMetrics,
    _compute_charges_inr,
    _extract_atm_iv_and_skew,
)

GG4_SLEEVE_ORDER: tuple[str, ...] = (
    "S1_0DTE_BO_EMA",
    "S2_PM_PB_CR",
    "S3_0DTE_GEX_FLY",
    "S4_0DTE_CONDOR_COMB",
)
ALL_GG4_INDICES: tuple[str, ...] = ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX")
S2_INDICES: frozenset[str] = frozenset(("NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX"))
_MIN_LEG_PREMIUM = 4.0


@dataclass(frozen=True)
class GG4ReplayConfig:
    """Configuration for causal 5-minute GG4 historical replay."""

    underlyings: tuple[str, ...] = ALL_GG4_INDICES
    initial_capital_inr: float = 500_000.0
    broker: str = "FYERS"
    broker_plan: str = "PRIME"
    base_half_spread_bps: float = 8.0
    mpp_impact_bps: float = 4.0
    persist_tco_logs: bool = False
    account_id: str = "REPLAY_GG4"
    max_months: Optional[int] = None
    n_meta_splits: int = 5
    purge_bars: int = 5
    embargo_bars: int = 5
    slippage_stress_multipliers: tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)
    s2_sl_credit_mult: float = S2_SL_CREDIT_MULT


@dataclass
class GG4CalibrationResult:
    """Full GG4 replay, per-sleeve OOS metrics, and calibrated LGBM meta-artifact."""

    evaluated_at: str
    sessions_evaluated: int
    expiries_evaluated: int
    total_trades: int
    trades: list[ReplayTradeRecord]
    sleeve_metrics: dict[str, SleeveCalibrationMetrics]
    portfolio_pf_after_tco: float
    portfolio_sharpe: float
    portfolio_max_dd_pct: float
    portfolio_net_pnl_inr: float
    meta_artifact: LGBMPurgedMetaArtifact
    promoted_sleeves: list[str]
    parked_sleeves: list[str]
    data_summary: dict[str, Any] = field(default_factory=dict)


def _pick_strike_by_delta(
    contracts: Sequence[dict[str, Any]],
    *,
    opt_type: str,
    target_abs_delta: float,
    min_prem: float = _MIN_LEG_PREMIUM,
    min_strike: Optional[float] = None,
    max_strike: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    """Select real option chain row closest to target |delta| respecting liquidity floor."""
    cands: list[tuple[float, dict[str, Any]]] = []
    for c in contracts:
        if c["option_type"] != opt_type or float(c["ltp"]) < min_prem:
            continue
        st = float(c["strike"])
        if min_strike is not None and st < min_strike:
            continue
        if max_strike is not None and st > max_strike:
            continue
        raw_d = c.get("delta")
        if raw_d is None or not math.isfinite(float(raw_d)):
            continue
        cands.append((abs(abs(float(raw_d)) - target_abs_delta), c))
    if not cands:
        return None
    cands.sort(key=lambda x: x[0])
    return cands[0][1]


def _pick_atm_contract(
    contracts: Sequence[dict[str, Any]],
    *,
    opt_type: str,
    spot: float,
    min_prem: float = _MIN_LEG_PREMIUM,
) -> Optional[dict[str, Any]]:
    cands = [c for c in contracts if c["option_type"] == opt_type and float(c["ltp"]) >= min_prem]
    return min(cands, key=lambda c: abs(float(c["strike"]) - spot)) if cands else None


def _spread_mark_per_unit(
    legs: Sequence[tuple[dict[str, Any], str]],
    marks_at_ts: dict[str, float],
    flow_type: str,
) -> Optional[float]:
    signed = 0.0
    for c_meta, side in legs:
        px = marks_at_ts.get(str(c_meta["symbol"]))
        if px is None:
            return None
        signed += -px if side == "BUY" else px
    return max(0.05, signed) if flow_type == "NET_CREDIT" else max(0.05, -signed)


def _passes_credit_tco_parity_gate(
    legs: Sequence[tuple[dict[str, Any], str]],
    *,
    credit_per_unit: float,
    quantity: int,
    opt_exchange: str,
    session_date: date,
    cfg: GG4ReplayConfig,
) -> bool:
    """Delegate to SSOT `engine.spread_tco_gate.evaluate_credit_spread_tco_gate`."""
    leg_tuples = [(float(c["ltp"]), quantity, side) for c, side in legs]
    ok, _r, _tco, _rat = evaluate_credit_spread_tco_gate(
        leg_tuples,
        gross_credit_inr=float(credit_per_unit) * float(quantity),
        exchange=opt_exchange,
        trade_date=session_date,
        broker=cfg.broker,
        broker_plan=cfg.broker_plan,
    )
    return ok


def _settle_spread_trade(
    *,
    sleeve: str,
    underlying: str,
    opt_exchange: str,
    expiry_date: str,
    session_date: date,
    trigger_ts: pd.Timestamp,
    exit_ts: pd.Timestamp,
    structure: str,
    regime: str,
    legs: Sequence[tuple[dict[str, Any], str]],
    entry_marks: dict[str, float],
    exit_marks: dict[str, float],
    quantity: int,
    risk_inr: float,
    slippage_bps: float,
    features: dict[str, float],
    cfg: GG4ReplayConfig,
) -> ReplayTradeRecord:
    """Compute Fyers Prime TCO + dynamic slippage PnL for a simulated multi-leg trade."""
    slip_frac = max(0.0, float(slippage_bps)) / 10_000.0
    gross_pnl = total_slip = total_chg = entry_sum = exit_sum = 0.0
    tco_ids: list[str] = []
    entry_iso = trigger_ts.tz_localize(IST_ZONE).isoformat()
    exit_iso = exit_ts.tz_localize(IST_ZONE).isoformat()
    order_prefix = f"GG4-{sleeve[:2]}-{underlying}-{session_date.strftime('%Y%m%d')}"

    for idx_l, (c_meta, open_side) in enumerate(legs):
        sym = str(c_meta["symbol"])
        p_in = round_to_tick(float(entry_marks[sym]), 0.05, mode="nearest", min_tick=True)
        p_out = round_to_tick(float(exit_marks[sym]), 0.05, mode="nearest", min_tick=True)
        if open_side == "BUY":
            f_in = round_to_tick(p_in * (1.0 + slip_frac), 0.05, mode="up", min_tick=True)
            f_out = round_to_tick(p_out * (1.0 - slip_frac), 0.05, mode="down", min_tick=True)
            leg_gross, leg_after_slip = (p_out - p_in) * quantity, (f_out - f_in) * quantity
            close_side = "SELL"
        else:
            f_in = round_to_tick(p_in * (1.0 - slip_frac), 0.05, mode="down", min_tick=True)
            f_out = round_to_tick(p_out * (1.0 + slip_frac), 0.05, mode="up", min_tick=True)
            leg_gross, leg_after_slip = (p_in - p_out) * quantity, (f_in - f_out) * quantity
            close_side = "BUY"
        total_slip += max(0.0, leg_gross - leg_after_slip)
        gross_pnl += leg_gross
        total_chg += _compute_charges_inr(
            price=f_in,
            quantity=quantity,
            segment="OPTIONS",
            side=open_side,
            exchange=opt_exchange,
            trade_date=session_date,
            broker=cfg.broker,
            broker_plan=cfg.broker_plan,
        ) + _compute_charges_inr(
            price=f_out,
            quantity=quantity,
            segment="OPTIONS",
            side=close_side,
            exchange=opt_exchange,
            trade_date=session_date,
            broker=cfg.broker,
            broker_plan=cfg.broker_plan,
        )
        entry_sum += p_in if open_side == "BUY" else -p_in
        exit_sum += p_out if open_side == "BUY" else -p_out
        if cfg.persist_tco_logs:
            for tag, s_dir, px_arr, px_fill, ts_iso in (
                ("OPEN", open_side, p_in, f_in, entry_iso),
                ("EXIT", close_side, p_out, f_out, exit_iso),
            ):
                rec = record_execution_tco(
                    order_id=f"{order_prefix}-L{idx_l}-{tag}",
                    account_id=cfg.account_id,
                    symbol=sym,
                    exchange=opt_exchange,
                    segment="OPTIONS",
                    side=s_dir,
                    quantity=quantity,
                    arrival_price=px_arr,
                    fill_price=px_fill,
                    broker=cfg.broker,
                    broker_plan=cfg.broker_plan,
                    routing_mode="GG4_5M_REPLAY",
                    mode="REPLAY",
                    recorded_at=ts_iso,
                    sleeve_group="GG4_INDEX",
                )
                tco_ids.append(rec["tco_id"])

    net_pnl = gross_pnl - total_slip - total_chg
    eff_risk = max(100.0, float(risk_inr))
    feats = dict(features)
    feats["sleeve"] = sleeve
    return ReplayTradeRecord(
        trade_id=f"{sleeve}-{underlying}-{session_date.isoformat()}-{uuid.uuid4().hex[:6]}",
        sleeve=sleeve,
        underlying=underlying,
        exchange=opt_exchange,
        expiry_date=expiry_date,
        trigger_time=entry_iso,
        exit_time=exit_iso,
        structure=structure,
        regime=regime,
        quantity=quantity,
        entry_price=round(abs(entry_sum), 4),
        exit_price=round(abs(exit_sum), 4),
        gross_pnl_inr=round(gross_pnl, 2),
        slippage_inr=round(total_slip, 2),
        charges_inr=round(total_chg, 2),
        net_pnl_inr=round(net_pnl, 2),
        risk_inr=round(eff_risk, 2),
        net_r=round(net_pnl / eff_risk, 4),
        features=feats,
        tco_log_ids=tco_ids,
    )


def _compute_net_gex_and_flip(
    contracts: Sequence[dict[str, Any]], spot: float
) -> tuple[bool, float, float]:
    net_gex, has_gex, by_strike = 0.0, False, {}
    for c in contracts:
        gam, oi, ot = c.get("gamma"), c.get("oi"), c.get("option_type")
        if gam is None or oi is None or float(gam) <= 0 or float(oi) <= 0 or ot not in ("CE", "PE"):
            continue
        has_gex = True
        g_val = (1.0 if ot == "CE" else -1.0) * 0.5 * float(gam) * (spot**2) * float(oi) / 1e7
        net_gex += g_val
        st = float(c["strike"])
        by_strike[st] = by_strike.get(st, 0.0) + g_val
    dist_flip = (
        abs(spot - min(by_strike.keys(), key=lambda s: abs(by_strike[s]))) / spot * 100.0
        if by_strike and spot > 0
        else 0.5
    )
    return has_gex, net_gex, dist_flip


def _build_session_chain_index(
    opt_df: pd.DataFrame,
) -> tuple[list[pd.Timestamp], dict[pd.Timestamp, list[dict[str, Any]]]]:
    if opt_df.empty:
        return [], {}
    df = opt_df.sort_values("ts")
    ts_list = [pd.Timestamp(t) for t in df["ts"].unique()]
    running: dict[str, dict[str, Any]] = {}
    snaps_by_ts: dict[pd.Timestamp, list[dict[str, Any]]] = {}
    syms, ts_arr = df["symbol"].to_numpy(), df["ts"].to_numpy()
    strikes, otypes = df["strike"].to_numpy(dtype=np.float64), df["option_type"].to_numpy()
    closes, ois = df["close"].to_numpy(dtype=np.float64), df["oi"].to_numpy(dtype=np.float64)
    ivs = df["iv"].to_numpy(dtype=np.float64) if "iv" in df.columns else np.full(len(df), np.nan)
    deltas = (
        df["delta"].to_numpy(dtype=np.float64)
        if "delta" in df.columns
        else np.full(len(df), np.nan)
    )
    gammas = (
        df["gamma"].to_numpy(dtype=np.float64)
        if "gamma" in df.columns
        else np.full(len(df), np.nan)
    )

    idx, n = 0, len(df)
    for cur_ts in ts_list:
        cur_np = cur_ts.to_datetime64()
        while idx < n and ts_arr[idx] <= cur_np:
            sym_u = str(syms[idx]).upper().strip()
            running[sym_u] = {
                "symbol": sym_u,
                "strike": float(strikes[idx]),
                "option_type": str(otypes[idx]).upper().strip(),
                "ltp": float(max(0.05, closes[idx])),
                "oi": float(ois[idx]) if np.isfinite(ois[idx]) else 0.0,
                "iv": float(ivs[idx]) if np.isfinite(ivs[idx]) else None,
                "delta": float(deltas[idx]) if np.isfinite(deltas[idx]) else None,
                "gamma": float(gammas[idx]) if np.isfinite(gammas[idx]) else None,
            }
            idx += 1
        snaps_by_ts[cur_ts] = list(running.values())
    return ts_list, snaps_by_ts


def _latest_marks_map(
    snaps_by_ts: dict[pd.Timestamp, list[dict[str, Any]]],
    ts_keys: Sequence[pd.Timestamp],
    target_ts: pd.Timestamp,
) -> dict[str, float]:
    pos = bisect.bisect_right(ts_keys, target_ts) - 1
    return {c["symbol"]: float(c["ltp"]) for c in snaps_by_ts[ts_keys[pos]]} if pos >= 0 else {}


def _simulate_exit_walk(
    *,
    legs: Sequence[tuple[dict[str, Any], str]],
    flow_type: str,
    sl_prem: Optional[float],
    tp_prem: Optional[float],
    entry_idx: int,
    spot_bars: pd.DataFrame,
    ema20_arr: np.ndarray,
    snaps_by_ts: dict[pd.Timestamp, list[dict[str, Any]]],
    ts_keys: Sequence[pd.Timestamp],
    sq_time: dt_time,
    spot_trail_dir: Optional[str] = None,
    spot_trail_bars: int = 3,
) -> tuple[pd.Timestamp, dict[str, float]]:
    closes = spot_bars["close"].to_numpy(dtype=np.float64)
    times = spot_bars.index.time
    trail_cnt = 0
    last_ts = pd.Timestamp(spot_bars.index[entry_idx])
    last_marks = {c["symbol"]: float(c["ltp"]) for c, _ in legs}
    for j in range(entry_idx + 1, len(spot_bars)):
        cur_ts = pd.Timestamp(spot_bars.index[j])
        cur_marks = _latest_marks_map(snaps_by_ts, ts_keys, cur_ts)
        if not cur_marks or any(str(c["symbol"]) not in cur_marks for c, _ in legs):
            continue
        last_ts, last_marks = cur_ts, cur_marks
        if times[j] >= sq_time:
            return cur_ts, cur_marks
        mark = _spread_mark_per_unit(legs, cur_marks, flow_type)
        if mark is not None:
            if flow_type == "NET_CREDIT" and (
                (sl_prem and mark >= sl_prem) or (tp_prem and mark <= tp_prem)
            ):
                return cur_ts, cur_marks
            if flow_type == "NET_DEBIT" and (
                (sl_prem and mark <= sl_prem) or (tp_prem and mark >= tp_prem)
            ):
                return cur_ts, cur_marks
        if spot_trail_dir:
            breached = (spot_trail_dir == "BULLISH" and closes[j] < ema20_arr[j]) or (
                spot_trail_dir == "BEARISH" and closes[j] > ema20_arr[j]
            )
            trail_cnt = (trail_cnt + 1) if breached else 0
            if trail_cnt >= spot_trail_bars:
                return cur_ts, cur_marks
    return last_ts, last_marks


def evaluate_gg4_session(
    *,
    und: str,
    opt_exchange: str,
    exp_str: str,
    session_date: date,
    dte_trading: int,
    spot_day_bars: pd.DataFrame,
    daily_prior: pd.DataFrame,
    opt_day_df: pd.DataFrame,
    cfg: GG4ReplayConfig,
) -> list[ReplayTradeRecord]:
    """Evaluate S3, S4, S2, and S1 on one `(underlying, session_date, expiry)` slice."""
    if spot_day_bars.empty or len(spot_day_bars) < 13 or len(daily_prior) < 21 or opt_day_df.empty:
        return []
    rv20 = compute_realized_vol_20d(daily_prior)
    pdh, pdl = float(daily_prior["high"].iloc[-1] or 0.0), float(daily_prior["low"].iloc[-1] or 0.0)
    if rv20 is None or rv20 <= 0 or pdh <= 0 or pdl <= 0:
        return []
    ts_keys, snaps_by_ts = _build_session_chain_index(opt_day_df)
    if not ts_keys:
        return []

    opens, highs, lows, closes, vols = (
        spot_day_bars[c].to_numpy(dtype=np.float64)
        for c in ("open", "high", "low", "close", "volume")
    )
    times = spot_day_bars.index.time
    ema20_arr = ema_values(closes, span=20)
    tp_arr = (highs + lows + closes) / 3.0
    eff_vols = np.where(np.sum(vols) > 0, np.clip(vols, 1.0, None), 1.0)
    vwap_arr = np.cumsum(tp_arr * eff_vols) / np.maximum(1.0, np.cumsum(eff_vols))
    from engine.feature_bus import compute_causal_bar_microstructure

    micro_arrs = compute_causal_bar_microstructure(spot_day_bars)
    ofi_arr, vpin_arr = micro_arrs["ofi_bar"], micro_arrs["vpin_bar"]
    htf_arr, atr_pct_arr = micro_arrs["htf_ema_diff_atr"], micro_arrs["atr_pct"]
    open_pcr: Optional[float] = None

    ib_mask = (times >= dt_time(9, 15)) & (times < dt_time(10, 15))
    if int(np.sum(ib_mask)) < 6:
        return []
    ib_high, ib_low = float(np.max(highs[ib_mask])), float(np.min(lows[ib_mask]))
    ib_range = ib_high - ib_low
    if ib_range <= 0:
        return []
    ib_inside_pd = ib_high <= pdh and ib_low >= pdl
    ib_pct = (ib_range / max(1.0, float(closes[0]))) * 100.0
    am_mask = (times >= dt_time(9, 15)) & (times <= dt_time(12, 30))
    noon_hi = float(np.max(highs[am_mask])) if np.any(am_mask) else ib_high
    noon_lo = float(np.min(lows[am_mask])) if np.any(am_mask) else ib_low

    lot_sz = get_fno_lot_size(und, expiry_date=date.fromisoformat(exp_str))
    sq_gen = intraday_squareoff_cutoff(session_date, is_derivative=True)
    sq_0dte_theta = min(sq_gen, dt_time(14, 55))
    trades_out: list[ReplayTradeRecord] = []
    fired: set[str] = set()
    is_nse = und in NSE_INDEX_OPTION_ROOTS

    for j in range(12, len(spot_day_bars)):
        cur_t = times[j]
        in_trinity = (
            dte_trading == 0
            and dt_time(10, 15) <= cur_t <= dt_time(10, 35)
            and ("S3_0DTE_GEX_FLY" not in fired and "S4_0DTE_CONDOR_COMB" not in fired)
        )
        in_s2 = (
            und in S2_INDICES
            and dte_trading in (0, 2, 3, 4)
            and dt_time(11, 45) <= cur_t <= dt_time(14, 15)
            and "S2_PM_PB_CR" not in fired
        )
        in_s1 = (
            dte_trading == 0
            and dt_time(12, 35) <= cur_t <= dt_time(13, 55)
            and "S1_0DTE_BO_EMA" not in fired
        )
        if not (in_trinity or in_s2 or in_s1):
            continue

        cur_ts = pd.Timestamp(spot_day_bars.index[j])
        spot = float(closes[j])
        snap_pos = bisect.bisect_right(ts_keys, cur_ts) - 1
        snap = snaps_by_ts[ts_keys[snap_pos]] if snap_pos >= 0 else None
        if not snap:
            continue
        atm_iv, skew_25d = _extract_atm_iv_and_skew(snap, spot)
        if atm_iv is None or atm_iv <= 0:
            continue
        vrp = float(atm_iv - rv20)
        has_gex, net_gex, dist_flip = (
            _compute_net_gex_and_flip(snap, spot) if (in_trinity or in_s1) else (False, 0.0, 0.5)
        )
        slip_bps = float(cfg.base_half_spread_bps) + float(cfg.mpp_impact_bps) * float(
            np.clip(max(rv20, atm_iv) / 15.0, 0.85, 2.25)
        )
        atr_proxy = max(spot * 0.0015, float(np.mean(highs[: j + 1] - lows[: j + 1])))
        vwap_val, ema_cur, ema_ref = (
            float(vwap_arr[j]),
            float(ema20_arr[j]),
            float(ema20_arr[max(0, j - 3)]),
        )
        ce_oi = sum(float(c.get("oi") or 0.0) for c in snap if c.get("option_type") == "CE")
        pe_oi = sum(float(c.get("oi") or 0.0) for c in snap if c.get("option_type") == "PE")
        cur_pcr = (pe_oi / ce_oi) if ce_oi > 0 else 1.0
        if open_pcr is None:
            open_pcr = cur_pcr
        ret3_atr = (spot - float(closes[max(0, j - 3)])) / atr_proxy
        ofi_v = float(ofi_arr[j])
        vpin_v = float(vpin_arr[j])
        htf_v = float(htf_arr[j])
        feats = {
            "dist_to_level_atr": round(abs(spot - ib_high) / atr_proxy, 4),
            "extension_from_vwap_atr": round((spot - vwap_val) / atr_proxy, 4),
            "squeeze_duration_bars": 4.0 if ib_pct <= 0.85 else 1.0,
            "tod_rvol": round(max(0.5, min(3.0, rv20 / 14.0)), 4),
            "constituent_lead_impulse": round(ret3_atr, 4),
            "index_ad_ratio": round(1.0 + 0.4 * float(np.tanh(htf_v)), 4),
            "pct_above_vwap": round(
                float(np.mean(closes[max(0, j - 11) : j + 1] > vwap_arr[max(0, j - 11) : j + 1])),
                4,
            ),
            "delta_cvd_slope": round((ema_cur - ema_ref) / atr_proxy, 4),
            "obi_5_persistence": round(float(np.mean(ofi_arr[max(0, j - 2) : j + 1])), 4),
            "spread_bps": round(slip_bps, 4),
            "net_gex_regime_num": 1.0 if net_gex > 0 else -1.0,
            "dist_to_gamma_flip_pct": round(dist_flip, 4),
            "pcr_change": round(cur_pcr - open_pcr, 4),
            "futures_basis_bps": round(float(atr_pct_arr[j]) * 10.0, 4),
            "dte": float(dte_trading),
            "iv_atm": round(atm_iv, 4),
            "vrp": round(vrp, 4),
            "session_bucket_num": 1.0 if cur_t < dt_time(11, 30) else 2.0,
            "is_event_window": 0.0,
            "ofi_imbalance": round(ofi_v, 4),
            "vpin_toxicity": round(vpin_v, 4),
            "charm_decay_pressure": round(1.0 / max(1, dte_trading + 1), 4),
            "iv_skew_25d": round(float(skew_25d or 0.0), 4),
        }

        if in_trinity and vrp > 0:
            s3_cond = bool(has_gex and net_gex > 0 and ib_inside_pd and ib_pct <= 0.85)
            if s3_cond:
                sc, sp = (
                    _pick_atm_contract(snap, opt_type="CE", spot=spot),
                    _pick_atm_contract(snap, opt_type="PE", spot=spot),
                )
                lc = _pick_strike_by_delta(
                    snap,
                    opt_type="CE",
                    target_abs_delta=0.12,
                    min_strike=(sc["strike"] + 1.0 if sc else None),
                )
                lp = _pick_strike_by_delta(
                    snap,
                    opt_type="PE",
                    target_abs_delta=0.12,
                    max_strike=(sp["strike"] - 1.0 if sp else None),
                )
                if sc and sp and lc and lp:
                    legs = [(sc, "SELL"), (lc, "BUY"), (sp, "SELL"), (lp, "BUY")]
                    cred = (sc["ltp"] + sp["ltp"]) - (lc["ltp"] + lp["ltp"])
                    qty = lot_sz * 2
                    if cred > 2.0 and _passes_credit_tco_parity_gate(
                        legs,
                        credit_per_unit=cred,
                        quantity=qty,
                        opt_exchange=opt_exchange,
                        session_date=session_date,
                        cfg=cfg,
                    ):
                        ex_ts, ex_marks = _simulate_exit_walk(
                            legs=legs,
                            flow_type="NET_CREDIT",
                            sl_prem=cred * 1.30,
                            tp_prem=cred * 0.62,
                            entry_idx=j,
                            spot_bars=spot_day_bars,
                            ema20_arr=ema20_arr,
                            snaps_by_ts=snaps_by_ts,
                            ts_keys=ts_keys,
                            sq_time=sq_0dte_theta,
                        )
                        trades_out.append(
                            _settle_spread_trade(
                                sleeve="S3_0DTE_GEX_FLY",
                                underlying=und,
                                opt_exchange=opt_exchange,
                                expiry_date=exp_str,
                                session_date=session_date,
                                trigger_ts=cur_ts,
                                exit_ts=ex_ts,
                                structure="IRON_FLY",
                                regime="POSITIVE_GEX_PIN",
                                legs=legs,
                                entry_marks={c["symbol"]: float(c["ltp"]) for c, _ in legs},
                                exit_marks=ex_marks,
                                quantity=qty,
                                risk_inr=max(1000.0, cred * 0.30 * qty),
                                slippage_bps=slip_bps,
                                features=feats,
                                cfg=cfg,
                            )
                        )
                        fired.add("S3_0DTE_GEX_FLY")
            elif is_nse:
                sc = _pick_strike_by_delta(
                    snap, opt_type="CE", target_abs_delta=0.20, min_strike=spot
                )
                sp = _pick_strike_by_delta(
                    snap, opt_type="PE", target_abs_delta=0.20, max_strike=spot
                )
                if sc and sp:
                    for wd in (0.06, 0.09, 0.12):
                        lc = _pick_strike_by_delta(
                            snap, opt_type="CE", target_abs_delta=wd, min_strike=sc["strike"] + 1.0
                        )
                        lp = _pick_strike_by_delta(
                            snap, opt_type="PE", target_abs_delta=wd, max_strike=sp["strike"] - 1.0
                        )
                        if lc and lp and ((sc["ltp"] + sp["ltp"]) - (lc["ltp"] + lp["ltp"])) > 3.0:
                            legs = [(sc, "SELL"), (lc, "BUY"), (sp, "SELL"), (lp, "BUY")]
                            cred = (sc["ltp"] + sp["ltp"]) - (lc["ltp"] + lp["ltp"])
                            qty = lot_sz * 3
                            if not _passes_credit_tco_parity_gate(
                                legs,
                                credit_per_unit=cred,
                                quantity=qty,
                                opt_exchange=opt_exchange,
                                session_date=session_date,
                                cfg=cfg,
                            ):
                                continue
                            ex_ts, ex_marks = _simulate_exit_walk(
                                legs=legs,
                                flow_type="NET_CREDIT",
                                sl_prem=cred * 1.45,
                                tp_prem=cred * 0.40,
                                entry_idx=j,
                                spot_bars=spot_day_bars,
                                ema20_arr=ema20_arr,
                                snaps_by_ts=snaps_by_ts,
                                ts_keys=ts_keys,
                                sq_time=sq_0dte_theta,
                            )
                            trades_out.append(
                                _settle_spread_trade(
                                    sleeve="S4_0DTE_CONDOR_COMB",
                                    underlying=und,
                                    opt_exchange=opt_exchange,
                                    expiry_date=exp_str,
                                    session_date=session_date,
                                    trigger_ts=cur_ts,
                                    exit_ts=ex_ts,
                                    structure="IRON_CONDOR",
                                    regime="LOW_VOL_THETA",
                                    legs=legs,
                                    entry_marks={c["symbol"]: float(c["ltp"]) for c, _ in legs},
                                    exit_marks=ex_marks,
                                    quantity=qty,
                                    risk_inr=max(1000.0, cred * 0.45 * qty),
                                    slippage_bps=slip_bps,
                                    features=feats,
                                    cfg=cfg,
                                )
                            )
                            fired.add("S4_0DTE_CONDOR_COMB")
                            break

        if in_s2 and vrp > 0:
            o_c, h_c, l_c = float(opens[j]), float(highs[j]), float(lows[j])
            s2_bull = (
                spot > ema_cur > vwap_val
                and spot > ib_high
                and l_c <= ema_cur
                and spot > o_c
                and ema_cur > ema_ref
            )
            s2_bear = (
                spot < ema_cur < vwap_val
                and spot < ib_low
                and h_c >= ema_cur
                and spot < o_c
                and ema_cur < ema_ref
            )
            if s2_bull or s2_bear:
                ot = "PE" if s2_bull else "CE"
                short_leg = _pick_strike_by_delta(snap, opt_type=ot, target_abs_delta=0.22)
                if short_leg is not None:
                    for wd in (0.08, 0.10, 0.12):
                        long_leg = _pick_strike_by_delta(
                            snap,
                            opt_type=ot,
                            target_abs_delta=wd,
                            max_strike=(short_leg["strike"] - 1.0 if s2_bull else None),
                            min_strike=(short_leg["strike"] + 1.0 if s2_bear else None),
                        )
                        if long_leg is None:
                            continue
                        cred = float(short_leg["ltp"]) - float(long_leg["ltp"])
                        width = abs(float(short_leg["strike"]) - float(long_leg["strike"]))
                        min_ratio = (
                            0.12
                            if (dte_trading == 0 and width <= max(100.0, spot * 0.002))
                            else 0.16
                        )
                        if (
                            cred >= 7.0
                            and width > cred + 10.0
                            and (cred / max(1.0, width)) >= min_ratio
                        ):
                            legs = [(short_leg, "SELL"), (long_leg, "BUY")]
                            qty = lot_sz * 3
                            if not _passes_credit_tco_parity_gate(
                                legs,
                                credit_per_unit=cred,
                                quantity=qty,
                                opt_exchange=opt_exchange,
                                session_date=session_date,
                                cfg=cfg,
                            ):
                                continue
                            sl_mult = max(0.25, float(cfg.s2_sl_credit_mult))
                            ex_ts, ex_marks = _simulate_exit_walk(
                                legs=legs,
                                flow_type="NET_CREDIT",
                                sl_prem=cred * (1.0 + sl_mult),
                                tp_prem=cred * 0.40,
                                entry_idx=j,
                                spot_bars=spot_day_bars,
                                ema20_arr=ema20_arr,
                                snaps_by_ts=snaps_by_ts,
                                ts_keys=ts_keys,
                                sq_time=sq_gen,
                            )
                            trades_out.append(
                                _settle_spread_trade(
                                    sleeve="S2_PM_PB_CR",
                                    underlying=und,
                                    opt_exchange=opt_exchange,
                                    expiry_date=exp_str,
                                    session_date=session_date,
                                    trigger_ts=cur_ts,
                                    exit_ts=ex_ts,
                                    structure="BULL_PUT_SPREAD" if s2_bull else "BEAR_CALL_SPREAD",
                                    regime="PM_TREND_PULLBACK",
                                    legs=legs,
                                    entry_marks={c["symbol"]: float(c["ltp"]) for c, _ in legs},
                                    exit_marks=ex_marks,
                                    quantity=qty,
                                    risk_inr=max(1000.0, cred * sl_mult * qty),
                                    slippage_bps=slip_bps,
                                    features=feats,
                                    cfg=cfg,
                                )
                            )
                            fired.add("S2_PM_PB_CR")
                            break

        if in_s1:
            prev_c, prev2_c = float(closes[j - 1]), float(closes[max(0, j - 2)])
            bull_cross = prev_c <= noon_hi * 1.0015 or (
                prev2_c <= noon_hi * 1.0015 and spot <= noon_hi * 1.0035
            )
            bear_cross = prev_c >= noon_lo * 0.9985 or (
                prev2_c >= noon_lo * 0.9985 and spot >= noon_lo * 0.9965
            )
            s1_bull = spot > noon_hi and bull_cross and spot > vwap_val and ema_cur > ema_ref
            s1_bear = spot < noon_lo and bear_cross and spot < vwap_val and ema_cur < ema_ref
            if s1_bull or s1_bear:
                ot = "CE" if s1_bull else "PE"
                long_leg = _pick_strike_by_delta(snap, opt_type=ot, target_abs_delta=0.60)
                short_leg = _pick_strike_by_delta(
                    snap,
                    opt_type=ot,
                    target_abs_delta=0.25,
                    min_strike=(long_leg["strike"] + 1.0 if (long_leg and s1_bull) else None),
                    max_strike=(long_leg["strike"] - 1.0 if (long_leg and s1_bear) else None),
                )
                if long_leg and short_leg:
                    deb = float(long_leg["ltp"]) - float(short_leg["ltp"])
                    width = abs(float(long_leg["strike"]) - float(short_leg["strike"]))
                    if deb >= 4.0 and (width - deb) > 0.02:
                        legs = [(long_leg, "BUY"), (short_leg, "SELL")]
                        qty = lot_sz * 2
                        ex_ts, ex_marks = _simulate_exit_walk(
                            legs=legs,
                            flow_type="NET_DEBIT",
                            sl_prem=deb * 0.60,
                            tp_prem=min(width, deb * 2.20),
                            entry_idx=j,
                            spot_bars=spot_day_bars,
                            ema20_arr=ema20_arr,
                            snaps_by_ts=snaps_by_ts,
                            ts_keys=ts_keys,
                            sq_time=sq_gen,
                            spot_trail_dir="BULLISH" if s1_bull else "BEARISH",
                            spot_trail_bars=3,
                        )
                        trades_out.append(
                            _settle_spread_trade(
                                sleeve="S1_0DTE_BO_EMA",
                                underlying=und,
                                opt_exchange=opt_exchange,
                                expiry_date=exp_str,
                                session_date=session_date,
                                trigger_ts=cur_ts,
                                exit_ts=ex_ts,
                                structure="BULL_CALL_SPREAD" if s1_bull else "BEAR_PUT_SPREAD",
                                regime="TREND_EXPANSION",
                                legs=legs,
                                entry_marks={c["symbol"]: float(c["ltp"]) for c, _ in legs},
                                exit_marks=ex_marks,
                                quantity=qty,
                                risk_inr=max(1000.0, deb * 0.40 * qty),
                                slippage_bps=slip_bps,
                                features=feats,
                                cfg=cfg,
                            )
                        )
                        fired.add("S1_0DTE_BO_EMA")
    return trades_out
