"""Read-only, strictly causal DuckDB 2.0 + Polars 2.2 research engine over warehouse/lake/udiff_fo.

CRITICAL UNIT CONTRACT (verified verbatim on live 2026-12-01 / 2026-12-03 Parquet rows):
  In NSE/BSE UDiFF Bhavcopy (`warehouse/lake/udiff_fo`):
    - `volume` (`TtlTradgVol`) is denominated in **CONTRACTS (lots)**, NOT shares.
    - `oi` (`OpnIntrst`) is denominated in **SHARES (units)**, NOT lots.
  Therefore, ALWAYS compute `vol_shares = volume * effective_lot_size(underlying, expiry_date)`
  before calculating option turnover (`vol_shares * close`) or `Vol/OI` (`vol_shares / oi`).
  Never compare raw `volume` directly against `oi`.

Provides:
  1. Partition-pruned lake summaries & option liquidity filters (zero look-ahead).
  2. Honest net-cost evaluation using canonical `engine.charges` (Apr 2026 STT + Prime tariff).
  3. Purged chronological Stage-2 Meta-Labeler scaffold reporting Brier score, ECE, and DSR.
  4. Strict UNAVAILABLE output when sample size is insufficient — never fabricates alpha.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import math
from pathlib import Path
from typing import Any, Optional

from config.paths import app_data_path


@dataclass(frozen=True)
class LakeSummary:
    status: str
    exchange: Optional[str]
    rows: int
    files: int
    min_date: Optional[str]
    max_date: Optional[str]
    symbols: int


@dataclass(frozen=True)
class MetaLabelReport:
    status: str
    n_samples: int
    n_train: int
    n_test: int
    brier_score: Optional[float]
    ece: Optional[float]
    baseline_win_rate: Optional[float]
    meta_filtered_win_rate: Optional[float]
    mean_net_return_after_costs: Optional[float]
    deflated_sharpe_prob: Optional[float]
    notes: str


def summarize_udiff_fo_lake(
    *,
    lake_root: Optional[Path] = None,
    exchange: Optional[str] = None,
    instrument: str = "OPT",
    year: Optional[int] = None,
) -> LakeSummary:
    """Summarize compacted UDiFF F&O Parquet partitions via DuckDB without copying to pandas."""
    import duckdb

    root = (lake_root or app_data_path("warehouse") / "lake") / "udiff_fo"
    exch_part = f"exchange={exchange.upper().strip()}" if exchange else "exchange=*"
    inst_part = f"instrument={instrument.upper().strip()}"
    year_part = f"year={int(year):04d}" if year is not None else "year=*"
    files = sorted(root.glob(f"{exch_part}/{inst_part}/{year_part}/month=*/*.parquet"))
    if not files:
        return LakeSummary("UNAVAILABLE", exchange, 0, 0, None, None, 0)

    file_list_sql = ", ".join("'" + str(f).replace("'", "''") + "'" for f in files)
    con = duckdb.connect(":memory:")
    try:
        cols = {
            r[0].lower()
            for r in con.execute(
                f"DESCRIBE SELECT * FROM read_parquet([{file_list_sql}], union_by_name=true) LIMIT 0"
            ).fetchall()
        }
        dt_col = next((c for c in ("trad_dt", "trade_date", "date", "ts") if c in cols), None)
        sym_col = next((c for c in ("tckr_symb", "underlying", "symbol") if c in cols), None)
        dt_expr = (
            f"CAST(MIN({dt_col}) AS VARCHAR), CAST(MAX({dt_col}) AS VARCHAR)"
            if dt_col
            else "NULL, NULL"
        )
        sym_expr = f"COUNT(DISTINCT {sym_col})" if sym_col else "0"
        row = con.execute(
            f"SELECT COUNT(*), {dt_expr}, {sym_expr} FROM read_parquet([{file_list_sql}], union_by_name=true)"
        ).fetchone()
    finally:
        con.close()
    return LakeSummary(
        status="OK",
        exchange=exchange,
        rows=int(row[0] or 0),
        files=len(files),
        min_date=str(row[1]) if row[1] is not None else None,
        max_date=str(row[2]) if row[2] is not None else None,
        symbols=int(row[3] or 0),
    )


def compute_lot_adjusted_option_liquidity(
    *,
    lake_root: Optional[Path] = None,
    exchange: str = "NFO",
    top_n: int = 10,
) -> dict[str, Any]:
    """Compute true lot-adjusted option turnover & Vol/OI over UDiFF F&O Parquet.

    Multiplies `volume` (contracts/lots) by effective lot size from `market.instruments`
    / `market.rule_schedule` BEFORE comparing against `oi` (shares) or computing rupee turnover.
    """
    import duckdb
    from market.instruments import INDEX_SYMBOLS, STANDARD_LOT_SIZES
    from market.rule_schedule import JAN_2027_LOT_REVISIONS

    exch_u = exchange.upper().strip()
    is_bfo = exch_u == "BFO"
    root = (lake_root or app_data_path("warehouse") / "lake") / "udiff_fo"
    files = sorted(root.glob(f"exchange={exch_u}/instrument=OPT/year=*/month=*/*.parquet"))
    if not files:
        return {
            "status": "UNAVAILABLE",
            "exchange": exchange,
            "segments": [],
            "top_underlyings": [],
        }

    lot_rows = []
    for sym, lot in STANDARD_LOT_SIZES.items():
        rev = JAN_2027_LOT_REVISIONS.get(sym, lot)
        lot_rows.append((sym.upper(), int(lot), int(rev)))
    idx_sql = ", ".join("'" + s + "'" for s in sorted(INDEX_SYMBOLS))
    file_list_sql = ", ".join("'" + str(f).replace("'", "''") + "'" for f in files)
    vol_shares_expr = "vol_raw" if is_bfo else "vol_raw * lot_sz"
    # On historical BFO expiry-day Parquet written before the ingestor fix, `close` held underlying spot.
    cls_eff_expr = (
        """CASE
            WHEN is_exp_day AND high_px > 0 AND raw_cls > high_px * 2.0 AND strike_px > 0
            THEN CASE WHEN opt_tp = 'CE' THEN GREATEST(0.0, raw_cls - strike_px) ELSE GREATEST(0.0, strike_px - raw_cls) END
            ELSE raw_cls
        END"""
        if is_bfo
        else "raw_cls"
    )

    con = duckdb.connect(":memory:")
    try:
        con.execute(
            "CREATE TEMP TABLE lot_map(underlying VARCHAR, lot_pre INTEGER, lot_2027 INTEGER)"
        )
        con.executemany("INSERT INTO lot_map VALUES (?, ?, ?)", lot_rows)

        seg_sql = f"""
            WITH base AS (
                SELECT
                    upper(p.underlying) AS sym,
                    CASE WHEN upper(p.underlying) IN ({idx_sql}) THEN 'INDEX' ELSE 'STOCK' END AS seg,
                    CASE
                        WHEN TRY_CAST(p.expiry_date AS DATE) >= DATE '2027-01-01' THEN COALESCE(l.lot_2027, l.lot_pre)
                        ELSE l.lot_pre
                    END AS lot_sz,
                    CAST(p.volume AS DOUBLE) AS vol_raw,
                    CAST(p.oi AS DOUBLE) AS oi_shares,
                    CAST(p.close AS DOUBLE) AS raw_cls,
                    CAST(COALESCE(p.high, 0.0) AS DOUBLE) AS high_px,
                    CAST(COALESCE(p.strike, 0.0) AS DOUBLE) AS strike_px,
                    upper(COALESCE(p.option_type, '')) AS opt_tp,
                    (CAST(p.ts AS DATE) = TRY_CAST(p.expiry_date AS DATE)) AS is_exp_day
                FROM read_parquet([{file_list_sql}], union_by_name=true) p
                INNER JOIN lot_map l ON upper(p.underlying) = l.underlying
                WHERE CAST(p.volume AS DOUBLE) > 0
                  AND CAST(p.oi AS DOUBLE) > 0
                  AND CAST(p.close AS DOUBLE) > 0
                  AND l.lot_pre > 0
            ),
            adj AS (
                SELECT
                    sym, seg,
                    {cls_eff_expr} AS cls,
                    {vol_shares_expr} AS vol_shares,
                    oi_shares,
                    ({vol_shares_expr}) * ({cls_eff_expr}) AS turn_inr
                FROM base
            )
            SELECT
                seg,
                COUNT(*) AS active_rows,
                ROUND(SUM(CASE WHEN turn_inr >= CASE WHEN seg='INDEX' THEN 1e8 ELSE 2e7 END THEN 1 ELSE 0 END) * 100.0 / COUNT(*), 2) AS pct_pass_turn_gate,
                ROUND(SUM(CASE WHEN vol_shares / GREATEST(oi_shares, 1.0) >= 1.0 THEN 1 ELSE 0 END) * 100.0 / COUNT(*), 2) AS pct_pass_vol_oi_1x,
                ROUND(QUANTILE_CONT(cls, 0.50), 2) AS median_premium,
                ROUND(QUANTILE_CONT(turn_inr / 1e7, 0.50), 3) AS median_turn_cr,
                ROUND(QUANTILE_CONT(turn_inr / 1e7, 0.90), 2) AS p90_turn_cr,
                ROUND(SUM(turn_inr) / 1e12, 2) AS total_lakh_cr
            FROM adj
            GROUP BY seg
            ORDER BY seg
        """
        segs = [
            {
                "segment": r[0],
                "active_rows": int(r[1]),
                "pct_pass_turnover_gate": float(r[2]),
                "pct_pass_vol_oi_1x": float(r[3]),
                "median_premium_inr": float(r[4]),
                "median_turnover_cr": float(r[5]),
                "p90_turnover_cr": float(r[6]),
                "total_lakh_cr_turnover": float(r[7]),
            }
            for r in con.execute(seg_sql).fetchall()
        ]

        top_sql = f"""
            WITH base AS (
                SELECT
                    upper(p.underlying) AS sym,
                    CASE
                        WHEN TRY_CAST(p.expiry_date AS DATE) >= DATE '2027-01-01' THEN COALESCE(l.lot_2027, l.lot_pre)
                        ELSE l.lot_pre
                    END AS lot_sz,
                    CAST(p.volume AS DOUBLE) AS vol_raw,
                    CAST(p.close AS DOUBLE) AS raw_cls,
                    CAST(COALESCE(p.high, 0.0) AS DOUBLE) AS high_px,
                    CAST(COALESCE(p.strike, 0.0) AS DOUBLE) AS strike_px,
                    upper(COALESCE(p.option_type, '')) AS opt_tp,
                    (CAST(p.ts AS DATE) = TRY_CAST(p.expiry_date AS DATE)) AS is_exp_day
                FROM read_parquet([{file_list_sql}], union_by_name=true) p
                INNER JOIN lot_map l ON upper(p.underlying) = l.underlying
                WHERE CAST(p.volume AS DOUBLE) > 0 AND CAST(p.close AS DOUBLE) > 0 AND l.lot_pre > 0
            )
            SELECT
                sym,
                COUNT(*) AS active_rows,
                ROUND(SUM(({vol_shares_expr}) * ({cls_eff_expr})) / 1e12, 2) AS lakh_cr_turnover
            FROM base
            GROUP BY 1
            ORDER BY 3 DESC
            LIMIT {max(1, int(top_n))}
        """
        tops = [
            {"symbol": r[0], "active_rows": int(r[1]), "lakh_cr_turnover": float(r[2])}
            for r in con.execute(top_sql).fetchall()
        ]
    finally:
        con.close()
    return {
        "status": "OK",
        "exchange": exch_u,
        "unit_contract": (
            "bfo_vol_shares_and_expiry_intrinsic"
            if is_bfo
            else "nfo_vol_lots_times_effective_lot_size"
        ),
        "segments": segs,
        "top_underlyings": tops,
    }


def compute_option_roundtrip_cost_pct(
    entry_premium: float,
    exit_premium: float,
    quantity: int,
    *,
    exchange: str = "NSE",
    broker_plan: str = "PRIME",
    trade_date: Optional[date] = None,
) -> float:
    """Compute realistic round-trip statutory cost fraction using canonical engine.charges."""
    from engine.charges import calculate_transaction_charges

    if entry_premium <= 0 or exit_premium <= 0 or quantity <= 0:
        return 0.0
    buy_c = calculate_transaction_charges(
        price=Decimal(str(round(entry_premium, 4))),
        quantity=int(quantity),
        segment="OPTIONS",
        side="BUY",
        exchange=exchange,
        broker="fyers",
        broker_plan=broker_plan,
        trade_date=trade_date,
    ).total_charges
    sell_c = calculate_transaction_charges(
        price=Decimal(str(round(exit_premium, 4))),
        quantity=int(quantity),
        segment="OPTIONS",
        side="SELL",
        exchange=exchange,
        broker="fyers",
        broker_plan=broker_plan,
        trade_date=trade_date,
    ).total_charges
    notional = float(entry_premium) * int(quantity)
    return float(buy_c + sell_c) / max(1e-9, notional)


def compute_ece(probs: list[float], labels: list[int], n_bins: int = 10) -> float:
    """Expected Calibration Error across equal-width probability bins."""
    n = len(probs)
    if n == 0 or len(labels) != n:
        return 0.0
    ece = 0.0
    for b in range(n_bins):
        lo = b / n_bins
        hi = (b + 1) / n_bins
        idx = [i for i, p in enumerate(probs) if (lo <= p < hi) or (b == n_bins - 1 and p == hi)]
        if not idx:
            continue
        avg_p = sum(probs[i] for i in idx) / len(idx)
        avg_y = sum(labels[i] for i in idx) / len(idx)
        ece += (len(idx) / n) * abs(avg_p - avg_y)
    return round(ece, 4)


def evaluate_purged_meta_labeler(
    features: Any,
    net_returns: Any,
    *,
    purge_gap: int = 10,
    min_samples: int = 200,
    prob_threshold: float = 0.55,
    num_trials: int = 1,
) -> MetaLabelReport:
    """Fit a strictly chronological purged logistic meta-labeler (never fabricates edge).

    Args:
        features: 2D array-like (n_samples, n_features) ordered chronologically.
        net_returns: 1D array-like of net option returns AFTER real charges/spread/slippage.
        purge_gap: Embargo observations dropped between train and OOS test split to prevent overlap leakage.
    """
    import numpy as np

    X = np.asarray(features, dtype=np.float64)
    r = np.asarray(net_returns, dtype=np.float64)
    n = int(len(r))
    if X.ndim != 2 or len(X) != n or n < min_samples:
        return MetaLabelReport(
            status="UNAVAILABLE",
            n_samples=n,
            n_train=0,
            n_test=0,
            brier_score=None,
            ece=None,
            baseline_win_rate=None,
            meta_filtered_win_rate=None,
            mean_net_return_after_costs=None,
            deflated_sharpe_prob=None,
            notes=f"Insufficient chronologically ordered samples ({n} < {min_samples}); refusing to fit.",
        )

    valid = np.isfinite(r) & np.all(np.isfinite(X), axis=1)
    X = X[valid]
    r = r[valid]
    n_valid = len(r)
    split = int(n_valid * 0.70)
    test_start = split + max(0, int(purge_gap))
    if split < 50 or (n_valid - test_start) < 30:
        return MetaLabelReport(
            status="UNAVAILABLE",
            n_samples=n_valid,
            n_train=split,
            n_test=max(0, n_valid - test_start),
            brier_score=None,
            ece=None,
            baseline_win_rate=None,
            meta_filtered_win_rate=None,
            mean_net_return_after_costs=None,
            deflated_sharpe_prob=None,
            notes="Purged train/test split too small after removing invalid rows.",
        )

    y = (r > 0.0).astype(np.int64)
    X_tr, y_tr = X[:split], y[:split]
    X_te, y_te, r_te = X[test_start:], y[test_start:], r[test_start:]
    if len(np.unique(y_tr)) < 2:
        return MetaLabelReport(
            status="UNCALIBRATED_ONE_SIDED",
            n_samples=n_valid,
            n_train=len(y_tr),
            n_test=len(y_te),
            brier_score=None,
            ece=None,
            baseline_win_rate=round(float(np.mean(y_te)), 4),
            meta_filtered_win_rate=None,
            mean_net_return_after_costs=round(float(np.mean(r_te)), 6),
            deflated_sharpe_prob=None,
            notes="Training labels are one-sided; cannot estimate downside probability.",
        )

    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    clf = make_pipeline(StandardScaler(), LogisticRegression(C=0.5, max_iter=500))
    clf.fit(X_tr, y_tr)
    probs = clf.predict_proba(X_te)[:, 1]
    brier = float(np.mean((probs - y_te) ** 2))
    ece = compute_ece(probs.tolist(), y_te.tolist())
    sel = probs >= prob_threshold
    sel_r = r_te[sel]
    sr = 0.0
    if len(sel_r) >= 10 and float(np.std(sel_r, ddof=1)) > 1e-12:
        sr = float(np.mean(sel_r) / np.std(sel_r, ddof=1))
    dsr_prob: Optional[float] = None
    if len(sel_r) >= 20:
        sr0 = (
            math.sqrt(2.0 * math.log(max(2, num_trials))) / math.sqrt(len(sel_r))
            if num_trials > 1
            else 0.0
        )
        z = (sr - sr0) * math.sqrt(max(1, len(sel_r) - 1))
        dsr_prob = round(0.5 * (1.0 + math.erf(z / math.sqrt(2.0))), 4)

    return MetaLabelReport(
        status="RESEARCH_EVALUATED",
        n_samples=n_valid,
        n_train=len(y_tr),
        n_test=len(y_te),
        brier_score=round(brier, 4),
        ece=ece,
        baseline_win_rate=round(float(np.mean(y_te)), 4),
        meta_filtered_win_rate=round(float(np.mean(y_te[sel])), 4) if np.any(sel) else None,
        mean_net_return_after_costs=round(float(np.mean(sel_r)), 6) if np.any(sel) else None,
        deflated_sharpe_prob=dsr_prob,
        notes="Strictly chronological purged OOS estimate (research-only, not executable alpha).",
    )
