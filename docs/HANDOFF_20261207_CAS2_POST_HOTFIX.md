# Post-Hotfix & Day-1 CAS 2.0 Handoff Snapshot (2026-12-07 15:58 IST)

> Self-contained architecture-review handoff generated from verified git diffs, live `127.0.0.1:8765` endpoint telemetry, Day-1 CAS 2.0 (`15:15–15:46 IST`) logs/Parquet tick warehouse audit, and targeted regression test runs.

---

## 1. Exact Changes Made Since Commit `cc29ac8`

- **Branch & Git State (`git status -sb`):** `## feat/phase-e-static-ip-and-stage1-live...origin/feat/phase-e-static-ip-and-stage1-live`
  - **112 modified + 9 untracked files (`121` total paths); `0` staged; `0` commits ahead of `cc29ac8`.**
- **`git log --oneline -n 6`:**
  - `cc29ac8` (`2026-12-05 21:37:51 +0530`) `feat(runtime): replace static hardware constants with dynamic RuntimeProfile`
  - `5ab47ed` `feat(phase-e): add Stage-1 1-lot live guard, EOD contract-note reconciler, and owner cutover checker`
  - `c5d02ba` `feat(phase-d): wire marketable limit chase, OpsDeck graduation panel, read-only telemetry briefs, and chaos-hardened burn-in runner`
  - `3aed83b` `feat(phase-c): accelerated event-bus replay, mode=REPLAY TCO isolation, real-data OOS alpha calibration & feature flags`
  - `f58e231` `feat(phase-b): wire DuckDB lake into backtesters, add Fyers Prime expired ingestor and NSE/BSE UDiFF sync`
  - `1fe4ef1` `feat(phase-a): local 8GB runtime profile, split-tunnel FYERS TX proxy, and Windows power/crash supervisor`
- **`git diff --stat cc29ac8`:** `112 files changed, 7153 insertions(+), 3102 deletions(+)` (**53 files modified/created on `2026-12-07`**, `68` on `2026-12-06`; **all changes are uncommitted/unstaged or untracked**).

### 1A. Midday / Afternoon OpsDeck & Data-Feed Hotfixes (`2026-12-07 12:15–14:18 IST`, all unstaged/untracked)

- **`market/fyers_sdk_hardening.py`** *(unstaged)*
  - *Broke:* Shared `DataStore.depth` across TBT sockets, unsynchronized `.send()` calls, uninterruptible `FyersTbtSocket.__ping` stalling teardown, duplicate `on_open` subscriptions, and unguarded `requests` monkeypatch.
  - *Fix:* Isolated `ds.depth = {}` per instance, added `_chanakya_send_lock`, interruptible `Event.wait(10.0)` ping + `0.9s` close join, `on_open` channel dedup, and `_REQUESTS_PATCH_LOCK`.
- **`market/fyers_tbt_manager.py`** *(unstaged)*
  - *Broke:* Currency (`CDS`/`USDINR`) & blacklisted symbols polluted TBT; `_slots_lock` held across `ws_manager` / `_depth_lock` stalled HTTP polls; recv thread did sync warehouse writes.
  - *Fix:* Enforced strict NSE CM/FO (`1010`/`1011`) whitelist + dynamic/static blacklists, added `async_sync=True` coalesced sync, released `_slots_lock` before `_depth_lock`, and switched `_handle_depth_update` to `record_tick_async`.
- **`market/websocket.py`** & **`engine/tick_warehouse.py`** *(unstaged)*
  - *Broke:* Uncoalesced WS dispatch/depth queues backed up under tick bursts; `stop()` risked self-join; invalid-symbol purges wrote disk synchronously; `_ensure_async_flusher_running` acquired lock per tick; MCX/CDS symbols misrouted.
  - *Fix:* Added burst batching/conflation preserving `delta_volume`, enqueue timestamps for accurate queue age, `has_depth_payload` filter, `async_persist=True` invalid-symbol removal, self-join guards, MCX/CDS resolution in `_to_ws_symbol`, and fast unlocked alive check in `TickWarehouse`.
