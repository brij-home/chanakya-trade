"""
alpha/dispersion.py
───────────────────
Phase 3 Index vs Constituent Correlation & Post-CAS Dispersion Sleeve.

Strictly enforces SEBI CAS cash-freeze invariant:
- During Closing Auction Session (`market.rule_schedule.is_cas_window`), constituent
  cash lead-lag signals return `status="CAS_FROZEN"` and emit NO cash-driven entries.
- Computes honest implied vs weighted constituent realized correlation dispersion
  using only observed returns (`UNAVAILABLE` when < 2 constituents have valid history).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Optional

import numpy as np
import pandas as pd

from config.constants import IST


@dataclass(frozen=True)
class DispersionSleeveSignal:
    index_symbol: str
    status: str  # "ACTIVE" | "NEUTRAL" | "CAS_FROZEN" | "UNAVAILABLE"
    structure: str  # "SHORT_INDEX_DISPERSION" | "LONG_CORRELATION_SPREAD" | "NO_TRADE"
    vehicle: str
    index_iv: Optional[float]
    avg_constituent_rv: Optional[float]
    avg_pairwise_corr: Optional[float]
    dispersion_spread: Optional[float]
    in_cas_window: bool
    edge_score: float
    rationale: str


def evaluate_dispersion_sleeve(
    *,
    index_symbol: str,
    index_iv: Optional[float],
    constituent_closes: Mapping[str, pd.Series],
    as_of: Optional[datetime] = None,
    lookback_bars: int = 20,
    min_constituents: int = 3,
) -> DispersionSleeveSignal:
    """Evaluate causal constituent-vs-index dispersion while respecting SEBI CAS cash freeze."""
    sym = str(index_symbol or "NIFTY").upper().strip()
    vehicle = "BFO:OPT" if sym in ("SENSEX", "BANKEX") else "NFO:OPT"
    ref_dt = as_of or datetime.now(IST)
    if ref_dt.tzinfo is None:
        ref_dt = ref_dt.replace(tzinfo=IST)

    from market.rule_schedule import is_cas_window

    in_cas = bool(is_cas_window(ref_dt))
    if in_cas:
        return DispersionSleeveSignal(
            index_symbol=sym,
            status="CAS_FROZEN",
            structure="NO_TRADE",
            vehicle=vehicle,
            index_iv=index_iv,
            avg_constituent_rv=None,
            avg_pairwise_corr=None,
            dispersion_spread=None,
            in_cas_window=True,
            edge_score=0.0,
            rationale="Cash constituent inputs frozen during SEBI 15:30-15:40 IST Closing Auction Session (CAS_FROZEN).",
        )

    if index_iv is None or not np.isfinite(index_iv) or float(index_iv) <= 0:
        return DispersionSleeveSignal(
            index_symbol=sym,
            status="UNAVAILABLE",
            structure="NO_TRADE",
            vehicle=vehicle,
            index_iv=None,
            avg_constituent_rv=None,
            avg_pairwise_corr=None,
            dispersion_spread=None,
            in_cas_window=False,
            edge_score=0.0,
            rationale="Missing honest index implied volatility.",
        )

    ret_cols: dict[str, pd.Series] = {}
    for c_sym, series in constituent_closes.items():
        if series is None or len(series) < max(10, lookback_bars):
            continue
        s_clean = pd.to_numeric(series, errors="coerce").dropna().astype(float)
        if len(s_clean) >= max(10, lookback_bars):
            r = np.log(s_clean / s_clean.shift(1)).dropna().tail(lookback_bars)
            if len(r) >= 10:
                ret_cols[str(c_sym)] = r

    if len(ret_cols) < min_constituents:
        return DispersionSleeveSignal(
            index_symbol=sym,
            status="UNAVAILABLE",
            structure="NO_TRADE",
            vehicle=vehicle,
            index_iv=float(index_iv),
            avg_constituent_rv=None,
            avg_pairwise_corr=None,
            dispersion_spread=None,
            in_cas_window=False,
            edge_score=0.0,
            rationale=f"Insufficient constituent series ({len(ret_cols)} < {min_constituents}).",
        )

    mat = pd.DataFrame(ret_cols).dropna()
    if len(mat) < 10:
        return DispersionSleeveSignal(
            index_symbol=sym,
            status="UNAVAILABLE",
            structure="NO_TRADE",
            vehicle=vehicle,
            index_iv=float(index_iv),
            avg_constituent_rv=None,
            avg_pairwise_corr=None,
            dispersion_spread=None,
            in_cas_window=False,
            edge_score=0.0,
            rationale="Insufficient overlapping constituent return bars.",
        )

    from alpha.regime_hmm import infer_annualization_factor

    ann_factor = infer_annualization_factor(mat.index)
    rvs = mat.std(ddof=1) * np.sqrt(ann_factor) * 100.0
    avg_rv = float(rvs.mean())
    corr_m = mat.corr().to_numpy(dtype=np.float64)
    k = corr_m.shape[0]
    triu = np.triu_indices(k, k=1)
    avg_corr = float(np.nanmean(corr_m[triu])) if len(triu[0]) > 0 else 0.0

    # Dispersion spread compares index implied vol vs correlation-adjusted constituent basket vol
    implied_basket_idx_vol = avg_rv * float(np.sqrt(max(0.05, avg_corr)))
    disp_spread = round(float(index_iv) - implied_basket_idx_vol, 3)

    if disp_spread >= 2.5 and avg_corr < 0.45:
        score = float(np.clip(0.55 + (disp_spread - 2.5) * 0.05, 0.55, 0.92))
        return DispersionSleeveSignal(
            index_symbol=sym,
            status="ACTIVE",
            structure="SHORT_INDEX_DISPERSION",
            vehicle=vehicle,
            index_iv=round(float(index_iv), 3),
            avg_constituent_rv=round(avg_rv, 3),
            avg_pairwise_corr=round(avg_corr, 3),
            dispersion_spread=disp_spread,
            in_cas_window=False,
            edge_score=round(score, 4),
            rationale=f"Low constituent correlation ({avg_corr:.2f}) leaves index IV overpriced vs basket ({disp_spread:+.2f} pts).",
        )

    if disp_spread <= -2.5 and avg_corr >= 0.65:
        score = float(np.clip(0.55 + abs(disp_spread + 2.5) * 0.05, 0.55, 0.90))
        return DispersionSleeveSignal(
            index_symbol=sym,
            status="ACTIVE",
            structure="LONG_CORRELATION_SPREAD",
            vehicle=vehicle,
            index_iv=round(float(index_iv), 3),
            avg_constituent_rv=round(avg_rv, 3),
            avg_pairwise_corr=round(avg_corr, 3),
            dispersion_spread=disp_spread,
            in_cas_window=False,
            edge_score=round(score, 4),
            rationale=f"High correlation contagion ({avg_corr:.2f}) underprices index vol ({disp_spread:+.2f} pts) -> Debit Spread.",
        )

    return DispersionSleeveSignal(
        index_symbol=sym,
        status="NEUTRAL",
        structure="NO_TRADE",
        vehicle=vehicle,
        index_iv=round(float(index_iv), 3),
        avg_constituent_rv=round(avg_rv, 3),
        avg_pairwise_corr=round(avg_corr, 3),
        dispersion_spread=disp_spread,
        in_cas_window=False,
        edge_score=0.0,
        rationale=f"Dispersion spread neutral ({disp_spread:+.2f} pts, corr={avg_corr:.2f}).",
    )
