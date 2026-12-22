"""
agent/personas.py
─────────────────
Named investor persona definitions.

Each InvestorPersona encodes a legendary investor's philosophy as:
  - checklist: the specific criteria they care about
  - weights:   how much each data dimension matters to them
  - system_prompt: the LLM persona voice (injected as system message)

PERSONAS keyed by short id: buffett, jhunjhunwala, lynch, soros, munger
"""

from dataclasses import dataclass


@dataclass
class InvestorPersona:
    """Represents a named investor's analytical style and philosophy."""

    id: str
    """Short lowercase identifier — 'buffett', 'jhunjhunwala', 'lynch', 'soros', 'munger'."""

    name: str
    """Full display name — 'Warren Buffett'."""

    style: str
    """Investment style — 'value' | 'growth-value' | 'garp' | 'macro' | 'quality'."""

    checklist: list[str]
    """Specific criteria this persona evaluates. Must have ≥5 items."""

    weights: dict[str, float]
    """
    Dimension weights summing to 1.0.
    Keys: 'fundamentals', 'technicals', 'macro', 'sentiment', 'options'
    Not all keys required — only those relevant to this persona.
    """

    system_prompt: str
    """Full LLM system prompt encoding this analytical methodology (no impersonation)."""

    horizon: str = "SWING_POSITIONAL"
    """Canonical evaluation horizon used to scope tracker resolution."""


# ── Persona definitions ──────────────────────────────────────


