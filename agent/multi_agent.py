"""
agent/multi_agent.py
────────────────────
Multi-agent stock analysis system for Indian markets.

Architecture:
  ┌─────────────────────────────────────────────────────────────────┐
  │  Phase 1: ANALYST TEAM  (pure Python, no LLM, run in parallel) │
  │                                                                 │
  │   Technical   Fundamental   Options   News/Macro   Risk Mgr    │
  │       │            │           │          │           │          │
  │       └────────────┴───────────┴──────────┴───────────┘          │
  │                           │                                     │
  │                    AnalystReport[]                               │
  ├─────────────────────────────────────────────────────────────────┤
  │  Phase 2: RESEARCHER TEAM  (2 LLM calls — bull + bear debate)  │
  │                                                                 │
  │   Bullish Researcher  ←──debate──→  Bearish Researcher         │
  │                                                                 │
  ├─────────────────────────────────────────────────────────────────┤
  │  Phase 3: SYNTHESIS  (1 LLM call — final verdict + trade rec)  │
  │                                                                 │
  │   Fund Manager — weighs debate + risk profile → recommendation │
  └─────────────────────────────────────────────────────────────────┘

Total LLM calls: 8 (news sentiment, bull, bear, bull rebuttal, bear rebuttal,
                     facilitator, synthesis — plus trader agent is pure Python)
Analysts: pure Python — call tools directly via ToolRegistry.
Exception: NewsMacroAnalyst uses 1 LLM call for real news sentiment analysis.
Debate: 2 rounds with facilitator summary (5 LLM calls).
Risk Management: 3 trade plans (aggressive/neutral/conservative) generated locally.

Key design choices:
  - Analysts return structured AnalystReport (dataclass), not free text
  - Personality/bias only enters at the debate stage (LLM)
  - Default: sequential LLM calls (works with any subscription)
  - Option: parallel analyst execution via ThreadPoolExecutor
  - Verbose output by default — shows full debate process
  - Graceful fallback: if all analysts fail, falls back to single-agent
"""

from __future__ import annotations
import logging

logger = logging.getLogger("agent.multi_agent")


import json
import os
import queue as _queue_mod
import re
import time
from concurrent.futures import as_completed, wait


def _get_debate_executor():
    """Return shared bounded executor for multi-agent analyst/debate waves."""
    from engine.shared_executors import get_ai_executor

    return get_ai_executor()


from dataclasses import dataclass, field
from typing import Any, Optional

# Fix Windows charmap / cp1252 codec errors for unicode console prints
from config.encoding import fix_windows_console

fix_windows_console()

from rich.console import Console
from rich.table import Table

from agent.tools import ToolRegistry

console = Console(legacy_windows=False)


# ── Data Models ──────────────────────────────────────────────


@dataclass
class AnalystReport:
    """Structured output from each analyst agent."""

    analyst: str  # e.g. "Technical", "Fundamental"
    verdict: str  # BULLISH / BEARISH / NEUTRAL
    confidence: int  # 0-100
    score: float  # raw score from analysis
    key_points: list[str] = field(default_factory=list)
    data: dict = field(default_factory=dict)  # raw data for LLM context
    error: str = ""  # non-empty if analyst failed

    def summary_text(self) -> str:
        """One-paragraph summary for feeding into LLM debate prompts."""
        if self.error:
            return f"[{self.analyst} Analyst] FAILED: {self.error}"
        points = "\n".join(f"  - {p}" for p in self.key_points)
        return (
            f"[{self.analyst} Analyst] Verdict: {self.verdict} "
            f"(confidence: {self.confidence}%, score: {self.score})\n"
            f"{points}"
        )


@dataclass
class AnalystScorecard:
    """Weighted composite score from all analysts."""

    scores: dict[str, float]  # analyst_name → raw score
    weights: dict[str, float]  # analyst_name → weight (0-1)
    weighted_total: float  # sum(score * weight)
    verdict: str  # derived from total
    agreement: float  # 0-100, how much analysts agree
    conflicts: list[str] = field(
        default_factory=list
    )  # e.g. "Technical BULLISH vs Fundamental BEARISH"

    @property
    def total_score(self) -> float:
        return self.weighted_total

    def summary(self) -> str:
        parts = [
            f"Scorecard: {self.verdict} (total: {self.weighted_total:+.1f}, agreement: {self.agreement:.0f}%)"
        ]
        for name, score in self.scores.items():
            w = self.weights.get(name, 0)
            parts.append(f"  {name:20s}: {score:+6.1f} (weight: {w:.0%})")
        if self.conflicts:
            parts.append(f"  Conflicts: {', '.join(self.conflicts)}")
        return "\n".join(parts)


# Default weights for the scorecard (customizable)
DEFAULT_ANALYST_WEIGHTS = {
    "Technical": 0.25,
    "Fundamental": 0.20,
    "Options": 0.15,
    "News & Macro": 0.10,
    "Sentiment": 0.10,
    "Sector Rotation": 0.05,
    "Risk Manager": 0.15,
}


def compute_scorecard(
    reports: list[AnalystReport],
    weights_override: Optional[dict[str, float]] = None,
) -> AnalystScorecard:
    """Compute a weighted scorecard from analyst reports."""
    # Exclude analysts with no real data (error or UNAVAILABLE)
    _EXCLUDED_VERDICTS = {"UNKNOWN", "UNAVAILABLE"}

    scores = {}
    for r in reports:
        if not r.error and r.verdict not in _EXCLUDED_VERDICTS:
            scores[r.analyst] = r.score

    weights = {}
    for name in scores:
        if weights_override and name in weights_override:
            weights[name] = max(0.0, float(weights_override[name]))
        else:
            weights[name] = DEFAULT_ANALYST_WEIGHTS.get(name, 0.1)

    # Normalize weights to sum to 1 (only across analysts with real data)
    total_weight = sum(weights.values())
    if total_weight > 0:
        weights = {k: v / total_weight for k, v in weights.items()}

    # Weighted total
    weighted_total = sum(scores.get(k, 0) * weights.get(k, 0) for k in scores)

    # Verdict from total
    if weighted_total > 30:
        verdict = "STRONG_BUY"
    elif weighted_total > 10:
        verdict = "BUY"
    elif weighted_total < -30:
        verdict = "STRONG_SELL"
    elif weighted_total < -10:
        verdict = "SELL"
    else:
        verdict = "HOLD"

    # Agreement: how many analysts agree on direction? (exclude unavailable)
    verdicts = [r.verdict for r in reports if not r.error and r.verdict not in _EXCLUDED_VERDICTS]
    if verdicts:
        from collections import Counter

        most_common = Counter(verdicts).most_common(1)[0]
        agreement = most_common[1] / len(verdicts) * 100
    else:
        agreement = 0

    # Detect conflicts
    conflicts = []
    bulls = [r.analyst for r in reports if not r.error and r.verdict == "BULLISH"]
    bears = [r.analyst for r in reports if not r.error and r.verdict == "BEARISH"]
    if bulls and bears:
        conflicts.append(f"{', '.join(bulls)} BULLISH vs {', '.join(bears)} BEARISH")

    return AnalystScorecard(
        scores=scores,
        weights=weights,
        weighted_total=round(weighted_total, 1),
        verdict=verdict,
        agreement=round(agreement, 1),
        conflicts=conflicts,
    )


@dataclass
class DebateResult:
    """Output from the multi-round bull/bear debate phase."""

    bull_argument: str  # Round 1: bull case
    bear_argument: str  # Round 1: bear counter
    bull_rebuttal: str = ""  # Round 2: bull responds to bear
    bear_rebuttal: str = ""  # Round 2: bear responds to bull rebuttal
    facilitator: str = ""  # Facilitator summary: key agreements/disagreements
    winner: str = ""  # "BULL" or "BEAR" (determined by facilitator)
    rounds: int = 1  # how many rounds were run


@dataclass
class RiskDebateResult:
    """Output from the three-way risk debate (aggressive / conservative / neutral)."""

    aggressive_view: str  # argues for larger size, tighter stop, no hedge
    conservative_view: str  # argues for smaller size, wider stop, protective hedge
    neutral_view: str  # synthesises a calibrated middle path
    consensus: str = ""  # brief consensus on sizing from the three views


@dataclass
class TradeRecommendation:
    """Final output from the multi-agent pipeline."""

    symbol: str
    exchange: str
    overall_verdict: str  # STRONG_BUY / BUY / HOLD / SELL / STRONG_SELL
    confidence: int  # 0-100
    strategy: str  # e.g. "Buy on dip", "Bull call spread"
    entry: str
    stop_loss: str
    target: str
    risk_reward: str
    rationale: list[str]
    risks: list[str]
    analyst_reports: list[AnalystReport]
    debate: DebateResult
    risk_debate: Optional[RiskDebateResult] = None  # None when verdict is HOLD
    raw_synthesis: str = ""  # full LLM output


# ── Analyst Agents (pure Python, no LLM) ─────────────────────


class BaseAnalyst:
    """Base class for all analyst agents. Each runs tool(s) and returns structured data."""

    name: str = "Base"

    def __init__(self, registry: ToolRegistry) -> None:
        self.registry = registry

    def analyze(self, symbol: str, exchange: str = "NSE") -> AnalystReport:
        raise NotImplementedError


class TechnicalAnalyst(BaseAnalyst):
    """Runs technical analysis: RSI, MACD, EMAs, Bollinger, support/resistance."""

    name = "Technical"

    def analyze(self, symbol: str, exchange: str = "NSE") -> AnalystReport:
        try:
            result = self.registry.execute(
                "technical_analyse", {"symbol": symbol, "exchange": exchange}
            )
            if isinstance(result, dict) and "error" in result:
                return AnalystReport(
                    analyst=self.name,
                    verdict="UNKNOWN",
                    confidence=0,
                    score=0,
                    error=result["error"],
                )

            if result.get("verdict") == "INSUFFICIENT DATA" or not result.get("is_valid", True):
                msg = (
                    result.get("summary")
                    or f"Insufficient historical bars for {exchange}:{symbol} (minimum 30 required) to compute technical indicators."
                )
                return AnalystReport(
                    analyst=self.name,
                    verdict="INSUFFICIENT DATA",
                    confidence=0,
                    score=0,
                    key_points=[msg],
                    data=result,
                )

            score = result.get("score", 0)
            verdict = result.get("verdict", "NEUTRAL")
            confidence = min(abs(score), 100)

            points = []
            timeframe = result.get("timeframe", "1D (Daily)")
            as_of = result.get("as_of", "")
            data_source = result.get("data_source", "NSE EOD")

            if result.get("rsi") is not None:
                rsi = result["rsi"]
                zone = (
                    "overbought (>70)"
                    if rsi > 70
                    else "oversold (<30)"
                    if rsi < 30
                    else "neutral zone (30-70)"
                )
                points.append(f"RSI(14, {timeframe}): {rsi:.1f} ({zone})")

            if result.get("macd") is not None:
                macd_val = result["macd"]
                macd_hist = result.get("macd_hist", 0.0)
                macd_detail = result.get("macd_detail")
                if not macd_detail:
                    macd_detail = "Above signal line" if macd_hist > 0 else "Below signal line"
                points.append(
                    f"MACD(12,26,9, {timeframe}): {macd_val:.2f} (hist {macd_hist:+.2f}, {macd_detail})"
                )

            if result.get("ema20") and result.get("ema50"):
                trend = "above" if result["ema20"] > result["ema50"] else "below"
                points.append(
                    f"Trend({timeframe}): EMA20 ({result['ema20']:.1f}) {trend} EMA50 ({result['ema50']:.1f})"
                )

            if result.get("sma200"):
                ltp = result.get("ltp", 0.0)
                sma_rel = "above" if ltp > result["sma200"] else "below"
                points.append(
                    f"DMA200({timeframe}): Price {sma_rel} 200 DMA ({result['sma200']:.1f})"
                )

            if result.get("support") and result.get("resistance"):
                points.append(
                    f"Levels({timeframe}): S1 ₹{result['support']:.1f} | R1 ₹{result['resistance']:.1f}"
                )

            if as_of:
                points.append(f"Provenance: {data_source} as of {as_of}")

            for note in result.get("anomaly_notes", []):
                points.append(f"⚠️ Data Flag: {note}")

            return AnalystReport(
                analyst=self.name,
                verdict=verdict,
                confidence=confidence,
                score=score,
                key_points=points,
                data=result,
            )
        except Exception as e:
            return AnalystReport(
                analyst=self.name,
                verdict="UNKNOWN",
                confidence=0,
                score=0,
                error=str(e),
            )


