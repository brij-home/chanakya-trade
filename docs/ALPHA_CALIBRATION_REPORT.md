# Alpha Calibration & Purged OOS Replay Report (Phase C)

- **Evaluated At (IST):** `2026-12-05T19:26:53.174746+05:30`
- **Expiries Replayed:** `67` (NSE Tuesday expiries: `34`, BSE Thursday expiries: `28`)
- **Total Replay Trades (`mode='REPLAY'`):** `110`
- **Causal HMM Regime Forward Consistency:** `92.5%`
- **Promoted Sleeves (`SHADOW`-flagged):** `NONE`
- **Parked / Killed Sleeves:** `VRP, DISPERSION, PAIRS_KALMAN`

## Sleeve OOS Performance After Full Fyers Prime TCO + Dynamic Slippage

| Sleeve | Status | Trades | Folds (Win/Total) | Win Rate | PF (After TCO) | Sharpe | Max DD % | Gross PnL (INR) | Slippage + Charges (INR) | Net PnL (INR) | 1.5x Slippage PF | 2.0x Slippage PF |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `VRP` | `PARKED_UNQUALIFIED` | 30 | 0/5 | 36.7% | 0.41 | -2.57 | 4.60% | -11,687.71 | 7,673.66 | -19,361.33 | 0.39 | 0.37 |
| `DISPERSION` | `PARKED_UNQUALIFIED` | 33 | 2/5 | 36.4% | 1.27 | 0.35 | 3.46% | 18,423.74 | 9,972.69 | 8,451.08 | 1.22 | 1.17 |
| `PAIRS_KALMAN` | `PARKED_UNQUALIFIED` | 47 | 4/5 | 57.5% | 1.28 | 0.69 | 1.50% | 14,804.78 | 9,854.97 | 4,949.78 | 1.13 | 0.99 |

### Sleeve Promotion Gate Decisions

- **`VRP` (`PARKED_UNQUALIFIED`):** Parked/killed: PF=0.41 < 1.35; fold stability 0/5 insufficient; 1.5x slippage stress PF=0.39 < 1.15
- **`DISPERSION` (`PARKED_UNQUALIFIED`):** Parked/killed: PF=1.27 < 1.35; fold stability 2/5 insufficient
- **`PAIRS_KALMAN` (`PARKED_UNQUALIFIED`):** Parked/killed: PF=1.28 < 1.35; 1.5x slippage stress PF=1.13 < 1.15

## LightGBM Purged Walk-Forward Meta-Model (`alpha/meta_model.py`)

- **Status:** `CALIBRATED`
- **Provenance:** `PHASE_C_DUCKDB_REAL_REPLAY`
- **Samples / Wins / Losses:** `110` / `50` / `60`
- **Purged OOS Folds Evaluated:** `4`
- **OOS Brier (LightGBM):** `0.2608` vs **Logistic Baseline:** `0.2640` (`beats_baseline=True`)
- **Avg Win R / Avg Loss R:** `0.232` / `-0.170`

## Safety & Graduation Isolation Guarantees

- All replay executions persisted into `execution_tco_logs` with `mode='REPLAY'` so live `SHADOW`/`PAPER` `30`-trade graduation counts remain strictly unpolluted.
- Live alert hooks remain behind default-OFF feature flags (`ALPHA_SLEEVE_<NAME>_ENABLED=false`) and strictly `SHADOW`-only (`LIVE_EXECUTION_QUALIFIED` unset, `ZERO_FUTURES_POLICY=ON`).
