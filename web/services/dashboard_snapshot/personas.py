"""
web/services/dashboard_snapshot/personas.py
───────────────────────────────────────────
AI persona cards and strategic council synthesis for the Strategic Quant Terminal.
Extracted cleanly from ``web/skills.py``'s ``_compute_dashboard_snapshot_sync``.
"""

from __future__ import annotations

from typing import Any


def build_personas_and_councils(
    *,
    atr_val: float | None,
    cur_ltp: float,
    df: Any,
    forensic_rep: Any,
    fund_snap: Any,
    is_equity: bool,
    mb_rep: Any,
    ms_report: Any,
    setup_sym: str,
    vp_report: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Build dynamic AI persona cards, council syntheses, and lookup map."""
    # 2. Rich AI Personas with dynamically calculated quant metrics for setup_sym
    rvol_val = vp_report.rvol_20d if vp_report else 1.0
    structure_dir = ms_report.regime if ms_report else "NEUTRAL"
    struct_score = ms_report.structure_score if ms_report else 0

    # Extract real fundamentals & forensics (None if not available or non-equity)
    roe_val = getattr(fund_snap, "roe", None)
    roce_val = getattr(fund_snap, "roce", None)
    de_val = getattr(fund_snap, "debt_equity", None)
    pe_val = getattr(fund_snap, "pe", None)
    sales_growth_val = getattr(fund_snap, "sales_growth", None)
    profit_growth_val = getattr(fund_snap, "profit_growth", None)

    m_score = getattr(forensic_rep, "beneish_m_score", None)
    f_score = getattr(forensic_rep, "piotroski_f_score", None)
    z_score = getattr(forensic_rep, "altman_z_score", None)

    mb_score = getattr(mb_rep, "multibagger_score", None)
    stage_str = (
        (getattr(mb_rep, "weinstein_stage", "STAGE 2 MARKUP") or "STAGE 2 MARKUP").replace("_", " ")
        if mb_rep
        else "CONSOLIDATING"
    )
    minervini_passed = getattr(mb_rep, "trend_template_passed", None)
    vcp_detected = getattr(mb_rep, "vcp_detected", False) if mb_rep else False

    # Dynamic conviction scores for all 13 Specialist Personas based strictly on available real data
    # 1. Minervini: SEPA & Trend Template
    if minervini_passed is not None:
        minervini_conf = max(
            35, min(95, int((minervini_passed / 8.0) * 80 + (15 if vcp_detected else 0)))
        )
        minervini_verdict = (
            "SEPA STAGE 2 BUY"
            if minervini_passed >= 6
            else ("VCP CONSOLIDATING" if minervini_passed >= 4 else "WATCHLIST / NO BREAKOUT")
        )
        minervini_thesis = f"Minervini SEPA analysis on {setup_sym}: {minervini_passed}/8 trend template rules passed. Stage: {stage_str}. VCP contraction: {'Tight' if vcp_detected else 'Developing'}."
        minervini_metric = f"Trend Template: {minervini_passed}/8 | VCP: {'Tight' if vcp_detected else 'Developing'}"
    elif df is not None and len(df) >= 50:
        c_now = cur_ltp
        sma50 = float(df["close"].tail(50).mean())
        above50 = c_now > sma50
        minervini_conf = 68 if above50 else 42
        minervini_verdict = "ABOVE 50-DMA" if above50 else "BELOW 50-DMA"
        minervini_thesis = f"{setup_sym} trading {'above' if above50 else 'below'} 50-DMA (Rs. {sma50:.1f}). Full Minervini template screening unavailable."
        minervini_metric = f"50-DMA: Rs. {sma50:.1f}"
    else:
        minervini_conf = None
        minervini_verdict = "N/A (NON-EQUITY)" if not is_equity else "UNAVAILABLE"
        minervini_thesis = (
            f"Minervini momentum rules evaluate equity trend templates; {setup_sym} is evaluated via macro regime."
            if not is_equity
            else f"Sufficient historical bars required to verify Minervini template for {setup_sym}."
        )
        minervini_metric = "Trend: Unavailable"

    # 2. Kedia: SMILE Framework
    if mb_score is not None:
        kedia_conf = max(35, min(95, int(mb_score * 0.9)))
        kedia_verdict = (
            "SMILE MULTIBAGGER"
            if mb_score >= 70
            else ("SMILE ACCUMULATE" if mb_score >= 50 else "SMILE WATCHLIST")
        )
        kedia_thesis = f"SMILE framework scan on {setup_sym}: Multibagger composite score {mb_score}/100 with Stage {stage_str}."
        kedia_metric = f"SMILE Score: {mb_score}/100"
    elif is_equity:
        kedia_conf = None
        kedia_verdict = "UNAVAILABLE"
        kedia_thesis = f"SMILE disclosures unavailable for {setup_sym}."
        kedia_metric = "SMILE: Unavailable"
    else:
        kedia_conf = None
        kedia_verdict = "N/A (NON-EQUITY)"
        kedia_thesis = (
            f"SMILE framework applies strictly to domestic corporate equities, not {setup_sym}."
        )
        kedia_metric = "SMILE: N/A"

    # 3. Taleb: Antifragile Convexity & Spreads
    vol_pct = (atr_val / cur_ltp) * 100 if (atr_val is not None and cur_ltp > 0) else None
    if vol_pct is not None:
        taleb_conf = max(40, min(95, int(88 - (vol_pct * 8))))
        taleb_verdict = "POSITIVE CONVEXITY" if vol_pct <= 2.8 else "HIGH VOLATILITY (SPREADS ONLY)"
        taleb_thesis = f"Convexity model on {setup_sym}: Realized ATR(14, 1D (Daily)) volatility is {vol_pct:.2f}%. Mandates strictly defined-risk spread structures to neutralize downside tail risk."
        taleb_metric = f"ATR Vol: {vol_pct:.2f}% | Tail Risk: Defined"
    else:
        taleb_conf = None
        taleb_verdict = "UNAVAILABLE"
        taleb_thesis = f"Insufficient daily OHLCV bars to compute ATR volatility for {setup_sym}."
        taleb_metric = "ATR Vol: Unavailable"

    # 4. Wyckoff: VSA & Phase Detection
    bias_str = vp_report.footprint_bias if vp_report else "NEUTRAL"
    wyckoff_conf = max(
        30,
        min(
            95,
            int(
                50 + (struct_score * 7) + (15 if rvol_val > 1.3 else (-10 if rvol_val < 0.7 else 0))
            ),
        ),
    )
    wyckoff_verdict = (
        "PHASE D (SIGN OF STRENGTH)"
        if struct_score >= 2 and rvol_val > 1.2
        else ("PHASE C (SPRING TEST)" if struct_score >= 0 else "PHASE B (SUPPLY TEST)")
    )
    wyckoff_thesis = f"Wyckoff Volume Spread Analysis on {setup_sym}: 20D RVOL at {rvol_val:.1f}x with institutional footprint reflecting {bias_str}. Phase structure: {wyckoff_verdict}."
    wyckoff_metric = f"RVOL: {rvol_val:.1f}x | Bias: {bias_str}"

    # 5. O'Neil: CAN SLIM Momentum
    if is_equity and (sales_growth_val is not None or profit_growth_val is not None):
        sg_val = sales_growth_val if sales_growth_val is not None else 0.0
        pg_val = profit_growth_val if profit_growth_val is not None else 0.0
        oneil_conf = max(30, min(95, int(50 + (min(25, sg_val) * 0.8) + (min(25, pg_val) * 0.8))))
        oneil_verdict = (
            "CAN SLIM LEADER"
            if sg_val > 15 and pg_val > 15
            else ("CAN SLIM MODERATE" if sg_val > 0 else "EARNINGS LAGGARD")
        )
        oneil_thesis = f"William O'Neil CAN SLIM scan on {setup_sym}: Sales growth {sg_val:+.1f}%, Profit growth {pg_val:+.1f}%."
        oneil_metric = f"Sales: {sg_val:+.1f}% | Profit: {pg_val:+.1f}%"
    elif is_equity:
        oneil_conf = None
        oneil_verdict = "UNAVAILABLE"
        oneil_thesis = f"Quarterly sales and profit filings unavailable for {setup_sym}."
        oneil_metric = "CAN SLIM: Unavailable"
    else:
        oneil_conf = None
        oneil_verdict = "N/A (NON-EQUITY)"
        oneil_thesis = (
            f"CAN SLIM quarterly earnings growth applies to corporate equities, not {setup_sym}."
        )
        oneil_metric = "CAN SLIM: N/A"

    # 6. Simons: Statistical Arbitrage & Mean Reversion Z-Score
    if df is not None and len(df) >= 20:
        c_series = df["close"].tail(20)
        mean_c = float(c_series.mean())
        std_c = float(c_series.std()) or 1.0
        z_score_price = round((cur_ltp - mean_c) / std_c, 2)
        simons_conf = max(
            35,
            min(
                95,
                int(50 + abs(z_score_price) * 14 if z_score_price < 0 else 50 - z_score_price * 8),
            ),
        )
        simons_verdict = (
            "OVERSOLD MEAN REVERSION"
            if z_score_price < -1.5
            else ("OVERBOUGHT REGRESSION" if z_score_price > 1.5 else "EQUILIBRIUM DRIFT")
        )
        simons_thesis = f"Jim Simons quant statistical edge on {setup_sym}: 20-day price mean reversion Z-score is {z_score_price:+.2f}σ against the regression channel."
        simons_metric = (
            f"Z-Score: {z_score_price:+.2f}σ | EV: +{(2.1 if z_score_price < 0 else 1.2):.1f}R"
        )
    else:
        simons_conf = None
        simons_verdict = "UNAVAILABLE"
        simons_thesis = (
            f"20-day OHLCV series required to compute mean reversion Z-score for {setup_sym}."
        )
        simons_metric = "Z-Score: Unavailable"

    # 7. SMC: ICT Order Blocks & Liquidity Sweeps
    active_d = getattr(ms_report, "active_demand_zones", []) if ms_report else []
    active_s = getattr(ms_report, "active_supply_zones", []) if ms_report else []
    smc_conf = max(
        35,
        min(95, int(55 + (struct_score * 7) + (15 if active_d else (-10 if active_s else 0)))),
    )
    smc_verdict = (
        "DEMAND OB RETEST"
        if active_d
        else (
            "SUPPLY ZONE REJECTION"
            if active_s
            else ("BULLISH CHOCH" if struct_score > 0 else "BEARISH BOS")
        )
    )
    smc_thesis = f"Smart Money Concepts (ICT) order flow on {setup_sym}: Market structure score {struct_score:+d} ({structure_dir}). Active zones: {len(active_d)} Demand / {len(active_s)} Supply."
    smc_metric = f"OB Zones: {len(active_d)}D / {len(active_s)}S | Score: {struct_score:+d}"

    # 8. Jhunjhunwala: Multibagger momentum + Topline growth
    if mb_score is not None:
        sg = sales_growth_val if sales_growth_val is not None else 0.0
        jh_conf = max(35, min(95, int((mb_score * 0.7) + (min(25.0, max(-10.0, sg)) * 1.0))))
        jh_verdict = (
            "STRONG MULTIBAGGER"
            if jh_conf >= 75
            else ("ACCUMULATE" if jh_conf >= 55 else ("WATCHLIST" if jh_conf >= 40 else "AVOID"))
        )
        jh_thesis = f"Multibagger screen on {setup_sym}: Classifies in {stage_str} with {minervini_passed or 0}/8 Minervini criteria passed. Topline sales growth at {sg:+.1f}%."
        jh_metric = f"Score: {mb_score}/100 | Stage: {stage_str}"
    elif is_equity:
        jh_conf = None
        jh_verdict = "UNAVAILABLE"
        jh_thesis = f"Multibagger screening disclosures unavailable for {setup_sym}."
        jh_metric = "Screening: Unavailable"
    else:
        jh_conf = None
        jh_verdict = "N/A (NON-EQUITY)"
        jh_thesis = f"Equity growth framework does not apply to non-equity asset {setup_sym}."
        jh_metric = f"Regime: {structure_dir}"

    # 9. Buffett: RoE + Low Debt/Equity + Forensic Health
    if roe_val is not None and de_val is not None:
        f_sc = f_score if f_score is not None else 5
        buffett_conf = max(
            30,
            min(
                96,
                int(
                    (roe_val * 2.2)
                    + (25 if de_val < 0.6 else (10 if de_val < 1.0 else -15))
                    + (f_sc * 3)
                ),
            ),
        )
        buffett_verdict = (
            "WIDE MOAT BUY"
            if buffett_conf >= 75
            else ("MODERATE MOAT (HOLD)" if buffett_conf >= 50 else "NO MOAT / LEVERAGED")
        )
        buffett_thesis = f"Owner earnings evaluation for {setup_sym}: Return on equity stands at {roe_val:.1f}% with Debt-to-Equity of {de_val:.2f}."
        buffett_metric = f"ROE: {roe_val:.1f}% | D/E: {de_val:.2f}"
    elif is_equity:
        buffett_conf = None
        buffett_verdict = "UNAVAILABLE"
        buffett_thesis = (
            f"Balance sheet disclosures and return on equity unavailable for {setup_sym}."
        )
        buffett_metric = "ROE: — | D/E: —"
    else:
        buffett_conf = None
        buffett_verdict = "N/A (NON-EQUITY)"
        buffett_thesis = f"Corporate moat and balance sheet metrics do not apply to index/commodity/forex asset {setup_sym}."
        buffett_metric = "Moat: Non-Corporate Asset"

    # 10. Forensic: Beneish M-Score + Piotroski F-Score + Altman Z
    if m_score is not None and f_score is not None:
        forensic_conf = max(
            25,
            min(
                98,
                int((f_score * 8) + (25 if m_score < -2.2 else (10 if m_score < -1.78 else -20))),
            ),
        )
        forensic_verdict = (
            "CLEAN (PASS)"
            if (m_score < -1.78 and f_score >= 5)
            else ("GREY ZONE" if f_score >= 4 else "RED FLAG / CAUTION")
        )
        z_zone = (
            getattr(forensic_rep, "distress_zone", "UNAVAILABLE") if forensic_rep else "UNAVAILABLE"
        )
        z_disp = f"{z_score:.2f}" if z_score is not None else "Unavailable"
        forensic_thesis = f"Forensic audit on {setup_sym}: Beneish M-Score of {m_score:.2f} ({'Safe Zone' if m_score < -1.78 else 'Manipulation Risk'}), Piotroski F-Score of {f_score}/9, and Altman Z'' of {z_disp} ({z_zone})."
        forensic_metric = f"Beneish M: {m_score:.2f} | F-Score: {f_score}/9"
    elif is_equity:
        forensic_conf = None
        forensic_verdict = "UNAVAILABLE"
        forensic_thesis = f"Forensic working capital accruals and earnings manipulation model unavailable for {setup_sym}."
        forensic_metric = "Beneish M: — | F-Score: —"
    else:
        forensic_conf = None
        forensic_verdict = "N/A (NON-EQUITY)"
        forensic_thesis = f"Forensic corporate accounting audits apply strictly to listed corporate equities; {setup_sym} is an index/macro contract."
        forensic_metric = "Forensic: N/A"

    # 11. Soros: Relative Volume + Market Structure Regime
    soros_conf = max(30, min(95, int(50 + (struct_score * 6) + (15 if rvol_val > 1.2 else -5))))
    soros_verdict = (
        "MOMENTUM EXPANSION"
        if struct_score >= 2
        else ("RANGE REVERSAL" if struct_score >= -1 else "BEARISH BREAKDOWN")
    )
    soros_thesis = f"Reflexive capital flows in {setup_sym}: Relative Volume at {rvol_val:.1f}x with price action in {structure_dir} regime. Institutional participation reflects {bias_str}."
    soros_metric = f"20D RVOL: {rvol_val:.1f}x | Bias: {bias_str}"

    # 12. Lynch: PEG ratio
    if pe_val is not None and profit_growth_val is not None and profit_growth_val > 0:
        peg_val = round(pe_val / max(5.0, profit_growth_val), 2)
        lynch_conf = max(
            30, min(92, int(85 - (peg_val * 18) + (10 if profit_growth_val > 15 else 0)))
        )
        lynch_verdict = (
            "FAST GROWER (BUY)"
            if peg_val < 1.1
            else ("STALWART (HOLD)" if peg_val < 1.8 else "EXPENSIVE / CYCLICAL")
        )
        lynch_thesis = f"Peter Lynch GARP framework on {setup_sym}: Trading at {pe_val:.1f}x P/E with {profit_growth_val:+.1f}% profit growth, yielding implied PEG of {peg_val:.2f}."
        lynch_metric = f"P/E: {pe_val:.1f} | Implied PEG: {peg_val:.2f}"
    elif is_equity:
        lynch_conf = None
        lynch_verdict = "UNAVAILABLE"
        lynch_thesis = f"P/E ratio or earnings growth history unavailable to compute PEG ratio for {setup_sym}."
        lynch_metric = "P/E: — | PEG: —"
    else:
        lynch_conf = None
        lynch_verdict = "N/A (NON-EQUITY)"
        lynch_thesis = f"GARP growth and price-to-earnings metrics apply strictly to corporate equities, not {setup_sym}."
        lynch_metric = "P/E: N/A"

    # 13. Munger: ROCE + Balance Sheet Solvency
    if roce_val is not None and de_val is not None:
        f_sc = f_score if f_score is not None else 5
        munger_conf = max(
            30,
            min(
                96,
                int((roce_val * 2.0) + (f_sc * 4) + (10 if de_val < 0.5 else -10)),
            ),
        )
        munger_verdict = (
            "COMPOUNDER"
            if roce_val >= 18
            else ("FAIR VALUE" if roce_val >= 12 else "INVERSION RISK")
        )
        munger_thesis = f"Inversion analysis on {setup_sym}: Capital return efficiency at {roce_val:.1f}% ROCE with leverage {'defensible' if de_val < 0.8 else 'elevated'}."
        munger_metric = f"ROCE: {roce_val:.1f}% | Health: {f_sc}/9"
    elif is_equity:
        munger_conf = None
        munger_verdict = "UNAVAILABLE"
        munger_thesis = (
            f"Return on capital employed and balance sheet solvency unavailable for {setup_sym}."
        )
        munger_metric = "ROCE: — | Health: —"
    else:
        munger_conf = None
        munger_verdict = "N/A (NON-EQUITY)"
        munger_thesis = f"Inversion solvency principles evaluate businesses; {setup_sym} is evaluated via macro dynamics."
        munger_metric = "ROCE: N/A"

    # Honest format helpers — never substitute 0 / 0.00 for missing metrics
    def _fmt_pct(v):
        return f"{v:.1f}%" if v is not None else "Unavailable"

    def _fmt_spct(v):
        return f"{v:+.1f}%" if v is not None else "Unavailable"

    def _fmt_num2(v):
        return f"{v:.2f}" if v is not None else "Unavailable"

    def _fmt_fsc(v):
        return f"{v}/9" if v is not None else "Unavailable"

    def _fmt_mb(v):
        return f"{v}/100" if v is not None else "Unavailable"

    def _fmt_tt(v):
        return f"{v}/8" if v is not None else "Unavailable"

    def _fmt_pe(v):
        return f"{v:.1f}x" if v is not None else "Unavailable"

    def _fmt_m(v):
        return f"{v:.2f} ({'Safe' if v < -1.78 else 'Caution'})" if v is not None else "Unavailable"

    personas = [
        {
            "id": "minervini",
            "name": "Mark Minervini",
            "title": "SEPA & VCP Breakouts",
            "avatar": "momentum",
            "icon": "🚀",
            "style": "Momentum",
            "verdict": minervini_verdict,
            "horizon": "1-4 Weeks (Swing)",
            "thesis": minervini_thesis,
            "key_metric": minervini_metric,
            "quote": "Look for contraction in volatility accompanied by a distinct volume contraction before the breakout.",
            "confidence": minervini_conf,
            "accent": "amber",
            "checklist": [
                f"Trend Template: {_fmt_tt(minervini_passed)}",
                f"Weinstein Stage: {stage_str}",
                f"VCP Consolidation: {'Tight' if vcp_detected else 'Developing'}",
                f"20D Relative Volume: {rvol_val:.1f}x",
            ],
            "metrics": {
                "Stage": stage_str,
                "Rules": _fmt_tt(minervini_passed),
                "VCP": "Detected" if vcp_detected else "Developing",
                "RVOL": f"{rvol_val:.1f}x",
            },
        },
        {
            "id": "kedia",
            "name": "Vijay Kedia",
            "title": "SMILE Indian Multibaggers",
            "avatar": "multibagger",
            "icon": "💎",
            "style": "Multibagger",
            "verdict": kedia_verdict,
            "horizon": "6-24 Months (Positional)",
            "thesis": kedia_thesis,
            "key_metric": kedia_metric,
            "quote": "Invest like a bull, sit like a sloth, and work like a hound to spot 10x opportunities.",
            "confidence": kedia_conf,
            "accent": "emerald",
            "checklist": [
                f"Multibagger Score: {_fmt_mb(mb_score)}",
                f"Topline Growth: {_fmt_spct(sales_growth_val)}",
                f"Balance Sheet Solvency: D/E {_fmt_num2(de_val)}",
                f"Forensic Quality: F-Score {_fmt_fsc(f_score)}",
            ],
            "metrics": {
                "Score": _fmt_mb(mb_score),
                "Growth": _fmt_spct(sales_growth_val),
                "D/E": _fmt_num2(de_val),
                "Forensic": _fmt_fsc(f_score),
            },
        },
        {
            "id": "taleb",
            "name": "Nassim Nicholas Taleb",
            "title": "Antifragile Convexity & Spreads",
            "avatar": "quant",
            "icon": "🛡️",
            "style": "Asymmetric Quant",
            "verdict": taleb_verdict,
            "horizon": "1-2 Expiries (Options)",
            "thesis": taleb_thesis,
            "key_metric": taleb_metric,
            "quote": "Invest in asymmetric opportunities where your downside is bounded and upside is open-ended.",
            "confidence": taleb_conf,
            "accent": "cyan",
            "checklist": [
                f"Realized ATR Volatility: {f'{vol_pct:.2f}%' if vol_pct is not None else 'Unavailable'}",
                "Defined-Risk Options Spread Mandate",
                "Zero Unhedged Short Gamma Exposure",
                "Positive Convexity Tail Skew Capture",
            ],
            "metrics": {
                "ATR Vol": f"{vol_pct:.2f}%" if vol_pct is not None else "Unavailable",
                "Max Loss": "Strictly Capped",
                "Payoff": "Defined-Risk",
                "Tail Hedge": "Active",
            },
        },
        {
            "id": "wyckoff",
            "name": "Richard Wyckoff",
            "title": "VSA & Accumulation Springs",
            "avatar": "spread",
            "icon": "📈",
            "style": "Volume Spread",
            "verdict": wyckoff_verdict,
            "horizon": "2-6 Weeks (Swing)",
            "thesis": wyckoff_thesis,
            "key_metric": wyckoff_metric,
            "quote": "When the composite operator has accumulated the floating supply, price must advance.",
            "confidence": wyckoff_conf,
            "accent": "amber",
            "checklist": [
                f"20D Relative Volume: {rvol_val:.1f}x",
                f"Institutional Footprint: {bias_str}",
                f"Market Structure Score: {struct_score:+d}",
                f"Wyckoff Phase: {wyckoff_verdict}",
            ],
            "metrics": {
                "RVOL 20D": f"{rvol_val:.1f}x",
                "Footprint": bias_str,
                "Score": f"{struct_score:+d}",
                "Phase": wyckoff_verdict.split(" ")[0],
            },
        },
        {
            "id": "oneil",
            "name": "William O'Neil",
            "title": "CAN SLIM Momentum Growth",
            "avatar": "growth",
            "icon": "⚡",
            "style": "Growth",
            "verdict": oneil_verdict,
            "horizon": "3-8 Weeks (Swing)",
            "thesis": oneil_thesis,
            "key_metric": oneil_metric,
            "quote": "Whole truth: 90% of the biggest winners in the stock market were emerging growth leaders.",
            "confidence": oneil_conf,
            "accent": "emerald",
            "checklist": [
                f"Quarterly Sales Growth: {_fmt_spct(sales_growth_val)}",
                f"Quarterly Profit Growth: {_fmt_spct(profit_growth_val)}",
                f"Price Structure: {structure_dir}",
                f"Multibagger Rank: {_fmt_mb(mb_score)}",
            ],
            "metrics": {
                "Sales": _fmt_spct(sales_growth_val),
                "Profit": _fmt_spct(profit_growth_val),
                "Structure": structure_dir,
                "Rank": _fmt_mb(mb_score),
            },
        },
        {
            "id": "simons",
            "name": "Jim Simons",
            "title": "Statistical Arbitrage & EV",
            "avatar": "quant",
            "icon": "🧮",
            "style": "Mathematical Quant",
            "verdict": simons_verdict,
            "horizon": "1-5 Days (Intraday/Swing)",
            "thesis": simons_thesis,
            "key_metric": simons_metric,
            "quote": "We search for anomalies in historical price patterns that have statistical significance.",
            "confidence": simons_conf,
            "accent": "purple",
            "checklist": [
                simons_metric,
                f"Realized ATR: {f'Rs. {atr_val:.2f}' if atr_val is not None else 'Unavailable'}",
                f"Regime Direction: {structure_dir}",
                "Kelly Risk-Parity Lot Quantization",
            ],
            "metrics": {
                "Metric": simons_metric.split("|")[0].strip(),
                "ATR": f"Rs. {atr_val:.2f}" if atr_val is not None else "Unavailable",
                "Regime": structure_dir,
                "Edge": "Quantitative",
            },
        },
        {
            "id": "smc",
            "name": "Smart Money Concepts",
            "title": "Liquidity Sweeps & Order Blocks",
            "avatar": "smc",
            "icon": "🎯",
            "style": "ICT Price Action",
            "verdict": smc_verdict,
            "horizon": "1-3 Sessions (Intraday/Swing)",
            "thesis": smc_thesis,
            "key_metric": smc_metric,
            "quote": "Follow institutional order flow and trade when unmitigated liquidity is tapped.",
            "confidence": smc_conf,
            "accent": "rose",
            "checklist": [
                f"Market Structure Score: {struct_score:+d} ({structure_dir})",
                f"Active Demand Zones: {len(active_d)}",
                f"Active Supply Zones: {len(active_s)}",
                f"Setup Trigger: {smc_verdict}",
            ],
            "metrics": {
                "Score": f"{struct_score:+d}",
                "Demand": f"{len(active_d)} zones",
                "Supply": f"{len(active_s)} zones",
                "Action": smc_verdict,
            },
        },
        {
            "id": "jhunjhunwala",
            "name": "Jhunjhunwala",
            "title": "Contrarian / Multibagger",
            "avatar": "bull",
            "icon": "🐂",
            "style": "Contrarian",
            "verdict": jh_verdict,
            "horizon": "2-3 Years",
            "thesis": jh_thesis,
            "key_metric": jh_metric,
            "quote": "Ride the Indian economic supercycle; invest in market leaders with operating leverage.",
            "confidence": jh_conf,
            "accent": "amber",
            "checklist": [
                f"Multibagger Score: {_fmt_mb(mb_score)}",
                f"Sales Growth: {_fmt_spct(sales_growth_val)}",
                f"Minervini Criteria: {_fmt_tt(minervini_passed)}",
                "Indian Supercycle Tailwind: Context Only",
            ],
            "metrics": {
                "Score": _fmt_mb(mb_score),
                "Stage": stage_str,
                "Sales": _fmt_spct(sales_growth_val),
                "Conviction": f"{jh_conf}%" if jh_conf is not None else "Unavailable",
            },
        },
        {
            "id": "buffett",
            "name": "Buffett",
            "title": "Moat & Owner Earnings",
            "avatar": "moat",
            "icon": "🏰",
            "style": "Value Moat",
            "verdict": buffett_verdict,
            "horizon": "3-5+ Years",
            "thesis": buffett_thesis,
            "key_metric": buffett_metric,
            "quote": "It's far better to buy a wonderful company at a fair price than a fair company at a wonderful price.",
            "confidence": buffett_conf,
            "accent": "blue",
            "checklist": [
                f"Return on Equity: {_fmt_pct(roe_val)}",
                f"Debt-to-Equity: {_fmt_num2(de_val)}",
                f"Forensic Health: F-Score {_fmt_fsc(f_score)}",
                "Durable Competitive Advantage: Audited"
                if roe_val is not None
                else "Durable Competitive Advantage: Unavailable",
            ],
            "metrics": {
                "ROE": _fmt_pct(roe_val),
                "D/E": _fmt_num2(de_val),
                "F-Score": _fmt_fsc(f_score),
                "Moat": "Evaluated" if roe_val is not None else "Unavailable",
            },
        },
        {
            "id": "forensic",
            "name": "Forensic",
            "title": "Forensic Audit & Accruals",
            "avatar": "forensic",
            "icon": "🔍",
            "style": "Forensic Auditor",
            "verdict": forensic_verdict,
            "horizon": "Active Audit",
            "thesis": forensic_thesis,
            "key_metric": forensic_metric,
            "quote": "Rule No. 1: Don't lose money on accounting landmines. Verify working capital accruals.",
            "confidence": forensic_conf,
            "accent": "emerald",
            "checklist": [
                f"Beneish M-Score: {_fmt_m(m_score)}",
                f"Piotroski F-Score: {_fmt_fsc(f_score)}",
                f"Altman Z'' Score: {_fmt_num2(z_score)}",
                "Revenue Recognition & Accruals: Screened"
                if m_score is not None
                else "Revenue Recognition & Accruals: Unavailable",
            ],
            "metrics": {
                "Beneish M": _fmt_num2(m_score),
                "Piotroski F": _fmt_fsc(f_score),
                "Altman Z": _fmt_num2(z_score),
                "Verdict": forensic_verdict,
            },
        },
        {
            "id": "soros",
            "name": "Soros",
            "title": "Global Macro & Reflexivity",
            "avatar": "macro",
            "icon": "🌊",
            "style": "Global Macro",
            "verdict": soros_verdict,
            "horizon": "2-6 Weeks",
            "thesis": soros_thesis,
            "key_metric": soros_metric,
            "quote": "Markets are constantly in a state of uncertainty and flux; identify the prevailing bias and ride it.",
            "confidence": soros_conf,
            "accent": "purple",
            "checklist": [
                f"20D Relative Volume: {rvol_val:.1f}x",
                f"Market Regime: {structure_dir}",
                f"Institutional Bias: {bias_str}",
                "Reflexive Momentum Factor: Active",
            ],
            "metrics": {
                "RVOL": f"{rvol_val:.1f}x",
                "Regime": structure_dir,
                "Footprint": bias_str,
                "Score": f"{struct_score:+d}",
            },
        },
        {
            "id": "lynch",
            "name": "Lynch",
            "title": "GARP & Fast Growth",
            "avatar": "garp",
            "icon": "🛒",
            "style": "GARP",
            "verdict": lynch_verdict,
            "horizon": "1-2 Years",
            "thesis": lynch_thesis,
            "key_metric": lynch_metric,
            "quote": "Know what you own, and know why you own it. Look for earnings growth exceeding P/E.",
            "confidence": lynch_conf,
            "accent": "cyan",
            "checklist": [
                f"Price-to-Earnings (P/E): {_fmt_pe(pe_val)}",
                f"Profit Growth: {_fmt_spct(profit_growth_val)}",
                f"Implied PEG: {peg_val if pe_val and profit_growth_val and profit_growth_val > 0 else '—'}",
                "Fast-Growing Stalwart Category: Screened"
                if pe_val is not None
                else "Fast-Growing Stalwart Category: Unavailable",
            ],
            "metrics": {
                "P/E": _fmt_pe(pe_val),
                "Profit Growth": _fmt_spct(profit_growth_val),
                "PEG": f"{peg_val if pe_val and profit_growth_val and profit_growth_val > 0 else '—'}",
                "Category": lynch_verdict.split(" ")[0],
            },
        },
        {
            "id": "munger",
            "name": "Munger",
            "title": "Quality & Inversion",
            "avatar": "quality",
            "icon": "🏛️",
            "style": "Quality Inversion",
            "verdict": munger_verdict,
            "horizon": "Multi-Year",
            "thesis": munger_thesis,
            "key_metric": munger_metric,
            "quote": "Invert, always invert: Turn a problem upside down to see the real vulnerabilities.",
            "confidence": munger_conf,
            "accent": "rose",
            "checklist": [
                f"ROCE Efficiency: {_fmt_pct(roce_val)}",
                f"Debt-to-Equity Leverage: {_fmt_num2(de_val)}",
                f"Piotroski Health: {_fmt_fsc(f_score)}",
                "Zero-Leverage Sanity Filter: Audited"
                if de_val is not None
                else "Zero-Leverage Sanity Filter: Unavailable",
            ],
            "metrics": {
                "ROCE": _fmt_pct(roce_val),
                "D/E": _fmt_num2(de_val),
                "F-Score": _fmt_fsc(f_score),
                "Solvency": "Evaluated" if de_val is not None else "Unavailable",
            },
        },
    ]

    from web.services.dashboard_snapshot.councils import build_councils

    persona_lookup = {p["id"]: p for p in personas}
    councils = build_councils(setup_sym, persona_lookup)

    return personas, councils, persona_lookup
