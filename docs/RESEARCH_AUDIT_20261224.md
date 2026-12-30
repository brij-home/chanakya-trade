# Quantitative Calibration, Telemetry Truth & Ablation Audit — 24 Dec 2026

> **Provenance:** `RESEARCH_ONLY`. Zero live order actions, zero credential edits, zero changes to `LIVE_EXECUTION_QUALIFIED`.
> **Owner mandate honored:** **No hard cap/limit on A+ trades/day.** Capital, drawdown, loss-cap, notional, tilt-coaching, and kill-switch protections remain strictly active.

---

## 1. Executive Summary

Brute-force permutation/combination mining across indicators was **rejected** because the underlying telemetry, shadow-veto evaluator, and meta-label calibration gate had **five structural measurement bugs** that would make any optimizer chase artifacts rather than real edge:

1. **94% Unit-Mismatch Corruption in `shadow_candidates.json` (389 / 414 rows):** Option-premium barriers (e.g., `₹536` / `₹456`) were evaluated against index-spot bars (`62,170` / `82,548`), AND `BEARISH` PE option rows defaulted to `is_long_coord = False`. Result: **166/166 BULLISH option vetoes falsely scored `+2.0R MISSED`**, and **223/223 BEARISH option vetoes falsely scored `-1.0R AVOIDED`**. *Fixed at root in `engine/shadow_evaluator.py`.*
2. **Scorecard vs. `trade_episodes` Divergence (294R Gap):** On 24 Dec 2026 (`aa-order-flow-divergence-nifty-bear-exhaust-20261224`), the scorecard reported `+3.07R`, `detector_performance.json` reported `+1.50R` (blended), and `trade_episodes` overwrote it with `+0.03R` using a stale EOD option decay quote (`111.85`). *Fixed in `engine/alert_postmortem_runner.py` (terminal runner/milestone R parity, outlier-transparent metrics, mock leakage guard, zero fabricated `NORMAL_DAY`, safe hold-duration fallback).*
3. **Meta-Label Over-Confidence Gate (`meta_label_model.json`):** The Dec 21 GBDT model (19,121 samples, 30.5% win rate) posted OOS Brier **0.2142** vs linear **0.2138** — **both worse than a constant base-rate prediction (`0.305 × 0.695 = 0.2120`)**, yet was labeled `CALIBRATED`. *Fixed in `engine/meta_labeler.py` (`UNQUALIFIED_NO_EDGE` whenever OOS Brier >= constant base-rate Brier).*
4. **Silent `NORMAL_IV` Substitution When VIX Unavailable:** `engine/council/evidence_packet.py` queried historical `NORMAL_IV` episodes when live VIX was `UNAVAILABLE`. *Fixed to pass `UNAVAILABLE` verbatim.*
5. **A+ Daily Trade-Count Cap Exemption:** `engine/risk_limits.py` appended `MAX_DAILY_TRADES` to `non_overridable` in strict mode. Added `setup_tier` support so explicit `A+` / `A_PLUS` / `APEX` setups are never capped by daily trade count while all loss/drawdown/notional/kill-switch guards remain strictly enforced.

---

## 2. Reproducible Pipeline & Data Flow (Post-Fix)

```mermaid
flowchart LR
    A["Live / Replay Setup"] --> B{"Safety & Quality Gates"}
    B -->|Pass, A+ Tier| C["RiskLimits: Loss/DD/Notional ONLY (No A+ Count Cap)"]
    B -->|Suppressed| D["ShadowEvaluator (Unit-Match + Long-Option Guard)"]
    C --> E["Simulated / Reconciled Execution"]
    E --> F["Post-Mortem Scorecard + Outlier/Winsorized R"]
    E --> G["TradeEpisodes (Real R, UNAVAILABLE Defaults, Hold-Time Guard)"]
    F --> H["Purged Walk-Forward / Meta-Labeler (Base-Rate Brier Skill Gate)"]
    G --> H
```

---

## 3. Warehouse Executable Bid/Ask Exit Ablation (Dec 10–23, 2026)

Reproduced via `python -u scripts/ablate_warehouse_and_vetoes.py` across **10 active trading days** (`NIFTY`, `BANKNIFTY`, `SENSEX` tick bundles, real executable `bid`/`ask`, post-Apr 2026 statutory charges via `engine.charges.calculate_transaction_charges`, canonical lot sizes via `market.instruments.get_fno_lot_size`).