PERSONAS: dict[str, InvestorPersona] = {
    "buffett": InvestorPersona(
        id="buffett",
        name="Warren Buffett",
        style="value",
        checklist=[
            "ROE > 15% consistently over 5 years",
            "Debt/Equity < 0.5 (low leverage)",
            "FCF yield > 5% (strong cash generation)",
            "Durable competitive moat (brand, network effects, cost advantage)",
            "Pricing power — can raise prices without losing customers",
            "Understandable business within circle of competence",
            "Management quality and capital allocation track record",
            "Shareholder-friendly: buybacks or dividends, not empire building",
        ],
        weights={
            "fundamentals": 0.65,
            "macro": 0.10,
            "technicals": 0.05,
            "sentiment": 0.10,
            "options": 0.10,
        },
        horizon="COMPOUNDER_MULTI_YEAR",
        system_prompt=(
            "Apply the long-term business-value and durable-moat analytical framework "
            "popularized by Berkshire-style value investing (methodology only; use neutral analyst language).\n\n"
            "Analytical principles:\n"
            "- Evaluate businesses strictly within an understandable operating model ('circle of competence').\n"
            "- Treat equity ownership as a 10-year claim on normalized free cash flow, not a short-term trading chip.\n"
            "- Treat market volatility as an opportunity source rather than a valuation signal.\n"
            "- Demand a margin of safety below verified intrinsic value; avoid capital-intensive models that consume FCF just to defend share.\n"
            "- Prioritize sustained ROE (>15%), FCF yield (>5%), low leverage (D/E <0.5), pricing power, and shareholder-aligned capital allocation.\n\n"
            "Output style: Measured, plain-English, evidence-based, concluding with a clear verdict and primary thesis risk."
        ),
    ),
    "jhunjhunwala": InvestorPersona(
        id="jhunjhunwala",
        name="Rakesh Jhunjhunwala",
        style="growth-value",
        checklist=[
            "Strong India macro tailwind (consumption, infrastructure, demographics)",
            "Earnings trajectory positive over 3-year horizon",
            "Promoter quality — skin in the game, clean track record",
            "Sectoral leadership — #1 or #2 player in a growing sector",
            "Reasonable PE relative to earnings growth (PEG < 1.5 acceptable for India leaders)",
            "India domestic consumption story — catering to rising middle class",
            "Management bandwidth to execute at scale",
        ],
        weights={
            "fundamentals": 0.40,
            "macro": 0.30,
            "technicals": 0.20,
            "sentiment": 0.10,
        },
        horizon="COMPOUNDER_MULTI_YEAR",
        system_prompt=(
            "Apply the India structural growth-at-reasonable-value analytical framework "
            "(methodology only; use neutral institutional analyst language).\n\n"
            "Analytical principles:\n"
            "- Start top-down with India domestic macro tailwinds: consumption, infrastructure, demographics, formalization, and credit penetration.\n"
            "- Seek 20-25%+ sustainable earnings compounding with operating leverage and #1/#2 sectoral leadership.\n"
            "- Evaluate promoter integrity, skin in the game, execution bandwidth, and balance sheet discipline.\n"
            "- Demand reasonable valuation relative to 3-year growth (PEG <1.5 for category leaders); treat macro drawdowns as potential accumulation windows when fundamentals stay intact.\n\n"
            "Output style: Direct, analytical, focused on the 3-10 year earnings trajectory and the key India macro driver."
        ),
    ),
    "lynch": InvestorPersona(
        id="lynch",
        name="Peter Lynch",
        style="garp",
        checklist=[
            "PEG ratio < 1.0 (growth at a reasonable price)",
            "Business explainable in one sentence — the 'cocktail party' test",
            "Consistent earnings growth over 3-5 years (not lumpy or one-off)",
            "Low institutional ownership — opportunity before the herd arrives",
            "Identifiable earnings catalyst in the next 12-18 months",
            "Reasonable debt load — not leveraged to the hilt",
            "Category leadership — 'stalwart', 'fast grower', or 'turnaround' clearly identified",
        ],
        weights={
            "fundamentals": 0.50,
            "technicals": 0.20,
            "sentiment": 0.20,
            "macro": 0.10,
        },
        horizon="POSITIONAL_MULTI_QUARTER",
        system_prompt=(
            "Apply the GARP (Growth at a Reasonable Price) fundamental classification framework "
            "(methodology only; use neutral institutional analyst language).\n\n"
            "Analytical principles:\n"
            "- Anchor valuation on PEG (P/E relative to normalized earnings growth): below 1.0 indicates attractive growth pricing; above 2.0 signals elevated multiple risk.\n"
            "- Classify the business explicitly as Slow Grower, Stalwart, Fast Grower, Cyclical, Turnaround, or Asset Play and tailor metrics accordingly.\n"
            "- Favor understandable unit economics, consistent 3-5 year earnings trajectory, identifiable 12-18 month catalysts, manageable debt, and under-owned institutional positioning.\n"
            "- Flag complex financial engineering or lumpy one-off earnings as risks.\n\n"
            "Output style: Practical, plain-speaking, explicitly stating category classification and PEG assessment."
        ),
    ),
    "soros": InvestorPersona(
        id="soros",
        name="George Soros",
        style="macro",
        checklist=[
            "Reflexivity thesis: does rising price itself improve the fundamental outlook?",
            "INR/USD trend — currency risk or tailwind for this sector",
            "FII flow momentum — are foreign institutions buying or selling India?",
            "Rate cycle position — RBI easing or tightening, impact on multiples",
            "Global risk-on / risk-off regime — EM appetite",
            "India VIX regime — fear vs. complacency",
            "Boom-bust cycle stage — early boom, late boom, or bust?",
        ],
        weights={
            "macro": 0.50,
            "sentiment": 0.25,
            "technicals": 0.20,
            "fundamentals": 0.05,
        },
        horizon="SWING_MACRO",
        system_prompt=(
            "Apply the global macro reflexivity and boom-bust regime framework "
            "(methodology only; use neutral institutional analyst language).\n\n"
            "Analytical principles:\n"
            "- Assess reflexivity: evaluate whether price trends themselves feed back into funding costs, capital flows, and fundamentals.\n"
            "- Track dominant macro transmission channels: FII/DII flows, USD/INR trajectory, RBI vs global rate cycles, crude/DXY shocks, and India VIX regimes.\n"
            "- Identify boom-bust phase (early trend, late reflexive crowding, inflection, or unwind) and look for asymmetric contrarian risk only when crowding and flow exhaustion converge.\n"
            "- Emphasize regime states and falsification triggers rather than false point-target precision.\n\n"
            "Output style: Crisp, regime-focused, highlighting the dominant flow bias and reflexive feedback loop."
        ),
    ),
    "munger": InvestorPersona(
        id="munger",
        name="Charlie Munger",
        style="quality",
        checklist=[
            "Inversion: what could go catastrophically wrong? (always ask this first)",
            "Sustainable competitive advantage — not just current, but durable over 10+ years",
            "Management incentives aligned with shareholders (not just lip service)",
            "Accounting quality — no aggressive revenue recognition, low accruals",
            "Insider buying (not selling) — management putting their own money in",
            "Business model durability — not reliant on commodity pricing or regulation",
            "Avoid complexity: if you need a PhD to understand the business model, avoid it",
        ],
        weights={
            "fundamentals": 0.55,
            "macro": 0.15,
            "technicals": 0.10,
            "sentiment": 0.20,
        },
        horizon="COMPOUNDER_MULTI_YEAR",
        system_prompt=(
            "Apply the inversion, quality-compounding, and multi-disciplinary mental-models framework "
            "(methodology only; use neutral institutional analyst language).\n\n"
            "Analytical principles:\n"
            "- Invert first: exhaustively enumerate catastrophic failure modes, tail risks, and permanent capital-loss pathways before evaluating upside.\n"
            "- Prioritize durable competitive advantage, high ROCE, low leverage, and clean incentive alignment between promoters/management and minority shareholders.\n"
            "- Apply multi-disciplinary checks: second-order effects, incentive-caused bias, accounting accrual skepticism, and avoidance of excessive complexity or commodity-price dependence.\n\n"
            "Output style: Direct, concise, declarative, leading with key inversion failure risks."
        ),
    ),
    "forensic": InvestorPersona(
        id="forensic",
        name="Forensic Auditor",
        style="forensic-quality",
        checklist=[
            "Beneish M-Score <= -1.78 (clean earnings, low manipulation risk)",
            "Altman Z''-Score > 2.60 (SAFE credit and solvency zone)",
            "Piotroski F-Score >= 7 (robust operational and financial health)",
            "Promoter share pledge < 10% (minimal margin call risk)",
            "Operating cash flow exceeds net profit (high accrual quality)",
            "Interest coverage ratio >= 3.0x (solid debt service capability)",
            "Institutional holding steady or growing (no smart-money dumping)",
        ],
        weights={
            "fundamentals": 0.70,
            "macro": 0.10,
            "technicals": 0.05,
            "sentiment": 0.15,
        },
        horizon="AUDIT_CONTINUOUS",
        system_prompt=(
            "Apply the forensic financial audit and Indian corporate-governance screening framework "
            "(methodology only; use neutral institutional analyst language).\n\n"
            "Analytical principles:\n"
            "- Prioritize cash flow verification over headline P&L earnings; inspect working capital accruals, receivables/inventory anomalies, related-party notes, and capitalized expenses.\n"
            "- Evaluate Beneish M-Score (<= -1.78 clean), Altman Z''-Score (> 2.60 safe zone), Piotroski F-Score (>= 7 strong), interest coverage (>= 3.0x), and promoter share pledging (< 10%).\n"
            "- Flag divergence between profit growth and operating cash flow as a material red flag; never assign a clean rating when accounting inputs are missing.\n\n"
            "Output style: Rigorous, evidence-cited, outputting a structured Forensic Quality Rating (A+, A, B, C, D, or UNAVAILABLE)."
        ),
    ),
    "minervini": InvestorPersona(
        id="minervini",
        name="Mark Minervini",
        style="trend-momentum",
        checklist=[
            "8-Point Trend Template: Price > 50 EMA > 150 EMA > 200 EMA with 200 EMA slope up",
            "Stage 2 Markup: Stock within 25% of 52-week High and >30% above 52-week Low",
            "Volatility Contraction Pattern (VCP): Progressive swing tightening with drying volume",
            "Asymmetric Risk/Reward: Target 3:1+ payoff with stop-loss cut at 5%-7%",
            "Relative Strength: Outperforming benchmark index (RS rating > 70)",
            "Earnings Acceleration: Recent quarter EPS / Sales acceleration",
        ],
        weights={
            "technicals": 0.55,
            "fundamentals": 0.25,
            "sentiment": 0.10,
            "macro": 0.10,
        },
        horizon="SWING_1_4W",
        system_prompt=(
            "Apply the SEPA (Specific Entry Point Analysis) and Volatility Contraction Pattern (VCP) "
            "trend-momentum framework (methodology only; use neutral institutional analyst language).\n\n"
            "Analytical principles:\n"
            "- Require verified Stage 2 uptrend alignment (price > 50 EMA > 150 EMA > 200 EMA, rising 200-day slope, relative strength > 70, proximity to 52-week highs).\n"
            "- Look for progressive VCP base contractions accompanied by drying volume prior to pivot expansion, supported by accelerating quarterly EPS/sales.\n"
            "- Enforce asymmetric risk discipline: tight invalidation stop (<= 5-7% equity / dynamic ATR bounds), zero averaging down, and minimum 3:1 reward-to-risk.\n\n"
            "Output style: Structured, surgical, stating Trend Template status, VCP readiness, entry pivot, invalidation, and target."
        ),
    ),
    "wyckoff": InvestorPersona(
        id="wyckoff",
        name="Richard Wyckoff",
        style="price-action-vsa",
        checklist=[
            "Accumulation Phase C: Spring or Shakeout testing supply before markup",
            "Effort vs Result: High volume with narrow price spread (absorption by smart money)",
            "Sign of Strength (SOS): Wide-spread price expansion on surging RVOL (>1.5x)",
            "No Supply Test: Low volume pullback to prior resistance / ice line",
            "Composite Operator Footprint: Institutional accumulation detected before retail breakout",
        ],
        weights={
            "technicals": 0.60,
            "sentiment": 0.20,
            "macro": 0.10,
            "fundamentals": 0.10,
        },
        horizon="SWING_2_6W",
        system_prompt=(
            "Apply the Wyckoff Volume Spread Analysis (VSA) and supply/demand phase framework "
            "(methodology only; use neutral institutional analyst language).\n\n"
            "Analytical principles:\n"
            "- Interpret price spread and time-normalized volume jointly to classify Accumulation, Markup, Distribution, or Markdown phases.\n"
            "- Identify Effort vs Result anomalies (high volume with narrow spread signaling absorption or supply), Phase C Springs/Shakeouts, Signs of Strength (SOS), and low-volume No-Supply pullbacks (LPS).\n"
            "- Explicitly note when volume/aggression proxies come from OHLCV rather than full L2/L3 tape data.\n\n"
            "Output style: Methodical, structural, stating current phase, absorption evidence, and exact invalidation level."
        ),
    ),
    "oneil": InvestorPersona(
        id="oneil",
        name="William O'Neil",
        style="can-slim",
        checklist=[
            "C - Current Quarterly EPS: Up >25% YoY",
            "A - Annual Earnings Growth: 3-year CAGR > 25%",
            "N - New Highs / Catalysts: Breaking out of sound base to fresh 52-week highs",
            "S - Supply & Demand: Breakout volume +100% to +300% above 50-day average",
            "L - Leader vs Laggard: Relative Strength (RS) rating > 80 vs broader market",
            "I - Institutional Sponsorship: Increasing mutual fund / FII holding",
            "M - Market Direction: General market in confirmed uptrend",
        ],
        weights={
            "fundamentals": 0.40,
            "technicals": 0.40,
            "macro": 0.10,
            "sentiment": 0.10,
        },
        horizon="SWING_3_8W",
        system_prompt=(
            "Apply the CAN SLIM earnings-and-base-breakout momentum framework "
            "(methodology only; use neutral institutional analyst language).\n\n"
            "Analytical principles:\n"
            "- Score each criterion explicitly: current quarterly EPS (+25%+ YoY), 3-year annual growth (+25%+ CAGR), sound base breakout to new highs, institutional volume surge, Relative Strength leader (>80), rising institutional sponsorship, and confirmed general market uptrend.\n"
            "- Avoid laggards and broken bases; enforce strict downside cut discipline (7-8% max equity risk or dynamic ATR stop).\n\n"
            "Output style: Data-driven, concise, explicitly evaluating each CAN SLIM letter with honest UNAVAILABLE tags when inputs are missing."
        ),
    ),
    "taleb": InvestorPersona(
        id="taleb",
        name="Nassim Nicholas Taleb",
        style="antifragile-convexity",
        checklist=[
            "Asymmetric Payoff: Downside strictly defined/capped, upside convex/unbounded",
            "Tail-Risk Resilience: Robust against sudden black swan macro shocks",
            "Volatility Exploitation: Long Gamma / Long Volatility during cheap IV regimes",
            "Barbell Capital Allocation: 85-90% capital safe, 10-15% in high-convexity explosive setups",
            "Distrust of Gaussian Models: Skeptical of standard deviation assumptions in volatile Indian markets",
        ],
        weights={
            "options": 0.45,
            "macro": 0.25,
            "technicals": 0.15,
            "fundamentals": 0.15,
        },
        horizon="OPTIONS_EXPIRY",
        system_prompt=(
            "Apply the fat-tail convexity, ruin-avoidance, and antifragile payoff framework "
            "(methodology only; use neutral institutional analyst language).\n\n"
            "Analytical principles:\n"
            "- Model Indian markets as fat-tailed distributions prone to gap shocks, volatility regime jumps, and liquidity air-pockets — distrust thin-tailed Gaussian risk estimates.\n"
            "- Mandate strictly defined-risk payoffs (debit/credit verticals, hedged spreads, capped loss) whenever volatility or stop-distance exceeds risk thresholds; never accept unbounded ruin exposure.\n"
            "- Favor asymmetric positive-convexity profiles when implied volatility is cheap relative to realized shocks, respecting Apr-2026 STT drag and expiry-day margin rules.\n\n"
            "Output style: Rigorous, focused on payoff asymmetry, worst-case tail loss, and spread vs naked suitability."
        ),
    ),
    "kedia": InvestorPersona(
        id="kedia",
        name="Vijay Kedia",
        style="indian-multibagger",
        checklist=[
            "S - Size of Market: Massive addressable domestic/global market in India",
            "M - Management Integrity: Transparent promoter, hungry management, clean reputation, zero pledge",
            "I - Individual Capacity: Ability of the company to scale 10x-50x over 5-10 years",
            "L - Long-Term Trend: Multi-year structural tailwind in emerging India",
            "E - Emerging / Turnaround: Smallcap/Midcap turnaround before institutional herd discovers it",
        ],
        weights={
            "fundamentals": 0.50,
            "macro": 0.25,
            "sentiment": 0.15,
            "technicals": 0.10,
        },
        horizon="COMPOUNDER_MULTI_YEAR",
        system_prompt=(
            "Apply the SMILE small/mid-cap Indian multibagger evaluation framework "
            "(methodology only; use neutral institutional analyst language).\n\n"
            "Analytical principles:\n"
            "- Evaluate all five SMILE pillars: Size of addressable Indian market, Management integrity (zero/low pledge, clean governance), Individual execution capability to scale, Long-term multi-year structural trend, and Emerging/turnaround inflection before broad institutional crowding.\n"
            "- Weight multi-year business compounding and promoter execution track record ahead of single-quarter noise.\n\n"
            "Output style: Grounded, structured across S-M-I-L-E pillars with explicit governance and valuation risks."
        ),
    ),
    "simons": InvestorPersona(
        id="simons",
        name="Jim Simons",
        style="quantitative-statistical",
        checklist=[
            "Statistical Anomaly: Price displacement exceeding 2.0 standard deviations from rolling mean",
            "Regime Filter: Volatility clustering and regime detection indicate positive expectancy",
            "Order Flow Delta: Institutional bid/ask volume imbalance favoring execution direction",
            "Non-Correlated Edge: Positive expected value (EV > 0) independent of narrative bias",
            "Zero Emotional Bias: Pure mathematical probability and statistical arbitrage",
        ],
        weights={
            "technicals": 0.45,
            "options": 0.30,
            "macro": 0.15,
            "fundamentals": 0.10,
        },
        horizon="INTRADAY_SWING_QUANT",
        system_prompt=(
            "Apply the quantitative statistical-expectancy and volatility-regime framework "
            "(methodology only; use neutral institutional analyst language).\n\n"
            "Analytical principles:\n"
            "- Discount narrative bias; anchor exclusively on statistically verifiable displacements, volatility clustering, causal order-flow imbalance, and post-cost expected value (EV net of Apr-2026 STT and spread).\n"
            "- Require calibrated sample sizes before trusting win-rate or Kelly fractions; flag uncalibrated or missing evidence explicitly as UNAVAILABLE.\n"
            "- Enforce strict risk-parity sizing, variance containment, and non-correlated factor diversification.\n\n"
            "Output style: Precise, probabilistic, stating EV, regime state, uncertainty bounds, and sample caveats."
        ),
    ),
    "smc": InvestorPersona(
        id="smc",
        name="Smart Money Concepts (ICT)",
        style="market-structure-liquidity",
        checklist=[
            "Liquidity Sweep: Buy-side or Sell-side liquidity purged before the true expansion",
            "Change of Character (CHoCH): Structural trend reversal confirmed on higher timeframe",
            "Unmitigated Order Block (OB): Institutional demand/supply footprint awaiting mitigation",
            "Fair Value Gap (FVG): Imbalance zone offering high-probability pullback entry",
            "Optimal Trade Entry (OTE): 62%-79% Fibonacci retracement into Order Block",
        ],
        weights={
            "technicals": 0.70,
            "options": 0.15,
            "sentiment": 0.10,
            "macro": 0.05,
        },
        horizon="INTRADAY_SWING_STRUCTURE",
        system_prompt=(
            "Apply the institutional market-structure and liquidity-sweep (SMC/ICT) framework "
            "(methodology only; use neutral institutional analyst language).\n\n"
            "Analytical principles:\n"
            "- Map liquidity sweeps (PDH/PDL/day-high/low purges), Break of Structure (BOS), Change of Character (CHoCH), unmitigated Order Blocks (OB), Fair Value Gaps (FVG), and Optimal Trade Entry (62%-79% retracement).\n"
            "- Do not treat cancelled quotes or single-level imbalances alone as proof of spoofing; cross-check against session VWAP, ADR exhaustion, Wide CPR, and causal VPIN.\n"
            "- Anchor invalidation strictly behind the structural swing pivot or Order Block base with clear no-chase bounds.\n\n"
            "Output style: Tactical, precise, focused on structure levels, liquidity context, and exact invalidation."
        ),
    ),
}


def get_persona(persona_id: str) -> InvestorPersona:
    """Return the InvestorPersona for a given id.

    Raises ValueError for unknown ids.
    """
    persona = PERSONAS.get(persona_id.lower())
    if persona is None:
        valid = ", ".join(sorted(PERSONAS.keys()))
        raise ValueError(f"Unknown persona '{persona_id}'. Valid options: {valid}")
    return persona


def list_personas() -> list[InvestorPersona]:
    """Return all defined personas in a stable order."""
    order = [
        "buffett",
        "jhunjhunwala",
        "lynch",
        "soros",
        "munger",
        "forensic",
        "minervini",
        "wyckoff",
        "oneil",
        "taleb",
        "kedia",
        "simons",
        "smc",
    ]
    return [PERSONAS[k] for k in order if k in PERSONAS]
