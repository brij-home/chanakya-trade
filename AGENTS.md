> **Current baseline (25 Nov 2026; updated 2 Dec 2026):** Read [`docs/SAFETY_CONTRACTS.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/docs/SAFETY_CONTRACTS.md) and [`docs/FNO_DESK_ROADMAP.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/docs/FNO_DESK_ROADMAP.md) before changes. Live order placement requires owner-controlled `LIVE_EXECUTION_QUALIFIED=1`. All tools/agents must preserve [`tests/test_verified_market_safety.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/tests/test_verified_market_safety.py) and [`tests/test_system_invariants_guard.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/tests/test_system_invariants_guard.py). Market-rule updates require a primary source and effective date.

# AGENTS.md — ChanakyaTrade Agent Guidelines

> Concise operational handbook for AI agents on `chanakya-trade` (kept under Antigravity's 24 KB per-file cap so zero rules are truncated). Domain runbooks live on-demand under [`.agents/skills/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills).

---

## 1. Project Overview & Component Map

**Owner focus (2 Dec 2026):** Prioritize NSE/BSE index options, then stock F&O during active derivative sessions, using **Fyers Prime (`FYERS_PLAN=PRIME`)** supplemented strictly by free authoritative exchange feeds (`market/fno_ban.py` FutEq `combineoi`, `engine/data_sync_scheduler.py` Participant OI, `market/events.py` NSE/BSE RSS, `engine/event_risk_shield.py`, and Flattrade standby guarded by `market/feed_watchdog.py`). `config.discovery_policy` defaults to `FNO_ONLY` for non-paper/explicit configs and `INDEX_GG4_DESK` for PAPER burn-in (`PAPER_BURN_IN_FOCUS_MODE`, also explicit `FNO_PRIORITY`, `BALANCED`), with no test-mode scope bypass. Preserve exit/lifecycle monitoring for existing exposure (retain unknown-purpose persisted subscriptions diagnostically until account reconciliation exists). Read-only cash context (`engine.feature_bus.compute_constituent_lead_lag`, frozen as `CAS_FROZEN` during Closing Auction windows per `market/rule_schedule.py`) may inform F&O edge (`engine/fno_edge_synthesis.py`) without creating a competing cash desk. Tools auto-register via `engine/skill_loader.py`; MCP exposes read-only Streamable HTTP at `/api/mcp`.

| Directory | Responsibility | Key Modules |
| :--- | :--- | :--- |
| **`agent/`** | Multi-agent funnel, debates, prompts, LLM routing | [`core.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/core.py), [`smart_funnel.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/smart_funnel.py), [`multi_agent.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/multi_agent.py), [`dag_orchestrator.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/dag_orchestrator.py), [`tools.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/tools.py) |
| **`analysis/`** | RRG, forensic accounting, DCF, SMC, OBI/VPIN, regime | [`technical.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/technical.py), [`dmi_filter.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/dmi_filter.py), [`order_flow.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/order_flow.py), [`market_structure.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/market_structure.py), [`forensic.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/forensic.py) |
| **`brokers/`** | Unified broker adapters (Fyers Prime + Flattrade standby) | [`session.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/brokers/session.py), [`fyers.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/brokers/fyers.py), [`flattrade.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/brokers/flattrade.py), [`mock.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/brokers/mock.py) |
| **`engine/`** | Alert bus, scrutiny, pretrade, OMS execution, sizing, replay | [`auto_alert_engine.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/auto_alert_engine.py), [`order_lifecycle.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/order_lifecycle.py), [`pretrade.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/pretrade.py), [`charges.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/charges.py), [`security_360.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/security_360.py) |
| **`market/`** | Feeds, schedules, rate gate, TBT/OrderSocket, Greeks, MWPL | [`rule_schedule.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/rule_schedule.py), [`instruments.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/instruments.py), [`ohlcv_utils.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/ohlcv_utils.py), [`fyers_rate_gate.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/fyers_rate_gate.py), [`fyers_order_stream.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/fyers_order_stream.py) |
| **`web/`** | FastAPI sidecar (port `8765`), OAuth, SSE, MCP Bridge | [`api.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/api.py), [`mcp.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/mcp.py), [`sse.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/sse.py), [`routers/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/routers) |
| **`app/` & `ui/` & `macos-app/`** | CLI/REPL, Textual TUI, React/Electron UI | [`app/main.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/app/main.py), [`ui/app.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/ui/app.py), [`macos-app/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/macos-app) |
| **`bot/` & `config/`** | Telegram delivery (`wait=True`, 429 backoff), SSOT config | [`bot/telegram_bot.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/bot/telegram_bot.py), [`config/constants.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/constants.py), [`config/paths.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/paths.py), [`config/credentials.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/credentials.py) |

---

## 2. Core Safety, Execution, Truthfulness & Quant Guardrails

### A. Execution, Credentials & Fail-Closed OMS
1. **Paper Default & Credentials**: `TRADING_MODE=PAPER` is default. Never commit `.env` or log secrets (`config/credentials.py`). Preserve SEBI IPv4 `socket.getaddrinfo` binding in [`app/main.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/app/main.py). Behavioral flags (loss streak ≥ 3, daily loss cap) trigger mindful coaching friction with double-confirmation, not silent deadlocks.
2. **Fail-Closed Order Lifecycle (`engine/order_lifecycle.py`)**:
   - `execute_order_intent()` MUST pass `assert_live_execution_allowed()` → supported-order-shape guard → pilot safety gate → `validate_pretrade()` BEFORE setting `SUBMITTING` or calling `get_execution_broker().place_order()`. Denied/unsupported shapes stay `CONFIRMED`.
   - Paper exceptions → `status=REJECTED` with genuine `rejection_reason` (never fake `FILLED_PAPER`). Ambiguous/timed-out live responses → `status=UNKNOWN_FREEZE` with `broker_order_id=None` (never fabricate `LIVE-XXXXXX` or `OPEN`).
   - `TRADING_MODE=EXECUTE` requires `ALLOW_LIVE_TRADING=1` and owner-controlled `LIVE_EXECUTION_QUALIFIED=1`. Live basket placement, freeze-limit slicing, and auto-protective GTT remain blocked pending durable child/fill/protection recovery.
   - Route supported modifications through OMS-owned `order_id` and central panic-exit (`PENDING_RECONCILIATION` until broker confirms flatness). Never call broker mutation APIs directly from Fyers routes or shadow pathways; every order writes immutable audit records to `orders.db` (`record_audit_event`, `_record_order_event`).
   - **Confirmation, Idempotency & Instrument Authority**: `PREVIEW` requires exact server `preview_hash` → `CONFIRMED` → atomic `SUBMITTING`. Use cryptographic random idempotency keys (no field-derived keys or `INSERT OR REPLACE`). Resolve venue/segment/holidays/spread protection server-side (`market/instruments.py`, `engine/pretrade.py`). Bind `fyers_order_stream.py` idempotently to `apply_fyers_stream_order_update()`, `apply_fyers_stream_trade_fill()`, and `recover_stale_inflight_orders()` with strict `account_id` isolation.

### B. Truthfulness, Provenance & Zero Hallucinations
3. **Mode Banner (`GET /api/mode`)**: Canonical map is strictly `OBSERVE → DEMO`, `SIMULATE → PAPER`, `EXECUTE → LIVE`. Never infer mode client-side or default unknown modes to `PAPER`.
4. **Security 360 (`engine/security_360.py`)**: Missing/zero live quote → `_status="UNAVAILABLE"`, `decision=None`, `methodology_lenses=[]`. `valuation_fair_value` comes from real DCF or `None` (`valuation_status="UNAVAILABLE"`, never `price * 1.15`). `forensic_status` comes from `audit_company_forensics(symbol)` (never hardcoded `"CLEAN"`).
5. **Reconciliation (`GET /api/reconciliation`)**: Broker side MUST call `get_execution_broker().get_positions()` and `get_funds()`. Internal side MUST use persisted fills + opening-cash baseline. Missing baseline/broker → `{"status": "UNAVAILABLE"}`. Include `broker_account_id`, `broker_snapshot_at`, `correlation_id`.
6. **Zero Fabrications & Honest Gaps**: Ground all signals in live feeds or verified quant models; tag provenance (`REAL/LIVE`, `OFF-MARKET/EOD`, `TEST`, `PARTIAL_DATA`, `RESEARCH_ONLY_EXPIRED_FNO`, `DEGRADED`, `UNAVAILABLE`). Missing live VIX (`>30s`) or feeds fail closed (never substitute `13.5`/`14.5`). Never use `except: pass`; catch explicit exceptions with structured logging.

### C. Market Rules, Lot Sizes & Quant Integrity
7. **Effective-Dated Market Hours (`market/rule_schedule.py`)**: Never hardcode `15:30`/`15:15` cutoffs. Use `derivative_close`, `cash_continuous_close`, `is_cas_window`, `closing_vwap_window`, `intraday_entry_cutoff`, `intraday_squareoff_cutoff` (Dec 7, 2026 CAS `15:30–15:40 IST`, non-expiring derivatives `15:45 IST`, expiring index `15:30 IST`, expiry VWAP `15:00–15:30`; MCX `23:30`/`23:55 IST`). Freeze cash context as `CAS_FROZEN` during CAS windows.
8. **SEBI Weekly Expiry & Canonical Lots (`market/instruments.py`)**: Only `NIFTY` (Tuesday) and `SENSEX` (Thursday) have weekly options; `BANKNIFTY`, `FINNIFTY`, `MIDCPNIFTY`, `BANKEX`, and single stocks are strictly monthly. Active lots via `STANDARD_LOT_SIZES` / `get_fno_lot_size(symbol, expiry_date=...)`: `NIFTY=65`, `BANKNIFTY=30`, `FINNIFTY=60`, `MIDCPNIFTY=120`, `SENSEX=20` (Nov/Dec 2026 expiries) / `25` (all Jan 2027+ expiries, BSE `20260930-58`), `BANKEX=30`. Charges via `engine/charges.py` (Apr 2026 STT: `0.05%` Fut sell, `0.15%` Opt sell/exercise).
9. **Actionable Blueprints & Risk Calibration**: Require `Entry`, structural `SL`, `T1 (+2R)`, `T2 (+4R)`, `Runner (+6R+)`, `R:R >= 1:3.0`, and immutable `no_chase_boundary`. Use `engine/dynamic_risk.py` + `engine/position_sizer.py` (50% expiry-week stock F&O discount, timeframe-agnostic ATR bounds, Taylor-expansion option SL, defined-risk spread when Spot SL >55 Nifty / >125 BankNifty pts or >28% option risk). Enforce tri-directional Bull/Bear/Neutral symmetry and `NO_TRADE`/`HOLD`/`BLOCKED` honesty.
10. **Quant Metrics, Microstructure & Freshness**: Never use raw daily RVOL before 14:00 IST; distinguish `tod_rvol`, `bar_rvol`, `hybrid_rvol`, and option contract turnover (`>= ₹2 Cr` stocks / `>= ₹10 Cr` index, `Vol/OI >= 1.0x`). Enforce causal VPIN (`>= 0.70` toxic veto/demote), 50-depth `multi_layer_obi`, CVD absorption, VWAP directional boundary (`0.08%–0.35%` retreat), 85% ADR exhaustion, Wide CPR (`>= 0.40%`), 4-pt `trap_invalidator.py`, 25-delta IV skew/VRP, `intermarket_transmission.py`, and `EpisodicTradeMemoryStore`. Enforce bar freshness (`<= 1.5×` interval / `90s`, `<= 60s` VWAP TTL, `15m` detector gate → `DATA_FEED_STALE`).
11. **Detector Circuit Breaker (`engine/detector_circuit_breaker.py`)**: `HALTED` suppresses alerts; `PROBATION` (`0.75×`) MUST survive downstream AI scrutiny. Forward-path calibration accepts terminal quoted observations with immutable entry/stop anchors only; positive edge/Kelly requires reconciled broker fills.

### D. Brokers, Alerts, Architecture & UI
12. **Fyers Prime & Flattrade Standby**: Split `DATA` vs `TRANSACTION+USER INFO` buckets in [`market/fyers_rate_gate.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/fyers_rate_gate.py); handle `-429`/`429` with >= 62s cooldown + Strike 2/3 shedding. Respect 5-WS cap (`MAX_FYERS_WS_CONNECTIONS=5`), 15-symbol NSE/NFO TBT non-blocking RAM callbacks, BFO GTT `MARKET` block, and read-only `get_smart_orders()`. Decouple Flattrade failover (`market/feed_watchdog.py`, 25 bps threshold); compute breadth in RAM (`MarketMatrix`); never edit disabled broker files opportunistically.
13. **Centralized Alerts & Identity**: Generate alert IDs exclusively via [`engine/alert_identity.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/alert_identity.py) (`aa-{type}-{symbol}[-{variant}]-{YYYYMMDD}`, never timestamps/UUIDs). Route all setups through `auto_alert_engine`/`alert_manager` with `alert.record_audit()`—zero shadow `send_push()` calls, zero inline startup migrations.
14. **SSOT Imports, Hygiene & Contract Parity**:
    - Import `IST`/`IST_ZONE` from [`config/constants.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/constants.py), paths from [`config/paths.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/paths.py), UTF-8 setup from [`config/encoding.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/encoding.py), indicators from [`analysis/technical.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/technical.py) and [`analysis/dmi_filter.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/dmi_filter.py), OHLCV normalization/session isolation (`ensure_tz_naive_index`, `normalize_ohlcv_df`, `isolate_session_bars`) from [`market/ohlcv_utils.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/ohlcv_utils.py), and `BoundedTTLCache`/`SingleFlightCache` from [`market/single_flight_cache.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/single_flight_cache.py).
    - Keep Python modules `< 800` lines; offload blocking work from FastAPI via `asyncio.to_thread`; wrap `httpx`/WS in context managers; implement `reset_all()` for persistent singletons; inspect exact signatures before editing; keep `web/openclaw.py`, FastAPI, and `web/mcp.py` in schema parity; enforce `tests/test_api_ui_contracts.py` and run targeted tests + live HTTP smoke before handoff.
    - UI: Bloomberg/TradingView dark density, tabular monospace, frictionless ticket drafting (`OrderDraft` only, never bypassing `PREVIEW -> preview_hash -> CONFIRMED -> SUBMITTING`), RCA-first fixes (never cosmetic UI patches).

---

## 3. LLM Model Hierarchy, Caching & Token Budgets

- **4-Stage Pre-LLM Filter**: Lockout Gate → TTL Dedup Cache → Deterministic Quant Gate → Pool Circuit Breaker. Never call LLMs on raw ticks.
- **Groq Defaults (`agent/core.py`)**: `qwen/qwen3.8-27b` (Fast-LLM, tool-calling), `openai/gpt-oss-120b` (Deep-LLM, pure text `<= 1.5k` tokens, zero tools), `openai/gpt-oss-20b` (fallback). Never reference deprecated `qwen/qwen3.6-27b`, `groq/compound-mini`, or `llama-3.3-70b-versatile`.
- **Other Providers**: Gemini (`gemini-3.8-flash`, `gemini-3.5-flash-lite` using `thinking_level`), Anthropic (`claude-sonnet-5-5`, `claude-haiku-5-5`), OpenAI (`gpt-6-luna` replacing `gpt-4o` ahead of 14 Jan 2027 shutdown), NVIDIA NIM, OpenRouter. Wrap futures in **18.0s timeouts** with deterministic quant fallbacks.
- **Token Budgets & Prompt Caching**: `alert_scrutiny=500`, `quick_scan=500`, `persona_agent=650`, debate rounds `550–650`, consensus `850`, synthesis `1200`. Keep static instructions/schemas first and dynamic timestamps/state at the tail to preserve prefix caching.

---

## 4. Environment & Rapid Iteration Commands (Windows PowerShell)

```powershell
# Detached background daemon (use ';' between PowerShell commands, npm.cmd for Node)
powershell -ExecutionPolicy Bypass -File scripts\service.ps1 -Action restart
powershell -ExecutionPolicy Bypass -File scripts\service.ps1 -Action status

# Targeted verification during active iteration (skip full validate_all.py on minor edits)
python -m pytest tests/test_verified_market_safety.py tests/test_system_invariants_guard.py -q
npm.cmd --prefix macos-app test -- --run

# Pre-push / explicit full gate only
python scripts/validate_all.py --fast
```

---

## 5. On-Demand Skills Directory

| Skill | File | Purpose |
| :--- | :--- | :--- |
| **Live Trading Execution** | [`live-trading-execution/SKILL.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills/live-trading-execution/SKILL.md) | OMS state machine, safety gates, `UNKNOWN_FREEZE`, reconciliation |
| **Alert System** | [`alert-system/SKILL.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills/alert-system/SKILL.md) | Alert lifecycle, 4-stage pre-LLM filter, detector registration |
| **Frontend Development** | [`frontend-development/SKILL.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills/frontend-development/SKILL.md) | React/Electron UI, Bloomberg tokens, SSE, Zustand, build |
| **Multi-Agent System** | [`multi-agent-system/SKILL.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills/multi-agent-system/SKILL.md) | Smart Funnel, personas, Dual-LLM routing, tool definitions |
| **Quantitative Analysis** | [`quantitative-analysis/SKILL.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills/quantitative-analysis/SKILL.md) | RRG, forensics, SMC, VPA, sizing, trade lifecycle |
| **FastAPI Sidecar** | [`fastapi-sidecar/SKILL.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills/fastapi-sidecar/SKILL.md) | REST endpoints, SSE streams, OAuth, OpenClaw/MCP bridges |
| **Broker Management** | [`broker-management/SKILL.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills/broker-management/SKILL.md) | Broker auth, OAuth callbacks, TOTP login, quote/order mapping |
| **Backtesting** | [`backtesting/SKILL.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills/backtesting/SKILL.md) | Vectorized & regime backtesting, options replay |
| **Strategy Supercharge** | [`strategy-supercharge/SKILL.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills/strategy-supercharge/SKILL.md) | 12-seat strategy council & anti-overfitting vetoes |
