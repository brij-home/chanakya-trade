# Empirical Detector Survival & Pruning Audit

> **Generated:** `2026-12-23 IST`  
> **Primary Sources:** `calibration/tournament_report.json` (`RESEARCH_ONLY_PURGED_WALK_FORWARD`, `delay_bars=1`, `slippage_bps=8.0`) + `detector_performance.json` (forward-path live ledger; **0 reconciled broker fills**).  
> **Governance Policy:** No detector receives `CORE` status or `DO NOT MISS` eligibility without positive out-of-sample expectancy and `payoff_ratio >= 1.0`. Everything else stays `PROBATION` (discounted) or `SHADOW_QUARANTINE` (silent on Telegram, outcome tracking continues).

---

## 1. Purged Walk-Forward Tournament (`18` Benchmarked Detectors)

| Detector | Governance | OOS Trades | Win Rate | OOS Exp (R) | DSR z | Bandit Weight | Action |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| `INSTITUTIONAL_REVERSAL_V2` | `NEUTRAL_HOLD` | 62 | 46.8% | **+0.1454R** | -0.11 | 1.00 | Top candidate — keep active in paper burn-in |
| `VWAP_PULLBACK` | `NEUTRAL_HOLD` | 167 | 50.9% | **+0.0428R** | -0.70 | 1.00 | Keep active (best sample-size positive EV) |
| `MTF_OTE_STOCH_SCALP` | `NEUTRAL_HOLD` | 72 | 55.6% | **+0.0387R** | -0.93 | 1.00 | Keep active, monitor slippage |
| `LEVEL_ARMED_TRIGGER` | `NEUTRAL_HOLD` | 62 | 53.2% | **+0.0300R** | -1.02 | 1.00 | Keep active (`PR=1.04` in live ledger too) |
| `INDEX_CALL_PUT_SETUP` | `NEUTRAL_HOLD` | 46 | 73.9% | **+0.0283R** | -1.06 | 1.00 | Keep active, watch reverse-payoff tail |
| `GAME_THEORY_TRAP_FADE` | `NEUTRAL_HOLD` | 406 | 43.6% | **+0.0120R** | -1.01 | 1.00 | Keep active (largest positive sample) |
| `FAILED_SWEEP_REVERSAL` *(alias: `SMT_SWEEP`, `SMC_SWEEP`)* | `PROBATION` | 42 | 21.4% | -0.0214R | -1.40 | 0.43 | Size discount, no `DO NOT MISS` |
| `SMC_VALID_OB_IFVG` | `PROBATION` | 40 | 32.5% | -0.0297R | -1.44 | 0.42 | Size discount |
| `ORDER_FLOW_MULTI_BAR_CVD` | `PROBATION` | 53 | 15.1% | -0.0321R | -1.49 | 0.42 | Size discount |
| `OPTIONS_MOMENTUM` | `PROBATION` | 988 | 41.2% | -0.0733R | -3.56 | 0.38 | Strong quarantine candidate |
| `DARVAS_BOX_BREAKOUT` | `PROBATION` | 48 | 41.7% | -0.0789R | -1.80 | 0.37 | Size discount |
| `STRAT_CONTEXT_FILTERED` | `PROBATION` | 746 | 41.4% | -0.0877R | -3.65 | 0.36 | Strong quarantine candidate |
| `GAMMA_BLAST` | `PROBATION` | 857 | 39.4% | -0.1171R | -4.68 | 0.33 | Strong quarantine candidate |
| `PREOPEN_BIAS` | `SHADOW_QUARANTINE` | 284 | 46.5% | -0.1206R | -3.29 | 0.00 | Silent on Telegram |
| `THREE_CANDLE_HTF_LTF` | `SHADOW_QUARANTINE` | 458 | 41.3% | -0.1221R | -3.87 | 0.00 | Silent on Telegram |
| `SQUEEZE_BREAKOUT` | `SHADOW_QUARANTINE` | 79 | 38.0% | -0.1518R | -2.61 | 0.00 | Silent on Telegram |
| `ORB_BREAKOUT` | `SHADOW_QUARANTINE` | 657 | 40.8% | -0.1523R | -5.16 | 0.00 | Silent on Telegram |
| `GAMMA_UNPIN_SQUEEZER` | `SHADOW_QUARANTINE` | 384 | 37.0% | -0.2010R | -5.20 | 0.00 | Silent on Telegram |

---

