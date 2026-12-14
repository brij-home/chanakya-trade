# Alert System Deep Invariants, Scrutiny & Calibration Reference

## 1. Alert Scrutiny: Tier 1 & Tier 2 (`engine/alert_scrutiny.py`)
- **Tier 1 (`_tier1_sanity_check`, 0 tokens)**: Validates direction coherence, R:R >= 2.0, entry within 1.2% of pivot, minimum contract/daily turnover, and dynamic ATR / price-tier SL floors (`engine.dynamic_risk.resolve_price_tier`, `clamp_dynamic_risk`). Never hardcode `max(1.0, ...)` or static commodity/index point floors.
- **Tier 2 (`_tier2_llm_scrutiny`, <2.5s timeout)**: Fast-LLM devil's advocate returning `APPROVED` / `REJECTED` / `QUANT_VERIFIED` (`ScrutinyResult`).
- **Conviction Integrity**: `detector_circuit_breaker.py` (`HALTED` suppressed; `PROBATION` 0.75× multiplier) MUST survive downstream scrutiny: `target.confidence = max(target.confidence, int(round(scrutiny.score * cb_multiplier)))`.
- **Evidence Qualification**: T0.5/T1/T2 milestones never feed `record_outcome()`. Only terminal alert-path observations with explicit current quote + immutable entry/initial-stop anchors calibrate degradation (`ALERT_FORWARD_PATH_TERMINAL`); positive edge / Kelly / `HEALTHY` require verified broker fills.

## 2. Tri-Directional Calibration & Options Symmetry
- Apply structural/directional guards symmetrically across NIFTY (Tue weekly), SENSEX (Thu weekly), monthly indices, and single-stock options:
  - VWAP directional harmony (Calls above VWAP, Puts below VWAP) and scale-separation sanity (`0.15×–3.50×` option entry ratio).
  - 0DTE afternoon theta exhaustion (14:15+ IST on active weekly expiries / expiry-week stock F&O).
  - **Zero Unilateral Patches**: Any Bull guard (Dead-Cat Bounce, Bull Trap) requires its exact Bear mirror (Short-Squeeze, Bear Trap), plus Neutral spread routing (`engine/detectors/defined_risk_neutral.py`) when ADX < 25 and VIX <= 15.
  - Evaluate recent 2–3 candle dynamic momentum rather than static morning extremes.
  - Anchor stop/target checks to immutable entry (`trigger_level` / `entry_price`), quarantine per-alert serialization errors in `engine/storage/alert_repository.py`, and decouple `DE_RISK_0_5R` from `T1_ACHIEVED` / `BREAKEVEN_LOCKED`.

## 3. Anti-Stale Data, Delta Parity & Hedged Spreads
- **Warehouse & Memory TTLs**: Active intraday bars in `market/history.py` must not lag > `max(intv_sec * 1.5, 90.0s)`. Tier-1 memory TTLs: 1m=`15s`, 3m=`30s`, 5m=`45s`, 15m=`90s`, Daily=`3600s`.
- **Session VWAP & Temporal Gate**: `VwapSessionCache` uses `60s` active TTL aligned to `market.rule_schedule` (`09:15–15:30` cash/expiring index, `09:15–15:45` non-expiring derivatives post-`2026-12-07`, `09:00–23:55` MCX), day-rollover purge, and `include_live_candle=True`. Intraday detectors abort with `DATA_FEED_STALE` if latest bar lags >15 minutes.
- **Delta Parity & Spreads**: `Option Risk = |Spot SL - Spot| × |Delta|`. If Spot SL >55 Nifty pts (>125 BankNifty pts) or delta-derived option risk >28% of premium, enforce `preferred_vehicle = "SPREAD_ONLY"`.
- **Mean-Reversion VWAP Boundary**: Top-reversals require `spot >= VWAP × 1.0002`, bottom-reversals `spot <= VWAP × 0.9998`, with retreat/bounce between `0.08%` and `0.35%` off the extreme.
- **Fyers Level-3 TBT**: 15 NSE CM/NFO symbols across 3 channels (Slots 0–4, 5–9, 10–14).

## 4. RCA-First, Ingestion & Reliability
- Zero shadow `send_push()` calls: route setups through `auto_alert_engine.ingest_execution_gate_report()` and durable SQLite outbox (`engine/outbox_worker.py`).
- Fix alert storms at the source (`generate_alert_id()`, semantic cluster dedup, cooldowns), never with UI debounces or inline `_load()` regex migrations (`scripts/remediate_corrupted_alerts.py` for offline repair).
- Never use `except: pass` or trigger on zero/synthetic quotes; log context and emit `DATA_UNAVAILABLE` / `DATA_DEGRADED`.
