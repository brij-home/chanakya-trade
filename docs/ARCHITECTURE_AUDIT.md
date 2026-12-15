# ChanakyaTrade — End-to-End Architecture Audit & Remediation Blueprint

**Target Audience:** Automated & human engineering execution (GPT-6.2 Astra / Sol in Codex IDE)  
**Scope:** Full-stack audit across `brokers/`, `market/`, `engine/`, `web/`, `docker/`, and `macos-app/` (React 19 + Electron)  
**Visibility Note for Execution Agents:** Findings below are verified from the Repomix bundles of `macos-app/`, `engine/`, `brokers/`, `market/`, `tools/`, and `docker/`. Where high-churn infra files (`web/api.py`, `web/sse.py`, `storage/state_db.py`, `market/event_bus.py`, `market/fyers_ws_arbiter.py`, `engine/auto_alert_engine.py`, `engine/db_pool.py`, `engine/sqlite_store.py`) were truncated at bundle boundaries, agents should inspect those exact files locally before applying patches.

---

## 1. Executive Summary & System Bottleneck Map

ChanakyaTrade is an institutional-grade, multi-asset trading, scanning, and OMS platform running inside a **single-worker Uvicorn process** (`--workers 1`, 2 CPU / 2 GB RAM container envelope in `docker/Dockerfile` and `docker-compose.yml`). While the domain logic (SMC, GEX, HBCM, 5-tier circuit breakers, SEBI compliance, TBT 50-depth) is rich, the runtime architecture exhibits **five systemic bottlenecks** under peak market-open load (09:15–09:30 IST):

1. **Single-Process GIL & Event-Loop Saturation:** WebSocket ingestion, 2s guardian sweeps, 10s index scans, 45s equity universe scans, synchronous LLM scrutiny, pandas/NumPy indicator math, and FastAPI/SSE fan-out all compete for one Python GIL and one AnyIO threadpool.
2. **HTTP/1.1 Connection Exhaustion in Electron/Localhost:** The React UI opens 3–5 permanent `EventSource` (SSE) connections alongside 7+ REST polling timers against `127.0.0.1:8765`, saturating Chromium's 6-connection-per-origin limit and risking head-of-line blocking on live order tickets.
3. **OMS Concurrency & Protection Gaps:** Pre-trade checks run *before* atomic `CONFIRMED -> SUBMITTING` reservation (TOCTOU race), multi-tranche live orders lack automated partial-fill unwind, and post-fill GTT protection failures can leave live positions unhedged.
4. **Compute & Storage Amplification:** Detectors repeatedly copy DataFrames and recompute identical indicators (EMA, ATR, VWAP, SMT, CVD, GEX, Black-Scholes) per scan cycle; operational state is fragmented across multiple SQLite DBs and flat JSON files (`auto_alerts.json`, `paper_portfolio.json`) with N+1 spread queries.
5. **SSOT Leakage & Client-Side Drift:** Domain invariants (level clamping, NSE holidays, Greeks, UTF-8 sanitization) are duplicated across backend mixins, `tools/remediate_*.py`, and React components.

### End-to-End Data Flow & Bottleneck Map

```text
[Brokers / Feeds]  (Fyers Prime WS/REST, Zerodha/Flattrade/Dhan, yfinance, Crypto WS)
       │  ⚠️ Blocking ws.recv() + sync _notify() (kotak_websocket.py); sync HTTP (dhan.py)
       ▼
[Ingestion & RAM]  (market/: rate_gate, fyers_ws_arbiter, fyers_tbt_manager, oc_manager)
       │  ⚠️ Per-symbol REST fallbacks bypass batching under cache miss
       ▼
[Engine & AI]      (engine/: 2s guardian, 10s index loop, 45s main loop, 40+ detectors, LLM)
       │  ⚠️ Single GIL; coarse self._lock O(N) scans; sync LLM calls; raw thread spawning;
       │     nested ThreadPoolExecutor deadlock risk; zombie timed-out worker threads
       ▼
[Persistence]      (SQLite: orders.db, chanakya_ledger.db, risk_limits.db, eod_bars.db + JSON)
       │  ⚠️ TOCTOU before SUBMITTING; N+1 spread hydration; unbatched commits; JSON rewrites
       ▼
[API & SSE]        (web/: Uvicorn --workers 1 :8765, 19 routers, multi-channel SSE)
       │  ⚠️ 3–5 concurrent EventSource sockets hit HTTP/1.1 6-conn limit on localhost
       ▼
[React / Electron] (macos-app/: Zustand stores, 7+ REST polls, lightweight-charts)
          ⚠️ Sync localStorage JSON.stringify; client-side Black-Scholes & level clamping;
             recursive sanitizeData() breaks React.memo referential equality
```

