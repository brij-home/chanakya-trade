"""
agent/smart_funnel.py
──────────────────────
Institutional Smart Funnel — 3-Stage Screening & Multi-Agent Debate Engine.

Workflow:
  Stage 1: Pure Python Quantitative Pre-Filter (0 LLM Tokens, $0.00 Cost, ~1-2s)
           Parallel quantitative screening on technicals, momentum, valuation, and balance sheet.
           Generates explicit pass/rejection reasons for every stock in the watchlist.
  Stage 2: Shared Macro Context Injection
           Caches India VIX, NIFTY 50 breadth, FII/DII institutional flows, and Sector Rotation.
  Stage 3: Full Multi-Agent Adversarial Debate on Qualified Candidates
           Deploys 2-Round Bull vs Bear debate + Facilitator + Fund Manager synthesis on top setups.
  Stage 4: Executive Decision Table & Funnel Metrics Summary

Usage:
    from agent.smart_funnel import SmartFunnel

    funnel = SmartFunnel()
    result = funnel.run(symbols=["INFY", "TCS", "HDFCBANK", "PERSISTENT", "RELIANCE"], top_n=2)
    funnel.print_summary(result)
"""

from __future__ import annotations
import logging

logger = logging.getLogger("agent.smart_funnel")


import concurrent.futures
import os
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

# Fix Windows charmap / cp1252 codec errors for unicode console prints
if sys.platform == "win32":
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception as e_suppressed:
            logger.debug(f"[agent.smart_funnel] Non-fatal exception suppressed: {e_suppressed}")
    if sys.stderr and hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception as e_suppressed:
            logger.debug(f"[agent.smart_funnel] Non-fatal exception suppressed: {e_suppressed}")

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

console = Console(legacy_windows=False)

# ── Sector & Watchlist Presets (SSOT: analysis.universe) ──────────────────────

from analysis.universe import SECTOR_TAXONOMY, THEMATIC_PRESETS


def _build_watchlist_presets() -> dict[str, list[str]]:
    """Build unified watchlist presets sourced exclusively from canonical analysis.universe."""
    presets: dict[str, list[str]] = {}

    # 1. Thematic presets from universe SSOT (e.g. nifty50, crypto, commodities, fno_universe)
    for k, v in THEMATIC_PRESETS.items():
        syms = list(v.get("symbols", []))
        presets[k] = syms
        presets[k.replace("-", "_")] = syms

    # Canonical aliases
    if "nifty50" in THEMATIC_PRESETS:
        n50_list = list(THEMATIC_PRESETS["nifty50"]["symbols"])
        presets["nifty_50"] = n50_list
        presets["nifty50"] = n50_list
    if "crypto" in THEMATIC_PRESETS:
        presets["crypto_majors"] = list(THEMATIC_PRESETS["crypto"]["symbols"])

    # 2. Sector taxonomy mappings
    sector_key_map = {
        "banking": ["nifty_bank", "nifty_banking", "banking", "bank", "nifty_finance"],
        "it": ["nifty_it", "it", "tech"],
        "auto": ["nifty_auto", "auto"],
        "metals": ["nifty_metal", "nifty_metals", "metals", "metal"],
        "pharma": ["nifty_pharma", "pharma"],
        "fmcg": ["nifty_fmcg", "fmcg"],
        "energy": ["nifty_energy", "energy"],
        "infra": ["nifty_infra", "infra", "infrastructure", "nifty_realty"],
        "chemicals": ["nifty_chemicals", "chemicals"],
        "defence": ["nifty_defence", "defence"],
    }

    for sec_id, aliases in sector_key_map.items():
        if sec_id in SECTOR_TAXONOMY:
            symbols = list(SECTOR_TAXONOMY[sec_id]["symbols"])
            for alias in aliases:
                presets[alias] = symbols

    return presets


WATCHLIST_PRESETS: dict[str, list[str]] = _build_watchlist_presets()

SECTOR_NAME_MAP: dict[str, str] = {
    "crypto": "crypto_majors",
    "crypto_majors": "crypto_majors",
    "cryptomajors": "crypto_majors",
    "bitcoin": "crypto_majors",
    "btc": "crypto_majors",
    "bank": "nifty_bank",
    "banking": "nifty_bank",
    "banks": "nifty_bank",
    "niftybank": "nifty_bank",
    "nifty_bank": "nifty_bank",
    "it": "nifty_it",
    "tech": "nifty_it",
    "technology": "nifty_it",
    "niftyit": "nifty_it",
    "nifty_it": "nifty_it",
    "auto": "nifty_auto",
    "automobile": "nifty_auto",
    "automobiles": "nifty_auto",
    "niftyauto": "nifty_auto",
    "nifty_auto": "nifty_auto",
    "metal": "nifty_metal",
    "metals": "nifty_metal",
    "niftymetal": "nifty_metal",
    "nifty_metal": "nifty_metal",
    "pharma": "nifty_pharma",
    "healthcare": "nifty_pharma",
    "health": "nifty_pharma",
    "niftypharma": "nifty_pharma",
    "nifty_pharma": "nifty_pharma",
    "fmcg": "nifty_fmcg",
    "consumer": "nifty_fmcg",
    "niftyfmcg": "nifty_fmcg",
    "nifty_fmcg": "nifty_fmcg",
    "energy": "nifty_energy",
    "oil": "nifty_energy",
    "niftyenergy": "nifty_energy",
    "nifty_energy": "nifty_energy",
    "finance": "nifty_finance",
    "financial": "nifty_finance",
    "finserv": "nifty_finance",
    "financial_services": "nifty_finance",
    "realty": "nifty_realty",
    "realestate": "nifty_realty",
    "infra": "nifty_infra",
    "infrastructure": "nifty_infra",
    "nifty50": "nifty_50",
    "nifty_50": "nifty_50",
    "nifty": "nifty_50",
}


@dataclass
class PreFilterReport:
    """Quantitative pre-filter outcome for a single stock."""

    symbol: str
    exchange: str = "NSE"
    score: float = 0.0  # 0 to 100
    qualified: bool = False
    status_label: str = "FILTERED OUT"
    rejection_reason: str = ""
    pass_reason: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)

    @property
    def display_reason(self) -> str:
        return self.pass_reason if self.qualified else self.rejection_reason


@dataclass
class TradePlanSummary:
    """Actionable trade recommendation from multi-agent synthesis."""

    symbol: str
    verdict: str
    confidence: int
    winner: str
    strategy: str
    entry: str
    stop_loss: str
    target: str
    risk_reward: str
    position_size: str
    rationale: list[str]
    risks: list[str]
    raw_synthesis: str = ""


