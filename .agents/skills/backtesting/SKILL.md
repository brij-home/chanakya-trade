---
name: backtesting
description: >-
  Develop, execute, and analyze quantitative trading strategies using the
  vectorized and event-driven backtesting engines in engine/, including
  options backtesting, market regime filtering, and performance reporting.
---

> **Current safety contract (31 October 2026):** Read `docs/SAFETY_CONTRACTS.md` before any change. It supersedes older weekday, STT, session, synthetic-data and one-lot-floor examples in this document. All AI tools/providers must preserve the behavioral release tests in `tests/test_verified_market_safety.py`. Market-rule changes require a primary source and effective date; never change tests merely to preserve an obsolete assumption.

# Backtesting & Strategy Engine Runbook

## Engine Components

| Module | File | Purpose |
| :--- | :--- | :--- |
| **Vectorized Backtester** | [`engine/backtest_vectorized.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/backtest_vectorized.py) | Vectorized NumPy array simulation with Apr-2026 statutory charges & slippage |
| **Expired F&O Replay** | [`engine/options_replay.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/options_replay.py) | Research-only expired F&O loader + Purged Walk-Forward Triple-Barrier evaluator |
| **Event-Driven Backtester** | [`engine/backtest.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/backtest.py) | Bar-by-bar execution, slippage, commissions, intraday stops |
| **Options Backtester** | [`engine/options_backtest.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/options_backtest.py) | Black-Scholes Greeks, IV decay, delta hedging, multi-leg strategies |
| **Regime Detector** | [`engine/backtest_regime.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/backtest_regime.py) | Filters by macro regime (Trending Bull/Bear, High/Low Vol) |
| **Strategy Library** | [`engine/strategy_library.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/strategy_library.py) | Pre-built technical, momentum, and mean-reversion strategies |

---

## Standard Workflow

### 1. Define Strategy
Subclass `Strategy` or implement `generate_signals(df: pd.DataFrame) -> pd.Series`.

### 2. Execute Backtest
```python
from engine.backtest_vectorized import VectorizedBacktester
from engine.strategy_library import EMACrossoverStrategy

strategy = EMACrossoverStrategy(fast_period=9, slow_period=21)
tester = VectorizedBacktester(strategy=strategy, initial_capital=200000)
result = tester.run(symbol="INFY", df=ohlcv_df)
```

### 3. Analyze Institutional Metrics & QuantStats Tear Sheets

Use [`engine.quantstats_report`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/quantstats_report.py) to generate hedge-fund grade tear sheets and risk metrics:

```python
from engine.quantstats_report import generate_html_tear_sheet, key_metrics

# Extract comprehensive metrics
metrics = key_metrics(returns_series, trades=closed_trades)

# Generate interactive HTML tear sheet (monthly returns heatmap, drawdown, underwater curve)
report_path = generate_html_tear_sheet(
    returns=returns_series,
    title="EMA Crossover — Strategy Tear Sheet",
    trades=closed_trades,
)
```

| Metric | Category | Description |
| :--- | :--- | :--- |
| **Total Return (%)** | Return | Net compounded strategy return |
| **CAGR (%)** | Return | Compound annual growth rate |
| **Sharpe Ratio** | Risk-Adjusted | Annualized return per unit of total risk (rf=0) |
| **Sortino Ratio** | Risk-Adjusted | Annualized return per unit of downside risk |
| **Calmar Ratio** | Risk-Adjusted | CAGR / Max Drawdown |
| **Max Drawdown (%)** | Risk | Peak-to-trough maximum decline |
| **Trade Win Rate (%)** | Trade-Level | % of winning closed roundtrips (wins / total trades) |
| **Positive Period %** | Period-Level | % of positive calendar trading days (daily win rate) |
| **Profit Factor** | Quality | Gross profits / Gross losses |
| **Robustness Score** | Anti-Overfit | Walk-Forward In-Sample vs Out-of-Sample Sharpe stability (0.0 to 1.0) |

---

## Critical Rules & Guardrails