class FundamentalAnalyst(BaseAnalyst):
    """Runs fundamental analysis: PE, PB, ROE, ROCE, growth, promoter holding."""

    name = "Fundamental"

    def analyze(self, symbol: str, exchange: str = "NSE") -> AnalystReport:
        sym_upper = symbol.upper().strip()
        exch_upper = exchange.upper().strip() if exchange else "NSE"

        # ── Non-equity / Commodity / Currency / Index Fundamentals ───────
        from market.quotes import _BSE_SYMBOLS, _CDS_SYMBOLS, _MCX_SYMBOLS

        if exch_upper == "MCX" or sym_upper in _MCX_SYMBOLS:
            return self._commodity_fundamentals(sym_upper)
        if exch_upper in ("CDS", "FX", "FOREX") or sym_upper in _CDS_SYMBOLS:
            return self._currency_fundamentals(sym_upper)
        if sym_upper in _BSE_SYMBOLS or sym_upper in (
            "NIFTY",
            "NIFTY50",
            "NIFTY 50",
            "BANKNIFTY",
            "FINNIFTY",
            "MIDCPNIFTY",
            "INDIAVIX",
        ):
            return self._index_fundamentals(sym_upper)

        try:
            result = self.registry.execute("fundamental_analyse", {"symbol": symbol})
            if isinstance(result, dict) and "error" in result:
                return AnalystReport(
                    analyst=self.name,
                    verdict="UNKNOWN",
                    confidence=0,
                    score=0,
                    error=result["error"],
                )

            raw_score = float(result.get("score", 50))
            if raw_score >= 70:
                verdict = "BULLISH"
            elif raw_score <= 30:
                verdict = "BEARISH"
            else:
                verdict = "NEUTRAL"
            # Center Fundamental score onto [-100, +100] matching Technical/Options/Macro/Sentiment
            # (previously [0, 100] injected +10.0 systematic bullish bias on neutral 50.0!).
            score = max(-100.0, min(100.0, (raw_score - 50.0) * 2.0))

            points = []
            if result.get("pe") is not None:
                points.append(f"PE: {result['pe']:.1f}")
            if result.get("roe") is not None:
                points.append(f"ROE: {result['roe']:.1f}%")
            if result.get("roce") is not None:
                points.append(f"ROCE: {result['roce']:.1f}%")
            if result.get("debt_to_equity") is not None:
                points.append(f"Debt/Equity: {result['debt_to_equity']:.2f}")
            if result.get("revenue_growth") is not None:
                points.append(f"Revenue Growth: {result['revenue_growth']:.1f}%")
            if result.get("profit_growth") is not None:
                points.append(f"Profit Growth: {result['profit_growth']:.1f}%")
            if result.get("promoter_holding") is not None:
                points.append(f"Promoter Holding: {result['promoter_holding']:.1f}%")
            if result.get("verdict"):
                points.append(f"Overall: {result['verdict']}")

            return AnalystReport(
                analyst=self.name,
                verdict=verdict,
                confidence=int(max(0, min(raw_score, 100))),
                score=score,
                key_points=points,
                data=result,
            )
        except Exception as e:
            # Fallback chain: yfinance (free) → Perplexity Finance (optional)
            return self._fundamentals_fallback(symbol, fallback_error=str(e))

    def _commodity_fundamentals(self, symbol: str) -> AnalystReport:
        """Fundamental analysis for physical / derivative commodities (MCX / WTI / Brent / Bullion)."""
        sym = symbol.upper()
        if sym in ("CRUDEOIL", "CRUDEOILM", "CRUDE", "BRENT"):
            points = [
                "Asset: Global Crude Oil Continuous Benchmark (WTI/Brent Futures)",
                "Supply/Demand: OPEC+ voluntary production quotas & compliance levels",
                "Inventories: US Commercial Crude & Strategic Petroleum Reserve (SPR) stocks",
                "Macro Transmission: USD (DXY) inverse relationship & global manufacturing PMI",
                "Valuation: Physical equilibrium pricing model (no corporate P/E multiples)",
            ]
        elif sym in ("GOLD", "GOLDM", "GOLDPETAL"):
            points = [
                "Asset: MCX Gold Bullion & Sovereign Reserve Asset",
                "Macro Drivers: US 10-Year Real Yields, Fed interest rate path & CPI inflation",
                "Central Bank Demand: Global central bank physical bullion accumulation",
                "Safe-Haven: Geopolitical risk premium & systemic currency debasement hedge",
                "Valuation: Monetary reserve store-of-value pricing model",
            ]
        elif sym in ("SILVER", "SILVERM", "SILVERMIC"):
            points = [
                "Asset: MCX Silver Dual Industrial & Monetary Metal",
                "Green Energy Demand: Solar PV manufacturing & EV electrical conductivity",
                "Gold/Silver Ratio: Historical mean-reversion relative valuation metric",
                "Inventories: London Bullion Market & COMEX registered warehouse stocks",
                "Valuation: Hybrid industrial fabrication & monetary demand model",
            ]
        elif sym in ("NATURALGAS", "NATGASMINI", "NATGAS"):
            points = [
                "Asset: MCX Natural Gas Continuous Futures (Henry Hub Linked)",
                "Seasonality: Winter heating degree days (HDD) & summer cooling demand",
                "Storage Cycles: EIA weekly natural gas working underground storage reports",
                "LNG Exports: Global LNG export terminal capacity & pipeline flows",
                "Valuation: Weather-driven physical storage & supply-demand equilibrium",
            ]
        elif sym in ("COPPER", "ZINC", "ALUMINIUM", "ALUMINUM", "LEAD"):
            points = [
                f"Asset: MCX {sym} Base & Industrial Metal Futures",
                "Global Growth: Global manufacturing PMI & infrastructure electrification demand",
                "Supply Side: LME registered warehouse inventories & smelter output",
                "Valuation: Global industrial capex & physical supply chain pricing",
            ]
        else:
            points = [
                f"Asset: MCX {sym} Commodity Derivative Contract",
                "Macro Drivers: Global physical commodity supply/demand balance",
                "Valuation: Physical cash-and-carry commodity pricing model",
            ]

        return AnalystReport(
            analyst=self.name,
            verdict="NEUTRAL",
            confidence=65,
            score=0.0,
            key_points=points,
            data={"asset_type": "commodity", "symbol": symbol, "source": "macro_commodity_model"},
        )

    def _currency_fundamentals(self, symbol: str) -> AnalystReport:
        """Fundamental analysis for currency pairs (CDS / Forex)."""
        points = [
            f"Asset: {symbol} Foreign Exchange Currency Derivative",
            "Macro Drivers: Foreign Institutional Investor (FII) equity & debt capital flows",
            "Monetary Policy: RBI interest rate path vs US Federal Reserve / ECB / BoE",
            "External Balance: India Current Account Deficit (CAD) & Trade Balance",
            "Central Bank: RBI foreign exchange reserve buffer & intervention band",
        ]
        return AnalystReport(
            analyst=self.name,
            verdict="NEUTRAL",
            confidence=65,
            score=0.0,
            key_points=points,
            data={"asset_type": "currency", "symbol": symbol, "source": "macro_fx_model"},
        )

    def _index_fundamentals(self, symbol: str) -> AnalystReport:
        """Fundamental analysis for benchmark and sectoral indices."""
        points = [
            f"Asset: {symbol} Benchmark Index",
            "Institutional Flows: FII & DII aggregate daily turnover & net liquidity",
            "Valuation: Index trailing P/E vs historical 5-year mean (fair value band)",
            "Earnings Breadth: NIFTY 50 corporate earnings growth (EPS trajectory)",
            "Volatility Regime: India VIX fear gauge alignment",
        ]
        return AnalystReport(
            analyst=self.name,
            verdict="NEUTRAL",
            confidence=65,
            score=0.0,
            key_points=points,
            data={"asset_type": "index", "symbol": symbol, "source": "macro_index_model"},
        )

    def _fundamentals_fallback(self, symbol: str, fallback_error: str = "") -> AnalystReport:
        """
        Fallback for fundamental data when the broker tool fails.

        Tier 1 (free, no key): yfinance — PE, ROE, debt/equity, revenue growth
          for NSE stocks via the .NS suffix.

        Tier 2 (optional, requires PERPLEXITY_API_KEY): Perplexity Finance
          Agent API — licensed NSE/BSE data with citations.
        """
        # ── Tier 1: analysis.fundamental (cached via AnalysisCache SQLite, free) ──
        try:
            from analysis.fundamental import score_fundamentals

            fs = score_fundamentals(symbol)
            # FundamentalsScore.metrics is a dict with keys like pe, roe, debt_to_equity, etc.
            fund_data = fs.metrics if fs and fs.metrics else {}
            pe = fund_data.get("pe") or fund_data.get("pe_ratio")
            roe = fund_data.get("roe")
            if roe is not None and roe > 1.0:
                # If roe is given as percentage e.g. 28.0, normalize to decimal 0.28
                roe = roe / 100.0
            pb = fund_data.get("pb") or fund_data.get("pb_ratio")
            d_e = fund_data.get("debt_to_equity") or fund_data.get("debt_equity")
            rev_growth = fund_data.get("revenue_growth_3y") or fund_data.get("revenue_growth")
            if rev_growth is not None and rev_growth > 1.0:
                rev_growth = rev_growth / 100.0
            profit_margin = fund_data.get("profit_margin") or fund_data.get("net_margin")
            if profit_margin is not None and profit_margin > 1.0:
                profit_margin = profit_margin / 100.0

            if pe is not None or roe is not None:
                points: list[str] = []
                data: dict = {"source": "yfinance"}

                if pe is not None:
                    points.append(f"PE: {pe:.1f}")
                    data["pe"] = pe
                if roe is not None:
                    roe_pct = roe * 100
                    points.append(f"ROE: {roe_pct:.1f}%")
                    data["roe"] = roe_pct
                if pb is not None:
                    points.append(f"P/B: {pb:.1f}x")
                    data["pb"] = pb
                if d_e is not None:
                    points.append(f"Debt/Equity: {d_e:.2f}")
                    data["debt_to_equity"] = d_e
                if rev_growth is not None:
                    rg_pct = rev_growth * 100
                    points.append(f"Revenue Growth: {rg_pct:.1f}%")
                    data["revenue_growth"] = rg_pct
                if profit_margin is not None:
                    pm_pct = profit_margin * 100
                    points.append(f"Profit Margin: {pm_pct:.1f}%")
                    data["profit_margin"] = pm_pct

                points.append("Source: yfinance (broker data unavailable)")

                # Center onto [-100, +100] scale (0 = neutral, matching all sibling analysts)
                raw_sc = 50.0
                if roe is not None:
                    raw_sc += min((roe * 100 - 15) * 1.5, 20)
                if pe is not None and pe > 0:
                    if pe < 15:
                        raw_sc += 10
                    elif pe > 40:
                        raw_sc -= 10
                raw_sc = max(10.0, min(raw_sc, 80.0))

                verdict = "BULLISH" if raw_sc >= 60 else "BEARISH" if raw_sc <= 40 else "NEUTRAL"
                score = round((raw_sc - 50.0) * 2.0, 2)
                return AnalystReport(
                    analyst=self.name,
                    verdict=verdict,
                    confidence=50,  # moderate — yfinance NSE data can be stale
                    score=score,
                    key_points=points,
                    data=data,
                )
        except Exception as e_suppressed:
            logger.debug(f"[agent.multi_agent] Non-fatal exception suppressed: {e_suppressed}")

        # ── Tier 2: Perplexity Finance (optional, requires key) ───
        try:
            from agent.perplexity_finance import (
                finance_fundamentals_for_symbol,
                perplexity_finance_available,
            )

            if not perplexity_finance_available():
                raise RuntimeError("no key")

            result = finance_fundamentals_for_symbol(symbol)
            if not result.ok or not result.summary:
                raise RuntimeError(result.error or "empty response")

            snippet = result.summary.strip()[:400]
            points = [f"Perplexity Finance (fallback): {snippet}"]
            if result.citations:
                points.append(f"Sources: {', '.join(result.citations[:2])}")

            return AnalystReport(
                analyst=self.name,
                verdict="NEUTRAL",
                confidence=40,  # lower — text-parsed, not structured numbers
                score=0.0,
                key_points=points,
                data={"perplexity_finance": result.summary},
            )
        except Exception as e_suppressed:
            logger.debug(f"[agent.multi_agent] Non-fatal exception suppressed: {e_suppressed}")

        # ── Total failure ─────────────────────────────────────────
        return AnalystReport(
            analyst=self.name,
            verdict="UNKNOWN",
            confidence=0,
            score=0,
            error=fallback_error
            or "fundamental_analyse failed; yfinance and Perplexity Finance also unavailable",
        )


