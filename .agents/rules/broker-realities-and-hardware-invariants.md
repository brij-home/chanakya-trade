---
trigger: model_decision
description: "Apply when working on broker integrations, Fyers Prime limits/TBT/OrderSocket, Flattrade failover, rate gates, or market feeds."
---

# Broker Realities, Data Stream Invariants & Zero-Hallucination Contracts

> **CRITICAL INVARIANT**: Real capital is at stake. Trading decisions, alert generation, stop losses, and market breadth must NEVER be predicated on unverified broker capabilities, aspirational docstrings, or imaginary APIs.

---

## 1. Verified Broker Capabilities & Hard Limits

### Active Broker Scope & Disabled-Adapter Guardrail (MANDATORY)
- **Active Production Stack**: Only **Fyers Prime (`FYERS_PLAN=PRIME`)** (primary data/execution) and **Flattrade Pi Connect v2** (secondary hot standby failover) are active.
- **Disabled / Legacy Broker Exclusion**: Do **NOT** modify inactive/disabled broker adapters or their dedicated transports (`brokers/mstock.py`, `market/mstock_websocket.py`, `brokers/zerodha.py`, `brokers/angelone.py`, `brokers/upstox.py`, `brokers/dhan.py`, `brokers/groww.py`, `brokers/stoxkart.py`, `brokers/kotak.py`) during cross-cutting grep sweeps, refactors, or incident fixes unless the user explicitly asks to edit that specific broker.

