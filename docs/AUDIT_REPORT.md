# `chanakya-trade` — Phase 0 Deep Codebase Forensics & Architecture Audit Report

**Audit Date:** 2026-12-05 IST  
**Baseline:** `AGENTS.md` (updated 2026-12-02), [`docs/SAFETY_CONTRACTS.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/docs/SAFETY_CONTRACTS.md), [`docs/FNO_DESK_ROADMAP.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/docs/FNO_DESK_ROADMAP.md), [`docs/ENGINEERING_ROADMAP_2027.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/docs/ENGINEERING_ROADMAP_2027.md)  
**Scope:** Full read-only forensic inspection across Python backend (`497` files, `378,304` LOC), test suite (`620` `.py` files, `193,073` LOC), Electron/React/Vite UI (`236` JS/TS files in [`macos-app/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/macos-app), `133,083` LOC; `28` JS/TS files in [`web/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web), `57,488` LOC), CI workflows, SQLite databases, and Parquet stores. **Zero production files modified in Phase 0.**

> [!IMPORTANT]
> **Verified Baseline Checks Run During Audit:**  
> `python -m pytest tests/test_verified_market_safety.py tests/test_system_invariants_guard.py tests/test_alert_identity_invariants.py -q` -> **48 passed in 14.26s** (Python `3.13.15`).  
> Full CI fast suite (`tests/`) was not re-run in Phase 0; historical partial run status is recorded in [`docs/FNO_DESK_ROADMAP.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/docs/FNO_DESK_ROADMAP.md).

---

## 1. Executive Reality Check

`chanakya-trade` is **not** a greenfield prototype—it already contains substantial institutional safety, schedule, OMS, and Parquet engineering built during Oct–Nov 2026:
- **Already Strong:** [`market/rule_schedule.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/rule_schedule.py) encodes effective-dated Dec 7, 2026 CAS (`15:30–15:40`), F&O `15:45` close vs `15:30` expiring index close, Feb 8, 2027 Phase 2 CAS order transition, NSE Tuesday / BSE Thursday expiries, and Apr 2026 STT rates ([`engine/charges.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/charges.py)); [`engine/order_lifecycle.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/order_lifecycle.py) implements preview-hash confirmation, random idempotency keys, `UNKNOWN_FREEZE`, `OrderSocket` reconciliation, fill-driven protection, and `LIVE_EXECUTION_QUALIFIED=1` gating; [`agent/tools.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/tools.py) exposes **zero** direct broker mutation tools (read-only audit + preflight only).
- **Critical Reality Gaps:** Live `modify_order_intent()` crashes with `TypeError`/wrong attribute check; multi-leg spread unwind drops BUY hedges while leaving short legs naked; `SESSION_FOCUS_MODE` defaults to `"FNO_PRIORITY"` in [`config/constants.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/constants.py#L86) despite `FNO_ONLY` policy docs; SEBI April 2026 `-200` App ID & Egress Static IP verification are missing; global `<= 8 OPS` prioritized action throttling (`EXIT > CANCEL > MODIFY > ENTRY`) is absent; backtesting defaults to same-bar close lookahead (`execute_on_next_bar=False`) with omitted/distorted transaction costs; `123` files exceed `800` lines (`auto_alert_engine.py` alone is `24,979` lines); and proposed `duckdb`, `polars`, `lightgbm`, `xgboost`, and `hmmlearn` are **not installed**.

---

## 2. Current Architecture Map

### 2.1 Repository Structure & Size Inventory

| Directory / Path | Purpose | Files / Size Observed | Health & Key Findings |
| :--- | :--- | :--- | :--- |
| [`config/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config) | Constants, paths, discovery scope, keychain credentials | `8` `.py` (`1,925` LOC) | Clean, compact; `SESSION_FOCUS_MODE` mismatch at line 86 |
| [`market/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market) | Rule schedules, WS L1/Ch12/TBT/OrderSocket, rate gate, deployment matrix | `64` `.py` (`43,949` LOC) | Strong `rule_schedule.py` & `fyers_rate_gate.py`; `fyers_tbt_manager.py` bloated (`4,426` LOC) |
| [`brokers/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/brokers) | Unified broker abstraction + Fyers Prime / Flattrade / Zerodha / AngelOne / Mock | `17` `.py` (`17,280` LOC) | `fyers.py` monolith (`6,045` LOC); expired F&O adapter present; `-100` App ID fallback & tag truncation |
| [`engine/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine) | OMS, pretrade, risk, charges, detectors, replay, backtests, storage, DB pools | `239` `.py` (`207,919` LOC) | Heavily overloaded package; `auto_alert_engine.py` (`24,979` LOC), duplicate `eod_store` / storage paths |
| [`analysis/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis) | Regime governor, SMC, OBI/VPIN, forensics, RRG, ML analyst | `60` `.py` (`35,646` LOC) | Solid quant primitives; `ml_analyst.py` lacks purged CV gap |
| [`agent/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent) | Multi-agent funnel, debates, personas, DAG orchestrator, LLM routing | `24` `.py` (`18,072` LOC) | Strict read-only tool separation verified; `core.py` monolith (`4,318` LOC) |
| [`web/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web) | FastAPI sidecar (`:8765`), auth/CSRF, SSE event bus, MCP server, web bundle | `18` `.py` (`23,761` LOC), `28` JS/TS (`57,488` LOC) | `/api/mode` & `/api/reconciliation` honest; `api.py` (`6,298` LOC) & `skills.py` (`7,707` LOC) |
| [`bot/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/bot) | Telegram dispatcher (`wait=True`, `Retry-After`) & setup templates | `10` `.py` (`15,625` LOC) | `alert_templates.py` (`9,535` LOC) & `telegram_bot.py` (`5,122` LOC) |
| [`app/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/app) & [`ui/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/ui) | CLI/REPL + IPv4 `getaddrinfo` pin + Textual TUI | `9` + `8` `.py` (`6,037` + `928` LOC) | Keeps SEBI IPv4 network pin intact in `app/main.py` |
| [`macos-app/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/macos-app) | Electron 44.3 / React 18.3 / Zustand 5 / Lightweight Charts 5.2 UI | `236` JS/TS (`133,083` LOC) | ModeBanner & OrderTicketModal server-truthful; `AlertsView.jsx` (`4,182` LOC) |
| [`tests/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/tests) | Contract, safety, invariant, lifecycle, & unit tests | `620` `.py` (`193,073` LOC) | Strong AST/safety invariant guards |
| [`scripts/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/scripts), [`skills/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/skills), [`docs/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/docs) | Admin remediation scripts, drop-in skill (`1` `.py`), architecture docs | `39` + `1` + `1` `.py` | Root also holds stray dirs (`1/day/`, `tmp_report/`, `scratch/`, `tools/`, `specs/`) & ~20 root `.log` files |