class OptionsAnalyst(BaseAnalyst):
    """Analyzes options data: PCR, max pain, IV rank, OI patterns."""

    name = "Options"

    def analyze(self, symbol: str, exchange: str = "NSE") -> AnalystReport:
        try:
            clean_sym = symbol.upper().replace(".NS", "").replace("NSE:", "").strip()
            points = []
            data: dict[str, Any] = {}
            has_data = False  # track if we got any real options data

            # PCR (Single-source interpretation via config.quant_policy)
            pcr_result = self.registry.execute("get_pcr", {"underlying": symbol})
            if isinstance(pcr_result, dict) and "error" not in pcr_result and "pcr" in pcr_result:
                pcr = pcr_result["pcr"]
                if pcr is not None and pcr > 0:
                    from config.quant_policy import interpret_oi_pcr
                    from config.constants import FNO_INDEX_ROOTS

                    data["pcr"] = pcr
                    has_data = True
                    pcr_regime, pcr_bias, pcr_verdict, pcr_note = interpret_oi_pcr(
                        pcr, is_index=(clean_sym in FNO_INDEX_ROOTS)
                    )
                    data["pcr_regime"] = pcr_regime
                    data["pcr_bias"] = pcr_bias
                    data["pcr_verdict"] = pcr_verdict
                    points.append(pcr_note)
                else:
                    data["pcr"] = None

            # Max Pain
            mp_result = self.registry.execute("get_max_pain", {"underlying": symbol})
            if isinstance(mp_result, dict) and "error" not in mp_result and "max_pain" in mp_result:
                max_pain = mp_result["max_pain"]
                if max_pain is not None and max_pain > 0:
                    data["max_pain"] = max_pain
                    has_data = True
                    points.append(
                        f"Max Pain: ₹{max_pain:,.0f}"
                        if max_pain >= 100
                        else f"Max Pain: {max_pain}"
                    )
                else:
                    data["max_pain"] = None

            # IV Rank (note: mock_iv_rank is synthetic — only relevant if options exist)
            iv_result = self.registry.execute("get_iv_rank", {"symbol": symbol})
            if isinstance(iv_result, dict) and "error" not in iv_result and "iv_rank" in iv_result:
                iv_rank = iv_result["iv_rank"]
                data["iv_rank"] = iv_rank
                # Only include IV rank in key_points if real options contracts exist
                if has_data and iv_rank is not None:
                    if iv_rank > 50:
                        points.append(f"IV Rank: {iv_rank} (elevated — good for selling premium)")
                    else:
                        points.append(f"IV Rank: {iv_rank} (low — good for buying options)")

            # If no options data was available, report clearly with F&O status awareness
            if not has_data:
                from engine.position_sizer import is_fno_symbol, get_lot_size

                is_fno = is_fno_symbol(clean_sym)
                if is_fno:
                    lot_size = get_lot_size(clean_sym)
                    msg = (
                        f"F&O Stock: {clean_sym} is an active NSE derivative (Lot: {lot_size}). "
                        f"Live options feed unavailable (market closed or broker disconnected)."
                    )
                else:
                    msg = (
                        f"Cash Equity Stock: {clean_sym} is cash equity only (not in NSE F&O segment). "
                        f"Options PCR & Max Pain N/A."
                    )
                return AnalystReport(
                    analyst=self.name,
                    verdict="UNAVAILABLE",
                    confidence=0,
                    score=0,
                    key_points=[msg],
                    data={
                        "options_available": False,
                        "is_fno": is_fno,
                        "pcr": None,
                        "max_pain": None,
                    },
                )

            # Derive verdict from canonical PCR regime
            pcr_val = data.get("pcr")
            if pcr_val is not None and data.get("pcr_verdict") in ("BULLISH", "BEARISH", "NEUTRAL"):
                verdict = data["pcr_verdict"]
                score = float(data.get("pcr_bias", 0)) * 2.0
            else:
                verdict, score = "NEUTRAL", 0

            return AnalystReport(
                analyst=self.name,
                verdict=verdict,
                confidence=min(abs(score) + 30, 100),
                score=score,
                key_points=points,
                data=data,
            )
        except Exception as e:
            return AnalystReport(
                analyst=self.name,
                verdict="UNKNOWN",
                confidence=0,
                score=0,
                error=str(e),
            )


from market.single_flight_cache import BoundedTTLCache

_news_sentiment_ttl_cache: BoundedTTLCache[str, tuple[str, float, int, list[str]]] = (
    BoundedTTLCache(ttl_seconds=300.0, max_size=128, name="news_sentiment")
)
_NEWS_SENTIMENT_CACHE = _news_sentiment_ttl_cache._store


class NewsMacroAnalyst(BaseAnalyst):
    """
    Gathers news, FII/DII flows, market breadth, upcoming events.

    Two modes:
      - Without LLM: counts bullish/bearish keywords in headlines (fast, free)
      - With LLM: sends headlines + macro data to LLM for real sentiment
        analysis — understands context, sarcasm, implications (1 extra LLM call)

    Set llm_provider via set_llm() before calling analyze() to enable LLM mode.
    """

    name = "News & Macro"

    def __init__(self, registry: ToolRegistry) -> None:
        super().__init__(registry)
        self._llm: Any = None
        self._context_hint: str = ""  # user-injected focus (e.g. "AI deals")

    def set_llm(self, llm_provider: Any) -> None:
        """Enable LLM-powered sentiment analysis."""
        self._llm = llm_provider

    def set_context_hint(self, hint: str) -> None:
        """Set a user-supplied focus hint for web search queries."""
        self._context_hint = hint.strip()

    def analyze(self, symbol: str, exchange: str = "NSE") -> AnalystReport:
        try:
            points = []
            data: dict[str, Any] = {}

            # ── Gather raw data concurrently (pure Python, no LLM) ───────────

            def _fetch_stock_news():
                try:
                    return self.registry.execute("get_stock_news", {"symbol": symbol, "n": 8})
                except Exception:
                    return []

            def _fetch_market_news():
                try:
                    return self.registry.execute("get_market_news", {"n": 5})
                except Exception:
                    return []

            def _fetch_fii_dii():
                try:
                    return self.registry.execute("get_fii_dii_data", {"days": 3})
                except Exception:
                    return []

            def _fetch_deals():
                try:
                    return self.registry.execute("get_bulk_block_deals", {"symbol": symbol})
                except Exception:
                    return {}

            def _fetch_breadth():
                try:
                    return self.registry.execute("get_market_breadth", {})
                except Exception:
                    return {}

            def _fetch_events():
                try:
                    return self.registry.execute("get_upcoming_events", {"days": 7})
                except Exception:
                    return {}

            from engine.shared_executors import get_io_executor

            _io_exec = get_io_executor()
            f_news = _io_exec.submit(_fetch_stock_news)
            f_mkt = _io_exec.submit(_fetch_market_news)
            f_fii = _io_exec.submit(_fetch_fii_dii)
            f_deals = _io_exec.submit(_fetch_deals)
            f_breadth = _io_exec.submit(_fetch_breadth)
            f_events = _io_exec.submit(_fetch_events)

            news = f_news.result()
            market_news = f_mkt.result()
            fii = f_fii.result()
            deals = f_deals.result()
            breadth = f_breadth.result()
            events = f_events.result()

            if isinstance(news, list) and news:
                data["news"] = news[:8]
                points.append(f"{len(news)} recent news articles found")

            if isinstance(market_news, list) and market_news:
                data["market_news"] = market_news[:5]

            if isinstance(fii, list) and fii:
                data["fii_dii"] = fii
                latest = fii[0] if fii else {}
                fii_net = latest.get("fii_net", 0)
                if fii_net:
                    direction = "buying" if fii_net > 0 else "selling"
                    points.append(f"FII: net {direction} {abs(fii_net):,.0f} Cr (latest)")

            if isinstance(deals, dict):
                bulk_deals = deals.get("bulk", [])
                block_deals = deals.get("block", [])
                all_deals = bulk_deals + block_deals
                if all_deals:
                    data["bulk_block_deals"] = all_deals
                    buys = [d for d in all_deals if d.get("deal_type") == "BUY"]
                    sells = [d for d in all_deals if d.get("deal_type") == "SELL"]
                    fii_deals = [d for d in all_deals if d.get("entity_type") == "FII"]
                    mf_deals = [d for d in all_deals if d.get("entity_type") == "MF"]
                    summary = f"Bulk/block deals: {len(buys)} buys, {len(sells)} sells"
                    if fii_deals:
                        summary += f" ({len(fii_deals)} FII)"
                    if mf_deals:
                        summary += f" ({len(mf_deals)} MF)"
                    points.append(summary)

            if isinstance(breadth, dict):
                data["breadth"] = breadth
                ad_ratio = breadth.get("ad_ratio")
                if ad_ratio is not None:
                    if ad_ratio > 1.5:
                        points.append(f"Breadth: Strong ({ad_ratio:.1f} A/D ratio)")
                    elif ad_ratio < 0.7:
                        points.append(f"Breadth: Weak ({ad_ratio:.1f} A/D ratio)")
                    else:
                        points.append(f"Breadth: Neutral ({ad_ratio:.1f} A/D ratio)")

            if isinstance(events, dict) or isinstance(events, list):
                data["events"] = events
                points.append("Checked upcoming events (expiry, earnings, RBI)")

            # ── Perplexity Finance Search — preferred source for India news ──
            # Uses the Agent API with finance_search tool (licensed NSE/BSE data)
            # Runs first; generic web search (Exa) fills in if this is unavailable.
            try:
                from agent.perplexity_finance import (
                    perplexity_finance_available,
                    finance_news_for_symbol,
                )

                if perplexity_finance_available():
                    fin_result = finance_news_for_symbol(symbol, context_hint=self._context_hint)
                    if fin_result.ok and fin_result.summary:
                        data["finance_search_text"] = fin_result.as_prompt_text()
                        data["finance_search_citations"] = fin_result.citations
                        points.append(
                            "Perplexity Finance: live data fetched"
                            + (
                                f" ({len(fin_result.citations)} sources)"
                                if fin_result.citations
                                else ""
                            )
                        )
            except Exception as e_suppressed:
                logger.debug(f"[agent.multi_agent] Non-fatal exception suppressed: {e_suppressed}")

            # ── Generic web search (Exa / Perplexity Sonar) — best-effort (#149) ──
            # Runs when Exa key is set; supplements finance_search with broader web.
            try:
                from agent.web_search import web_search, web_search_available, format_search_results

                if web_search_available():
                    # Build search queries: stock-specific + optional user hint
                    queries = [f"{symbol} stock news India 2026"]
                    if self._context_hint:
                        queries.append(f"{symbol} {self._context_hint}")

                    web_results = []
                    for q in queries[:2]:  # max 2 queries to cap latency
                        web_results.extend(web_search(q, max_results=2))

                    if web_results:
                        data["web_search"] = [
                            {
                                "title": r.title,
                                "url": r.url,
                                "text": r.text[:800],
                                "date": r.published_date,
                            }
                            for r in web_results
                        ]
                        data["web_search_text"] = format_search_results(web_results)
                        points.append(f"Web search: {len(web_results)} live articles found")
            except Exception as e_suppressed:
                logger.debug(f"[agent.multi_agent] Non-fatal exception suppressed: {e_suppressed}")

            # ── Sentiment analysis ───────────────────────────────

            if self._llm and (data.get("news") or data.get("market_news")):
                # LLM mode: real sentiment analysis
                verdict, score, confidence, llm_points = self._llm_sentiment(symbol, exchange, data)
                points.extend(llm_points)
                data["sentiment_mode"] = "llm"
            else:
                # Fallback: keyword-based sentiment
                verdict, score, confidence = self._keyword_sentiment(points)
                data["sentiment_mode"] = "keyword"

            return AnalystReport(
                analyst=self.name,
                verdict=verdict,
                confidence=confidence,
                score=score,
                key_points=points,
                data=data,
            )
        except Exception as e:
            return AnalystReport(
                analyst=self.name,
                verdict="UNKNOWN",
                confidence=0,
                score=0,
                error=str(e),
            )

    def _llm_sentiment(
        self,
        symbol: str,
        exchange: str,
        data: dict,
    ) -> tuple[str, float, int, list[str]]:
        """
        Use the LLM to analyze news sentiment. Returns (verdict, score, confidence, points).

        The LLM reads actual headlines and macro data, understands context
        (e.g. "RBI holds rates" is neutral, not negative), and produces a
        structured sentiment assessment.
        """
        cache_key = f"{exchange}:{symbol}".upper()
        cached_val = _news_sentiment_ttl_cache.get(cache_key)
        if cached_val is not None:
            return cached_val

        # Build headlines text
        headlines = []
        for article in data.get("news", []):
            if isinstance(article, dict):
                title = article.get("title", "")
                source = article.get("source", "")
                if title:
                    headlines.append(f"- {title}" + (f" ({source})" if source else ""))

        for article in data.get("market_news", []):
            if isinstance(article, dict):
                title = article.get("title", "")
                if title:
                    headlines.append(f"- [Market] {title}")

        if not headlines:
            return self._keyword_sentiment([]) + ([],)

        from agent.prompt_security import wrap_untrusted_text

        headlines_text = wrap_untrusted_text(
            "\n".join(headlines[:12]), source="news_headlines", max_chars=2500
        )

        # Build macro context
        macro_parts = []
        fii_dii = data.get("fii_dii", [])
        if fii_dii and isinstance(fii_dii, list):
            macro_parts.append(f"FII/DII data (last 3 days): {json.dumps(fii_dii[:3])}")
        breadth = data.get("breadth", {})
        if breadth:
            macro_parts.append(f"Market breadth: {json.dumps(breadth)}")
        deals = data.get("bulk_block_deals", [])
        if deals:
            deal_lines = []
            for d in deals[:10]:
                dl = f"{d.get('date', '')} {d.get('symbol', '')} {d.get('client', '')[:30]} {d.get('deal_type', '')} {d.get('quantity', 0):,} @ ₹{d.get('price', 0):,.1f} [{d.get('entity_type', '')}]"
                deal_lines.append(dl)
            macro_parts.append("Bulk/block deals:\n" + "\n".join(deal_lines))
        events = data.get("events")
        if events:
            events_str = json.dumps(events) if isinstance(events, (dict, list)) else str(events)
            if len(events_str) > 500:
                events_str = events_str[:500] + "..."
            macro_parts.append(f"Upcoming events: {events_str}")

        macro_text = "\n".join(macro_parts) if macro_parts else "No macro data available."

        # Append Perplexity Finance results (licensed India data — preferred)
        finance_text = data.get("finance_search_text", "")
        if finance_text:
            wrapped_fin = wrap_untrusted_text(
                finance_text, source="perplexity_finance", max_chars=2000
            )
            macro_text += f"\n\nPerplexity Finance (NSE/BSE licensed data):\n{wrapped_fin}"

        # Append generic web search results if available (#149)
        web_text = data.get("web_search_text", "")
        if web_text:
            wrapped_web = wrap_untrusted_text(web_text, source="web_search", max_chars=1500)
            macro_text += f"\n\nLive web search results:\n{wrapped_web}"
        if self._context_hint:
            macro_text += f"\n\nUser focus: {self._context_hint}"

        prompt = NEWS_SENTIMENT_PROMPT.format(
            symbol=symbol,
            exchange=exchange,
            headlines=headlines_text,
            macro_data=macro_text,
        )

        try:
            if self._llm:
                console.print(
                    f"  [dim cyan]Analyzing news sentiment for {symbol} via LLM...[/dim cyan]"
                )
                from engine.llm_deadline import run_with_deadline

                response = run_with_deadline(
                    lambda: self._llm.chat(
                        messages=[{"role": "user", "content": prompt}],
                        stream=False,
                        enable_tools=False,
                    ),
                    timeout=10.0,
                    label="news-sentiment",
                )
                parsed = self._parse_sentiment_response(response)
                _news_sentiment_ttl_cache.set(cache_key, parsed)
                return parsed
            return self._keyword_sentiment([]) + ([],)
        except Exception as e:
            # LLM failed or timed out — fall back to keyword sentiment
            console.print(
                f"  [dim yellow]LLM sentiment failed: {e} — using keyword fallback[/dim yellow]"
            )
            return self._keyword_sentiment([]) + ([f"LLM sentiment unavailable: {e}"],)

    def _parse_sentiment_response(self, response: str) -> tuple[str, float, int, list[str]]:
        """Parse the structured LLM sentiment response."""
        verdict = "NEUTRAL"
        score = 0.0
        confidence = 50
        points: list[str] = []

        for line in response.splitlines():
            line = line.strip()
            upper = line.upper()

            if upper.startswith("SENTIMENT:"):
                val = line.split(":", 1)[1].strip().upper()
                if "BULLISH" in val:
                    verdict = "BULLISH"
                elif "BEARISH" in val:
                    verdict = "BEARISH"
                else:
                    verdict = "NEUTRAL"

            elif upper.startswith("SCORE:"):
                try:
                    score = float(line.split(":", 1)[1].strip().rstrip("%"))
                except (ValueError, IndexError) as e_suppressed:
                    logger.debug(
                        f"[agent.multi_agent] Non-fatal exception suppressed: {e_suppressed}"
                    )

            elif upper.startswith("CONFIDENCE:"):
                try:
                    confidence = int(line.split(":", 1)[1].strip().rstrip("%"))
                except (ValueError, IndexError) as e_suppressed:
                    logger.debug(
                        f"[agent.multi_agent] Non-fatal exception suppressed: {e_suppressed}"
                    )

            elif line.startswith("- ") or line.startswith("* "):
                points.append(line.lstrip("-* ").strip())

        # If no points parsed, use the whole response as a single point
        if not points and response.strip():
            # Take first 2 sentences
            sentences = response.strip().split(". ")
            points = [s.strip() + "." for s in sentences[:2] if s.strip()]

        return verdict, score, confidence, points

    @staticmethod
    def _keyword_sentiment(points: list[str]) -> tuple[str, float, int]:
        """Fallback: count bullish/bearish keywords in existing points."""
        bullish_signals = sum(
            1 for p in points if any(w in p.lower() for w in ["buying", "strong", "rally", "surge"])
        )
        bearish_signals = sum(
            1
            for p in points
            if any(w in p.lower() for w in ["selling", "weak", "decline", "crash", "fall"])
        )

        if bullish_signals > bearish_signals:
            return "BULLISH", 30, 40
        elif bearish_signals > bullish_signals:
            return "BEARISH", -30, 40
        return "NEUTRAL", 0, 30