---

## 2. Prioritized Issues & Gaps

### P0 — Critical (Live Capital Safety, Deadlocks, Transport Exhaustion, OOM)

#### P0-1: TOCTOU Race Between Pre-Trade Validation and `SUBMITTING` Claim
* **Files & Symbols:** `engine/oms_core/exec_guards.py` (`execute_order_intent`, `_execute_observe_order`), `engine/oms_core/reservations.py`, `engine/risk_limits.py` (`check`, `record_trade`)
* **Root Cause & Failure Mode:** `execute_order_intent()` reads cached broker funds (5s TTL), broker positions, and `get_account_commitment_summary()`, runs `validate_pretrade()`, and only *afterward* executes `UPDATE orders_ledger SET status = 'SUBMITTING' WHERE status = 'CONFIRMED'`. Two concurrent confirmed orders on the same account can both pass cash/margin/position/daily-trade caps before either claims `SUBMITTING`, causing over-leverage or breaching `MAX_DAILY_TRADES` / `MAX_DAILY_LOSS`.
* **Concrete Fix:**
  * Wrap reservation + `CONFIRMED -> SUBMITTING` state transition inside a single SQLite `BEGIN IMMEDIATE` transaction in `orders.db` using `reservations.py` (atomic cash & quantity reservation row keyed by `order_id`).
  * Enforce `risk_limits` daily trade/loss counters in the same atomic transaction (or consolidate `risk_limits.db` tables into `orders.db`).
  * Release the reservation on terminal `REJECTED`/`CANCELLED` or convert to fill commitment on `FILLED`.

#### P0-2: Unprotected Live Positions on Multi-Tranche Partial Failure & Post-Fill GTT Failure
* **Files & Symbols:** `engine/oms_core/exec_live.py`, `engine/oms_core/stream_sync.py` (`reconcile_fill_driven_protection`)
* **Root Cause & Failure Mode:**
  1. Freeze-limit sliced live orders submit child tranches sequentially; if tranche $k$ fails or enters `UNKNOWN_FREEZE`, tranches $1..k-1$ remain open on the exchange without automated unwind/hedge.
  2. Protective GTT/OCO orders (`live_broker.place_gtt()`) are placed *after* entry fill; if GTT placement fails or hits a rate limit, `reconcile_fill_driven_protection()` sets status `DEGRADED`, leaving an open live position without an exchange stop-loss.
* **Concrete Fix:**
  * Implement a deterministic **Protection Escalation Worker** in `oms_core/recovery.py` that retries failed GTT placements with exponential backoff (up to 3 attempts within 10s); if still failing in `EXECUTE` mode, automatically trigger a protective marketable-limit exit (via `smart_order_router.py`) and activate `KillSwitchLevel.SYMBOL`.
  * Persist parent-child tranche state transitions with an explicit `PARTIAL_UNWIND_REQUIRED` state that cancels remaining unfilled tranches on any tranche rejection.

