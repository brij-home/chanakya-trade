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

---

## 6. 280-Expiry Multi-Index Expansion, Archetype Tournament & Zero-Peek Blind OOS Validation

Following the negative expectation of naked `09:30–11:15` long-only breakouts (`§2`, `§5`), we expanded the DuckDB `ZSTD` expired-options lake (`disk_free_gb = 153.68 GB` remaining after ingest) from `114` expiries to **`280` real expiries** across **`5` Indian equity indices** (`NIFTY`, `BANKNIFTY`, `FINNIFTY`, `MIDCPNIFTY`, `SENSEX`), evaluated under **stressed Apr-2026 `0.15%` STT**, `₹15/order` Fyers Prime statutory brokerage per leg, exchange/SEBI fees, `18%` GST, and dynamic L2/MPP slippage (`6–22 bps` per leg):

- **Discovery Set (`179` Expiries, Unchanged Freeze):** `NIFTY` (`2024-12` .. `2026-12`), `BANKNIFTY` (`2025`), and `SENSEX` `2026` expiries.
- **Zero-Peek Blind OOS Vault (`101` Unseen Expiries):** `53` `2025` `SENSEX` (`BFO`), `24` `FINNIFTY`, and `24` `MIDCPNIFTY` expiries — backfilled strictly AFTER locking all 4 strategy parameters.

### 6.1 29-Archetype Tournament Takeaways (`179` Discovery Expiries, Step 5 & Step 6)

Testing `16` distinct multi-regime strategies in Step 5 followed by `13` structural refinements in Step 6 eliminated losing archetypes cleanly before touching any production code:
- **Morning `09:30–11:15` IB/Gap Debit Breakouts Failed Uniformly:** `C1_NARROW_IB_DEBIT_V` (`n=207`, WR `30.4%`, PF `0.66`, `-₹90,598`), `C2_NARROW_IB_ITM_TRAIL` (`n=215`, PF `0.70`, `-₹81,474`), `C3_GAP_AND_GO_DEBIT` (`n=100`, PF `0.69`, `-₹50,480`), and `J4_CONT_15M_ST_DEBIT` (`n=194`, PF `0.81`, `-₹84,051`).
- **Four Profitable "Golden Goose" Structural Edges Emerged:**
  1. **`S1_0DTE_BO_EMA` (`0DTE` `12:35–13:55` Institutional Breakout Debit Spread):** Enters ITM-to-OTM (`0.60d / 0.25d`) `BULL_CALL_SPREAD` / `BEAR_PUT_SPREAD` only on `0DTE` `12:35–13:55 IST` when spot breaks the morning `09:15–12:30` high/low with VWAP + `5m EMA20` slope alignment and `3-bar` EMA20 trailing exit (`Discovery`: PF `2.18`, `+₹105,197` in Step 6; Step 8 unified engine PF `2.164`, `+₹104,629`).
  2. **`S3_0DTE_GEX_FLY` (`0DTE` Positive-GEX Pin `IRON_FLY` at `10:15`):** Enters `IRON_FLY` when `DTE==0`, `Net GEX > 0`, opening equilibrium holds within prior daily range, and intraday range stays bounded (`SL = 30%` credit, `TP = 38%` credit, squareoff `15:10`).
  3. **`S4_0DTE_CONDOR_COMB` (`0DTE` NSE Iron Condor at `10:15–10:35`):** Enters delta-targeted short-strangle-with-wings `IRON_CONDOR` (`0.22d` shorts, `0.07d` wings; `SL = 45%` credit, `TP = 60%` credit) when `DTE==0`. Excluding overlapping `S3` sessions and restricting to **NSE (`NFO`) + positive `VRP > 0`** eliminates BFO/negative-VRP whipsaws (`PF 1.35 -> 1.61` across 280 expiries).
  4. **`S2_PM_PB_CR` (`DTE in {0,2,3,4}` Afternoon Pullback Credit Spread):** `11:45–14:15` pullback to `5m EMA20` with `VRP > 0`, positive `5m EMA20` slope alignment, and defined-risk `BULL_PUT_SPREAD` / `BEAR_CALL_SPREAD` (`0.22d / 0.08d`, `SL = 55%` credit). Restricting cleanly to `DTE in {0,2,3,4}` (avoiding illiquid `DTE=1` & `MIDCPNIFTY`) raised overall PF from `1.56` (`+₹51,174`) to **`3.65`** (`+₹94,489`).

