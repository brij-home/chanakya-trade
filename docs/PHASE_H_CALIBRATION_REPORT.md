# Phase H Calibration, GG4 Hardening & `S5` Research Report

- **Branch:** `feat/phase-h-brier-fix-and-gg4-hardening`
- **Date / Market Posture:** `2026-12-08` (post-`15:50 IST` close) · `TRADING_MODE=PAPER` · `LIVE_EXECUTION_QUALIFIED=OFF` · `ZERO_FUTURES_POLICY=ON`
- **Evaluation Lake:** `280` expired weekly/monthly index F&O sessions across `NIFTY`, `BANKNIFTY`, `FINNIFTY`, `MIDCPNIFTY`, `SENSEX` (`179` discovery / `101` blind OOS rule split), Fyers Prime (`FYERS_PLAN=PRIME`) TCO with stressed post-April 2026 STT.

---

## 1. `alpha/meta_model.py` Brier Calibration Diagnosis & Repair

### Root Cause of `0.2623 > 0.2442`
Previously, `alpha/meta_model.py` pooled heterogeneous win-rate sleeves (`S1` ~`45%` WR vs `S2` ~`66%` WR vs `S3`/`S4` ~`60%` WR) into a single pooled LightGBM depth-1 stump without sleeve-stratified base-rate priors, and applied unregularized `IsotonicRegression` on small validation folds, snapping sparse buckets toward `0.0` / `1.0` and inflating OOS Brier (`0.2623`) above a constant mean predictor.

### Surgical Fix (`alpha/meta_model.py`)
1. **Per-Sleeve Empirical-Bayes Priors:** Added `_extract_sleeve_name` + `_compute_sleeve_priors(prior_strength=15.0)` shrinking sparse sleeve empirical win rates toward the causal training fold mean.
2. **Stratified Ensemble + Regularized Logit Shrinkage:** Fitted pooled + per-sleeve LightGBM (`max_depth=1`) and `LogisticRegression(C=0.08..0.10)` in logit space anchored on each sleeve's causal prior, selecting shrinkage weights `(wl, wg)` strictly via leak-free inner `StratifiedKFold` OOS Brier improvement (`>= 0.006` threshold, `min_sleeve_samples >= 45`), followed by regularized Platt scaling clipped strictly to `[0.05, 0.95]`.
3. **True Skill Reporting:** Added `oos_brier_constant`, `brier_skill_score` (`BSS = 1 - brier_model / brier_constant`), and per-sleeve `sleeve_calibration` breakdown (`brier_model`, `brier_constant_base_rate`, `brier_constant_causal`, `brier_skill_score`, `brier_skill_score_causal`).

### 5-Fold Purged Walk-Forward OOS Verification (`graduation_gate.py` Unmodified)

| Evaluation Set | `sample_count` (`n_oos`) | OOS Brier (`lgbm_cal`) | Causal Baseline Brier | Constant OOS Base Rate | `beats_baseline` | `BSS` (vs Const OOS) | Passes `< 0.24` Gate? |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Pre-Phase H (Day-1 Artifact)** | `380` | `0.2623` | `0.2675` | `~0.2442` | `True` (naive) | `-0.074` | **No** |
| **`GG4_base` (Phase H Fix)** | `373` (`291`) | **`0.2481`** | `0.2488` | `0.2455` | **`True`** | `-0.0107` | **No** (Bernoulli floor `0.2455 > 0.24`) |
| **`GG4_1455` (`14:55` Exit)** | `373` (`291`) | **`0.2491`** | `0.2493` | `0.2460` | **`True`** | `-0.0127` | **No** (Bernoulli floor `0.2460 > 0.24`) |
| **`GG4_phase_h_prod` (Persisted)** | `372` (`290`) | **`0.2501`** | `0.2510` | `0.2473` | **`True`** | `-0.0113` | **No** (Bernoulli floor `0.2473 > 0.24`) |

#### Per-Sleeve OOS Calibration (`GG4_phase_h_prod`, Persisted in `alpha_oos_calibration.json`)

| Sleeve | `n_oos` | OOS WR | `brier_model` | `brier_constant_base_rate` (Oracle) | `brier_constant_causal` | `BSS` (Causal) | `BSS` (Oracle) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `S1_0DTE_BO_EMA` | `94` | `42.55%` | `0.2592` | `0.2445` | `0.2782` | **`+0.0684`** | `-0.0603` |
| `S2_PM_PB_CR` | `72` | `66.67%` | **`0.2275`** | `0.2222` | `0.2277` | **`+0.0007`** | `-0.0238` |
| `S3_0DTE_GEX_FLY` | `30` | `60.00%` | `0.2425` | `0.2400` | `0.2430` | **`+0.0019`** | `-0.0104` |
| `S4_0DTE_CONDOR_COMB` | `94` | `57.45%` | `0.2608` | `0.2445` | `0.2443` | `-0.0676` | `-0.0669` |

