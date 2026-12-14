# Phase D: Shadow Burn-In Readiness & Local-Laptop Chaos Drill Report

- **Generated At (IST):** `2026-12-05T19:45:30+05:30`
- **Branch:** `feat/phase-d-shadow-burnin-and-opsdeck`
- **Safety Posture:** `LIVE_EXECUTION_QUALIFIED` unset (`false`), `ZERO_FUTURES_POLICY=ON`, `TRADING_MODE=SIMULATE` (`PAPER`), `SMART_ORDER_ROUTER_ENABLED=1`

---

## 1. Completed Live Hot-Path Wiring (Verified)

1. **Smart Order Router (`execute_marketable_limit_chase`) Wired into OMS & Fyers Adapter:**
   - [`engine/order_lifecycle.py`](../engine/order_lifecycle.py): `_execute_via_marketable_limit_chase(...)` wraps naive `MARKET` single-slice submissions in both `PAPER` and `LIVE` modes behind `SMART_ORDER_ROUTER_ENABLED` (default `ON`), issuing tick-snapped marketable `LIMIT` orders bounded inside ±35 bps MPP cap while preserving fail-closed `REJECTED` (paper exception) and `UNKNOWN_FREEZE` (`LIVE` timeout/ambiguous ACK).
   - [`brokers/fyers.py`](../brokers/fyers.py): `FyersAPI.place_order(...)` applies an inline marketable-limit safety clamp (`type=1`, ±35 bps tick-snapped ceiling) whenever `order_type="MARKET"` is supplied with a reference price while `SMART_ORDER_ROUTER_ENABLED` is active.
2. **Read-Only OpsDeck Graduation & RED Telemetry Panel:**
   - [`macos-app/src/renderer/src/components/Views/ops/OpsGraduationTelemetryPanel.jsx`](../macos-app/src/renderer/src/components/Views/ops/OpsGraduationTelemetryPanel.jsx) wired into [`OpsDeckView.jsx`](../macos-app/src/renderer/src/components/Views/OpsDeckView.jsx) (`🏁 Graduation & Telemetry` tab).
   - Displays read-only `/api/system/graduation` & `/api/system/telemetry-red`: Shadow TCO `x / 30` progress bar, slippage/TCO bps, host RSS MB & `> 80%` system RAM pressure alert, SEBI Static IP preflight status, Alpha OOS Brier metrics, RED queue depth/age table, and the 6 graduation gates.
3. **Read-Only FYERS MCP & RED Telemetry in Briefings:**
   - [`engine/ops_telemetry_brief.py`](../engine/ops_telemetry_brief.py) wired into `08:45/09:10 IST` pre-market brief (`AutoAlertEngine.broadcast_premarket_strike_radar`) and `16:00 IST` EOD forensics scorecard (`engine/alert_postmortem_runner.py`). Uses zero write/mutation tools.
4. **Unattended Burn-In Supervisor & Crash Recovery Hardenings:**
   - [`scripts/shadow_burnin_runner.py`](../scripts/shadow_burnin_runner.py) prepares `PAPER`/`SHADOW` runtime env vars, initializes an explicit reconciliation baseline if absent, and delegates supervision to [`scripts/local_supervisor.py`](../scripts/local_supervisor.py).
   - Fixed [`scripts/local_supervisor.py`](../scripts/local_supervisor.py)`::run_post_crash_recovery()` and [`engine/order_lifecycle.py`](../engine/order_lifecycle.py)`::recover_stale_inflight_orders()` so non-live/unauthenticated broker sync unavailability (`SKIPPED_NO_BROKER`) no longer aborts stale in-flight SQLite WAL recovery during `PAPER`/`SHADOW` crash restarts.

---

## 2. Local Laptop Chaos Drills Executed (`2026-12-05`)

