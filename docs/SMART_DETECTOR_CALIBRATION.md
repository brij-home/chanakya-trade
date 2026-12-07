# Smart Detector & Purged OOS Calibration Tearsheet (Phase F)

- **Evaluated At (IST):** `2026-12-07T21:19:12+05:30`
- **Git Checkpoint:** `v2026.12.07-phase-f-rc1` (`df71dd2`, `6,591 passed / 0 failed`)
- **Runtime Profile:** `RESEARCH` (`disk_free_gb = 154.73 GB` >= `min_free_disk_gb = 47.60 GB`)
- **Execution Qualification Posture:** `LIVE_EXECUTION_QUALIFIED=OFF` (`owner_live_flag_set=false`), `ALLOW_LIVE_TRADING=OFF`, `ZERO_FUTURES_POLICY=ON` (`can_unlock_futures=false`, `can_unlock_live_options=false`)

---

## 1. Backfilled Real-Data Lake Scope (12 Months: `2025-12-08` to `2026-12-06`)

All evaluations below use strictly real historical Fyers Prime expired F&O 5-minute data (`include_oi=1`, `include_greeks=1` strictly on `CE`/`PE` contracts — zero synthetic ticks, zero forward fill), official NSE/BSE UDiFF Cash & F&O Bhavcopies (`DATE1`/`TradDt` archive guard active), and `ZSTD`-compressed DuckDB Parquet partitions under `storage/market_lake.py`.

| Underlying / Dataset | Span | Expiries / Sessions | Total Rows | Notes |
| :--- | :--- | ---: | ---: | :--- |
| **`NIFTY` (`fno_history`, 5m)** | `2025-12-09` .. `2026-12-01` | `52` expiries | `1,523,258` | `CE` + `PE` + available `FUT` |
| **`BANKNIFTY` (`fno_history`, 5m)** | `2025-12-30` .. `2026-11-23` | `12` expiries | `354,706` | Monthly contracts + Greeks/OI |
| **`SENSEX` (`fno_history`, 5m)** | `2025-12-11` .. `2026-11-26` | `50` expiries | `1,247,226` | BSE Thursday derivatives + Greeks/OI |
| **`NSE` / `BSE` UDiFF (`udiff_cm`/`udiff_fo`)** | `2025-12-08` .. `2026-12-04` | `244` active trading days (`976` OK legs) | Daily batch | `32` holiday legs cleanly skipped (`404`/empty) |
| **Daily Underlying & Constituents (`ohlcv`)** | `2016-10-10` .. `2026-12-04` | `2,513–2,590` bars/symbol | `13` symbols | `NIFTY`, `BANKNIFTY`, `SENSEX`, 10 index heavyweights |

> **Fyers Prime Cost & Slippage Assumptions Applied to Every Trade:**  
> `₹15/order` statutory brokerage (`broker="FYERS"`, `broker_plan="PRIME"`), effective-dated NSE/BSE STT (`engine/charges.py`, Apr-2026 rates), exchange transaction fees, SEBI turnover fee, stamp duty, `18%` GST, plus volatility-scaled dynamic bid-ask + SEBI MPP slippage (`6–22 bps` per leg).

---

## 2. Smart Detector 5-Minute Intraday Before-vs-After Ablation

Across all **`114` expiries** (`623` unique `(underlying, session_date)` pairs, assigned cleanly to the nearest active front expiry with zero overlapping session double-counting), defined-risk ATM `CE`/`PE` option executions (`ZERO_FUTURES_POLICY=ON`, `SL = -22%`, delayed breakeven `+1.40R`, target `+2.25R`, EOD squareoff ahead of effective-dated `intraday_squareoff_cutoff`) were replayed causally bar-by-bar (`09:30`–`14:45 IST`):

- **Pre-Phase-F Baseline:** Stateless `PDH`/`PDL`/`IBH`/`IBL` breakout on `RVOL >= 1.1` with `(H+L+C)/3` daily proxy POC (`intraday_df=None`), no GEX obstruction check, no `O(1)` Hawkes filter, no 4-stage Anti-FOMO pullback wait, and no LightGBM conformal abstention.
- **Upgraded Phase F Stack (`LSM + GEX + AMT Modal POC + O(1) Hawkes + Anti-FOMO + Net-R:R >= 1.8:1`):** `engine/level_state_machine.evaluate_symbol_stage(..., min_net_rr_after_tco=1.8)` wired with real 5-minute chain GEX (`call_wall`, `put_wall`, `gamma_flip`), `analysis.vpoc_speedway.find_virgin_pocs(..., intraday_df=prior_5m)` (`INTRADAY_MODAL_POC`), `analysis.volume_profile.compute_developing_poc_migration`, recursive `O(1)` `market.order_book.BisectDepthBook` Hawkes intensity + exhaustion rejection, and 4-stage Anti-FOMO pullback retest stalking.
- **Purged 4-Fold Walk-Forward LightGBM + Conformal Gate (`alpha/meta_model.py`):** Chronological 4-fold `purged_walk_forward_splits(..., n_splits=4, purge_gap=5, embargo=5)` evaluating `LGBMClassifier` + `IsotonicRegression` + conformal uncertainty intervals `[p_lo, p_hi]` with fail-closed `CONFORMAL_ABSTAIN` whenever `p_lo` drops below Fyers Prime TCO breakeven (`~36.3%`).

