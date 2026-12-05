r"""
alpha/pairs_kalman.py
─────────────────────
Phase 3 Causal State-Space Kalman Hedge-Ratio Pairs Sleeve.

Models $y_t = \alpha_t + \beta_t x_t + \epsilon_t$ strictly sequentially (`t = 0 .. N-1`):
  - State predict:  theta_{t|t-1} = theta_{t-1|t-1},  P_{t|t-1} = P_{t-1|t-1} + Q
  - Innovation:     e_t = y_t - H_t @ theta_{t|t-1}
  - Innov variance: S_t = H_t @ P_{t|t-1} @ H_t^T + R
  - Causal Z-score: z_t = e_t / sqrt(S_t)
  - State update:   K_t = P_{t|t-1} @ H_t^T / S_t

Strictly causal (zero future lookahead), validated with Engle-Granger ADF test,
and enforces `ZERO_FUTURES_POLICY` from `market/deployment_qualification.py`.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from engine.pairs import _engle_granger_adf


@dataclass(frozen=True)
class KalmanPairResult:
    symbol_a: str
    symbol_b: str
    status: str  # "ACTIVE" | "NEUTRAL" | "BLOCKED_FUTURES_POLICY" | "UNAVAILABLE"
    signal: str  # "LONG_A_SHORT_B" | "LONG_B_SHORT_A" | "NO_SIGNAL"
    alpha: float
    beta: float
    innovation_zscore: float
    adf_stat: float
    cointegration_pvalue: float
    is_cointegrated: bool
    vehicle_policy_note: str


def run_kalman_hedge_filter(
    prices_a: np.ndarray,
    prices_b: np.ndarray,
    *,
    delta: float = 1e-4,
    obs_var: float = 1e-3,
) -> pd.DataFrame:
    """Run causal scalar Kalman filter tracking time-varying (alpha_t, beta_t)."""
    y_arr = np.asarray(prices_a, dtype=np.float64)
    x_arr = np.asarray(prices_b, dtype=np.float64)
    n = min(len(y_arr), len(x_arr))
    if n < 5:
        raise ValueError("Need at least 5 observations for Kalman filter.")
    y_arr = y_arr[:n]
    x_arr = x_arr[:n]

    # Process covariance Q and state covariance P
    q_mat = (delta / max(1e-6, 1.0 - delta)) * np.eye(2, dtype=np.float64)
    r_var = max(1e-6, float(obs_var))
    theta = np.array([0.0, 1.0], dtype=np.float64)  # [alpha, beta]
    p_cov = np.eye(2, dtype=np.float64) * 1.0

    rows: list[dict[str, float]] = []
    for t in range(n):
        h_vec = np.array([1.0, x_arr[t]], dtype=np.float64)
        p_pred = p_cov + q_mat
        y_hat = float(np.dot(h_vec, theta))
        err = float(y_arr[t] - y_hat)
        s_var = float(np.dot(h_vec, p_pred @ h_vec) + r_var)
        z_t = err / float(np.sqrt(max(s_var, 1e-12)))

        # Kalman update
        k_gain = (p_pred @ h_vec) / max(s_var, 1e-12)
        theta = theta + k_gain * err
        p_cov = p_pred - np.outer(k_gain, h_vec) @ p_pred
        rows.append(
            {
                "alpha": float(theta[0]),
                "beta": float(theta[1]),
                "innovation": err,
                "s_var": s_var,
                "zscore": z_t,
            }
        )
    return pd.DataFrame(rows)


def evaluate_kalman_pair(
    *,
    symbol_a: str,
    symbol_b: str,
    prices_a: np.ndarray | pd.Series,
    prices_b: np.ndarray | pd.Series,
    z_entry: float = 2.0,
    instrument_segment: str = "NSE:EQ",
    delta: float = 1e-4,
    obs_var: float = 1e-3,
) -> KalmanPairResult:
    """Evaluate causal Kalman pairs signal with Engle-Granger cointegration & Futures policy gate."""
    sa = str(symbol_a or "").upper().strip()
    sb = str(symbol_b or "").upper().strip()
    arr_a = np.asarray(prices_a, dtype=np.float64)
    arr_b = np.asarray(prices_b, dtype=np.float64)
    n = min(len(arr_a), len(arr_b))
    if n < 30:
        return KalmanPairResult(
            symbol_a=sa,
            symbol_b=sb,
            status="UNAVAILABLE",
            signal="NO_SIGNAL",
            alpha=0.0,
            beta=1.0,
            innovation_zscore=0.0,
            adf_stat=0.0,
            cointegration_pvalue=1.0,
            is_cointegrated=False,
            vehicle_policy_note="Insufficient overlapping bars (<30).",
        )

    arr_a = arr_a[-n:]
    arr_b = arr_b[-n:]

    # Enforce ZERO_FUTURES_POLICY from market.deployment_qualification when F&O futures requested
    seg_u = str(instrument_segment or "NSE:EQ").upper().strip()
    if seg_u in ("NFO:FUT", "BFO:FUT", "FUT"):
        from market.deployment_qualification import get_broker_venue_qualification_matrix

        mat = get_broker_venue_qualification_matrix()
        zf = (mat.get("global_safety_gates") or {}).get("zero_futures_domestic") or {}
        if not zf.get("qualified", False):
            return KalmanPairResult(
                symbol_a=sa,
                symbol_b=sb,
                status="BLOCKED_FUTURES_POLICY",
                signal="NO_SIGNAL",
                alpha=0.0,
                beta=1.0,
                innovation_zscore=0.0,
                adf_stat=0.0,
                cointegration_pvalue=1.0,
                is_cointegrated=False,
                vehicle_policy_note=str(zf.get("reason") or "BLOCKED_BY_OWNER_ZERO_FUTURES_POLICY"),
            )

    kf_df = run_kalman_hedge_filter(arr_a, arr_b, delta=delta, obs_var=obs_var)
    last = kf_df.iloc[-1]
    beta_last = float(last["beta"])
    alpha_last = float(last["alpha"])
    z_last = float(last["zscore"])

    # Compute causal spread residuals using prior-to-t betas to check stationarity cleanly
    prior_betas = kf_df["beta"].shift(1).fillna(1.0).to_numpy()
    prior_alphas = kf_df["alpha"].shift(1).fillna(0.0).to_numpy()
    causal_resids = arr_a - (prior_alphas + prior_betas * arr_b)
    adf_stat, pval, is_coint = _engle_granger_adf(causal_resids)

    signal = "NO_SIGNAL"
    status = "NEUTRAL"
    if is_coint and abs(z_last) >= z_entry:
        signal = "LONG_A_SHORT_B" if z_last <= -z_entry else "LONG_B_SHORT_A"
        status = "ACTIVE"

    return KalmanPairResult(
        symbol_a=sa,
        symbol_b=sb,
        status=status,
        signal=signal,
        alpha=round(alpha_last, 4),
        beta=round(beta_last, 4),
        innovation_zscore=round(z_last, 3),
        adf_stat=adf_stat,
        cointegration_pvalue=pval,
        is_cointegrated=is_coint,
        vehicle_policy_note="QUALIFIED_OPTIONS_OR_CASH",
    )
