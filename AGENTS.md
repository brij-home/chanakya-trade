> **Current safety & calibration baseline (25 November 2026; updated 2 December 2026):** Read `docs/SAFETY_CONTRACTS.md` and `docs/FNO_DESK_ROADMAP.md` before any change. They supersede older weekday, STT, session, synthetic-data, and one-lot-floor examples. Live platform order placement requires owner-controlled `LIVE_EXECUTION_QUALIFIED=1`; do not set it until the documented account-ledger, recovery, protection and broker acceptance criteria are complete. All AI tools/providers must preserve the behavioral release tests in `tests/test_verified_market_safety.py` and the invariant suite in `tests/test_system_invariants_guard.py`. Market-rule changes require a primary source and effective date; never change tests merely to preserve an obsolete assumption.

# AGENTS.md — ChanakyaTrade Agent Guidelines

> Operational handbook, architectural invariants, and institutional-grade standards for AI agents working in the `chanakya-trade` codebase.
> Deep domain runbooks are maintained on-demand under [`.agents/skills/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills).

---

<!-- TOC -->
- [1. Project Overview & Component Map](#1-project-overview--component-map)
- [2. Safety & Trading Guardrails (Core Invariants)](#2-safety--trading-guardrails-core-invariants)
- [3. LLM Model Hierarchy & Multi-Key Resilience](#3-llm-model-hierarchy--multi-key-resilience)
- [4. Environment & Common Commands](#4-environment--common-commands)
- [5. On-Demand Skills Directory](#5-on-demand-skills-directory)
<!-- /TOC -->

---

## 1. Project Overview & Component Map

**Owner focus (updated 2 December 2026):** Prioritize NSE/BSE index options, followed by stock F&O during active derivative sessions, using **Fyers Prime (`FYERS_PLAN=PRIME`) as primary market-data source** supplemented strictly by free authoritative exchange/regulatory feeds (`market/fno_ban.py` NSE FutEq `combineoi`, `engine/data_sync_scheduler.py` Participant OI, `market/events.py` NSE/BSE RSS filings, `engine/event_risk_shield.py`, and Flattrade standby guarded by `market/feed_watchdog.py`). Read `docs/FNO_DESK_ROADMAP.md` for the target policy and implementation checkpoint. `config.discovery_policy` is the discovery-scope authority; the default is `FNO_ONLY`, with explicit `FNO_PRIORITY` and `BALANCED` legacy/research profiles. Strict scope has no test-mode bypass. Preserve lifecycle/exit monitoring for existing exposure, including out-of-scope symbols. Persisted subscriptions with unknown exposure purpose are retained and exposed diagnostically until account-bound subscription purpose/reconciliation is implemented; do not claim complete resource exclusivity or deployment from the profile name. Context cash constituents (e.g. `engine.feature_bus.compute_constituent_lead_lag`, strictly frozen as `CAS_FROZEN` during Closing Auction windows per `market.rule_schedule`) may inform index/F&O signals read-only (`engine/fno_edge_synthesis.py`) without generating a competing cash-trading desk. Drop-in tools auto-register via `engine/skill_loader.py`, and MCP bridges expose read-only Streamable HTTP at `/api/mcp`. Do not add providers, LLMs or subscriptions as claimed alpha without held-out evidence.

`ChanakyaTrade` is an institutional-grade **AI-Powered Strategic Quant Terminal & Multi-Agent Intelligence** for Indian Markets (**NSE, BSE, NFO, BFO, MCX**).

| Directory | Responsibility | Key Modules |
| :--- | :--- | :--- |
| **`agent/`** | Multi-agent reasoning, smart funnel, screening & debates | [`smart_funnel.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/smart_funnel.py), [`multi_agent.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/multi_agent.py), [`dag_orchestrator.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/dag_orchestrator.py), [`personas.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/personas.py), [`tools.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/tools.py) |
| **`analysis/`** | Quantitative sector rotation, forensic accounting, DCF, SMC, OBI/VPIN & Regime | [`sector_rotation.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/sector_rotation.py), [`market_structure.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/market_structure.py), [`order_flow.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/order_flow.py), [`regime_governor.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/regime_governor.py), [`forensic.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/forensic.py) |
| **`brokers/`** | Broker unified abstraction (Fyers Prime primary + Flattrade hot standby) | [`session.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/brokers/session.py), [`fyers.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/brokers/fyers.py), [`flattrade.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/brokers/flattrade.py), [`zerodha.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/brokers/zerodha.py), [`angelone.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/brokers/angelone.py), [`mock.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/brokers/mock.py) |
| **`engine/`** | Signal bus, scrutiny, risk gate, OMS execution, sizing, replay & outbox | [`auto_alert_engine.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/auto_alert_engine.py), [`feature_bus.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/feature_bus.py), [`signal_enrichment.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/signal_enrichment.py), [`order_lifecycle.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/order_lifecycle.py), [`pretrade.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/pretrade.py), [`charges.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/charges.py), [`options_replay.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/options_replay.py), [`backtest_vectorized.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/backtest_vectorized.py) |
| **`market/`** | Feeds, effective-dated schedules, rate gate, TBT/OrderSocket, Greeks & MWPL | [`rule_schedule.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/rule_schedule.py), [`instruments.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/instruments.py), [`fyers_rate_gate.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/fyers_rate_gate.py), [`fyers_tbt_manager.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/fyers_tbt_manager.py), [`fyers_order_stream.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/fyers_order_stream.py), [`vectorized_greeks.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/vectorized_greeks.py), [`fno_ban.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/fno_ban.py) |
| **`web/`** | FastAPI sidecar API (port `8765`), OAuth, SSE & tiered MCP Bridge | [`api.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/api.py), [`mcp.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/mcp.py), [`sse.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/sse.py), [`routers/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/routers) |
| **`app/` & `ui/`** | Interactive REPL, CLI commands & Textual terminal TUI | [`main.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/app/main.py), [`repl.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/app/repl.py), [`ui/app.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/ui/app.py) |
| **`bot/`** | Telegram delivery bot (`wait=True`, `429 Retry-After` backoff) & templates | [`telegram_bot.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/bot/telegram_bot.py), [`alert_templates.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/bot/alert_templates.py) |
| **`config/`** | Centralized constants, storage paths, discovery scope, encoding & credentials | [`constants.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/constants.py), [`paths.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/paths.py), [`discovery_policy.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/discovery_policy.py), [`credentials.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/credentials.py) |
| **`tests/`** | Deterministic unit, contract & release-safety regression suites | [`conftest.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/tests/conftest.py), [`test_verified_market_safety.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/tests/test_verified_market_safety.py) |

---

## 2. Safety & Trading Guardrails (Core Invariants)

> **⚠️ Never commit `.env` — see [`config/credentials.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/credentials.py) for secure token management.**

1. **Default to Paper/Mock Mode**: `TRADING_MODE=PAPER` is the safety default. Never execute real broker orders without explicit user intent and double-confirmation.
2. **Credential & Secret Protection**: Never commit, log, or hardcode API keys, TOTP secrets, or passwords. Use OS keychain storage via `config.credentials`.
3. **SEBI IPv4 Network Binding**: Indian broker APIs enforce whitelisted IPv4 addresses. Keep the `socket.getaddrinfo` override intact in [`app/main.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/app/main.py).
4. **Effective-Dated Market Hours & CAS Cutoffs (`market.rule_schedule`):**
   - Never hardcode static `15:30` / `15:15` exit cutoffs. Derive segment closes and entry/squareoff cutoffs exclusively from [`market/rule_schedule.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/rule_schedule.py) (`derivative_close`, `cash_continuous_close`, `is_cas_window`, `closing_vwap_window`, `intraday_entry_cutoff`, `intraday_squareoff_cutoff`).
   - SEBI Oct 15, 2026 / Dec 7, 2026 CAS boundary: Cash continuous closes at `15:30 IST`, Closing Auction Session (CAS) runs `15:30–15:40 IST`, equity derivatives close at `15:45 IST` (except expiring index contracts which remain `15:30 IST`), and expiry settlement uses the `15:00–15:30` closing VWAP window. Pre-Dec 7 fixtures retain their historical close/CAS times. MCX runs to `23:30`/`23:55 IST`.
