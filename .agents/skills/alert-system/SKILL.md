---
name: alert-system
description: >-
  Full alert system runbook for ChanakyaTrade: alert lifecycle, 4-stage
  pre-LLM filter, detector registration, scrutiny tier 1/2 flow, and
  how to add new detector types in engine/detectors/.
---

> **Baseline:** Read [`docs/SAFETY_CONTRACTS.md`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/docs/SAFETY_CONTRACTS.md) before changes and preserve [`tests/test_verified_market_safety.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/tests/test_verified_market_safety.py).
> **Deep Reference:** For scrutiny circuit breakers, tri-directional symmetry, anti-stale TTLs, delta parity, and RCA protocol, read [references/invariants-and-calibration.md](./references/invariants-and-calibration.md).

# Alert System Runbook

## 1. Alert Lifecycle & Key Modules

`[STALK] -> [PRIMED (±0.35%)] -> [IGNITED] -> [T1_ACHIEVED / T2_ACHIEVED / INVALIDATED / EXPIRED]`

| Module | Responsibility |
| :--- | :--- |
| `engine/alert_identity.py` | Deterministic `generate_alert_id()` (`aa-{type}-{symbol}[-{variant}]-{YYYYMMDD}`), `semantic_cluster_key()`, `canonical_alert_symbol()` |
| `engine/alert_model.py` | `AutoAlert` dataclass, status transitions, `record_audit()` |
| `engine/feature_bus.py` & `engine/signal_enrichment.py` | `SharedFeatureBus`, `CAS_FROZEN` constituent lead-lag, live `PRIMED` F&O margin preflight |
| `engine/alert_evaluator.py` & `engine/alert_expiry.py` | Target/SL evaluation using `market.rule_schedule` & expiry classification |
| `engine/alert_scrutiny.py` | Tier 1 math sanity + Tier 2 Fast-LLM devil's advocate |
| `engine/auto_alert_engine.py` & `engine/outbox_worker.py` | Detector dispatch, semantic dedup, SSE broadcast, durable Telegram outbox |
| `engine/detectors/` | Modular detectors (`FNO_ONLY` prioritized; all must use `generate_alert_id`) |

---

## 2. Mandatory 4-Stage Pre-LLM Filter

Every candidate MUST pass all 4 stages sequentially before invoking any LLM:
1. **Lockout Gate**: Skip if market closed (`get_current_ist_session()`) or `alert_on_cooldown(symbol, alert_type)`.
2. **In-Memory Dedup Cache**: Skip identical `symbol:alert_type:round(price, 1)` seen within 90s.
3. **Deterministic Quant Gate**: Reject weak technical confidence (`< 70`), `rr_ratio < 2.0`, or off-stage equities.
4. **LLM Pool Circuit Breaker**: Check `get_fast_provider().is_pool_available()`; fall back locally to `_quant_fallback_scrutiny(alert)` in ~0ms if pooled keys are cooling down.

---

## 3. Adding & Registering a New Detector

1. Create `engine/detectors/<name>.py` returning `AutoAlert | None`.
2. Reuse canonical SSOT helpers (never clone ATR, RSI, ADX, tz-stripping, or TTL caches):
   - Indicators: `analysis/technical.py` (`compute_atr_value`, `compute_rsi_value`, `session_vwap_series`) and `analysis/dmi_filter.py` (`compute_adx`)
   - OHLCV & session boundaries: `market/ohlcv_utils.py` (`normalize_ohlcv_df`, `isolate_session_bars` — never `df.iloc[:N]` on multi-session `DatetimeIndex`)
   - Bounded caches: `market/single_flight_cache.py` (`BoundedTTLCache`)
   - Lot sizes & cutoffs: `market/instruments.py` (`get_fno_lot_size`) and `market/rule_schedule.py`
3. Register in `engine/detectors/__init__.py`, wire into `engine/auto_alert_engine.py`, and add type slug to `engine/alert_model.py`.
4. Add multi-session synthetic tests in `tests/` (zero network calls).

---

## 4. Verification Commands

```powershell
python -m pytest tests/test_alert_identity_invariants.py tests/test_alert_scrutiny.py -q
python -m pytest tests/test_auto_alerts.py tests/test_alert_revamp.py -q
```
