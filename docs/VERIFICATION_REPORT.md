# ChanakyaTrade Post-Phase-6 Verification & Runtime Wiring Audit

**Audit Date:** 2026-12-05 IST  
**Active Branch / HEAD:** `feat/phase-6-graduation-and-ops-gate` @ `d890b92` (`d890b92a21a60d0ecc595a72c0973292760cdeaa`)  
**Python Environment:** Locked project `.venv` (Python `3.13.15`)  
**Audit Posture:** Strict Read-Only Forensic Audit — zero production patches applied during verification.

---

## 1. Git Topology Check

`git status` reported a clean working tree (`nothing to commit, working tree clean`) on `feat/phase-6-graduation-and-ops-gate`.

### Commit Chain (`8bb4a11..d890b92`)
```text
* d890b92 feat(phase-6): paper-to-live graduation scorecard, read-only graduation API/MCP, routing teardown fix, and audit summary
* fadc897 feat(phase-5): multi-sleeve portfolio allocator, RED/queue-age observability, and read-only MCP diagnostics
* ed2b248 feat(phase-4): execution alpha SOR, Feb 2027 CAS OMS carry-over, TCO attribution, and expiry ELM spread margin
* cccdc8f feat(phase-3): causal alpha factory (regime_hmm, vrp, dispersion, pairs_kalman, lgbm meta_model)
* 07f318a feat(phase-2): duckdb parquet lake, typed event bus, zero-lookahead backtest & causal features
* 194ec7c feat(phase-1b): runtime hardening, <=8 OPS queue, DB unification, 5-tier breakers & hygiene
* 8bb4a11 fix(safety): phase 1a pre-monday SEBI compliance and OMS hotfixes
* 79df35c test(calibration): align 5 stale tests with 30m coil, 45% cushion, and trigger-anchor risk
```

- All Phases 1A–6 commits sit linearly atop `79df35c` on one continuous, clean branch (`feat/phase-6-graduation-and-ops-gate`).
- Git topology is clean and fast-forward-ready if you choose to fast-forward `main` / tag `v2026.12-shadow-rc1` after deciding on the runtime wiring and 4 regression items documented in Sections 2–5.

---

## 2. Full Regression Suite & Frontend Checks (Zero Skipping)

### 2.1 Backend Full Pytest Run
- **Command:** `.venv\Scripts\python.exe -m pytest -q --tb=line -n 4`
- **Totals:** **`6,469 passed, 4 failed, 0 skipped, 29 warnings`** out of **`6,473` collected items** in **`500.74s (0:08:20)`** (`99.94%` pass rate).

