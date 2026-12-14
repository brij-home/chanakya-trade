# Expiry Day-2 Live `PAPER` Session Audit — Tuesday, 8 December 2026 (`09:15–15:46 IST`)

- **Audited At (IST):** `2026-12-08T15:53+05:30` (post-`15:50 IST` market close)
- **Execution Posture:** `TRADING_MODE=PAPER` (`LIVE_EXECUTION_QUALIFIED=OFF`, `ZERO_FUTURES_POLICY=ON`)
- **Primary Data / Broker:** Fyers Prime (`FYERS_PLAN=PRIME`) with Flattrade standby (`502` / `1008` token-expiry notices pre-market, ping/pong reconnects intraday)
- **Live Runtime State at Audit:** `uvicorn web.api:app` PID `19964` (restarted `15:08:30 IST`, commit `c8fc2cc`, `git_dirty=true`, `status=FRESH`)

---

## 1. `PaperShadowExecutor` Execution & `execution_tco_logs` Audit (`mode='PAPER'`)

All simulated fills persisted in `C:\Users\brije\.trading_platform\orders.db` (`execution_tco_logs` + `oms/paper_shadow_state.json`) during `2026-12-08`:

| Metric | GG4 Sleeves (`S1`–`S4`) | Non-GG4 Index Spreads (`INDEX_MICRO_SCALP` / `SMT_SWEEP`) | Stock F&O Spreads (`OPTIONS_MOMENTUM`) | Single-Leg F&O (`OPTIONS_MOMENTUM` / `ORB_BREAKOUT`) | **All `2026-12-08` `PAPER` Legs** |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Alerts / Trades Executed** | **`0`** (`0` `S1`, `0` `S2`, `0` `S3`, `0` `S4`) | `3` spreads (`BANKNIFTY` ×2, `SENSEX` ×1) | `3` spreads (`INFY`, `KALYANKJIL`, `PERSISTENT`) | `18` trades | **`24` trades** (`6` spreads + `18` single-leg) |
| **Execution Legs (`execution_tco_logs`)** | `0` | `12` (`6` entry + `6` exit) | `12` (`6` entry + `6` exit) | `36` (`18` entry + `18` exit) | **`60`** (`30` BUY + `30` SELL) |
| **Mean L2 Slippage (bps)** | — | `15.5–17.9` (index) | `23.8–63.7` (stock) | `55.15` (median `53.16`, max `136.99`) | **`43.42 bps`** (median `42.27`, p95 `94.79`) |
| **Mean Total TCO (bps)** | — | `30.2–48.2` (index) | `43.3–96.4` (stock) | `75.57` (median `72.50`, max `161.32`) | **`64.74 bps`** (median `60.67`, p95 `117.08`) |
| **Total TCO Cost (INR)** | `₹0.00` | — | — | — | **`₹8,640.96`** (`₹5,983.37` slip + `₹900.00` brok + `₹1,757.59` stat) |

- **Rejected / Aborted Shadow Legs:** `0` broker-rejected rows in `execution_tco_logs` for `2026-12-08` (`orders_ledger` had `0` rows created today; `paper_shadow_state.json` ended with `open_positions: {}`).
- **Exit Attribution (`30` Exit Legs across `24` Alerts):** `9` alerts (`15` exit legs: `5` spreads + `4` single-legs) exited cleanly at `15:30:41–15:30:45 IST` (`10:00:41–10:00:45 UTC`) via `INTRADAY_SQUAREOFF`, `7` via `SL_HIT`, `6` (`4` single + `1` spread) via `INVALIDATED`, and `2` via `T2_ACHIEVED`.
- **Parity Breach vs `graduation_gate.py` Thresholds:** Aggregate `avg_slippage_bps = 43.42` (`> 25.0`) and `avg_total_tco_bps = 64.74` (`> 45.0`), driven primarily by illiquid stock option single-legs (`46–137 bps`, e.g., `MANAPPURAM` `136.99 bps`, `VBL` `69.44 bps`, `POLYCAB` `65.78 bps`, `PIIND` `59.06 bps`). This tripped `cusum_drift` **`GLOBAL` `execution_slippage_drag` -> `ALARM_THROTTLED`** (`s_pos = 324.25 > h = 4.5`, `sample_count = 60`). In contrast, `BANKNIFTY` and `SENSEX` spreads experienced `9.76–17.85 bps` slippage (`30.15–48.17 bps` total TCO), confirming why strict index-only spread focus is essential.

---

## 2. CAS 2.0 Expiry Split, SQLite Concurrency & Runtime Health