### 2.2 End-to-End Runtime Data & Execution Flow

```mermaid
flowchart TD
    FY_WS["Fyers DataSocket + Ch12 + TBT (<=5 WS via arbiter)"] --> WS_Q["Bounded Queues (_dispatch_queue 32768 / _depth_queue 16384)"]
    FY_REST["Fyers Prime REST (Data Rate Gate 8/s, 480k/d) + NSE/BSE Feeds"] --> SYNC["DataSyncScheduler + EOD / Option Chain / F&O Ban"]
    WS_Q --> MM["MarketMatrix RAM + RingBuffer + Parquet Warehouse"]
    WS_Q --> TS["market/tick_store.py (SQLite) & engine/tick_warehouse.py (Parquet)"]
    SYNC --> EOD_DB["eod_bars.db (WAL) + market_data.db + Warehouse Parquet"]
    MM --> DET["AutoAlertEngine (45s loop + 10s Index + 2s Guardian)"]
    EOD_DB --> DET
    DET --> SCR["4-Stage Pre-LLM Gate + Scrutiny + MetaLabeler / RegimeGovernor"]
    SCR --> LEDGER_A["AutoAlert Repository (chanakya_ledger.db) -> SSE & Telegram"]
    SCR --> AGENT["agent/ Multi-Agent Advisory (Read-Only Tools, Zero Direct Orders)"]
    UI["Electron / Web UI -> OrderTicketModal (preview_hash + UUID key)"] --> OMS["engine/order_lifecycle.py"]
    OMS --> QUAL["Mode + LIVE_EXECUTION_QUALIFIED=1 + Deployment Qualification"]
    QUAL --> PRE["engine/pretrade.py (12+ Gates) + risk_limits + kill_switch"]
    PRE --> BRK["brokers/fyers.py (place_order) -> Fyers Prime REST"]
    FY_ORD["Fyers OrderSocket (order_ws)"] -->|"Order / Trade Stream"| OMS
    REC["engine/recovery_worker.py + reconciliation.py"] -->|"Poll & Diff"| OMS
```

### 2.3 Concurrency Model & Event Loop Architecture