#### P0-3: HTTP/1.1 6-Connection-Per-Origin Exhaustion Blocking Live Order Tickets
* **Files & Symbols:** `macos-app/src/renderer/hooks/useRealtimeMarket.js`, `macos-app/src/renderer/hooks/useSSEStream.js`, `macos-app/src/renderer/App.jsx`, `macos-app/src/renderer/components/DepthLadderWidget.jsx`, `macos-app/src/renderer/components/InputBar.jsx`, `web/sse.py`, `web/routers/stream_router.py`
* **Root Cause & Failure Mode:** On Electron/localhost (`http://127.0.0.1:8765`, HTTP/1.1), Chromium enforces a hard 6-connection limit per origin. Holding 3–5 concurrent `EventSource` streams (`/api/ticker/stream`, `/api/system/stream`, auto-alerts SSE, per-widget DOM SSE, `/skills/analyze` SSE) leaves only 1–3 sockets for all 7+ REST polls, chart fetches, and order execution calls. Under market-open bursts, REST order-ticket requests queue behind stalled connections.
* **Concrete Fix:**
  * Replace the 5 separate SSE endpoints with a **single multiplexed FastAPI WebSocket** (`/ws/stream`) supporting client subscribe/unsubscribe messages (`tickers`, `alerts`, `system`, `dom:<sym>`, `analysis:<id>`) with monotonic sequence IDs for gap-free reconnect replay.
  * Alternatively (short-term bridge): consolidate `/api/ticker/stream`, `/api/system/stream`, and auto-alerts into a single `/api/events/stream` SSE endpoint and route `DepthLadderWidget` through it.

#### P0-4: Nested `ThreadPoolExecutor` Deadlock Risk
* **Files & Symbols:** `engine/detectors/pairs_arbitrage.py` (`detect_pairs_arbitrage`), `engine/shared_executors.py` (`get_scan_executor`)
* **Root Cause & Failure Mode:** `pairs_arbitrage.py` submits `analyze_pair()` to `get_scan_executor()` and blocks on `.result(timeout=8.0)`. If called from a worker thread already executing inside `get_scan_executor()`, concurrent pairs evaluations can saturate all 8 pool workers waiting on child tasks queued behind themselves, causing a full scanner stall until timeout.
* **Concrete Fix:**
  * Never submit work to the same `ThreadPoolExecutor` from within a task running on that pool. Either run `analyze_pair()` directly on the current worker thread (using `asyncio.wait_for` or a dedicated `get_io_executor()`), or enforce a strict pool hierarchy (`scan_executor` -> `io_executor` only, never `scan -> scan`).

#### P0-5: Unbounded Raw Thread Spawning & Zombie Worker Accumulation
* **Files & Symbols:** `engine/pipeline/engine_parts/admission_dispatch.py` (`_async_enrich_scrutiny`), `engine/pipeline/engine_parts/cycle_pools_and_ram.py` (`_map_nonblocking`), `engine/pipeline/engine_parts/scan_gamma.py` (`_eval_gamma_bounded`)
* **Root Cause & Failure Mode:**
  1. `_async_enrich_scrutiny()` spawns an uncapped `threading.Thread` per urgent alert, each running a blocking 6s LLM call.
  2. `_map_nonblocking()` and `_eval_gamma_bounded()` abandon timed-out futures on deadline expiry, leaving blocked REST/LLM threads alive across subsequent 10s–15s cycles. During broker latency spikes, thread count and RSS grow until OOM (2 GB container limit).
* **Concrete Fix:**
  * Route `_async_enrich_scrutiny()` through `shared_executors.get_ai_executor()` with a bounded queue (`max_pending=16`, drop-oldest/skip-LLM-fallback when saturated).
  * Enforce strict socket/read timeouts (`connect=2s, read=4s`) on all broker/LLM clients and propagate `threading.Event` cancellation tokens into worker functions so timed-out tasks abort between I/O steps.

#### P0-6: Volatile RAM Buffer for Out-of-Order Broker Trade Fills
* **Files & Symbols:** `engine/oms_core/stream_sync.py` (`_EARLY_FYERS_TRADES`, `_buffer_early_fyers_trade`, `_replay_early_fyers_trades`)
* **Root Cause & Failure Mode:** Trade fills arriving over the Fyers order stream before the corresponding order row is reconciled are buffered in an in-memory dict (`_EARLY_FYERS_TRADES`). A process crash or OOM restart before replay permanently loses those fill events until a manual/scheduled REST `get_trades()` backfill runs.
* **Concrete Fix:**
  * Persist early trade fills into an `early_broker_fills` staging table in `orders.db` (SQLite WAL) with a unique constraint on `(broker_name, broker_trade_id)`, and replay/delete from SQLite on order reconciliation or startup recovery.