- **`engine/market_matrix.py`** *(unstaged)*
  - *Broke:* `register_trim_callback(_global_matrix.clear)` wiped all index/equity bars on memory pressure; prior-session ticks polluted VWAP/OHLC; JIT TBT promotion stalled `WsTickDispatcher`; `60m`/`1h` duplicated.
  - *Fix:* Replaced `clear` with `trim_for_memory_pressure` preserving core indices & fresh equities, isolated session dates & 24/7 crypto rollovers, moved JIT TBT promotion off-thread with `8s` global cooldown, and normalized `60m` → `1h`.
- **`market/universe_depth_radar.py`**, **`market/fyers_screener_funnel.py`**, **`web/routers/market_data.py`** *(unstaged)*
  - *Broke:* OpsDeck `/api/market/depth-radar` and `/api/market/order-book/{symbol}` timed out waiting on cold screener refreshes and synchronous WS/TBT subscribe calls.
  - *Fix:* Added `non_blocking=True` SWR screener path returning `WARMING` immediately, coalesced `_schedule_ws_subscribe_async`, and offloaded TBT warming (`async_sync=True`) / `subscribe` via `asyncio.to_thread` & daemon threads.
- **`engine/graduation_gate.py`** & **`storage/__init__.py`** *(unstaged)*
  - *Broke:* Importing `storage.state_db` eagerly imported `duckdb` via `storage/__init__.py`; graduation SEBI preflight reported Daily 2FA FAIL (`broker=None`).
  - *Fix:* Lazy-loaded `market_lake` via `__getattr__` in `storage/__init__.py` and passed active `brokers.session._brokers["fyers"]` into `run_sebi_live_preflight`.
- **`scripts/service.ps1`** *(unstaged)*
  - *Broke:* Service launcher prioritized global Python 3.13 over repo `.venv`.
  - *Fix:* Switched resolution order to prefer `.venv\Scripts\python.exe` first.
- **OpsDeck UI (`macos-app/src/renderer/src/components/...`, unstaged):**
  - `Views/ops/OpsGraduationTelemetryPanel.jsx`: Aligned queue telemetry table to backend fields (`depth`, `oldest_age_ms`, `warn_age_ms`, `utilization_pct`, `queue_age_breach`).
  - `Views/liveRadar/DepthRadarPanel.jsx`: Increased timeout to `12s`, surfaced explicit error banner + retry button instead of silent failure.
  - `Widgets/DepthLadderWidget.jsx`: Preserved `BSE:`/`BFO:` prefixes, added `8s` `AbortController` timeout, and rendered explicit empty-depth state.
  - `Views/LiveRadarView.jsx`: Extended Screener v3 explorer fetch timeout from `8s` to `25s`.

### 1B. Morning RCA & Concurrency Hardening Batch (`2026-12-07 00:07–11:32 IST`, all unstaged/untracked)

- **Stale Intraday OHLCV & Candle Anchoring (`11:03–11:17`):**
  - `market/ohlcv_utils.py` *(untracked)*, `market/history.py`, `engine/auto_alert_engine.py`, `engine/pipeline/index_directional_scanner.py`: Rejected stale (`>720s`) cached/RAM 5m frames during open market hours, forced `_skip_swr=True` broker REST refresh, anchored `inject_live_tick` subsequent intraday bars to prior bar close, and bounded `AutoAlertEngine._lock` acquisition (`5ms` timeout) on live ticks.
- **Quote SLO, Outcomes, Pullback & Outbox (`11:17`):**
  - `market/quotes.py` & `market/options.py`: Excluded `ws_only=True` probe misses from `quote_fetch` SLO failure metrics, bounded background WS quote warming, and cloned `OptionsContract` on live quote overlays.
  - `engine/alert_outcomes.py`, `engine/detector_circuit_breaker.py`, `engine/outbox_worker.py`: Added `has_recorded_outcome` idempotency guard for duplicate terminal invalidations and downgraded intentional pre-dispatch revalidation holds from `ERROR` to `WARNING`.
