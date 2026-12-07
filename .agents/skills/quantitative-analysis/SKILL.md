---
name: quantitative-analysis
description: >-
  Quantitative analysis workflows in chanakya-trade, including RRG (Relative Rotation Graph)
  sector momentum, Forensic accounting audits (Beneish M-Score, Altman Z-Score, Piotroski F-Score),
  SMC market structure, volume profile analysis, multibagger screening, position sizing,
  and volatility risk-parity with Indian F&O contract lot quantization.
---

# Quantitative Analysis & Risk Engine Runbook

<!-- TOC -->
- [1. RRG Sector Momentum](#1-rrg-sector-momentum)
- [2. Forensic Accounting](#2-forensic-accounting)
- [3. Position Sizing & Risk-Parity](#3-position-sizing--risk-parity)
- [4. Smart Money Concepts (SMC)](#4-smart-money-concepts-smc)
- [5. Volume Price Analysis (VPA)](#5-volume-price-analysis-vpa)
- [6. Multibagger Engine](#6-multibagger-engine)
- [7. Trade Lifecycle & Trailing Stops](#7-trade-lifecycle--trailing-stops)
- [8. Two-Tier Execution Gate](#8-two-tier-execution-gate)
- [9. 3-Axis Magic Trend Engine](#9-3-axis-magic-trend-engine)
- [10. Dynamic ATR Trade Level Calibration](#10-dynamic-atr-trade-level-calibration)
- [11. Retail Protection & Behavioral Coaching](#11-retail-protection--behavioral-coaching)
- [12. Global Macro Correlation & Sector Transmission](#12-global-macro-correlation--sector-transmission)
- [13. Institutional Security 360 Truthfulness Contract](#13-institutional-security-360-truthfulness-contract)
- [14. Testing](#14-testing)
<!-- /TOC -->

---

## 1. RRG Sector Momentum

[`analysis/sector_rotation.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/sector_rotation.py) — Models rotation across 10 NSE sectors relative to NIFTY 50.

| Metric | Description |
| :--- | :--- |
| **JdK RS-Ratio** | Rolling relative strength (>100 = outperforming) |
| **JdK RS-Momentum** | Rate of change of RS-Ratio (>100 = accelerating) |

| Quadrant | RS-Ratio | RS-Momentum | Meaning |
| :--- | :---: | :---: | :--- |
| `LEADING` | ≥100 | ≥100 | Strong uptrend, high momentum |
| `WEAKENING` | ≥100 | <100 | Positive but decelerating |
| `LAGGING` | <100 | <100 | Underperforming benchmark |
| `IMPROVING` | <100 | ≥100 | Early recovery phase |

```python
from analysis.sector_rotation import get_sector_rrg_matrix, get_stock_tailwind

matrix = get_sector_rrg_matrix()
tailwind = get_stock_tailwind("INFY")
# tailwind.quadrant → "LEADING", tailwind.tailwind_score → 95, tailwind.alignment → "STRONG_TAILWIND"
```

---

## 2. Forensic Accounting

[`analysis/forensic.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/forensic.py) — Screens for balance sheet distress and earnings manipulation.

| Model | Threshold | Interpretation |
| :--- | :--- | :--- |
| **Beneish M-Score** | > −1.78 | High probability of earnings manipulation |
| **Altman Z''-Score** | > 2.60 / 1.10–2.60 / < 1.10 | SAFE / GREY / DISTRESS |
| **Piotroski F-Score** | 8–9 / 4–7 / 0–3 | High / Average / Weak quality |
| **Promoter Pledge** | >10% / >20% | Warning / Critical margin call risk |

```python
from analysis.forensic import audit_company_forensics

report = audit_company_forensics("RELIANCE")
# report.quality_rating → "A+" | "A" | "B" | "C" | "D"
# report.overall_forensic_verdict → "CLEAN_PASS" | "MILD_WARNING" | "RED_FLAG"
# report.beneish_m_score, report.altman_z_score, report.piotroski_f_score
```

---

## 3. Position Sizing & Hierarchical Dynamic Risk Scaling

[`engine/dynamic_risk.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/dynamic_risk.py) & [`engine/position_sizer.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/position_sizer.py)

| Sizing & Risk Framework | Description |
| :--- | :--- |
| `hierarchical_dynamic_risk` | 5-tier institutional model: Segment → Price Tier → Sector Beta → VIX Regime → Regulatory Guardrails |
| `atr_volatility` | Timeframe-adaptive ATR volatility bounding (Intraday $0.35\times-1.50\times$, Swing $0.80\times-2.20\times$, Positional $1.80\times-5.00\times$) |
| `fixed_fractional` | Direct structural stop distance sizing with circuit headroom haircut |
| `half_kelly` | Half-Kelly criterion ($f^* \times 0.5$) for capital preservation |

**F&O Lot Quantization (Official Nov 2026 / Jan 2027 Canonical Master)**: Auto-resolves via `market.instruments.get_fno_lot_size(symbol, expiry_date=...)` & `STANDARD_LOT_SIZES`:
- Benchmark Indices: `NIFTY: 65`, `BANKNIFTY: 30`, `FINNIFTY: 60`, `MIDCPNIFTY: 120`, `SENSEX: 20` (pre-Jan 25, 2027) / `25` (for `2027-01-25+` expiries per BSE Notice `20260930-58`), `BANKEX: 30`.
- Also use signed Dealer Exposure (`market/options.py`, `market/vectorized_greeks.py` with `vanna` and 1-day `charm`), strictly causal VPIN + 50-depth `multi_layer_obi` (`analysis/order_flow.py`), intraday FutEq MWPL utilization (`market/fno_ban.py`), and shared feature caching (`engine/feature_bus.py`).
- All 219 NSE Single-Stock Derivatives: (including newly listed post-Nov 2024 additions: `SWIGGY: 1825`, `WAAREEENER: 175`, `HYUNDAI: 275`, `SUZLON: 12700`, etc.).

```python
from engine.dynamic_risk import calculate_hierarchical_position_size, clamp_dynamic_risk

# 5-Tier Hierarchical Dynamic Position Sizing
size = calculate_hierarchical_position_size(
    symbol="INFY",
    entry_price=1500.0,
    stop_loss=1470.0,
    capital=200000.0,
    target_risk_pct=1.5,
    timeframe="INTRADAY",
)
# size["shares"], size["lots"], size["capital_allocated"], size["risk_amount"], size["price_tier"]
```

---

## 4. Smart Money Concepts (SMC)

[`analysis/market_structure.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/market_structure.py)

- **Fractal Swing Points**: HH, HL, LH, LL classification.
- **Structural Shifts**: `CHoCH` (reversal transition), `BOS` (confirmed continuation).
- **Order Blocks**: Unmitigated institutional accumulation/distribution bases.
- **Fair Value Gaps (FVG)**: 3-bar price imbalances with fill ratios.
- **Liquidity Sweeps**: Stop-hunts piercing support/resistance with immediate reclaim.

```python
from analysis.market_structure import analyze_market_structure

report = analyze_market_structure("RELIANCE")
# report.regime → "BULLISH" | "BEARISH" | "RANGING"
# report.setup_type → "BREAKOUT_EXPANSION" | "BOTTOM_FISHING_SPRING" | "PULLBACK_RETEST"
```

---

## 5. Volume Price Analysis (VPA)

[`analysis/volume_profile.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/volume_profile.py)

| Metric | Threshold | Meaning |
| :--- | :--- | :--- |
| **RVOL** (20D/50D) | >2.0× | Institutional expansion |
| **VSA Absorption** | — | Stopping Volume, Effort vs Result |
| **Volume Profile** | — | POC, VAH, VAL levels |

---

## 6. Multibagger Engine

[`analysis/multibagger.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/multibagger.py)

- **Minervini 8-Point Trend Template**: Strict MA alignment, 52-week boundaries, 200 SMA slope.
- **Weinstein Stage 2 Breakout**: Stage 1 base expansion → Stage 2 markup.
- **VCP Contraction**: Progressive narrowing (20% → 10% → 4%) with dry volume.
- **Multibagger Score (0-100)**: Combines Stage 2 + Minervini + RRG tailwinds + Forensic safety.

---

## 7. Trade Lifecycle & Trailing Stops

[`engine/trade_lifecycle.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/trade_lifecycle.py)

| Event | Action |
| :--- | :--- |
| **+2R Payoff** | Book 33–50% profit, shift stop to Breakeven (+0.2% costs) |
| **Structure Trail** | Trail stop behind verified Higher Low swing supports |
| **Chandelier Trail** | Highest Close − (3.0 × ATR) |
| **Runner Protection** | Hold remaining until structural invalidation |

---

## 8. Two-Tier Execution Gate

[`analysis/execution_gate.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/execution_gate.py)

| Tier | Data Source | Outputs |
| :--- | :--- | :--- |
| **Tier 1 Strategic** (180–365D) | Historical quant: Minervini, Weinstein, SMC, RRG, Forensics | Strategic Conviction Score (0–100) |
| **Tier 2 Tactical** (Live) | Entry zone proximity, RVOL surge (≥1.3×), OI flow, TTM Squeeze | Tactical Score (0–100), Verdict (`🟢 READY` / `🟡 STALK` / `🔴 STAND_DOWN`) |

**Data Efficiency**: Single-source 250D OHLCV fetch, passed in-memory across analyzers (66% network reduction). SQLite cache (15min TTL). Normalize timestamps and isolate intraday sessions via [`market/ohlcv_utils.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/ohlcv_utils.py) (`ensure_tz_naive_index`, `normalize_ohlcv_df`, `isolate_session_bars`).

---

## 9. 3-Axis Magic Trend Engine

[`analysis/magic_trend.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/magic_trend.py) — Super-Investor scoring for Indian multibagger discovery.

| Axis | Weight | Criteria |
| :--- | :---: | :--- |
| **X (Moat & Quality)** | 35 pts | ROCE ≥20%, Low D/E, Pristine Forensics (Beneish <−1.78, Altman Z'' >2.60), CFO ≥80% |
| **Y (Growth & Migration)** | 35 pts | Sales/PAT CAGR ≥25%, Small/Mid runway, High reinvestment |
| **Z (Timing & Asymmetry)** | 30 pts | Weinstein Stage 2, Minervini 8/8, VCP pivot, PEG ≤1.0 |

Generates dynamic ATR trade tickets: Entry, Stop-Loss (1.2×ATR), Target 1 (2R), Target 2 (3.5R), and trailing stop rules.

---

## 10. Dynamic ATR Trade Level Calibration & Universal Invalidation SSOT

When generating automated trade plans or execution tickets (Invariant 38):

### The 4-Pillar Universal Dynamic Model:
1. **Pillar 1: Structural Invalidation Anchor (The "Why")**:
   - The stop-loss is never an arbitrary number or fixed percentage. It is anchored to the exact underlying price level where the thesis is broken:
     - `LONG`: `min(Demand OB Bottom, Fractal Swing Low, Put OI Writing Wall) - Noise Buffer`
     - `SHORT`: `max(Supply OB Top, Fractal Swing High, Call OI Writing Wall) + Noise Buffer`
2. **Pillar 2: Universal Microstructure Noise Floor (No Hardcoded Dictionaries)**:
   - Call `engine.dynamic_risk.get_dynamic_noise_floor(symbol, ltp, atr_5m)`:
     - Scales with realized 5m ATR (`1.25 × ATR_5m`) or Brownian square-root-of-time daily volatility (`sqrt(5/375) × Daily_ATR`).
     - Bounded by `resolve_price_tier(ltp).abs_min_risk_pts`.
     - Zero hardcoded index dictionaries (`{'NIFTY': 50}`).
3. **Pillar 3: Derivative Greek Translation (Taylor Expansion)**:
   - Map spot invalidation to option premium:
     $$\Delta P \approx \Delta \cdot \Delta S + \frac{1}{2}\Gamma \cdot (\Delta S)^2 - \Theta \cdot \Delta t$$
   - Never apply arbitrary percentage stops (e.g. static `-18%` or `-22%`), which distort risk across moneyness and DTE.
4. **Pillar 4: Volatility Position Sizing as Capital Governor**:
   - If market volatility requires a wide stop, do NOT squeeze the stop. Scale down lots via `engine.position_sizer.calculate_position_size`:
     $$\text{Quantity (Lots)} = \max\left(1, \left\lfloor \frac{\text{Capital} \times \text{Risk\%} \times \text{VIX\_mult}}{(\text{LTP}_{\text{opt}} - \text{SL}_{\text{opt}}) \times \text{Lot Size}} \right\rfloor\right)$$

| Timeframe | Holding Period | Volatility Budget |
| :--- | :--- | :--- |
| 5m / 15m | 1–3 Trading Sessions (Intraday Swing) | $0.35\times - 1.50\times$ Daily ATR (Brownian $\sqrt{t}$) |
| 1h | 2–5 Trading Days (Swing Pivot) | $0.80\times - 2.20\times$ Daily ATR |
| 1D / Daily | 5–15 Trading Days (Positional Markup) | $1.20\times - 3.50\times$ Daily ATR |
| 1W / Weekly | 3–8 Weeks (Trend Continuation) | $1.80\times - 5.00\times$ Daily ATR |

---

## 11. Retail Protection & Behavioral Coaching

[`engine/risk_limits.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/risk_limits.py), [`engine/risk_gate.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/risk_gate.py)

- **`evaluate_preflight()`**: Computes risk flags (`TILT_LOCKOUT`, `PYRAMID_INTO_LOSER`, `DAILY_LOSS_CAP`) without hard-blocking.
- **Coaching Advisory**: Prompts with failure probabilities and alternatives (reduce risk to 0.5%, cool off).
- **Double Confirmation**: Allows execution when user consciously confirms (`allow_override=True`).
- **Defined-Risk Spreads** ([`engine/defined_risk_spreads.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/defined_risk_spreads.py)): Bull/Bear Call/Put Spreads, Iron Condors with quantized payoff.
- **Tax Engine** ([`engine/charges.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/charges.py)): STCG 20%, LTCG 12.5%, F&O turnover audit thresholds, tax-loss harvesting.

---

## 12. Global Macro Correlation & Sector Transmission

[`market/global_macro.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/global_macro.py) — Evaluates the High-Correlation 6 global drivers that directly move Dalal Street:

| Global Indicator | Correlation | Sector / Market Transmission Channel |
| :--- | :---: | :--- |
| **GIFT NIFTY** (`^NSEIFSC`) | ~0.96 | Pre-market opening gap predictor (`implied_nifty_gap_pct`, `pts`) |
| **NASDAQ 100** (`^IXIC`) | ~0.82 | Overnight sentiment for Indian IT Services (`TCS`, `INFY`, `HCLTECH`, `COFORGE`) |
| **US Dollar Index** (DXY) | -0.74 | FII foreign equity flows; DXY surge triggers EM outflows in Largecap Banks |
| **Brent Crude Oil** (`BZ=F`) | -0.78 / +0.82 | Negative for Paints (`ASIANPAINT`), Aviation (`INDIGO`), OMCs; Positive for Upstream (`ONGC`, `OIL`) |
| **US 10Y Yield** (`^TNX`) | -0.70 | Global hurdle rate & multiple contraction across High-PE growth compounders |
| **US VIX vs India VIX** | ~0.68 | Volatility contagion, options writing risk-parity & ATR band calibration |

```python
from market.global_macro import fetch_global_macro_report

report = fetch_global_macro_report(nifty_spot=24150.0)
# report.composite_score -> -100 to +100
# report.global_posture -> "RISK_ON" | "NEUTRAL" | "RISK_OFF" | "VOLATILE_CAUTION"
# report.implied_nifty_gap_pct, report.sector_impacts
```

---

## 13. Institutional Security 360 Truthfulness Contract

[`engine/security_360.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/security_360.py) — Enforces zero-fabrication standards across all institutional equity dossiers:

- **Live Quote Truthfulness**: If current price is missing or quote fetch fails, returns `_status="UNAVAILABLE"`, `current_price=0.0`, `decision=None`, and `methodology_lenses=[]`. Hardcoded price fallbacks are strictly prohibited.
- **Valuation Integrity**: Returns `valuation_status="UNAVAILABLE"` and `valuation_fair_value=None` until real DCF computation is wired. Never returns static price multiplier approximations (`price × 1.15`).
- **Forensic Status**: Directly calls `analysis.forensic.audit_company_forensics()`. Returns `UNAVAILABLE` on database/network exception; never defaults or hardcodes `"CLEAN"`.
- **Methodology Lenses**: Emits `[]` until real multi-factor quantitative lenses are calculated. Lenses are never pre-populated with synthetic `BULLISH` verdicts.
- **Decision Summary**: `decision` is set to `None` when lenses are empty or quote is unavailable. No trade levels or stop-loss recommendations are generated without verified live data.

```python
from engine.security_360 import build_security_360_dossier

dossier = build_security_360_dossier("RELIANCE")
# If live quote fails: dossier._status -> "UNAVAILABLE", dossier.decision -> None
# If live quote succeeds: dossier._status -> "PARTIAL", dossier.forensic_status -> "CLEAN" | "FLAGGED"
```

---

---

## 14. 3-Stage Interception State Machine

[`engine/alert_model.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/alert_model.py), [`engine/auto_alert_engine.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/auto_alert_engine.py)

Eliminates the "Candle Close Lag vs Premature Entry" dilemma:

```
[STALK] (Radar Tracking) ──> [PRIMED] (Within ±0.35% of Pivot) ──> [IGNITED] (Sniper Trigger)
```

- **`STALK`**: Precursor radar coiling / VCP / Order Block anchor identified.
- **`PRIMED`**: Price enters high-frequency micro-proximity ($\pm 0.35\%$). Triggers UI `alert_primed` SSE notification.
- **`IGNITED`**: Decisive tick/micro-confirmation past trigger level in payoff direction. Sub-second execution draft.

---

## 15. Turtle Soup Liquidity Sweep Reversal

[`engine/detectors/turtle_soup.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/detectors/turtle_soup.py)

Weaponizes retail breakout traps into institutional asymmetric reversals ($\text{R:R} \ge 1:3.0$):
- **Bullish Spring (Bear Trap Inversion)**: Spot sweeps Previous Day Low (PDL) by $\le 0.75\%$, prints rejection lower wick ($\ge 35\%$), and closes back above support. Enters Long targeting VWAP (+2R) and PDH (+3.5R).
- **Bearish Upthrust (Bull Trap Inversion)**: Spot sweeps Previous Day High (PDH) by $\le 0.75\%$, prints rejection upper wick ($\ge 35\%$), and closes back below resistance. Enters Short targeting VWAP (+2R) and PDL (+3.5R).

---

## 16. Real-Time Dynamic Market Regime Governor

[`analysis/regime_governor.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/regime_governor.py)

Continuously classifies macro Dalal Street sessions into 4 operating regimes:

| Regime | Condition | Active Detectors | Min Scrutiny |
| :--- | :--- | :--- | :---: |
| **`TREND_EXPANSION`** | VIX 13.0–18.5, benchmark trending outside ORB | Breakouts, Squeeze, Gamma Blast | 70% |
| **`BALANCED_CHOP`** | VIX < 12.5 or ORB-trapped band (<0.45%) | SMC OB Retest, Turtle Soup, Neutral | 80% (RVOL $\ge 2.0\times$) |
| **`VOLATILITY_EXPANSION_EXPIRY`** | Expiry Day post 13:15 IST | Gamma Blast, Options Momentum | 75% |
| **`MACRO_SHOCK`** | VIX $\ge 19.0$ or Macro Score $\le -50$ | Defined-Risk Spreads only | 85% |

---

## 17. Off-Number Ballistic Stop-Loss Calibration

[`engine/position_sizer.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/position_sizer.py) — `calibrate_off_number_stop()`

Institutional market makers hunt liquidity at obvious psychological round numbers (₹500, ₹1000, ₹2500).
- **Long Trades**: If stop loss falls within 0.15% of a round number, buffers stop **downward** by $0.15 \times \text{ATR}$ below the level.
- **Short Trades**: Buffers stop **upward** by $0.15 \times \text{ATR}$ above the level.

---

## 18. Testing

```powershell
# Security 360 truthfulness & unavailable status verification
.venv\Scripts\pytest.exe tests/test_security_360_unavailable.py -v

# Quantitative, global macro, retail protection & structural test suites
.venv\Scripts\pytest.exe tests/test_global_macro.py tests/test_market_structure.py tests/test_volume_profile.py tests/test_multibagger.py tests/test_trade_lifecycle.py tests/test_execution_gate.py tests/test_retail_protection.py -v

# Interception, Turtle Soup & Dynamic Regime Governor suites
python -m pytest tests/test_interception_engine.py tests/test_turtle_soup.py tests/test_regime_governor.py -q
```

---

## 19. Data Reliability, Honest Degradation & Zero Silent Swallowing

1. **Zero Silent Swallowing in Calculations**:
   - Math or pandas exceptions (division by zero, empty series, index mismatch) MUST be logged with `logger.warning` or handled explicitly with NaN/None guards.
   - Banned pattern: `except Exception: pass` masking missing imports, stale schemas, or corrupted data frames.
2. **Strict Universe & Cache Boundaries**:
   - Quant scanners must query cached records strictly scoped by the requested universe / symbol list.
   - Never cross-contaminate results from other universes to disguise empty or uncomputed cache states.
3. **Honest Empty State & Provenance**:
   - When a quant screen returns zero candidates, emit an honest empty list with status `COMPLETE_ZERO_MATCHES` or `UNAVAILABLE`.
   - Never substitute pre-baked static tickers or synthetic prices to populate UI cards.

---

## 20. Shared Vectorized Indicators & Session Isolation SSOT

Always import canonical vectorized NumPy/SciPy primitives rather than cloning ATR, Wilder smoothing, RSI, ADX, Squeeze, or Session VWAP locally:

- **Indicators ([`analysis/technical.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/technical.py))**:
  - Volatility / Range: `extract_hlc_arrays`, `true_range_array`, `wilder_ewm_array`, `atr_array`, `compute_atr_value`
  - Momentum / Trend / Volatility Regime: `rsi_array`, `compute_rsi_value` (Wilder EWM `alpha = 1/period`), `compute_choppiness_value`, `compute_squeeze_arrays`, `ema_array`, `sma_array`, `macd_arrays`, `bollinger_arrays`
  - Intraday VWAP: `session_vwap_series`, `compute_latest_session_vwap`
- **Directional Index ([`analysis/dmi_filter.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/dmi_filter.py))**: `compute_dmi_arrays`, `compute_wilder_sum_adx`, `compute_dmi_series`, `compute_adx`
- **OHLCV & Session Boundaries ([`market/ohlcv_utils.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/ohlcv_utils.py))**: `ensure_tz_naive_index`, `normalize_ohlcv_df`, `isolate_session_bars` (required before VWAP/ORB/AMT/opening-bar metrics; never fall back to `df.iloc[:N]` on multi-session `DatetimeIndex`)
- **Bounded Caches ([`market/single_flight_cache.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/single_flight_cache.py))**: `BoundedTTLCache`, `SingleFlightCache` (prefer over new bespoke `OrderedDict` + `Lock` TTL wrappers)