---

### P1 — High Throughput, Concurrency & Latency

#### P1-1: Single-Worker GIL Contention & Synchronous I/O in Hot Paths
* **Files & Symbols:** `docker/Dockerfile` (`--workers 1`), `engine/pipeline/engine_parts/main_loop.py`, `engine/pipeline/engine_parts/admission_scrutiny.py`, `engine/pipeline/engine_parts/admission_commit.py`, `engine/pipeline/engine_parts/enrichment.py`, `brokers/dhan.py`, `market/kotak_websocket.py`
* **Root Cause & Failure Mode:**
  * `admission_scrutiny.py` runs synchronous LLM scrutiny (`scrutinize_alert`) and synchronous option/quote enrichment (`_enrich_fno_contract_if_applicable`, `get_quote`) directly on scanner threads.
  * `KotakWebSocketManager._run_loop()` invokes `_notify(tick)` synchronously on the blocking `ws.recv()` reader thread; any slow subscriber stalls socket reads and overflows TCP buffers.
  * `DhanBroker` uses synchronous HTTP (`timeout=10`).
* **Concrete Fix:**
  * Decouple WebSocket reader threads from subscribers using bounded `queue.Queue(maxsize=4096)` (or latest-value conflation dict per symbol) drained by a dedicated dispatcher thread.
  * Make Tier-2 LLM scrutiny strictly asynchronous (admit alert immediately on Tier-1 deterministic pass; stream LLM enrichment as an `ALERT_ENRICHED` delta event).
  * Plan process split: keep FastAPI + WebSocket/SSE gateway in a lean async process, and run heavy scanner/backtest/LLM compute in a dedicated worker process communicating via SQLite WAL + local IPC.

#### P1-2: Coarse-Grained `self._lock` Contention & Unsynchronized `self._alerts` Mutation
* **Files & Symbols:** `engine/pipeline/engine_parts/admission_dedup_*.py`, `engine/pipeline/engine_parts/admission_cluster.py`, `engine/pipeline/engine_parts/alerts_query.py`, `engine/council_arbitrator.py` (`run_council_arbitration`)
* **Root Cause & Failure Mode:**
  * Six sequential dedup/lockout/cooldown stages perform linear $O(N)$ scans over `self._alerts` (with repeated `datetime.fromisoformat()` string parsing inside loop predicates) while holding `self._lock`, blocking the 2s guardian loop and UI API reads.
  * `council_arbitrator.py` reads `engine._alerts` and mutates `alert.actionable_plan` *without* holding `engine._lock`, creating a data race with admission and exit handlers.
* **Concrete Fix:**
  * Maintain secondary in-memory indexes updated under `self._lock`: `_active_by_id: dict[str, AutoAlert]`, `_active_by_symbol: dict[str, list[AutoAlert]]`, `_active_by_underlying: dict[str, list[AutoAlert]]` to reduce dedup lookups from $O(N)$ to $O(1)$.
  * Store numeric `created_epoch: float` on `AutoAlert` at creation time to eliminate repeated ISO string parsing inside locks.
  * Require `council_arbitrator.py` to acquire `engine.lock_guard()` (or apply mutations via an engine method).