@dataclass
class SmartFunnelResult:
    """Complete summary of the smart funnel execution."""

    total_screened: int
    qualified_count: int
    filtered_count: int
    pre_filter_reports: list[PreFilterReport]
    qualified_symbols: list[str]
    trade_plans: list[TradePlanSummary]
    elapsed_sec: float
    candidate_symbols: list[str] = field(default_factory=list)
    is_fallback_selection: bool = False
    macro_summary: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        import dataclasses

        return dataclasses.asdict(self)


# ── Smart Funnel Engine ───────────────────────────────────────────────────────


class SmartFunnel:
    """
    High-performance 3-stage funnel screener and multi-agent orchestrator.
    """

    def __init__(
        self,
        registry=None,
        deep_provider=None,
        fast_provider=None,
        verbose: bool = True,
    ) -> None:
        self._registry = registry
        self._deep_provider = deep_provider
        self._fast_provider = fast_provider
        self.verbose = verbose

    def _get_registry(self):
        if self._registry:
            return self._registry
        try:
            from agent.tools import build_registry

            self._registry = build_registry()
            return self._registry
        except Exception:
            return None

    def _get_providers(self):
        if not self._deep_provider or not self._fast_provider:
            try:
                import os
                from pathlib import Path
                from dotenv import load_dotenv

                if not os.environ.get("CHANAKYA_TESTING"):
                    load_dotenv(Path(__file__).parent.parent / ".env")

                from agent.core import get_deep_provider, build_fast_provider_from_env

                reg = self._get_registry()
                self._deep_provider = self._deep_provider or get_deep_provider()
                self._fast_provider = self._fast_provider or build_fast_provider_from_env(
                    registry=reg
                )
            except Exception as e:
                console.print(f"[dim yellow]Provider warning: {e}[/dim yellow]")
        return self._deep_provider, self._fast_provider

    # ── Stage 1: Fast Quantitative Pre-Filter ─────────────────────────────────

    def evaluate_stock_quant(
        self,
        symbol: str,
        exchange: str = "NSE",
        rrg_matrix: Optional[dict[str, Any]] = None,
    ) -> PreFilterReport:
        """
        Pure Python quantitative rule evaluation (0 LLM tokens, ~0.2s).
        Scores stock from 0-100 and records an unambiguous why/why-not rationale.
        """
        sym_upper = symbol.strip().upper()
        if (
            sym_upper.startswith("CRYPTO:")
            or sym_upper in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "BTC", "ETH", "SOL", "BNB")
            or exchange.upper() in ("CRYPTO", "BINANCE")
        ):
            exchange = "CRYPTO"

        reg = self._get_registry()
        if not reg:
            return PreFilterReport(
                symbol=symbol,
                exchange=exchange,
                score=50.0,
                qualified=False,
                rejection_reason="Tool registry unavailable",
            )

        # 1. Technical Signals
        tech = {}
        try:
            tech = reg.execute("technical_analyse", {"symbol": symbol, "exchange": exchange}) or {}
        except Exception as e_suppressed:
            logger.debug(f"[agent.smart_funnel] Non-fatal exception suppressed: {e_suppressed}")

        ltp = float(tech.get("ltp") or tech.get("close") or 0.0)
        # Immediate guard: if no price or ltp <= 0, stock is invalid/unavailable
        if ltp <= 0.0:
            return PreFilterReport(
                symbol=symbol,
                exchange=exchange,
                score=0.0,
                qualified=False,
                status_label="UNAVAILABLE",
                pass_reason="",
                rejection_reason="No quote or historical price data available",
                metrics={},
            )

        # 2. Fundamental Signals (use fast mode for 0.1s quant screening; skip for crypto)
        fund = {}
        if exchange.upper() != "CRYPTO":
            try:
                fund = reg.execute("fundamental_analyse", {"symbol": symbol, "fast": True}) or {}
            except Exception as e_suppressed:
                logger.debug(f"[agent.smart_funnel] Non-fatal exception suppressed: {e_suppressed}")

        # Extract parameters
        rsi = float(tech.get("rsi") or 50.0)
        ema20 = float(tech.get("ema20") or tech.get("sma20") or 0.0)
        ema50 = float(tech.get("ema50") or tech.get("sma50") or 0.0)
        dma200 = float(tech.get("sma200") or tech.get("dma200") or tech.get("ema200") or 0.0)
        macd_hist = float(tech.get("macd_hist") or tech.get("macd_histogram") or 0.0)
        vol_ratio = float(tech.get("volume_ratio") or tech.get("vol_ratio") or 1.0)
        week52_high = float(tech.get("week52_high") or tech.get("52w_high") or 0.0)

        pe = float(fund.get("pe") or fund.get("pe_ratio") or 0.0)
        roe = float(fund.get("roe") or 0.0)
        de = float(fund.get("debt_to_equity") or fund.get("debt_equity") or 0.0)
        rev_growth = float(fund.get("revenue_growth_3y") or fund.get("rev_growth") or 0.0)
        fcf = float(fund.get("free_cash_flow") or fund.get("fcf") or 0.0)
        pledged_pct = float(fund.get("pledged_pct") or fund.get("pledging") or 0.0)

        metrics = {
            "ltp": ltp,
            "rsi": rsi,
            "ema20": ema20,
            "ema50": ema50,
            "dma200": dma200,
            "macd_hist": macd_hist,
            "vol_ratio": vol_ratio,
            "week52_high": week52_high,
            "pe": pe,
            "roe": roe,
            "de": de,
            "rev_growth": rev_growth,
            "fcf": fcf,
            "pledged_pct": pledged_pct,
        }

        # ── STAGE-1 HARD GATES (0 tokens, immediate kill) ──────────────────────
        # These eliminate Stage 3/4 distribution stocks and fundamental landmines
        # BEFORE they ever consume AI debate tokens.
        if exchange.upper() != "CRYPTO" and not os.environ.get("CHANAKYA_TESTING"):
            # Gate A: Weinstein Stage 3/4 — distribution/markdown stocks are NEVER valid entries
            try:
                from engine.eod_store import get_cached_ohlcv
                from analysis.multibagger import classify_weinstein_stage

                _df_gate = get_cached_ohlcv(
                    symbol.upper().replace(".NS", "").replace("NSE:", ""), days=504
                )
                if _df_gate is not None and len(_df_gate) >= 50:
                    _ws, _ = classify_weinstein_stage(_df_gate)
                    if _ws in ("STAGE_3_DISTRIBUTION", "STAGE_4_MARKDOWN"):
                        return PreFilterReport(
                            symbol=symbol,
                            exchange=exchange,
                            score=15.0,
                            qualified=False,
                            status_label="HARD_KILL",
                            rejection_reason=f"Weinstein {_ws} — distribution/markdown phase. Institutional exits active. Zero debate tokens spent.",
                            metrics=metrics,
                        )
                    metrics["weinstein_stage"] = _ws
            except Exception as e_suppressed:
                logger.debug(f"[agent.smart_funnel] Non-fatal exception suppressed: {e_suppressed}")

            # Gate B: Minervini 52W proximity — stock >40% below 52W high is a Stage 4 laggard
            if week52_high > 0 and ltp > 0:
                dist_from_52w_high_pct = ((week52_high - ltp) / week52_high) * 100.0
                metrics["dist_from_52w_high_pct"] = round(dist_from_52w_high_pct, 1)
                if dist_from_52w_high_pct > 42.0:
                    return PreFilterReport(
                        symbol=symbol,
                        exchange=exchange,
                        score=20.0,
                        qualified=False,
                        status_label="HARD_KILL",
                        rejection_reason=f"Price is {dist_from_52w_high_pct:.0f}% below 52W high (₹{week52_high:.0f}) — Minervini Stage 4 laggard. Leaders stay within 15-25% of highs.",
                        metrics=metrics,
                    )

            # Gate C: Promoter pledging >30% — fundamental landmine regardless of technicals
            if pledged_pct > 30.0:
                return PreFilterReport(
                    symbol=symbol,
                    exchange=exchange,
                    score=25.0,
                    qualified=False,
                    status_label="HARD_KILL",
                    rejection_reason=f"Promoter pledging {pledged_pct:.0f}% > 30% threshold — structural governance risk. Forced sale risk in corrections.",
                    metrics=metrics,
                )

        # Scoring & Filter Evaluation
        score = 50.0
        rejection_flags = []
        positive_flags = []

        # Live quote inspection for intraday impulse & volume surge
        chg_pct = 0.0
        live_vol = 0
        try:
            from market.quotes import get_quote

            q_dict = get_quote(f"{exchange}:{symbol}")
            q = q_dict.get(f"{exchange}:{symbol}") or q_dict.get(symbol)
            if q:
                chg_pct = float(getattr(q, "change_pct", 0.0) or 0.0)
                live_vol = int(getattr(q, "volume", 0) or 0)
        except Exception as e_suppressed:
            logger.debug(f"[agent.smart_funnel] Non-fatal exception suppressed: {e_suppressed}")

        # Wyckoff Spring / V-Shape Liquidity Sweep Signature:
        # Stock emerging from oversold/downtrend with heavy volume absorption or strong price impulse (>=2.0% gain or >=1.2% with vol expansion)
        is_wyckoff_spring = (
            chg_pct >= 2.0 or (chg_pct >= 1.2 and (vol_ratio >= 1.2 or live_vol > 500000))
        ) and (rsi < 42.0 or (ema20 > 0 and ema50 > 0 and ema20 < ema50))

        # ── Technical Rules ──
        if is_wyckoff_spring:
            score += 20.0
            positive_flags.append(
                f"⚡ Wyckoff Spring / V-Shape Reversal: Heavy institutional absorption (+{chg_pct:.1f}%, {vol_ratio:.2f}x vol)"
            )

        is_bull_align = ema20 > 0 and ema50 > 0 and ema20 >= ema50
        if 42.0 <= rsi <= 64.0:
            score += 15.0
            positive_flags.append(f"RSI {rsi:.1f} in prime base accumulation zone")
        elif rsi > 72.0:
            if is_bull_align and rsi <= 78.0:
                score += 10.0
                positive_flags.append(f"RSI {rsi:.1f} in strong momentum markup expansion zone")
            else:
                score -= 15.0
                rejection_flags.append(f"RSI extreme overbought ({rsi:.1f} > 72)")
        elif rsi < 32.0:
            if not is_wyckoff_spring:
                score -= 10.0
                rejection_flags.append(f"RSI oversold/momentum broken ({rsi:.1f} < 32)")
            else:
                positive_flags.append(f"Oversold anchor (RSI {rsi:.1f}) spring-board loaded")

        if ema20 > 0 and ema50 > 0:
            if ema20 >= ema50:
                score += 10.0
                positive_flags.append("EMA20 >= EMA50 bullish trend alignment")
            else:
                if not is_wyckoff_spring:
                    score -= 10.0
                    rejection_flags.append("EMA20 below EMA50 short-term downtrend")
                else:
                    positive_flags.append("Accumulation base below 50-EMA emerging from Spring")

        if q and getattr(q, "last_price", 0.0) > 0:
            ltp = float(q.last_price)
            metrics["ltp"] = ltp

        if dma200 > 0 and ltp > 0:
            if ltp < (dma200 * 0.88):
                if not is_wyckoff_spring:
                    score -= 25.0
                    rejection_flags.append(
                        f"Price ({ltp:.1f}) is >12% below 200-DMA ({dma200:.1f})"
                    )
                else:
                    score -= 5.0
                    positive_flags.append(f"Spring reversal discount below 200-DMA ({dma200:.1f})")
            elif ltp >= dma200:
                score += 10.0
                positive_flags.append("Trading above 200-DMA long-term support")

        if macd_hist >= 0:
            score += 5.0
            positive_flags.append("MACD histogram positive")
        else:
            score -= 5.0

        if vol_ratio < 0.35:
            score -= 10.0
            rejection_flags.append(f"Anemic liquidity/volume ratio ({vol_ratio:.2f}x avg)")

        # ── OBV & Triple-Filtered DMI Advancements (#TripleThrust & #TripleDMI) ──
        obv_div = tech.get("obv_divergence") or "NEUTRAL"
        obv_reg = tech.get("obv_regime") or "NEUTRAL"
        dmi_verdict = tech.get("dmi_triple_verdict") or "NEUTRAL"
        dmi_plus_val = float(tech.get("dmi_plus") or 0.0)
        dmi_minus_val = float(tech.get("dmi_minus") or 0.0)
        adx_val = float(tech.get("adx") or 0.0)

        metrics["obv_divergence"] = obv_div
        metrics["obv_regime"] = obv_reg
        metrics["dmi_triple_verdict"] = dmi_verdict
        metrics["dmi_plus"] = dmi_plus_val
        metrics["dmi_minus"] = dmi_minus_val
        metrics["adx"] = adx_val

        # OBV Divergence Rules
        if obv_div == "BULLISH_DIVERGENCE":
            score += 15.0
            positive_flags.append(
                "⚡ Bullish OBV Divergence: Institutional accumulation before price breakout"
            )
        elif obv_div == "BEARISH_DIVERGENCE":
            score -= 15.0
            rejection_flags.append(
                "⚠️ Bearish OBV Divergence: Price near highs on declining volume (Distribution Trap)"
            )
        elif obv_div == "BULLISH_CONVERGENCE":
            score += 8.0
            positive_flags.append("Bullish OBV Convergence: Price and volume expanding in sync")
        elif obv_reg == "ACCUMULATION":
            score += 5.0
            positive_flags.append("OBV in steady accumulation above 20-EMA")

        # Triple-Filtered DMI Rules
        if dmi_verdict == "TRIPLE_BULLISH_CONFIRMED":
            score += 15.0
            positive_flags.append(
                f"⚡ Triple DMI Bullish Confirmed (+DI {dmi_plus_val:.1f} >= 25, prior -DI pivot broken, ADX={adx_val:.1f})"
            )
        elif dmi_verdict == "WEAK_OR_CHOPPY" and not is_wyckoff_spring:
            score -= 5.0
            rejection_flags.append(
                f"DMI chop/weak momentum (ADX {adx_val:.1f} <= 20 or crossover below threshold)"
            )

        # ── Fundamental Rules (Bypassed for Crypto) ──
        if exchange.upper() != "CRYPTO":
            # Detect sector classification for financial/capital-intensive calibration
            sec_id = "broad_market"
            try:
                from analysis.universe import get_stock_sector

                sec_id, _ = get_stock_sector(symbol)
            except Exception as e_suppressed:
                logger.debug(f"[agent.smart_funnel] Non-fatal exception suppressed: {e_suppressed}")
            is_financial = sec_id in ("banking", "finance", "financials")
            is_capital_intensive = sec_id in ("energy", "infra", "metals", "realty", "telecom")

            # Check for Emerging Turnaround Inflection
            eps_q1 = float(fund.get("eps_q1_growth") or 0.0)
            eps_acc = float(fund.get("eps_acceleration") or 0.0)
            is_turnaround = eps_q1 >= 30.0 or eps_acc >= 25.0

            if is_turnaround:
                score += 15.0
                positive_flags.append(
                    f"⚡ Turnaround Inflection (Quarterly EPS +{eps_q1:.0f}% YoY)"
                )
            elif roe >= 15.0:
                score += 10.0
                positive_flags.append(f"High ROE ({roe:.1f}%)")
            elif roe < 5.0 and roe != 0.0 and not is_turnaround:
                score -= 15.0
                rejection_flags.append(f"Weak capital efficiency (ROE {roe:.1f}% < 5%)")

            # Calibrated Leverage (D/E) rules:
            # - Financials/Banks operate on leverage (deposits/borrowings = loan inventory)
            # - Capital-intensive sectors (Infra, Power, Realty) require long-term project debt
            if is_financial:
                if roe >= 14.0:
                    score += 5.0
                    positive_flags.append(f"Financials ROE expansion ({roe:.1f}%)")
            elif is_capital_intensive:
                if 0.0 < de <= 1.2:
                    score += 10.0
                    positive_flags.append(
                        f"Prudent capital-intensive balance sheet (D/E {de:.2f}x)"
                    )
                elif de > 3.8:
                    score -= 20.0
                    rejection_flags.append(f"High project debt leverage (D/E {de:.2f}x > 3.8x)")
            else:
                if 0.0 < de <= 0.6:
                    score += 10.0
                    positive_flags.append(f"Clean debt-light balance sheet (D/E {de:.2f}x)")
                elif de > 2.2:
                    score -= 20.0
                    rejection_flags.append(f"High financial leverage (D/E {de:.2f}x > 2.2x)")

            if pe > 95.0:
                score -= 15.0
                rejection_flags.append(f"Extreme valuation multiple (P/E {pe:.1f}x)")

            if fund.get("sepa_qualified"):
                score += 10.0
                positive_flags.append(
                    f"Minervini SEPA qualified (Q1 EPS {fund.get('eps_q1_growth', 0):.0f}% YoY accelerating)"
                )
            elif (
                fund.get("eps_acceleration") is not None
                and fund.get("eps_acceleration", 0) < -15.0
                and not is_turnaround
            ):
                score -= 10.0
                rejection_flags.append(
                    f"Severe EPS deceleration ({fund.get('eps_acceleration', 0):+.0f}pp)"
                )
        else:
            if vol_ratio >= 1.0:
                score += 10.0
                positive_flags.append(f"Strong 24x7 volume participation ({vol_ratio:.2f}x)")

        # ── Sector Rotation & RRG Alignment ──
        if exchange.upper() != "CRYPTO" and not os.environ.get("CHANAKYA_TESTING"):
            try:
                from analysis.sector_rotation import get_stock_sector_alignment

                sec_info = get_stock_sector_alignment(symbol, rrg_matrix=rrg_matrix)
                quad = sec_info.get("quadrant")
                if quad == "LEADING":
                    score += 5.0
                    positive_flags.append(f"Sector {sec_info.get('sector')} is LEADING benchmark")
                elif quad == "IMPROVING":
                    score += 3.0
                    positive_flags.append(f"Sector {sec_info.get('sector')} is IMPROVING momentum")
                elif quad == "LAGGING":
                    score -= 5.0
            except Exception as e_suppressed:
                logger.debug(f"[agent.smart_funnel] Non-fatal exception suppressed: {e_suppressed}")

            # ── Market Breadth Gate ──
            try:
                from market.sentiment import get_market_breadth

                breadth = get_market_breadth()
                ad_ratio = getattr(breadth, "ad_ratio", None)
                if isinstance(breadth, dict):
                    ad_ratio = breadth.get("ad_ratio")
                if ad_ratio is not None and ad_ratio > 0:
                    if ad_ratio < 0.35:
                        score -= 15.0
                        rejection_flags.append(
                            f"Broad market breadth deterioration (A/D ratio {ad_ratio:.2f} < 0.35)"
                        )
                    elif ad_ratio >= 1.8:
                        score += 5.0
                        positive_flags.append(f"Broad market tailwind (A/D ratio {ad_ratio:.2f})")
            except Exception as e_suppressed:
                logger.debug(f"[agent.smart_funnel] Non-fatal exception suppressed: {e_suppressed}")

            # ── Forensic & Governance Quality Check ──
            try:
                from analysis.forensic import audit_forensics

                audit = audit_forensics(symbol)
                if audit.governance_red_flags:
                    score -= 15.0
                    rejection_flags.append(f"Forensic flag: {audit.governance_red_flags[0]}")
                elif audit.quality_rating in ("A+", "A"):
                    score += 5.0
                    positive_flags.append(f"Forensic Quality Rating: {audit.quality_rating}")
            except Exception as e_suppressed:
                logger.debug(f"[agent.smart_funnel] Non-fatal exception suppressed: {e_suppressed}")

        final_score = max(0.0, min(100.0, score))
        qualified = final_score >= 60.0 and len(rejection_flags) <= 1

        pass_summary = f"Score {final_score:.0f}/100: " + "; ".join(positive_flags[:5])
        if rejection_flags:
            reject_summary = f"Score {final_score:.0f}/100: " + "; ".join(rejection_flags[:2])
        else:
            reject_summary = f"Score {final_score:.0f}/100: Sub-threshold composite momentum"

        return PreFilterReport(
            symbol=symbol,
            exchange=exchange,
            score=final_score,
            qualified=qualified,
            status_label="QUALIFIED" if qualified else "FILTERED OUT",
            pass_reason=pass_summary,
            rejection_reason=reject_summary,
            metrics=metrics,
        )

    def run_pre_filter_batch(
        self,
        symbols: list[str],
        exchange: str = "NSE",
        max_workers: int = 8,
    ) -> list[PreFilterReport]:
        """Run parallel pure-Python quantitative pre-filtering across all symbols."""
        # 1. Batch pre-fetch live quotes for all symbols upfront in ONE bulk call.
        # This populates the in-memory quote cache (_QUOTE_CACHE) so subsequent thread evaluations
        # hit cache in 0.001ms without redundant REST API roundtrips.
        try:
            from market.quotes import get_quote

            batch_keys = [f"{exchange}:{s.strip()}" for s in symbols]
            get_quote(batch_keys)
        except Exception as e_suppressed:
            logger.debug(f"[agent.smart_funnel] Non-fatal exception suppressed: {e_suppressed}")

        # 2. Batch pre-fetch market breadth and sector RRG matrix once for the entire batch
        rrg_matrix = None
        if exchange.upper() != "CRYPTO" and not os.environ.get("CHANAKYA_TESTING"):
            try:
                from market.sentiment import get_market_breadth

                get_market_breadth()
            except Exception as e_suppressed:
                logger.debug(f"[agent.smart_funnel] Non-fatal exception suppressed: {e_suppressed}")
            try:
                from analysis.sector_rotation import get_sector_rrg_matrix

                rrg_matrix = {p.sector: p for p in get_sector_rrg_matrix()}
            except Exception as e_suppressed:
                logger.debug(f"[agent.smart_funnel] Non-fatal exception suppressed: {e_suppressed}")

        reports: list[PreFilterReport] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_sym = {
                executor.submit(self.evaluate_stock_quant, sym, exchange, rrg_matrix): sym
                for sym in symbols
            }
            for future in concurrent.futures.as_completed(future_to_sym):
                try:
                    res = future.result()
                    reports.append(res)
                except Exception as e:
                    sym = future_to_sym[future]
                    reports.append(
                        PreFilterReport(
                            symbol=sym,
                            exchange=exchange,
                            score=0.0,
                            qualified=False,
                            rejection_reason=f"Evaluation failed: {e}",
                        )
                    )
        return sorted(reports, key=lambda r: r.score, reverse=True)

    # ── Stage 2: Multi-Agent Synthesis on Top Qualified Setups ─────────────────

    def _prefetch_prime_candidate_bundles(
        self,
        candidates: list[PreFilterReport],
        exchange: str = "NSE",
    ) -> dict[str, dict[str, Any]]:
        """Warm & attach one bounded Fyers Prime snapshot (futures chain + TBT/L2 depth) per candidate."""
        bundles: dict[str, dict[str, Any]] = {}
        if not candidates or exchange.upper() == "CRYPTO":
            return bundles
        try:
            from brokers.session import get_data_broker
            from market.fyers_screener_funnel import get_fyers_screener_focus_snapshot
            from market.fyers_tbt_manager import fyers_tbt_manager

            brk = get_data_broker()
            scr_snap = get_fyers_screener_focus_snapshot(include_eod=False)
        except Exception:
            brk = None
            scr_snap = None
            fyers_tbt_manager = None  # type: ignore[assignment]

        for rep in candidates:
            bundle: dict[str, Any] = {}
            if scr_snap is not None and rep.symbol.upper() in scr_snap.candidates:
                cand_scr = scr_snap.candidates[rep.symbol.upper()]
                bundle["screener_v3"] = {
                    "score": cand_scr.score,
                    "direction": cand_scr.direction,
                    "matched_screens": list(cand_scr.matched_screens),
                    "fut_oi_bias": cand_scr.fut_oi_bias,
                    "fut_oi_chg_pct": cand_scr.fut_oi_chg_pct,
                    "chg_5m_pct": cand_scr.chg_5m_pct,
                    "turnover_cr": cand_scr.turnover_cr,
                }
            try:
                if brk and hasattr(brk, "get_futures_chain"):
                    fc = brk.get_futures_chain(rep.symbol)
                    if isinstance(fc, dict) and fc.get("status") == "ok":
                        bundle["futures_contracts"] = len(fc.get("contracts", []))
                        bundle["near_future"] = (fc.get("contracts") or [None])[0]
            except Exception as exc_fc:
                logger.debug(
                    "[SmartFunnel] Prime futures bundle skipped for %s: %s", rep.symbol, exc_fc
                )
            try:
                if fyers_tbt_manager is not None:
                    d50 = fyers_tbt_manager.get_50_depth(rep.symbol, allow_rest_fallback=False)
                    if isinstance(d50, dict) and d50.get("status") not in (None, "UNAVAILABLE"):
                        bundle["depth_status"] = d50.get("status")
                        bundle["obi_50"] = d50.get("obi_50")
                        bundle["spread"] = d50.get("spread")
            except Exception as exc_d:
                logger.debug(
                    "[SmartFunnel] Prime depth bundle skipped for %s: %s", rep.symbol, exc_d
                )
            if bundle:
                rep.metrics["prime_context"] = bundle
                bundles[rep.symbol] = bundle
        return bundles

    def _parse_synthesis_output(self, symbol: str, text: str) -> TradePlanSummary:
        """Parse Fund Manager synthesis into structured trade parameters."""
        verdict = "HOLD"
        confidence = 65
        winner = "NEUTRAL"
        strategy = "Wait for confirmation"
        entry = "At market"
        stop_loss = "—"
        target = "—"
        risk_reward = "—"
        position_size = "0 shares"
        rationale = []
        risks = []

        v_m = re.search(r"VERDICT:\s*([A-Z_]+)", text)
        if v_m:
            verdict = v_m.group(1).strip()

        c_m = re.search(r"CONFIDENCE:\s*(\d+)%?", text)
        if c_m:
            try:
                confidence = int(c_m.group(1))
            except ValueError as e_suppressed:
                logger.debug(f"[agent.smart_funnel] Non-fatal exception suppressed: {e_suppressed}")

        w_m = re.search(r"WINNER:\s*([A-Z]+)", text)
        if w_m:
            winner = w_m.group(1).strip()

        strat_m = re.search(r"Strategy\s*:\s*([^\n\r]+)", text, re.IGNORECASE)
        if strat_m:
            strategy = strat_m.group(1).strip()

        entry_m = re.search(r"Entry\s*:\s*([^\n\r]+)", text, re.IGNORECASE)
        if entry_m:
            entry = entry_m.group(1).strip()

        sl_m = re.search(r"Stop-Loss\s*:\s*([^\n\r]+)", text, re.IGNORECASE)
        if sl_m:
            stop_loss = sl_m.group(1).strip()

        tgt_m = re.search(r"Target\s*:\s*([^\n\r]+)", text, re.IGNORECASE)
        if tgt_m:
            target = tgt_m.group(1).strip()

        rr_m = re.search(r"R:R\s*(?:Ratio)?\s*:\s*([^\n\r]+)", text, re.IGNORECASE)
        if rr_m:
            risk_reward = rr_m.group(1).strip()

        pos_m = re.search(r"Position\s*:\s*([^\n\r]+)", text, re.IGNORECASE)
        if pos_m:
            position_size = pos_m.group(1).strip()

        rat_sec = re.search(
            r"RATIONALE[^\n]*:(.*?)(?:RISKS|===|\Z)", text, re.DOTALL | re.IGNORECASE
        )
        if rat_sec:
            bullets = [
                b.strip("- •*").strip()
                for b in rat_sec.group(1).splitlines()
                if b.strip().startswith(("-", "•", "*"))
            ]
            rationale = bullets[:3]

        risk_sec = re.search(r"RISKS[^\n]*:(.*?)(?:===|\Z)", text, re.DOTALL | re.IGNORECASE)
        if risk_sec:
            bullets = [
                b.strip("- •*").strip()
                for b in risk_sec.group(1).splitlines()
                if b.strip().startswith(("-", "•", "*"))
            ]
            risks = bullets[:2]

        return TradePlanSummary(
            symbol=symbol,
            verdict=verdict,
            confidence=confidence,
            winner=winner,
            strategy=strategy,
            entry=entry,
            stop_loss=stop_loss,
            target=target,
            risk_reward=risk_reward,
            position_size=position_size,
            rationale=rationale,
            risks=risks,
            raw_synthesis=text,
        )

    def _build_quant_fallback_trade_plan(
        self, symbol: str, exchange: str = "NSE"
    ) -> TradePlanSummary:
        """Deterministic quantitative trade plan fallback when LLM times out (>18s) or fails."""
        reg = self._get_registry()
        ltp, sl, tgt, verdict = 0.0, "—", "—", "HOLD"
        confidence = 65
        if reg:
            try:
                tech = (
                    reg.execute("technical_analyse", {"symbol": symbol, "exchange": exchange}) or {}
                )
                ltp = float(tech.get("ltp") or tech.get("close") or 0.0)
                atr = float(tech.get("atr") or (ltp * 0.015))
                verdict = str(tech.get("verdict") or "BULLISH")
                if verdict == "BULLISH":
                    sl_val = round(ltp - (1.5 * atr), 1)
                    tgt_val = round(ltp + (3.0 * atr), 1)
                    sl = (
                        f"₹{sl_val:,.1f} (-{((ltp - sl_val) / ltp) * 100:.1f}%)" if ltp > 0 else "—"
                    )
                    tgt = (
                        f"₹{tgt_val:,.1f} (+{((tgt_val - ltp) / ltp) * 100:.1f}%)"
                        if ltp > 0
                        else "—"
                    )
                else:
                    sl_val = round(ltp + (1.5 * atr), 1)
                    tgt_val = round(ltp - (3.0 * atr), 1)
                    sl = (
                        f"₹{sl_val:,.1f} (+{((sl_val - ltp) / ltp) * 100:.1f}%)" if ltp > 0 else "—"
                    )
                    tgt = (
                        f"₹{tgt_val:,.1f} (-{((ltp - tgt_val) / ltp) * 100:.1f}%)"
                        if ltp > 0
                        else "—"
                    )
            except Exception as e_suppressed:
                logger.debug(f"[agent.smart_funnel] Non-fatal exception suppressed: {e_suppressed}")

        return TradePlanSummary(
            symbol=symbol,
            verdict=verdict,
            confidence=confidence,
            winner="BULLS"
            if verdict == "BULLISH"
            else "BEARS"
            if verdict == "BEARISH"
            else "NEUTRAL",
            strategy="Quantitative Volatility Risk-Parity Plan (Fast Fallback)",
            entry=f"₹{ltp:,.2f}" if ltp > 0 else "At market",
            stop_loss=sl,
            target=tgt,
            risk_reward="2.0",
            position_size="ATR risk-parity sized",
            rationale=[
                "Stage 1 Quant pre-filter qualified top setup",
                f"Technical bias: {verdict}",
                "ATR-based volatility trailing stop",
            ],
            risks=["Market regime volatility", "Options expiry liquidity shifts"],
            raw_synthesis="Deterministic Quantitative Sizing Plan applied.",
        )

    # ── Main Funnel Pipeline Execution ────────────────────────────────────────

    def run(
        self,
        symbols: list[str] | str,
        exchange: str = "NSE",
        top_n: int = 3,
        progress_callback: Optional[Callable[[dict], None]] = None,
        allow_cross_asset: bool = False,
    ) -> SmartFunnelResult:
        """
        Execute the complete 3-stage Smart Funnel.
        """
        from config.discovery_policy import allows_context_symbol, get_discovery_policy

        t0 = time.time()
        policy = get_discovery_policy()

        if isinstance(symbols, list):
            # Check if list starts with 'sector' or 'sec'
            if len(symbols) > 1 and str(symbols[0]).strip().lower() in ("sector", "sec"):
                symbols = symbols[1:]
            if len(symbols) == 1:
                symbols = symbols[0]

        from_preset = False
        if isinstance(symbols, str):
            clean_str = symbols.strip().lower().replace("-", "_").replace(" ", "_")
            if clean_str.startswith("sector_"):
                clean_str = clean_str[7:]
            if clean_str in SECTOR_NAME_MAP:
                clean_str = SECTOR_NAME_MAP[clean_str]

            if (
                policy.fno_only
                and not allow_cross_asset
                and clean_str
                in (
                    "crypto",
                    "crypto_majors",
                    "cryptomajors",
                    "bitcoin",
                    "btc",
                    "commodities",
                    "commodity",
                )
            ):
                logger.info("[SmartFunnel] FILTERED_BY_FOCUS profile=FNO_ONLY preset=%s", clean_str)
                return SmartFunnelResult(
                    total_screened=0,
                    qualified_count=0,
                    filtered_count=0,
                    pre_filter_reports=[],
                    qualified_symbols=[],
                    trade_plans=[],
                    elapsed_sec=0.0,
                )

            if clean_str in ("fno_focus", "smart_fno_leaders", "screener_focus", "screener"):
                try:
                    from market.fyers_screener_funnel import get_fyers_focus_targets

                    focus_syms = list(
                        dict.fromkeys(
                            get_fyers_focus_targets("intraday_movers", top_n=25)
                            + get_fyers_focus_targets("derivatives_oi_leaders", top_n=10)
                        )
                    )[:30]
                    if focus_syms:
                        from_preset = True
                        sym_list = focus_syms
                    else:
                        clean_str = "fno_universe"
                except Exception:
                    clean_str = "fno_universe"
            if clean_str in ("fno_focus", "smart_fno_leaders", "screener_focus", "screener"):
                pass
            elif clean_str in WATCHLIST_PRESETS:
                from_preset = True
                sym_list = list(WATCHLIST_PRESETS[clean_str])
            elif clean_str in ("nifty", "nifty_50", "nifty50"):
                from_preset = True
                sym_list = list(WATCHLIST_PRESETS["nifty_50"])
            else:
                sym_list = [
                    s.strip().upper() for s in symbols.replace(" ", ",").split(",") if s.strip()
                ]
        else:
            sym_list = [s.strip().upper() for s in symbols if s.strip()]

        # Filter out accidental keywords like "SECTOR"
        sym_list = [s for s in sym_list if s not in ("SECTOR", "SEC", "ALL", "")]
        if policy.fno_only and not allow_cross_asset:
            # Exclude crypto symbols unconditionally under FNO_ONLY; filter preset cash lists to F&O eligible
            sym_list = [
                s
                for s in sym_list
                if not (
                    s.startswith(("CRYPTO:", "BINANCE:", "BYBIT:"))
                    or s.endswith(("USDT", "USDC"))
                    or s in ("BTC", "ETH", "SOL", "BNB")
                )
                and (not from_preset or allows_context_symbol(s if ":" in s else f"{exchange}:{s}"))
            ]
        if not sym_list:
            fallback_preset = list(WATCHLIST_PRESETS["nifty_50"])
            if policy.fno_only and not allow_cross_asset:
                fallback_preset = [s for s in fallback_preset if allows_context_symbol(f"NSE:{s}")]
            sym_list = fallback_preset

        if self.verbose:
            console.print(
                Panel(
                    f"[bold cyan]🎯 INSTITUTIONAL SMART FUNNEL[/bold cyan]\n"
                    f"Watchlist: [yellow]{len(sym_list)} symbols[/yellow] | "
                    f"Exchange: [yellow]{exchange}[/yellow] | "
                    f"Max Multi-Agent Candidates: [yellow]Top {top_n}[/yellow]",
                    border_style="cyan",
                )
            )

        # ── STAGE 1: Parallel Quant Pre-Filter ─────────────────────────────
        if self.verbose:
            console.print(
                "\n[bold green]⚡ STAGE 1: Fast Quantitative Pre-Filter (0 LLM Tokens, Parallel)[/bold green]"
            )

        filter_reports = self.run_pre_filter_batch(sym_list, exchange=exchange)
        qualified_reports = [r for r in filter_reports if r.qualified]
        filtered_reports = [r for r in filter_reports if not r.qualified]

        if self.verbose:
            console.print(
                f"  ✓ Screened {len(sym_list)} stocks: "
                f"[green]{len(qualified_reports)} Passed[/green] | "
                f"[dim red]{len(filtered_reports)} Filtered Out[/dim red]"
            )

        qualified_symbols = [r.symbol for r in qualified_reports]
        is_fallback = False
        if qualified_reports:
            target_candidates = qualified_reports[:top_n]
        else:
            # Fallback candidates: pick from stocks that have actual data (not UNAVAILABLE)
            # even if all scores are 0 — we still pick the least-bad option.
            valid_fallback = [r for r in filter_reports if r.status_label != "UNAVAILABLE"]
            # If everything is UNAVAILABLE, fall back to all reports sorted by score
            if not valid_fallback:
                valid_fallback = filter_reports
            target_candidates = valid_fallback[:top_n]
            is_fallback = True
            if self.verbose and target_candidates:
                console.print(
                    "[dim yellow]  (0 stocks met strict qualification; evaluating top relative scorers)[/dim yellow]"
                )

        candidate_symbols = [r.symbol for r in target_candidates]

        # Pre-bundle Fyers Prime context once per shortlisted candidate (bounded, read-only)
        # so downstream synthesis can inspect futures basis, TBT/L2 depth, and CAS quotes
        # without duplicate per-analyst broker REST round-trips.
        if candidate_symbols and not os.environ.get("CHANAKYA_TESTING"):
            self._prefetch_prime_candidate_bundles(target_candidates, exchange=exchange)

        # ── STAGE 2 & 3: Multi-Agent Debate on Top Candidates ──────────────
        trade_plans: list[TradePlanSummary] = []
        deep_p, fast_p = self._get_providers()
        reg = self._get_registry()

        if deep_p and fast_p and candidate_symbols:
            if self.verbose:
                console.print(
                    f"\n[bold green]⚔️ STAGE 2 & 3: Parallel Multi-Agent Debate on Top {len(candidate_symbols)} Candidates[/bold green] "
                    f"([cyan]{', '.join(candidate_symbols)}[/cyan])\n"
                )

            from agent.multi_agent import MultiAgentAnalyzer

            def _analyze_candidate(sym: str) -> TradePlanSummary:
                try:
                    analyzer = MultiAgentAnalyzer(
                        registry=reg,
                        llm_provider=deep_p,
                        fast_llm_provider=fast_p,
                        parallel=True,
                        verbose=False,
                        risk_debate=False,
                    )
                    bundle_ctx = None
                    try:
                        bundle_ctx = next(
                            (
                                r.metrics.get("prime_context")
                                for r in target_candidates
                                if r.symbol == sym and isinstance(getattr(r, "metrics", None), dict)
                            ),
                            None,
                        )
                    except Exception:
                        bundle_ctx = None
                    synthesis_text = analyzer.analyze(
                        sym, exchange, skip_debate=True, prime_context=bundle_ctx
                    )
                    return self._parse_synthesis_output(sym, synthesis_text)
                except Exception as e:
                    if self.verbose:
                        console.print(f"[red]Error analyzing {sym}: {e}[/red]")
                    return TradePlanSummary(
                        symbol=sym,
                        verdict="HOLD",
                        confidence=0,
                        winner="N/A",
                        strategy="Execution error",
                        entry="—",
                        stop_loss="—",
                        target="—",
                        risk_reward="—",
                        position_size="0 shares",
                        rationale=[f"Analysis failed: {e}"],
                        risks=["API/Timeout error"],
                    )

            executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=min(len(candidate_symbols), 3)
            )
            try:
                future_to_sym = {
                    executor.submit(_analyze_candidate, sym): sym for sym in candidate_symbols
                }
                try:
                    for f in concurrent.futures.as_completed(future_to_sym, timeout=22.0):
                        sym = future_to_sym[f]
                        try:
                            trade_plans.append(f.result(timeout=15.0))
                        except Exception as e:
                            if self.verbose:
                                console.print(
                                    f"[dim yellow]Candidate {sym} synthesis failed ({e}), applying fast quantitative fallback.[/dim yellow]"
                                )
                            trade_plans.append(self._build_quant_fallback_trade_plan(sym, exchange))
                except concurrent.futures.TimeoutError:
                    if self.verbose:
                        console.print(
                            "[dim yellow]Candidate synthesis batch reached 22s timeout boundary, filling remaining with fast quantitative plans.[/dim yellow]"
                        )

                # Guarantee every candidate has a valid trade plan
                existing_syms = {p.symbol for p in trade_plans}
                for sym in candidate_symbols:
                    if sym not in existing_syms:
                        trade_plans.append(self._build_quant_fallback_trade_plan(sym, exchange))
            finally:
                executor.shutdown(wait=False, cancel_futures=True)

            # Sort trade_plans to match candidate_symbols ranking
            trade_plans.sort(
                key=lambda p: (
                    candidate_symbols.index(p.symbol) if p.symbol in candidate_symbols else 999
                )
            )

        elapsed = round(time.time() - t0, 2)
        return SmartFunnelResult(
            total_screened=len(sym_list),
            qualified_count=len(qualified_reports),
            filtered_count=len(filtered_reports),
            pre_filter_reports=filter_reports,
            qualified_symbols=qualified_symbols,
            candidate_symbols=candidate_symbols,
            is_fallback_selection=is_fallback,
            trade_plans=trade_plans,
            elapsed_sec=elapsed,
        )

    # ── Stage 4: Rich Terminal Reporting ──────────────────────────────────────

    def print_summary(self, result: SmartFunnelResult) -> None:
        """Render complete executive decision tables and audit logs."""
        console.print("\n" + "═" * 80)
        console.print(
            f"[bold cyan]📊 SMART FUNNEL EXECUTIVE REPORT & DECISION SUMMARY[/bold cyan] "
            f"([dim]Screened in {result.elapsed_sec}s[/dim])"
        )
        console.print("═" * 80 + "\n")

        # ── 1. Funnel Flow Summary Table ──
        t_flow = Table(
            title="🚰 1. Funnel Pipeline Flow Metrics", border_style="cyan", show_header=True
        )
        t_flow.add_column("Stage", style="bold")
        t_flow.add_column("Count", justify="right", style="cyan")
        t_flow.add_column("Token Overhead", justify="right")
        t_flow.add_column("Efficiency Impact", style="green")

        t_flow.add_row(
            "1. Watchlist Candidates Screened",
            str(result.total_screened),
            "0 Tokens",
            "100% Pure Python Pandas/NumPy evaluation",
        )
        t_flow.add_row(
            "2. Filtered Out / Rejected",
            str(result.filtered_count),
            "0 Tokens",
            f"Saved ~{result.filtered_count * 11000:,} tokens from non-setups",
        )

        stage3_title = (
            "3. Qualified for Multi-Agent Debate"
            if not result.is_fallback_selection
            else "3. Evaluated Candidates (Fallback Closest Setups)"
        )
        stage3_count = (
            str(len(result.qualified_symbols))
            if not result.is_fallback_selection
            else f"0 Qualified ({len(result.candidate_symbols)} fallback candidates)"
        )
        stage3_impact = (
            "High-probability momentum & quality filters passed"
            if not result.is_fallback_selection
            else "0 met strict criteria — evaluated closest relative scorers"
        )

        t_flow.add_row(
            stage3_title,
            stage3_count,
            f"~{len(result.candidate_symbols) * 11000:,} Tokens",
            stage3_impact,
        )
        t_flow.add_row(
            "4. Final Actionable Trade Plans",
            str(len(result.trade_plans)),
            "—",
            "Fund Manager risk-managed trade plans formulated",
        )
        console.print(t_flow)
        console.print()

        # ── 2. Quant Screening Audit Log Table (Why picked / Why not) ──
        t_log = Table(
            title="🔍 2. Watchlist Screening Log (Why Picked vs Why Filtered Out)",
            border_style="dim",
            show_header=True,
        )
        t_log.add_column("Symbol", style="bold")
        t_log.add_column("Score", justify="right")
        t_log.add_column("Status", justify="center")
        t_log.add_column("Exact Decision Rationale (Why / Why Not)", style="dim")

        for r in result.pre_filter_reports:
            status_styled = (
                "[green]QUALIFIED[/green]" if r.qualified else "[dim red]FILTERED OUT[/dim red]"
            )
            t_log.add_row(
                r.symbol,
                f"{r.score:.0f}/100",
                status_styled,
                r.display_reason,
            )
        console.print(t_log)
        console.print()

        # ── 3. Top Actionable Trade Recommendations Table ──
        if result.trade_plans:
            t_trades = Table(
                title="🏆 3. Top Qualified Setups — Fund Manager Trade Plans",
                border_style="bold green",
                show_header=True,
            )
            t_trades.add_column("Symbol", style="bold yellow")
            t_trades.add_column("Verdict", style="bold")
            t_trades.add_column("Confidence", justify="right")
            t_trades.add_column("Strategy", style="cyan")
            t_trades.add_column("Entry Zone")
            t_trades.add_column("Stop-Loss (SL)")
            t_trades.add_column("Target (T1/T2)")
            t_trades.add_column("R:R Ratio", justify="right")
            t_trades.add_column("Sizing (2% Risk Cap)")

            for p in result.trade_plans:
                v_color = (
                    "bold green"
                    if "BUY" in p.verdict
                    else "bold red"
                    if "SELL" in p.verdict
                    else "bold yellow"
                )
                t_trades.add_row(
                    p.symbol,
                    f"[{v_color}]{p.verdict}[/{v_color}]",
                    f"{p.confidence}%",
                    p.strategy,
                    p.entry,
                    f"[red]{p.stop_loss}[/red]",
                    f"[green]{p.target}[/green]",
                    p.risk_reward,
                    p.position_size,
                )
            console.print(t_trades)
            console.print()

            for p in result.trade_plans:
                rat_text = (
                    "\n".join(f"• {r}" for r in p.rationale)
                    or "• Comprehensive multi-analyst conviction"
                )
                risk_text = "\n".join(f"• {r}" for r in p.risks) or "• Standard market volatility"
                panel_content = (
                    f"[bold]Strategy:[/bold] {p.strategy} | [bold]Winner:[/bold] {p.winner}\n"
                    f"[bold green]Decisive Rationale:[/bold green]\n{rat_text}\n\n"
                    f"[bold red]Key Tail Risks to Monitor:[/bold red]\n{risk_text}"
                )
                console.print(
                    Panel(
                        panel_content,
                        title=f"[bold yellow]{p.symbol} — Executive Thesis & Risk Parameters[/bold yellow]",
                        border_style="green" if "BUY" in p.verdict else "yellow",
                    )
                )
        else:
            console.print("[dim yellow]No multi-agent trade plans generated.[/dim yellow]")