- **Signal Validity & Option Resolution (`09:39`):**
  - `engine/detectors/liquidity_inversion.py`, `engine/detectors/opening_drive.py`, `engine/pullback_level_resolver.py`, `engine/option_resolver.py`, `engine/alert_model.py`: Isolated today's session bars before early-session triggers, kept structural SL strictly outside limit entry zones, capped option pullback discount (`>=70%` premium), used monthly DTE/stock IV in fallback pricing, and rejected low-EV/estimated plans in `is_do_not_miss`.
- **Concurrency, Cache, Rate-Gate & Durability (`00:07–08:43`):**
  - `market/single_flight_cache.py`, `engine/storage/atomic_json.py`, `engine/oms.py`, `engine/db_pool.py`, `market/order_book.py`, `market/fyers_rate_gate.py`, `market/ws_subscription_manager.py`, `market/fyers_order_stream.py`, `brokers/fyers.py`, `brokers/flattrade.py`, `web/sse.py`, `bot/telegram_bot.py`: Added `SingleFlightCache` re-entrancy bypass + bounded waiter timeouts, Windows-safe atomic JSON/JSONL locking + `OrderBook._persist` rollback, atomic `BisectDepthBook.batch_update`, split DATA/TX rate-gate waiters + thread-local Fyers SDK clients, and pooled `httpx.Client` with `retry_after` in Telegram delivery.
- **Tests & Docs Added/Modified Today (`2026-12-07`):** `docs/PHASE_F_REUSE_MAP.md` *(untracked)*, `tests/test_live_incidents_rca_20261207.py` *(untracked)*, `tests/test_stale_intraday_ohlcv_rca.py` *(untracked)*, `tests/test_signal_validity_and_pullback_rca.py` *(untracked)*, `tests/test_phase4_ws_tbt_hotpath.py` *(untracked)*, `tests/test_phase3_cache_and_oms_durability.py` *(untracked)*, `tests/test_websocket_reconnect_safety.py`, `tests/test_phase6_graduation_gate.py`, `tests/test_universe_depth_radar.py`, `macos-app/src/__tests__/opsGraduationTelemetryPanel.test.jsx`, `macos-app/src/__tests__/opsDeckDepthRadar.test.jsx`. *(Earlier `2026-12-06` uncommitted diff also spans 68 files including detectors, regime modules, `order_lifecycle.py`, `useAPI.js`, `.agents/*`, and 7 test files.)*

---

## 2. Live Endpoint Telemetry (`http://127.0.0.1:8765` @ `15:57–15:58 IST`)

### `/api/mode`
```json
{
  "mode": "PAPER",
  "backend_mode": "SIMULATE",
  "allowed_modes": ["DEMO", "PAPER", "LIVE"],
  "discovery_policy": {
    "profile": "FNO_ONLY",
    "discovery_segments": ["FNO_INDEX", "FNO_STOCK"],
    "priority": ["EXISTING_EXPOSURE", "FNO_INDEX", "FNO_STOCK", "CONTEXT", "RESEARCH"],
    "existing_exposure_monitoring": "UNRESTRICTED_BY_FOCUS"
  }
}
```

### `/api/reconciliation`
```json
{
  "status": "UNAVAILABLE",
  "reason": "Reconciliation requires an explicit local opening-cash baseline and persisted execution ledger for account FAK96230.",
  "broker_positions": [],
  "broker_cash": 0.0,
  "internal_positions": null,
  "internal_cash": null,
  "broker_account_id": "FAK96230",
  "broker_snapshot_at": "2026-12-07T10:27:51.620238+00:00",
  "correlation_id": "reconciliation-1796639271561-26c791a3"
}
```

### `/api/system/graduation`
- **Summary:** `overall_qualified=false`, `can_unlock_live_options=false`, `can_unlock_futures=false`, `owner_live_flag_set=false`, `owner_allow_live_env=false`, `zero_futures_policy_active=true`
- **Counts:** `trade_count=0` (`required_trades=30`), `clean_reconciliations=0` (`required=1`, `total_logs_inspected=0`)
- **Blockers:**
  1. `"Need >= 1 clean broker reconciliation(s); found 0"`
  2. `"Shadow TCO parity unmet: trades=0/30, slip=0.0bps, tco=0.0bps"`
  3. `"SEBI LIVE preflight failed: SEBI Whitelisted Static IP"`