## 2. Live Forward-Path Ledger (`detector_performance.json`)

> [!WARNING]
> **Systemic Reverse-Payoff Pattern:** 6 of 8 live-tracked detectors show `avg_win < avg_loss` (`payoff_ratio < 1.0`). High win rates are masking asymmetric stop losses.

| Detector | Trades | Win Rate | Avg Win | Avg Loss | Payoff Ratio | Exp (R) | Status |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| `LEVEL_ARMED_TRIGGER` | 3 | 66.7% | +0.90R | -0.86R | **1.04** | +0.312R | Only healthy payoff ratio (`> 1.0`) |
| `OPENING_DRIVE_IGNITION` | 1 | 100.0% | +0.32R | — | — | +0.319R | Insufficient sample (`n=1`) |
| `SMT_SWEEP` | 15 | 76.9% | +0.52R | -0.93R | **0.56** | +0.156R | Reverse payoff — `PROBATION` alias |
| `INDEX_PUT_SETUP` | 10 | 90.0% | +0.31R | -1.64R | **0.19** | +0.116R | Severe reverse payoff (1 loss = 5.3 wins) |
| `INDEX_MICRO_SCALP` | 12 | 58.3% | +0.56R | -0.91R | **0.61** | -0.054R | Negative EV + reverse payoff |
| `INDEX_CALL_SETUP` | 5 | 20.0% | +0.39R | -0.46R | 0.86 | -0.288R | Negative EV |
| `GAMMA_BLAST` | 3 | 66.7% | +0.39R | -1.90R | **0.21** | -0.373R | Severe reverse payoff |
| `OPTIONS_MOMENTUM` | 4 | 25.0% | +0.29R | -1.19R | **0.25** | -0.817R | Negative EV + severe reverse payoff |

---

## 3. Recommended Pruning Focus (50 Files → 6 Active Focus Candidates)

- **Active Focus (`NEUTRAL_HOLD` + positive OOS EV):** `INSTITUTIONAL_REVERSAL_V2`, `VWAP_PULLBACK`, `MTF_OTE_STOCH_SCALP`, `LEVEL_ARMED_TRIGGER`, `INDEX_CALL_PUT_SETUP`, `GAME_THEORY_TRAP_FADE`.
- **Keep Silent (`SHADOW_QUARANTINE` — enforced by `telegram_gate.py`):** `PREOPEN_BIAS`, `THREE_CANDLE_HTF_LTF`, `SQUEEZE_BREAKOUT`, `ORB_BREAKOUT`, `GAMMA_UNPIN_SQUEEZER`.
- **Key Profit Lever:** Fixing **premature small wins (`+0.3R` to `+0.5R`) paired with oversized stops (`-1.2R` to `-1.9R`)** will improve portfolio expectancy far more than adding any new detector.
- **Unbenchmarked detectors** (`32` remaining files under `engine/detectors/`): remain unrated until added to `detector_tournament.py` with positive OOS expectancy after costs.

---

## 4. Real Paired Sibling-Bar Walk-Forward for `SMT_SWEEP` (`2026-12-23 IST`)

Evaluated directly via `engine.smt_paired_benchmark.evaluate_paired_smt_walkforward()` on aligned **5-minute bars** (`4,665` shared `NIFTY` + `BANKNIFTY` bars, `2026-09-21` to `2026-12-23`; `RESEARCH_ONLY_PAIRED_WALK_FORWARD`, `delay_bars=1`, `rr_target=2.0`, `max_hold_bars=12`).

| Pair | Trades | Win Rate | Gross Exp (0 bps) | Net Exp (2 bps) | Net Exp (4 bps) | Net Exp (8 bps) | Net Exp (16 bps) | Median Risk |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `NIFTY vs BANKNIFTY` | 136 | 29.85% | -0.1222R | -0.4997R | -0.8773R | -1.6324R | -3.1426R | 6.4 bps |
| `BANKNIFTY vs NIFTY` | 123 | 34.15% | +0.0325R | -0.2872R | -0.6070R | -1.2465R | -2.5256R | 7.9 bps |

**Conclusion:** Raw single-bar sweep risk (`6.4–7.9 bps` median) is too tight for intraday friction, turning `NIFTY` negative even before costs and both pairs negative at `2 bps` roundtrip. `SMT_SWEEP` therefore remains **`PROBATION`** (never `CORE` / never `DO NOT MISS`) until paired stop-buffer calibration demonstrates positive net expectancy after costs.