- **Process Topology:** FastAPI/Uvicorn sidecar (`:8765`) expands the default `asyncio` ThreadPoolExecutor (`8–16` workers, `chanakya-bg`) inside [`web/api.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/api.py#L369-L378) and binds Windows Proactor disconnect suppression.
- **Background Worker Threads:** [`market/websocket.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/websocket.py) runs WebSocket reader + bounded queues (`_dispatch_queue` `32768`, `_depth_queue` `16384`); [`market/fyers_tbt_manager.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/fyers_tbt_manager.py) coordinates multi-worker TBT sockets (`5` symbols/worker capped within the global `5` WS limit in [`market/fyers_ws_arbiter.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/fyers_ws_arbiter.py)); [`engine/auto_alert_engine.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/auto_alert_engine.py) runs the main `45s` scan loop alongside index fast-scan and in-flight guardian loops; [`engine/data_sync_scheduler.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/data_sync_scheduler.py) and `recovery_worker.py` run background maintenance.
- **Persistence & Locking:** [`engine/db_pool.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/db_pool.py) implements bounded LIFO `SQLiteConnectionPool` (`WAL`, `synchronous=NORMAL`, `busy_timeout`, `auto_vacuum=INCREMENTAL`, `journal_size_limit=64MB`, and schema migrations), **but** 20 raw `sqlite3.connect()` call sites and most legacy DBs still bypass it.

### 2.4 Dependencies, Runtimes & On-Disk Data Inventory

- **Python Runtime Skew:** System Python `3.13.15` has `fyers_apiv3==3.3.0`, `pyarrow==26.0.0`, `pandas==3.1.0`, `numpy==2.5.4`, `scipy==1.18.1`, `scikit-learn==1.9.1`, `fastapi==0.162.0`, `uvicorn==0.54.0`, `pydantic==2.14.2`, `pytest==9.2.0`, `httpx==0.28.1`, `python-telegram-bot==22.8`, `keyring`, `ruff`. By contrast, `.venv\Scripts\python.exe` (`Python 3.12.14`) resolves to an isolated Codex runtime cache without `pip` or workspace deps.
- **Missing Target Stack Packages:** `duckdb`, `polars`, `lightgbm`, `xgboost`, `hmmlearn`, and `statsmodels` are **not installed** in the active Python environment.
- **Frontend Stack ([`macos-app/package.json`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/macos-app/package.json)):** `react@18.3.1`, `zustand@5.0.15`, `lightweight-charts@5.2.1`, `electron@44.3.0`, `electron-vite@5.0.0`, `typescript@5.9.3`, `vitest@5.0.0`, `@biomejs/biome@2.5.13`.
- **Two Split Data Roots Observed on Disk:**
  - Repo `data\`: `eod_bars.db` (`520.39 MB`, `wal`, `uv=0`), `incubation_pipeline.db` (`0.02 MB`, `wal`, `uv=0`), `chanakya_ledger.db` & `telemetry.db` (`0.0 MB`, `delete`, `uv=0`), plus Parquet `data\warehouse\date=YYYYMMDD\...` (up to `date=20261205`) and orphan root dir `1\day\<SYMBOL>\*.parquet` (`10` files).
  - User Home `C:\Users\brije\.trading_platform\`: `17` SQLite files including `market_data.db` (`233.12 MB`, `wal`, `uv=0`), `instrument_master.db` (`39.68 MB`, `wal`, `uv=0`), `chanakya_ledger.db` (`13.26 MB`, `wal`, `uv=1`), `orders.db` (`0.11 MB`, `wal`, `uv=0`), `risk_limits.db` (`0.02 MB`, `wal`, `uv=0`), while **7 DBs remain in rollback `journal_mode=delete`** (`iv_history.db`, `users.db`, `memory\trade_episodes.db`, `persona_track_records.db`, `eod_prices.db`, `telemetry.db`, `trading_platform.db`), and 15/17 sit at `user_version=0`.

---

## 3. Forensic Audit: Critical Issues, SEBI 2026 Gaps & Silent Bugs

| ID | Sev | Area | Location | Concrete Defect & Financial / Compliance Impact |
| :--- | :--- | :--- | :--- | :--- |
| **B1** | **P0** | Live OMS Modification | [`engine/order_lifecycle.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/order_lifecycle.py#L3216-L3232), [`engine/pretrade.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/pretrade.py#L123-L1470) | `modify_order_intent()` passes unknown kwarg `mode="EXECUTE"` to `validate_pretrade()` (raises `TypeError` at runtime!) and reads `pre_res.passed` instead of `pre_res.is_eligible`. Live order modifications fail unconditionally. |
| **B2** | **P0** | Multi-Leg Execution | [`engine/multi_leg_executor.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/multi_leg_executor.py#L366-L388) | On a 4-leg Iron Condor (`2` `sell_legs`), if Short Leg 1 fills and Short Leg 2 fails/times out, `_unwind_filled_hedges(buy_legs, ...)` liquidates the protective BUY hedges and leaves Short Leg 1 as a **naked unhedged short**; also treats resting `"OPEN"` limit legs as failed without cancelling first. |
| **B3** | **P0** | Discovery Scope Policy | [`config/constants.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/constants.py#L86), [`config/discovery_policy.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/discovery_policy.py#L81-L90) | `SESSION_FOCUS_MODE` defaults to `"FNO_PRIORITY"` when env/config is unset, overriding the `FNO_ONLY` baseline documented in `AGENTS.md` and `docs/SAFETY_CONTRACTS.md`. |
| **B4** | **P0** | SEBI Static IP & `-200` App ID | [`brokers/fyers.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/brokers/fyers.py#L1218) | Missing pre-market **Egress Public Static IP** verification against whitelisted IP prior to arming `LIVE`. Also defaults bare App ID to `f"{app_id}-100"` rather than validating mandatory `-200` registered algo suffix; copy-pasted duplicate reload block exists at [`brokers/fyers.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/brokers/fyers.py#L1815-L1850). |
| **B5** | **P0** | Fyers Tick / Tag / Recovery Match | [`brokers/fyers.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/brokers/fyers.py#L3549-L3637), [`engine/recovery_worker.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/recovery_worker.py#L159) | `place_order()` uses default `tick_size=0.05` (violates `₹0.01` sub-`₹250` NSE tick), truncates 20-char `LIVE<16hex>` `orderTag` to `16` chars (`[:16]`) breaking `order_id in by_tag` recovery, and auth-retry orderbook check matches purely by `(symbol, qty, side)` without checking `orderTag` (false-match hazard). |
| **B6** | **P0** | Recovery Race (TOCTOU) | [`engine/recovery_worker.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/recovery_worker.py) | `run_recovery_cycle()` reads stuck orders, performs blocking REST lookup, then overwrites `orders_ledger` without optimistic `WHERE status = ?` locking against concurrent `OrderSocket` callbacks in [`market/fyers_order_stream.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/fyers_order_stream.py). |
| **B7** | **P0** | Backtest Lookahead & Zero Fees | [`engine/backtest.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/backtest.py#L979-L1141) | `Backtester.__init__` defaults `execute_on_next_bar: bool = False`, filling bar `i` signals at bar `i` close (classic lookahead), and neither `Backtester.run` nor `MultiBacktester.run` deducts statutory charges or realistic MPP/spread slippage. |
| **B8** | **P0** | Vectorized Cost & Date Distortion | [`engine/backtest_vectorized.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/backtest_vectorized.py#L234-L267) | Computes charges with hardcoded `quantity=1` (causing `₹20` per-unit flat fee = 20%+ brokerage inflation on options) and `trade_date=None` (applying post-Apr 2026 STT to all historical windows), while `trade_rets` vs `strategy_returns` (`position.shift(1)`) misalign entry fills. |
| **B9** | **P1** | 10 OPS Priority Queue & MPP | [`market/fyers_rate_gate.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/fyers_rate_gate.py), [`engine/smart_order_router.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/smart_order_router.py#L174-L176) | Rate gate puts all orders in a flat `ORDER=0` tier without strict SEBI `<= 8 OPS` cross-action `EXIT > CANCEL > MODIFY > ENTRY` arbitration; SOR `round_to_tick` returns `0.05` on both branches (`>=250` and `<250`); no automated marketable-limit / MPP slippage chase loop. |
| **B10** | **P1** | Hardcoded Timings & Pre-CAS Drift | [`engine/quality_gate.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/quality_gate.py#L123-L137), [`engine/smart_order_router.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/smart_order_router.py#L47), [`engine/pretrade.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/pretrade.py#L275-L279) | AST scan isolated **25** executable non-docstring `15:15`/`15:30` literals outside `rule_schedule.py` (plus ~89 docstrings). SOR volume curve cuts off at `15:30` (missing post-Dec 7 `15:30–15:45` F&O tail); `pretrade.py` hardcodes MCX `23:30` close; Feb 8, 2027 CAS order transition state is not yet modeled in OMS. |
| **B11** | **P1** | Statistical & Feature Integrity | [`engine/pairs.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/pairs.py#L149-L182), [`engine/feature_bus.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/feature_bus.py#L328-L341), [`engine/strategy.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/strategy.py#L187-L344) | `pairs.py` uses full-sample static OLS beta & spread mean/std with zero ADF/Johansen cointegration test; `feature_bus.py` uses `.bfill()` on intraday VWAP & ATR (backfills early zero-volume bars from later bars); `strategy.py` still estimates OTM premiums (`0.45x`/`0.55x`/`0.30x` ATM) and `~10%` margin heuristics. |
| **B12** | **P1** | SQLite Hot-Path DDL & Fragmentation | [`engine/order_lifecycle.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/order_lifecycle.py), [`engine/db_pool.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/db_pool.py) | `_init_orders_db()` executes `CREATE TABLE` / `PRAGMA table_info` / `CREATE INDEX` on hot paths (`_record_order_event`, `preview_order_intent`) with `uv=0` and zero FKs; `FYERS_PLAN` defaults to `"STANDARD"` (`₹20`) at lines `976, 2114` instead of `"PRIME"` (`₹15`); **20** raw `sqlite3.connect` & **15** `INSERT OR REPLACE` uses remain; **7** `~/.trading_platform/*.db` files still run `journal_mode=delete`. |
| **B13** | **P1** | Historical Warehouse Gaps | [`engine/historical_warehouse.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/historical_warehouse.py), [`market/tick_store.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/tick_store.py), [`engine/eod_store.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/eod_store.py) | Missing separate `official_close` vs `expiry_settlement_price` columns (needed Dec 7, 2026 CAS vs `15:00–15:30` F&O VWAP) and `exchange/instrument/year/month` expired F&O + historical Greeks partitioning; competing EOD (`market/` vs `engine/`) and tick (`tick_store.py` SQLite vs `tick_warehouse.py` Parquet) paths + stray `1/day/` Parquet folder. |
| **B14** | **P1** | Kill Switch & Anti-Tilt Limits | [`engine/risk_limits.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/risk_limits.py#L358-L370), [`engine/kill_switch.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/kill_switch.py) | `risk_limits.py` permits `allow_override=True` soft bypass; lacks an automated intraday high-water **profit-lock trailing MTM stop** and deterministic per-strategy/daily drawdown auto-flatten tripwire wired directly to real-time portfolio MTM. |
| **B15** | **P2** | Async Loop, Code Hygiene & Monoliths | [`web/api.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/api.py#L3932-L5088), [`web/skills.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/skills.py#L286-L1258), [`web/routers/orders_api.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/routers/orders_api.py#L346-L349) | **4** blocking `async def` FastAPI routes omit `asyncio.to_thread`; `orders_api.py` has duplicate `except RuntimeError`;WS callbacks in `fyers_order_stream.py` call synchronous `publish_sync`; **123** files exceed `800` lines (`auto_alert_engine.py` `24,979`, `alert_templates.py` `9,535`, `skills.py` `7,707`, `alert_scrutiny.py` `6,993`, `api.py` `6,298`, `fyers.py` `6,045`). |

---

## 4. Keep / Upgrade / Replace / Add Decision Matrix (Essential vs Deferred)

To protect `618` test files and avoid parallel "split-brain" engines, **all Phase 1–6 upgrades should preserve canonical public module imports via facade re-exports** while splitting monoliths internally.

| Component / Proposal | Action | Scope Priority | Rationale & Technical Prescription |
| :--- | :--- | :--- | :--- |
| [`market/rule_schedule.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/rule_schedule.py), [`market/calendar.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/calendar.py), [`engine/charges.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/charges.py) | **KEEP + EXTEND** | **Essential Now (Phase 1)** | Authoritative 2026 schedule & STT already built; purge remaining **25** executable `15:15/15:30` literals in `quality_gate.py`, `smart_order_router.py`, `instruments.py`, `auto_alert_engine.py`, `pretrade.py`. |
| **SEBI Preflight & Algo Guard** (Static IP, `-200` App ID, 2FA, `offlineOrder=False`, Freeze Slicing, MPP Limit-Chase) | **UPGRADE EXISTING** | **Essential Now (Phase 1)** | Build/wire `engine/compliance.py` + [`market/fyers_rate_gate.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/fyers_rate_gate.py) (add strict `<= 8 OPS` with `EXIT > CANCEL > MODIFY > ENTRY` heap ordering) into [`engine/preflight.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/preflight.py) & [`brokers/fyers.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/brokers/fyers.py); fix B1, B2, B4, B5 immediately. Avoid creating unbridged `core/`. |
| [`engine/db_pool.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/db_pool.py), [`engine/order_lifecycle.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/order_lifecycle.py), [`engine/recovery_worker.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/recovery_worker.py) | **UPGRADE** | **Essential Now (Phase 1)** | Enforce WAL + `user_version` migrations across all `17` runtime DBs; move `_init_orders_db` out of hot paths; add optimistic `WHERE status=?` CAS updates in recovery; track normalized `daily_mtm_snapshots`, `risk_breaches`, `reconciliation_logs`; split `order_lifecycle.py` (`5,426` LOC) into subpackage with re-export shim. |
| [`engine/historical_warehouse.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/historical_warehouse.py), [`engine/tick_warehouse.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/tick_warehouse.py), [`engine/storage/parquet_query.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/storage/parquet_query.py) | **UPGRADE + UNIFY** | **Essential Now (Phase 2)** | Install `duckdb` & `polars`; deprecate `market/eod_store.py` (`1` importer) & SQLite raw tick bloat (`market/tick_store.py`) in favor of single Parquet warehouse partitioned `exchange/instrument/year/month`; add `official_close` vs `expiry_settlement_price` + expired F&O/Greeks store + clean `1/day/` leak. |
| Unified Producer-Consumer Event Bus + Replay Parity | **UPGRADE** | **Essential Now (Phase 2)** | Decouple `DataSocket`/`OrderSocket`/`TBT` non-blocking queues from indicator computation so [`engine/options_replay.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/options_replay.py) & live execution consume identical `BarEvent`/`TickEvent`/`DepthEvent`/`OptionChainEvent`/`OrderUpdateEvent` schemas. |
| [`engine/backtest.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/backtest.py), [`engine/backtest_vectorized.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/backtest_vectorized.py), [`engine/pairs.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/pairs.py) | **REPLACE CORE / FIX BIAS** | **Essential Now (Phases 2–3)** | Flip default `execute_on_next_bar=True`; embed date-aware `charges.py` (`Fyers Prime ₹15` + STT + slippage); add purged walk-forward splits (`ml_analyst.py`), rolling Kalman/OU + Engle-Granger cointegration (`pairs.py`), remove synthetic OTM heuristics (`strategy.py`), fix `.bfill()` (`feature_bus.py`). |
| Multi-Sleeve Alpha Factory (HMM Regime, VRP, Dispersion/Intraday Mom) | **ADD MODULARLY** | **Staged (Phase 3)** | Install `hmmlearn`/`lightgbm`; add HMM + breadth regime on top of [`analysis/regime_governor.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/regime_governor.py). **Note conflict:** Sleeve A Index Futures requires relaxing `ZERO_FUTURES_POLICY` in [`market/deployment_qualification.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/deployment_qualification.py) or adapting Sleeve A to Index Options/Synthetic Futures until futures qualification is signed off. |
| Deterministic Risk & Dynamic MTM Trailing Profit Lock | **UPGRADE / ADD** | **Essential Now (Phase 4)** | Add real-time hard MTM drawdown cap & trailing profit lock triggering `emergency_flatten_all_positions`; keep [`engine/meta_labeler.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/meta_labeler.py) Fractional Kelly & [`engine/margin_engine.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/margin_engine.py) SEBI expiry ELM sentinel; wire hard non-overridable portfolio caps ahead of soft behavioral nudges. |
| [`agent/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent) Advisory Layer, MCP & AI Agents | **KEEP + DEFER EXPANSION** | **Partially Deferred (Phase 5)** | Preserve read-only [`agent/tools.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/tools.py) & deterministic pre-LLM filter; **defer** multi-agent prompt proliferation, new LLM providers, or FYERS MCP expansion until P0/P1 determinism, DuckDB lake, and Phase 1–4 risk rails pass held-out validation. |
| Monolith UI / Bot Decomposition (`auto_alert_engine.py` 24.9k LOC, `alert_templates.py` 9.5k LOC, `AlertsView.jsx` 4.1k LOC) & Root Cleanup | **STRANGLER REFACTOR** | **Iterative (Phases 1–6)** | Extract subpackages incrementally with re-exports (`engine/alerts/`, `brokers/fyers/`, `engine/oms/`, `web/routes/`) and archive root log/artifact clutter (`1/`, root `*.log`). |

---

## 5. Proposed Target Folder Structure & Migration Plan

To preserve git history (`git mv`), CI workflows ([`.github/workflows/ci.yml`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.github/workflows/ci.yml), [`verified-market-safety.yml`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.github/workflows/verified-market-safety.yml)), and `618` test files without breaking imports, keep the established top-level packages and refactor oversized files using the **Strangler Package + Re-export Facade** pattern:

```text
chanakya-trade/
├── config/                     # constants.py (fix FNO_ONLY default), discovery_policy.py, paths.py, credentials.py
├── market/
│   ├── rule_schedule.py        # Authoritative SEBI 2026/2027 timings, CAS, expiries
│   ├── calendar.py             # NSE/BSE holidays + MCX cutoffs delegating to rule_schedule
│   ├── compliance.py           # [NEW/Phase 1] Static IP egress verifier, -200 App ID & 2FA readiness, <=8 OPS priority gate
│   ├── fyers_rate_gate.py      # Split DATA/TX + prioritized EXIT>CANCEL>MODIFY>ENTRY token bucket
│   ├── fyers_ws_arbiter.py     # Global <=5 WS quota + auto-reconnect supervisor
│   ├── event_bus.py            # [NEW/Phase 2] Typed non-blocking Tick/Depth/Bar/OptionChain/OrderUpdate queues
│   └── websocket.py            # Producer-only L1 + Depth push into event_bus
├── brokers/
│   └── fyers/                  # Split brokers/fyers.py (6,045 LOC) via git mv + brokers/fyers.py shim:
│       ├── auth.py             # Daily 2FA / 06:30 IST expiry / -200 validation
│       ├── execution.py        # Sub-₹250 0.01 tick rounding, full orderTag, tag-matched retry, MPP limit-chase
│       ├── market_data.py      # Quotes, depth, screener config
│       └── historical.py       # 7y intraday + expired F&O + historical Greeks adapter
├── storage/                    # Unify runtime SQLite + Parquet lake (thin shims retained in engine/)
│   ├── state_db.py             # Hardened SQLite WAL + user_version migrations for orders/positions/mtm/risk_breaches
│   ├── market_lake.py          # DuckDB + Polars partitioned Parquet (exchange/instrument/year/month, official_close vs expiry_settlement_price)
│   └── cleanup/                # Deprecate market/eod_store.py & migrate raw sqlite3.connect callers -> db_pool
├── engine/
│   ├── oms/                    # Split order_lifecycle.py (5,426 LOC) + fix modify_order_intent & multi_leg_executor
│   ├── pretrade.py             # Effective-dated gates + inside-spread check
│   ├── kill_switch.py          # Hard daily loss + high-water trailing MTM profit lock + flatten trigger
│   ├── recovery_worker.py      # Optimistic CAS updates against OrderSocket stream
│   ├── backtest/               # Fixed execute_on_next_bar=True, full Fyers Prime costs, replay-parity engine
│   └── alerts/                 # Incremental split of auto_alert_engine.py (24,979 LOC)
├── alpha/                      # [Phase 3] Additive modular sleeves (regime_hmm.py, vrp.py, dispersion.py, pairs_kalman.py)
├── analysis/, agent/, web/, bot/, macos-app/, scripts/, tests/
└── docs/                       # AUDIT_REPORT.md, SAFETY_CONTRACTS.md, FNO_DESK_ROADMAP.md
```

### Backward-Compatible Migration Sequence (Phases 1 → 6 Gate)
1. **Phase 0 -> 1 Approval:** Sign off on [`docs/AUDIT_REPORT.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/docs/AUDIT_REPORT.md) and confirm two policy questions: (a) keep `ZERO_FUTURES_POLICY` (`OPTIONS` only) or qualify Index Futures for Sleeve A trend-following, and (b) confirm approval to add `duckdb`, `polars`, `hmmlearn`, `lightgbm` to `pyproject.toml` / Python `3.13`.
2. **Phase 1 (Compliance, Calendar & OMS Correctness):** Fix P0 bugs **B1–B6** and **B9/B10/B12/B14**, add Static IP / `-200` / 2FA morning readiness check + `<= 8 OPS` prioritized bucket, unify SQLite `user_version` migrations across all `17` DBs, and preserve `tests/test_verified_market_safety.py`.
3. **Phase 2 (Unified Lake & Replay-Live Event Bus):** Install `duckdb`/`polars`, consolidate `data/warehouse` & `~/.trading_platform`, enforce `official_close` vs `expiry_settlement_price`, build `event_bus.py` replay parity, fix backtest lookahead & cost bugs (**B7–B8**), and backfill Fyers Prime 7-year expired F&O + Greeks.
4. **Phases 3–6:** Modularize `alpha/`, harden portfolio/MTM kill switches (**B14**), optimize MPP execution & TCO attribution, wrap read-only diagnostics in `agent/`, and carve monoliths cleanly via `git mv` + compatibility shims.


---

## 6. Phase 0.5 Tuning Addendum & Exact CI Baseline (2026-12-05 IST)

### 6.1 Locked Policy & Architecture Decisions
- **`ZERO_FUTURES_POLICY`:** `KEEP` through Phases 1–2 (`NFO:FUT`/`BFO:FUT` stay blocked in [`market/deployment_qualification.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/deployment_qualification.py)); express directional trades via defined-risk Index Options / Debit Spreads until Phase 6 graduation.
- **Locked Minimal Dependency Stack:** Do NOT install `polars` or `hmmlearn`; rebuild a clean locked project `.venv` (Phase 1B) adding **only** `duckdb` (Phase 2) and `lightgbm` (Phase 3) while using `pandas 3.1`, `pyarrow 26`, `scipy 1.18`, and `scikit-learn 1.9`.
- **Two-Stage Phase 1 Execution (`1A` vs `1B`):**
  - **Phase 1A (Pre-Monday Dec 7, 2026 Cutover Safety):** Zero SQLite schema migrations and zero monolith splits; surgical fixes for `B1`, `B2`, `B3`, `B4`, `B5`, `B10`, `FYERS_PLAN="PRIME"`, and F&O ban / physical-settlement / expiry-ELM verification.
  - **Phase 1B (Runtime Hardening):** Clean `.venv`, recovery TOCTOU optimistic CAS (`B6`), `<= 8 OPS` prioritized token bucket (`B9`), canonical `DATA_ROOT` + WAL schema migrations (`B12`), non-overridable 5-tier kill switches (`B14`), and workspace clutter cleanup.
- **Deployment Target & Execution Invariants:** Mumbai Static IP cloud deployment target (`FYERS_STATIC_IP` + `-200` algo App ID); strict **short-first unwind invariant** on multi-leg spreads (never drop BUY wings while ANY short leg is `OPEN`/`FILLED`/`UNKNOWN_FREEZE`); canonical 16-character alphanumeric `broker_order_tag` matched 1:1 across OMS, `brokers/fyers.py`, `OrderSocket`, and `recovery_worker.py`.

### 6.2 Exact Phase 0.5 CI Baseline (Pre-Edit Snapshot, Branch -> `fix/phase-1a-pre-monday-safety`)

| Suite | Exact Command | Passed | Failed | Skipped / XFailed | Duration |
| :--- | :--- | ---: | ---: | ---: | ---: |
| **Full Fast CI** ([`ci.yml`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.github/workflows/ci.yml)) | `python -m pytest tests/ -q --tb=short -m "not network and not slow" -n 2` *(with `CI` env vars)* | `6,433` | `2` | `0 / 0` | `883.18s (14m43s)` |
| **Verified Safety Tier 1** ([`verified-market-safety.yml`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.github/workflows/verified-market-safety.yml) + Invariants) | `python -m pytest tests/test_verified_market_safety.py tests/test_sebi_expiry_mandate_invariants.py tests/test_charges.py tests/test_options.py tests/test_options_iv_provenance.py tests/test_event_volatility.py tests/test_system_invariants_guard.py tests/test_alert_identity_invariants.py -q` | `82` | `0` | `0 / 0` | `40.58s` |
| **Verified Safety Tier 2** ([`verified-market-safety.yml`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.github/workflows/verified-market-safety.yml) OMS/Stream Block) | `python -m pytest tests/test_modes.py tests/test_order_lifecycle.py tests/test_live_oms_p3b.py ... tests/test_ticker_stream.py -q` *(all 24 files)* | `330` | `0` | `0 / 0` | `88.96s` |

- **Pre-Existing Failures Recorded (2 of 6,435):**
  1. [`tests/test_equities_quality_guardrails.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/tests/test_equities_quality_guardrails.py#L771)::`test_turtle_soup_sweep_inverts_chop_trap` — R:R assertion `(505.42 - 497.0) / (497.0 - 491.39) = 1.5008 < 2.0`.
  2. [`tests/test_phase123_signal_desk_upgrades.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/tests/test_phase123_signal_desk_upgrades.py#L308)::`test_circuit_breaker_scratches_cooldown_and_tier1_pullback_adaptation` — returns `ScrutinyResult(status='REJECTED', score=25, ...)`.

---

## 7. Phases 1A–6 Delivery & Graduation Summary (2026-12-05 IST)

| Phase | Git Commit | Delivered Scope |
| :--- | :--- | :--- |
| **1A** (`fix/phase-1a-pre-monday-safety`) | `8bb4a11` | Pre-Monday SEBI compliance, Static IP / `-200` / 2FA readiness, Fyers Prime defaults, F&O ban & ELM hardening (`test_phase1a_pre_monday_safety.py`). |
| **1B** (`feat/phase-1b-hardening-and-hygiene`) | `194ec7c` | Locked `.venv` (Python `3.13.15`), `<= 8 OPS` priority queue, SQLite WAL pool + `orders.db` migrations, 5-tier circuit breakers, root hygiene (`test_phase1b_hardening.py`). |
| **2** (`feat/phase-2-duckdb-parquet-pit`) | `07f318a` | `duckdb` Parquet PIT warehouse (`storage/market_lake.py`), typed `market/event_bus.py` replay parity, lookahead & cost bias fixes (`test_phase2_lake_and_bias.py`). |
| **3** (`feat/phase-3-alpha-factory-lgbm`) | `cccdc8f` | `alpha/` causal package (`regime_hmm.py`, `vrp.py`, `dispersion.py`, `pairs_kalman.py`, `meta_model.py` with LightGBM purged CV & 0-lot cost gate) (`test_phase3_alpha_factory.py`). |
| **4** (`feat/phase-4-execution-alpha-cas`) | `ed2b248` | Tick-snapped SOR (`engine/smart_order_router.py`), Feb 2027 Phase 2 `CARRIED_TO_CAS` OMS state + `execution_tco_logs` (`ORDER_SCHEMA_VERSION = 3`), multi-leg spread margin + expiry 2% ELM (`engine/margin_engine.py`) (`test_phase4_execution_and_margin.py`). |
| **5** (`feat/phase-5-portfolio-telemetry-mcp`) | `fadc897` | Deterministic multi-sleeve allocator + MTM profit lock (`alpha/portfolio_allocator.py`), `trace_span` RED/queue-age metrics (`engine/observability.py`), read-only MCP resources (`chanakya://execution/tco`, `chanakya://telemetry/red-slos`, `chanakya://portfolio/allocation`) (`test_phase5_portfolio_telemetry_mcp.py`). |
| **6** (`feat/phase-6-graduation-and-ops-gate`) | *HEAD* | Shadow-to-Live Graduation Scorecard (`engine/graduation_gate.py`), read-only `/api/system/graduation`, `/api/system/telemetry-red`, and MCP `chanakya://system/graduation` (`test_phase6_graduation_gate.py`). |

### Owner Governance Sign-Off Boundaries (Preserved)
- `LIVE_EXECUTION_QUALIFIED` remains unset/false by default; [`evaluate_live_graduation_scorecard`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/graduation_gate.py) audits readiness without ever modifying execution flags.
- `ZERO_FUTURES_POLICY` remains active (`can_unlock_futures` requires calibrated OOS meta-model evidence plus explicit owner matrix approval).