class SentimentAnalyst(BaseAnalyst):
    """
    Dedicated sentiment analyst — separated from News/Macro.
    Focuses purely on market sentiment signals: FII/DII flows,
    market breadth, VIX positioning, and options sentiment (PCR).
    """

    name = "Sentiment"

    def analyze(self, symbol: str, exchange: str = "NSE") -> AnalystReport:
        try:
            points = []
            data: dict[str, Any] = {}
            score = 0.0

            # FII/DII flows
            try:
                from market.flow_intel import get_flow_analysis

                flow = get_flow_analysis()
                data["flow_signal"] = flow.signal
                data["fii_5d"] = flow.fii_5d_net
                data["dii_5d"] = flow.dii_5d_net
                data["divergence"] = flow.divergence
                points.append(f"Flow signal: {flow.signal} (conf: {flow.confidence}%)")
                if flow.divergence:
                    points.append(f"FII-DII divergence: {flow.divergence_type}")
                if flow.signal in ("BULLISH", "NEUTRAL_TO_BULLISH"):
                    score += 25
                elif flow.signal in ("BEARISH", "NEUTRAL_TO_BEARISH"):
                    score -= 25
            except Exception as e_suppressed:
                logger.debug(f"[agent.multi_agent] Non-fatal exception suppressed: {e_suppressed}")

            # Market breadth
            try:
                breadth = self.registry.execute("get_market_breadth", {})
                if isinstance(breadth, dict):
                    ad = breadth.get("ad_ratio")
                    data["ad_ratio"] = ad
                    if ad and ad > 1.5:
                        points.append(f"Breadth: Strong ({ad:.1f} A/D)")
                        score += 15
                    elif ad and ad < 0.7:
                        points.append(f"Breadth: Weak ({ad:.1f} A/D)")
                        score -= 15
                    else:
                        points.append(f"Breadth: Neutral ({ad:.1f} A/D)" if ad else "Breadth: N/A")
            except Exception as e_suppressed:
                logger.debug(f"[agent.multi_agent] Non-fatal exception suppressed: {e_suppressed}")

            # PCR for the symbol (canonical OI-PCR interpretation via config.quant_policy)
            try:
                pcr_result = self.registry.execute("get_pcr", {"underlying": symbol})
                if isinstance(pcr_result, dict):
                    pcr = pcr_result.get("pcr")
                    data["pcr"] = pcr
                    if pcr is not None and pcr > 0:
                        from config.quant_policy import interpret_oi_pcr
                        from config.constants import FNO_INDEX_ROOTS

                        clean_s = symbol.upper().replace("NSE:", "").replace(".NS", "").strip()
                        _, pcr_bias, _, pcr_note = interpret_oi_pcr(
                            pcr, is_index=(clean_s in FNO_INDEX_ROOTS)
                        )
                        points.append(pcr_note)
                        score += float(pcr_bias) * 0.75
            except Exception as e_suppressed:
                logger.debug(f"[agent.multi_agent] Non-fatal exception suppressed: {e_suppressed}")

            verdict = "BULLISH" if score > 15 else "BEARISH" if score < -15 else "NEUTRAL"
            confidence = min(abs(int(score)) + 30, 100)

            return AnalystReport(
                analyst=self.name,
                verdict=verdict,
                confidence=confidence,
                score=score,
                key_points=points,
                data=data,
            )
        except Exception as e:
            return AnalystReport(
                analyst=self.name,
                verdict="UNKNOWN",
                confidence=0,
                score=0,
                error=str(e),
            )


class SectorRotationAnalyst(BaseAnalyst):
    """
    Tracks sector performance and rotation patterns.
    Compares the stock's sector vs broader market to identify
    tailwinds/headwinds from sector rotation.
    """

    name = "Sector Rotation"

    def analyze(self, symbol: str, exchange: str = "NSE") -> AnalystReport:
        try:
            points = []
            data: dict[str, Any] = {}
            score = 0.0

            clean_sym = (
                symbol.upper()
                .replace(".NS", "")
                .replace("NSE:", "")
                .replace("BSE:", "")
                .replace("MCX:", "")
                .replace("CDS:", "")
                .strip()
            )

            # 1. Resolve canonical sector and institutional RRG tailwind
            from analysis.sector_rotation import get_stock_tailwind
            from analysis.universe import get_stock_sector

            sec_id, sec_display = get_stock_sector(clean_sym)
            tailwind = get_stock_tailwind(clean_sym)

            sector = tailwind.sector or sec_id.upper()
            quad = tailwind.quadrant or "UNAVAILABLE"

            data["stock_sector"] = sector
            data["sector_display"] = sec_display
            data["rrg_quadrant"] = quad
            data["rs_ratio"] = tailwind.rs_ratio
            data["rs_momentum"] = tailwind.rs_momentum
            data["tailwind_score"] = tailwind.tailwind_score

            # Evaluate RRG institutional quadrant
            if quad == "LEADING":
                score += 25.0
                points.append(
                    f"Parent sector {sector} ({sec_display}) is in LEADING quadrant "
                    f"(RS-Ratio: {tailwind.rs_ratio:.1f}, Momentum: {tailwind.rs_momentum:.1f})"
                )
            elif quad == "IMPROVING":
                score += 15.0
                points.append(
                    f"Parent sector {sector} ({sec_display}) is in IMPROVING quadrant "
                    f"(Accelerating relative strength vs Nifty)"
                )
            elif quad == "WEAKENING":
                score -= 10.0
                points.append(
                    f"Parent sector {sector} ({sec_display}) is in WEAKENING quadrant "
                    f"(Losing relative momentum)"
                )
            elif quad == "LAGGING":
                score -= 20.0
                points.append(
                    f"Parent sector {sector} ({sec_display}) is in LAGGING quadrant "
                    f"(Underperforming benchmark)"
                )
            else:
                points.append(
                    f"{clean_sym} benchmarked against {sec_display} (RRG data neutral/uncomputed)"
                )

            # 2. Get live intraday sector snapshot
            try:
                sectors = self.registry.execute("get_sector_snapshot", {})
                if isinstance(sectors, list):
                    data["sectors"] = sectors
                    # Sort by performance
                    sorted_sectors = sorted(
                        [s for s in sectors if isinstance(s, dict)],
                        key=lambda s: s.get("change_pct", 0),
                        reverse=True,
                    )
                    if sorted_sectors:
                        top = sorted_sectors[0]
                        bottom = sorted_sectors[-1]
                        points.append(
                            f"Strongest sector today: {top.get('name', '?')} ({top.get('change_pct', 0):+.1f}%)"
                        )
                        points.append(
                            f"Weakest sector today: {bottom.get('name', '?')} ({bottom.get('change_pct', 0):+.1f}%)"
                        )

                    # Match stock's sector in live snapshots
                    matched_snap = None
                    target_keys = {sector.upper(), sec_id.upper(), sec_display.upper()}
                    for s in sectors:
                        if not isinstance(s, dict):
                            continue
                        s_name = s.get("name", "").upper()
                        s_inst = s.get("instrument", "").upper()
                        if any(k in s_name or k in s_inst for k in target_keys):
                            matched_snap = s
                            break

                    if matched_snap:
                        chg = matched_snap.get("change_pct", 0)
                        data["sector_change"] = chg
                        if chg > 0.5:
                            points.append(
                                f"{clean_sym}'s sector ({sec_display}) is outperforming today: {chg:+.1f}%"
                            )
                            score += 15.0
                        elif chg < -0.5:
                            points.append(
                                f"{clean_sym}'s sector ({sec_display}) is underperforming today: {chg:+.1f}%"
                            )
                            score -= 15.0
                        else:
                            points.append(
                                f"{clean_sym}'s sector ({sec_display}) is flat today: {chg:+.1f}%"
                            )
            except Exception as e_suppressed:
                logger.debug(f"[agent.multi_agent] Non-fatal exception suppressed: {e_suppressed}")

            verdict = "BULLISH" if score >= 15 else "BEARISH" if score <= -15 else "NEUTRAL"
            confidence = max(35, min(90, abs(int(score)) + 40))

            return AnalystReport(
                analyst=self.name,
                verdict=verdict,
                confidence=confidence,
                score=score,
                key_points=points,
                data=data,
            )
        except Exception as e:
            return AnalystReport(
                analyst=self.name,
                verdict="UNKNOWN",
                confidence=0,
                score=0,
                error=str(e),
            )


class RiskAnalyst(BaseAnalyst):
    """Evaluates risk: VIX, position sizing, portfolio exposure, upcoming events."""

    name = "Risk Manager"

    def analyze(self, symbol: str, exchange: str = "NSE") -> AnalystReport:
        try:
            import os

            points = []
            data: dict[str, Any] = {}

            # VIX check
            vix_result = self.registry.execute("get_vix", {})
            vix = None
            if isinstance(vix_result, dict):
                vix = vix_result.get("vix")
                data["vix"] = vix
                if vix is not None:
                    if vix > 20:
                        points.append(f"VIX: {vix:.1f} — DANGER ZONE. Reduce position sizes by 50%")
                    elif vix > 15:
                        points.append(f"VIX: {vix:.1f} — Elevated. Use hedged strategies")
                    elif vix < 12:
                        points.append(f"VIX: {vix:.1f} — Low. Good for directional trades")
                    else:
                        points.append(f"VIX: {vix:.1f} — Normal range")

            # Current quote for the symbol (handle both dict[str, Quote|dict] and legacy list)
            quote = self.registry.execute("get_quote", {"instruments": [f"{exchange}:{symbol}"]})
            q_item = None
            if isinstance(quote, dict):
                q_item = (
                    quote.get(f"{exchange}:{symbol}")
                    or quote.get(symbol)
                    or next(iter(quote.values()), None)
                )
            elif isinstance(quote, list) and quote:
                q_item = quote[0]
            if q_item is not None:
                ltp = (
                    (q_item.get("last_price") or q_item.get("ltp"))
                    if isinstance(q_item, dict)
                    else (getattr(q_item, "last_price", None) or getattr(q_item, "ltp", None))
                )
                if ltp:
                    data["ltp"] = float(ltp)
                    points.append(f"Current price: {float(ltp):,.2f}")

            # Portfolio exposure check
            try:
                holdings = self.registry.execute("get_holdings", {})
                if isinstance(holdings, list):
                    existing = [
                        h
                        for h in holdings
                        if isinstance(h, dict) and h.get("symbol", "").upper() == symbol.upper()
                    ]
                    if existing:
                        points.append(f"Already holding {symbol} — check concentration risk")
                    data["has_existing_position"] = bool(existing)
            except Exception as e_suppressed:
                logger.debug(f"[agent.multi_agent] Non-fatal exception suppressed: {e_suppressed}")

            # Risk sizing
            capital = int(float(os.environ.get("TOTAL_CAPITAL", "200000")))
            risk_pct = int(float(os.environ.get("DEFAULT_RISK_PCT", "2")))
            max_risk = capital * risk_pct / 100
            data["max_risk_per_trade"] = max_risk
            data["capital"] = capital
            points.append(f"Max risk per trade: {risk_pct}% of {capital:,} = {max_risk:,.0f}")

            # Risk verdict based on VIX
            if vix and vix > 20:
                verdict, score = "BEARISH", -50
                points.append("RECOMMENDATION: Reduce exposure, hedge positions")
            elif vix and vix > 15:
                verdict, score = "NEUTRAL", -20
                points.append("RECOMMENDATION: Use defined-risk strategies only")
            else:
                verdict, score = "NEUTRAL", 0
                points.append("RECOMMENDATION: Normal position sizing OK")

            return AnalystReport(
                analyst=self.name,
                verdict=verdict,
                confidence=70,
                score=score,
                key_points=points,
                data=data,
            )
        except Exception as e:
            return AnalystReport(
                analyst=self.name,
                verdict="UNKNOWN",
                confidence=0,
                score=0,
                error=str(e),
            )