#### P1-3: Redundant Multi-Pass Indicator & Greeks Recomputation Per Cycle
* **Files & Symbols:** `engine/detectors/index_directional_stages/` (`pre_gates.py`, `regime_and_barriers.py`, `patterns_reversal.py`, `patterns_breakout.py`, `spread_and_emit.py`), `engine/alert_view_models/hedge_plan_vm.py`, `engine/trade_lifecycle.py`, `engine/institutional_context.py`, `engine/pipeline/engine_parts/cycle_quotes_ohlcv.py`
* **Root Cause & Failure Mode:** Within a single index evaluation cycle, `evaluate_smt_divergence` runs 3×, `compute_order_flow_cvd_divergence` runs 2×, `ema_last` runs 2×, `detect_wall_collision_and_squeeze` runs 2×, and Black-Scholes Greeks/GEX are recomputed across detector stages, `hedge_plan_vm.py`, and again in React (`OptionsDeskView.jsx`). Hot paths also repeatedly copy DataFrames (`pd.concat` + `sort_index` in `_get_cached_index_ohlcv`) and probe column casing (`"close" if "close" in df.columns else "Close"`).
* **Concrete Fix:**
  * Compute a single immutable `CycleSymbolSnapshot` (normalized lowercase columns, precomputed EMA9/20/50, ATR14, VWAP, CVD, SMT, DailyLevels, GEX/walls) once per symbol per cycle via `engine/feature_bus.py` / `engine/feature_store.py`, and attach it to `DirectionalEvalState` / `DetectionContext`.
  * Normalize OHLCV DataFrame schemas strictly once at ingestion (`market/history.py` & `engine/market_matrix.py`).
  * Attach precomputed Greeks and GEX curves to backend API/SSE payloads so `OptionsDeskView.jsx` renders without client-side Black-Scholes loops.

#### P1-4: N+1 SQLite Queries, Unbatched Writes & Multi-DB Fragmentation
* **Files & Symbols:** `engine/oms_core/spreads.py` (`get_spread_orders`, `reconcile_spread_orders`), `engine/oms_core/recovery.py` (`sync_execution_orders`), `engine/oms_core/fills.py` (`ingest_broker_executions`), `engine/oms_core/ledger.py`, `engine/pipeline/engine_parts/admission_commit.py`, `engine/storage/alert_repository.py`
* **Root Cause & Failure Mode:**
  * `get_spread_orders(limit=50)` executes 1 query + 50 per-row `get_child_orders()` queries (N+1).
  * `sync_execution_orders()` and `ingest_broker_executions()` commit row-by-row inside loops.
  * `ledger.py` hash-chaining (`SELECT previous_hash` -> `INSERT`) will fork the SHA-256 chain if any caller uses a `DEFERRED` transaction under concurrency.
  * Fragmented SQLite DBs (`chanakya_ledger.db`, `orders.db`, `risk_limits.db`, `audit.db`, `eod_bars.db`, `analysis_cache.db`) prevent atomic cross-domain commits and increase `SQLITE_BUSY` contention.
* **Concrete Fix:**
  * Rewrite `get_spread_orders()` and `reconcile_spread_orders()` to fetch all child rows in a single `WHERE parent_order_id IN (...)` query and group in Python.
  * Batch `sync_execution_orders()` and `ingest_broker_executions()` inside a single `BEGIN IMMEDIATE` transaction.
  * Enforce `BEGIN IMMEDIATE` inside `ledger.py` for all hash-chained audit writes.
  * Batch alert/milestone SQLite upserts per guardian/scan cycle rather than committing per individual alert mutation.

#### P1-5: Unbatched Per-Symbol Broker & `yfinance` Calls Bypassing Rate Gates
* **Files & Symbols:** `engine/pipeline/engine_parts/scan_gamma.py` (`_eval_gamma_sym`), `engine/pipeline/engine_parts/scan_index_suites.py` (`_eval_index_micro`), `engine/pipeline/engine_parts/exit_quotes.py`, `engine/portfolio.py`, `engine/risk_metrics.py` (`compute_portfolio_risk`), `engine/simulator.py` (`_get_beta`)
* **Root Cause & Failure Mode:**
  * `risk_metrics.py: compute_portfolio_risk()` fetches 1-year `yfinance` history **twice per holding** in the same loop (once in `compute_var()`, again directly).
  * `simulator.py: _get_beta()` refetches `NIFTY 50` 1-year history on every uncached holding.
  * `scan_gamma.py` issues synchronous `get_expiries()` + `get_options_chain()` per stock during expiry week; `exit_quotes.py` calls `_mq.get_ltp("NSE:INDIAVIX")` inside the per-alert loop.