5. **Advisory Risk Friction (Co-Pilot, Not Police)**: When behavioral flags (loss streak ≥3, pyramiding into losers, daily loss cap) trigger, present mindful friction with coaching alternatives and double-confirmation — never hard-block without an escape path.
6. **Live Execution Pipeline — Fail-Closed Contract** (enforced in [`engine/order_lifecycle.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/order_lifecycle.py)):
   - `execute_order_intent()` MUST pass `assert_live_execution_allowed()` before claiming `SUBMITTING`, then pass the supported-order-shape guard, pilot safety gate, `validate_pretrade()`, and only then call real `get_execution_broker().place_order()`. Denied deployments and unsupported shapes remain `CONFIRMED`; never label an order `SUBMITTING` if no broker request was made.
   - A paper broker exception MUST yield `status=REJECTED` with the real error as `rejection_reason`. It MUST NOT fabricate a `FILLED_PAPER` result.
   - An ambiguous or timed-out live broker response MUST yield `status=UNKNOWN_FREEZE` with `broker_order_id=None`. It MUST NOT fabricate a `LIVE-XXXXXX` ID or set `status=OPEN`.
   - `TRADING_MODE=EXECUTE` requires `ALLOW_LIVE_TRADING=1` and owner qualification via `LIVE_EXECUTION_QUALIFIED=1`. Do not set qualification until the account-scoped execution ledger, unknown-attempt recovery, fill-driven protection and broker acceptance criteria are complete.
   - Live basket placement, freeze-limit slicing, and automatic protective GTT entries remain blocked pending durable child-order/fill/protection tracking and restart recovery. Never remove these blocks by weakening tests. Paper-mode sequential behavior remains supported.
   - Provider-specific Fyers order/GTT/smart/multileg routes and untracked position mutations MUST NOT call broker mutation methods directly. Route supported modifications through an OMS-owned `order_id`; block unsupported shapes. Panic-exit must use the central audited coordinator and report `PENDING_RECONCILIATION` until broker state confirms flatness.
   - **Confirmation Boundary**: A `PREVIEW` is not executable. The client must submit the exact server-generated `preview_hash` to transition it to `CONFIRMED`; only `CONFIRMED → SUBMITTING` is permitted, atomically.
   - **Idempotency Semantics**: Each user order intent has a cryptographically random idempotency key. Reuse a key only to retry the same request; never derive it from order fields or use `INSERT OR REPLACE` on the order ledger.
   - **Instrument Authority**: Exchange and segment are resolved from the canonical instrument master at the server boundary. Client-provided venue/segment overrides must be rejected, not trusted. Also enforce exchange-appropriate BSE/BFO vs NSE/NFO holidays and fail-closed inside-spread protection on live `MARKET` option orders in [`engine/pretrade.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/pretrade.py).
   - **OrderSocket Stream & Account-Scoped Recovery**: [`fyers_order_stream.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/fyers_order_stream.py) binds idempotently to `apply_fyers_stream_order_update()` / `apply_fyers_stream_trade_fill()` and `recover_stale_inflight_orders()` in `order_lifecycle.py` with strict `account_id` mismatch rejection and deterministic broker fill timestamps.
7. **Mode Banner Truthfulness** (`GET /api/mode` in [`web/api.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/api.py)):
   - The canonical mapping is: `OBSERVE → DEMO`, `SIMULATE → PAPER`, `EXECUTE → LIVE`.
   - Do NOT add a fourth mode or let an unknown backend mode silently default to `PAPER`. Add it to the map or raise.
   - ModeBanner reads exclusively from `/api/mode`; never infer mode client-side from other signals.
8. **Security 360 Truthfulness Contract** ([`engine/security_360.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/security_360.py)):
   - If the live quote is unavailable or zero, return `_status="UNAVAILABLE"`, `decision=None`, empty lenses. Never use a hardcoded price fallback.
   - `valuation_fair_value` MUST come from a real DCF computation. Never return `price × 1.15`. Until DCF is wired, set to `None` with `valuation_status="UNAVAILABLE"`.
   - `forensic_status` MUST be the result of `audit_company_forensics(symbol)`. Never hardcode `"CLEAN"`.
   - `methodology_lenses` MUST be empty `[]` until real per-lens computation is wired. Never hardcode four BULLISH verdicts.
   - `decision` MUST be `None` when `methodology_lenses` is empty.
9. **Reconciliation Honesty Contract** (`GET /api/reconciliation` in [`web/api.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/web/api.py)):
   - MUST call `get_execution_broker().get_positions()` and `get_execution_broker().get_funds()` for the broker side. Never pass `internal_positions` as `broker_positions`.
   - The internal side MUST come from persisted local fills plus an explicit opening-cash baseline; never from the same broker portfolio response.
   - If the execution broker or independent ledger baseline is unavailable, return `{"status": "UNAVAILABLE"}`. Never fabricate a clean reconciliation report.
   - A successful reconciliation response MUST include `broker_account_id`, `broker_snapshot_at`, and `correlation_id` for auditability.
10. **Zero AI Hallucinations & Deterministic Grounding**:
   - Every recommendation, conviction score, price level, target, and signal MUST be derived from live market feeds or verified deterministic quantitative models (SMC, Minervini SEPA, VPA, Beneish, Altman, RRG).
   - NEVER invent, simulate, or hallucinate metrics, order IDs, fill prices, historical audit logs, or P&L figures.
   - Deterministic Quantitative Fallback: If any LLM times out (18.0s) or is rate-limited, fall back to pure quantitative models (VIX + FII/DII + Minervini + SMC). Never output raw error strings, blank cards, or hallucinated placeholder numbers.
   - Honest Feed State: When live market data is unreachable, return explicit `UNAVAILABLE` or `DEGRADED` status codes — never substitute pleasant-looking mock data to conceal a disconnected feed.
11. **Zero Hardcoding & Absolute Data Provenance**:
   - Hardcoding static quotes, arbitrary multiples (e.g., `price * 1.15`), synthetic volumes, or pre-canned "CLEAN" forensic verdicts in production pathways is strictly prohibited.
   - Every market event and UI payload must carry unambiguous provenance tags (`REAL/LIVE`, `OFF-MARKET/EOD`, `TEST`, `DEGRADED`, `UNAVAILABLE`).
   - Exchange & Instrument Authority: Instrument specifications (lot size, tick size, token, segment) must resolve from canonical exchange masters, never from client assumptions.
12. **Strong, Decisive & Actionable Logic (Zero Wishy-Washy Language)**:
   - Output must be mathematically justified, crisp, and decisive. Eliminate indecisive filler.
   - Every trade setup, radar candidate, or alert must provide a complete Actionable Blueprint: Exact Entry Zone, Invalidation Stop-Loss, Target 1 (+2R Scale 50% & SL to Breakeven), Target 2 (+4R Extension), Runner (+6R+), R:R $\ge 1:3.0$, and explicit "NO CHASE" boundary.