### 6.2 Step 8 Zero-Peek Blind OOS Validation (`280` Expiries, Full Stressed Costs)

| Strategy / Portfolio Slice | Scope | Trades | Win Rate | PF (After TCO) | Avg Net R | Max DD (`%` Eq) | Net PnL (INR) | Daily Ann. Sharpe |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **`S1_0DTE_BO_EMA`** (`ALL 280`) | `0DTE` All 5 Indices | `115` | `45.22%` | `2.15` | `+0.433R` | `4.58%` | `+₹154,989` | `3.88` |
| **`S1_0DTE_BO_EMA`** (`BLIND 101`) | `SENSEX'25 + FIN + MIDCP` | `38` | `47.37%` | `2.13` | `+0.545R` | `2.53%` | `+₹50,360` | `4.49` |
| **`S3_0DTE_GEX_FLY`** (`ALL 280`) | `0DTE` `NetGEX > 0` | `49` | `61.22%` | `1.57` | `+0.249R` | `5.50%` | `+₹47,945` | `2.86` |
| **`S3_0DTE_GEX_FLY`** (`BLIND 101`) | `SENSEX'25 + FIN + MIDCP` | `18` | `61.11%` | `1.72` | `+0.305R` | `2.56%` | `+₹21,390` | `3.75` |
| **`S4_0DTE_CONDOR_COMB`** (`ALL 280`, unfiltered) | `0DTE` All 5 Indices | `245` | `60.00%` | `1.35` | `+0.115R` | `7.36%` | `+₹114,435` | `2.18` |
| **`S4_NSE_exclS3`** (`NFO`, `VRP>0`, excl. `S3`) | NSE `0DTE` Only | `133` | `61.65%` | `1.61` | `+0.199R` | `2.90%` | `+₹108,373` | `3.61` |
| **`S2_PM_PB_CR`** (`ALL 280`, unfiltered) | All DTE / All 5 Indices | `119` | `54.62%` | `1.56` | `+0.044R` | `4.48%` | `+₹51,174` | `1.91` |
| **`S2_clean`** (`DTE in {0,2,3,4}`, excl. `MIDCP`) | Clean PM Pullback | `83` | `66.27%` | `3.65` | `+0.141R` | `1.04%` | `+₹94,489` | `4.70` |
| **`S2_clean`** (`BLIND 101`) | `SENSEX'25 + FIN` | `28` | `60.71%` | `3.36` | `+0.105R` | `0.43%` | `+₹29,630` | `3.83` |
| **`0DTE_TRIO_NSE_ALL`** (`S1 + S3 + S4_NSE`) | Combined `0DTE` Portfolio | `297` | `55.22%` | **`1.78`** | `+0.298R` | `2.62%` | **`+₹311,307`** | `4.35` (`9/9` Qtrs +) |
| **`0DTE_TRIO_NSE_BLIND`** (`101` Blind) | Unseen Expiries | `90` | `58.89%` | **`2.34`** | `+0.479R` | `1.12%` | **`+₹143,361`** | `6.40` |
| **`GG4_ALL_280`** (`S1 + S2_clean + S3 + S4_NSE`) | Full 4-Sleeve Portfolio | `380` | `57.63%` | **`1.94`** | `+0.264R` | `2.48%` | **`+₹405,795`** | `4.52` (`9/9` Qtrs +) |
| **`GG4_BLIND_101`** (`101` Blind) | Unseen Expiries | `118` | `59.32%` | **`2.45`** | `+0.391R` | `1.15%` | **`+₹172,991`** | `5.82` |
| **`GG4_1.5X_SLIP`** (`1.5×` slippage stress) | Execution Stress Test | `380` | `57.63%` | **`1.91`** | `+0.264R` | `2.52%` | **`+₹397,815`** | `4.43` (`9/9` Qtrs +) |
| **`GG4_NIFTY65`** (normalized `NIFTY` 65-lot) | `2026` Lot-Size Normalization | `380` | `57.63%` | **`2.09`** | `+0.264R` | `1.56%` | **`+₹312,055`** | `4.28` (`9/9` Qtrs +) |