* **Concrete Fix:**
  * Deduplicate `yfinance` fetches in `risk_metrics.py` and hoist `NIFTY 50` fetch outside the loop in `simulator.py` (or read from local `eod_bars.db` via `get_cached_ohlcv_batch()`).
  * Hoist `INDIAVIX` and underlying spot lookups outside the per-alert loop in `exit_quotes.py`.
  * Pre-warm next-month option chains in `scan_nfo_prep.py` during expiry week instead of fetching inline inside `_eval_gamma_sym`.

#### P1-6: React Main-Thread Stalls, Polling Overlap & Referential Instability
* **Files & Symbols:** `macos-app/src/renderer/stores/notificationStore.js`, `macos-app/src/renderer/stores/useRealtimeMarket.js`, `macos-app/src/renderer/views/AlertsView.jsx`, `macos-app/src/renderer/views/InflectionScannerView.jsx`, `macos-app/src/renderer/utils/cleanText.js` (`sanitizeData`), `macos-app/src/renderer/hooks/useCardData.js`
* **Root Cause & Failure Mode:**
  * `notificationStore.js` runs synchronous `JSON.stringify` + `localStorage.setItem` on alert mutations, blocking the UI thread and risking `QuotaExceededError`.
  * `cleanText.js: sanitizeData()` recursively clones every API/SSE payload, destroying `===` referential stability for `React.memo` and `mergeAlertsInPlace`.
  * `useRealtimeMarket.js` updates root `tickerMap`/`flashMap` on every tick, causing broad re-renders in views not using atomic per-symbol selectors; `AlertsView` Split/Expanded modes and `InflectionScannerView` lack virtualization.
  * `useCardData.js` uses an unbounded module-level `_cache = new Map()`.
* **Concrete Fix:**
  * Debounce/move `notificationStore` persistence to IndexedDB (e.g., `idb-keyval`) or rely on server-authoritative paginated REST + SSE delta sync.
  * Fix mojibake/UTF-8 encoding at the backend serialization boundary and remove recursive `sanitizeData()` from hot SSE/API paths.
  * Add atomic Zustand selectors (`useRealtimeMarket(s => s.tickerMap[sym])`) and virtualize `AlertsView` card lists and `InflectionScannerView` with `@tanstack/react-virtual`.
  * Bound `useCardData.js` `_cache` with an LRU max-size cap (e.g., 200 entries).

---

### P2 — Code Quality, Memory Hygiene & Maintainability

#### P2-1: Session-Long Memory Leaks & Unbounded In-Memory Maps
* **Files & Symbols:** `engine/detectors/mtf_ote_stoch_payload.py` (`_SESSION_BASELINE_OI`), `engine/pipeline/engine_parts/cycle_pools_and_ram.py` (`_shared_intraday_inflight`, `_cooldowns`, `_sector_ui_counts`), `engine/pipeline/engine_parts/exit_quotes.py` (`_exiting_alert_ids`), `engine/monte_carlo_risk.py`
* **Root Cause & Failure Mode:** Per-session dicts (`_SESSION_BASELINE_OI`, `_cooldowns`, `_shared_intraday_inflight`) accumulate keys across multi-day uptime without automatic session-rollover pruning. `monte_carlo_risk.py` allocates 4 simultaneous 3D `float64` tensors that can spike RSS near the 2 GB container cap.
* **Concrete Fix:**
  * Register all module-level caches with `engine/memory_guard.py` (`register_trim_callback`) and clear session-scoped dicts on IST date rollover in `session_rollover.py`.
  * Wrap `_exiting_alert_ids` in `try/finally` so exceptions can never permanently lock an alert out of exit evaluation.
  * Stream/chunk Monte Carlo path batches in `monte_carlo_risk.py` using `float32` (halving peak RSS).

