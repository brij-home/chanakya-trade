# Quantitative Models, Calibration & Truthfulness Reference

## 1. Dynamic ATR Calibration & 4-Pillar Invalidation (`engine/dynamic_risk.py`, `engine/position_sizer.py`)
1. **Structural Invalidation Anchor**: Anchor SL to OB bottom/top, Fractal Swing Low/High, or OI Writing Wall ± noise buffer.
2. **Universal Microstructure Noise Floor**: Use `get_dynamic_noise_floor(symbol, ltp, atr_5m)` (`1.25 × ATR_5m` or `sqrt(5/375) × Daily_ATR`, bounded by `resolve_price_tier(ltp).abs_min_risk_pts`). Zero hardcoded index dictionaries.
3. **Derivative Greek Translation**: Map spot invalidation to option premium via second-order Taylor expansion (`ΔP ≈ Δ·ΔS + ½·Γ·ΔS² - Θ·Δt`). Zero static option percentage stops (e.g. `-18%`/`-22%`).
4. **Capital Governor Sizing**: Scale quantity/lots down via `calculate_position_size` (with 50% expiry-week stock F&O physical-delivery discount) rather than squeezing structural stops.
   - Timeframe ATR bounds: Intraday `0.35×–1.50×`, Swing 1h `0.80×–2.20×`, Daily `1.20×–3.50×`, Weekly `1.80×–5.00×`.
   - Off-number stop calibration (`calibrate_off_number_stop`): buffer ±`0.15 × ATR` away from round psychological levels (within 0.15%).

## 2. Global Macro Transmission (`market/global_macro.py`)
High-correlation macro drivers: **GIFT NIFTY** (~0.96), **NASDAQ 100** (~0.82, IT), **DXY** (-0.74, EM/FII flows), **Brent Crude** (-0.78 Paints/OMCs/Aviation, +0.82 Upstream), **US 10Y Yield** (-0.70, growth PE), **US VIX vs India VIX** (~0.68).

## 3. Security 360 Truthfulness Contract (`engine/security_360.py`)
- Missing/zero live quote → `_status="UNAVAILABLE"`, `current_price=0.0`, `decision=None`, `methodology_lenses=[]`.
- `valuation_fair_value` → real DCF or `None` (`valuation_status="UNAVAILABLE"`, never `price × 1.15`).
- `forensic_status` → `audit_company_forensics()` result or `UNAVAILABLE` (never hardcoded `"CLEAN"`).
- `decision` → `None` whenever `methodology_lenses` is empty.

## 4. Interception, Turtle Soup & Regime Governor
- **3-Stage Interception (`engine/alert_model.py`, `engine/auto_alert_engine.py`)**: `STALK` → `PRIMED` (±0.35% pivot proximity, `alert_primed` SSE) → `IGNITED` (micro-confirmation).
- **Turtle Soup (`engine/detectors/turtle_soup.py`)**: Bullish Spring (sweeps PDL ≤ 0.75%, lower wick ≥ 35%, closes back above) and Bearish Upthrust (sweeps PDH ≤ 0.75%, upper wick ≥ 35%, closes back below), targeting R:R >= 1:3.0.
- **Regime Governor (`analysis/regime_governor.py`)**: `TREND_EXPANSION` (VIX 13–18.5, min scrutiny 70%), `BALANCED_CHOP` (VIX <12.5 or <0.45% ORB band, min 80% + RVOL >= 2.0×), `VOLATILITY_EXPANSION_EXPIRY` (post 13:15 IST, min 75%), `MACRO_SHOCK` (VIX >=19 or Macro <= -50, spreads only, min 85%).
- **Retail Coaching & Spreads**: `evaluate_preflight()` (`engine/risk_limits.py`), `engine/defined_risk_spreads.py`, `engine/charges.py` (Apr 2026 STT: 0.05% Fut sell, 0.15% Opt sell/exercise).
- **Honest Empty States**: Never use `except Exception: pass` or cross-contaminate universe queries; emit `COMPLETE_ZERO_MATCHES` or `UNAVAILABLE`.