### Chaos Drill A — Mid-Spread Network Disconnect & Short-First Unwind (`PAPER` Mode)
- **Scenario:** Executed a 4-leg `IRON_CONDOR` (`NIFTY`, `75` qty) via `execute_defined_risk_spread`. After protective `BUY` hedges (`25300CE`, `24700PE`) and short `25100CE` (`SELL`) filled, simulated a 90-second network disconnect (`ConnectionError`) on the remaining `24900PE` (`SELL`) leg.
- **Verified Outcome:**
  - `SpreadExecutionResult.status == "LEGGING_FAILED_UNWOUND"`, `unwind_performed == True`.
  - Unwind order strictly covered filled short `NIFTY26DEC25100CE` (`BUY`, `75` qty) **FIRST** before touching protective `BUY` wings (`0` unhedged short legs).
  - Persistent `daily_mtm_snapshots` retained `high_water_mtm == 2000.0` and `tier_triggered == "TRAILING_LOCK_50PCT"` across simulated disconnect recovery.

### Chaos Drill B — Abrupt FastAPI Kill (`taskkill /F /T`) & Reboot Recovery
- **Scenario:** Spawned live `uvicorn web.api:app` on `127.0.0.1:8777` in `HEADLESS_DESK_MODE=1`, `TRADING_MODE=SIMULATE`, `SMART_ORDER_ROUTER_ENABLED=1` against isolated temp `DATA_ROOT`. Issued hard Windows termination `taskkill /F /T /PID <pid>` (`rc=0`), restarted `uvicorn`, and queried live HTTP endpoints + SQLite WAL stale-order recovery.
- **Verified Live JSON / Endpoint Telemetry:**
  - Pre-kill `/api/mode`: `mode="PAPER"`, `backend_mode="SIMULATE"`, `discovery_policy.profile="FNO_ONLY"`; Host RSS: `219.12 MB` (`62.0%` system RAM, `NORMAL`).
  - `taskkill /F /T` exit code: `0`.
  - Post-recovery `/api/mode`: `mode="PAPER"`, `HEADLESS_DESK_MODE=true`; Host RSS: `252.39 MB` (`63.0%` system RAM, `NORMAL`, DuckDB cap `1.5GB` / `4` threads).
  - Populated RED queues on recovery: `["ws_dispatch_queue", "ws_depth_queue", "market_event_bus"]` with `0` queue-age saturation alerts (`observability_queue_age_clean.passed == true`).
  - `oms_schema_and_clean_inflight.passed == true`; crash-stale `SUBMITTING` rows surfaced cleanly in `recover_stale_inflight_orders()["remaining_submitting"]` without SQLite lock errors.

---

## 3. Current Graduation Scorecard State & Live-Hours Burn-In Handoff

Because today (`2026-12-05`, Saturday) is a market-closed weekend and synthetic trades are **strictly prohibited** from being written into live `SHADOW` `execution_tco_logs`, live-hours market accumulation remains pending operator execution during active Indian market hours:

- **Snapshot at Report Time (`evaluate_live_graduation_scorecard(verify_live_sebi_preflight=True)`):**
  - `oms_schema_and_clean_inflight`: `PASS` (`schema_v=3`, `0` hanging inflight orders)
  - `alpha_purged_oos_validation`: `PASS` (`CALIBRATED`, `sample_count=110`, `oos_folds_evaluated=4`, `brier_score=0.2608 < baseline_brier=0.2640`)
  - `independent_reconciliation_history`: `FAIL` (`0/1` clean runs — pending daily live/paper reconciliation)
  - `execution_tco_slippage_parity`: `FAIL` (`0/30` live-hours `SHADOW`/`PAPER` trades)
  - `observability_queue_age_clean`: `NO_SAMPLES` (only populated while live server/streams run)
  - `sebi_algo_static_ip_2fa_preflight`: `FAIL` (`FYERS_APP_ID` `-200`, `FYERS_STATIC_IP`, and daily morning 2FA required before Phase E)
  - `owner_live_flag_set`: `false`, `zero_futures_policy_active`: `true`, `overall_qualified`: `false`

### Operator Unattended Live Burn-In Launch Command (5–7 Trading Days: Mon–Fri `08:45–15:50 IST`)

Run across at least **1 NSE Tuesday expiry + 1 BSE Thursday expiry** until `execution_tco_slippage_parity` reaches `>= 30/30` and daily reconciliations pass before requesting `PROCEED TO PHASE E`:

```powershell
.venv\Scripts\python.exe -m scripts.shadow_burnin_runner --opening-cash 500000 --headless --port 8765
```