- **Check Breakdown (`FAIL` / `PASS`):**
  - `independent_reconciliation_history`: **FAIL** (`clean=0/1`)
  - `execution_tco_slippage_parity`: **FAIL** (`trade_count=0/30`, `avg_slippage_bps=0.0`, `avg_total_tco_bps=0.0`)
  - `sebi_algo_static_ip_2fa_preflight`: **FAIL** (`SEBI Whitelisted Static IP` **FAIL** — `FYERS_STATIC_IP` unset, `LOCAL_OR_UNCONFIGURED`; `SEBI Registered Algo App ID` `*-200` **PASS**; `Daily 2FA Session Readiness` **PASS** at `15:57:51 IST`)
  - `oms_schema_and_clean_inflight`: **PASS** (`db_schema_version=3`, `hanging_inflight_orders=0`)
  - `alpha_purged_oos_validation`: **PASS** (`CALIBRATED`, `sample_count=110`, `oos_folds_evaluated=4`, `brier_score=0.2608` vs `baseline_brier=0.264`, `profit_factor_after_tco=1.28`)
  - `observability_queue_age_clean`: **PASS** (`status="OK"`, `red_status="HEALTHY"`, `queue_age_alerts=[]`)

### `/api/system/telemetry-red`
```json
{
  "overall_status": "HEALTHY",
  "queue_age_alerts": [],
  "queues": {
    "ws_dispatch_queue": {"depth": 1, "oldest_age_ms": 0.01, "capacity": 32768, "utilization_pct": 0.0, "warn_age_ms": 5000.0, "queue_age_breach": false},
    "ws_depth_queue": {"depth": 0, "oldest_age_ms": 0.0, "capacity": 16384, "utilization_pct": 0.0, "warn_age_ms": 5000.0, "queue_age_breach": false},
    "market_event_bus": {"depth": 0, "oldest_age_ms": 0.0, "capacity": 16384, "utilization_pct": 0.0, "warn_age_ms": 5000.0, "queue_age_breach": false}
  },
  "by_provider": {
    "fyers": {"count": 889, "rate_per_sec": 0.9878, "error_count": 0, "error_rate_pct": 0.0, "p50_ms": 0.069, "p95_ms": 0.466, "p99_ms": 0.842},
    "internal": {"count": 111, "rate_per_sec": 0.1233, "error_count": 0, "error_rate_pct": 0.0, "p50_ms": 566.254, "p95_ms": 3760.895, "p99_ms": 6289.21}
  },
  "runtime_profile": {
    "mode": "LIVE", "os_name": "Windows", "host_ram_gb": 23.71, "physical_cores": 8, "logical_cpus": 16,
    "duckdb_mem_limit_mb": 6070, "duckdb_threads": 2, "process_rss_mb": 3601.82,
    "system_ram_pct": 82.0, "pressure_level": "CRITICAL", "high_pressure_warning": false, "pytest_workers": 8
  }
}
```

---

## 3. Day-1 CAS 2.0 & 3:45 PM F&O Close Audit (`15:15–15:46 IST`, post-`14:21` restart `PID 14868`)

