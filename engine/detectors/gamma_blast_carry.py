"""engine/detectors/gamma_blast_carry.py — Default-OFF SHADOW 30m GAMMA_BLAST DTE>=1 Carry Sleeve.

Empirically validated across 280 real NSE/BSE expiries (`research/portfolio_dsr_sweep.py`):
  - Orthogonal to 0DTE-anchored GG4 (daily return correlation +0.010).
  - Pure defined-risk ITM-to-OTM DEBIT_VERTICAL (`0.60d / 0.25d`), `DTE >= 1` only.
  - Spot EMA20 trailing exit (default 6 bars from `config.quant_policy`).
  - Strictly `SHADOW`-only & default-OFF behind `GAMMA_BLAST_30M_CARRY_ENABLED=1`.
  - Zero extra broker REST calls: consumes caller-provided RAM/cached bars & chain only.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Optional, Sequence

import pandas as pd

from config.constants import BSE_INDEX_OPTION_ROOTS, IST, NSE_INDEX_OPTION_ROOTS
from config.quant_policy import (
    GAMMA_BLAST_30M_LONG_DELTA,
    GAMMA_BLAST_30M_MIN_DTE,
    GAMMA_BLAST_30M_RISK_WEIGHT,
    GAMMA_BLAST_30M_SHORT_DELTA,
    GAMMA_BLAST_30M_SL_FRAC,
    GAMMA_BLAST_30M_TP_MULT,
    GAMMA_BLAST_30M_TRAIL_BARS,
    is_gamma_blast_carry_enabled,
)
from engine.alert_identity import canonical_alert_symbol, generate_alert_id
from engine.alert_model import AutoAlert
from engine.defined_risk_spreads import (
    build_defined_risk_spread,
    verify_spread_l2_quotes,
)
from engine.detector_tournament import _signals_gamma_blast
from engine.position_sizer import get_lot_size
from market.calendar import get_trading_dte
from market.ohlcv_utils import ensure_tz_naive_index

logger = logging.getLogger("engine.detectors.gamma_blast_carry")
_ELIGIBLE_INDICES = frozenset(NSE_INDEX_OPTION_ROOTS) | frozenset(BSE_INDEX_OPTION_ROOTS)


def _resample_30m(df_bars: pd.DataFrame) -> pd.DataFrame:
    if df_bars is None or df_bars.empty:
        return pd.DataFrame()
    clean = ensure_tz_naive_index(df_bars.copy())
    clean.columns = [str(c).lower() for c in clean.columns]
    if not {"open", "high", "low", "close"}.issubset(clean.columns):
        return pd.DataFrame()
    if "volume" not in clean.columns:
        clean["volume"] = 0.0
    if isinstance(clean.index, pd.DatetimeIndex):
        clean = clean.between_time("09:15", "15:25")
        if len(clean) >= 40:
            # Only resample when input cadence is finer than 30m
            diffs = clean.index.to_series().diff().dropna()
            if not diffs.empty and diffs.median() < pd.Timedelta(minutes=25):
                return (
                    clean.resample("30min")
                    .agg(
                        {
                            "open": "first",
                            "high": "max",
                            "low": "min",
                            "close": "last",
                            "volume": "sum",
                        }
                    )
                    .dropna()
                    .between_time("09:15", "15:00")
                )
    return clean


def detect_gamma_blast_30m_carry(
    *,
    symbol: str,
    spot: float,
    bars_5m_or_30m: Optional[pd.DataFrame],
    chain_contracts: Optional[Sequence[Any]],
    expiry_date: str,
    iv_atm: float,
    now_dt: Optional[datetime] = None,
    num_lots: int = 1,
    risk_weight: float = GAMMA_BLAST_30M_RISK_WEIGHT,
    force_enabled: bool = False,
) -> Optional[AutoAlert]:
    """Evaluate SHADOW-only `GAMMA_BLAST_30M_CARRY` defined-risk vertical carry setup.

    Fail-closed invariants:
      - Returns None unless `GAMMA_BLAST_30M_CARRY_ENABLED=1` (or `force_enabled=True` in tests).
      - Strictly `DTE >= 1` (never overlaps 0DTE GG4 sleeves).
      - Strictly live-chain priced (`pricing_provenance == 'LIVE_CHAIN'`, clean L2 quotes).
      - Never triggers live execution (`shadow_only=True`, `LIVE_EXECUTION_QUALIFIED` unaffected).
    """
    if not force_enabled and not is_gamma_blast_carry_enabled():
        return None
    if spot <= 0 or bars_5m_or_30m is None or not chain_contracts or not expiry_date:
        return None
    if iv_atm <= 0:
        return None

    clean_sym = canonical_alert_symbol(symbol)
    if clean_sym not in _ELIGIBLE_INDICES:
        return None

    ref_dt = now_dt or datetime.now(IST)
    cal_exch = "BSE" if clean_sym in BSE_INDEX_OPTION_ROOTS else "NSE"
    try:
        exp_d = date.fromisoformat(str(expiry_date)[:10])
    except ValueError:
        return None

    dte_tr = get_trading_dte(ref_dt.date(), exp_d, exchange=cal_exch)
    if dte_tr < GAMMA_BLAST_30M_MIN_DTE:
        return None

    df30 = _resample_30m(bars_5m_or_30m)
    if len(df30) < 40:
        return None

    last_idx = len(df30) - 1
    bull_sigs = _signals_gamma_blast(df30, direction="BULLISH")
    bear_sigs = _signals_gamma_blast(df30, direction="BEARISH")
    bull_hit = bool(bull_sigs and bull_sigs[-1] == last_idx)
    bear_hit = bool(bear_sigs and bear_sigs[-1] == last_idx)
    if bull_hit == bear_hit:
        return None

    direction = "BULLISH" if bull_hit else "BEARISH"
    strat_name = "BULL_CALL_SPREAD" if bull_hit else "BEAR_PUT_SPREAD"
    lot_sz = max(1, int(get_lot_size(clean_sym, expiry_date=exp_d) or 1))
    eff_lots = max(1, int(num_lots))
    spread = build_defined_risk_spread(
        underlying=clean_sym,
        spot_price=float(spot),
        strategy=strat_name,
        iv=max(0.08, min(0.60, float(iv_atm) / 100.0 if iv_atm > 1.5 else float(iv_atm))),
        dte=int(dte_tr),
        lot_size=lot_sz,
        num_lots=eff_lots,
        expiry_date=str(exp_d),
        long_delta=GAMMA_BLAST_30M_LONG_DELTA,
        short_delta=GAMMA_BLAST_30M_SHORT_DELTA,
        chain_contracts=list(chain_contracts),
    )
    if len(spread.legs) < 2 or spread.net_debit_or_credit <= 0:
        return None
    if spread.pricing_provenance != "LIVE_CHAIN" or spread.quoted_legs_count < 2:
        return None

    quotes_clean, l2_reason = verify_spread_l2_quotes(
        spread, list(chain_contracts), legs_filter="ALL"
    )
    if not quotes_clean:
        logger.debug("[GammaBlast30mCarry] Rejected %s %s: %s", clean_sym, strat_name, l2_reason)
        return None

    eff_qty = lot_sz * eff_lots
    deb_per_unit = float(spread.net_debit_or_credit) / eff_qty
    width = abs(float(spread.legs[0].strike) - float(spread.legs[1].strike))
    if deb_per_unit < 5.0 or (width - deb_per_unit) < deb_per_unit * 0.50:
        return None

    sl_prem = round(deb_per_unit * GAMMA_BLAST_30M_SL_FRAC, 2)
    tp_prem = round(min(width, deb_per_unit * GAMMA_BLAST_30M_TP_MULT), 2)
    spread_dict = spread.to_dict()
    spread_dict.update(
        {
            "golden_goose_sleeve": "GAMMA_BLAST_30M_CARRY",
            "spot_trail_ema20_bars": GAMMA_BLAST_30M_TRAIL_BARS,
            "risk_weight": float(risk_weight),
            "shadow_only": True,
        }
    )

    alert_id = generate_alert_id(
        clean_sym,
        "GAMMA_BLAST_30M_CARRY",
        session_date=ref_dt.date(),
        variant=("CE" if bull_hit else "PE"),
    )
    _carry_exch = "BFO" if clean_sym in ("SENSEX", "BANKEX") else "NFO"
    return AutoAlert(
        alert_id=alert_id,
        symbol=clean_sym,
        exchange=_carry_exch,
        alert_type="GAMMA_BLAST_30M_CARRY",
        stage="SHADOW",
        direction=direction,
        segment="FNO_INDEX",
        headline=(
            f"[SHADOW] [GB 30M CARRY] {clean_sym} {strat_name} (DTE={dte_tr}, "
            f"Debit Rs {deb_per_unit:.1f}/u)"
        ),
        summary=(
            f"SHADOW-only orthogonal DTE>=1 30m Gamma Blast carry ({eff_lots}L, "
            f"weight {risk_weight:.2f}x): SL {GAMMA_BLAST_30M_SL_FRAC:.2f}x debit / "
            f"TP {GAMMA_BLAST_30M_TP_MULT:.2f}x debit / {GAMMA_BLAST_30M_TRAIL_BARS}-bar EMA20 trail."
        ),
        ltp=float(spot),
        trigger_level=float(spot),
        stop_loss=sl_prem,
        target_level=tp_prem,
        confidence=78,
        created_at=ref_dt.strftime("%Y-%m-%d %H:%M:%S IST"),
        actionable_plan={
            "action": f"SHADOW_{strat_name}",
            "preferred_vehicle": "DEFINED_RISK_SPREAD",
            "strategy": strat_name,
            "golden_goose_sleeve": "GAMMA_BLAST_30M_CARRY",
            "shadow_only": True,
            "hedged_spread": spread_dict,
            "entry_price": round(deb_per_unit, 2),
            "stop_loss": sl_prem,
            "target_1": tp_prem,
            "spot_trail_ema20_bars": GAMMA_BLAST_30M_TRAIL_BARS,
            "risk_weight": float(risk_weight),
        },
        metrics={
            "sleeve": "GAMMA_BLAST_30M_CARRY",
            "shadow_only": True,
            "dte": int(dte_tr),
            "iv_atm": round(float(iv_atm), 2),
            "risk_weight": float(risk_weight),
            "spot_trail_ema20_bars": GAMMA_BLAST_30M_TRAIL_BARS,
        },
    )