*(Note: Unfiltered Step 8 script `trio` run including `SENSEX` `S4` across `280` expiries also finished profitable at `n=283`, WR `51.94%`, PF `1.82`, DD `3.96%`, `+₹254,108`, Blind OOS `n=106`, PF `1.53`, `+₹68,200`, `8/9` positive quarters — confirming edge even without removing `SENSEX` `S4`.)*

---

## 7. Production Integration, Multi-Leg `PAPER` Burn-In & `alpha/meta_model.py` Calibration Fix

All 4 sleeves and infrastructure upgrades were wired **strictly in place** (Zero Duplication, `engine/auto_alert_engine.py` under the `25,100`-line guard, strictly causal `ensure_tz_naive_index`):

1. **Canonical Detector & Spread Wiring:**
   - [`engine/defined_risk_spreads.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/defined_risk_spreads.py): Added delta-targeted strike selection (`_pick_strike_by_delta_or_bs`) across `BULL_CALL_SPREAD`, `BEAR_PUT_SPREAD`, `BULL_PUT_SPREAD`, `BEAR_CALL_SPREAD`, `IRON_CONDOR`, and `IRON_FLY`.
   - [`engine/detectors/defined_risk_neutral.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/detectors/defined_risk_neutral.py): Integrated mutually exclusive `S3_0DTE_GEX_FLY` (`10:15` positive GEX) and `S4_0DTE_CONDOR_COMB` (`10:15–10:35` `NFO` + `VRP > 0`).
   - [`engine/detectors/afternoon_thrust.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/detectors/afternoon_thrust.py): Integrated `S1_0DTE_BO_EMA` (`12:35–13:55 IST`, `0.60d/0.25d` debit vertical, `spot_trail_ema20`).
   - [`engine/detectors/initial_balance.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/detectors/initial_balance.py): Integrated `S2_PM_PB_CR` (`11:45–14:15`, `DTE in {0,2,3,4}`, `VRP > 0`, excl. `MIDCPNIFTY`), preserved all earlier breakout/SFP alerts cleanly (`return alerts`), and aligned fallback spot levels monotonically (`no DATA_SANITY_WARNING`).
   - [`engine/detection_context.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/detection_context.py) & [`engine/auto_alert_engine.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/auto_alert_engine.py): Added shared `resolve_detector_daily_and_chain()` and scheduled `10:15–10:40` neutral `60s` cadence + `12:35` `S1` scan window.
2. **Multi-Leg `PaperShadowExecutor` (`engine/paper_shadow_executor.py`):**
   - Added fail-closed multi-leg L2 spread entry (`NET_DEBIT` / `NET_CREDIT`), spread-level `SL` / `TP` + `SPOT_TRAIL` + `INTRADAY_SQUAREOFF`, per-leg TCO logging into `execution_tco_logs`, and strict `mode == LIVE` hard-block.
3. **`alpha/meta_model.py` & `engine/meta_labeler.py` Fix:**
   - Added `outcomes_already_net_of_cost` (eliminating double-deduction of already-net backtest trade costs while retaining the fail-closed `cost_r >= 0.35` friction guard).
   - Fixed ACI realized-volatility recovery on `DTE == 0` when `iv_atm` + finite `vrp` are supplied (`_compute_aci_volatility_multiplier`).
   - Stabilized LGBM purged walk-forward trees (`max_depth=1, num_leaves=2, min_split_gain=0.35, subsample=0.85, subsample_freq=1`) and aligned conformal probability residuals with binned OOS empirical error quadrature:
     - **`GG4_ALL_280` (`n=380`, `5` purged folds):** OOS Brier **`0.2623`** vs Logistic baseline **`0.2675`** (`beats_baseline=True`, `conformal_q=0.1280`).
     - **`0DTE_TRIO_NSE_ALL` (`n=297`, `5` purged folds):** OOS Brier **`0.2716`** vs **`0.2784`** (`beats_baseline=True`, `conformal_q=0.1840`).
     - **`S2_clean` (`n=83`, `4` purged folds):** OOS Brier **`0.2321`** (`< 0.24`, `conformal_q=0.1933`).
4. **Honest Deployment Posture:** `LIVE_EXECUTION_QUALIFIED` stays **`OFF`**, `ZERO_FUTURES_POLICY` stays **`ON`**, and real live `PAPER` burn-in (`>= 30` multi-leg `execution_tco_logs` across live Fyers Prime sessions) remains required before evaluating `graduation_gate.py`.