#### Exact 4 Failures Observed
1. [`tests/test_incident_fixes_20261117.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/tests/test_incident_fixes_20261117.py#L413)::`test_speculative_pre_scrutiny_family_cache_hit`  
   `AssertionError: Breakout scrutiny took 11.63ms, expected < 10ms via speculative cache` *(wall-clock threshold jitter under 4-worker contention)*.
2. [`tests/test_index_proximity.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/tests/test_index_proximity.py#L115)::`test_camarilla_h4_proximity_call`  
   `AssertionError: assert 83 >= 85` *(AutoAlert `confidence=83`)*.
3. [`tests/test_index_proximity.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/tests/test_index_proximity.py#L165)::`test_day_high_proximity_call`  
   `AssertionError: assert 83 >= 85` *(AutoAlert `confidence=83`)*.
4. [`tests/test_phase5_portfolio_telemetry_mcp.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/tests/test_phase5_portfolio_telemetry_mcp.py#L150)::`test_observability_trace_span_red_and_queue_age`  
   `AssertionError: assert 'LIVE-QUAL-BLK' is None` *(genuine worker-level contextvar leak from [`engine/order_lifecycle.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/order_lifecycle.py#L2167) during `tests/test_oms_chaos_recovery.py`, where `execute_order_intent` calls `set_correlation_context(...)` without a `finally: clear_correlation_context()`)*.

### 2.2 Frontend Checks (`macos-app/`)
| Check | Command (`macos-app/`) | Result | Details |
| :--- | :--- | :--- | :--- |
| **Vitest** | `npm.cmd test` (`vitest run`) | **PASS** (`0`) | **`33/33` files passed, `334/334` tests passed** in `171.14s` |
| **TypeScript** | `npm.cmd run typecheck` (`tsc --noEmit`) | **PASS** (`0`) | Zero type errors |
| **React Hooks** | `npm.cmd run lint:hooks` | **PASS** (`0`) | `0` Rules-of-Hooks violations across `165` files |
| **Biome Lint** | `npm.cmd run lint:biome` | **UNABLE TO RUN** (`-1073741502`) | Native Windows `@biomejs/cli-win32-x64` binary exited with `0xC0000142` DLL initialization status on host PowerShell |

*(Note: Standard PowerShell `npm` script execution is blocked by Windows `ExecutionPolicy`; invoked via `npm.cmd`.)*

---

## 3. Live Runtime Wiring Audit (Connected vs Unwired Islands)

| Subsystem | Actual Runtime Call Chain Observed | Status | Honest Gap Finding |
| :--- | :--- | :--- | :--- |
| [`market/event_bus.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/event_bus.py) ↔ [`market/websocket.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/websocket.py) & [`engine/auto_alert_engine.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/auto_alert_engine.py) | Producers wired: [`market/websocket.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/websocket.py#L1705) pushes `TickEvent`/`DepthEvent`, [`market/fyers_order_stream.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/fyers_order_stream.py#L359) pushes `OrderUpdateEvent`, [`engine/options_replay.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/options_replay.py#L1682) pushes `BarEvent`/`OptionChainEvent`. `auto_alert_engine.py` only publishes outbound SSE via `web.sse.event_bus`. | **HALF-WIRED** | Producer + replay parity exist; **`auto_alert_engine.py` does NOT subscribe/consume from `market.event_bus` yet** (no live event-bus consumer loop). |
| [`storage/market_lake.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/storage/market_lake.py) ↔ downloader & backtesters | [`engine/historical_warehouse.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/historical_warehouse.py#L774) calls `get_market_lake().upsert_bars(...)`; [`engine/options_replay.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/options_replay.py#L1683) calls `session_regime_tag_for_date(...)`. `engine/backtest.py` and `engine/backtest_vectorized.py` default `execute_on_next_bar=True` and call `market.history.get_ohlcv`. | **PARTIALLY WIRED** | Downloader (`historical_warehouse.py`) and `options_replay.py` use `market_lake`; **`backtest.py` & `backtest_vectorized.py` still read via `market.history.get_ohlcv` / `yfinance_provider` without hitting `DuckDBMarketLake` directly.** |
| [`alpha/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/alpha/__init__.py) (`regime_hmm`, `vrp`, `dispersion`, `pairs_kalman`, `meta_model`, `portfolio_allocator`) ↔ live pipeline | [`alpha/portfolio_allocator.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/alpha/portfolio_allocator.py) is wired read-only to [`agent/tools.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/tools.py#L3116) and [`web/mcp.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/mcp.py#L380). Zero imports of `regime_hmm`, `vrp`, `dispersion`, `pairs_kalman`, or `meta_model` in `auto_alert_engine.py` or `engine/detectors/`. | **ISLAND (RESEARCH-ONLY)** | **`alpha/` core sleeves & LGBM meta-model are self-contained and tested in `test_phase3_alpha_factory.py`, but NOT wired into live signal/detector generation.** |
| [`engine/smart_order_router.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/smart_order_router.py), [`engine/margin_engine.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/margin_engine.py) ↔ [`engine/order_lifecycle.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/order_lifecycle.py) & `pretrade.py` | [`engine/pretrade.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/pretrade.py#L767) calls `calculate_order_margin` (enforcing SEBI 2% expiry ELM) and `_gate_cas_window_transition`. `CARRIED_TO_CAS` & stream reconciliation live inside `order_lifecycle.py`. However, `execute_marketable_limit_chase`, `calculate_spread_margin`, and `record_execution_tco` have no automatic callers in `order_lifecycle.py` / `brokers/fyers.py` / `pretrade.py`. Also `observability.record_queue_sample()` has zero live producers (verified by `"queues": {}` in boot probe). | **PARTIALLY WIRED** | **CAS transitions & single-leg expiry ELM are live-wired; `record_execution_tco` on fill ingestion, `calculate_spread_margin` on multi-leg margin, `execute_marketable_limit_chase` on Fyers execution, and `record_queue_sample` remain manual/unwired.** |
| [`engine/graduation_gate.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/graduation_gate.py) ↔ `/api/system/graduation` & Electron UI | Wired to [`web/api.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/api.py#L1703), [`agent/tools.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/tools.py#L3140), and [`web/mcp.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/mcp.py#L382). Zero references inside `macos-app/src/`. | **BACKEND/MCP WIRED; UI UNWIRED** | **Backend API & MCP are live and verified; `macos-app` OpsDeck does not render `/api/system/graduation` or `/api/system/telemetry-red` yet.** |

---

## 4. Live Boot Smoke Test (`OBSERVE` / `SHADOW` Mode on `127.0.0.1:8765`)

- **Command:** Booted `uvicorn web.api:app --host 127.0.0.1 --port 8765` under `.venv` with `TRADING_MODE=OBSERVE`.
- **Canonical `DATA_ROOT` Check:** `app_data_dir = C:\Users\brije\.trading_platform` (`assert_single_data_root(raise_on_shadow=False)` returned `{"canonical_root": "C:\\Users\\brije\\.trading_platform", "shadows": [], "ok": true}`).
- **SQLite Lock Scan:** `LOCK_MATCHES=0` (zero `database is locked` or `OperationalError` messages in stdout/stderr).

### Verbatim Endpoint Responses (`HTTP 200 OK`)

#### `GET /api/mode`
```json
{"mode":"DEMO","backend_mode":"OBSERVE","allowed_modes":["DEMO","PAPER","LIVE"],"description":"Read-only market observation mode. All order mutations blocked.","discovery_policy":{"profile":"FNO_ONLY","discovery_segments":["FNO_INDEX","FNO_STOCK"],"priority":["EXISTING_EXPOSURE","FNO_INDEX","FNO_STOCK","CONTEXT","RESEARCH"],"existing_exposure_monitoring":"UNRESTRICTED_BY_FOCUS"}}
```

#### `GET /api/reconciliation`
```json
{"status":"UNAVAILABLE","reason":"Reconciliation requires an explicit local opening-cash baseline and persisted execution ledger for account FAK96230.","broker_positions":[],"broker_cash":0.0,"internal_positions":null,"internal_cash":null,"broker_account_id":"FAK96230","broker_snapshot_at":"2026-12-05T11:52:34.549218+00:00","correlation_id":"reconciliation-1796471554442-3ca0d80c"}
```

#### `GET /api/system/graduation`
```json
{"evaluated_at":"2026-12-05T11:52:35.161474+00:00","owner_live_flag_set":false,"owner_allow_live_env":false,"zero_futures_policy_active":true,"can_unlock_live_options":false,"can_unlock_futures":false,"overall_qualified":false,"blockers":["Need >= 1 clean broker reconciliation(s); found 0","Shadow TCO parity unmet: trades=0/30, slip=0.0bps, tco=0.0bps","SEBI LIVE preflight failed: SEBI Whitelisted Static IP, Daily 2FA Session Readiness"],"checks":[{"check_id":"oms_schema_and_clean_inflight","passed":true,"required_for_live_options":true,"required_for_futures":true,"summary":"Orders SQLite WAL v3+ schema and zero unresolved inflight/frozen intents","details":{"db_schema_version":3,"code_schema_version":3,"hanging_inflight_orders":0}},{"check_id":"independent_reconciliation_history","passed":false,"required_for_live_options":true,"required_for_futures":true,"summary":"Zero-mismatch independent broker vs local ledger reconciliation log","details":{"total_logs_inspected":0,"clean_reconciliations":0,"required":1}},{"check_id":"execution_tco_slippage_parity","passed":false,"required_for_live_options":true,"required_for_futures":true,"summary":"Verified shadow/paper Implementation Shortfall & Fyers Prime TCO bounds","details":{"trade_count":0,"required_trades":30,"avg_slippage_bps":0.0,"max_avg_slippage_bps":25.0,"avg_total_tco_bps":0.0,"max_avg_tco_bps":45.0}},{"check_id":"alpha_purged_oos_validation","passed":true,"required_for_live_options":false,"required_for_futures":true,"summary":"Purged OOS LightGBM meta-model beat baseline Brier on >=30 samples & >=2 folds","details":{"evaluated":false}},{"check_id":"sebi_algo_static_ip_2fa_preflight","passed":false,"required_for_live_options":true,"required_for_futures":true,"summary":"SEBI -200 Algo App ID, whitelisted Static IPv4 egress, and 06:30 IST 2FA session readiness","details":{"checks":[{"name":"SEBI Registered Algo App ID","passed":true,"status":"PASS","message":"Verified SEBI-registered Fyers Algo App ID (*-200).","details":{"suffix":"-200","is_algo_registered":true}},{"name":"SEBI Whitelisted Static IP","passed":false,"status":"FAIL","message":"FYERS_STATIC_IP is unset. LIVE arming blocked; SHADOW / DATA_ONLY mode allowed (local dev workstation detected or unconfigured VM).","details":{"configured_ip":null,"egress_ip":null,"environment":"LOCAL_OR_UNCONFIGURED"}},{"name":"Daily 2FA Session Readiness","passed":false,"status":"WARN","message":"No Fyers broker session loaded; morning 2FA authentication required before live open.","details":{"authenticated":false,"as_of_ist":"2026-12-05T17:22:35.159562+05:30"}}]}},{"check_id":"observability_queue_age_clean","passed":true,"required_for_live_options":true,"required_for_futures":true,"summary":"Zero active RED queue-age saturation alerts","details":{"queue_age_alerts":[],"red_status":"HEALTHY"}}]}
```

#### `GET /api/system/telemetry-red`
```json
{"red":{"as_of":"2026-12-05T11:52:35.193427+00:00","window_seconds":900.0,"total_events":146,"by_journey":{"options_chain":{"count":3,"rate_per_sec":0.0033,"error_count":0,"error_rate_pct":0.0,"p50_ms":319.423,"p95_ms":319.423,"p99_ms":319.423},"quote_fetch":{"count":143,"rate_per_sec":0.1589,"error_count":0,"error_rate_pct":0.0,"p50_ms":0.012,"p95_ms":135.937,"p99_ms":191.782}},"by_provider":{"fyers":{"count":143,"rate_per_sec":0.1589,"error_count":0,"error_rate_pct":0.0,"p50_ms":0.012,"p95_ms":135.937,"p99_ms":191.782},"internal":{"count":3,"rate_per_sec":0.0033,"error_count":0,"error_rate_pct":0.0,"p50_ms":319.423,"p95_ms":319.423,"p99_ms":319.423}},"queues":{},"queue_age_alerts":[],"overall_status":"HEALTHY"},"slos":{"as_of":"2026-12-05T11:52:35.193668+00:00","uptime_seconds":9.2,"journeys":{"quote_fetch":{"journey_id":"quote_fetch","description":"Live quote retrieval for a single instrument","total_measurements":143,"availability_pct":100.0,"slo_availability_target":98.0,"p95_latency_ms":135.93710004352033,"p99_latency_ms":191.7822000104934,"slo_p95_target_ms":1000.0,"slo_p99_target_ms":2500.0,"error_budget_consumed_pct":0.0,"slo_breach":false,"status":"OK"},"options_chain":{"journey_id":"options_chain","description":"Options chain fetch and validation","total_measurements":3,"availability_pct":100.0,"slo_availability_target":98.0,"p95_latency_ms":null,"p99_latency_ms":null,"slo_p95_target_ms":6000.0,"slo_p99_target_ms":10000.0,"error_budget_consumed_pct":0.0,"slo_breach":false,"status":"OK"}},"overall_status":"OK"},"readiness":{"status":"ready","checks":{"provider_health":"pass","unhealthy_providers":[],"degraded_providers":[],"open_circuit_breakers":[],"rate_quota_exhausted":false,"emergency_lockout":false},"timestamp":"2026-12-05T11:52:35.193764+00:00"}}
```

---

## 5. Actionable Defect & Wiring Gap List (Awaiting Approval Before Patching)

1. **Bug — Correlation Context Leak in [`engine/order_lifecycle.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/order_lifecycle.py#L2167):**  
   `execute_order_intent` calls `set_correlation_context(...)` without restoring/clearing on exception or return, leaking `LIVE-QUAL-BLK` into subsequent worker tests (`test_phase5_portfolio_telemetry_mcp.py::test_observability_trace_span_red_and_queue_age`).
2. **Pre-existing/Confidence Failures in `test_index_proximity.py` & Timing Jitter in `test_incident_fixes_20261117.py`:**  
   `test_camarilla_h4_proximity_call` and `test_day_high_proximity_call` obtained confidence `83 < 85`; `test_speculative_pre_scrutiny_family_cache_hit` measured `11.63ms > 10ms` under 4-worker parallel load.
3. **Runtime Wiring Gaps (Modules built & unit-tested, pending hot-path hookup):**
   - Call `record_execution_tco(...)` inside fill ingestion (`ingest_broker_executions`) in `engine/order_lifecycle.py`.
   - Emit `record_queue_sample(...)` periodically from `market/event_bus.py` / `auto_alert_engine.py` so `/api/system/telemetry-red` `queues` populates live.
   - Connect `market/event_bus.py` consumer hooks in `auto_alert_engine.py` and `storage/market_lake.py` reader hooks in `engine/backtest.py` / `engine/backtest_vectorized.py`.
   - Decide whether to wire `alpha/` sleeves into live radar/scrutiny (subject to Phase 3 OOS held-out evidence gates) and `calculate_spread_margin` / `execute_marketable_limit_chase` / OpsDeck UI panels for `/api/system/graduation` & `/api/system/telemetry-red`.
4. **Windows Host Environment Note:** `biome lint` native binary returned `0xC0000142` under current host shell; verify/reinstall `@biomejs/cli-win32-x64` or run in CI Linux container before tagging if Biome gating is required locally.