### FYERS API v3 (Active Subscription: FYERS PRIME)
- **Rate Limits & Official API Categories (`FYERS_PLAN=PRIME` vs `STANDARD`)**:
  - Separate buckets in [`market/fyers_rate_gate.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/fyers_rate_gate.py) matching `https://fyers.in/api-docs/v3/getting-started/`:
    - **`DATA`** (`10 req/s`, `500 req/min`, `500,000 req/day` Prime [guarded `8/s`, `360/min`, `480k/day`]; `5/s`, `50/min`, `5,000/day` Standard): Quotes, Market Depth, Option/Futures Chains, Historical & Expired F&O Data (`5S..45S` seconds Prime-only `Last 30 days`, Daily `25+` yr / Intraday `5+` yr, Expired Daily `7+` yr), **Screeners** (`SCREENER`, capped `50/day` on Standard), and Market Status (`DATA_AUX`).
    - **`TRANSACTION` + `USER INFO`** (`10 req/s`, `500 req/min`, `500,000 req/day` Prime; `10/s`, `200/min`, `100,000/day` Standard): Execution (`ORDER` Priority 0: place/modify/cancel/exit/GTT/smart) and User Info (`TX_AUX` Priority 5: `multiorder/margin`, `span_margin`, holdings, reports, historical order/trade audits, price alerts).
  - **Anti-Block (`-429` / `429`) Shield**: Fyers blocks accounts for the rest of the day after >3 per-minute breaches. Unhinted SDK `-429`s trigger a 62s+ minute-window reset cooldown (single-counted inside `FyersCircuitBreaker` + persistent `daily_429_strikes` in `fyers_daily_quota.json`); Strike 2 sheds background `HISTORICAL`/`SCANNER_QUOTE`/`SCREENER`/`DATA_AUX`; Strike 3 engages rest-of-day `minute_shield_active` preserving `ORDER`/`URGENT_QUOTE` exits only.
- **Data Socket (`FYERS_PLAN=PRIME`)**:
  - Maximum **5,000 concurrent symbols** per user across **all** Data Socket connections combined (`L1_DATA` Ch11 + `DepthUpdate` Ch12 / `_depth_ws`; Standard is `100` symbols global). Exceeding per-user limits prevents socket establishment.
  - Streaming modes: Lite (`lite_mode=True`) and Full (`lite_mode=False` — OHLCV + 5-depth DOM).
  - Governed by `config.discovery_policy` (`FNO_ONLY` default): subscribe cleanly to active exposures, F&O options/futures, and read-only index constituent context without exhausting slots on unrelated cash-desk discovery.
- **Bulk Quotes API & Span/Multiorder Margin (`FYERS_PLAN=PRIME`)**:
  - Up to **1,000 symbols per REST request** (`quotes_v2` POST with URL-safe `<=300` GET `quotes` fallback; Standard is `50` symbols/request).
  - `check_order_margin()` (`POST /api/v3/multiorder/margin`) and `calculate_span_margin()` route via **`TX_AUX`** (`TRANSACTION` + `USER INFO`) and verify `fyers_circuit_breaker(CircuitPlane.EXECUTION)` before making external REST calls.
- **5-WebSocket Client Cap & Global Arbiter (`market/fyers_ws_arbiter.py`)**:
  - Fyers API v3 enforces a hard limit of **5 concurrent WebSocket connections** per client ID (`MAX_FYERS_WS_CONNECTIONS = 5`) across `FyersDataSocket`, `FyersOrderSocket`, and `FyersTbtSocket`.
  - Under `OBSERVE` / `SIMULATE` / unqualified live modes (`should_run_fyers_order_socket() == False`), `FyersOrderStreamManager` (`OrderSocket`) stays paused so active sockets stay at `<= 4/5` (`L1_DATA` + up to 3 `TBT` workers), reserving headroom for `L2_DEPTH`.
- **Fyers TBT 50-Depth WebSocket (`FYERS_PLAN=PRIME`)**:
  - Maximum **15 symbols** total (3 workers × 5 symbols each); strictly **NSE CM and NFO** only (does **NOT** support BSE `SENSEX`/`BANKEX` or MCX — BSE uses standard 5-depth DataSocket). Exposure registrations preempt discovery slots.
  - Live WebSocket `recv()` callbacks (`_handle_depth_update`) MUST stay non-blocking in RAM: use `get_tick_warehouse().record_tick_async(...)` (never synchronous `record_tick()`, which runs Parquet `flush()`/`os.fsync()` on socket threads), and never hold `_slots_lock` across `_depth_lock` or REST/sentinel enrichment inside `get_active_slots_status()`.
  - Passive `ATP_TEST_PROXIMITY` scouts and `/api/market/depth-radar` refreshes must be throttled and must only fill free TBT capacity without evicting warm scouts or triggering `UNSUB/SUB/SWITCH` cascades across all 3 workers.
- **RateLimits, Regulatory Blocks & Read-Only Surfaces**:
  - Enforce Fyers `-429` / HTTP `429` >3/day block hygiene via split `DATA` (`SCREENER`/`DATA_AUX`/Quotes/History/Chains) vs `TRANSACTION` (`ORDER`/`TX_AUX`) buckets (`market/fyers_rate_gate.py`), full 62s minute-window reset cooldowns, and Strike-3 emergency shedding. Transient `-360` micro-burst retry applies ONLY to `-360` screener calls (never `-429`/`429`).
  - Enforce Fyers Nov 18, 2026 BFO (BSE F&O) GTT `MARKET` order block; read-only Smart Orderbook visibility routes through `FyersAPI.get_smart_orders()` (`brokers/fyers.py` / `chanakya://fyers/smart-orders`).
- **OrderSocket & Expired F&O Research**:
  - `OrderSocket` (`market/fyers_order_stream.py`) reconciles into `engine/order_lifecycle.py` with strict `account_id` isolation when execution is qualified (`LIVE_EXECUTION_QUALIFIED=1`). Expired F&O endpoint supports research replay only (`RESEARCH_ONLY_EXPIRED_FNO`) without fabricating comparable constant-tenor IV rank.
- **What Fyers Prime Does NOT Provide (Thin Official-Exchange Hybrid Boundaries)**:
  - Does **NOT** provide a pre-aggregated Market Breadth API, Sector Heatmap API, server-computed session VWAP, NSE Clearing F&O Ban / FutEq `combineoi` MWPL table, Participant-Wise OI, Exchange holiday/CAS schedules, or confirmed NSE/BSE corporate filings (`event_risk_shield`).
  - Breadth/VWAP compute in-RAM (`MarketMatrix`), while exchange risk/eligibility metadata routes strictly through free official exchange sources (`market/fno_ban.py`, `engine/data_sync_scheduler.py`, `market/events.py`, `engine/event_risk_shield.py`) — never as unverified alpha or paid add-ons.

### FLATTRADE (Pi Connect v2 — Secondary Hot Standby & Divergence Watchdog)
- **Failover & Tick Feed**:
  - Decoupled from `FyersCircuitBreaker` trips in [`market/options.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/options.py) and `market/history.py`: serves secondary quotes/chains when Fyers trips or returns empty chains (`subscribe_websocket()`, token-to-symbol bridge, `TPSeries` interval table, fail-closed `[]` on missing spot).
- **Watchdog Integrity Rules (`market/feed_watchdog.py`)**:
  - Compare Fyers Primary vs Flattrade `HOT_STANDBY` strictly on matching instruments and timestamps (`DEFAULT_DIVERGENCE_BPS_THRESHOLD = 25.0`), preserving exact provider identities, provenance tags, and timestamps.
  - **NEVER** average incompatible sources, **NEVER** silently switch contracts/expiries, **NEVER** synthesize missing ticks, and **NEVER** trigger silent automatic live execution failover.
  - WebSocket tick payload provides: `lp`, `ap` (exchange intraday VWAP), `v`, `tbq`, `tsq`.
  - Does **NOT** provide server-side market breadth, heatmaps, or advance/decline metrics.

---

## 2. Single Source of Truth (SSOT) Invariants

1. **Market Breadth & Index Lead-Lag in RAM**:
   - `engine.market_matrix.MarketMatrix` computes breadth metrics in-RAM; `engine.feature_bus.compute_constituent_lead_lag()` computes read-only heavyweight impulse for `NIFTY` / `BANKNIFTY` without emitting cash setups under `FNO_ONLY`.

2. **Negative Invariants (Strictly Prohibited Assumptions)**:
   - NEVER claim or assume Fyers TBT provides universe-wide 50-depth order books across all 180+ stocks. It is capped at 15 symbols on Prime and strictly excludes BSE/MCX.
   - NEVER gate alert generation or stop-loss logic on the presence of Level-3 50-depth data for non-NSE symbols.
   - NEVER assume brokers provide server-side breadth or sentiment APIs.
   - NEVER edit disabled broker modules (e.g. `mstock_websocket.py`, `zerodha.py`, `angelone.py`) opportunistically during cross-cutting searches without explicit user instruction.
