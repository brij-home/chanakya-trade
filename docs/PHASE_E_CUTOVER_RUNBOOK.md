# Phase E — Local-Laptop Static-IP Cutover & Stage-1 Live Runbook

**Status:** Owner-Gated Tooling Implemented (`LIVE_EXECUTION_QUALIFIED` stays **UNSET** until all prerequisites turn green).  
**Scope:** Strictly owner-controlled transition from live-hours `SHADOW` burn-in to **Stage-1 `1`-minimum-lot live options execution** with `ZERO_FUTURES_POLICY=ON`.

---

## 1. Mandatory Pre-Cutover Prerequisites (Must All Pass First)

Before arming `LIVE_EXECUTION_QUALIFIED=1`, verify every item below passes honestly without mock overrides:

1. **SEBI Algo App ID (`*-200`):**
   - Set `FYERS_APP_ID` to your SEBI-registered live Algo App ID ending in `-200` (not `-100`).
2. **Static IPv4 Whitelisting (Home Split-Tunnel Proxy OR Direct ISP Static IP):**
   - Set `FYERS_STATIC_IP=<your_whitelisted_ipv4>` (and optionally `FYERS_BACKUP_STATIC_IP=<backup_ipv4>`).
   - If running on home dynamic broadband, set `FYERS_ORDER_PROXY_URL=http://<user>:<pass>@<mumbai_static_vm>:8888` (or `socks5://...`).
   - Fyers order REST calls automatically enforce `is_async=False` whenever `FYERS_ORDER_PROXY_URL` is active, routing order placement strictly through the static IP while keeping WebSocket market data and DuckDB/Parquet downloads direct.
3. **Live-Hours `SHADOW` Burn-In Proof (`>= 30` Non-Replay Trades & Clean Reconciliations):**
   - Complete at least `30` live-hours `SHADOW` / `SIMULATE` trades persisted in `execution_tco_logs` (`mode != 'REPLAY'`) with average slippage `<= 25 bps` and net TCO `<= 45 bps`.
   - Complete at least `1` clean `BROKER_RECONCILIATION` run in `reconciliation_logs` with zero discrepancies (`0` mismatches).
   - Ensure RED queue telemetry (`market/websocket.py` + `market/event_bus.py`) has observed clean samples with zero `database is locked` errors.
4. **Alpha Sleeve Qualification Gate:**
   - Untrained or parked sleeves (`PARKED_UNQUALIFIED`, PF `< 1.35`) remain blocked by `alpha/live_bridge.py` (`ALPHA_SLEEVE_<NAME>_ENABLED=false`).
   - Only deploy strategies explicitly promoted (`PROMOTED_SHADOW`) or approved for Stage-1 micro-live observation.

---

## 2. Read-Only Cutover Readiness Check

Run the owner verification CLI (strictly read-only; never modifies `LIVE_EXECUTION_QUALIFIED`):

```powershell
.venv\Scripts\python.exe -m scripts.phase_e_cutover_check
```

- Output field `"verdict"` MUST read `"CUTOVER_READY"` (`"cutover_ready": true`) before proceeding.
- If `"verdict": "BLOCKED_PREREQUISITES"`, resolve every item listed under `"blockers"` and re-run.
- Optional strict exit code (`2` when blocked): `.venv\Scripts\python.exe -m scripts.phase_e_cutover_check --strict-exit`.

---

## 3. Stage-1 Live Rollout Controls (First `10` Live Sessions)

Even after the owner explicitly exports `LIVE_EXECUTION_QUALIFIED=1` and `ALLOW_LIVE_TRADING=1`:

1. **`1`-Minimum-Lot Ceiling (`engine/stage1_live_guard.py`):**
   - Wired directly into `validate_pretrade` (`enforce_stage1_lot_cap=True` on live `execute_order_intent`).
   - Blocks any derivative entry exceeding `STAGE1_LIVE_MAX_LOTS` (default `1` lot) until `10` consecutive clean `16:00 IST` live sessions are recorded in `stage1_rollout.db` (`stage1_live_sessions`).
   - Closing exits, hedges, and stop-loss unwinds (`SL`, `SL-M`, `SELL` flattening held long, `BUY` covering short) ALWAYS remain exempt so risk exits are never blocked.
2. **Single-Sleeve Lock (Optional / Recommended):**
   - Set `STAGE1_ALLOWED_SLEEVE=<SLEEVE_NAME>` (for example `VRP`) to prevent simultaneous multi-sleeve live exposure during Stage 1.
3. **`ZERO_FUTURES_POLICY=ON`:**
   - Index/stock futures entries remain strictly blocked during Stage 1 options validation.
4. **Windows Sleep & Power Protection:**
   - Launch FastAPI via `scripts/local_supervisor.py` (`08:45–15:50 IST` wake-lock + AC/battery guard pausing new entries below `25%` battery while keeping exits active).

---

## 4. Daily `16:00 IST` Contract-Note vs TCO Reconciliation

- Run automatically inside `engine/alert_postmortem_runner.py::run_eod_alert_postmortems()` when `TRADING_MODE` is `EXECUTE`/`LIVE`, or invoke directly via `engine/contract_note_reconciler.py::reconcile_contract_note_vs_tco(...)` (including `parse_contract_note_csv(...)` for Fyers contract-note CSV uploads).
- Each reconciled live session writes `DATA_ROOT/postmortem/contract_note_recon_<YYYYMMDD>.json` and updates `stage1_live_sessions`.
- **Clean streak criteria:** matching trade counts (`contract_note_trades == tco_logged_trades > 0`), slippage divergence `<= 5.0 bps`, and charges divergence `<= INR 25.0`. Any `MISMATCH` immediately resets `consecutive_clean_sessions` back to `0`.
- Only after `consecutive_clean_sessions >= 10` (`stage1_graduated = true`) should the owner review scaling beyond `1` minimum lot.
