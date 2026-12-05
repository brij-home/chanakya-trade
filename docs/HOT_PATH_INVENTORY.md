# ChanakyaTrade — Hot-Path Inventory, Reachability & Hygiene Report (Phase 1B)

**Generated:** 2026-12-05 IST  
**Branch:** `feat/phase-1b-hardening-and-hygiene`  
**Python Runtime:** Clean locked `.venv` (Python `3.13.15` + `requirements.lock`)

---

## 1. Live Hot Paths & Loop Cadences

Verified from [`web/api.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/api.py), [`engine/auto_alert_engine.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/auto_alert_engine.py), [`engine/order_lifecycle.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/order_lifecycle.py), [`market/fyers_rate_gate.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/fyers_rate_gate.py), and [`engine/kill_switch.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/kill_switch.py).

| Hot Loop / Path | Module & Symbol | Cadence / Trigger | Measured Latency / Budget | Phase 1B Hardening |
| :--- | :--- | :--- | :--- | :--- |
| **Live Quote Ticker Poller** | `market.ticker_stream.TickerStream` | `3.0s` poll (`web.api.lifespan`) | Async quote batch | Single `WS`-first mux |
| **In-Flight Trade Guardian** | `engine.auto_alert_engine._run_in_flight_guardian_loop` | `2.0s–3.0s` loop | WS-only (`ws_only=True`), **L1 eval: `25.4 µs`** | Wired to L5 WS staleness watchdog (`evaluate_l5_infra`) |
| **Index Options Fast Scanner** | `engine.auto_alert_engine._run_index_scanner_loop` | `10.0s` loop | Scoped strictly to `FNO_ONLY` (`B3`) | Focus filter enforced |
| **Universe Alert Detector SLA** | `engine.auto_alert_engine._run_loop` | `45.0s` scan SLA | Thread-pool bounded at `45.0s` | Per-detector TTL & 4-stage zero-token filter |
| **OMS Ledger Schema Check** | `engine.order_lifecycle._init_orders_db` | Every order operation (27 call sites) | **Cold: `35.12 ms` -> Warm: `53.44 µs`** | Eliminated hot-path DDL via `_INITIALIZED_ORDER_DB_PATHS` + `PRAGMA user_version = 2` |
| **Fyers Order Rate Gate** | `market.fyers_rate_gate.UnifiedFyersRateGate.acquire` | Every TX call (`place`/`modify`/`cancel`/`exit`) | **Avg `~25.5 ms` for 5 sequential ops** under bucket capacity | Enforced SEBI safe `<= 8.0 OPS` ceiling (`SEBI_SAFE_OPS_CEILING`) & `EXIT > CANCEL > MODIFY > ENTRY` heap |
| **OMS Recovery & Socket CAS** | `engine.recovery_worker.run_recovery_cycle` & `_apply_fyers_stream_order_update_core` | `5s–15s` stuck order recovery / push tick | Single `BEGIN IMMEDIATE` CAS transaction | Monotonic `is_valid_order_transition` + `WHERE order_id = ? AND status = ?` |
| **Background WAL / Memory Trim** | `web.api._cache_warmer_loop` | `60s` trim / `300s` WAL checkpoint | Non-blocking `asyncio.to_thread` | Fixed path to resolve `engine.eod_store._get_db_path()` via `open_sqlite_connection` |

---

## 2. Static Reachability & Duplicate / Dead Module Audit

Static AST scan across `460` non-script runtime Python modules (`499` total production Python files, `381,177` LOC):

- **Static AST Unreferenced Runtime Modules:** `1` (`ui/widgets/options_chain.py`, `106` LOC — interactive widget deferred for Phase 5 UI pruning).
- **Duplicate Storage Path & Legacy Cleanup Resolved in Phase 1B:**
  1. `engine/incubation_radar.py`: Fixed hardcoded `data/incubation_pipeline.db` to canonical `app_data_path("incubation_pipeline.db")` matching `engine/maintenance.py`.
  2. Removed untracked `0`-byte / `0`-row shadow operational DBs from `repo/data/` (`data/chanakya_ledger.db`, `data/telemetry.db`, `data/incubation_pipeline.db`) so `assert_single_data_root()` passes with zero shadows (`C:\Users\brije\.trading_platform`).
  3. Eliminated all `20+` raw `sqlite3.connect(...)` calls outside `engine/db_pool.py` and replaced all `15` `INSERT OR REPLACE` statements with explicit `ON CONFLICT(...) DO UPDATE SET ...`.
  4. Migrated all `14` active runtime SQLite DBs under `DATA_ROOT` cleanly to `journal_mode=wal` and `PRAGMA foreign_keys = 1`.
  5. Deferred legacy historical EOD SQLite store (`data/eod_bars.db`, `545 MB`) + dual tick/EOD store consolidation (`market/eod_store.py` & `market/tick_store.py`) to **Phase 2 (DuckDB + Parquet Migration)** per execution plan.

---

## 3. Root Clutter Removed

- Removed untracked stray `1/day/` Parquet dump folder and added `1/` to `.gitignore`.
- Removed untracked `tmp_report/junit.xml`.
- Purged stale untracked root `*.log` files (`> 300 MB` including `fyersRequests.log`, `fyersDataSocket.log`, `fyersApi.log`, `fyersTBTSocket.log`, `uvicorn.log`, `.pytest_*.log`, `.audit_*.log`).