| Pipeline Variant | OOS / Eval Samples | Brier Score (vs Baseline) | Win Rate | Avg Net R:R | Profit Factor (After TCO) | Max Drawdown | Net PnL (INR) |
| :--- | ---: | :--- | ---: | ---: | ---: | ---: | ---: |
| **Pre-Phase-F Baseline (`PRE_PHASE_F`)** | `659` (`232W / 427L`) | — *(unfiltered)* | `35.20%` | `-0.0236R` | `0.856` | `29.08%` | `-₹115,448.77` |
| **Phase F Stack (`GEX + Modal POC + Hawkes + Anti-FOMO + Net-RR >= 1.8`)** | `107` (`43W / 64L`) | `0.3009` vs `0.3408` *(beats)* | `40.19%` (`+4.99 pp`) | `-0.0700R` | `0.708` | `12.52%` (`-16.56 pp`) | `-₹41,024.29` |
| **Candidate Stream + 4-Fold Purged LightGBM (Raw Test Folds)** | `513` (`189W / 324L`) | `0.2479` vs `0.2595` (`n=659`, `-0.0116`) | `36.84%` | `+0.0286R` | `0.924` | `24.97%` | `-₹48,098.75` |
| **Candidate Stream + LightGBM Conformal + Cost Gate (`ABSTAIN`)** | `0` (`513/513 abstained`) | `0.2479` vs `0.2595` (`conformal_q=0.2627`) | `0.00%` | `0.0000R` | `0.000` *(abstained)* | `0.00%` | `₹0.00` |

### Key Quantitative & Structural Findings

1. **Overtrading & Tail-Drawdown Compression (`-83.8%` churn, `-16.56 pp` DD):**  
   The Phase F stack filtered `2,046` barrier-obstructed breakout bars (`OBSTRUCTION_NET_RR_VETO`) and tracked `1,877` Anti-FOMO retest cycles alongside `31,202` `O(1)` Hawkes ignition readings, cutting trade count from `659 -> 107`, lifting raw win rate from **`35.20% -> 40.19%`**, and cutting max drawdown by more than half (**`29.08% -> 12.52%`**).
2. **Per-Underlying Attribution (Real Option Tape After Statutory Charges):**
   - **`BANKNIFTY` (Pre-Phase-F):** `n=89`, `Win=40.4%`, `Gross +₹16,374.00`, `Charges ₹6,393.61`, `Slippage ₹4,295.22`, **`Net +₹5,685.17`**. Under strict Phase F (`n=24`), `Win=45.8%`, `Gross -₹282.00`, `Net -₹4,243.06` (`14/24` clipped by EOD squareoff before reaching `+2.25R`).
   - **`SENSEX` (Pre-Phase-F):** `n=266`, `Win=39.1%`, `Gross -₹2,129.00`, **`Net -₹21,591.97`** (`Phase F`: `n=39`, `Win=41.0%`, `Net -₹8,259.92`).
   - **`NIFTY` (Pre-Phase-F):** `n=304`, `Win=30.3%`, `Gross -₹75,558.75`, **`Net -₹99,541.97`** (`Phase F`: `n=44`, `Win=36.4%`, `Net -₹28,521.31`). `NIFTY` long-only ATM option breakouts suffered worst theta + STT drag (`195/659` Pre-Phase-F and `46/107` Phase F exits hit `EOD_SQUAREOFF`).
3. **Conformal Uncertainty Abstention Worked Fail-Closed (`CONFORMAL_ABSTAIN`):**  
   Purged 4-fold walk-forward LightGBM reduced OOS Brier on the `659`-sample candidate stream (`0.2479` vs `0.2595` logistic baseline, `avg_win_r = +1.8395R`, `avg_loss_r = -1.0359R`), while isotonic + conformal calibration measured empirical half-width `conformal_q = 0.2627`. Because the lower confidence bound `p_lo` (`15.7%`–`19.4%`) fell below the `36.3%` Fyers Prime statutory breakeven win rate, **`score_sleeve_with_lgbm()` automatically abstained on `513/513` OOS setups**, locking OOS capital loss to **`₹0.00`**.