- **Sample:** 53 non-overlapping causal 5m Opening-Range / VWAP-expansion triggers (mean executable bid-ask spread: **0.26%**, total statutory charges ~₹4,025–₹4,060 across 53 1-lot round trips).
- **Important limit:** 10 trading days (`n=53`) is a **microstructure/exit-mechanics diagnostic (`RESEARCH_ONLY`)**, NOT proof of multi-regime alpha.

| Exit Policy | n | Win Rate | Avg Win R | Avg Loss R | Net R | Expectancy | Profit Factor | Max DD | Net ₹ (1 lot) | H1 (n=20) | H2 (n=33) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `SCALP_05R_BE` (tiny quick TP) | 53 | **66.0%** | +0.45R | -1.01R | -2.44R | -0.046R | 0.87 | 5.66R | -₹6,099 | +0.017R | -0.084R |
| `TIMESTOP_30M_2R` (blind 30m exit) | 53 | 35.8% | +0.91R | -0.59R | -2.62R | -0.049R | 0.87 | 7.11R | -₹6,645 | +0.024R | -0.094R |
| `PARTIAL_15R_TRAIL` (50% @ 1.5R + trail) | 53 | 50.9% | +1.22R | -0.99R | +7.09R | +0.134R | 1.27 | 6.79R | +₹4,389 | +0.382R | -0.017R |
| `FIXED_2R_1R` (clean 2R / 1R SL) | 53 | **50.9%** | **+1.42R** | **-0.99R** | **+12.60R** | **+0.238R** | **1.49** | **4.81R** | **+₹12,025** | **+0.480R** | **+0.091R** |

### Key Empirical Lessons (Zero Bias)
1. **High win rate traps buyers:** `SCALP_05R_BE` won **66%** of trades yet **lost ₹6,099** after Apr-2026 STT (0.15% option sell) because avg win (+0.45R) could not overcome -1.01R stops + friction.
2. **Blind 30-minute time-stops kill winners:** `TIMESTOP_30M_2R` scratched setups before expansion and **lost ₹6,645**.
3. **Why we did NOT hard-ban `MIDDAY_COMPRESSION`:** While the older 49-day scorecards lost in `MIDDAY_COMPRESSION` (-10.96R) and won in `OPENING_DRIVE` (+50.40R), the **real Dec 10–23 executable bid/ask tape flipped completely**: `OPENING_DRIVE` lost **-5.84R (-₹20,424, n=14)** while `MIDDAY_CHOP` gained **+11.69R (+₹18,158, n=15)**. Hard-coding static clock bans from a short window would overfit!
4. **Why we did NOT loosen the 5 suspect TBT/VWAP vetoes:** 94% of `shadow_candidates.json` was unit-mismatched (option premium vs index spot). Re-accumulate clean, unit-matched shadow evaluations first before changing any veto threshold.

---

## 4. Historical Baseline Issues Found (Not Auto-Rewritten at Startup)

Per `docs/SAFETY_CONTRACTS.md`, historical production files were **not** silently mutated:
- `data/postmortem/daily_scorecard_20261117.json` contains `<MAGICMOCK>` artifacts (producer now blocks mocks going forward).
- `~/.trading_platform/shadow_candidates.json` contains **389 legacy unit-mismatched rows** (read APIs and EOD reports now exclude them via `excluded_unit_mismatch`).
- `~/.trading_platform/meta_label_model.json` (trained Dec 21) will automatically be marked `UNQUALIFIED_NO_EDGE` on next retrain unless OOS Brier strictly beats the constant base-rate Brier.
- `orders.db` currently has **0 reconciled fills**; accumulate **100–200+ real paper fills** with net rupee P&L (including Jan 2027 `SENSEX = 25` lot update) before judging strategy alpha or enabling live execution.

---

## 5. Second-Layer Deep Audit & Bundles A/B/C Fixes (24 Dec 2026)