**Honest Statistical Conclusion:** `alpha/meta_model.py` cuts pooled OOS Brier from `0.2623` to `0.2481` (`GG4_base`) / `0.2501` (`GG4_phase_h_prod`), beating the causal baseline on all three configurations and achieving positive causal BSS on `S1` (`+6.84%`), `S2` (`+0.07%`), and `S3` (`+0.19%`). However, because `GG4` achieves `PF = 2.01` via asymmetric payoff sizing (`avg_win_r = +1.1979`, `avg_loss_r = -0.9867`) around a `58.06%` blended win rate (`p(1-p) = 0.2435`, OOS constant `0.2473`), even an oracle constant predictor exceeds `0.2400`. Per policy, `engine/graduation_gate.py`'s `< 0.24` Brier threshold is **preserved unmodified** (`alpha_purged_oos_validation` legitimately reports `passed = False`). Regression test `test_phase3_stratified_brier_never_degrades_worse_than_constant_floor` added in `tests/test_phase3_alpha_factory.py`.

---

## 2. `GG4` Institutional Hardening & 280-Expiry Ablation Matrix

| Ablation Variant | `n` | WR | PF | Avg R | Max DD (%) | Max DD (INR) | Net PnL (INR) | Net / Max DD | Sharpe | Decision |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| `GG4_baseline_1510` | `373` | `58.45%` | `2.113` | `0.2986` | `3.83%` | `₹31,577` | `+₹449,022` | `14.22` | `5.14` | Reference baseline |
| `GG4_s1_defense_breakeven` | `373` | `55.23%` | `2.024` | `0.2682` | `4.23%` | `₹33,468` | `+₹405,772` | `12.12` | `4.62` | **Default `false`** (`-₹43.3k`) |
| `GG4_s1_defense_early_exit` | `373` | `56.57%` | `2.025` | `0.2599` | `3.95%` | `₹30,915` | `+₹398,380` | `12.89` | `4.52` | **Default `false`** (`-₹50.6k`) |
| `GG4_1455_squareoff` | `373` | `58.18%` | **`2.134`** | **`0.3012`** | `3.81%` | `₹31,577` | **`+₹453,421`** | **`14.36`** | **`5.20`** | **KEEP `14:55` DEFAULT** |
| `GG4_wing4_filter` | `372` | `58.06%` | `1.988` | `0.2785` | `3.80%` | **`₹29,224`** | `+₹401,194` | `13.73` | `4.72` | Filters dead `<₹4` wings |
| **`GG4_phase_h_prod`** | **`372`** | **`58.06%`** | **`2.010`** | **`0.2818`** | **`3.78%`** | **`₹29,224`** | **`+₹406,451`** | **`13.91`** | **`4.80`** | **ACTIVE PHASE H DEFAULT** |
| `GG4_hardened_combined` (+S1 BE) | `372` | `55.11%` | `1.920` | `0.2517` | `4.29%` | `₹31,645` | `+₹364,992` | `11.53` | `4.28` | Rejected as default |