4. **Honest Graduation Status (`alpha_purged_oos_validation = FAIL`):**  
   Neither directional long-only ATM option breakouts (`PF = 0.708–0.856`, `Brier = 0.2479–0.3009`) nor overnight Phase C sleeves (`§3`) pass the tightened Day-1 institutional bar (`sample_count >= 250`, `oos_folds_evaluated >= 4`, `brier_score < 0.24`, `profit_factor_after_tco >= 1.35`). **No alpha claim or live unlock is made.**

---

## 3. Canonical `research/accelerated_replay.py` Comparison (67 Expiries Pre-Backfill vs. 114 Expiries Post-Backfill)

| Benchmark Run | Expiries | Trades (`mode='REPLAY'`) | `VRP` PF | `DISPERSION` PF | `PAIRS_KALMAN` PF | OOS Brier (LGBM vs Baseline) | Promotion Verdict |
| :--- | ---: | ---: | ---: | ---: | ---: | :--- | :--- |
| **Pre-Backfill (`docs/ALPHA_CALIBRATION_REPORT.md`, 5 Dec 2026)** | `67` (`34 Tue / 28 Thu`) | `110` (`50W / 60L`) | `0.41` | `1.27` | `1.28` | `0.2608` vs `0.2640` (`beats=True`) | `ALL PARKED_UNQUALIFIED` |
| **Post-Backfill (7 Dec 2026, Full 12m DuckDB Lake)** | `114` (`56 Tue / 47 Thu`) | `133` (`46W / 87L`) | `0.371` (`-₹56,079`) | `0.276` (`-₹73,738`) | `0.783` (`-₹9,932`) | `0.2456` vs `0.2714` (`beats=True`) | `ALL PARKED_UNQUALIFIED` |

> Causal HMM 4-state regime forward accuracy remained strong at **`93.86%`** across the 12-month dataset (`92.5%` on 67 expiries), confirming regime detection works while naive end-of-week multi-leg option structures require stronger intraday directional/volatility conditioning before live shadow promotion.

---

## 4. Safety, Graduation Gate & Resource Verification Snapshot

Evaluated via `engine.graduation_gate.evaluate_live_graduation_scorecard(account_id="FAK96230")` after calibration persistence (`C:\Users\brije\.trading_platform\calibration\alpha_oos_calibration.json`):

- **`oms_schema_and_clean_inflight`:** `PASS` (`db_schema_version = 3`, `hanging_inflight_orders = 0`)
- **`independent_reconciliation_history`:** `PASS` (`clean_reconciliations = 3 >= 1` for `FAK96230`)
- **`execution_tco_slippage_parity`:** `FAIL` (`trade_count = 0 / 30` — requires `AUTO_PAPER_SHADOW_EXECUTE=1` in live `PAPER` market hours)
- **`alpha_purged_oos_validation`:** `FAIL` (`sample_count = 659 >= 250`, `oos_folds_evaluated = 4 >= 4`, `beats_baseline = True`, `brier_score = 0.2479` >= `0.24`, `profit_factor_after_tco = 0.856` < `1.35`)
- **`sebi_algo_static_ip_2fa_preflight`:** `FAIL` (workstation dev posture)
- **`observability_queue_age_clean`:** `FAIL` (`NO_SAMPLES` offline)
- **`disk_free_gb` Remaining:** **`154.54 GB`** (minimum required `RESEARCH` headroom: `47.60 GB`)
- **`LIVE_EXECUTION_QUALIFIED`:** `OFF` (`false`) | **`ZERO_FUTURES_POLICY`:** `ON` (`true`)

---

## 5. Follow-Up OOS Ablation: Debit Vertical Spreads & Hard-Barrier-Only Net-R:R (`1.8` / `1.5`)

To test whether replacing naked ATM buys with 2-leg **Defined-Risk `DEBIT_VERTICAL` spreads** (2 strikes OTM short wing) and restricting `evaluate_unified_obstruction_gate()` from **All Barriers** (`cpr` + `camarilla` + `dpoc` + `gex` + `pdh/pdl` + `vpoc`) to **Hard Barriers Only (`GEX Call/Put Wall + PDH/PDL + Virgin Modal POC`)** eliminates theta/STT drag and over-vetoing, we ran a controlled 8-variant ablation across all **`114` expiries** (`623` unique sessions, `disk_free_gb = 154.54 GB` remaining):