- **Expiring vs Non-Expiring `15:30` / `15:45 IST` Split:**
  - Expiring `NIFTY` Dec 8 contracts (`NIFTY26D08*`) were cleanly gated at the `15:30:00 IST` cutoff (`telemetry/events.jsonl`: `2026-12-08T10:12:06Z` = `15:42:06 IST`, `[OptionResolver] Holding NSE:NIFTY26D0825900CE: ... EXPIRED_OR_PAST_CUTOFF: expiry=2026-12-08, cutoff=15:30:00`).
  - All open `PAPER` shadow positions squared off cleanly by `15:30:45 IST` (`open_positions: {}`).
  - Non-expiring F&O / index streams (`Nifty 50`, `Nifty Bank`, `Nifty Fin`, `Nifty Next 50`, `NIFTY MID SELECT`, `SENSEX`, `BANKEX`) ticked uninterrupted in `market_data.db` (`raw_market_ticks`) through `15:44:10 IST` (`10:14:10 UTC`), `INDIAVIX` through `15:49:14 IST`, and Fyers `/options-chain-v3` + `/history` continued `200 OK` through `15:52 IST`.
- **SQLite Concurrency:** **`0`** `database is locked` or SQLite `OperationalError` events across all `571` market-hours telemetry events in `telemetry/events.jsonl`.
- **Memory Pressure (`process_rss_mb`) — CRITICAL DISCREPANCY:**
  - `/api/system/telemetry-red` at `15:51:38 IST` (`uptime_seconds = 2,577s` after `15:08:30 IST` restart) reported **`process_rss_mb = 5,491.54 MB`**, `system_ram_pct = 88.0%`, `system_available_mb = 2,771.5 MB`, **`pressure_level = CRITICAL`** (`high_pressure_warning = true`, near `6,070 MB` warn limit). RSS was **not** stably bounded low across multi-hour runtime and requires leak/cache-retention follow-up.
- **RED Telemetry (`15:51:38 IST` snapshot):** `overall_status = HEALTHY`, `ws_dispatch_queue` depth `0`, `ws_depth_queue` depth `1` (`0.03 ms` age), `market_event_bus` depth `0`, `quote_fetch` `p95 = 0.491 ms` (`100%` avail), **`options_chain` `p95 = 24,161 ms` / `p99 = 54,574 ms`** (`slo_p95_target = 6,000 ms`, `slo_p99_target = 10,000 ms`, latency breach despite `100%` availability).

---

## 3. Live-vs-Backtest Discrepancies & Root Causes Flagged

1. **Zero `GG4` (`S1`/`S2`/`S3`/`S4`) Live Executions Today (`0/24`):**
   - **Morning (`09:15–11:20 IST`):** Server booted on stale pre-`c168872`/`c8fc2cc` bytecode (`68` `CODE_STALE` events logged across `13` restarts between `08:56` and `15:08 IST`). During the `10:15–10:35 IST` `S3`/`S4` window, `initial_balance` threw `DataFrame truthiness is ambiguous` errors, `15–19` detectors stalled (`45.0s` timeout / `298–353s` scan cycles), and afternoon session remained range-bound (`NIFTY +0.05%` at `25,935.35`, `BANKNIFTY -0.17%`, `SENSEX -0.08%`, `VIX 14.42`, `NEUTRAL` posture).
   - **Post-Market Uncommitted Hotfixes (`feat/phase-f-integrated-cas-desk`):** Evening engineering patches (`coerce_chain_records`, `verify_spread_l2_quotes`, `spot_trail_bars >= 3`, `buy_wings_l2_clean`, and `DataFrame` truthiness fixes) were still uncommitted on disk at close.
2. **Unsafe Spread Unwind Ordering Observed Live:**
   - All `6` `BULL_CALL_SPREAD` exits in `execution_tco_logs` unwound **`L1` (`SELL` long leg) BEFORE `L2` (`BUY` short leg)** (`e.g. BSE:SENSEX26D1084400CE SELL @ 10:00:41.200Z -> BSE:SENSEX26D1084600CE BUY @ 10:00:41.296Z`), momentarily exposing an uncovered short leg. Fixed in Phase H (**SHORT-legs-first** unwind).
3. **`EOD Report` vs `chanakya_ledger.db` Mismatch:**
   - `eod_2026-12-08.json` reported `total_alerts = 0` because `auto_alerts.json` stopped updating after `2026-12-03` (`71` items) and the `15:08 IST` process restart cleared in-memory alerts, whereas `chanakya_ledger.db` persisted **`45` alerts** (`33` `OPTIONS_MOMENTUM`, `3` `INDEX_MICRO_SCALP`, `2` `ORB_BREAKOUT`, `2` `LEVEL_ARMED_TRIGGER`, `2` `SMT_SWEEP`, `1` `INDEX_CALL_SETUP`, `1` `SQUEEZE_BREAKOUT`, `1` `GAMMA_BLAST`).
4. **Slow Scan Cycles (`186–353s`) & `options_chain` Tail Latency (`p99 = 54.6s`):**
   - Even after `c8fc2cc`, `AutoAlertEngine` logged `Slow scan cycle` (`186.1–353.7s > 25.0s`) and `7–12` stalled detectors around `15:26–15:38 IST`, plus `Data Integrity Veto` (`Option Coord` / `Inverted Stop`) on `NIFTY 0DTE_GAMMA_UNPIN_SQUEEZE` and `Flattrade` `GetQuotes`/`SearchScrip` rate-gate timeouts.