### Additional Verified Findings
- **`GG4` vs Single-Leg Tournament Divergence:** `alpha_oos_calibration.json` (355 trades across 5 purged OOS folds, already net of Apr-2026 TCO) shows portfolio **PF 1.606, Sharpe 1.344, Max DD 5.36%, +₹2,53,296** (`S1_0DTE_BO_EMA` PF 1.738, `S2_PM_PB_CR` PF 1.664, `S3_0DTE_GEX_FLY` PF 1.711, `S4_0DTE_CONDOR_COMB` PF 1.396 — all survive 1.5x cost stress). Conversely, `tournament_report.json` (13 symbols, `delay=1`, `slip=8 bps`) confirms raw breakout/momentum detectors are negative net of costs (`GAMMA_UNPIN_SQUEEZER` -0.201R, `ORB_BREAKOUT` -0.152R, `SQUEEZE_BREAKOUT` -0.152R, naked `GAMMA_BLAST` -0.117R, `OPTIONS_MOMENTUM` -0.073R), while pullback/reversal/level/trap-fade setups are positive (`INSTITUTIONAL_REVERSAL_V2` +0.145R, `VWAP_PULLBACK` +0.043R, `MTF_OTE_STOCH_SCALP` +0.039R, `LEVEL_ARMED_TRIGGER` +0.030R, `INDEX_CALL_PUT_SETUP` +0.028R, `GAME_THEORY_TRAP_FADE` +0.012R).
- **Execution TCO (`oms.db`, 1,311 rows):** `DIRECT_LIMIT` averaged **-0.3 bps slippage / 10.8 bps median TCO** vs `MARKETABLE_LIMIT_CHASE` **12.3 bps slippage / 48.1 bps median TCO (p90 11,335 bps due to ₹0.105 dust wings)**. Spreads cut slippage more than half vs naked option shadows (`16–27 bps` vs `48–67 bps`).
- **4-Month Cross-Index VRP (`iv_history.db`, Aug 31 – Dec 24, 2026; verify live vs BS-backfill provenance):** `BANKNIFTY` median VRP **-0.67 pt** (28% IV > RV → debit/convex favored), `NIFTY` **-0.05 pt** (48%), `SENSEX` **+1.23 pt** (74% → credit/fly/condor favored), `MIDCPNIFTY` **+1.88 pt** (83% → richest VRP, monthly limit-only spreads).

### Bundles A / B / C Applied
- **A1:** Fixed `TypeError` (`rvol < 0.90` when `rvol is None`) in `engine/alert_evaluator.py`.
- **A2:** Wired `setup_tier` through `web/routers/orders_api.py` (`RiskPreflightRequest`) and `engine/risk_gate.py` so explicit `A+` / `A_PLUS` / `APEX` setups are genuinely uncapped end-to-end (loss/DD/notional/kill-switch gates remain strictly active).
- **A3:** Passed `expiry_date=` cleanly through `engine/option_resolver.py`, `engine/dynamic_risk.py`, and `engine/greeks_manager.py` ahead of Jan 1, 2027 (`SENSEX 20 -> 25` + 35 NSE stock revisions).
- **B1:** Added `MIN_SPREAD_LONG_WING_PREMIUM` (`₹2.00` default, env-overridable via `GG4_MIN_LONG_WING_PREMIUM`) in `config/quant_policy.py` and `engine/spread_tco_gate.py` to block dust wings flushing fixed brokerage.
- **B2:** Tick-normalized `< ₹15` option slippage inside `engine/cusum_watchdog.py` (excess above 1 tick over ₹15 reference notional) so normal 1-tick spread noise on cheap wings does not trip `s_pos = 26+` alarms while real bad fills still register loudly.
- **B3:** Protected intact non-0DTE options (`dte >= 1`, drawdown <= 5%, < 90m) from blind 45m/60m stagnation scratches in `engine/alert_evaluator.py`, and fixed stale `orders.db` heading label in `engine/eod_report_markdown.py` to `oms.db`.
- **C1:** Added `is_sleeve_meta_qualified()` in `alpha/meta_model.py` (bypasses LightGBM resizing on negative causal-BSS sleeves such as `S3_0DTE_GEX_FLY` `-0.0029` and `S4_0DTE_CONDOR_COMB` `-0.0285`).
- **C2:** Added advisory `recommend_vrp_vehicle()` in `alpha/vrp.py` (fail-closed `UNAVAILABLE` on missing VRP).

