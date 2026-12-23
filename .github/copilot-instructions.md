# ChanakyaTrade — GitHub Copilot PR Review Instructions

Follow [`AGENTS.md`](../AGENTS.md) and [`docs/SAFETY_CONTRACTS.md`](../docs/SAFETY_CONTRACTS.md) as the single source of truth. Do not duplicate or override those contracts. Flag only high-signal defects, regressions, and safety risks.

## Always Check

1. **Architecture & SSOT Violations**
   - Import `IST` / `IST_ZONE` from `config/constants.py`, paths from `config/paths.py`, indicators from `analysis/technical.py` and `analysis/dmi_filter.py`, OHLCV normalization/session isolation from `market/ohlcv_utils.py`, and caches from `market/single_flight_cache.py`.
   - Flag new hardcoded `15:30`/`15:15` cutoffs (must use `market/rule_schedule.py`), hardcoded lot sizes (must use `market/instruments.py`), hardcoded `8765` ports, or Python modules growing past 800 lines.
   - Keep `web/openclaw.py`, FastAPI routes, and read-only `web/mcp.py` in schema parity.
   - Keep `config.discovery_policy` (`FNO_ONLY` default) enforced with no `CHANAKYA_TESTING` scope bypass; preserve exit monitoring for existing exposures.

2. **Silent Exception Handling**
   - Flag bare `except: pass`, swallowed errors without structured logging, or silent fallback values (e.g., substituting fake VIX `13.5`/`14.5`, synthetic `price * 1.15`, or returning `FILLED_PAPER` on paper exceptions).

3. **Broker API Rate Limiting & WebSocket Hygiene**
   - Flag Fyers calls that bypass `market/fyers_rate_gate.py` (`DATA` vs `TRANSACTION+USER INFO` split, `-429`/`429` cooldown) or exceed `MAX_FYERS_WS_CONNECTIONS=5` / 15-symbol TBT budget.
   - Flag blocking work inside TBT/WebSocket RAM callbacks or FastAPI async handlers (must offload via `asyncio.to_thread`).

4. **Authentication, Credentials & Token Safety**
   - Flag committed `.env` files, logged tokens/API keys/secrets, missing auth/CSRF checks on mutating routes, unvalidated OAuth/redirect URLs, or missing `account_id` isolation on order/stream reconciliation.
   - Preserve SEBI IPv4 `socket.getaddrinfo` binding in `app/main.py` and Fyers 06:30 IST daily token expiry handling.

5. **Duplicate Order Prevention & Fail-Closed Execution**
   - Flag any path bypassing `PREVIEW -> preview_hash -> CONFIRMED -> SUBMITTING` or calling broker mutation APIs directly outside `engine/order_lifecycle.py`.
   - Flag field-derived idempotency keys, `INSERT OR REPLACE` on order/audit ledgers, missing `assert_live_execution_allowed()` / `validate_pretrade()` ordering, or live multi-order baskets/slicing/auto-GTT enabled without durable recovery.
   - Ambiguous/timed-out live responses must transition to `UNKNOWN_FREEZE` with `broker_order_id=None`.

6. **Trading Risk-Control Regressions**
   - Flag any bypass of `LIVE_EXECUTION_QUALIFIED=1` / `ALLOW_LIVE_TRADING=1`, `TRADING_MODE=PAPER` default, `GET /api/mode` server authority (`OBSERVE -> DEMO`, `SIMULATE -> PAPER`, `EXECUTE -> LIVE`), detector circuit breaker (`HALTED`/`PROBATION`), or Bull/Bear/Neutral symmetry.
   - Alert IDs must come strictly from `engine/alert_identity.py` (no timestamps or UUIDs).

7. **Market-Data Timestamp Correctness & Freshness**
   - Flag naive `datetime.now()` / `datetime.utcnow()` (breaks UTC CI runners; use `datetime.now(IST)` or timezone-aware UTC).
   - Flag missing freshness checks (quotes/VIX `<= 30s`, bars `<= 1.5x` interval / `90s`, VWAP TTL `<= 60s`, `CAS_FROZEN` during Closing Auction windows).

8. **Look-Ahead Bias & Quantitative Integrity**
   - Flag centered swings, future bar leakage, unisolated cross-session OHLCV windows, raw daily RVOL before 14:00 IST, synthetic IV rank substituting realized volatility, or unverified `VERIFIED_BROKER_FILL` / forward-path observations granting positive edge or Kelly sizing.

9. **Position Sizing & Effective-Dated Rules**
   - Flag one-lot floors erasing mandatory risk reductions, missing expiry-week stock F&O 50% discount, static quantity-freeze constants, or stale expiry/lot/STT constants (`engine/charges.py` Apr 2026 STT; `SENSEX` 20 vs Jan 2027+ 25 lot size).

10. **AI Provider Fallback & Budgets**
    - Flag raw-tick LLM calls bypassing the 4-stage pre-LLM filter, missing `18.0s` timeouts or deterministic quant fallbacks, deprecated model IDs, or broken prompt prefix-caching ordering.

11. **Resource Leaks**
    - Flag unclosed `httpx` clients/WebSockets/DB connections (missing context managers), non-daemon background threads, unbounded in-memory caches (use `BoundedTTLCache`/`SingleFlightCache`), or new persistent singletons missing `reset_all()`.

12. **Performance Regressions**
    - Flag inline pandas `.ewm()`/`.rolling()` in detectors (must use FeatureStore SSOT), N+1 REST/DB loops in hot paths, or heavy synchronous I/O on the FastAPI event loop.

13. **Missing Regression Tests & Security Hygiene**
    - Flag bug fixes or behavior changes to `engine/`, `market/`, `brokers/`, `web/`, or risk/execution rules lacking targeted regression tests (including negative/fail-closed cases).
    - Flag unsafe workflow expressions (`${{ github.event.* }}` inside shell `run:`), missing `permissions:` blocks, or unpinned third-party GitHub Actions.