| Variant (`mode='REPLAY'`, Full Fyers Prime Costs) | Raw Trades | Win Rate | Gross PnL (INR) | Charges + Slippage (INR) | Net PnL (INR) | PF (After TCO) | Max DD | 4-Fold Purged Brier (vs Baseline) | Post-Conformal OOS (`abstain=False`) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- | :--- |
| `PRE_PHASE_F` (`ATM_LONG`) | `659` | `35.20%` | `-₹61,480` | `₹54,145` | `-₹115,626` | `0.856` | `29.12%` | — | — |
| `PRE_PHASE_F` (`DEBIT_VERTICAL`) | `592` | `36.15%` | `-₹9,147` | `₹79,024` | `-₹88,171` | `0.674` | `20.00%` | `0.2341` vs `0.2335` (`beats=False`) | `n=1` (`591/592` / `458/459` OOS abstained) |
| `Phase F All-Barriers 1.8` (`ATM_LONG`) | `107` | `40.19%` | `-₹30,116` | `₹10,908` | `-₹41,024` | `0.708` | `12.52%` | `0.3009` vs `0.3408` | `0` (`50/50` OOS abstained) |
| `Phase F All-Barriers 1.8` (`DEBIT_VERTICAL`) | `79` | `43.04%` | **`+₹2,258`** | `₹11,336` | `-₹9,078` | `0.654` | `2.08%` | — | — |
| **`Phase F Hard-Barriers 1.8` (`ATM_LONG`)** | `158` | `34.18%` | `-₹46,411` | `₹14,764` | `-₹61,175` | `0.721` | `16.12%` | **`0.2302` vs `0.2630`** (`<0.24`, `q=0.2622`) | **`n=28` (53 abst.): WR `46.43%`, AvgNet `+0.378R`, PF `1.432`, DD `1.85%`, Net `+₹14,588`** |
| `Phase F Hard-Barriers 1.8` (`DEBIT_VERTICAL`) | `128` | `35.16%` | **`+₹5,967`** | `₹19,017` | `-₹13,050` | `0.697` | `4.02%` | `0.2739` vs `0.2964` | `n=2` (`61` abst.): PF `3.346`, Net `+₹1,030` |
| **`Phase F Hard-Barriers 1.5` (`ATM_LONG`)** | `192` | `37.50%` | `-₹2,004` | `₹19,564` | `-₹21,568` | `0.916` | `9.94%` | `0.2465` vs `0.2813` (`q=0.2787`) | **`n=27` (112 abst.): WR `51.85%`, AvgNet `+0.444R`, PF `1.582`, DD `1.97%`, Net `+₹20,098`** |
| `Phase F Hard-Barriers 1.5` (`DEBIT_VERTICAL`) | `155` | `36.13%` | **`+₹7,301`** | `₹23,488` | `-₹16,187` | `0.687` | `4.63%` | `0.2709` vs `0.3212` | `n=4` (`74` abst.): PF `2.939`, Net `+₹523` |

### Ablation Takeaways
1. **Why `DEBIT_VERTICAL` flipped Gross positive yet Net negative on 1-lot orders:** Defining a short wing flipped gross option PnL positive across **all three** Phase F configs (`+₹2,258`, `+₹5,967`, `+₹7,301`) and cut drawdown to `2.08%–4.63%`, **but** 4-leg roundtrip execution fees (`4 × ₹15 = ₹60` brokerage + Apr-2026 STT + slippage) averaged `₹144–₹152` per single-lot spread, consuming the spread profit.
2. **Hard Barriers (`GEX Walls + PDH/PDL + Virgin Modal POC`) + LightGBM Conformal Gate unlocks positive OOS edge on `ATM_LONG`:** Removing transient CPR/Camarilla veto clutter raised raw `hard_18_atm` candidates (`107 -> 158`, `vetoes: 2,046 -> 1,808`), improved 4-fold purged Brier to **`0.2302` (`< 0.24` bar vs `0.2630` baseline)**, and on non-abstained OOS trades (`n=28` on `hard_18_atm`, `n=27` on `hard_15_atm`) delivered **`PF = 1.432`–`1.582`**, **`Win Rate = 46.4%`–`51.9%`**, and **`Max DD <= 1.97%`** (`+₹14,588` to `+₹20,098` net after all costs).
3. **Why `alpha_purged_oos_validation` still holds `FAIL`:** Candidate pools remain `< 250` (`158` / `192` total candidates; `27–28` post-conformal OOS trades), so expanding expired-tape sample depth (e.g. `MIDCPNIFTY`, `FINNIFTY`, and top liquid Stock F&O) plus accumulating `>= 30` live `PAPER` shadow `execution_tco_logs` via `AUTO_PAPER_SHADOW_EXECUTE=1` remains mandatory before unlocking any live capital.