### Third-Pass Live Wiring & Daemon Activation (24 Dec 2026)
- **Live helper wiring:** Wired `is_sleeve_meta_qualified()` directly into `alpha/meta_model.py:score_sleeve_with_lgbm()` (`ML_RESIZING_BYPASSED` preserves base lots on negative causal-BSS sleeves `S3`/`S4`), and wired `recommend_vrp_vehicle()` directly into `engine/detectors/initial_balance.py` `S2_PM_PB_CR` (`|SHADOW_TWIN:S2_PM_PB_DR` tagged when VRP <= -0.30).
- **Tighter routine entry chase cap:** `engine/oms_core/router.py` now caps routine `MARKET`-originated entry chases at **20 bps** (down from 35 bps); `engine/oms_core/recovery.py` retains **35 bps** for emergency exits.
- **Symmetric reversal/pullback whitelists:** Added `INSTITUTIONAL_BOTTOM_REVERSAL`, `INSTITUTIONAL_TOP_REVERSAL`, `VWAP_PULLBACK`, and `GAME_THEORY_TRAP_FADE` to both `_early_warn_whitelist` and `_ew_whitelist_apex` in `engine/pipeline/telegram_gate.py`.
- **Fresh daemon reload:** Restarted FastAPI (PID `9908`), Compute Worker (PID `12932`), and Vite UI (PID `6300`) — `Code Provenance: FRESH`.

### Fourth-Pass Live Detectors, Debit Twin & Lake Verification (24 Dec 2026)
- **Live tournament-winner detectors built & registered:** Added `engine/detectors/tournament_winners.py` (`detect_vwap_pullback`, `detect_game_theory_trap_fade` — strictly causal, symmetric Bull/Bear, prefix-invariant, reusing `engine.detector_tournament` signal generators + SSOT `analysis.technical.atr_array` and `market.ohlcv_utils`), registered in `engine/detection_context.py`, exported in `engine/detectors/__init__.py`, and marked `MIGRATED` in `engine/signal_policy.py`.
- **`S2_PM_PB_DR` shadow debit-spread twin built:** Added `engine/detectors/s2_debit_twin.py` (default-OFF `S2_PM_PB_DR_SHADOW_ENABLED=1`, strictly `is_live=False`, `environment="PAPER"`, `SHADOW_RESEARCH_ONLY`, `LIVE_CHAIN` + L2 verified `BULL_CALL_SPREAD` / `BEAR_PUT_SPREAD` with `net_rr >= 1.25` after round-trip TCO and expiry-dated lots); also passed `expiry_date=exp_date_str` in `initial_balance.py` `S2_PM_PB_CR` lot lookup.
- **Expired F&O lake already complete:** `scripts/audit_expired_gaps.py` verified **11,663 `COMPLETED`**, **105 `EMPTY`**, **0 `FAILED`** contracts in `warehouse/lake/_manifests/fyers_expired_manifest.json` — zero extra backfill API calls required.

## 6. Next Data-Collection Gate Before Any Further Tuning

1. Optional owner-only `.env` toggles (left untouched by agent per safety contract):
   - `GAMMA_BLAST_30M_CARRY_ENABLED=1` (SHADOW-only DTE >= 1 carry sleeve)
   - `S2_PM_PB_DR_SHADOW_ENABLED=1` (SHADOW-only negative-VRP debit twin for `S2_PM_PB_CR`)
2. Re-evaluate the 5 TBT/VWAP vetoes strictly on **clean, unit-matched post-fix shadow rows** (`excluded_unit_mismatch == 0` on new rows).
3. Track burn-in against `oms.db` (`orders_ledger`, `execution_fills`, `execution_tco_logs`), accumulate **100–200+ real paper fills** (accounting for Jan 2027 `SENSEX = 25` lot update), and keep `FIXED_2R_1R` / `PARTIAL_15R_TRAIL` head-to-head — never re-introduce sub-1R scalp profit-taking.

---

## 7. Fyers Prime Reliability & Data-Depth Upgrades (24 Dec 2026, Late Pass)