#### P2-2: Clock Drift, Mixed Timezones & Fragile Timestamp String Parsing
* **Files & Symbols:** `engine/oms_core/preview.py` (60s TTL), `engine/oms_core/stream_sync.py`, `engine/oms_core/fills.py`, `engine/options_chain_integrity.py`, `engine/pipeline/engine_parts/pre_dispatch_gates.py`, `engine/detectors/index_directional_gates.py`
* **Root Cause & Failure Mode:** Staleness checks subtract exchange timestamps from local host wall clock without NTP offset calibration, causing false stale-quote vetoes or premature 60s preview expirations on drifted hosts. Alert timestamps are stored as `"YYYY-MM-DD HH:MM:SS IST"` strings, requiring `.replace(" IST", "")` parsing everywhere.
* **Concrete Fix:**
  * Store canonical `int64` UTC epoch milliseconds (`created_ts_ms`, `updated_ts_ms`) on all domain models and SQLite tables; format to IST strings only at presentation boundaries.
  * Track a rolling `exchange_clock_offset_ms` from live Fyers tick timestamps and apply it to freshness/staleness gates.

#### P2-3: Backend SSOT Leakage & State Path Split-Brain
* **Files & Symbols:** `CODEX.md`, `tools/remediate_*.py`, `macos-app/src/renderer/utils/alertHorizon.js`, `macos-app/src/renderer/utils/alertExecutionLevels.js`, `engine/intraday_microstructure.py` (`FyersTbtManager()`), `engine/pipeline/engine_parts/cycle_pools_and_ram.py` (`_save_orb_levels_to_disk`)
* **Root Cause & Failure Mode:**
  * NSE holiday calendars and level-clamping rules are duplicated in React (`alertHorizon.js`, `alertExecutionLevels.js`), drifting from `market/calendar.py` and `engine/alert_model.py`.
  * `intraday_microstructure.py` instantiates `FyersTbtManager()` per call instead of using a singleton getter.
  * `_save_orb_levels_to_disk()` lacks `os.fsync()` before `os.replace()`.
* **Concrete Fix:**
  * Expose market holiday/session metadata from `/api/system/status` and remove hardcoded holiday lists from `alertHorizon.js`.
  * Enforce all level/scale invariants strictly inside `AlertFactory` / `AutoAlert.__post_init__` so React renders server-authoritative fields directly.
  * Replace inline `FyersTbtManager()` calls with a canonical `get_fyers_tbt_manager()` singleton and add `os.fsync()` to `_save_orb_levels_to_disk()`.

---

## 3. Phased Refactoring Roadmap

Ordered strictly to protect live trading/scanning stability. Each phase includes a verification & benchmarking gate before proceeding.

### Phase 1: Live Capital Safety & Zero-Downtime Stability (P0)
*Goal: Eliminate OMS race conditions, unprotected live fills, deadlocks, and thread/RAM runaway without changing external API contracts.*
1. **Atomic OMS Reservation & Risk Limits (`P0-1`, `P0-6`):**
   * Wrap `reservations.py` + `CONFIRMED -> SUBMITTING` + `risk_limits` check/increment inside a single `BEGIN IMMEDIATE` transaction in `orders.db`.
   * Back `_EARLY_FYERS_TRADES` with an `early_broker_fills` SQLite table.
2. **GTT Protection Escalation (`P0-2`):**
   * Add retry + automatic protective exit fallback in `oms_core/recovery.py` when `place_gtt()` fails in `EXECUTE` mode.
3. **Concurrency Hygiene (`P0-4`, `P0-5`, `P1-2`):**
   * Fix nested `get_scan_executor()` submission in `pairs_arbitrage.py`.
   * Route `_async_enrich_scrutiny()` through `get_ai_executor()` with a bounded pending cap.
   * Guard `council_arbitrator.py` with `engine.lock_guard()` and add `try/finally` around `_exiting_alert_ids`.
* **Benchmark & Verification Gate:**
  * Run concurrent OMS stress test (10 parallel `execute_order_intent` threads against 1 account with a 1-trade / ₹5,000 cap) -> assert **0** double-fills or cap breaches.
  * Run 100-alert burst test -> assert active thread count stays `<= 40` and zero deadlocks.