### Implemented Live In-Place Hardening
1. **Cross-Sleeve Gamma Defense (`GG4_S1_TIGHTENS_SHORT_VOL`):** Wired in `engine/paper_shadow_executor.py` (`is_gg4_s1_tightens_short_vol_enabled()`). Because both `BREAKEVEN` (`Net/DD 12.12`) and `EARLY_EXIT` (`12.89`) degraded portfolio `Net/DD` (`14.22`) across the 280-expiry lake (mostly stopping out `S3` `N=48` winners early: `S3` PF dropped `1.646 -> 1.312`), the flag defaults strictly to **`false`** (`opt-in` via `GG4_S1_TIGHTENS_SHORT_VOL=true`).
2. **Illiquid Wing (`< ₹4.0`) & L2 Spread-Width (`max(₹2.0, 12% of mid)`) Pre-Trade Guard:** Enforced cleanly in `engine/defined_risk_spreads.py` (`_is_clean_l2_book`, `_is_leg_l2_clean`, `verify_spread_l2_quotes`), `engine/detectors/defined_risk_neutral.py`, and `engine/pretrade.py` (`validate_spread_pretrade`). Removes phantom `< ₹4.0` fills (`17` `S4` trades, `1` `S3` trade) while tightening portfolio Max DD (`₹31,577 -> ₹29,224`, `3.78%`).
3. **Leg Execution Ordering Audit:** Verified **BUY-wings-first** entry and **SHORT-legs-first** unwind ordering in `engine/multi_leg_executor.py` (existing `_close_filled_short_legs` -> `_unwind_filled_hedges`) and fixed live unwind ordering in `engine/paper_shadow_executor.py` (`_manage_spread_exit` now executes `BUY`-to-close short legs before `SELL`-to-close long wings).
4. **`0DTE` Gamma Pin-Risk Cutoff (`14:55 IST`):** `14:55 IST` beat `15:10 IST` cleanly across `280` expiries (`S3` Net/DD `2.59` vs `2.13`; combined `GG4` Net/DD `14.36` vs `14.22`), avoiding the `15:00–15:30` closing VWAP pin window. Enforced in `PaperShadowExecutor._manage_spread_exit` and tagged `"squareoff_time": "14:55"` in `defined_risk_neutral.py`.
5. **Anti-Revenge / Anti-FOMO Session Budget (`engine/risk_limits.py`):** Added `sleeve` and `underlying` columns + index to `daily_trades`, `check_gg4_session_budget()` enforcing max **1 trade per `(sleeve, underlying, session_date)`** (no re-entry after SL) and portfolio daily loss lock (`GG4_MAX_DAILY_LOSS`), wired into `RiskLimits.evaluate_preflight()` and `PaperShadowExecutor`.

---

## 3. Research-Only Evaluation: `S5_NON_EXPIRY_TREND_SPREAD` (`Golden Goose #5` Candidate)

Tested on `DTE in {2, 3, 4}`, `10:15–13:30 IST`, `0.60d/0.25d` ITM-to-OTM debit verticals across `NIFTY`, `SENSEX`, and `BANKNIFTY` under `1.5x` stressed slippage + full Fyers Prime TCO, requiring all 4 aligned gates (`CausalMarkovRegimeModel` directional/expansion + `RETEST_CONFIRMED` + `Negative GEX` or `Open-Drive` outside PD Value Area + aligned `dPOC` migration + `O(1)` Hawkes + Hard-Barrier `Net R:R >= 1.8:1`):

| Stage / Variant | Sessions / Trades | Win Rate | PF | Max DD | Net PnL (INR) | Notes |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| Session Funnel (`sessions_dte234`) | `334 -> 151 (HMM) -> 93 (Retest) -> 61 (NegGEX/OD) -> 19 (dPOC)` | — | — | — | — | `11` pass Hard-Barrier `RR >= 1.8` |
| **`S5` Native `5m` Hawkes (`dt=300s`)** | **`n = 0`** | — | `0.000` | — | `₹0` | `BisectDepthBook` `beta=1.0` decays to `0` over `300s` bars |
| **`S5` Synthetic Bar Cadence (`0.45s`)** | `n = 10` (Disc `9`, Rule Blind OOS `1`; Chrono OOS `6`) | `40.0%` | `2.964` | `1.06%` (`₹5,334`) | `+₹11,862` | **116%** of net from 1 outlier (`+₹13,816` `2026-11-20`); Chrono OOS WR `33.33%` |
| `S5` Unfiltered `Cond1 + dPOC` | `n = 18` (Rule Blind OOS `2`, Chrono Disc `7`) | `44.44%` | `2.914` | `1.53%` (`₹7,712`) | `+₹21,590` | **Rule Blind OOS PF = `0.532`** (`-₹322`); Chrono Disc PF = `0.985` |
| Daily Correlation vs `S2` | `n_overlap = 1` (`cadence`) / `3` (`unfiltered`) | — | — | — | — | `corr_to_S2 = -0.1024` (union dates) |

### Decision: **PARKED IMMEDIATELY**
Even with low correlation to `S2` (`-0.1024`), stacking all 4 discretionary gates shrinks non-expiry opportunities to **`10` trades (`1` rule Blind OOS trade; `0` under real 5m Hawkes timestamps)** with `33.3%–40.0%` win rate and a single-trade `+₹13,816.11` outlier dependency (`Rule Blind OOS PF = 0.532` even when relaxed to `n=18`). Insufficient out-of-sample statistical power — **NOT wired live**.