1. **Pre-open `06:35–08:45 IST` Fyers Auth Watchdog (`engine/fyers_preopen_watchdog.py`):**
   - Root cause: `fyers_auth_state.json` showed login at `13:08:18 IST` on 24 Dec (missing `09:15–13:08 IST` capture), and `data_sync_scheduler.py` triggered morning refresh from `06:00` (before Fyers' `06:30 IST` token reset boundary).
   - Fix: Shifted refresh guard to `06:35 IST+` and added once-per-day persistent deduplicated Telegram alerting via `dispatch_audited_system_push(..., wait=True)` if still unauthenticated at `08:45 IST` (skips holidays and test runners).
2. **Parquet Compaction & Off-Market Write Fix (`engine/tick_warehouse.py`, `engine/option_chain_archiver.py`, `market/options.py`, `engine/data_sync_scheduler.py`):**
   - Root causes: (a) `option_chain_archiver.py` passed `max_strikes=14` instead of `strikecount=14`; (b) `market/options.py:_schedule_chain_snapshot_archive()` wrote `option_chains/` parts post-close (`21:16 IST`); (c) closed-date `option_chains/` dirs with 1 `part-*.parquet` were skipped by `min_parts=2`; (d) `data_sync_scheduler.py` Check `1c` latched once per day (`20:52 IST`) before evening late writes.
   - Fix & Live Execution: Fixed `strikecount=14`, gated snapshot archival to active exchange sessions, compacted single-part closed `option_chains/` to ZSTD `merged-*.parquet` (`compact.lock` reaped), and switched Check `1c` to a 3-hour slot latch. Live compaction absorbed **551 + 2 = 553** segments in `16s`: `date=20261220..20261223` hit **`uncomp_parts=0, oc_parts=0`**, and `date=20261224` hit **`merged=387, uncomp_parts=0, oc_parts=0`** (rolls into `bundles/` automatically on next closed-day sweep).
3. **Prime Data Socket Option Chains, Diagnostics & TBT Worker 2 Fix (`market/ws_subscription_manager.py`, `market/options.py`, `market/fyers_tbt_manager.py`):**
   - Expanded Prime `seed_active_derivatives()` to **ATM ±12 CE/PE** (master-listed & fresh-spot-anchored only) + front-month **index futures** strictly within discovery scope (`INDEX_GG4_DESK` keeps `NIFTY`/`BANKNIFTY`/`SENSEX`; optional opt-in `INDEX_OPTION_STREAM_EXTENDED=1` for `FINNIFTY`/`MIDCPNIFTY`), and added read-only `unknown_legacy_symbols` to WS diagnostics (current disk cache: **`UNKNOWN_LEGACY: 0`**; 4 `EXPOSURE` symbols preserved).
   - Added `_has_fresh_ws_chain_coverage()` in `market/options.py` so live chains with >=60% fresh (`<=15s`) `STREAM` WS quotes extend soft REST `DEPTH_CHAIN` TTL cleanly (`60s -> 120s` index, `120s -> 180s` stock) while keeping `bypass_cache=True` and cold misses on REST.
   - Fixed TBT silence watchdog to catch connected-and-subscribed workers stuck at `last_packet_at == 0.0` past `last_connected_at + per_worker_limit`, and added non-blocking RAM-only `NIFTY`/`BANKNIFTY` paired ATM±1 CE/PE spare-slot fill (strictly NSE/NFO only, never BSE `SENSEX`/`BANKEX`, never `FINNIFTY`, never equities under `INDEX_GG4_DESK`, preserving `get_default_core_grid()`'s 3-future contract).
4. **Off-Market Fyers Prime `5S` Gap-Filler (`engine/fyers_5s_gap_filler.py`, `scripts/backfill_5s_gaps.py`):**
   - Enforces `FYERS_PLAN=PRIME`, 30-day rolling floor, `DATA_HISTORICAL` circuit/rate gate, and off-market guard (`09:15–15:45 IST` blocked without force).
   - Executed live on `2026-12-24 09:15–13:08 IST` (`--include-atm-options`): **`24/24` symbols `OK`, `67,124` real `5S` bars saved in `12s`** (`NIFTY`, `BANKNIFTY`, `SENSEX` spot + front futures + ATM ±1 CE/PE, including Dec 24 expired `SENSEX` weekly options `82200–82400`).

---

## 8. Desk Hygiene, Warehouse Repair, `INDIAVIX` Fix & Provenance Stratification (24 Dec 2026)

1. **`INDIAVIX` 76-Day EOD Gap Fixed (`engine/data_sync_scheduler.py`, `eod_bars.db`):**
   - Both `INDIAVIX` and `INDIA VIX` had stopped at `2026-10-09`. Always-include list (`NIFTY 50`, `NIFTY BANK`, `SENSEX`, `INDIAVIX`) added to `sync_daily_eod()`, and live Fyers Prime backfill brought both to **`2026-12-24` (`2,507` rows, `2016-10-10..2026-12-24`, 0 failures)**.
2. **`HistoricalWarehouse` Interval Normalization & Migration (`engine/historical_warehouse.py`):**
   - Root cause: `"minute".replace("minute", "m")` split 1-minute bars across `m/` (98 entries) and `1m/` (9 entries), while old buggy calls left `bse/`, `nse/`, and empty `5/`.
   - Fixed `_interval_key()` with canonical map (`minute`/`m` → `1m`, `5` → `5m`, `1D` → `day`, rejects exchange names with `ValueError`). Merged **`106` symbols from `m/` → `1m/` (+`128,608` net new rows, row-loss guard passed)** and archived/removed `bse/`, `nse/`, `5/`.
3. **Dec 24 `5S → 1m / 5m` Rollup (`engine/fyers_5s_gap_filler.py`, `scripts/backfill_5s_gaps.py`):**
   - Added causal IST left-labeled `rollup_5s_to_intraday()` (`--no-rollup` opt-out). Rolled all **`24/24`** Dec 24 `5S` symbols into **`1m` (`234` bars each) and `5m` (`47` bars each)** (`34,948` total dataset rows persisted) for unbroken replay continuity.
4. **`LIVE_CHAIN`-Only VRP Stratification (`iv_history.db`, `n=3,378`):**
   - Stratifying `LIVE_CHAIN` (`2026-11-27..2026-12-24`) vs `FYERS_EXPIRED_PLUS_ACTIVE_BS_IV` (`2026-08-31..2026-11-25`) revealed major regime/model divergence (note: `n=21–26` live sessions — treat as regime-dependent, not permanent law):
     - **`NIFTY`:** BS backfill `+0.356` (`61.8%` pos) vs **`LIVE_CHAIN -1.230` (`19.2%` pos)**
     - **`BANKNIFTY`:** BS backfill `-0.142` (`41.8%` pos) vs **`LIVE_CHAIN -3.886` (`0.0%` pos)**
     - **`FINNIFTY`:** BS backfill `+2.609` (`90.6%` pos) vs **`LIVE_CHAIN -1.794` (`4.8%` pos)**
     - **`SENSEX`:** BS backfill `+1.465` (`78.7%` pos) vs **`LIVE_CHAIN +0.681` (`65.4%` pos)**
     - **`MIDCPNIFTY`:** BS backfill `+1.361` (`79.6%` pos) vs **`LIVE_CHAIN +2.649` (`90.5%` pos)**
5. **OMS Paper Cleanup, Shadow Buffer Quarantine & Read-Only Prime `TX_AUX` Audit:**
   - Added read-only [fyers_tx_audit.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/fyers_tx_audit.py) wrapping `get_order_history()` and `get_historical_trade_history()` (`TX_AUX` rate-gated, fail-closed `UNAVAILABLE`).
   - Expired stale `SIMULATE` paper orders in `oms.db` (`4` `OPEN` `SBIN` Nov 5, `2` `PREVIEW` `RELIANCE` Dec 19) with hash-chained `order_events` audit entries (zero row deletions; `orders.db` remains empty legacy placeholder).
   - Quarantined `shadow_candidates.json` (500 rows incl. 389 legacy unit-mismatched) read-only to `shadow_candidates.legacy_pre20261224.json` and reset the live rolling buffer cleanly so post-fix unit-matched evaluations accumulate uncontaminated.
   - Verified `2026-12-25` (Christmas) returns `is_trading_day(..., "NSE") == False` and `check_preopen_fyers_auth()` skips alerting cleanly.
   - Verified active lot callers (`analysis/gex.py`, `engine/dynamic_risk.py`, `engine/greeks_manager.py`, `engine/option_resolver.py`, `research/accelerated_replay.py`) pass `expiry_date=` for Jan 1, 2027 `SENSEX 20 → 25`.

---

## 9. Parity, TBT Guard, UDiFF Auto-Sync & Honest Meta-Label Gate (24 Dec 2026)

1. **Full `fyers_tx_audit` Parity Across All Surfaces:** Wired `get_fyers_tx_audit` in `agent/tool_groups_execution.py`, `agent/tools.py`, and `agent/token_efficiency.py` (`EXECUTION_OMS_TOOLS`), `chanakya://fyers/tx-audit` in `web/mcp.py`, `POST /skills/fyers_tx_audit` in `web/routers/skills_fyers_edge.py` / `web/skills.py`, and `fyers_tx_audit` in `web/openclaw.py` (matching `fyers_smart_orders` 1:1).
2. **TBT Off-Market Persistence Guard (`market/fyers_tbt_manager.py`):** Added 15s-cached `is_market_open("NFO")` check before `record_tick_async(...)` so lingering post-`15:45` TBT flushes never write off-market `TBT_L2` parts (test env unaffected).
3. **UDiFF Bhavcopy Catch-Up & Daily Auto-Sync (`engine/data_sync_scheduler.py`):** Synced **`2026-12-21 .. 2026-12-24`** official NSE/BSE UDiFF CM & FO bhavcopies (`16/16 OK`, `0` errors; ~`209k+` rows across `nse_cm`, `nse_fo`, `bse_cm`, `bse_fo`) and wired `sync_daily_udiff_bhavcopy()` into Check `1a` (`18:00–21:00 IST`) so `warehouse/lake/udiff_*` never falls behind again. (`warehouse/lake/ohlcv` remains a periodic consolidation snapshot from `eod_bars.db`, which is current through `2026-12-24`.)
4. **Honest `meta_label_model.json` Retrain Under Base-Rate Brier Gate:** Retrained strictly on `INDEX_GG4_DESK` 5m index bars (`n=6,541`, `1,816` wins / `4,725` losses): OOS Brier **`0.2047`** vs linear `0.2077` vs constant base-rate **`0.2021`** (**`brier_skill_score = -0.013`**) → status updated from misleading Dec 21 `CALIBRATED` to **`UNQUALIFIED_NO_EDGE`** (fails closed to zero alpha bonus).

---

## 10. Facade-Safe Architectural Restructuring (Waves 0–2, 24 Dec 2026)

1. **Wave 0 Micro-SSOTs & `BarInterval` `StrEnum`:**
   - Added [env_flags.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/env_flags.py) (`is_testing_env`, `get_fyers_plan`, `is_prime_plan`, `use_consolidated_dbs`, `safe_float`, `safe_int`), [session_guards.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/session_guards.py) (15s-cached `is_exchange_open_cached`, `should_persist_tick`, `is_active_derivative_session` + `reset_all()`), and `BarInterval` / `EXCHANGE_TOKENS` / `normalize_bar_interval()` in [constants.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/constants.py).
   - Migrated `historical_warehouse.py`, `websocket.py`, `fyers_tbt_manager.py`, `fyers_preopen_watchdog.py`, `option_chain_archiver.py`, `options.py`, and `discovery_policy.py` — removing ~125 lines of duplicate inline checks while preserving every existing public function name & monkeypatch target.
2. **Single Read-Only `DataHealthContract` (`GET /api/system/data-health`):**
   - Added [data_health_contract.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/data_health_contract.py) mounted on [maintenance_sync_router.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/routers/maintenance_sync_router.py) auditing 9 silent drift modes in `<0.5s` (`eod_bars`, `udiff_lake`, `tick_warehouse`, `historical_warehouse_dirs`, `fyers_auth_post_0630`, `shadow_candidates`, `oms_ledger`, `meta_label_model`, `jan2027_sensex_lot`).
3. **Wave 1 Capability Registry & Parity Lock:**
   - Added [capability_registry.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/capability_registry.py) declaring all 10 core read-only Fyers/Desk capabilities once, enforced across `agent/tools.py`, `web/routers/skills_fyers_edge.py`, `web/openclaw.py`, and `web/mcp.py` by [test_architecture_ssot_and_parity.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/tests/test_architecture_ssot_and_parity.py).
4. **Wave 2 Zero-Break Domain Barrels:**
   - Added `engine/data_ops/__init__.py` and `engine/calibration/__init__.py` re-exporting existing canonical modules cleanly without moving files or breaking monkeypatches; disabled legacy brokers remain untouched per safety rules.

---

## 11. Baseline Commit (`efa56c0`) & Wave 3 Facade Extraction (24 Dec 2026)

1. **Shift-Left Gate Fixes & Baseline Commit `efa56c0`:**
   - The full 3,994-test pre-commit Shift-Left Gate surfaced 7 failures (now fixed): replaced raw `sqlite3.connect` in `engine/data_health_contract.py` with `engine.db_pool.open_sqlite_connection`; narrowed `alert_postmortem_runner.py` mock-leak filter to string tokens so unit-test `MagicMock` alerts survive; tightened `alert_evaluator.py` non-0DTE stagnation protection to `SWING`/`POSITIONAL` or healthy `rvol >= 1.15`; updated 2 legacy test assertions (`test_eod_review_p0_fixes.py`, `test_operational_readiness_and_calibration.py`) to honor zero-fabrication `UNAVAILABLE` and the base-rate Brier skill gate.
   - Committed locally on `feat/profit-edge-calibration-and-hygiene` as **`efa56c0`** (**`3,994 passed, 2 skipped, 0 failed`** across 358 suites).
2. **Self-Healing Reaper & Evening `DataHealthContract` (`engine/tick_warehouse.py`, `engine/data_sync_scheduler.py`):**
   - `cleanup_sidecar_bloat()` now retries unlinking already-absorbed closed-date `part-*.parquet` files listed in readable `merged-*.manifest.json` before pruning manifests and `compact.lock`.
   - `data_sync_scheduler.py` Check `1c` now runs `evaluate_data_health_contract()` after each evening compaction sweep and logs any non-OK checks.
3. **Cohesive Monolith Split — `market/tbt_depth_parser.py`:**
   - Extracted pure DOM parsing, OBI-50, wall classification, and durability/spoof math from `market/fyers_tbt_manager.py` (**`3,944L → 3,495L`**, `-449L`) into [tbt_depth_parser.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/tbt_depth_parser.py) behind thin facade delegators (zero broken callers or monkeypatches).
4. **Signature-Safe `_safe_float` Deduplication:**
   - Replaced duplicate `(val, default=0.0) -> float` definitions in [smt_scanner.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/smt_scanner.py) and [fyers_screener_funnel.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/fyers_screener_funnel.py) with `from config.env_flags import safe_float as _safe_float`.

---

## 12. Wave 3 Commit (`d4553d2`) & Wave 4 Monolith Extractions (24 Dec 2026)

1. **Wave 3 Committed Locally as `d4553d2`:**
   - Passed full Shift-Left Pre-Commit Gate (`1,264 passed, 2 skipped, 0 failed` across 26 core + 77 impacted suites in `57.20s`), daemon restarted, live `GET /api/system/data-health` verified `OK 9/9`.
2. **Wave 4 Cohesive Facade Extractions (5 new pure modules `< 800L`, `~2,056L` moved out of 4 active monoliths):**
   - [flattrade_parsers.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/brokers/flattrade_parsers.py) (**285L**) extracted from [flattrade.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/brokers/flattrade.py) (`2,656L -> 2,388L`); replaced local `_num`/`_int` with `config.env_flags.safe_float`/`safe_int`.
   - [telegram_formatting.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/bot/telegram_formatting.py) (**310L**) extracted from [telegram_bot.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/bot/telegram_bot.py) (`3,527L -> 3,248L`) using explicit callbacks to keep bot registry/chat state & monkeypatches intact.
   - [alert_model_integrity.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/alert_model_integrity.py) (**645L**) & [alert_model_expiry.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/alert_model_expiry.py) (**213L**) extracted from [alert_model.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/alert_model.py) (`3,506L -> 2,616L`).
   - [alert_evaluator_drc.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/alert_evaluator_drc.py) (**661L**) extracted from [alert_evaluator.py](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/alert_evaluator.py) (`3,117L -> 2,498L`) with explicit closure callbacks and zero circular imports.