1. **Disambiguate the Two Win Rates**:
   - **Trade Win Rate**: Evaluates trade execution edge (`winning_trades / total_trades`).
   - **Positive Period %**: Evaluates equity curve daily smoothness (`positive_days / total_days`).
   - Conflating them is prohibited — report both distinctly.
2. **Out-of-Sample Robustness Gate**:
   - A strategy variant with `robustness_score < 0.35` indicates severe curve-fitting or vanishing edge out-of-sample and fails the Backtest Integrity gate.
3. **Timezone Normalization & Session Isolation**: Normalize input OHLCV DataFrames via [`market/ohlcv_utils.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/ohlcv_utils.py) (`ensure_tz_naive_index`, `normalize_ohlcv_df`) rather than raw `df.index.tz_localize(None)`. Use `isolate_session_bars()` for single-session intraday windows (ORB/VWAP/AMT) and never mix tz-aware and tz-naive timestamps.
4. **Deterministic Tests**: Always pass synthetic OHLCV data in unit tests — no network calls to Yahoo Finance or brokers.
5. **Cache Reuse**: Historical OHLCV cached via SQLite `analysis_cache` (15min TTL). Reuse across strategy iterations.
6. **Realistic Institutional Transaction Costs & Nov 2026 / Apr 2026 STT Mandate**:
   - All backtests (`engine/backtest_vectorized.py`, `engine/backtest.py`, `engine/options_replay.py`) must incorporate realistic statutory costs via [`engine.charges.calculate_transaction_charges`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/charges.py): effective April 1, 2026 STT rates (**Futures 0.05% sell**, **Options 0.15% sell / intrinsic exercise**; historical backtests supply historical dates), exchange turnover charges, SEBI fees, stamp duty, and 18% GST.
   - Derivative strategies must strictly resolve expiry-dated lot sizes via [`market.instruments.get_fno_lot_size(symbol, expiry_date=...)`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/instruments.py) (`NIFTY 65`, `BANKNIFTY 30`, `SENSEX 20` before `2027-01-25` / `25` for `2027-01-25+`), NEVER legacy lot sizes.
   - Research-only expired F&O replay (`engine/options_replay.py`) preserves null provider Greeks without inventing constant-tenor IV rank and marks samples `< 30` trades or zero-loss samples `UNCALIBRATED`.
   - Zero frictionless backtests — strategies that do not survive realistic statutory drag must be rejected.
7. **Dynamic Price-Tier Slippage & Timeframe-Adaptive Stops**:
   - Slippage models and minimum stops must dynamically scale using [`engine.dynamic_risk.resolve_price_tier(ltp)`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/dynamic_risk.py) and `clamp_dynamic_risk(...)`.
   - Never use arbitrary fixed 1-point stops (`max(1.0, ...)`) or flat basis-point slippage that fails on high-ticket or micro-cap instruments. Adaptive timeframe multipliers (`INTRADAY` $0.35\times-1.50\times$, `SWING_SHORT` $0.80\times-2.20\times$, `SWING_MID` $1.20\times-3.50\times$, `POSITIONAL` $1.80\times-5.00\times$) are mandatory.
8. **Canonical Technical Indicator SSOT**:
   - Use vectorized indicator primitives from [`analysis/technical.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/technical.py) (`atr_array`, `compute_atr_value`, `rsi_array`, `ema_array`, `sma_array`, `macd_arrays`, `bollinger_arrays`, `session_vwap_series`, `compute_squeeze_arrays`) and [`analysis/dmi_filter.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/analysis/dmi_filter.py) (`compute_dmi_arrays`, `compute_adx`) rather than local rolling/True-Range loops.

---

## Testing

```powershell
# Vectorized backtest tests
.venv\Scripts\pytest.exe tests/test_backtest_vectorized.py -v

# Regime filter tests
.venv\Scripts\pytest.exe tests/test_backtest_regime.py -v

# Options analytics and backtest tests
.venv\Scripts\pytest.exe tests/test_options_backtest.py -v
```