1. **Fyers WebSocket & TBT Tick Continuity Through `15:45 IST`:**
   - **Verified continuous F&O `WS_TICK` flow past `15:30` through `15:45 IST`** in `data/warehouse/date=20261207/parts/` (`1,884` F&O dirs, `471` EQ dirs):
     - NFO examples: `NSE_BANKNIFTY26DEC63000CE` (`1,148` ticks `15:15–15:30`, `1,218` ticks `15:30–15:45`, `max=15:44:59`), `NSE_BANKNIFTY26DEC63000PE` (`1,344` / `1,438`, `max=15:45:00`), `NSE_BANKNIFTY26DEC63100CE` (`1,011` / `737`, `max=15:45:02`), `NSE_BANKNIFTY26DEC63400PE` (`1,188` / `1,263`, `max=15:45:00`).
     - BFO examples: `BSE_SENSEX26D1083000CE` (`913` / `1,177`, `max=15:45:11`), `BSE_SENSEX26D1083300CE` (`1,021` / `1,228`, `max=15:45:03`).
   - Fyers TBT 50-depth workers `0–2` stayed `CONNECTED` (`last_packet_at` `15:56:50–15:58:40 IST`); Fyers `circuit_breaker="CLOSED"`, `daily_429_strikes=0`, `ws_manager.total_subscribed=265` (`by_purpose: FNO_STOCK=214, OPTION_GRID=25, INDEX=18, EXPOSURE=4, CONTEXT_CASH=4`).
   - `/skills/quant/cas-regime/NIFTY` confirmed `segment_close="15:45:00"`, `entry_cutoff="15:30:00"`, `allow_new_entry=false`.
   - *(Note: `market_data.db` `raw_market_ticks` only records the Flattrade stream—`74,732` rows—which dropped to `INDIAVIX`/indices after `15:30` when Flattrade WS hit `code 1000`/`ping/pong` timeouts; Fyers WS writes to `MarketMatrix` + `TickWarehouse` Parquet.)*
2. **Backend Errors & Anomalies After `14:21:00 IST` Restart (`.logs/backend_err.log` & `/api/system/health-hub`):**
   - **0** `database is locked` errors.
   - **0** unhandled Python `Traceback`s.
   - **0** queue drops or `queue_age_alerts` (`overall_status="HEALTHY"`).
   - **0** Fyers WS disconnect/reconnect storms (`fyers` `error_count=0` in `provider_health`).
   - Non-fatal warnings logged in `15:15–15:46 IST`: `AutoAlertEngine` 45s scan cycle timeouts (`15:29:08`, `15:40:06`, plus `15:47:25` IST), Flattrade WS `ping/pong` & `code 1000` (`15:28:53`, `15:30:07` IST), 3 Flattrade `SCANNER_QUOTE` rate-gate timeouts (`15:15:34`, `15:30:31` IST), and expected `FAK96230` missing cash baseline warning.
3. **`execution_tco_logs` Count Today (`~/.trading_platform/orders.db`):**
   - `685` total rows (`mode='REPLAY'` only); **`0` `PAPER` or `SHADOW` trades logged today (`2026-12-07`)**.

---

## 4. Targeted Safety & Regression Check Results

- **Python (`pytest` Batch 1 — Safety Guards + `2026-12-07` Touched Suites):**
  - `tests/test_verified_market_safety.py`, `tests/test_system_invariants_guard.py`, `tests/test_websocket_reconnect_safety.py`, `tests/test_phase6_graduation_gate.py`, `tests/test_universe_depth_radar.py`, `tests/test_live_incidents_rca_20261207.py`, `tests/test_stale_intraday_ohlcv_rca.py`, `tests/test_signal_validity_and_pullback_rca.py`, `tests/test_phase4_ws_tbt_hotpath.py`, `tests/test_phase3_cache_and_oms_durability.py`
  - **Result:** **`91 passed, 0 failed`** in `80.28s` (`1` unrelated `opentelemetry._logs` deprecation warning).
- **Python (`pytest` Batch 2 — Remaining Modified Suites Since `cc29ac8`):**
  - `tests/test_market_matrix.py`, `tests/test_fyers_quote.py`, `tests/test_fyers_token_resilience.py`, `tests/test_broker_flattrade.py`, `tests/test_incident_rca_20261130.py`, `tests/test_vwap_session_cache.py`, `tests/test_technical.py`
  - **Result:** **`112 passed, 0 failed`** in `14.85s` (**`203 passed, 0 failed` total Python tests**).
- **Frontend (`vitest` — Touched OpsDeck UI Specs):**
  - `macos-app/src/__tests__/opsGraduationTelemetryPanel.test.jsx` (`3`), `macos-app/src/__tests__/opsDeckDepthRadar.test.jsx` (`8`), `macos-app/src/__tests__/useApiTimeout.test.jsx` (`4`)
  - **Result:** **`3` files / `15 passed, 0 failed`** in `10.34s`.
