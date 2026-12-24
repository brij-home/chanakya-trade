"""research/gg4_pricing.py — Strike selection, spread marking, TCO gate & GEX helpers for GG4 replay."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Optional, Sequence

import pandas as pd

from alpha.meta_model import LGBMPurgedMetaArtifact
from config.constants import IST_ZONE
from config.quant_policy import S2_SL_CREDIT_MULT
from engine.order_lifecycle import record_execution_tco
from engine.spread_tco_gate import evaluate_credit_spread_tco_gate
from market.instruments import round_to_tick
from research.accelerated_replay import (
    ReplayTradeRecord,
    SleeveCalibrationMetrics,
    _compute_charges_inr,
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
    import math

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
    """Compute Fyers Prime TCO + tick-rounded dynamic slippage PnL for a multi-leg trade."""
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
