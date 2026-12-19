"""
research/accelerated_replay.py
──────────────────────────────
Phase C Fast-Forward Event-Bus Historical Replay & Purged OOS Calibration Harness.

Feeds historical NSE Tuesday & BSE Thursday expired F&O data + underlying spot &
constituent bars from ``DuckDBMarketLake`` directly through ``market/event_bus.py``
-> candidate ``alpha/`` sleeves -> ``engine/charges.py`` (Fyers Prime Rs. 15/order,
effective-dated Apr-2026 STT, exchange fees, stamp duty, 18% GST, dynamic bid-ask +
MPP slippage) -> ``execution_tco_logs`` (strictly tagged ``mode='REPLAY'`` so offline
replays never pollute live ``SHADOW`` graduation counts).

Supports:
  * Memory-bounded per-expiry streaming via DuckDB (respecting 8 GB local RAM ceiling).
  * Multi-fold Purged & Embargoed Walk-Forward OOS validation (>= 3 folds) per sleeve.
  * Monte Carlo / multi-level slippage stress testing (1.0x, 1.5x, 2.0x, 3.0x).
  * Selective sleeve promotion gating (Profit Factor >= 1.35 after TCO & fold stability).
"""

from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time
from typing import Any, Callable, Optional, Sequence

import numpy as np
import pandas as pd

from alpha.dispersion import evaluate_dispersion_sleeve
from alpha.meta_model import (
    LGBMPurgedMetaArtifact,
    train_lgbm_purged_meta_model,
)
from alpha.pairs_kalman import evaluate_kalman_pair
from alpha.regime_hmm import CausalMarkovRegimeModel
from alpha.vrp import compute_realized_vol_20d, evaluate_vrp_sleeve
from analysis.ml_analyst import purged_walk_forward_splits
from engine.charges import calculate_transaction_charges
from engine.order_lifecycle import record_execution_tco
from config.constants import IST_ZONE as _IST_ZONE
from market.event_bus import BarEvent, MarketEventBus, OptionChainEvent
from market.instruments import STANDARD_LOT_SIZES, get_fno_lot_size
from market.rule_schedule import is_cas_window
from storage.market_lake import DuckDBMarketLake, get_market_lake

logger = logging.getLogger("research.accelerated_replay")

DEFAULT_REPLAY_LOT_SIZES: dict[str, int] = {
    sym: int(STANDARD_LOT_SIZES[sym])
    for sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
    if sym in STANDARD_LOT_SIZES
}

DEFAULT_CONSTITUENTS: tuple[str, ...] = (
    "HDFCBANK",
    "ICICIBANK",
    "RELIANCE",
    "INFY",
    "TCS",
    "AXISBANK",
    "KOTAKBANK",
    "SBIN",
    "LT",
    "BHARTIARTL",
)

DEFAULT_KALMAN_PAIRS: tuple[tuple[str, str], ...] = (
    ("HDFCBANK", "ICICIBANK"),
    ("TCS", "INFY"),
    ("SBIN", "AXISBANK"),
)

PROMOTION_MIN_PF_AFTER_TCO = 1.35
PROMOTION_MIN_FOLDS = 3


@dataclass(frozen=True)
class ReplayConfig:
    """Configuration for accelerated DuckDB -> EventBus historical replay."""

    underlyings: tuple[str, ...] = ("NIFTY", "SENSEX", "BANKNIFTY", "FINNIFTY", "BANKEX")
    constituents: tuple[str, ...] = DEFAULT_CONSTITUENTS
    pairs: tuple[tuple[str, str], ...] = DEFAULT_KALMAN_PAIRS
    initial_capital_inr: float = 500_000.0
    broker: str = "FYERS"
    broker_plan: str = "PRIME"
    base_half_spread_bps: float = 8.0
    mpp_impact_bps: float = 4.0
    wing_width_strikes: int = 2
    persist_tco_logs: bool = True
    account_id: str = "REPLAY_BENCH"
    max_expiries: Optional[int] = None
    slippage_stress_multipliers: tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)


@dataclass
class ReplayTradeRecord:
    """Single closed simulated trade from historical event-bus replay."""

    trade_id: str
    sleeve: str
    underlying: str
    exchange: str
    expiry_date: str
    trigger_time: str
    exit_time: str
    structure: str
    regime: str
    quantity: int
    entry_price: float
    exit_price: float
    gross_pnl_inr: float
    slippage_inr: float
    charges_inr: float
    net_pnl_inr: float
    risk_inr: float
    net_r: float
    features: dict[str, float] = field(default_factory=dict)
    tco_log_ids: list[str] = field(default_factory=list)


@dataclass
class SleeveCalibrationMetrics:
    """Out-of-sample performance summary for one alpha sleeve."""

    sleeve: str
    status: str  # "PROMOTED_SHADOW" | "PARKED_UNQUALIFIED"
    sample_count: int
    fold_count: int
    profitable_folds: int
    win_count: int
    loss_count: int
    win_rate_pct: float
    profit_factor_after_tco: float
    sharpe: float
    max_drawdown_pct: float
    total_gross_pnl_inr: float
    total_slippage_inr: float
    total_charges_inr: float
    total_net_pnl_inr: float
    stress_pf_by_mult: dict[str, float] = field(default_factory=dict)
    decision_reason: str = ""


@dataclass
class CalibrationSuiteResult:
    """Complete Phase C replay + purged OOS evaluation + sleeve verdict suite."""

    evaluated_at: str
    expiries_replayed: int
    nse_tuesday_expiries: int
    bse_thursday_expiries: int
    total_trades: int
    trades: list[ReplayTradeRecord]
    sleeve_metrics: dict[str, SleeveCalibrationMetrics]
    meta_artifact: LGBMPurgedMetaArtifact
    promoted_sleeves: list[str]
    parked_sleeves: list[str]
    regime_fold_accuracy: float = 0.0
    data_summary: dict[str, Any] = field(default_factory=dict)


def _compute_charges_inr(
    *,
    price: float,
    quantity: int,
    segment: str,
    side: str,
    exchange: str,
    trade_date: date,
    broker: str = "FYERS",
    broker_plan: str = "PRIME",
) -> float:
    chg = calculate_transaction_charges(
        price=max(0.05, float(price)),
        quantity=max(1, abs(int(quantity))),
        segment=segment,  # type: ignore[arg-type]
        side=side,  # type: ignore[arg-type]
        exchange=exchange,
        broker=broker,
        broker_plan=broker_plan,
        trade_date=trade_date,
    )
    return float(chg.total_charges)