13. **Elimination of Architectural Anti-Patterns**:
   - Fail-Closed Gate: Any error, timeout, or ambiguity in broker order pipelines must fail closed (status `REJECTED` or `UNKNOWN_FREEZE`).
   - Connection Hygiene: Wrap `httpx` and WebSockets in context managers. No dangling TCP sockets.
   - Concurrency Safety: Shared caches must use thread locks and bounded LRU/TTL stores (see [`config/constants.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/constants.py)).
   - Timezone & Session Isolation: Normalize DataFrames via [`market/ohlcv_utils.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/ohlcv_utils.py) (`ensure_tz_naive_index`, `normalize_ohlcv_df`) — convert aware timestamps to IST before stripping tz rather than raw `df.index.tz_localize(None)`. Isolate today's bars via `isolate_session_bars()` before intraday VWAP, ORB, AMT, or opening-bar metrics; never fall back to `df.iloc[:N]` on a `DatetimeIndex`, and clear day OHLC/ATP on rollover per symbol/segment.
   - Clean UTF-8: Call `fix_windows_console()` from [`config/encoding.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/config/encoding.py) at entrypoints. Zero mojibake encoding corruption.
14. **Niche Institutional UI Aesthetics & Density**:
   - Bloomberg / TradingView institutional density, compact padding (`p-2.5`, `gap-2`, `py-1 px-2` table cells), dark theme default with Inter font and tabular monospace numbers.
   - Curated color tokens: 🟢 Emerald (`#10B981`) profit, 🔴 Rose (`#F43F5E`) stop-loss, 🟡 Amber (`#F59E0B`) conviction, 🟣 Indigo (`#6366F1`) F&O, 🔵 Sky (`#0EA5E9`) macro.
   - Frictionless ticket drafting: action buttons populate structured order ticket drafts cleanly (never auto-bypassing the server-side `PREVIEW -> preview_hash -> CONFIRMED -> SUBMITTING` state machine or `LIVE_EXECUTION_QUALIFIED=1` gate). Zero placeholders.
15. **Holistic Architecture & Need-Basis AI Invariants**:
   - **Strict Need-Basis AI Invocation**: AI models must NEVER be invoked unconditionally on raw market ticks or unfiltered scanner loops.
   - **4-Stage Zero-Token Pre-LLM Filter**: Lockout Gate → In-Memory TTL Dedup Cache → Deterministic Quantitative Conviction Gate → Local Pool Circuit Breaker.
   - **Zero Truncation Guarantee**: Maintain bounded token allocations with a 1.5× to 2.5× safety buffer. Enforce defensive JSON parsing with deterministic quantitative zero-blackout fallback.
16. **Institutional RCA-First Engineering Protocol**:
   - Whenever an issue, anomaly, or surge occurs (e.g. repetitive popups, duplicate dispatches, or unexpected state transitions), ALWAYS inspect the entire data pipeline (backend logs, engine events, SSE broadcast, identity generation) to isolate the true Root Cause Analysis (RCA) BEFORE proposing code changes.
   - NEVER apply cosmetic UI patches (such as client-side debouncing, hiding, or artificial rate-limiting) to mask underlying engine or backend architecture bugs. Fix the failure mode strategically at its source (schema, factory, state machine, deduplication).
   - Defensive verification: For any bug fix, write a deterministic regression test or static invariant test that prevents recurrence permanently.
17. **Centralized Alert Identity & Symbol Canonicalization Invariant**:
   - All detectors and alert creators MUST generate alert IDs exclusively via [`engine.alert_identity.generate_alert_id()`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/alert_identity.py).
   - Alert IDs are strictly deterministic per calendar session date (`%Y%m%d`), canonical symbol, and variant slug: `aa-{alert_type_slug}-{canonical_symbol}[-{variant}]-{YYYYMMDD}`.
   - NEVER incorporate minute/second timestamps (`%H%M`, `%S`) or random UUIDs (`uuid.uuid4()`) in alert IDs — volatile IDs bypass in-session deduplication and trigger alert storms.
   - Symbol normalization MUST use `canonical_alert_symbol()`, uniformly stripping exchange prefixes across NSE, BSE, NFO, BFO, MCX, CDS, and Crypto.
   - Enforce static and runtime invariants via [`tests/test_alert_identity_invariants.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/tests/test_alert_identity_invariants.py).
18. **Zero In-Line Startup Migrations**:
   - Startup, file-loading, and critical loops (`_load()`) must remain idempotent, deterministic, and free of historical mutation or regex rehabilitation loops.
   - Historical database repairs, one-off schema transformations, and legacy error reconciliations belong strictly in offline administrative scripts (`scripts/remediate_corrupted_alerts.py`) or dedicated explicit methods, never executed on hot startup paths.
19. **Single-Authority Alert Ingestion & Zero Shadow Dispatch Invariant**:
   - All trade setups, scanner signals, execution readiness alerts, and automated push notifications MUST enter the system through the centralized alert pipeline (`auto_alert_engine` or `alert_manager`), ensuring deterministic ID generation (`generate_alert_id()`), storage persistence in `auto_alerts.json`/`alerts.json`, real-time SSE broadcast to UI, and audit-logged multi-channel dispatch.
   - Direct unrecorded calls to `bot.telegram_bot.send_push()` for new trade setups (shadow alerts) are strictly prohibited.
   - Channel Parity & Transparent Governance: Every trade setup must be discoverable across both the desktop UI and Telegram query interfaces (`cmd_alerts`), with explicit delivery provenance tags (`TG SENT` vs `TG HELD` with documented suppression reason).
20. **Institutional Single Source of Truth (SSOT) & End-to-End Audit Traceability**:
   - **The 5 Authoritative SSOT Domains**:
     1. *Alerts & Setups*: [`AutoAlertEngine`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/auto_alert_engine.py) (`auto_alerts.json`) is the sole write authority. Downstream sinks (Telegram, Desktop UI, SSE) are read-only projections.
     2. *Orders & Positions*: Real broker execution pipeline ([`engine/order_lifecycle.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/order_lifecycle.py)) and persisted SQLite audit ledger ([`engine/security_audit.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/security_audit.py)).
     3. *Market Quotes*: [`market.quotes`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/quotes.py) is the sole quote gateway with bounded caching and SLA tracking via [`engine.observability`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/observability.py).
     4. *Instruments & Lot Sizes*: Canonical exchange masters ([`market/instruments.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/instruments.py)). Lot sizes, tick sizes, and tokens must never be guessed or hardcoded.
     5. *Operational Mode*: Sole source is `GET /api/mode` (`OBSERVE`, `SIMULATE`, `EXECUTE`).
   - **The Single-Writer Rule**: Exactly ONE domain engine owns state mutation per domain. Modules outside that domain must NEVER write to storage files or push to output sinks directly.
   - **Auditability Mandate**: Every lifecycle event (creation, scrutiny, SSE broadcast, Telegram gate decision, milestone progress, invalidation) MUST append an immutable record to `alert.audit_trail` via `alert.record_audit()`.
   - **Fast Troubleshooting**: Query any alert's full chronological journey in <60 seconds via `GET /api/alerts/auto/{alert_id}/audit` or the global timeline via `GET /api/alerts/auto/audit-trail`.
21. **Zero Silent Swallowing & Traceable Observability Contract (Never `pass` on Errors or Warnings)**:
   - Bare `except:` or `except Exception: pass` or empty frontend `catch {}` without logging is strictly prohibited across the codebase.
   - Every caught exception MUST be logged with meaningful operational context (`module`, `symbol`/`universe`, `operation`, `error`):
     ```python
     # Standardized Pattern:
     import logging
     logger = logging.getLogger(__name__)

     try:
         ...
     except SpecificError as e:
         logger.warning(f"[{__name__}] {op_name} degraded for {symbol}: {e}")
     except Exception as e:
         logger.error(f"[{__name__}] Unexpected failure in {op_name} for {symbol}: {e}", exc_info=True)
         raise  # or handle gracefully with explicit fallback provenance
     ```
   - Never suppress warnings with broad `warnings.filterwarnings('ignore')` or silent drops. Warnings signal impending API deprecations, pandas performance regressions, or stale feeds.
   - Every UI error boundary and React `try / catch` must report errors to console and state (`console.warn` / `console.error`), rendering honest error or empty states.

22. **Universal SSOT, Modular Taxonomy & Zero Ad-Hoc Hardcoded Lists**:
   - Universal business logic (symbol resolution, taxonomy categorization, lot sizes, token mappings, DCF formulas) MUST reside in single canonical modules (`analysis.universe`, `market.instruments`, `engine.alert_identity`).
   - Ad-hoc local hardcoded lists of "magic fallback tickers", hardcoded multiples (e.g. `price * 1.15`), or duplicated resolver functions are strictly prohibited.
   - When a fallback is architecturally required (e.g. offline research), it must be explicitly tagged with provenance (`PROVENANCE=OFFLINE_FALLBACK`), never masquerade as a clean live response.
   - When new market universe presets are created, register them centrally in `analysis/universe.py` with normalized uppercase keys and documented descriptions.

23. **Pure Provenance Integrity (Signals & Alerts Trigger ONLY on Real Verified Data)**:
   - Every quantitative scanner, radar candidate, and trade setup MUST be backed by genuine, live, or verified historical market feeds.
   - If market data is unreachable, stale, or zero, the system MUST return explicit `UNAVAILABLE` or `DEGRADED` status with transparent diagnostic reasons.
   - Fabricating synthetic prices, placeholder setups, or hallucinated order books to "populate empty UI cards" is an institutional violation. Alerts fire ONLY when data is real, complete, and mathematically verified.

24. **Modular Decoupling, Async Event Loop Health & Query Boundary Honesty**:
   - **Async Offloading**: Synchronous, CPU-heavy, or blocking I/O operations (e.g., pandas quant calculations, SQLite bulk queries, sequential network scraping) inside FastAPI endpoints MUST be offloaded using `asyncio.to_thread(...)` to keep the main event loop responsive for SSE streams and heartbeats.
   - **Query Boundary Honesty**: Cache and database queries must strictly enforce caller filters (symbol lists, universe boundaries, dates). Caches MUST NEVER leak global data across universes when a specific subset is requested.
   - **Informative Empty States**: When a universe or scanner query returns 0 records, the system and UI must honestly communicate the empty state (e.g. "No cached compounders found for {universe}. Run Sync Market into DB to compute") with a 1-click action, rather than displaying cross-universe data.

25. **Universal Timezone SSOT & Type Purity (Zero Local `IST` Redefinitions)**:
   - Never define local `IST = ...` or ad-hoc timezone aliases in individual modules, tools, or tests.
   - Every module requiring Indian Standard Time MUST import directly from `config.constants`:
     `from config.constants import IST, IST_ZONE`
   - Preserves strict type separation: `IST` is `datetime.timezone(timedelta(hours=5, minutes=30))` for datetime arithmetic and ISO formatting, while `IST_ZONE` is `zoneinfo.ZoneInfo("Asia/Kolkata")` for timezone conversions and pandas DatetimeIndex localization. Zero local overrides or conflicting timezone types allowed.

26. **Unified Order Authority, Audit Parity & Zero Shadow Execution Pathways**:
   - ALL order executions — whether originating from Desktop Web API (`/api/orders/*`), interactive CLI REPL (`engine/trade_executor.py`), background agents, or automated scrapers — MUST pass through the unified order authority and record immutable audit records in `orders.db` via `engine.security_audit.record_audit_event` and `engine.order_lifecycle._record_order_event`.
   - Ad-hoc, direct broker calls that place orders without writing to the persisted SQLite ledger (shadow executions) are strictly prohibited. The reconciliation engine must maintain 100% parity across all execution origins.

27. **Detector Degradation Governance, Kelly Circuit Breakers & Scrutiny Conviction Integrity**:
   - `engine.detector_circuit_breaker.py` may use terminal alert-price paths to detect adverse behavior, but these are not account trades. Alert-price paths MUST NOT establish positive executable edge, a Kelly allocation, or a `HEALTHY` bonus; those require source-qualified, independently reconciled broker fills.
   - When a detector trips `HALTED` (expectancy < -0.60 or $\ge 5$ consecutive losses), it MUST be suppressed from generating new alerts.
   - When a detector is in `PROBATION` (expectancy < 0.0 or Kelly $\le 0$), a mandatory 25% confidence discount (`0.75x`) is applied.
   - **Scrutiny Conviction Integrity Rule**: Downstream AI Scrutiny (Tier-2 LLM or quantitative fallback in `engine/alert_scrutiny.py`) and async enrichment (`_async_enrich_scrutiny`) MUST NEVER erase or bypass this degradation discount. The final confidence MUST incorporate the probation penalty: `target.confidence = max(target.confidence, int(round(scrutiny.score * cb_multiplier)))`.
   - Only a terminal observation with an explicit current exit quote and immutable entry/initial-stop anchors may enter the forward-path ledger. Skip untriggered alerts, stale-quote fallbacks, partial-scale outcomes, runners, and missing anchors until their weighted fills are durable. Legacy records with no provenance remain audit-only and MUST NOT calibrate the detector.
   - Pattern-learning target hits are milestone events, not completed trades. They MUST NOT recalibrate trade-performance weights or be shown as win rate/realized R. Do not seed historical cases or default performance claims; unavailable inputs remain `None` and unverified cases are excluded from matching.
   - A `VERIFIED_BROKER_FILL` string is not reconciliation evidence: the current writer rejects it until an account-scoped fill-ledger integration exists. Test outcomes cannot calibrate normal application runs. Historical pattern features must never use current option chains, sector rankings or fundamental caches; require as-of evidence. Neutral/unknown and multi-leg payoffs require leg-level evidence and must not default to a long price path.

28. **Hermetic Test Isolation & State Cleanliness for Persistent Singletons**:
   - Any service, singleton, or engine that persists state to disk (such as `detector_circuit_breaker`, `quotes_cache`, `learning_engine`, `trade_memory`) MUST implement a clean `reset_all()` / `clear()` method.
   - Global autouse test fixtures in `tests/conftest.py` MUST reset these singletons before and after test execution to prevent test ordering coupling, polluted test state, and flaky test runs. Tests must remain 100% deterministic, hermetic, and idempotent.

29. **SEBI Derivatives Physical Settlement Risk Gate in Position Sizing**:
   - Single-stock options in Indian markets are physically settled. In the final expiry week, mandatory margin requirements step up dramatically (up to 40–50% of underlying contract value).
   - `engine.position_sizer.py` MUST enforce a mandatory 50% lot discount / margin risk buffer during expiry week for all single-stock F&O contracts (`is_physical_expiry_week=True`). Stock options during expiry week must never be sized using standard out-of-the-money margin assumptions.

30. **Canonical Storage Path Resolution (Zero Hardcoded Home Paths)**:
   - Hardcoding `Path.home() / ".trading_platform"` or raw user home directories in any module is strictly prohibited.
   - All runtime databases, ledgers, caches, PDFs, and config files MUST resolve via `config.paths.app_data_path(...)`. This guarantees containerization support, clean test redirection via `TRADING_PLATFORM_DATA` / `TRADING_PLATFORM_HOME`, and multi-environment portability.

31. **Stale Assumption Elimination & Market Master Authority (25 November 2026 Mandate)**:
   - System components, detectors, risk planners, backtest engines, and AI conversational explanations MUST NEVER rely on stale historical assumptions or static heuristics (e.g. legacy Nifty lot sizes 75/50/25, legacy Sensex lot size 10 or ignoring the Jan 25, 2027 20→25 transition, discontinued weekly expiries on Bank Nifty/FinNifty, pre-Apr 2026 STT rates, static 5-paise ticks on sub-₹250 cash equities, or hardcoded arbitrary stops `max(1.0, ...)`).
   - All instrument specifications, lot sizes, tick sizes, expiry structures, statutory charges, and circuit boundaries MUST resolve exclusively from canonical SSOT modules:
     - Lot sizes: `market.instruments.STANDARD_LOT_SIZES` and `market.instruments.get_fno_lot_size(symbol, expiry_date=...)` (`NIFTY 65`, `BANKNIFTY 30`, `FINNIFTY 60`, `MIDCPNIFTY 120`, `SENSEX 20` before `2027-01-25` / `25` for `2027-01-25+` per BSE Notice `20260930-58`, `BANKEX 30`)
     - Expiry & CAS session schedule: `market.rule_schedule` & `engine.alert_expiry.classify_expiry_type`
     - Nominal price tiers & dynamic risk clamping: `engine.dynamic_risk.resolve_price_tier` and `clamp_dynamic_risk`
     - Statutory taxes & Apr 2026 STT schedule: `engine.charges.calculate_transaction_charges` (0.05% Futures sell, 0.15% Options sell/exercise)
   - Zero ad-hoc local guesswork or legacy pre-2024 heuristics permitted anywhere in code, tests, docstrings, or AI conversational examples.

32. **Timeframe-Agnostic & Adaptive Risk Invariant**:
   - All risk calculations, stop-loss floors, volatility buffers, and target expansions MUST be strictly timeframe-agnostic and adapt dynamically to the intended trade horizon:
     - `INTRADAY` (5m, 15m, 60m): ATR bounds ($0.35\times - 1.50\times$), max risk cap 3.5%, Brownian square-root-of-time session decay ($\sqrt{t}$).
     - `SWING_SHORT` (2–5 days): Overnight gap tolerance ($0.80\times - 2.20\times$ ATR), max risk cap 5.5%, floor multiplier $1.5\times$.
     - `SWING_MID` (1–4 weeks): Multi-week structure ($1.20\times - 3.50\times$ ATR), max risk cap 8.5%, floor multiplier $2.0\times$.
     - `POSITIONAL` (1–6 months): Macro cycle ($1.80\times - 5.00\times$ ATR), max risk cap 12.0%, floor multiplier $2.5\times$.
   - Hardcoded intraday-only assumptions (like fixed 1-bar time horizons or static daily ATR multiples) inside shared risk models are strictly prohibited.

33. **Regression Prevention & Architectural Invariant Defense**:
   - Any institutional requirement, nominal price tier, regulatory constraint (1-paisa tick on sub-₹250 cash equities, SEBI single-weekly index expiry calendar, physical delivery expiry margin step-ups), or statutory cost schedule MUST be guarded by deterministic, fast (< 1s) regression test suites (e.g. `tests/test_standardized_risk_invariants.py`, `tests/test_dynamic_risk.py`).
   - AI agents, developers, and automated tools are strictly prohibited from re-introducing arbitrary magic numbers (e.g. `max(1.0, ...)`), hardcoded legacy lot sizes, or bypassing canonical SSOT modules (`market.instruments`, `engine.dynamic_risk`, `engine.alert_expiry`, `engine.charges`).
   - Every trade setup, execution ticket draft, and radar scan MUST carry explicit timeframe and provenance metadata, ensuring complete downstream auditability.

34. **Tri-Directional Holistic Calibration & Symmetric Integrity Mandate (Zero Unilateral Patching)**:
   - **Cross-Regime Symmetry Invariant**: When investigating, fixing, or refining any trade setup, detector, or filter for one directional bias (**BEAR** / Put or **BULL** / Call), agents and developers MUST systematically review, analyze, and calibrate the opposing side and the neutral regime (**NEUTRAL** / Range-bound defined-risk spreads like Iron Condor) before finalizing changes.
   - **Universal Options Applicability**: Directional and structural guards (e.g., VWAP alignment, short-squeeze / dead-cat bounce defense, dynamic momentum vs static morning extremes, volume/OI sweet-spots, liquidity caps, 0DTE afternoon theta exhaustion) apply symmetrically across ALL option contracts (both Index Options like NIFTY/BANKNIFTY/SENSEX and Single-Stock Options) where relevant and valid.
   - **Anti-Blindspot Protocol**: A patch applied to Call options (e.g., Dead-Cat Bounce Guard) must have its exact mathematical mirror implemented on Put options (e.g., Short-Squeeze Guard), and vice versa. Unilateral patches that leave the opposing side unanchored or over-suppress structural V-reversals violate the institutional symmetry contract.
   - **Tri-Directional Regression Test Defense**: Any change to directional or volatility filters must execute regression tests spanning Bull, Bear, and Neutral setups simultaneously to ensure holistic calibration without cross-regime degradation.

35. **"Right First Time" Contract Parity & Pre-Handoff Smoke Invariant**:
   - **Zero "Fantasy Mocking"**: Component tests and UI fixtures must NEVER be mocked from imagination. Mock fixtures must mirror the real serialized dictionary produced by backend serializers (`to_dict()`). Mismatches between frontend expectations and backend payloads are strictly prohibited.
   - **Contract Parity Regression Defense**: All UI views that consume sidecar APIs must be protected by fast contract tests in `tests/test_api_ui_contracts.py`, asserting that 100% of JSON keys and object paths referenced in JSX actually exist in backend payloads.
   - **Mandatory Pre-Handoff Smoke Protocol**: Before declaring any UI, API, or engine task complete, agents MUST:
     1. Execute targeted backend and frontend test suites (`pytest` and `vitest`).
     2. Execute live HTTP queries (`curl` / `httpx`) against the running FastAPI daemon to verify HTTP 200 OK.
     3. Verify secondary button actions (e.g. sync, reset, clear, purge) actually invoke valid backend methods without runtime exceptions, missing imports, or unhandled 500 errors.
     4. Never leave the user to discover broken buttons, missing card fields, or runtime import errors.

36. **Temporal Anchoring & Knowledge Currency Standard (25 November 2026 Mandate)**:
   - **System Clock SSOT**: Analytical reasoning, quant strategy evaluations, macro commentaries, and backtest evaluations MUST be explicitly anchored to the current calendar date (`datetime.now(IST)` / current session, e.g. `2026-11-25`).
   - **Zero Stale Regulatory / Structural Assumptions**: Never rely on stale pre-trained LLM memory for Indian market regulatory parameters (e.g. lot sizes, weekly expiry cycles, index derivatives frameworks, STT charges). Always resolve them from canonical exchange master feeds (`market/instruments.py`, `market/symbol_master.py`) or verify via live web search (`search_web`).
   - **Data Provenance Currency**: All market quotes, fundamentals, and forensic scores must carry verifiable timestamped provenance (`REAL/LIVE`, `OFF-MARKET/EOD as of YYYY-MM-DD`). If data is older than the staleness threshold, mark it explicitly as `DEGRADED` rather than presenting stale numbers as current.

37. **SEBI Single-Weekly Index Expiry Mandate (Strictly 2 Weekly Expiries: NIFTY & SENSEX)**:
   - Under SEBI Circular SEBI/HO/MRD/MRD-PoD-2/P/CIR/2024/136 and exchange effective-dated schedules (NSE FAOP/68685 / BSE 20250617-11):
     - **NSE**: ONLY `NIFTY 50` offers weekly options (Tuesday expiry).
     - **BSE**: ONLY `SENSEX` offers weekly options (Thursday expiry).
     - `BANKNIFTY`, `MIDCPNIFTY`, `FINNIFTY`, `BANKEX`, and single-stock equities offer **strictly MONTHLY** options (NSE monthly Tuesday / BSE monthly Thursday).
   - NEVER refer to, simulate, or apply 0DTE logic (afternoon theta cliff, breakeven lock, midday theta trap) on Monday, Wednesday, or Friday (unless it is an effective holiday settlement day).
   - Trading sessions without active index expiries have ZERO weekly 0DTE index expiries; options traded on those days are monthly contracts with standard monthly Greeks and wider strike spacing.

38. **Universal Dynamic Volatility & Invalidation Calibration (Zero Hardcoded Index Dictionaries & Zero Arbitrary Option Stops)**:
    - **Structural Anchor Priority**: The primary invalidation stop-loss (SL) MUST be anchored to deterministic market structure on the underlying asset chart (SMC Order Block boundary, Fractal Swing Low/High, CPR boundary, or Institutional Writing Wall).
    - **Zero Hardcoded Index Point Dictionaries**: Hardcoding ad-hoc index dictionaries (e.g. `index_min_stop_floor = {'NIFTY': 50.0, 'BANKNIFTY': 110.0}` or `idx_opt_floor`) is strictly prohibited. Microstructure noise floors MUST be resolved dynamically via `engine.dynamic_risk.get_dynamic_noise_floor` or `resolve_price_tier(ltp).abs_min_risk_pts` combined with realized 5m ATR (`1.25 × ATR_5m`) or Brownian square-root-of-time daily volatility (`sqrt(5/375) × Daily_ATR`).
    - **Zero Static Option Percentage Stops**: Option exit levels MUST NOT be clamped to arbitrary percentages (e.g. static `-18%` or `-22%`), which distorts risk across different moneyness and days-to-expiry (DTE). Option stops MUST be derived from the underlying structural spot stop via second-order Taylor expansion (`ΔP ≈ Δ·ΔS + ½·Γ·ΔS² - Θ·Δt`).
    - **Position Sizing as Capital Governor**: Never artificially squeeze the stop-loss distance to fit a trade into a retail account. Always scale position size (`shares` or `lots` via `engine.position_sizer.calculate_position_size`) downward to match the account's fixed risk mandate.
    - **Shift-Left Invariant Guard**: Enforced statically via `tests/test_anti_pattern_and_hardcoding_invariants.py`.

39. **Causal Microstructure Order Flow Toxicity (VPIN) & 50-Depth OBI Guard**:
    - Volume-Synchronized Probability of Toxicity (`analysis/order_flow.compute_vpin`) must run strictly **causally** (rolling window with `min_periods`, zero future-DF variance or volume look-ahead leakage).
    - When $\text{VPIN} \ge 0.70$ (`EXTREME_TOXICITY`), informed institutional flow is aggressively liquidating or initiating toxic flow; market chasing is strictly prohibited (demote to limit retest or veto).
    - 50-depth TBT order books (`market.order_book.BisectDepthBook.multi_layer_obi`) separate top `L1–5`, mid `L6–25`, and deep `L26–50` resting pressure with weighted microprice rather than treating L1 alone as institutional truth.

40. **Adversarial Red-Teaming Trap Invalidation Gate (Zero Retail SFP & Barrier Collisions)**:
    - Every trade setup MUST survive the 4-point adversarial falsification audit in `engine/trap_invalidator.py`:
      1. *Dry Volume Breakout Trap*: RVOL $< 0.85\times$ 20-MA volume indicates retail exhaustion lacking institutional sponsorship $\implies$ Demote to limit pullback retest.
      2. *Swing Failure Rejection Wick (SFP Trap)*: Upper/lower rejection wick $\ge 50\%$ of candle range signals institutional absorption $\implies$ Immediate Hard Veto (`CRITICAL_INVALIDATION`).
      3. *Structural Resistance Collision*: Less than $0.5R$ headroom to key overhead barriers (CPR Top Central, PDH, PDL, or Camarilla H4/L4) $\implies$ Hard Veto, UNLESS backed by verified explosive institutional momentum ($\text{RVOL} \ge 1.8\times$).
      4. *0DTE Expiry OI Pinning Wall Trap*: High balanced Call & Put OI within $\pm 0.35\%$ of spot indicates market maker delta-neutral pinning $\implies$ Demote breakout to limit retest.

41. **Closed-Loop Episodic Experience Replay & Continuous Postmortem Invariant**:
    - The terminal operates as a self-improving algorithmic system. Every evaluated or closed session trade (winners, scratches, and losses) MUST be persisted into the `EpisodicTradeMemoryStore` (`data/memory/trade_episodes.db`).
    - Every episode MUST record Execution Efficiency Ratio ($\text{EER} = \text{PnL}_R / \text{MFE}_R$), peak MFE, peak MAE, holding duration, and postmortem grade (`A+`, `A`, `B`, `C`, `F`) with regime-conditioned lessons.
    - Setup scrutiny and planning MUST query historical analogies via `query_analogous_episodes(...)` to calibrate win rate, expected drawdown, and tactical execution before risking capital.

42. **Cross-Asset Intermarket Lead-Lag Transmission Invariant**:
    - Sector setups must cross-reference real-time global macro drivers (`analysis/intermarket_transmission.py`):
      1. *Brent Crude Spikes* ($\ge +1.5\%$): Transmit severe negative headwinds ($-80$ to $-100$ score) to OMCs (`BPCL`, `HPCL`, `IOC`) and Paints (`ASIANPAINT`, `BERGEPAINT`) with a 10–15 min lead-lag window, while transmitting bullish tailwinds to Upstream (`ONGC`, `OIL`).
      2. *US 10Y Yield Surges* ($\ge +2.0\%$): Transmit PE multiple compression headwinds to IT Services (`TCS`, `INFY`, `HCLTECH`).
      3. *GIFT Nifty Basis Momentum*: Leads Nifty 50 Cash index by 3–8 minutes.
      4. *DXY / USDINR*: Strong dollar depresses metals (`TATASTEEL`, `JSWSTEEL`), while weak rupee boosts IT and Pharma exporters.
    - Long setups colliding into severe macro headwinds (score $\le -60$) must be suppressed or held for limit confirmation.

43. **SEBI Physical Delivery, Intraday FutEq MWPL & Effective-Dated MOC Compliance**:
    - Stock options expiring ITM carry mandatory physical delivery and expiry-week margin escalation. Audit open positions via `engine.eod_rebalancer.audit_open_positions_for_physical_delivery` and tag intraday FutEq Delta-OI utilization (`>= 60%` / `>= 95%` via `market/fno_ban.py`).
    - Market-On-Close (MOC) square-off cutoffs MUST use `market.rule_schedule.intraday_squareoff_cutoff()` (`15:15` pre-Dec 7 / expiring index / cash vs `15:30` post-Dec 7 non-expiring derivatives with `15:45` close), never static hardcoded cutoff strings.

44. **Real-Time Options Volatility Surface & 25-Delta IV Skew Invariant**:
    - Real-time options analysis must evaluate the 25-Delta Risk Reversal Skew ($\text{IV}_{25\Delta \text{Put}} - \text{IV}_{25\Delta \text{Call}}$), 25-Delta Butterfly Smile Curvature, and Volatility Risk Premium ($\text{VRP} = \text{ATM IV} - \text{HV}_{20\text{d}}$).
    - A Put Skew steepening $\ge +3.5$ vol pts signifies institutional downside crash protection demand (`PUT_SKEW_CRASH_FEAR`); unhedged breakout longs must be vetoed.
    - Call Skew Inversion ($\le -1.5$ vol pts) signals panic short covering / call-wing squeeze.
    - $\text{VRP} \ge +4.0$ vol pts dictates theta harvesting / credit spread regimes, while $\text{VRP} \le -2.5$ dictates directional gamma breakout regimes.

45. **Mandatory Temporal Data Freshness & Anti-Stale Bar Mandate**:
    - All market feeds, caches, warehouse stores, and calculated metrics (VWAP, daily levels, ATR, OHLCV) MUST strictly enforce active-market session freshness.
    - Active Market Warehouse Freshness: In-market historical warehouse bars (`kite_interval != "day"`) must never lag by more than 1.5 bar intervals (`max(intv_sec * 1.5, 90.0s)`) before evicting and re-fetching live broker bars from Fyers.
    - Granular In-Memory Caching: High-frequency intraday bars in Tier 1 (`_df_memory_cache`) enforce strict sub-minute TTLs (15s for 1m, 30s for 3m, 45s for 5m, 90s for 15m).
    - Session VWAP Dynamism: During active segment hours via `market.rule_schedule` (`09:15` to `15:30` cash/expiring index, `15:45` non-expiring derivatives from `2026-12-07`; `09:00–23:55` MCX; 24/7 Crypto), `VwapSessionCache` enforces a reactive TTL of $\le 60\text{s}$ (with pre-open negative caches expiring by segment open), day-rollover purging, `include_live_candle=True`, and shared math via `analysis.technical` (`session_vwap_series`, `compute_latest_session_vwap`).
    - Detector Temporal Gate: All intraday setup detectors (`index_put_setup`, `index_call_setup`, `gamma_blast`, etc.) must assert that the latest bar timestamp in `active_ohlcv` is within 15 minutes of the current live clock during market hours; any scan with lagging bars must fail closed immediately with `DATA_FEED_STALE`.
    - Historical Chunk Fidelity: Multi-chunk OHLCV fetches (`market/history.py`, `brokers/fyers.py`) track partial chunk failures explicitly via `PARTIAL_DATA` provenance and never write partial history to EOD warehouse stores.

46. **Spot-to-Option Delta Parity & Hedged Spread Mandate**:
    - Option stop loss and risk targets MUST be mathematically derived from the underlying Spot Structural Invalidation Stop Loss via option Delta ($\Delta$):
      $$\text{Option Risk} = |\text{Spot SL} - \text{Spot}| \times |\Delta|$$
    - If the required structural Spot SL demands $> 55$ points of risk on Nifty ($> 125$ pts on BankNifty) or if delta-derived option risk exceeds $28\%$ of option premium, a naked option trade is PROHIBITED (`preferred_vehicle = "SPREAD_ONLY"`).
    - In wide structural stop regimes, the engine MUST mandate a Defined-Risk Hedged Spread (Bear Put Spread for puts, Bull Call Spread for calls). The short OTM leg finances time decay, compresses margin by ~70%, and absorbs normal market breathing without triggering freak wick stop-outs.

47. **Mean-Reversion Directional Boundary Invariant**:
    - A mean-reversion setup targeting session VWAP MUST enter strictly from the overextended side of VWAP:
      - A Put Setup targeting mean reversion towards VWAP requires $\text{spot} \ge \text{VWAP} \times 1.0002$.
      - A Call Setup targeting mean reversion towards VWAP requires $\text{spot} \le \text{VWAP} \times 0.9998$.
    - Once price has penetrated to the opposite side of VWAP, the mean-reversion setup is complete; entering there is chasing an extended move at the worst possible level (buying puts at the bottom or calls at the top).
    - Reversals must be caught early ($0.08\% \le \text{retreat} \le 0.35\%$ off the extreme). If price has already retreated $> 0.35\%$ (e.g. $> 80$ pts on Nifty), the entry is late and must be rejected to prevent immediate stop-loss whipsaw.

48. **Verified Broker Data Realities, Split RateGate & Flattrade Failover Contract**:
    - **Fyers Prime Tier (`FYERS_PLAN=PRIME`)**:
      - **Split Rate Buckets & `-429` Day-Block Shield**: Enforce official `DATA` (Quotes, Depth, Chains, History, Expired F&O, Screeners [`SCREENER`], Market Status [`DATA_AUX`]: `10/s, 500/m, 500k/d` Prime guarded at `8/s, 360/m, 480k/d`; `5/s, 50/m, 5k/d` & `50 screeners/d` Standard) vs `TRANSACTION + USER INFO` (`ORDER` + `TX_AUX`: `10/s, 500/m, 500k/d` Prime; `10/s, 200/m, 100k/d` Standard) buckets in `market/fyers_rate_gate.py`. Handle Error Code `-429` / HTTP `429` with >= 62s unhinted minute-window reset cooldowns, persistent daily strike escalation (`Strike 2` sheds background data, `Strike 3` locks non-critical REST traffic until IST midnight to prevent Fyers >3/day rest-of-day account blocks), and zero double-counting.
      - **Data Socket Capacity (5,000 symbols)**: Governed strictly by `config.discovery_policy` (`FNO_ONLY` default) — allocate capacity cleanly to active exposure, F&O options/futures, and read-only index constituent context (`engine/feature_bus.py`), rather than flooding all 5,000 slots with out-of-scope cash discovery.
      - **Bulk Quotes API & Multiorder Margin**: Up to `1,000` symbols/request; `check_order_margin()` must pass `fyers_circuit_breaker` and `fyers_rate_gate` before querying `POST /api/v3/multiorder/margin`.
      - **Level-3 50-Depth TBT Socket**: Strictly **15 symbols** across 3 sockets (5/socket), **NSE CM & NFO only** (BSE `SENSEX`/`BANKEX` and MCX use standard DataSocket 5-depth/ticks; never borrow NIFTY depth or synthesize BSE TBT).
    - **Flattrade Secondary Failover**: When Fyers circuit breaker trips or returns empty chains/quotes, `market/options.py` / `market/history.py` decouple Fyers CB from Flattrade availability and route cleanly to `brokers/flattrade.py` (`subscribe_websocket()`, token map bridge, explicit `TPSeries` interval table, fail-closed `[]` on missing spot).
    - **Banned Broker Assumptions & Mandatory In-RAM Computation**: Neither broker supplies server-side Market Breadth, Sector Heatmaps, or Sentiment APIs. All breadth metrics are computed in-memory by `MarketMatrix` (`engine/market_matrix.py`). Missing/unverified live ticks fail closed (`UNAVAILABLE`/`DEGRADED`).

49. **Institutional Quantitative Metric Hierarchy & Anti-Oversimplification Protocol**:
    - **No Crude "rvol" Assumptions**: Never use unadjusted full-day cumulative volume (`vol / avg_20d`) for intraday session gates before 14:00 IST. At 09:30 AM, cumulative volume is naturally only ~15% of daily volume; using raw unadjusted RVOL guarantees catastrophic false negative rejections.
    - **The 4 Explicit Volume Domains & Their Mandatory Applications**:
      1. **Time-of-Day RVOL (`tod_rvol`)**: Computes `current_vol / (avg_daily_vol * expected_volume_fraction(t))` via `compute_time_of_day_rvol()`. Mandatory for session time gates (Morning Reversal Zone 10:15–11:00, Midday Lull 11:30–13:15, and radar screening).
      2. **Bar Impulse RVOL (`bar_rvol`)**: Computes `max(candle_v / ma_5, candle_v / ma_20)` on 5m/15m OHLCV via `compute_institutional_volume_profile()`. Mandatory for breakout thrust candles, liquidity sweeps, SFP retests, and sudden volatility expansions. A $3.0\times$ 5-bar impulse surge MUST NOT be vetoed merely because session-cumulative TOD-RVOL is still warming up.
      3. **Hybrid RVOL (`hybrid_rvol`)**: `0.60 * bar_rvol + 0.40 * tod_rvol`. Blends localized candle thrust with session pace for robust conviction scoring.
      4. **Option Contract Microstructure (Contract Turnover & Vol/OI Ratio)**: All options setups (`OPTIONS_MOMENTUM`, `GAMMA_BLAST`, `INDEX_CALL_SETUP`, `INDEX_PUT_SETUP`) MUST evaluate the contract itself (Turnover $\ge ₹2\text{ Cr}$, Vol/OI $\ge 1.0\times$ or $1.2\times$). Never substitute underlying stock volume as a proxy for option contract liquidity.
    - **CVD & Flow Absorption Protection**: Never approve a bullish breakout if 5m Cumulative Volume Delta shows `BEARISH_EXHAUSTION` (passive limit selling absorbing aggressive market orders), or a bearish breakdown with `BULLISH_EXHAUSTION`.
    - **Directional VWAP Harmony**: Never enter counter-trend fades or knife-catches when spot is trending on the adverse side of VWAP with negative/positive momentum. All mean-reversion setups require structural exhaustion and location edge.

50. **Canonical Active Exchange Lot Sizes & Instrument Master Authority (Zero Obsolete Figures)**:
    - **Single Source of Truth**: All lot sizes, tick sizes, freeze limits, and multipliers MUST resolve strictly from `market.instruments.STANDARD_LOT_SIZES` and `market.instruments.get_fno_lot_size(symbol)`.
    - **Active Official Contract Multipliers**:
      - `NIFTY`: **65** (NSE/FAOP/70616; strictly 65, never legacy 75, 50, or 25)
      - `BANKNIFTY`: **30** (strictly 30, never legacy 35, 25, or 15)
      - `FINNIFTY`: **60** (strictly 60, never legacy 65, 40, or 25)
      - `MIDCPNIFTY`: **120** (strictly 120, never legacy 140, 75, or 50)
      - `SENSEX`: **20** (for active Nov/Dec 2026 expiries) / **25** (for Jan 2027+ expiries per BSE Notice 20260930-58; strictly never legacy 10 or indecisive "10/20")
      - `BANKEX`: **30** (strictly 30, never legacy 15)
    - **Zero-Tolerance for Obsolete Citing in AI Explanations or Code**:
      - AI agents, models, and developers are strictly forbidden from citing or using legacy numbers in prose, chat explanations, test fixtures, docstrings, or mathematical examples (e.g., reciting "NIFTY 1 lot (75 qty)" or "SENSEX 10").
      - Every calculation of contract turnover, premium risk, portfolio exposure, margin, or order size MUST strictly utilize the canonical active expiry-dated lot size (`get_fno_lot_size(symbol, expiry_date=...)`) from `STANDARD_LOT_SIZES` and `market.rule_schedule` session clocks.

51. **No-FOMO Engineering, Pre-Edit Signature Verification, Boundary Honesty & Zero-Duplication Mandate**:
    - **No-FOMO Guardrails (Zero Chasing, Zero Forced Trades)**:
      - Enforce immutable `no_chase_boundary` checks bound to server-side `preview_hash` (`engine/order_lifecycle.py`); bought options MUST validate side-aware ask price against `no_chase_boundary`.
      - Freeze cash constituent signals as `CAS_FROZEN` across Closing Auction Session windows (`is_cas_window` / `15:30–15:45 IST` per `market/rule_schedule.py`, e.g. `engine/feature_bus.py:compute_constituent_lead_lag`).
      - Returning `NO_TRADE`, `HOLD`, `BLOCKED`, or `UNAVAILABLE` is always a valid institutional outcome — NEVER relax stop-loss geometry, `R:R >= 1:3.0`, cooldown gates, stale VIX (`>30s`), or event-shield vetoes merely to manufacture trade frequency.
    - **Pre-Edit Signature & Schema Parity Verification**:
      - Before calling or wrapping any internal symbol (`Quote`, `rule_schedule`, `execute_order_intent`, broker clients, OpenClaw/MCP routers), inspect its exact signature/dataclass definition in source first; never guess positional args, field names, or defaults.
      - Update `web/openclaw.py`, FastAPI routers, and `web/mcp.py` in lockstep so every OpenClaw skill route remains 100% aligned with `app.openapi()["paths"]`.
    - **Boundary Exception & Auth Honesty**:
      - Never let disconnected/unauthenticated broker states (`BrokerAuthError`, `ConnectionError`, network timeouts, malformed XML/CSV feeds) escape as raw HTTP 500s or disappear inside `except Exception: pass`.
      - Catch explicit exceptions, log structured diagnostics (`logger.warning`/`error`), and surface honest `UNAVAILABLE` or `DEGRADED` payloads with explicit provenance tags.
    - **Zero Duplication & Single-Source Utility Imports**:
      - Never redefine local `IST = timezone(...)`, hardcoded `Path.home() / ".trading_platform"` paths, ad-hoc symbol normalizers, or local market-close clocks. Always import `IST` from `config.constants`, paths from `config.paths`, symbols from `market.instruments.canonical_symbol`, and cutoffs from `market.rule_schedule`.
      - Never clone indicator math, DataFrame tz-stripping/session slicing, or bounded TTL caches locally: import ATR/RSI/CHOP/Squeeze/EMA/MACD/BB/Session-VWAP (Wilder EWM `alpha = 1/period`) from [`analysis/technical.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/technical.py), DMI/ADX from [`analysis/dmi_filter.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/dmi_filter.py), `ensure_tz_naive_index` / `normalize_ohlcv_df` / `isolate_session_bars` from [`market/ohlcv_utils.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/ohlcv_utils.py), and `BoundedTTLCache` / `SingleFlightCache` from [`market/single_flight_cache.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/single_flight_cache.py).
    - **Shift-Left Regression Guards**:
      - Pair bug fixes and invariant updates with deterministic assertions in `tests/` (`tests/test_verified_market_safety.py`, `tests/test_system_invariants_guard.py`, `tests/test_alert_identity_invariants.py`).

---

## 3. LLM Model Hierarchy & Multi-Key Resilience

### Configured Active Defaults (`agent/core.py` — Verified 25 Nov 2026)

| Priority | Model ID | Latency / Tooling | Best For |
| :---: | :--- | :--- | :--- |
| 1 | `qwen/qwen3.8-27b` | ~389 ms · ✅ Tool-calling | **Fast-LLM (Groq)**: Real-time tool calls, parallel debate rounds, synthesis |
| 2 | `openai/gpt-oss-120b` | ~446 ms · ❌ No tools | **Deep-LLM (Groq)**: Pure-text reasoning (`<= 1.5k` tokens, zero tools attached) |
| 3 | `openai/gpt-oss-20b` | ~471 ms · High TPM | High-throughput fallback for text synthesis |

**Deprecated by Groq**: `qwen/qwen3.6-27b`, `groq/compound-mini`, and `llama-3.3-70b-versatile` have been removed from Groq Cloud (return 404). Do NOT reference them.

### Other Supported LLM Providers (`agent/core.py`)

| Provider | Env Var | Configured Default(s) |
| :--- | :--- | :--- |
| **Gemini** | `GEMINI_API_KEY` | `gemini-3.8-flash`, `gemini-3.8-flash-thinking`, `gemini-3.5-flash-lite` |
| **NVIDIA NIM** | `NVIDIA_API_KEY` | `meta/llama-3.2-11b-vision-instruct` (or `qwen/qwen3.8-27b`) |
| **OpenRouter** | `OPENROUTER_API_KEY` | Multi-model gateway fallback |
| **Anthropic** | `ANTHROPIC_API_KEY` | `claude-sonnet-4-7` |
| **OpenAI** | `OPENAI_API_KEY` | `gpt-4o` |

### Dual-LLM Routing & Calibrated Token Budgets

- **Fast-LLM** (`AI_FAST_PROVIDER`): Routes parallel debate rounds for sub-second extraction.
- **Deep-LLM** (`AI_DEEP_PROVIDER`): Reserved for Facilitator consensus and final Fund Manager synthesis.
- Wrap all debate futures in defensive **18.0s timeout** wrappers with deterministic quantitative fallbacks.
- **Bounded Token Budgets**:
  - `alert_scrutiny`: `max_tokens=500`
  - `quick_scan`: `max_tokens=500`
  - `persona_agent`: `max_tokens=650`
  - Multi-agent debate rounds: `max_tokens=550–650`
  - Facilitator consensus: `max_tokens=850`
  - Fund Manager synthesis: `max_tokens=1200`

---

## 4. Environment & Common Commands

### ⚡ Rapid Iteration Protocol (Zero Wait-Time Invariant)
- **During Active Iteration & Debugging**:
  - **DO NOT** run `scripts/validate_all.py` on every minor edit (it spins up full Vitest + Ruff + multi-worker Pytest).
  - Run targeted tests directly with the repo `.venv` / active Python 3.13 interpreter (on Windows PowerShell use `;` between commands and `npm.cmd` rather than `npm`):
    `python -m pytest tests/test_verified_market_safety.py -q`
  - Restart the background daemon via `scripts\service.ps1 -Action restart` after Python runtime edits.
- **Pre-Push / Release Gate Only**:
  - Reserve `validate_all.py --fast` / `--full` or full Vitest (`npm.cmd --prefix macos-app test -- --run`) for final verification.

```powershell
# Services & Lifecycle (Detached background daemon — 0 agent tasks, no prompt lock)
powershell -ExecutionPolicy Bypass -File scripts\service.ps1 -Action restart
powershell -ExecutionPolicy Bypass -File scripts\service.ps1 -Action status
powershell -ExecutionPolicy Bypass -File scripts\service.ps1 -Action stop

# Targeted Backend & Frontend Verification (Windows PowerShell)
python -m pytest tests/test_verified_market_safety.py tests/test_rule_schedule_clock_sweep.py -q
npm.cmd --prefix macos-app test -- --run

# Fast Pre-Commit Gate — USE ONLY ON EXPLICIT USER REQUEST OR FINAL PRE-PUSH
python scripts/validate_all.py --fast
```

---

## 5. On-Demand Skills Directory

Detailed architectural runbooks and step-by-step procedures are maintained under [`.agents/skills/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills):

| Skill | File | Purpose |
| :--- | :--- | :--- |
| **Live Trading Execution** | [`.agents/skills/live-trading-execution/SKILL.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills/live-trading-execution/SKILL.md) | Order lifecycle state machine, safety gates, UNKNOWN_FREEZE, reconciliation honesty |
| **Alert System** | [`.agents/skills/alert-system/SKILL.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills/alert-system/SKILL.md) | Alert lifecycle, 4-stage pre-LLM filter, detector registration, scrutiny tiers |
| **Frontend Development** | [`.agents/skills/frontend-development/SKILL.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills/frontend-development/SKILL.md) | React/Electron component architecture, Bloomberg color tokens, SSE, build pipeline |
| **Multi-Agent System** | [`.agents/skills/multi-agent-system/SKILL.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills/multi-agent-system/SKILL.md) | Smart Funnel, 13 specialist personas, Dual-LLM routing, tool definitions |
| **Quantitative Analysis** | [`.agents/skills/quantitative-analysis/SKILL.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills/quantitative-analysis/SKILL.md) | RRG, Forensic audits, SMC, VPA, Position sizing, Trade lifecycle |
| **FastAPI Sidecar** | [`.agents/skills/fastapi-sidecar/SKILL.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills/fastapi-sidecar/SKILL.md) | REST endpoints, SSE streaming, OAuth handlers, frontend bridges |
| **Broker Management** | [`.agents/skills/broker-management/SKILL.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills/broker-management/SKILL.md) | Adding/debugging broker auth, OAuth callbacks, TOTP login |
| **Backtesting** | [`.agents/skills/backtesting/SKILL.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/.agents/skills/backtesting/SKILL.md) | Vectorized & regime-based strategy backtesting, options backtesting |