### Phase 2: Database, Compute & Broker Rate-Limit Optimization (P1 Backend)
*Goal: Cut scan-cycle latency and SQLite/broker I/O by 50–70% inside the existing single-worker container.*
1. **Secondary Alert Indexes & Batched SQLite Commits (`P1-2`, `P1-4`):**
   * Add `_active_by_id` / `_active_by_symbol` / `_active_by_underlying` dicts + numeric `created_epoch` on `AutoAlert`.
   * Eliminate N+1 queries in `oms_core/spreads.py` (`WHERE parent_order_id IN (...)`) and batch `sync_execution_orders()` / `ingest_broker_executions()` in `BEGIN IMMEDIATE` transactions.
2. **Single-Pass Cycle Feature Snapshot (`P1-3`):**
   * Compute `CycleSymbolSnapshot` once per symbol per cycle (normalized lowercase OHLCV, EMA/ATR/VWAP/SMT/CVD/GEX) and pass into `index_directional_stages/*`, removing duplicate calls.
3. **Eliminate Unbatched Broker/`yfinance` Calls (`P1-5`):**
   * Deduplicate `yfinance` calls in `risk_metrics.py` and `simulator.py`; hoist `INDIAVIX` in `exit_quotes.py`; pre-warm next-month chains in `scan_nfo_prep.py`.
4. **Decouple WS Reader Threads (`P1-1`):**
   * Move `KotakWebSocketManager._notify()` off the `ws.recv()` thread onto a bounded conflation queue.
* **Benchmark & Verification Gate:**
  * Measure p50/p95 `scan_equity_nfo_now()` and `_run_index_scanner_loop()` cycle duration (target: `< 8s` equity cycle, `< 2s` index cycle).
  * Measure SQLite write latency and `SQLITE_BUSY` count under 2s guardian + 10s index scan overlap (target: `0` busy errors).

### Phase 3: Frontend Transport Multiplexing & React Performance (P0-3, P1-6)
*Goal: Eliminate HTTP/1.1 connection exhaustion and UI frame drops during market open.*
1. **Multiplexed WebSocket / Consolidated Stream (`P0-3`):**
   * Introduce `/ws/stream` (or consolidated `/api/events/stream`) carrying `tickers`, `alerts`, `system`, and `dom:<sym>` with monotonic sequence IDs; retire individual `EventSource` sockets.
2. **React State & Rendering Hygiene (`P1-6`):**
   * Move `notificationStore` persistence off synchronous `localStorage` (use `idb-keyval` or server-authoritative pagination).
   * Remove recursive `cleanText.js: sanitizeData()` from hot SSE/API paths (fix encoding at backend).
   * Switch `TerminalView` / `InflectionScannerView` / `LiveTickerRibbon` to atomic per-symbol Zustand selectors and virtualize card lists.
   * Serve precomputed Greeks/GEX from backend to `OptionsDeskView.jsx`.
* **Benchmark & Verification Gate:**
  * Chrome DevTools Network tab on `127.0.0.1:8765`: verify `<= 1` persistent stream connection and `< 50ms` order-ticket POST latency during simulated 50 ticks/sec burst.
  * React Profiler: verify `< 16ms` commit time on ticker updates (60 FPS sustained).

### Phase 4: Process Isolation, Memory Hygiene & Clock Calibration (P1-1, P2)
*Goal: Long-session resilience (8+ hours continuous market uptime) within the 2 GB RAM budget.*
1. **Memory Guard & Session Rollover Hygiene (`P2-1`):**
   * Register `_SESSION_BASELINE_OI`, `_cooldowns`, and `_shared_intraday_inflight` with `memory_guard.py` and clear on IST date rollover; chunk `monte_carlo_risk.py` in `float32`.
2. **UTC Epoch-ms & Exchange Clock Offset (`P2-2`):**
   * Add `exchange_clock_offset_ms` calibration to freshness/TTL gates; standardize internal timestamps to UTC epoch-ms.
3. **Control-Plane / Compute-Plane Split (`P1-1`):**
   * Separate FastAPI + WebSocket/SSE fan-out from the heavy scanner/LLM worker process (communicating via SQLite WAL + local IPC), removing the `--workers 1` GIL bottleneck.
* **Benchmark & Verification Gate:**
  * 6-hour continuous paper-market soak test: verify RSS stays `< 1.2 GB` (flat slope after hour 1) and SSE p99 delivery latency stays `< 100ms`.