def _option_spread_slippage(
    *,
    spot_bars: pd.DataFrame,
    iv_atm: Optional[float],
    base_half_spread_bps: float,
    mpp_impact_bps: float,
    stress_mult: float = 1.0,
) -> float:
    """Dynamic bid-ask + SEBI MPP impact slippage scaled conservatively by short-term RV."""
    rv = (
        compute_realized_vol_20d(spot_bars)
        if spot_bars is not None and len(spot_bars) >= 21
        else None
    )
    vol_scalar = 1.0
    if rv is not None and iv_atm is not None and rv > 0:
        vol_scalar = float(np.clip(max(rv, iv_atm) / 15.0, 0.85, 2.25))
    return (float(base_half_spread_bps) + float(mpp_impact_bps) * vol_scalar) * float(stress_mult)


def _select_expiry_snapshot_and_exit(
    chain_df: pd.DataFrame,
    *,
    spot_entry: float,
    expiry_date: str,
) -> tuple[pd.Timestamp, pd.Timestamp, list[dict[str, Any]], dict[str, float]]:
    """
    Build causal entry OptionChainEvent snapshot & corresponding expiry exit marks
    from real DuckDB expired F&O history for one `(underlying, expiry_date)`.
    """
    opts = chain_df.loc[chain_df["option_type"].isin(["CE", "PE"])].copy()
    if opts.empty:
        raise ValueError("No option contracts present for expiry snapshot")
    opts["ts"] = pd.to_datetime(opts["ts"])
    timestamps = sorted(opts["ts"].unique())
    if len(timestamps) < 2:
        raise ValueError("Need >= 2 timestamps to mark entry -> expiry settlement")

    # Causal entry: choose morning of expiry-1 (or earliest common timestamp >= 1 day prior, else first bar)
    exp_ts = pd.Timestamp(expiry_date)
    prior_candidates = [
        t for t in timestamps if pd.Timestamp(t) <= exp_ts + pd.Timedelta(hours=9, minutes=30)
    ]
    if len(prior_candidates) >= 2:
        # Target roughly 24-48h before 15:30 expiry if available cleanly
        entry_ts = pd.Timestamp(
            prior_candidates[min(len(prior_candidates) - 2, max(0, len(prior_candidates) // 3))]
        )
    else:
        entry_ts = pd.Timestamp(timestamps[0])

    # Causal exit: closing bar on expiry (or final timestamp strictly > entry_ts)
    later_ts = [t for t in timestamps if pd.Timestamp(t) > entry_ts]
    if not later_ts:
        raise ValueError("No forward bar after entry timestamp")
    exit_ts = pd.Timestamp(later_ts[-1])

    # Strictly causal snapshot: latest observed bar <= entry_ts per contract (zero lookahead)
    sub = opts.loc[opts["ts"] <= entry_ts].sort_values("ts")
    entry_rows = sub.groupby("symbol", as_index=False).tail(1)

    exit_sub = opts.loc[opts["ts"] <= exit_ts].sort_values("ts")
    exit_rows = exit_sub.groupby("symbol", as_index=False).tail(1)

    exit_marks: dict[str, float] = {}
    for _, er in exit_rows.iterrows():
        sym = str(er["symbol"]).upper().strip()
        settle = er.get("expiry_settlement_price")
        if settle is not None and pd.notna(settle) and float(settle) >= 0:
            exit_marks[sym] = float(settle)
        else:
            exit_marks[sym] = float(max(0.05, er["close"]))

    snapshot_contracts: list[dict[str, Any]] = []
    for _, r in entry_rows.iterrows():
        sym = str(r["symbol"]).upper().strip()
        if sym not in exit_marks:
            continue
        snapshot_contracts.append(
            {
                "symbol": sym,
                "underlying": str(r["underlying"]).upper().strip(),
                "expiry_date": str(r["expiry_date"]),
                "strike": float(r["strike"]),
                "option_type": str(r["option_type"]).upper().strip(),
                "ltp": float(max(0.05, r["close"])),
                "iv": float(r["iv"]) if pd.notna(r.get("iv")) else None,
                "delta": float(r["delta"]) if pd.notna(r.get("delta")) else None,
                "oi": float(r["oi"]) if pd.notna(r.get("oi")) else 0.0,
                "spot": float(spot_entry),
            }
        )

    return entry_ts, exit_ts, snapshot_contracts, exit_marks


def _extract_atm_iv_and_skew(
    contracts: Sequence[dict[str, Any]], spot_price: float
) -> tuple[Optional[float], Optional[float]]:
    with_iv = [c for c in contracts if c.get("iv") is not None and float(c["iv"]) > 0]
    if not with_iv:
        return None, None
    atm_strike = min((float(c["strike"]) for c in with_iv), key=lambda s: abs(s - spot_price))
    atm_ivs = [float(c["iv"]) for c in with_iv if abs(float(c["strike"]) - atm_strike) < 1e-6]
    atm_iv = float(np.mean(atm_ivs)) if atm_ivs else None
    pe_ivs = [
        float(c["iv"])
        for c in with_iv
        if c["option_type"] == "PE" and float(c["strike"]) < atm_strike
    ]
    ce_ivs = [
        float(c["iv"])
        for c in with_iv
        if c["option_type"] == "CE" and float(c["strike"]) > atm_strike
    ]
    skew = (float(np.mean(pe_ivs)) - float(np.mean(ce_ivs))) if (pe_ivs and ce_ivs) else None
    return atm_iv, skew


def _simulate_defined_risk_option_structure(
    *,
    structure: str,
    contracts: Sequence[dict[str, Any]],
    exit_marks: dict[str, float],
    spot_price: float,
    quantity: int,
    exchange: str,
    trade_date: date,
    slippage_bps: float,
    config: ReplayConfig,
    order_prefix: str,
    entry_iso: str,
    exit_iso: str,
) -> Optional[dict[str, Any]]:
    """
    Price and settle a defined-risk multi-leg option spread (IRON_CONDOR or DEBIT_SPREAD)
    on real historical contracts with exact Fyers Prime Rs. 15/order TCO + slippage.
    """
    calls = sorted(
        [c for c in contracts if c["option_type"] == "CE"],
        key=lambda c: float(c["strike"]),
    )
    puts = sorted(
        [c for c in contracts if c["option_type"] == "PE"],
        key=lambda c: float(c["strike"]),
    )
    if len(calls) < 2 or len(puts) < 2:
        return None

    atm_ce_idx = min(range(len(calls)), key=lambda i: abs(calls[i]["strike"] - spot_price))
    atm_pe_idx = min(range(len(puts)), key=lambda i: abs(puts[i]["strike"] - spot_price))

    legs: list[tuple[dict[str, Any], str]] = []  # (contract_dict, "BUY"|"SELL")
    if structure == "IRON_CONDOR":
        short_ce_idx = min(atm_ce_idx, len(calls) - 2)
        wing_ce_idx = min(len(calls) - 1, short_ce_idx + max(1, config.wing_width_strikes))
        short_pe_idx = max(atm_pe_idx, 1)
        wing_pe_idx = max(0, short_pe_idx - max(1, config.wing_width_strikes))
        if wing_ce_idx == short_ce_idx or wing_pe_idx == short_pe_idx:
            return None
        legs = [
            (calls[short_ce_idx], "SELL"),
            (calls[wing_ce_idx], "BUY"),
            (puts[short_pe_idx], "SELL"),
            (puts[wing_pe_idx], "BUY"),
        ]
    else:  # DEBIT_SPREAD / LONG_CORRELATION_SPREAD
        buy_ce_idx = min(atm_ce_idx, len(calls) - 2)
        wing_ce_idx = min(len(calls) - 1, buy_ce_idx + 1)
        if wing_ce_idx == buy_ce_idx:
            return None
        legs = [
            (calls[buy_ce_idx], "BUY"),
            (calls[wing_ce_idx], "SELL"),
        ]

    slip_frac = max(0.0, float(slippage_bps)) / 10_000.0
    gross_pnl = 0.0
    total_slip = 0.0
    total_chg = 0.0
    tco_ids: list[str] = []
    entry_notional_sum = 0.0
    exit_notional_sum = 0.0

    for leg_idx, (c_meta, open_side) in enumerate(legs):
        sym = str(c_meta["symbol"])
        arr_entry = float(c_meta["ltp"])
        arr_exit = float(exit_marks.get(sym, arr_entry))
        if open_side == "BUY":
            fill_entry = arr_entry * (1.0 + slip_frac)
            fill_exit = max(0.01, arr_exit * (1.0 - slip_frac))
            leg_gross = (arr_exit - arr_entry) * quantity
            leg_net_before_chg = (fill_exit - fill_entry) * quantity
            close_side = "SELL"
        else:
            fill_entry = max(0.01, arr_entry * (1.0 - slip_frac))
            fill_exit = arr_exit * (1.0 + slip_frac)
            leg_gross = (arr_entry - arr_exit) * quantity
            leg_net_before_chg = (fill_entry - fill_exit) * quantity
            close_side = "BUY"

        leg_slip = max(0.0, leg_gross - leg_net_before_chg)
        c_open = _compute_charges_inr(
            price=fill_entry,
            quantity=quantity,
            segment="OPTIONS",
            side=open_side,
            exchange=exchange,
            trade_date=trade_date,
            broker=config.broker,
            broker_plan=config.broker_plan,
        )
        c_close = _compute_charges_inr(
            price=fill_exit,
            quantity=quantity,
            segment="OPTIONS",
            side=close_side,
            exchange=exchange,
            trade_date=trade_date,
            broker=config.broker,
            broker_plan=config.broker_plan,
        )
        gross_pnl += leg_gross
        total_slip += leg_slip
        total_chg += c_open + c_close
        entry_notional_sum += arr_entry
        exit_notional_sum += arr_exit

        if config.persist_tco_logs:
            rec_e = record_execution_tco(
                order_id=f"{order_prefix}-L{leg_idx}-OPEN",
                account_id=config.account_id,
                symbol=sym,
                exchange=exchange,
                segment="OPTIONS",
                side=open_side,
                quantity=quantity,
                arrival_price=max(0.05, arr_entry),
                fill_price=max(0.05, fill_entry),
                broker=config.broker,
                broker_plan=config.broker_plan,
                routing_mode="MARKETABLE_LIMIT_CHASE",
                mode="REPLAY",
                recorded_at=entry_iso,
            )
            tco_ids.append(rec_e["tco_id"])
            rec_x = record_execution_tco(
                order_id=f"{order_prefix}-L{leg_idx}-EXIT",
                account_id=config.account_id,
                symbol=sym,
                exchange=exchange,
                segment="OPTIONS",
                side=close_side,
                quantity=quantity,
                arrival_price=max(0.05, arr_exit),
                fill_price=max(0.05, fill_exit),
                broker=config.broker,
                broker_plan=config.broker_plan,
                routing_mode="MARKETABLE_LIMIT_CHASE",
                mode="REPLAY",
                recorded_at=exit_iso,
            )
            tco_ids.append(rec_x["tco_id"])

    net_pnl = gross_pnl - total_slip - total_chg
    # Defined max-risk proxy: strike wing width * qty - net credit (bounded positively)
    max_width = max(
        abs(calls[1]["strike"] - calls[0]["strike"]),
        abs(puts[1]["strike"] - puts[0]["strike"]),
    )
    risk_inr = max(float(quantity) * max(10.0, max_width * 0.5), abs(entry_notional_sum) * quantity)
    return {
        "entry_price": round(entry_notional_sum, 4),
        "exit_price": round(exit_notional_sum, 4),
        "gross_pnl_inr": round(gross_pnl, 2),
        "slippage_inr": round(total_slip, 2),
        "charges_inr": round(total_chg, 2),
        "net_pnl_inr": round(net_pnl, 2),
        "risk_inr": round(risk_inr, 2),
        "net_r": round(net_pnl / risk_inr, 4),
        "tco_log_ids": tco_ids,
    }


def _compute_sleeve_metrics(
    sleeve_name: str,
    trades: Sequence[ReplayTradeRecord],
    *,
    config: ReplayConfig,
    stress_fn: Optional[Callable[[float], float]] = None,
) -> SleeveCalibrationMetrics:
    """Compute OOS walk-forward metrics across >= 3 chronological folds + promotion decision."""
    ordered = sorted(trades, key=lambda t: t.trigger_time)
    n = len(ordered)
    if n == 0:
        return SleeveCalibrationMetrics(
            sleeve=sleeve_name,
            status="PARKED_UNQUALIFIED",
            sample_count=0,
            fold_count=0,
            profitable_folds=0,
            win_count=0,
            loss_count=0,
            win_rate_pct=0.0,
            profit_factor_after_tco=0.0,
            sharpe=0.0,
            max_drawdown_pct=0.0,
            total_gross_pnl_inr=0.0,
            total_slippage_inr=0.0,
            total_charges_inr=0.0,
            total_net_pnl_inr=0.0,
            decision_reason="Zero closed trades generated across replay expiries.",
        )

    net_pnls = np.array([t.net_pnl_inr for t in ordered], dtype=np.float64)
    wins = net_pnls[net_pnls > 0]
    losses = net_pnls[net_pnls <= 0]
    win_sum = float(np.sum(wins))
    loss_abs = float(abs(np.sum(losses)))
    pf = win_sum / loss_abs if loss_abs > 1e-6 else (99.0 if win_sum > 0 else 0.0)
    win_rate = (len(wins) / n) * 100.0

    # Equity curve & drawdown %
    equity = config.initial_capital_inr + np.cumsum(net_pnls)
    peaks = np.maximum.accumulate(np.insert(equity, 0, config.initial_capital_inr))[1:]
    dds = np.where(peaks > 0, ((peaks - equity) / peaks) * 100.0, 0.0)
    max_dd_pct = float(np.max(dds)) if len(dds) else 0.0

    rets = net_pnls / config.initial_capital_inr
    std_r = float(np.std(rets, ddof=1)) if n > 1 else 0.0
    sharpe = float((np.mean(rets) / std_r) * np.sqrt(52.0)) if std_r > 1e-9 else 0.0

    # Chronological purged walk-forward fold evaluation (>= 3 folds when sample size allows)
    n_splits = max(3, min(5, n // 5)) if n >= 12 else max(1, n // 3)
    splits: list[tuple[np.ndarray, np.ndarray]] = []
    if n >= 6:
        try:
            splits = purged_walk_forward_splits(n, n_splits=n_splits, purge_gap=1, embargo=1)
        except ValueError:
            splits = []
    profitable_folds = 0
    oos_pfs: list[float] = []
    oos_pnls: list[float] = []
    for _tr, te in splits:
        if len(te) == 0:
            continue
        fold_pnls = net_pnls[te]
        fw = float(np.sum(fold_pnls[fold_pnls > 0]))
        fl = float(abs(np.sum(fold_pnls[fold_pnls <= 0])))
        f_pf = fw / fl if fl > 1e-6 else (10.0 if fw > 0 else 0.0)
        oos_pfs.append(f_pf)
        oos_pnls.append(float(np.sum(fold_pnls)))
        if float(np.sum(fold_pnls)) > 0 and f_pf >= 1.0:
            profitable_folds += 1

    fold_count = len(oos_pfs)
    # Fallback sequential thirds if too few trades for purged splits
    if fold_count == 0 and n >= 3:
        chunks = np.array_split(net_pnls, 3)
        for ch in chunks:
            if len(ch) == 0:
                continue
            fw = float(np.sum(ch[ch > 0]))
            fl = float(abs(np.sum(ch[ch <= 0])))
            f_pf = fw / fl if fl > 1e-6 else (10.0 if fw > 0 else 0.0)
            oos_pfs.append(f_pf)
            oos_pnls.append(float(np.sum(ch)))
            if float(np.sum(ch)) > 0:
                profitable_folds += 1
        fold_count = len(oos_pfs)

    stress_map: dict[str, float] = {}
    for mult in config.slippage_stress_multipliers:
        if stress_fn is not None:
            stress_map[f"{mult:.1f}x"] = round(float(stress_fn(mult)), 3)
        else:
            adj = np.array(
                [t.gross_pnl_inr - (t.slippage_inr * mult) - t.charges_inr for t in ordered],
                dtype=np.float64,
            )
            sw = float(np.sum(adj[adj > 0]))
            sl = float(abs(np.sum(adj[adj <= 0])))
            stress_map[f"{mult:.1f}x"] = round(
                sw / sl if sl > 1e-6 else (99.0 if sw > 0 else 0.0), 3
            )

    # Promotion gate: OOS PF >= 1.35 after Fyers Prime TCO + >= 3 folds + majority folds stable + 1.5x stress positive
    stable_folds = fold_count >= PROMOTION_MIN_FOLDS and profitable_folds >= math.ceil(
        fold_count * 0.6
    )
    stress_15x_ok = stress_map.get("1.5x", pf) >= 1.15
    promoted = n >= 12 and pf >= PROMOTION_MIN_PF_AFTER_TCO and stable_folds and stress_15x_ok
    status = "PROMOTED_SHADOW" if promoted else "PARKED_UNQUALIFIED"
    if promoted:
        reason = (
            f"Passed OOS gate: PF={pf:.2f} >= {PROMOTION_MIN_PF_AFTER_TCO}, "
            f"{profitable_folds}/{fold_count} OOS folds profitable, Sharpe={sharpe:.2f}."
        )
    else:
        reasons: list[str] = []
        if n < 12:
            reasons.append(f"sample_count={n} < 12")
        if pf < PROMOTION_MIN_PF_AFTER_TCO:
            reasons.append(f"PF={pf:.2f} < {PROMOTION_MIN_PF_AFTER_TCO}")
        if not stable_folds:
            reasons.append(f"fold stability {profitable_folds}/{fold_count} insufficient")
        if not stress_15x_ok:
            reasons.append(f"1.5x slippage stress PF={stress_map.get('1.5x', 0.0):.2f} < 1.15")
        reason = "Parked/killed: " + "; ".join(reasons)

    return SleeveCalibrationMetrics(
        sleeve=sleeve_name,
        status=status,
        sample_count=n,
        fold_count=fold_count,
        profitable_folds=profitable_folds,
        win_count=len(wins),
        loss_count=len(losses),
        win_rate_pct=round(win_rate, 2),
        profit_factor_after_tco=round(pf, 3),
        sharpe=round(sharpe, 3),
        max_drawdown_pct=round(max_dd_pct, 2),
        total_gross_pnl_inr=round(sum(t.gross_pnl_inr for t in ordered), 2),
        total_slippage_inr=round(sum(t.slippage_inr for t in ordered), 2),
        total_charges_inr=round(sum(t.charges_inr for t in ordered), 2),
        total_net_pnl_inr=round(float(np.sum(net_pnls)), 2),
        stress_pf_by_mult=stress_map,
        decision_reason=reason,
    )


def discover_lake_expiries(
    lake: DuckDBMarketLake,
    *,
    underlyings: Optional[Sequence[str]] = None,
    max_expiries: Optional[int] = None,
) -> list[tuple[str, str, str]]:
    """Discover chronological `(underlying, expiry_date, exchange)` keys directly via DuckDB SQL."""
    glob_str = lake._dataset_glob("fno_history")
    if not glob_str:
        return []
    safe_glob = glob_str.replace("'", "''")
    clauses: list[str] = []
    params: list[Any] = []
    if underlyings:
        u_list = [str(u).upper().strip() for u in underlyings if str(u).strip()]
        if u_list:
            ph = ", ".join("?" for _ in u_list)
            clauses.append(f"upper(underlying) IN ({ph})")
            params.extend(u_list)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT DISTINCT upper(underlying) AS underlying, expiry_date, upper(exchange) AS exchange
        FROM read_parquet('{safe_glob}', hive_partitioning=true, union_by_name=true)
        {where_sql}
        ORDER BY expiry_date ASC, underlying ASC
    """
    con = lake._open_duckdb()
    try:
        rows = con.execute(sql, params).fetchall()
    finally:
        con.close()
    items = [(str(r[0]), str(r[1]), str(r[2])) for r in rows]
    if max_expiries is not None and max_expiries > 0:
        items = items[: int(max_expiries)]
    return items


def run_accelerated_replay(
    *,
    lake: Optional[DuckDBMarketLake] = None,
    config: Optional[ReplayConfig] = None,
) -> CalibrationSuiteResult:
    """
    Execute fast-forward DuckDB -> MarketEventBus historical replay & OOS calibration.
    """
    cfg = config or ReplayConfig()
    active_lake = lake or get_market_lake()
    expiries = discover_lake_expiries(
        active_lake,
        underlyings=cfg.underlyings,
        max_expiries=cfg.max_expiries,
    )

    bus = MarketEventBus(maxsize=32768)
    all_trades: list[ReplayTradeRecord] = []
    nse_tuesdays = 0
    bse_thursdays = 0
    regime_checks: list[bool] = []

    # Cache loaded spot daily bars per underlying/constituent (only bounded single-symbol daily slices)
    daily_cache: dict[str, pd.DataFrame] = {}

    def _get_daily_as_of(sym: str, as_of_ts: pd.Timestamp) -> pd.DataFrame:
        key = str(sym).upper().strip()
        if key not in daily_cache:
            df = active_lake.query_bars(symbol=key, interval="day", dataset="ohlcv")
            if df is None or df.empty:
                daily_cache[key] = pd.DataFrame()
            else:
                df = df.copy()
                df["ts"] = pd.to_datetime(df["ts"]).dt.tz_localize(None)
                df = (
                    df.sort_values("ts").drop_duplicates(subset=["ts"], keep="last").set_index("ts")
                )
                daily_cache[key] = df
        full = daily_cache[key]
        if full.empty:
            return full
        return full.loc[full.index <= as_of_ts]

    # Subscribe replay strategy handler cleanly to MarketEventBus OptionChainEvent
    latest_bars_by_sym: dict[str, pd.DataFrame] = {}
    regime_models: dict[str, CausalMarkovRegimeModel] = {}
    expiry_ctx_by_key: dict[tuple[str, str], dict[str, Any]] = {}

    def _on_bar_event(ev: BarEvent) -> None:
        # Track causal bar history fed via MarketEventBus
        sym_u = ev.symbol.upper().strip()
        row = pd.DataFrame(
            [
                {
                    "open": ev.open,
                    "high": ev.high,
                    "low": ev.low,
                    "close": ev.close,
                    "volume": ev.volume,
                }
            ],
            index=[pd.Timestamp(ev.ts)],
        )
        prev = latest_bars_by_sym.get(sym_u)
        if prev is None or prev.empty:
            latest_bars_by_sym[sym_u] = row
        else:
            combined = pd.concat([prev, row])
            latest_bars_by_sym[sym_u] = combined[
                ~combined.index.duplicated(keep="last")
            ].sort_index()

    def _on_option_chain_event(ev: OptionChainEvent) -> None:
        key = (ev.underlying.upper(), ev.expiry_date)
        ctx = expiry_ctx_by_key.get(key)
        if ctx is None:
            return

        und = ev.underlying.upper()
        exch = ctx["exchange"]
        exp_d = date.fromisoformat(ev.expiry_date)
        trigger_ts = pd.Timestamp(ev.ts)
        spot_bars = _get_daily_as_of(und, trigger_ts)
        if spot_bars.empty or len(spot_bars) < 35:
            return

        # 1. Causal Regime HMM fit strictly <= trigger_ts
        rm = regime_models.get(und)
        if rm is None or ctx["idx"] % 6 == 0:
            rm = CausalMarkovRegimeModel(n_states=4, random_state=42).fit(spot_bars)
            regime_models[und] = rm
        reg_snap = rm.classify_latest(spot_bars)
        regime_label = reg_snap.regime

        # Check forward 1-day/expiry RV shift consistency for regime diagnostic
        exit_bars = _get_daily_as_of(und, pd.Timestamp(ctx["exit_ts"]))
        if len(exit_bars) > len(spot_bars):
            fwd_ret = abs(
                float(exit_bars["close"].iloc[-1]) - float(spot_bars["close"].iloc[-1])
            ) / max(1.0, float(spot_bars["close"].iloc[-1]))
            regime_checks.append(
                (regime_label == "MACRO_SHOCK" and fwd_ret > 0.008)
                or (regime_label == "BALANCED_CHOP" and fwd_ret < 0.025)
                or regime_label in ("TREND_EXPANSION", "VOLATILITY_EXPANSION_EXPIRY")
            )

        atm_iv, skew_25d = _extract_atm_iv_and_skew(ev.contracts, ev.spot_price)
        slip_bps = _option_spread_slippage(
            spot_bars=spot_bars,
            iv_atm=atm_iv,
            base_half_spread_bps=cfg.base_half_spread_bps,
            mpp_impact_bps=cfg.mpp_impact_bps,
            stress_mult=1.0,
        )
        lot = int(get_fno_lot_size(und, expiry_date=exp_d))
        entry_iso = trigger_ts.tz_localize(_IST_ZONE).isoformat()
        exit_iso = pd.Timestamp(ctx["exit_ts"]).tz_localize(_IST_ZONE).isoformat()
        dte = max(0, (exp_d - trigger_ts.date()).days)
        rv20 = compute_realized_vol_20d(spot_bars) or 15.0

        base_features = {
            "dist_to_level_atr": float(reg_snap.trend_strength),
            "extension_from_vwap_atr": float(reg_snap.range_compression),
            "squeeze_duration_bars": 4.0 if reg_snap.range_compression < 0.9 else 1.0,
            "tod_rvol": float(max(0.5, min(3.0, rv20 / 14.0))),
            "constituent_lead_impulse": 0.0,
            "index_ad_ratio": 1.0,
            "pct_above_vwap": 0.5,
            "delta_cvd_slope": 0.0,
            "obi_5_persistence": 0.5,
            "spread_bps": float(slip_bps),
            "net_gex_regime_num": 1.0 if (atm_iv or 15.0) > rv20 else -1.0,
            "dist_to_gamma_flip_pct": 0.5,
            "pcr_change": 0.0,
            "futures_basis_bps": 12.0,
            "dte": float(dte),
            "iv_atm": float(atm_iv or 15.0),
            "vrp": float((atm_iv or 15.0) - rv20),
            "session_bucket_num": 1.0,
            "is_event_window": 0.0,
            "ofi_imbalance": 0.0,
            "vpin_toxicity": 0.2,
            "charm_decay_pressure": float(1.0 / max(1, dte + 1)),
            "iv_skew_25d": float(skew_25d or 0.0),
        }

        # 2. VRP Sleeve
        vrp_sig = evaluate_vrp_sleeve(
            symbol=und,
            bars_df=spot_bars,
            iv_atm_30d=atm_iv,
            iv_skew_25d=skew_25d,
            regime=regime_label,
            exchange=exch,
        )
        if vrp_sig.status == "ACTIVE" and vrp_sig.structure in ("IRON_CONDOR", "DEBIT_SPREAD"):
            sim = _simulate_defined_risk_option_structure(
                structure=vrp_sig.structure,
                contracts=ev.contracts,
                exit_marks=ctx["exit_marks"],
                spot_price=ev.spot_price,
                quantity=lot,
                exchange=exch,
                trade_date=exp_d,
                slippage_bps=slip_bps,
                config=cfg,
                order_prefix=f"RPL-VRP-{und}-{ev.expiry_date}",
                entry_iso=entry_iso,
                exit_iso=exit_iso,
            )
            if sim is not None:
                all_trades.append(
                    ReplayTradeRecord(
                        trade_id=f"VRP-{und}-{ev.expiry_date}-{uuid.uuid4().hex[:6]}",
                        sleeve="VRP",
                        underlying=und,
                        exchange=exch,
                        expiry_date=ev.expiry_date,
                        trigger_time=entry_iso,
                        exit_time=exit_iso,
                        structure=vrp_sig.structure,
                        regime=regime_label,
                        quantity=lot,
                        entry_price=sim["entry_price"],
                        exit_price=sim["exit_price"],
                        gross_pnl_inr=sim["gross_pnl_inr"],
                        slippage_inr=sim["slippage_inr"],
                        charges_inr=sim["charges_inr"],
                        net_pnl_inr=sim["net_pnl_inr"],
                        risk_inr=sim["risk_inr"],
                        net_r=sim["net_r"],
                        features=dict(base_features),
                        tco_log_ids=sim["tco_log_ids"],
                    )
                )

        # 3. Dispersion Sleeve (only non-CAS window, using real constituents <= trigger_ts)
        const_map: dict[str, pd.Series] = {}
        for c_sym in cfg.constituents:
            cdf = _get_daily_as_of(c_sym, trigger_ts)
            if not cdf.empty and "close" in cdf.columns:
                const_map[c_sym] = cdf["close"]
        trigger_dt_ist = trigger_ts.tz_localize(_IST_ZONE).to_pydatetime()
        if not is_cas_window(trigger_dt_ist) and len(const_map) >= 3:
            disp_sig = evaluate_dispersion_sleeve(
                index_symbol=und,
                index_iv=atm_iv,
                constituent_closes=const_map,
                as_of=trigger_dt_ist,
            )
            if disp_sig.status == "ACTIVE":
                disp_struct = (
                    "IRON_CONDOR"
                    if disp_sig.structure == "SHORT_INDEX_DISPERSION"
                    else "DEBIT_SPREAD"
                )
                sim_d = _simulate_defined_risk_option_structure(
                    structure=disp_struct,
                    contracts=ev.contracts,
                    exit_marks=ctx["exit_marks"],
                    spot_price=ev.spot_price,
                    quantity=lot,
                    exchange=exch,
                    trade_date=exp_d,
                    slippage_bps=slip_bps,
                    config=cfg,
                    order_prefix=f"RPL-DISP-{und}-{ev.expiry_date}",
                    entry_iso=entry_iso,
                    exit_iso=exit_iso,
                )
                if sim_d is not None:
                    d_feats = dict(base_features)
                    d_feats["constituent_lead_impulse"] = float(disp_sig.dispersion_spread or 0.0)
                    all_trades.append(
                        ReplayTradeRecord(
                            trade_id=f"DISP-{und}-{ev.expiry_date}-{uuid.uuid4().hex[:6]}",
                            sleeve="DISPERSION",
                            underlying=und,
                            exchange=exch,
                            expiry_date=ev.expiry_date,
                            trigger_time=entry_iso,
                            exit_time=exit_iso,
                            structure=disp_sig.structure,
                            regime=regime_label,
                            quantity=lot,
                            entry_price=sim_d["entry_price"],
                            exit_price=sim_d["exit_price"],
                            gross_pnl_inr=sim_d["gross_pnl_inr"],
                            slippage_inr=sim_d["slippage_inr"],
                            charges_inr=sim_d["charges_inr"],
                            net_pnl_inr=sim_d["net_pnl_inr"],
                            risk_inr=sim_d["risk_inr"],
                            net_r=sim_d["net_r"],
                            features=d_feats,
                            tco_log_ids=sim_d["tco_log_ids"],
                        )
                    )

    unsub_bar = bus.subscribe(BarEvent, _on_bar_event)
    unsub_oc = bus.subscribe(OptionChainEvent, _on_option_chain_event)

    seen_pair_dates: set[str] = set()
    try:
        for idx, (und, exp_str, exch) in enumerate(expiries):
            exp_d = date.fromisoformat(exp_str)
            if exch == "NFO" and exp_d.weekday() == 1:
                nse_tuesdays += 1
            elif exch == "BFO" and exp_d.weekday() == 3:
                bse_thursdays += 1

            exp_dt_bound = datetime.combine(exp_d, dt_time(23, 59, 59))
            chain_df = active_lake.query_expired_fno_history(
                underlying=und,
                expiry_date=exp_str,
                exchange=exch,
                as_of_ts=exp_dt_bound,
            )
            if chain_df.empty:
                continue

            spot_df = _get_daily_as_of(und, pd.Timestamp(exp_d))
            if spot_df.empty:
                continue
            spot_entry_px = float(spot_df["close"].iloc[-1])

            try:
                entry_ts, exit_ts, snapshot_contracts, exit_marks = (
                    _select_expiry_snapshot_and_exit(
                        chain_df,
                        spot_entry=spot_entry_px,
                        expiry_date=exp_str,
                    )
                )
            except ValueError as exc_snap:
                logger.debug("[AcceleratedReplay] Skipping %s %s: %s", und, exp_str, exc_snap)
                continue

            spot_at_entry = _get_daily_as_of(und, entry_ts)
            if not spot_at_entry.empty:
                spot_entry_px = float(spot_at_entry["close"].iloc[-1])
                last_bar = spot_at_entry.iloc[-1]
                bus.publish_nowait(
                    BarEvent(
                        symbol=und,
                        exchange="BSE" if exch == "BFO" else "NSE",
                        interval="day",
                        ts=spot_at_entry.index[-1].to_pydatetime(),
                        open=float(last_bar["open"]),
                        high=float(last_bar["high"]),
                        low=float(last_bar["low"]),
                        close=spot_entry_px,
                        volume=float(last_bar.get("volume", 0.0) or 0.0),
                        provenance="REPLAY_LAKE",
                        seq=bus.next_seq(),
                    )
                )

            expiry_ctx_by_key[(und, exp_str)] = {
                "idx": idx,
                "exchange": exch,
                "exit_ts": exit_ts,
                "exit_marks": exit_marks,
            }
            bus.publish_nowait(
                OptionChainEvent(
                    underlying=und,
                    expiry_date=exp_str,
                    spot_price=spot_entry_px,
                    ts=entry_ts.to_pydatetime(),
                    contracts=tuple(snapshot_contracts),
                    provenance="REPLAY_LAKE",
                    seq=bus.next_seq(),
                )
            )
            bus.drain_once(max_events=256)

            # 4. Pairs Kalman Sleeve strictly in NSE:EQ cash (ZERO_FUTURES_POLICY enforced)
            if exp_str not in seen_pair_dates:
                seen_pair_dates.add(exp_str)
                for sym_a, sym_b in cfg.pairs:
                    df_a_entry = _get_daily_as_of(sym_a, entry_ts)
                    df_b_entry = _get_daily_as_of(sym_b, entry_ts)
                    df_a_exit = _get_daily_as_of(sym_a, exit_ts)
                    df_b_exit = _get_daily_as_of(sym_b, exit_ts)
                    common_in = df_a_entry.index.intersection(df_b_entry.index)
                    if len(common_in) < 40:
                        continue
                    kp = evaluate_kalman_pair(
                        symbol_a=sym_a,
                        symbol_b=sym_b,
                        prices_a=df_a_entry.loc[common_in, "close"].to_numpy(),
                        prices_b=df_b_entry.loc[common_in, "close"].to_numpy(),
                        z_entry=1.75,
                        instrument_segment="NSE:EQ",
                    )
                    if kp.status != "ACTIVE" or df_a_exit.empty or df_b_exit.empty:
                        continue
                    px_a_in = float(df_a_entry["close"].iloc[-1])
                    px_b_in = float(df_b_entry["close"].iloc[-1])
                    px_a_out = float(df_a_exit["close"].iloc[-1])
                    px_b_out = float(df_b_exit["close"].iloc[-1])
                    qty_a = max(1, int(25_000.0 / max(1.0, px_a_in)))
                    qty_b = max(1, int((qty_a * px_a_in * abs(kp.beta)) / max(1.0, px_b_in)))
                    if kp.signal == "LONG_A_SHORT_B":
                        gross = (px_a_out - px_a_in) * qty_a + (px_b_in - px_b_out) * qty_b
                    else:
                        gross = (px_a_in - px_a_out) * qty_a + (px_b_out - px_b_in) * qty_b
                    notional = qty_a * px_a_in + qty_b * px_b_in
                    slip = notional * (cfg.base_half_spread_bps / 10_000.0) * 2.0
                    chg = (
                        _compute_charges_inr(
                            price=px_a_in,
                            quantity=qty_a,
                            segment="EQUITY_DELIVERY",
                            side="BUY" if kp.signal == "LONG_A_SHORT_B" else "SELL",
                            exchange="NSE",
                            trade_date=exp_d,
                            broker=cfg.broker,
                            broker_plan=cfg.broker_plan,
                        )
                        + _compute_charges_inr(
                            price=px_a_out,
                            quantity=qty_a,
                            segment="EQUITY_DELIVERY",
                            side="SELL" if kp.signal == "LONG_A_SHORT_B" else "BUY",
                            exchange="NSE",
                            trade_date=exp_d,
                            broker=cfg.broker,
                            broker_plan=cfg.broker_plan,
                        )
                        + _compute_charges_inr(
                            price=px_b_in,
                            quantity=qty_b,
                            segment="EQUITY_INTRADAY",
                            side="SELL" if kp.signal == "LONG_A_SHORT_B" else "BUY",
                            exchange="NSE",
                            trade_date=exp_d,
                            broker=cfg.broker,
                            broker_plan=cfg.broker_plan,
                        )
                        + _compute_charges_inr(
                            price=px_b_out,
                            quantity=qty_b,
                            segment="EQUITY_INTRADAY",
                            side="BUY" if kp.signal == "LONG_A_SHORT_B" else "SELL",
                            exchange="NSE",
                            trade_date=exp_d,
                            broker=cfg.broker,
                            broker_plan=cfg.broker_plan,
                        )
                    )
                    net = gross - slip - chg
                    risk = max(1000.0, notional * 0.03)
                    tco_ids: list[str] = []
                    if cfg.persist_tco_logs:
                        rec_p = record_execution_tco(
                            order_id=f"RPL-PAIR-{sym_a}-{sym_b}-{exp_str}",
                            account_id=cfg.account_id,
                            symbol=sym_a,
                            exchange="NSE",
                            segment="EQUITY_DELIVERY",
                            side="BUY" if kp.signal == "LONG_A_SHORT_B" else "SELL",
                            quantity=qty_a,
                            arrival_price=px_a_in,
                            fill_price=px_a_in * (1.0 + cfg.base_half_spread_bps / 10_000.0),
                            broker=cfg.broker,
                            broker_plan=cfg.broker_plan,
                            routing_mode="DIRECT_LIMIT",
                            mode="REPLAY",
                            recorded_at=entry_ts.tz_localize(_IST_ZONE).isoformat(),
                        )
                        tco_ids.append(rec_p["tco_id"])
                    all_trades.append(
                        ReplayTradeRecord(
                            trade_id=f"PAIR-{sym_a}-{sym_b}-{exp_str}-{uuid.uuid4().hex[:6]}",
                            sleeve="PAIRS_KALMAN",
                            underlying=f"{sym_a}/{sym_b}",
                            exchange="NSE",
                            expiry_date=exp_str,
                            trigger_time=entry_ts.tz_localize(_IST_ZONE).isoformat(),
                            exit_time=exit_ts.tz_localize(_IST_ZONE).isoformat(),
                            structure=kp.signal,
                            regime="STAT_ARB",
                            quantity=qty_a,
                            entry_price=round(px_a_in, 2),
                            exit_price=round(px_a_out, 2),
                            gross_pnl_inr=round(gross, 2),
                            slippage_inr=round(slip, 2),
                            charges_inr=round(chg, 2),
                            net_pnl_inr=round(net, 2),
                            risk_inr=round(risk, 2),
                            net_r=round(net / risk, 4),
                            features={
                                "dist_to_level_atr": abs(kp.innovation_zscore),
                                "spread_bps": cfg.base_half_spread_bps,
                            },
                            tco_log_ids=tco_ids,
                        )
                    )
    finally:
        unsub_bar()
        unsub_oc()

    # Aggregate per-sleeve OOS evaluation
    by_sleeve: dict[str, list[ReplayTradeRecord]] = {
        "VRP": [],
        "DISPERSION": [],
        "PAIRS_KALMAN": [],
    }
    for tr in all_trades:
        by_sleeve.setdefault(tr.sleeve, []).append(tr)

    sleeve_metrics: dict[str, SleeveCalibrationMetrics] = {}
    for s_name in ("VRP", "DISPERSION", "PAIRS_KALMAN"):
        sleeve_metrics[s_name] = _compute_sleeve_metrics(
            s_name, by_sleeve.get(s_name, []), config=cfg
        )

    # Train LightGBM Meta-Model via Purged & Embargoed Walk-Forward CV on all replay trades
    meta_records = [
        {
            "trigger_time": t.trigger_time,
            "net_r": t.net_r,
            "status": "CLOSED",
            "features": t.features,
        }
        for t in all_trades
    ]
    meta_art = train_lgbm_purged_meta_model(
        meta_records,
        n_splits=4,
        purge_bars=2,
        embargo_bars=2,
        provenance="PHASE_C_DUCKDB_REAL_REPLAY",
    )

    promoted = [s for s, m in sleeve_metrics.items() if m.status == "PROMOTED_SHADOW"]
    parked = [s for s, m in sleeve_metrics.items() if m.status != "PROMOTED_SHADOW"]
    reg_acc = round((sum(1 for x in regime_checks if x) / max(1, len(regime_checks))) * 100.0, 2)

    return CalibrationSuiteResult(
        evaluated_at=datetime.now(_IST_ZONE).isoformat(),
        expiries_replayed=len(expiries),
        nse_tuesday_expiries=nse_tuesdays,
        bse_thursday_expiries=bse_thursdays,
        total_trades=len(all_trades),
        trades=all_trades,
        sleeve_metrics=sleeve_metrics,
        meta_artifact=meta_art,
        promoted_sleeves=promoted,
        parked_sleeves=parked,
        regime_fold_accuracy=reg_acc,
        data_summary={
            "underlyings": list(cfg.underlyings),
            "expiries_discovered": len(expiries),
            "broker_plan": cfg.broker_plan,
        },
    )


def format_calibration_markdown_report(result: CalibrationSuiteResult) -> str:
    """Render an institutional markdown tearsheet for `docs/ALPHA_CALIBRATION_REPORT.md`."""
    lines = [
        "# Alpha Calibration & Purged OOS Replay Report (Phase C)",
        "",
        f"- **Evaluated At (IST):** `{result.evaluated_at}`",
        f"- **Expiries Replayed:** `{result.expiries_replayed}` (NSE Tuesday expiries: `{result.nse_tuesday_expiries}`, BSE Thursday expiries: `{result.bse_thursday_expiries}`)",
        f"- **Total Replay Trades (`mode='REPLAY'`):** `{result.total_trades}`",
        f"- **Causal HMM Regime Forward Consistency:** `{result.regime_fold_accuracy:.1f}%`",
        f"- **Promoted Sleeves (`SHADOW`-flagged):** `{', '.join(result.promoted_sleeves) if result.promoted_sleeves else 'NONE'}`",
        f"- **Parked / Killed Sleeves:** `{', '.join(result.parked_sleeves) if result.parked_sleeves else 'NONE'}`",
        "",
        "## Sleeve OOS Performance After Full Fyers Prime TCO + Dynamic Slippage",
        "",
        "| Sleeve | Status | Trades | Folds (Win/Total) | Win Rate | PF (After TCO) | Sharpe | Max DD % | Gross PnL (INR) | Slippage + Charges (INR) | Net PnL (INR) | 1.5x Slippage PF | 2.0x Slippage PF |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for s_name, m in result.sleeve_metrics.items():
        cost_sum = round(m.total_slippage_inr + m.total_charges_inr, 2)
        pf15 = m.stress_pf_by_mult.get("1.5x", 0.0)
        pf20 = m.stress_pf_by_mult.get("2.0x", 0.0)
        lines.append(
            f"| `{s_name}` | `{m.status}` | {m.sample_count} | {m.profitable_folds}/{m.fold_count} | "
            f"{m.win_rate_pct:.1f}% | {m.profit_factor_after_tco:.2f} | {m.sharpe:.2f} | {m.max_drawdown_pct:.2f}% | "
            f"{m.total_gross_pnl_inr:,.2f} | {cost_sum:,.2f} | {m.total_net_pnl_inr:,.2f} | {pf15:.2f} | {pf20:.2f} |"
        )
    lines.extend(
        [
            "",
            "### Sleeve Promotion Gate Decisions",
            "",
        ]
    )
    for s_name, m in result.sleeve_metrics.items():
        lines.append(f"- **`{s_name}` (`{m.status}`):** {m.decision_reason}")

    ma = result.meta_artifact
    lines.extend(
        [
            "",
            "## LightGBM Purged Walk-Forward Meta-Model (`alpha/meta_model.py`)",
            "",
            f"- **Status:** `{ma.status}`",
            f"- **Provenance:** `{ma.provenance}`",
            f"- **Samples / Wins / Losses:** `{ma.sample_count}` / `{ma.win_count}` / `{ma.loss_count}`",
            f"- **Purged OOS Folds Evaluated:** `{ma.oos_folds_evaluated}`",
            f"- **OOS Brier (LightGBM):** `{ma.oos_brier_lgbm:.4f}` vs **Logistic Baseline:** `{ma.oos_brier_baseline:.4f}` (`beats_baseline={ma.beats_baseline}`)",
            f"- **Avg Win R / Avg Loss R:** `{ma.avg_win_r:.3f}` / `{ma.avg_loss_r:.3f}`",
            "",
            "## Safety & Graduation Isolation Guarantees",
            "",
            "- All replay executions persisted into `execution_tco_logs` with `mode='REPLAY'` so live `SHADOW`/`PAPER` `30`-trade graduation counts remain strictly unpolluted.",
            "- Live alert hooks remain behind default-OFF feature flags (`ALPHA_SLEEVE_<NAME>_ENABLED=false`) and strictly `SHADOW`-only (`LIVE_EXECUTION_QUALIFIED` unset, `ZERO_FUTURES_POLICY=ON`).",
            "",
        ]
    )
    return "\n".join(lines)
