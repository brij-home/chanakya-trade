---
name: quantitative-analysis
description: >-
  Quantitative analysis workflows in chanakya-trade, including RRG (Relative Rotation Graph)
  sector momentum, Forensic accounting audits (Beneish M-Score, Altman Z-Score, Piotroski F-Score),
  SMC market structure, volume profile analysis, multibagger screening, position sizing,
  and volatility risk-parity with Indian F&O contract lot quantization.
---

> **Deep Reference:** For dynamic ATR calibration, global macro drivers, Security 360 truthfulness, Turtle Soup, Regime Governor, and ballistic stops, read [references/models-and-contracts.md](./references/models-and-contracts.md).

# Quantitative Analysis & Risk Engine Runbook

## 1. Core Quant Modules

| Domain | Module | Key Signals / Thresholds |
| :--- | :--- | :--- |
| **RRG Sector Momentum** | [`analysis/sector_rotation.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/sector_rotation.py) | `LEADING` (RS ≥100, Mom ≥100), `WEAKENING`, `LAGGING`, `IMPROVING` |
| **Forensic Accounting** | [`analysis/forensic.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/forensic.py) | Beneish M (> -1.78 flag), Altman Z'' (>2.60 safe / <1.10 distress), Piotroski F (8–9 high), Pledge (>10% warn) |
| **Position Sizing** | [`engine/dynamic_risk.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/dynamic_risk.py), [`engine/position_sizer.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/position_sizer.py) | `calculate_hierarchical_position_size`, `clamp_dynamic_risk`, `half_kelly`, 50% expiry-week stock F&O buffer |
| **Smart Money Concepts** | [`analysis/market_structure.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/market_structure.py) | `CHoCH`, `BOS`, Order Blocks, FVG, Liquidity Sweeps |
| **Volume Profile & Flow** | [`analysis/volume_profile.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/volume_profile.py), [`analysis/order_flow.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/order_flow.py) | `tod_rvol`, `bar_rvol` (>2.0×), `hybrid_rvol`, POC/VAH/VAL, causal VPIN, 50-depth `multi_layer_obi` |
| **Multibagger & Magic Trend** | [`analysis/multibagger.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/multibagger.py), [`analysis/magic_trend.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/magic_trend.py) | Minervini 8/8, Weinstein Stage 2, VCP contraction, 3-Axis (Moat 35 / Growth 35 / Timing 30) |
| **Execution Gate & Lifecycle** | [`analysis/execution_gate.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/execution_gate.py), [`engine/trade_lifecycle.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/trade_lifecycle.py) | Tier 1 Strategic + Tier 2 Tactical (`READY` / `STALK` / `STAND_DOWN`), +2R BE lock, Chandelier 3.0×ATR |

---

## 2. Canonical F&O Lot Sizes & SSOT Imports

- **Lots ([`market/instruments.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/instruments.py))**: Always resolve via `get_fno_lot_size(symbol, expiry_date=...)` and `STANDARD_LOT_SIZES` (`NIFTY=65`, `BANKNIFTY=30`, `FINNIFTY=60`, `MIDCPNIFTY=120`, `SENSEX=20` pre-`2027-01-25` / `25` from `2027-01-25+`, `BANKEX=30`). Pair with signed dealer exposure (`market/options.py`, `market/vectorized_greeks.py`), intraday FutEq MWPL (`market/fno_ban.py`), and `engine/feature_bus.py`.
- **Indicators ([`analysis/technical.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/technical.py))**: `atr_array`, `compute_atr_value`, `rsi_array`, `compute_rsi_value` (Wilder EWM `alpha = 1/period`), `compute_choppiness_value`, `compute_squeeze_arrays`, `ema_array`, `sma_array`, `macd_arrays`, `bollinger_arrays`, `session_vwap_series`, `compute_latest_session_vwap`.
- **DMI / ADX ([`analysis/dmi_filter.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/dmi_filter.py))**: `compute_dmi_arrays`, `compute_wilder_sum_adx`, `compute_dmi_series`, `compute_adx`.
- **OHLCV & Session Boundaries ([`market/ohlcv_utils.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/ohlcv_utils.py))**: `ensure_tz_naive_index`, `normalize_ohlcv_df`, `isolate_session_bars` (required before VWAP/ORB/AMT/opening-bar metrics; never `df.iloc[:N]` on multi-session `DatetimeIndex`).
- **Bounded Caches ([`market/single_flight_cache.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/single_flight_cache.py))**: `BoundedTTLCache`, `SingleFlightCache`.

---

## 3. Verification Commands

```powershell
python -m pytest tests/test_security_360_unavailable.py tests/test_global_macro.py tests/test_market_structure.py -q
python -m pytest tests/test_interception_engine.py tests/test_turtle_soup.py tests/test_regime_governor.py -q
```