# ── Multi-Agent Orchestrator ─────────────────────────────────


class MultiAgentAnalyzer:
    """
    Orchestrates the full multi-agent analysis pipeline.

    Pipeline:
      1. Run analyst agents (parallel or sequential)
      2. Feed analyst reports into bull/bear debate (5 LLM calls)
      2.5. Three-way risk debate: aggressive / conservative / neutral (3 LLM calls)
           Skipped when scorecard verdict is HOLD — no point sizing a no-trade.
      3. Synthesize final verdict + trade recommendation (1 LLM call)

    Total: ~9 LLM calls per analysis (6 for debate stages, 1 synthesis, 1 news, 1 sentiment).

    Usage:
        from agent.multi_agent import MultiAgentAnalyzer
        from agent.tools import build_registry
        from agent.core import get_provider

        analyzer = MultiAgentAnalyzer(registry, provider)
        result = analyzer.analyze("RELIANCE")
    """

    def __init__(
        self,
        registry: ToolRegistry,
        llm_provider: Any,
        parallel: bool = True,
        verbose: bool = True,
        risk_debate: bool = False,
        progress_callback=None,
        context_prompt_callback=None,
        fast_llm_provider: Any = None,  # (#91) fast model for extraction; defaults to llm_provider
    ) -> None:
        self.registry = registry
        self.llm = llm_provider  # deep: debate + synthesis
        self.fast_llm = fast_llm_provider or llm_provider  # fast: extraction/classification
        self.parallel = parallel
        self.verbose = verbose
        self.risk_debate = risk_debate  # enable 3-way risk debate (aggressive/conservative/neutral)
        self.progress_callback = progress_callback
        # CLI context prompt: called after analysts, before debate (#113)
        # Signature: () -> Optional[str] — returns hint text or None
        self.context_prompt_callback = context_prompt_callback

        # Mid-stream context injection (#113): thread-safe queue for user hints
        self.user_hints: _queue_mod.Queue = _queue_mod.Queue()
        self._user_hint_text: str = ""
        self._synthesis_started: bool = False

        news_analyst = NewsMacroAnalyst(registry)
        news_analyst.set_llm(self.fast_llm)  # news uses fast model for extraction

        self.analysts = [
            TechnicalAnalyst(registry),
            FundamentalAnalyst(registry),
            OptionsAnalyst(registry),
            news_analyst,
            SentimentAnalyst(registry),
            SectorRotationAnalyst(registry),
            RiskAnalyst(registry),
        ]

    def analyze(
        self,
        symbol: str,
        exchange: str = "NSE",
        skip_debate: bool = False,
        prime_context: Optional[dict[str, Any]] = None,
    ) -> str:
        """
        Run the multi-agent pipeline and return the final synthesis text.
        """
        symbol = symbol.upper()
        exchange = exchange.upper()
        if isinstance(prime_context, dict) and prime_context:
            try:
                parts: list[str] = []
                if isinstance(prime_context.get("screener_v3"), dict):
                    sc = prime_context["screener_v3"]
                    parts.append(
                        f"screener_v3=score:{sc.get('score')},dir:{sc.get('direction')},oi_bias:{sc.get('fut_oi_bias')},chg5m:{sc.get('chg_5m_pct')}%"
                    )
                if prime_context.get("futures_basis"):
                    parts.append(f"futures_basis={prime_context['futures_basis']}")
                elif prime_context.get("near_future") is not None:
                    parts.append(
                        f"futures_contracts={prime_context.get('futures_contracts')},near_future={prime_context['near_future']}"
                    )
                if prime_context.get("tbt_depth") or prime_context.get("l2_depth"):
                    parts.append(
                        f"depth={prime_context.get('tbt_depth') or prime_context.get('l2_depth')}"
                    )
                elif prime_context.get("depth_status"):
                    parts.append(
                        f"depth_status={prime_context['depth_status']},obi_50={prime_context.get('obi_50')},spread={prime_context.get('spread')}"
                    )
                if prime_context.get("cas_quote"):
                    parts.append(f"cas={prime_context['cas_quote']}")
                if parts:
                    self.user_hints.put(
                        f"[Prefetched Prime Context for {symbol}]: " + " | ".join(parts)
                    )
            except Exception as e_suppressed:
                logger.debug(f"[multi_agent] Non-fatal exception suppressed: {e_suppressed}")

        console.print()
        console.rule(
            f"[bold cyan]Multi-Agent Analysis: {exchange}:{symbol}[/bold cyan]",
            style="cyan",
        )

        # ── Phase 1: Analyst Team (Stage 1 — deterministic) ──
        from analysis.pipeline import run_analysis_pipeline

        t0 = time.time()
        ctx = run_analysis_pipeline(
            symbol,
            exchange,
            self.registry,
            parallel=self.parallel,
            progress_callback=self.progress_callback,
            fast_llm_provider=getattr(self, "fast_llm", None) or getattr(self, "llm", None),
        )
        reports = ctx.reports
        analyst_time = time.time() - t0

        if self.verbose:
            self._print_analyst_summary(reports, analyst_time)

        # Check if we have enough data to debate
        valid_reports = [r for r in reports if not r.error]
        if not valid_reports:
            console.print("[yellow]All analysts failed. Falling back to single-agent.[/yellow]")
            return self._fallback_single_agent(symbol, exchange)

        # Use scorecard from pipeline (already computed)
        scorecard = ctx.scorecard
        if self.verbose:
            console.print(f"\n[dim]{scorecard.summary()}[/dim]")

        # ── Risk Gate (#174) — pre-LLM hard limits (grounded in live context) ──
        risk_gate_context = ""
        try:
            from engine.risk_gate import compute_allowed_actions
            from engine.risk_gate_context import format_risk_gate_for_llm

            rg_ltp = float(getattr(ctx, "ltp", 0.0) or 0.0)
            if rg_ltp <= 0.0:
                for _rep in reports:
                    _rd = getattr(_rep, "data", None)
                    if isinstance(_rd, dict):
                        _cand = float(_rd.get("ltp") or _rd.get("close") or _rd.get("price") or 0.0)
                        if _cand > 0.0:
                            rg_ltp = _cand
                            break
            rg_prices = {symbol: rg_ltp} if rg_ltp > 0.0 else None

            rg_vix: float | None = None
            for _rep in reports:
                if getattr(_rep, "analyst", "") == "Risk Manager" and isinstance(
                    getattr(_rep, "data", None), dict
                ):
                    _rv = _rep.data.get("vix")
                    if _rv is not None and float(_rv) > 0:
                        rg_vix = float(_rv)
                    break

            rg_capital: float | None = None
            for _rep in reports:
                if getattr(_rep, "analyst", "") == "Risk Manager" and isinstance(
                    getattr(_rep, "data", None), dict
                ):
                    _rc = _rep.data.get("capital")
                    if _rc is not None and float(_rc) > 0:
                        rg_capital = float(_rc)
                    break

            sc_verdict = str(getattr(scorecard, "verdict", "") or "").upper()
            rg_dir = (
                "BEARISH"
                if "SELL" in sc_verdict
                else ("BULLISH" if "BUY" in sc_verdict else "BOTH")
            )

            allowed = compute_allowed_actions(
                symbol,
                exchange,
                capital=rg_capital,
                prices=rg_prices,
                vix=rg_vix,
                direction=rg_dir,  # type: ignore[arg-type]
            )
            risk_gate_context = format_risk_gate_for_llm(allowed)
            if self.verbose:
                gate_style = "red" if not allowed.allowed else "dim green"
                gate_label = "BLOCKED" if not allowed.allowed else "ALLOWED"
                console.print(f"\n[{gate_style}]  Risk Gate: {gate_label}[/{gate_style}]", end="")
                if allowed.flags:
                    console.print(f"[dim]  Flags: {', '.join(allowed.flags)}[/dim]", end="")
                console.print()

            if not allowed.allowed:
                # Short-circuit: skip debate + synthesis, return blocked message
                blocked_msg = (
                    f"[RISK GATE BLOCKED — {symbol}]\n\n"
                    f"{risk_gate_context}\n\n"
                    f"Analysis was aborted before LLM reasoning. "
                    f"No trade recommendation is available today for {symbol}.\n"
                    f"Reason: {allowed.block_reason}"
                )
                if self.progress_callback:
                    self.progress_callback({"type": "synthesis_text", "text": blocked_msg})
                return blocked_msg
        except Exception as exc:
            logger.error(
                f"[agent.multi_agent] Risk gate evaluation failed for {symbol}: {exc}",
                exc_info=True,
            )
            blocked_msg = (
                f"[RISK GATE BLOCKED — {symbol}]\n\n"
                f"Analysis was aborted: Risk gate evaluation failed with error: {exc}.\n"
                f"No trade recommendation is permitted when risk evaluation cannot complete."
            )
            if self.progress_callback:
                self.progress_callback({"type": "synthesis_text", "text": blocked_msg})
            return blocked_msg

        # ── CLI context prompt (#113) ─────────────────────────
        if getattr(self, "context_prompt_callback", None):
            try:
                _ctx = self.context_prompt_callback()
                if _ctx and _ctx.strip():
                    self.user_hints.put(_ctx.strip())
            except Exception as e_suppressed:
                logger.debug(f"[agent.multi_agent] Non-fatal exception suppressed: {e_suppressed}")

        # ── Phase 2: Bull/Bear Debate (or fast-path) ────────
        if self.progress_callback:
            self.progress_callback({"type": "phase", "phase": "debate"})

        t1 = time.time()

        if skip_debate or ctx.should_skip_debate:
            # Fast-path: skip 5 LLM debate calls for high throughput screening
            if self.verbose:
                console.print()
                console.print(
                    f"[dim]  ⚡ fast-path: agreement {scorecard.agreement:.0f}% "
                    f"— skipping debate ({scorecard.verdict})[/dim]"
                )
            debate = self._fast_path_debate(symbol, scorecard)
        else:
            if self.verbose:
                console.print()
                console.rule(
                    "[bold yellow]Researcher Team — Bull vs Bear Debate[/bold yellow]",
                    style="yellow",
                )
            debate = self._run_debate(symbol, exchange, reports, ctx.compact_signals)

        debate_time = time.time() - t1

        if self.verbose and not (skip_debate or ctx.should_skip_debate):
            self._print_debate(debate, debate_time)

        # ── Phase 2.5: Risk Debate ───────────────────────────
        risk_debate: Optional[RiskDebateResult] = None
        risk_debate_time = 0.0
        if self.risk_debate and scorecard.verdict != "HOLD":
            if self.verbose:
                console.print()
                console.rule(
                    "[bold magenta]Risk Team — Aggressive / Conservative / Neutral[/bold magenta]",
                    style="magenta",
                )
            t_risk = time.time()
            risk_debate = self._run_risk_debate(symbol, exchange, scorecard, debate, reports)
            risk_debate_time = time.time() - t_risk
            if self.verbose:
                console.print(f"[dim]Risk debate completed in {risk_debate_time:.1f}s[/dim]")

        # ── Drain user hints before synthesis (#113) ─────────
        hints = []
        _hints_q = getattr(self, "user_hints", None)
        if _hints_q is not None:
            while not _hints_q.empty():
                try:
                    hints.append(_hints_q.get_nowait())
                except _queue_mod.Empty:
                    break
        self._user_hint_text = "\n".join(hints) if hints else ""
        self._synthesis_started = True  # late hints go to follow-up

        if self._user_hint_text and self.progress_callback:
            self.progress_callback({"type": "hint_applied", "hint_text": self._user_hint_text})

        # ── Phase 3: Synthesis ───────────────────────────────
        if self.progress_callback:
            self.progress_callback({"type": "phase", "phase": "synthesis"})
        if self.verbose:
            console.print()
            console.rule("[bold green]Fund Manager — Final Synthesis[/bold green]", style="green")

        t2 = time.time()
        synthesis = self._run_synthesis(
            symbol,
            exchange,
            reports,
            debate,
            risk_debate,
            compact_signals=ctx.compact_signals,
            risk_gate_context=risk_gate_context,
        )
        synthesis_time = time.time() - t2

        # ── Phase 4: Store to Memory ─────────────────────────
        try:
            from engine.memory import trade_memory

            record = trade_memory.store_from_analysis(
                symbol=symbol,
                exchange=exchange,
                analyst_reports=reports,
                debate=debate,
                synthesis=synthesis,
            )
            if self.verbose:
                console.print(f"[dim]  Stored to trade memory (ID: {record.id})[/dim]")
        except Exception as e_suppressed:
            logger.debug(f"[agent.multi_agent] Non-fatal exception suppressed: {e_suppressed}")

        # ── Phase 5: Risk Management Team — 3 Perspectives ────
        self.last_trade_plans = {}
        try:
            from engine.trader import TraderAgent

            trader = TraderAgent()
            all_plans = trader.generate_all_plans(
                symbol=symbol,
                exchange=exchange,
                reports=reports,
                synthesis=synthesis,
            )
            self.last_trade_plans = all_plans
            if any(p for p in all_plans.values()):
                TraderAgent.print_all_plans(all_plans)
        except Exception as e_suppressed:
            logger.debug(f"[agent.multi_agent] Non-fatal exception suppressed: {e_suppressed}")

        # Print timing summary
        total = analyst_time + debate_time + risk_debate_time + synthesis_time
        risk_str = f", risk: {risk_debate_time:.1f}s" if risk_debate_time > 0 else ""
        console.print()
        console.print(
            f"[dim]Analysis complete in {total:.1f}s "
            f"(analysts: {analyst_time:.1f}s, debate: {debate_time:.1f}s"
            f"{risk_str}, synthesis: {synthesis_time:.1f}s)[/dim]"
        )
        console.rule(style="cyan")
        console.print()

        # Build full report for PDF/export (includes everything)
        full_report_parts = [
            f"MULTI-AGENT ANALYSIS: {exchange}:{symbol}",
            f"Date: {time.strftime('%d %b %Y, %I:%M %p')}",
            "",
            "=" * 60,
            "ANALYST REPORTS",
            "=" * 60,
        ]
        for r in reports:
            if not r.error:
                full_report_parts.append(r.summary_text())
                full_report_parts.append("")

        full_report_parts.append(f"\nSCORECARD: {scorecard.summary()}\n")

        full_report_parts.extend(
            [
                "=" * 60,
                "BULL/BEAR DEBATE",
                "=" * 60,
                "",
                "--- BULL CASE (Round 1) ---",
                debate.bull_argument,
                "",
                "--- BEAR CASE (Round 1) ---",
                debate.bear_argument,
                "",
            ]
        )
        if debate.bull_rebuttal:
            full_report_parts.extend(
                [
                    "--- BULL REBUTTAL (Round 2) ---",
                    debate.bull_rebuttal,
                    "",
                ]
            )
        if debate.bear_rebuttal:
            full_report_parts.extend(
                [
                    "--- BEAR REBUTTAL (Round 2) ---",
                    debate.bear_rebuttal,
                    "",
                ]
            )
        if debate.facilitator:
            full_report_parts.extend(
                [
                    "--- FACILITATOR SUMMARY ---",
                    debate.facilitator,
                    f"Debate Winner: {debate.winner}",
                    "",
                ]
            )

        full_report_parts.extend(
            [
                "=" * 60,
                "FUND MANAGER SYNTHESIS",
                "=" * 60,
                "",
                synthesis,
            ]
        )

        self.last_full_report = "\n".join(full_report_parts)
        return self.last_full_report

    # ── Phase 1: Analyst Team ────────────────────────────────

    def _run_analysts(self, symbol: str, exchange: str) -> list[AnalystReport]:
        """Run all analyst agents. Parallel by default."""

        os.environ["_CLI_BATCH_MODE"] = "1"

        if self.parallel:
            reports = self._run_analysts_parallel(symbol, exchange)
        else:
            reports = self._run_analysts_sequential(symbol, exchange)

        os.environ.pop("_CLI_BATCH_MODE", None)

        # Log analyst results to scratchpad (#168)
        try:
            from agent.scratchpad import get_scratchpad

            pad = get_scratchpad()
            if pad.symbol == symbol or not pad.symbol:
                for r in reports:
                    if not r.error:
                        summary = f"{r.verdict} conf={r.confidence}% score={r.score}"
                        kp = getattr(r, "key_points", [])
                        if kp:
                            summary += " | " + "; ".join(kp[:2])
                        pad.append(r.analyst, summary)
        except Exception as e_suppressed:
            logger.debug(f"[agent.multi_agent] Non-fatal exception suppressed: {e_suppressed}")

        return reports

    def _run_analysts_parallel(self, symbol: str, exchange: str) -> list[AnalystReport]:
        """Run analysts concurrently via ThreadPoolExecutor."""
        reports: list[AnalystReport] = []

        if self.verbose:
            console.print()
        executor = _get_debate_executor()
        futures = {executor.submit(a.analyze, symbol, exchange): a for a in self.analysts}
        for future in as_completed(futures):
            analyst = futures[future]
            try:
                report = future.result(timeout=30)
                reports.append(report)
                if self.verbose:
                    status = (
                        "[green]OK[/green]"
                        if not report.error
                        else f"[red]FAIL: {report.error[:50]}[/red]"
                    )
                    console.print(f"  [dim]{analyst.name:<15}[/dim] {status}")
                if self.progress_callback:
                    self.progress_callback(
                        {
                            "type": "analyst",
                            "name": analyst.name,
                            "verdict": report.verdict,
                            "confidence": report.confidence,
                            "score": getattr(report, "score", 0),
                            "key_points": getattr(report, "key_points", []),
                            "error": report.error,
                        }
                    )
            except Exception as e:
                reports.append(
                    AnalystReport(
                        analyst=analyst.name,
                        verdict="UNKNOWN",
                        confidence=0,
                        score=0,
                        error=str(e),
                    )
                )
                if self.verbose:
                    console.print(f"  [dim]{analyst.name:<15}[/dim] [red]FAIL: {e}[/red]")
                if self.progress_callback:
                    self.progress_callback(
                        {
                            "type": "analyst",
                            "name": analyst.name,
                            "verdict": "UNKNOWN",
                            "confidence": 0,
                            "score": 0,
                            "error": str(e),
                        }
                    )

        return reports

    def _run_analysts_sequential(self, symbol: str, exchange: str) -> list[AnalystReport]:
        """Run analysts one by one (for debugging or rate-limited envs)."""
        reports: list[AnalystReport] = []

        if self.verbose:
            console.print()
            console.print("[bold]Analyst Team[/bold] — running 5 analysts sequentially...")

        for analyst in self.analysts:
            try:
                report = analyst.analyze(symbol, exchange)
                reports.append(report)
                if self.verbose:
                    status = (
                        "[green]OK[/green]"
                        if not report.error
                        else f"[red]FAIL: {report.error[:50]}[/red]"
                    )
                    console.print(f"  [dim]{analyst.name:<15}[/dim] {status}")
            except Exception as e:
                reports.append(
                    AnalystReport(
                        analyst=analyst.name,
                        verdict="UNKNOWN",
                        confidence=0,
                        score=0,
                        error=str(e),
                    )
                )

        return reports

    def _print_analyst_summary(self, reports: list[AnalystReport], elapsed: float) -> None:
        """Display analyst results as a Rich table."""
        console.print()
        table = Table(
            title=f"Analyst Reports ({elapsed:.1f}s)",
            show_header=True,
            header_style="bold cyan",
            show_lines=True,
        )
        table.add_column("Analyst", style="bold", width=16)
        table.add_column("Verdict", width=10)
        table.add_column("Confidence", justify="right", width=12)
        table.add_column("Score", justify="right", width=8)
        table.add_column("Key Points", ratio=1)

        for r in reports:
            if r.error:
                table.add_row(
                    r.analyst,
                    "[red]ERROR[/red]",
                    "-",
                    "-",
                    f"[red]{r.error[:60]}[/red]",
                )
            else:
                verdict_style = {
                    "BULLISH": "green",
                    "BEARISH": "red",
                    "NEUTRAL": "yellow",
                }.get(r.verdict, "white")
                points_text = "\n".join(r.key_points[:4]) if r.key_points else "-"
                table.add_row(
                    r.analyst,
                    f"[{verdict_style}]{r.verdict}[/{verdict_style}]",
                    f"{r.confidence}%",
                    f"{r.score:+.0f}",
                    points_text,
                )

        console.print(table)

    def _safe_chat(
        self,
        prompt: str,
        fallback_text: str = "",
        timeout: float = 14.0,
        llm: Any = None,
        max_tokens: int | None = None,
    ) -> str:
        """Execute an LLM chat call with exception protection, hard thread timeout, and fallback."""
        target_llm = llm or self.llm
        if target_llm is None:
            return fallback_text

        def _do_chat():
            kwargs = {
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "enable_tools": False,
                "cache_mode": "off",
            }
            if max_tokens is not None:
                kwargs["max_tokens"] = max_tokens
            return target_llm.chat(**kwargs)

        try:
            from engine.llm_deadline import run_with_deadline_cooled

            res = run_with_deadline_cooled(_do_chat, timeout=timeout, label="multi-agent-chat")

            res_str = str(res or "").strip()
            if (
                res_str
                and not res_str.startswith("[Gemini error:")
                and not res_str.startswith("[ChatGPT")
                and not res_str.startswith("[Claude")
                and "resource_exhausted" not in res_str.lower()
            ):
                return res_str
            return fallback_text or res_str
        except Exception as exc:
            if self.verbose:
                console.print(f"[dim yellow]  ⚠ LLM call fallback ({exc})[/dim yellow]")
            return fallback_text

    def _build_deterministic_synthesis(
        self,
        symbol: str,
        exchange: str,
        reports: list[AnalystReport],
        winner: str = "NEUTRAL",
    ) -> str:
        """Construct an institutional quantitative synthesis with mathematically rigorous 2.0R / 3.5R levels."""
        scorecard = compute_scorecard(reports)
        ltp = 0.0
        tech_data: dict[str, Any] = {}
        for r in reports:
            if r.analyst == "Technical" and not r.error and isinstance(r.data, dict):
                ltp = float(r.data.get("ltp", 0.0) or r.data.get("close", 0.0) or 0.0)
                tech_data = r.data
                break

        # Fallback search for LTP across all reports
        if ltp <= 0.0:
            for r in reports:
                if not r.error and isinstance(r.data, dict):
                    cand = float(
                        r.data.get("ltp", 0.0)
                        or r.data.get("close", 0.0)
                        or r.data.get("price", 0.0)
                        or 0.0
                    )
                    if cand > 0:
                        ltp = cand
                        break

        raw_sup = tech_data.get("support")
        raw_res = tech_data.get("resistance")
        atr_val = float(tech_data.get("atr") or (ltp * 0.02 if ltp else 0.0))
        if atr_val <= 0.0 and ltp > 0:
            atr_val = ltp * 0.02

        sup = (
            float(raw_sup)
            if raw_sup is not None and float(raw_sup) > 0
            else (round(ltp - 1.5 * atr_val, 2) if ltp else 0.0)
        )
        res = (
            float(raw_res)
            if raw_res is not None and float(raw_res) > 0
            else (round(ltp + 1.5 * atr_val, 2) if ltp else 0.0)
        )

        v_label = scorecard.verdict
        confidence = int(scorecard.agreement)

        if v_label in ("STRONG_BUY", "BUY"):
            strategy = "SWING_DELIVERY (Positional Markup)"
            dec_winner = "BULL"
            # Risk & Stop loss calculation for Long
            if 0 < sup < ltp and (ltp - sup) >= (0.0035 * ltp):
                sl = sup
                risk = ltp - sl
            else:
                risk = max(ltp * 0.005, 1.2 * atr_val) if ltp else 1.0
                sl = round(ltp - risk, 2)

            risk = max(0.5, ltp - sl)
            sl = round(ltp - risk, 2)
            risk_pct = round((risk / ltp) * 100, 2) if ltp else 0.0

            tgt1 = round(ltp + (2.0 * risk), 2)
            tgt1_pct = round((2.0 * risk / ltp) * 100, 2) if ltp else 0.0
            tgt2 = round(ltp + (4.0 * risk), 2)
            tgt2_pct = round((4.0 * risk / ltp) * 100, 2) if ltp else 0.0
            runner = round(ltp + (6.0 * risk), 2)
            rr_str = "1:2.0 (T1) / 1:4.0 (T2) / 1:6.0+ (Runner)"
            pos_str = "Volatility Risk-Parity (1.5% capital risk budget)"

        elif v_label in ("STRONG_SELL", "SELL"):
            strategy = "HEDGE_OR_SHORT (Defined Risk)"
            dec_winner = "BEAR"
            # Risk & Stop loss calculation for Short (Stop Loss MUST be ABOVE Entry)
            if res > ltp and (res - ltp) >= (0.0035 * ltp):
                sl = res
                risk = sl - ltp
            else:
                risk = max(ltp * 0.005, 1.2 * atr_val) if ltp else 1.0
                sl = round(ltp + risk, 2)

            risk = max(0.5, sl - ltp)
            sl = round(ltp + risk, 2)
            risk_pct = round((risk / ltp) * 100, 2) if ltp else 0.0

            tgt1 = round(ltp - (2.0 * risk), 2)
            tgt1_pct = round((2.0 * risk / ltp) * 100, 2) if ltp else 0.0
            tgt2 = round(ltp - (4.0 * risk), 2)
            tgt2_pct = round((4.0 * risk / ltp) * 100, 2) if ltp else 0.0
            runner = round(ltp - (6.0 * risk), 2)
            rr_str = "1:2.0 (T1) / 1:4.0 (T2) / 1:6.0+ (Runner)"
            pos_str = "Defensive Sizing (0.5% - 1.0% capital allocation)"

        else:  # HOLD / NEUTRAL
            strategy = "RANGE_BOUND / STAND_DOWN"
            dec_winner = "NEUTRAL"
            sl_val = sup if (0 < sup < ltp) else round(ltp * 0.97, 2)
            res_val = res if (res > ltp) else round(ltp * 1.03, 2)
            sl = sl_val
            tgt1 = res_val
            tgt2 = round(res_val * 1.02, 2) if res_val else 0.0
            risk_pct = round(abs(ltp - sl_val) / ltp * 100, 2) if ltp else 0.0
            tgt1_pct = round(abs(res_val - ltp) / ltp * 100, 2) if ltp else 0.0
            rr_str = "Unfavorable / Rangebound"
            pos_str = "0 shares (Stand down until breakout confirmation)"

        final_winner = winner if winner in ("BULL", "BEAR") else dec_winner

        if v_label in ("STRONG_BUY", "BUY", "STRONG_SELL", "SELL"):
            trade_rec_block = [
                "TRADE RECOMMENDATION:",
                f"Strategy  : {strategy}",
                f"Entry     : ₹{ltp:,.2f}" if ltp else "Entry     : At Market",
                f"Stop-Loss : ₹{sl:,.2f} ({'-' if v_label in ('BUY', 'STRONG_BUY') else '+'}{risk_pct:.2f}%)"
                if ltp
                else f"Stop-Loss : ₹{sl:,.2f}",
                f"Target 1  : ₹{tgt1:,.2f} ({'+' if v_label in ('BUY', 'STRONG_BUY') else '-'}{tgt1_pct:.2f}% | 2.0R)"
                if ltp
                else f"Target 1  : ₹{tgt1:,.2f} (2.0R)",
                f"Target 2  : ₹{tgt2:,.2f} ({'+' if v_label in ('BUY', 'STRONG_BUY') else '-'}{tgt2_pct:.2f}% | 4.0R)"
                if ltp
                else f"Target 2  : ₹{tgt2:,.2f} (4.0R)",
                f"Runner    : ₹{runner:,.2f} (6.0R+)"
                if ltp
                else "Runner    : Trailing 20-EMA (6.0R+)",
                f"R:R Ratio : {rr_str}",
                f"Position  : {pos_str}",
            ]
        else:
            trade_rec_block = [
                "TRADE RECOMMENDATION:",
                f"Strategy  : {strategy}",
                f"Entry     : Await Breakout above ₹{res:,.2f} or Breakdown below ₹{sup:,.2f}",
                f"Stop-Loss : ₹{sl:,.2f} (Range Support)",
                f"Target 1  : ₹{tgt1:,.2f} (Range Resistance)",
                f"R:R Ratio : {rr_str}",
                f"Position  : {pos_str}",
            ]

        lines = [
            f"VERDICT: {v_label}",
            f"CONFIDENCE: {confidence}%",
            f"WINNER: {final_winner}",
            "",
        ]
        lines.extend(trade_rec_block)
        lines.extend(
            [
                "",
                "RATIONALE (3 bullets):",
                f"- Quantitative multi-factor score: {scorecard.total_score:+.1f} with {scorecard.agreement:.0f}% analyst consensus agreement.",
            ]
        )

        valid_pts = []
        for r in reports:
            if not r.error and r.key_points:
                valid_pts.append(f"- {r.analyst}: {r.verdict} — {r.key_points[0]}")
        if valid_pts:
            lines.extend(valid_pts[:2])
        else:
            lines.append(
                f"- Confluence of trend and momentum indicators confirms {v_label} posture."
            )
            lines.append(f"- Volatility regime calibrated with ATR at ₹{atr_val:,.2f}.")

        lines.extend(
            [
                "",
                "RISKS (2 bullets):",
                f"- Invalidation: Exit immediately if price closes beyond Stop-Loss level (₹{sl:,.2f}).",
                "- Volatility/Macro: Align position sizing with broader market regime and sector momentum.",
            ]
        )
        return "\n".join(lines)

    def _validate_and_calibrate_synthesis(
        self,
        text: str,
        symbol: str,
        exchange: str,
        reports: list[AnalystReport],
        winner: str = "NEUTRAL",
    ) -> str:
        """
        Validate synthesis text for mathematical accuracy, non-inverted stops, and valid R:R targets.
        If an LLM response is corrupt, inverted, or missing critical trade levels, re-calibrate
        or fall back to deterministic synthesis to prevent presenting hallucinated math.
        """
        if not text or not text.strip():
            return self._build_deterministic_synthesis(symbol, exchange, reports, winner)

        from agent.schema_parser import parse_synthesis_output

        parsed = parse_synthesis_output(text)

        # If verdict is completely missing or UNKNOWN, use deterministic synthesis
        if parsed.verdict not in ("STRONG_BUY", "BUY", "HOLD", "SELL", "STRONG_SELL"):
            return self._build_deterministic_synthesis(symbol, exchange, reports, winner)

        # Extract numeric LTP from reports for sanity comparison
        ltp = 0.0
        for r in reports:
            if r.analyst == "Technical" and not r.error and isinstance(r.data, dict):
                ltp = float(r.data.get("ltp", 0.0) or r.data.get("close", 0.0) or 0.0)
                break
        if ltp <= 0.0:
            for r in reports:
                if not r.error and isinstance(r.data, dict):
                    cand = float(
                        r.data.get("ltp", 0.0)
                        or r.data.get("close", 0.0)
                        or r.data.get("price", 0.0)
                        or 0.0
                    )
                    if cand > 0:
                        ltp = cand
                        break

        if ltp > 0:
            # Extract digits from stop_loss and target
            def _extract_num(val_str: str) -> float | None:
                if not val_str:
                    return None
                cleaned = re.sub(r"[^\d.]", "", val_str.split("(")[0])
                try:
                    return float(cleaned) if cleaned else None
                except ValueError:
                    return None

            sl_num = _extract_num(parsed.stop_loss)
            tgt_num = _extract_num(parsed.target)

            is_corrupt = False
            if parsed.verdict in ("BUY", "STRONG_BUY"):
                # For long: Stop loss must be < ltp, Target must be > ltp
                if sl_num is not None and sl_num >= ltp:
                    is_corrupt = True
                if tgt_num is not None and tgt_num <= ltp:
                    is_corrupt = True
                if sl_num is not None and tgt_num is not None:
                    risk = ltp - sl_num
                    if risk > 0 and (tgt_num - ltp) < (0.5 * risk):
                        is_corrupt = True
            elif parsed.verdict in ("SELL", "STRONG_SELL"):
                # For short: Stop loss must be > ltp, Target must be < ltp
                if sl_num is not None and sl_num <= ltp:
                    is_corrupt = True
                if tgt_num is not None and tgt_num >= ltp:
                    is_corrupt = True
                if sl_num is not None and tgt_num is not None:
                    risk = sl_num - ltp
                    if risk > 0 and (ltp - tgt_num) < (0.5 * risk):
                        is_corrupt = True

            if is_corrupt:
                # Corrupt LLM numbers detected — replace with deterministic synthesis
                return self._build_deterministic_synthesis(symbol, exchange, reports, winner)

        return text

    # ── Phase 2: Bull/Bear Debate ────────────────────────────

    def _fast_path_debate(self, symbol: str, scorecard: Any) -> DebateResult:
        """
        Return a synthetic DebateResult when analysts agree strongly (fast-path).

        Saves 5 LLM calls. The DebateResult carries a flag so _run_synthesis
        knows to use a compact prompt instead of a full debate prompt.
        """
        direction = "BULL" if scorecard.weighted_total >= 0 else "BEAR"
        summary = (
            f"Fast-path: {scorecard.verdict} signal with {scorecard.agreement:.0f}% analyst agreement "
            f"(weighted score: {scorecard.weighted_total:+.1f}). "
            f"Debate skipped — analysts strongly agree on direction."
        )
        return DebateResult(
            bull_argument=summary if direction == "BULL" else "",
            bear_argument=summary if direction == "BEAR" else "",
            bull_rebuttal="",
            bear_rebuttal="",
            facilitator=f"WINNER: {direction} — High analyst consensus ({scorecard.agreement:.0f}% agreement)",
            winner=direction,
            rounds=0,
        )

    def _run_debate(
        self,
        symbol: str,
        exchange: str,
        reports: list[AnalystReport],
        compact_signals: str | None = None,
    ) -> DebateResult:
        """
        Run multi-round bull/bear debate with facilitator.

        Round 1: Bull builds case → Bear counters (concurrent)
        Round 2: Bull rebuts bear's points → Bear rebuts bull's rebuttal (concurrent)
        Facilitator: Summarizes key agreements, disagreements, and picks a winner.

        Total: 5 LLM calls for debate (with timeout and fallback protection).
        """
        # Use compact Stage 1 signals if available — saves ~800 tokens per call
        if compact_signals:
            analyst_context = compact_signals
        else:
            analyst_context = "\n\n".join(r.summary_text() for r in reports if not r.error)

        scorecard = compute_scorecard(reports)
        bull_fallback = f"Bull Thesis: {symbol} maintains positive structure with quantitative score {scorecard.total_score:+.1f}."
        bear_fallback = (
            "Bear Counter: Downside risks include valuation multiples and macro headwinds."
        )

        # Emit immediate progress signal for UI responsiveness
        if self.progress_callback:
            self.progress_callback(
                {
                    "type": "debate_step",
                    "step": "starting",
                    "label": "Debate Started",
                    "text": f"⚔️ Bull & Bear researchers constructing parallel investment cases for {symbol}...",
                }
            )

        fast_llm = getattr(self, "fast_llm", None) or self.llm
        deep_llm = getattr(self, "llm", None)

        # ── Round 1: Opening arguments (Concurrent) ───────────────────────
        if self.verbose:
            console.print("\n[bold]Round 1[/bold]")
            console.print(
                "[green]Bull Researcher[/green] & [red]Bear Researcher[/red] building opening cases in parallel..."
            )

        bull_prompt = BULL_RESEARCHER_PROMPT.format(
            symbol=symbol,
            exchange=exchange,
            analyst_data=analyst_context,
        )
        bear_prompt = BEAR_RESEARCHER_OPENING_PROMPT.format(
            symbol=symbol,
            exchange=exchange,
            analyst_data=analyst_context,
        )

        def _run_bull_r1():
            res = self._safe_chat(
                bull_prompt, bull_fallback, timeout=12.0, llm=fast_llm, max_tokens=650
            )
            if self.progress_callback:
                self.progress_callback(
                    {
                        "type": "debate_step",
                        "step": "bull_r1",
                        "label": "Bull Researcher",
                        "text": res,
                    }
                )
            return res

        def _run_bear_r1():
            res = self._safe_chat(
                bear_prompt, bear_fallback, timeout=12.0, llm=fast_llm, max_tokens=650
            )
            if self.progress_callback:
                self.progress_callback(
                    {
                        "type": "debate_step",
                        "step": "bear_r1",
                        "label": "Bear Researcher",
                        "text": res,
                    }
                )
            return res

        _debate_exec = _get_debate_executor()
        f_bull = _debate_exec.submit(_run_bull_r1)
        f_bear = _debate_exec.submit(_run_bear_r1)
        done, not_done = wait([f_bull, f_bear], timeout=12.0)
        try:
            bull_argument = f_bull.result(timeout=0) if f_bull in done else bull_fallback
        except Exception:
            bull_argument = bull_fallback
        try:
            bear_argument = f_bear.result(timeout=0) if f_bear in done else bear_fallback
        except Exception:
            bear_argument = bear_fallback
        for fut in not_done:
            fut.cancel()

        # ── Round 2: Rebuttals (Concurrent) ───────────────────────────────
        if self.verbose:
            console.print("\n[bold]Round 2[/bold]")
            console.print(
                "[green]Bull Researcher[/green] & [red]Bear Researcher[/red] generating rebuttals in parallel..."
            )

        bull_rebuttal_prompt = BULL_REBUTTAL_PROMPT.format(
            symbol=symbol,
            exchange=exchange,
            analyst_data=analyst_context,
            bull_case=bull_argument,
            bear_case=bear_argument,
        )
        bear_rebuttal_prompt = BEAR_REBUTTAL_PROMPT.format(
            symbol=symbol,
            exchange=exchange,
            analyst_data=analyst_context,
            bear_case=bear_argument,
            bull_case=bull_argument,
        )

        bull_reb_fallback = (
            "Bull Rebuttal: Technical support levels and momentum metrics counter downside claims."
        )
        bear_reb_fallback = (
            "Bear Rebuttal: Maintain defensive invalidation stop to mitigate execution risk."
        )

        def _run_bull_r2():
            res = self._safe_chat(
                bull_rebuttal_prompt,
                bull_reb_fallback,
                timeout=12.0,
                llm=fast_llm,
                max_tokens=650,
            )
            if self.progress_callback:
                self.progress_callback(
                    {
                        "type": "debate_step",
                        "step": "bull_r2",
                        "label": "Bull Rebuttal",
                        "text": res,
                    }
                )
            return res

        def _run_bear_r2():
            res = self._safe_chat(
                bear_rebuttal_prompt,
                bear_reb_fallback,
                timeout=12.0,
                llm=fast_llm,
                max_tokens=650,
            )
            if self.progress_callback:
                self.progress_callback(
                    {
                        "type": "debate_step",
                        "step": "bear_r2",
                        "label": "Bear Rebuttal",
                        "text": res,
                    }
                )
            return res

        f_bull_reb = _debate_exec.submit(_run_bull_r2)
        f_bear_reb = _debate_exec.submit(_run_bear_r2)
        done_reb, not_done_reb = wait([f_bull_reb, f_bear_reb], timeout=12.0)
        try:
            bull_rebuttal = (
                f_bull_reb.result(timeout=0) if f_bull_reb in done_reb else bull_reb_fallback
            )
        except Exception:
            bull_rebuttal = bull_reb_fallback
        try:
            bear_rebuttal = (
                f_bear_reb.result(timeout=0) if f_bear_reb in done_reb else bear_reb_fallback
            )
        except Exception:
            bear_rebuttal = bear_reb_fallback
        for fut in not_done_reb:
            fut.cancel()

        # ── Facilitator: Summarize & pick winner ─────────────
        facilitator_prompt = FACILITATOR_PROMPT.format(
            symbol=symbol,
            exchange=exchange,
            bull_r1=bull_argument,
            bear_r1=bear_argument,
            bull_r2=bull_rebuttal,
            bear_r2=bear_rebuttal,
        )
        if self.verbose:
            console.print("\n[cyan]Facilitator[/cyan] summarizing debate...")

        fac_winner_hint = (
            "BULL"
            if scorecard.total_score >= 10
            else "BEAR"
            if scorecard.total_score <= -10
            else "NEUTRAL"
        )
        fac_fallback = f"FACILITATOR SUMMARY:\nWINNER: {fac_winner_hint}\nDebate concluded in favor of {fac_winner_hint} based on quantitative scorecard (+{scorecard.total_score:.1f})."

        facilitator_summary = self._safe_chat(
            facilitator_prompt,
            fac_fallback,
            timeout=14.0,
            llm=deep_llm,
            max_tokens=850,
        )
        if self.progress_callback:
            self.progress_callback(
                {
                    "type": "debate_step",
                    "step": "facilitator",
                    "label": "Facilitator",
                    "text": facilitator_summary,
                }
            )

        # Extract winner from facilitator (supports honest NEUTRAL / NO_TRADE)
        winner = ""
        for line in facilitator_summary.splitlines():
            upper_line = line.upper()
            if "WINNER:" in upper_line:
                if "NO_TRADE" in upper_line or "NO TRADE" in upper_line:
                    winner = "NO_TRADE"
                elif "NEUTRAL" in upper_line:
                    winner = "NEUTRAL"
                elif "BULL" in upper_line:
                    winner = "BULL"
                elif "BEAR" in upper_line:
                    winner = "BEAR"
                break

        if not winner:
            winner = fac_winner_hint

        return DebateResult(
            bull_argument=bull_argument,
            bear_argument=bear_argument,
            bull_rebuttal=bull_rebuttal,
            bear_rebuttal=bear_rebuttal,
            facilitator=facilitator_summary,
            winner=winner,
            rounds=2,
        )

    def _print_debate(self, debate: DebateResult, elapsed: float) -> None:
        """Display the bull/bear debate results."""
        console.print(f"\n[dim]Debate completed in {elapsed:.1f}s[/dim]")

    # ── Phase 2.5: Risk Debate ───────────────────────────────

    def _run_risk_debate(
        self,
        symbol: str,
        exchange: str,
        scorecard: AnalystScorecard,
        debate: DebateResult,
        reports: list[AnalystReport],
    ) -> RiskDebateResult:
        """
        Three-way risk debate: Aggressive / Conservative / Neutral.

        Each debater receives the scorecard + investment debate and argues
        for a different position-sizing and risk-management approach.
        A consensus note is derived from all three views.

        Total: 3 LLM calls (Aggressive & Conservative run concurrently via fast LLM).
        Only called when scorecard.verdict != HOLD.
        """
        # Build shared context for all three debaters
        risk_report = next((r for r in reports if r.analyst == "Risk Manager"), None)
        risk_params = ""
        if risk_report and not risk_report.error:
            risk_params = (
                f"Capital: {risk_report.data.get('capital', 'N/A')} | "
                f"Max risk/trade: {risk_report.data.get('max_risk_per_trade', 'N/A')} | "
                f"VIX: {risk_report.data.get('vix', 'N/A')}"
            )

        debate_summary = (
            f"Investment debate winner: {debate.winner}\nFacilitator summary: {debate.facilitator}"
        )
        scorecard_summary = scorecard.summary()

        shared_context = dict(
            symbol=symbol,
            exchange=exchange,
            scorecard=scorecard_summary,
            debate_summary=debate_summary,
            risk_params=risk_params,
        )

        # Aggressive & Conservative debaters in parallel
        if self.verbose:
            console.print(
                "[bold red]Aggressive[/bold red] & [bold blue]Conservative[/bold blue] debaters arguing perspectives in parallel..."
            )

        agg_prompt = AGGRESSIVE_DEBATER_PROMPT.format(**shared_context)
        cons_prompt = CONSERVATIVE_DEBATER_PROMPT.format(**shared_context)

        agg_fallback = "Aggressive View: Maximize position size with standard 2% capital risk."
        cons_fallback = (
            "Conservative View: Preserve capital with 1% risk budget and strict stop loss."
        )

        fast_llm = getattr(self, "fast_llm", None) or getattr(self, "llm", None)
        deep_llm = getattr(self, "llm", None)

        if getattr(self, "parallel", True):
            _risk_exec = _get_debate_executor()
            f_agg = _risk_exec.submit(
                self._safe_chat, agg_prompt, agg_fallback, 18.0, fast_llm, 550
            )
            f_cons = _risk_exec.submit(
                self._safe_chat, cons_prompt, cons_fallback, 18.0, fast_llm, 550
            )
            done_risk, not_done_risk = wait([f_agg, f_cons], timeout=18.0)
            try:
                aggressive_view = f_agg.result(timeout=0) if f_agg in done_risk else agg_fallback
            except Exception:
                aggressive_view = agg_fallback
            try:
                conservative_view = (
                    f_cons.result(timeout=0) if f_cons in done_risk else cons_fallback
                )
            except Exception:
                conservative_view = cons_fallback
            for fut in not_done_risk:
                fut.cancel()
        else:
            aggressive_view = self._safe_chat(
                agg_prompt, agg_fallback, 18.0, fast_llm, max_tokens=550
            )
            conservative_view = self._safe_chat(
                cons_prompt, cons_fallback, 18.0, fast_llm, max_tokens=550
            )

        # Neutral debater
        if self.verbose:
            console.print("\n[bold cyan]Neutral[/bold cyan] debater — calibrated middle path...")

        neutral_prompt = NEUTRAL_DEBATER_PROMPT.format(
            **shared_context,
            aggressive_view=aggressive_view,
            conservative_view=conservative_view,
        )
        neut_fallback = "Neutral View: Calibrated sizing at 1.5% capital risk budget."
        neutral_view = self._safe_chat(
            neutral_prompt, neut_fallback, 18.0, deep_llm, max_tokens=650
        )

        # Extract consensus sizing from neutral view (first line with % or ₹)
        consensus = neutral_view.splitlines()[0] if neutral_view else ""

        return RiskDebateResult(
            aggressive_view=aggressive_view,
            conservative_view=conservative_view,
            neutral_view=neutral_view,
            consensus=consensus,
        )

    # ── Phase 3: Synthesis ───────────────────────────────────

    def _run_synthesis(
        self,
        symbol: str,
        exchange: str,
        reports: list[AnalystReport],
        debate: DebateResult,
        risk_debate: Optional[RiskDebateResult] = None,
        compact_signals: str | None = None,
        risk_gate_context: str = "",
    ) -> str:
        """
        Final synthesis: weigh all analyst reports + debate arguments,
        produce a trade recommendation.

        compact_signals: pre-computed Stage 1 signal block.
        If provided, replaces verbose summary_text() (~80% token reduction).

        risk_gate_context: pre-computed hard constraints from risk gate (#174).
        If non-empty, injected into the prompt as non-negotiable limits.
        """
        # Use compact Stage 1 signals if available (Stage 2 — LLM only synthesizes)
        if compact_signals:
            analyst_context = compact_signals
        else:
            analyst_context = "\n\n".join(r.summary_text() for r in reports if not r.error)

        # Include risk data
        risk_report = next((r for r in reports if r.analyst == "Risk Manager"), None)
        risk_context = ""
        if risk_report and not risk_report.error:
            risk_context = (
                f"\nRisk Parameters:\n"
                f"  Capital: {risk_report.data.get('capital', 'N/A')}\n"
                f"  Max Risk/Trade: {risk_report.data.get('max_risk_per_trade', 'N/A')}\n"
                f"  VIX: {risk_report.data.get('vix', 'N/A')}\n"
            )

        # Memory: past analyses for this symbol (#169)
        memory_context = ""
        try:
            from engine.memory import trade_memory

            memory_context = trade_memory.get_context_for_symbol(symbol)

            # Also inject similar-conditions context using VIX from risk report
            vix_val: float | None = None
            if risk_report and not risk_report.error:
                try:
                    vix_val = float(risk_report.data.get("vix", 0) or 0) or None
                except (TypeError, ValueError):
                    vix_val = None
            conditions_context = trade_memory.get_context_for_conditions(vix=vix_val)
            if conditions_context and "No past trades" not in conditions_context:
                memory_context = memory_context + "\n\n" + conditions_context
        except Exception as e_suppressed:
            logger.debug(f"[agent.multi_agent] Non-fatal exception suppressed: {e_suppressed}")

        # Patterns: active India-specific patterns
        pattern_context = ""
        try:
            from engine.patterns import get_pattern_context

            pattern_context = get_pattern_context()
        except Exception as e_suppressed:
            logger.debug(f"[agent.multi_agent] Non-fatal exception suppressed: {e_suppressed}")

        # Build debate section with full multi-round context
        debate_text = (
            f"## Bull Case (Round 1)\n{debate.bull_argument}\n\n"
            f"## Bear Case (Round 1)\n{debate.bear_argument}\n\n"
        )
        if debate.bull_rebuttal:
            debate_text += f"## Bull Rebuttal (Round 2)\n{debate.bull_rebuttal}\n\n"
        if debate.bear_rebuttal:
            debate_text += f"## Bear Rebuttal (Round 2)\n{debate.bear_rebuttal}\n\n"
        if debate.facilitator:
            debate_text += f"## Facilitator Summary\n{debate.facilitator}\n\n"
            debate_text += f"Debate Winner: {debate.winner}\n"

        # Build risk debate section
        risk_debate_text = ""
        if risk_debate:
            risk_debate_text = (
                f"## Aggressive View\n{risk_debate.aggressive_view}\n\n"
                f"## Conservative View\n{risk_debate.conservative_view}\n\n"
                f"## Neutral Synthesis\n{risk_debate.neutral_view}"
            )

        # Inject user hints at the tail (#113) to preserve static prompt prefix caching
        _hint = getattr(self, "_user_hint_text", "")
        _hint_suffix = ""
        if _hint:
            _hint_suffix = (
                f"\n\n## USER CONTEXT — PRIORITIZE THIS\n"
                f'IMPORTANT USER REQUEST: The user specifically asked you to "{_hint}".\n'
                f"You MUST include a dedicated, prominent section addressing this request "
                f"in your synthesis. Do not bury it."
            )

        synthesis_prompt = (
            SYNTHESIS_PROMPT.format(
                symbol=symbol,
                exchange=exchange,
                analyst_data=analyst_context,
                debate_text=debate_text,
                risk_debate_text=risk_debate_text,
                risk_context=risk_context,
                memory_context=memory_context,
                pattern_context=pattern_context,
                risk_gate_context=risk_gate_context or "(No risk gate constraints computed)",
            )
            + _hint_suffix
        )

        if self.verbose:
            if _hint:
                console.print(f"\n[blue]◆ User context injected: {_hint}[/blue]")
            console.print("\nSynthesizing final verdict...")

        synth_fallback = self._build_deterministic_synthesis(
            symbol, exchange, reports, debate.winner
        )
        synthesis = self._safe_chat(synthesis_prompt, synth_fallback, timeout=14.0, max_tokens=1200)
        synthesis = self._validate_and_calibrate_synthesis(
            synthesis, symbol, exchange, reports, debate.winner
        )

        if self.progress_callback:
            self.progress_callback({"type": "synthesis_text", "text": synthesis})

        return synthesis

    # ── Fallback ─────────────────────────────────────────────

    def _fallback_single_agent(self, symbol: str, exchange: str) -> str:
        """If multi-agent fails, fall back to simple single-agent analysis."""
        from agent.prompts import ANALYZE_STOCK_PROMPT

        prompt = ANALYZE_STOCK_PROMPT.format(symbol=symbol)
        return self.llm.chat(
            messages=[{"role": "user", "content": prompt}],
            stream=True,
        )


# ── Debate & Synthesis Prompt Templates ──────────────────────
# Modular templates imported from agent.prompts for maintainability

from agent.prompts import (
    AGGRESSIVE_DEBATER_PROMPT,
    BEAR_REBUTTAL_PROMPT,
    BEAR_RESEARCHER_OPENING_PROMPT,
    BULL_REBUTTAL_PROMPT,
    BULL_RESEARCHER_PROMPT,
    CONSERVATIVE_DEBATER_PROMPT,
    FACILITATOR_PROMPT,
    NEUTRAL_DEBATER_PROMPT,
    NEWS_SENTIMENT_PROMPT,
    SYNTHESIS_PROMPT,
)
