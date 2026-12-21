"""
web/routers/skills_market_quotes.py
───────────────────────────────────
Quote, batch quote, OHLCV history + overlays, options payoff simulator,
sector heatmap, Fyers screeners/status, and order-book sweep skill endpoints.
Extracted cleanly from ``web/skills.py`` (re-exported there for backward compatibility).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from config.constants import IST_ZONE
from engine.shared_executors import get_io_executor
from web.routers.common import (
    normalize_symbol_and_exchange as _normalize_symbol_and_exchange,
    skill_err as _err,
    skill_ok as _ok,
)
from web.schemas import BatchQuotesRequest, HistoryRequest, PayoffSimRequest, SymbolRequest

logger = logging.getLogger("chanakya.web.skills.market_quotes")
router = APIRouter()


class FyersTechnicalScreenerRequest(BaseModel):
    screener: str = Field(
        default="macd_crossed_above_signal_line",
        description="Technical screener_id, e.g. macd_crossed_above_signal_line, golden_crossover_end_of_day",
    )


class FyersCandlestickScreenerRequest(BaseModel):
    pattern: str = Field(
        default="hammer", description="Candlestick pattern name, e.g. hammer, doji"
    )


@router.post("/quote")
async def skill_quote(req: SymbolRequest):
    """Live price, OHLCV, and change% for a symbol."""
    try:
        from market.quotes import get_quote

        sym, exch = _normalize_symbol_and_exchange(req.symbol, req.exchange)
        instrument = f"{exch}:{sym}"
        quotes = await asyncio.to_thread(get_quote, [instrument])
        if not quotes and exch == "NSE":
            # Cross-exchange fallback for BSE exclusive stocks
            bse_inst = f"BSE:{sym}"
            quotes = await asyncio.to_thread(get_quote, [bse_inst])
        if not quotes:
            raise _err(f"No quote found for {req.symbol}", 404)
        return _ok(list(quotes.values())[0])
    except HTTPException:
        raise
    except Exception as e:
        raise _err(str(e))


@router.post("/quotes/batch")
async def skill_quotes_batch(req: BatchQuotesRequest):
    """Batch live quotes for multiple symbols with sub-second WebSocket or cached provider resolution."""
    try:
        from market.quotes import get_quote, normalize_instrument

        if not req.symbols:
            return _ok({})

        instruments = []
        for s in req.symbols:
            if not s or not isinstance(s, str):
                continue
            clean = s.strip().upper()
            inst = clean if ":" in clean else normalize_instrument(clean)
            instruments.append(inst)
        # Cap instruments to 60 symbols to protect broker rate limit budget
        if len(instruments) > 60:
            instruments = instruments[:60]

        loop = asyncio.get_running_loop()
        quotes_dict = await loop.run_in_executor(get_io_executor(), get_quote, instruments)
        out = {}
        for k, q in quotes_dict.items():
            if q and getattr(q, "last_price", 0) > 0:
                sym_clean = k.split(":")[-1]
                quote_entry = {
                    "symbol": sym_clean,
                    "instrument": k,
                    "ltp": float(q.last_price),
                    "change": float(q.change) if q.change is not None else 0.0,
                    "change_pct": float(q.change_pct) if q.change_pct is not None else 0.0,
                    "open": float(q.open) if q.open is not None else None,
                    "high": float(q.high) if q.high is not None else None,
                    "low": float(q.low) if q.low is not None else None,
                    "volume": int(q.volume) if q.volume is not None else 0,
                    "provider": getattr(q, "provider", "yfinance"),
                    "source": getattr(q, "source", "REST"),
                    "received_at": getattr(q, "received_at", None),
                }
                for cas_field in (
                    "reference_price",
                    "indicative_price",
                    "imbalance",
                    "mkt_imbalance",
                ):
                    cas_val = getattr(q, cas_field, None)
                    if cas_val is not None:
                        quote_entry[cas_field] = float(cas_val)
                out[sym_clean] = quote_entry
                out[k] = quote_entry
        return _ok(out)
    except Exception as e:
        raise _err(str(e))


@router.post("/history")
async def skill_history(req: HistoryRequest):
    """Historical OHLCV candle data + SMC Order Blocks + Volume Profile + Stoch RSI + Indicators."""
    try:
        from market.history import get_ohlcv
        import numpy as np
        from engine.provenance import create_provenance
        from market.calendar import is_market_open, is_trading_holiday

        sym, exch = _normalize_symbol_and_exchange(req.symbol, req.exchange)
        df = await asyncio.to_thread(
            get_ohlcv,
            sym,
            exch,
            interval=req.interval,
            days=req.days,
            include_live_candle=req.include_live,
        )
        if (df is None or df.empty) and exch == "NSE":
            df = await asyncio.to_thread(
                get_ohlcv,
                sym,
                "BSE",
                interval=req.interval,
                days=req.days,
                include_live_candle=req.include_live,
            )
            if df is not None and not df.empty:
                exch = "BSE"
        if df is None or df.empty:
            return _ok(
                {
                    "symbol": sym,
                    "exchange": exch,
                    "interval": req.interval,
                    "candles": [],
                    "volumes": [],
                    "sma20": [],
                    "sma50": [],
                    "sma200": [],
                    "order_blocks": {"demand": [], "supply": []},
                    "volume_profile": {"poc": 0, "vah": 0, "val": 0, "buckets": []},
                    "stoch_rsi": {"k": [], "d": []},
                    "divergences": [],
                    "macd": {"line": [], "signal": [], "hist": []},
                    "_provenance": create_provenance("HISTORICAL_EOD").to_dict(),
                }
            )

        candles = []
        volumes = []
        is_intraday = req.interval.lower() in (
            "minute",
            "1minute",
            "3minute",
            "3m",
            "5minute",
            "5m",
            "10minute",
            "10m",
            "15minute",
            "15m",
            "30minute",
            "30m",
            "60minute",
            "1h",
            "60m",
        )
        vol_sma20 = df["volume"].rolling(20, min_periods=5).mean().fillna(df["volume"])

        from datetime import timezone
        from config.constants import IST_ZONE as ist_zone

        def _format_time(ts) -> int | str:
            if not is_intraday:
                return ts.strftime("%Y-%m-%d")
            # If already timezone-aware, convert to UTC epoch seconds
            if getattr(ts, "tzinfo", None) is not None:
                return int(ts.astimezone(timezone.utc).timestamp())
            # Naive timestamps from ensure_tz_naive_index(tz_convert="Asia/Kolkata") are IST
            # for Indian domestic exchanges and UTC for 24x7 global crypto.
            if exch in ("NSE", "BSE", "NFO", "BFO", "MCX", "CDS"):
                aware_ist = ts.replace(tzinfo=ist_zone)
                return int(aware_ist.timestamp())
            aware_utc = ts.replace(tzinfo=timezone.utc)
            return int(aware_utc.timestamp())

        for i, (ts, row) in enumerate(df.iterrows()):
            t_val = _format_time(ts)
            c_open = round(float(row["open"]), 2)
            c_high = round(float(row["high"]), 2)
            c_low = round(float(row["low"]), 2)
            c_close = round(float(row["close"]), 2)
            c_vol = int(row.get("volume", 0))

            avg_vol = float(vol_sma20.iloc[i]) if i < len(vol_sma20) else 1.0
            rvol = round(c_vol / max(1.0, avg_vol), 2)
            is_bull = c_close >= c_open
            is_inst_buy = bool(rvol >= 1.5 and is_bull)
            is_inst_sell = bool(rvol >= 1.5 and not is_bull)

            # Volume Color Palette: Vivid high-contrast neon on institutional spike, translucent on normal
            if is_inst_buy:
                vol_color = "#00e676"  # Vibrant Neon Emerald / Institutional Buying
            elif is_inst_sell:
                vol_color = "#ff1744"  # Vibrant Neon Ruby / Institutional Selling
            elif is_bull:
                vol_color = "rgba(16, 185, 129, 0.5)"
            else:
                vol_color = "rgba(244, 63, 94, 0.5)"

            candles.append(
                {
                    "time": t_val,
                    "open": c_open,
                    "high": c_high,
                    "low": c_low,
                    "close": c_close,
                    "volume": c_vol,
                    "rvol": rvol,
                    "is_inst_buy": is_inst_buy,
                    "is_inst_sell": is_inst_sell,
                }
            )
            volumes.append(
                {
                    "time": t_val,
                    "value": c_vol,
                    "color": vol_color,
                    "rvol": rvol,
                    "is_inst_buy": is_inst_buy,
                    "is_inst_sell": is_inst_sell,
                }
            )

        # ── 1. Moving Averages ────────────────────────────────────────
        sma20, sma50, sma200 = [], [], []
        if len(df) >= 20:
            s20 = df["close"].rolling(20).mean()
            for ts, val in s20.dropna().items():
                t_val = _format_time(ts)
                sma20.append({"time": t_val, "value": round(float(val), 2)})
        if len(df) >= 50:
            s50 = df["close"].rolling(50).mean()
            for ts, val in s50.dropna().items():
                t_val = _format_time(ts)
                sma50.append({"time": t_val, "value": round(float(val), 2)})
        if len(df) >= 200:
            s200 = df["close"].rolling(200).mean()
            for ts, val in s200.dropna().items():
                t_val = _format_time(ts)
                sma200.append({"time": t_val, "value": round(float(val), 2)})

        tf_map = {
            "5m": "5m",
            "5minute": "5m",
            "15m": "15m",
            "15minute": "15m",
            "1h": "1h",
            "60minute": "1h",
            "60m": "1h",
            "day": "1D",
            "1d": "1D",
            "1D": "1D",
            "week": "1W",
            "1w": "1W",
            "1wk": "1W",
            "1W": "1W",
            "month": "1M",
            "1mo": "1M",
            "1M": "1M",
        }
        tf_label = tf_map.get(req.interval.lower(), req.interval.upper())

        # ── 2. Smart Money Concepts: Unmitigated Order Blocks ─────────
        demand_obs, supply_obs = [], []
        try:
            from analysis.market_structure import analyze_market_structure

            ms = analyze_market_structure(symbol=req.symbol.upper(), df=df)
            for d_ob in ms.active_demand_zones:
                if not d_ob.mitigated:
                    demand_obs.append(
                        {
                            "tf": tf_label,
                            "type": "DEMAND",
                            "top": round(float(d_ob.top), 2),
                            "bottom": round(float(d_ob.bottom), 2),
                            "midpoint": round(float(d_ob.midpoint), 2),
                            "date": str(d_ob.formed_date),
                            "volume_ratio": round(float(d_ob.volume_ratio), 2),
                            "confluence_count": getattr(d_ob, "confluence_count", 1),
                            "ote_price": round(
                                float(getattr(d_ob, "ote_price", (d_ob.top + d_ob.bottom) / 2.0)), 2
                            ),
                        }
                    )
            for s_ob in ms.active_supply_zones:
                if not s_ob.mitigated:
                    supply_obs.append(
                        {
                            "tf": tf_label,
                            "type": "SUPPLY",
                            "top": round(float(s_ob.top), 2),
                            "bottom": round(float(s_ob.bottom), 2),
                            "midpoint": round(float(s_ob.midpoint), 2),
                            "date": str(s_ob.formed_date),
                            "volume_ratio": round(float(s_ob.volume_ratio), 2),
                            "confluence_count": getattr(s_ob, "confluence_count", 1),
                            "ote_price": round(
                                float(getattr(s_ob, "ote_price", (s_ob.top + s_ob.bottom) / 2.0)), 2
                            ),
                        }
                    )
        except Exception as e_suppressed:
            logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

        # ── 3. Volume Profile: POC, VAH, VAL ──────────────────────────
        vp_dict = {"tf": tf_label, "poc": 0.0, "vah": 0.0, "val": 0.0, "buckets": []}
        try:
            from analysis.volume_profile import compute_volume_profile

            poc_p, vah_p, val_p, buckets = compute_volume_profile(df, num_bins=15)
            vp_dict = {
                "tf": tf_label,
                "poc": round(float(poc_p), 2),
                "vah": round(float(vah_p), 2),
                "val": round(float(val_p), 2),
                "buckets": [
                    {
                        "price_mid": round(b.price_mid, 2),
                        "volume_pct": round(b.volume_pct, 1),
                        "is_poc": b.is_poc,
                    }
                    for b in buckets
                ],
            }
        except Exception as e_suppressed:
            logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

        # ── 4. Stochastic RSI & Divergences ───────────────────────────
        stoch_k, stoch_d = [], []
        divergences = []
        macd_res = {"line": [], "signal": [], "hist": []}

        if len(df) >= 5:
            delta = df["close"].diff()
            gain = delta.clip(lower=0)
            loss = -delta.clip(upper=0)
            avg_gain = gain.ewm(alpha=1 / 14, min_periods=5, adjust=False).mean()
            avg_loss = loss.ewm(alpha=1 / 14, min_periods=5, adjust=False).mean()
            rs = avg_gain / avg_loss.replace(0, np.nan)
            rsi = (100 - (100 / (1 + rs))).fillna(50)

            # Stoch RSI (Continuous full-length series)
            rsi_min = rsi.rolling(14, min_periods=5).min()
            rsi_max = rsi.rolling(14, min_periods=5).max()
            denom = (rsi_max - rsi_min).replace(0, np.nan)
            stoch_raw = (((rsi - rsi_min) / denom) * 100).fillna(50)
            k_series = stoch_raw.rolling(3, min_periods=1).mean().round(2)
            d_series = k_series.rolling(3, min_periods=1).mean().round(2)

            for ts in df.index:
                if ts in k_series and ts in d_series:
                    t_val = _format_time(ts)
                    stoch_k.append({"time": t_val, "value": round(float(k_series[ts]), 2)})
                    stoch_d.append({"time": t_val, "value": round(float(d_series[ts]), 2)})

            # MACD
            ema12 = df["close"].ewm(span=12, adjust=False).mean()
            ema26 = df["close"].ewm(span=26, adjust=False).mean()
            macd_l = ema12 - ema26
            signal_l = macd_l.ewm(span=9, adjust=False).mean()
            hist_l = macd_l - signal_l

            for ts, m_val in macd_l.dropna().items():
                if ts in signal_l and not np.isnan(signal_l[ts]):
                    t_val = _format_time(ts)
                    h_val = float(hist_l[ts])
                    macd_res["line"].append({"time": t_val, "value": round(float(m_val), 2)})
                    macd_res["signal"].append(
                        {"time": t_val, "value": round(float(signal_l[ts]), 2)}
                    )
                    macd_res["hist"].append(
                        {
                            "time": t_val,
                            "value": round(h_val, 2),
                            "color": "rgba(34, 197, 94, 0.7)"
                            if h_val >= 0
                            else "rgba(239, 68, 68, 0.7)",
                        }
                    )

            # RSI & Stochastic RSI Divergence detection (Pivot low/high scan)
            closes = df["close"].values
            highs = df["high"].values
            lows = df["low"].values
            timestamps = df.index

            for i in range(10, len(df)):
                lb_start = max(0, i - 20)
                lb_end = i - 2
                if lb_end > lb_start:
                    prev_low_idx = lb_start + int(np.argmin(lows[lb_start:lb_end]))
                    prev_high_idx = lb_start + int(np.argmax(highs[lb_start:lb_end]))

                    k_curr = float(k_series.iloc[i]) if i < len(k_series) else 50.0
                    k_prev_low = (
                        float(k_series.iloc[prev_low_idx]) if prev_low_idx < len(k_series) else 50.0
                    )
                    k_prev_high = (
                        float(k_series.iloc[prev_high_idx])
                        if prev_high_idx < len(k_series)
                        else 50.0
                    )

                    # Bullish divergence: lower/equal low in price with higher low in RSI or Stoch %K in oversold territory
                    is_bull_div = (lows[i] <= lows[prev_low_idx] * 1.002) and (
                        (rsi.iloc[i] > rsi.iloc[prev_low_idx] + 1.2 and rsi.iloc[i] < 50)
                        or (k_curr > k_prev_low + 4.0 and k_curr < 40)
                    )
                    if is_bull_div:
                        t_val = _format_time(timestamps[i])
                        divergences.append(
                            {
                                "time": t_val,
                                "price": round(float(closes[i]), 2),
                                "stoch_k": round(k_curr, 1),
                                "type": "BULLISH_DIV",
                                "label": "▲ Bull Div",
                                "color": "#10b981",
                            }
                        )

                    # Bearish divergence: higher/equal high in price with lower high in RSI or Stoch %K in overbought territory
                    is_bear_div = (highs[i] >= highs[prev_high_idx] * 0.998) and (
                        (rsi.iloc[i] < rsi.iloc[prev_high_idx] - 1.2 and rsi.iloc[i] > 50)
                        or (k_curr < k_prev_high - 4.0 and k_curr > 60)
                    )
                    if is_bear_div:
                        t_val = _format_time(timestamps[i])
                        divergences.append(
                            {
                                "time": t_val,
                                "price": round(float(closes[i]), 2),
                                "stoch_k": round(k_curr, 1),
                                "type": "BEARISH_DIV",
                                "label": "▼ Bear Div",
                                "color": "#f43f5e",
                            }
                        )

        _mkt_open = bool(is_market_open(req.exchange.upper()))
        _fresh_sec = 0.0
        _prov_source = "HISTORICAL_EOD"
        if is_intraday and len(df) > 0:
            try:
                _last_bar_ts = df.index[-1]
                _last_ep = (
                    float(_last_bar_ts.timestamp())
                    if getattr(_last_bar_ts, "tzinfo", None) is not None
                    else float(_last_bar_ts.replace(tzinfo=IST_ZONE).timestamp())
                )
                _fresh_sec = max(0.0, round(datetime.now(timezone.utc).timestamp() - _last_ep, 1))
            except Exception:
                _fresh_sec = 0.0
            _prov_source = "LIVE_TICK" if (_mkt_open and _fresh_sec <= 900.0) else "FALLBACK_CACHE"
        prov = create_provenance(
            source=_prov_source,
            freshness_seconds=_fresh_sec,
            completeness=100.0 if len(candles) > 0 else 0.0,
        )

        return _ok(
            {
                "symbol": req.symbol.upper(),
                "exchange": req.exchange.upper(),
                "interval": req.interval,
                "is_market_open": bool(is_market_open(req.exchange.upper())),
                "is_market_holiday": bool(
                    is_trading_holiday(datetime.now(IST_ZONE).date(), exchange=req.exchange.upper())
                ),
                "candles": candles,
                "volumes": volumes,
                "sma20": sma20,
                "sma50": sma50,
                "sma200": sma200,
                "order_blocks": {
                    "demand": demand_obs,
                    "supply": supply_obs,
                },
                "volume_profile": vp_dict,
                "stoch_rsi": {
                    "k": stoch_k,
                    "d": stoch_d,
                },
                "divergences": divergences,
                "macd": macd_res,
                "_provenance": prov.to_dict(),
            }
        )
    except Exception as e:
        raise _err(str(e))


@router.post("/payoff")
def skill_payoff(req: PayoffSimRequest):
    """
    Compute multi-leg strategy payoff curve at expiry and T+target_dte,
    along with Max Profit, Max Loss, Breakeven points, and aggregate Greeks.
    """
    try:
        import math
        from datetime import datetime, timedelta
        import numpy as np
        from scipy.stats import norm
        from analysis.options import PayoffLeg, payoff, compute_greeks

        if not req.legs:
            return _ok({"error": "No legs provided"})

        payoff_legs = [
            PayoffLeg(
                option_type=l.option_type.upper(),
                transaction=l.action.upper(),
                strike=float(l.strike),
                premium=float(l.premium),
                lot_size=int(l.lot_size),
                lots=int(l.lots),
            )
            for l in req.legs
        ]

        avg_strike = sum(l.strike for l in req.legs) / len(req.legs)
        lo = min(req.spot_price * 0.85, avg_strike * 0.85)
        hi = max(req.spot_price * 1.15, avg_strike * 1.15)

        exp_payoff = payoff(payoff_legs, spot_range=(lo, hi), steps=60)

        from config.constants import RISK_FREE_RATE

        eval_dte = max(0, req.target_dte)
        eval_t = max(0.001, eval_dte / 365.0)
        eval_iv = max(0.01, (req.iv + req.iv_shock) / 100.0)
        rate = RISK_FREE_RATE

        t0_points = []
        net_delta = 0.0
        net_gamma = 0.0
        net_theta = 0.0
        net_vega = 0.0

        for l in req.legs:
            qty = l.lots * l.lot_size
            mult = 1 if l.action.upper() == "BUY" else -1
            expiry_date_str = (datetime.now(IST_ZONE) + timedelta(days=max(1, req.dte))).strftime(
                "%Y-%m-%d"
            )
            g = compute_greeks(req.spot_price, l.strike, expiry_date_str, l.option_type, l.premium)
            net_delta += g.delta * qty * mult
            net_gamma += g.gamma * qty * mult
            net_theta += g.theta * qty * mult
            net_vega += g.vega * qty * mult

        spots = np.linspace(lo, hi, 60)
        for s in spots:
            t0_pnl = 0.0
            for l in req.legs:
                qty = l.lots * l.lot_size
                mult = 1 if l.action.upper() == "BUY" else -1
                k = float(l.strike)
                if eval_dte == 0:
                    if l.option_type.upper() == "CE":
                        val_at_exp = max(0.0, s - k)
                    elif l.option_type.upper() == "PE":
                        val_at_exp = max(0.0, k - s)
                    else:
                        val_at_exp = s
                    theo = val_at_exp
                else:
                    d1 = (math.log(s / k) + (rate + 0.5 * eval_iv**2) * eval_t) / (
                        eval_iv * math.sqrt(eval_t)
                    )
                    d2 = d1 - eval_iv * math.sqrt(eval_t)
                    if l.option_type.upper() == "CE":
                        theo = s * norm.cdf(d1) - k * math.exp(-rate * eval_t) * norm.cdf(d2)
                    elif l.option_type.upper() == "PE":
                        theo = k * math.exp(-rate * eval_t) * norm.cdf(-d2) - s * norm.cdf(-d1)
                    else:
                        theo = s

                leg_pnl = (theo - l.premium) * qty * mult
                t0_pnl += leg_pnl

            t0_points.append({"spot": round(float(s), 2), "pnl": round(float(t0_pnl), 2)})

        expiry_curve = [
            {"spot": round(float(p.spot), 2), "pnl": round(float(p.pnl), 2)}
            for p in exp_payoff.payoff
        ]

        return _ok(
            {
                "symbol": req.symbol,
                "spot_price": req.spot_price,
                "dte": req.dte,
                "iv": req.iv,
                "iv_shock": req.iv_shock,
                "target_dte": req.target_dte,
                "max_profit": exp_payoff.max_profit
                if exp_payoff.max_profit != float("inf")
                else "Unlimited",
                "max_loss": exp_payoff.max_loss
                if exp_payoff.max_loss != float("-inf")
                else "Unlimited",
                "breakevens": [round(b, 2) for b in exp_payoff.breakevens],
                "expiry_payoff": expiry_curve,
                "target_payoff": t0_points,
                "greeks": {
                    "delta": round(net_delta, 2),
                    "gamma": round(net_gamma, 4),
                    "theta": round(net_theta, 2),
                    "vega": round(net_vega, 2),
                },
            }
        )
    except Exception as e:
        raise _err(str(e))


@router.post("/sector_heatmap")
async def skill_sector_heatmap():
    """Live Sector performance & breadth across canonical NSE sector indices."""
    try:
        from market.quotes import get_quote

        canonical_sectors = [
            ("METAL", "NSE:NIFTY METAL", "Nifty Metal"),
            ("AUTO", "NSE:NIFTY AUTO", "Nifty Auto"),
            ("BANK", "NSE:NIFTY BANK", "Nifty Bank"),
            ("FIN_SERVICE", "NSE:NIFTY FIN SERVICE", "Nifty Financial Services"),
            ("IT", "NSE:NIFTY IT", "Nifty IT"),
            ("PHARMA", "NSE:NIFTY PHARMA", "Nifty Pharma"),
            ("FMCG", "NSE:NIFTY FMCG", "Nifty FMCG"),
            ("ENERGY", "NSE:NIFTY ENERGY", "Nifty Energy"),
            ("REALTY", "NSE:NIFTY REALTY", "Nifty Realty"),
            ("INFRA", "NSE:NIFTY INFRA", "Nifty Infra"),
            ("PSU_BANK", "NSE:NIFTY PSU BANK", "Nifty PSU Bank"),
        ]

        instruments = [inst for _, inst, _ in canonical_sectors]
        quotes = await asyncio.to_thread(get_quote, instruments)

        sectors = []
        for code, inst, name in canonical_sectors:
            q = quotes.get(inst)
            if q and q.last_price > 0:
                sectors.append(
                    {
                        "code": code,
                        "name": name,
                        "ltp": round(float(q.last_price), 2),
                        "change": round(float(q.change or 0.0), 2),
                        "change_pct": round(float(q.change_pct or 0.0), 2),
                    }
                )

        sectors.sort(key=lambda s: s["change_pct"], reverse=True)
        return _ok(
            {
                "sectors": sectors,
                "top_gainer": sectors[0] if sectors else None,
                "top_loser": sectors[-1] if sectors else None,
            }
        )
    except Exception as e:
        raise _err(str(e))


@router.post("/fyers_technical_screener")
async def skill_fyers_technical_screener(req: Optional[FyersTechnicalScreenerRequest] = None):
    """Query Fyers native server-side technical screener (momentum, breakouts, oversold/overbought)."""
    try:
        from brokers.session import get_data_broker
        import asyncio

        brk = get_data_broker()
        screener_code = req.screener if req else "macd_crossed_above_signal_line"
        if brk and hasattr(brk, "get_screener_technical"):
            data = await asyncio.to_thread(brk.get_screener_technical, screener_code)
            return _ok(data)
        return _err("Data broker does not support technical screeners")
    except Exception as e:
        raise _err(str(e))


@router.post("/fyers_candlestick_screener")
async def skill_fyers_candlestick_screener(req: Optional[FyersCandlestickScreenerRequest] = None):
    """Query Fyers native server-side candlestick pattern screener (hammer, doji, engulfing, morning star)."""
    try:
        from brokers.session import get_data_broker
        import asyncio

        brk = get_data_broker()
        pattern_name = req.pattern if req else "hammer"
        if brk and hasattr(brk, "get_screener_candlestick"):
            data = await asyncio.to_thread(brk.get_screener_candlestick, pattern_name)
            return _ok(data)
        return _err("Data broker does not support candlestick screeners")
    except Exception as e:
        raise _err(str(e))


@router.post("/fyers_market_status")
async def skill_fyers_market_status():
    """Query Fyers real-time exchange market status (NSE, BSE, MCX, CDS)."""
    try:
        from brokers.session import get_data_broker
        import asyncio

        brk = get_data_broker()
        if brk and hasattr(brk, "get_market_status"):
            data = await asyncio.to_thread(brk.get_market_status)
            return _ok(data)
        return _err("Data broker does not support market status")
    except Exception as e:
        raise _err(str(e))


class SimulateOrderBookSweepRequest(BaseModel):
    symbol: str
    side: str = "BUY"
    quantity: int = 100


@router.post("/simulate_order_book_sweep")
async def skill_simulate_order_book_sweep(req: SimulateOrderBookSweepRequest):
    """Simulate pre-trade slippage and market sweep across 50-level depth book."""
    try:
        import asyncio
        from market.order_book import analyze_symbol_order_book

        def _sweep():
            snap = analyze_symbol_order_book(req.symbol)
            sweep_res = snap.simulate_sweep(req.side, req.quantity)
            return {
                "symbol": snap.symbol,
                "ltp": snap.ltp,
                "provenance": snap.provenance,
                "sweep": sweep_res,
            }

        data = await asyncio.to_thread(_sweep)
        return _ok(data)
    except Exception as e:
        raise _err(str(e))
