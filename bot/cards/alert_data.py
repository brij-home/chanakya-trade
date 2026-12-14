"""
bot/cards/alert_data.py — Typed FNOAlertData and EquityAlertData card dataclasses.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from market.instruments import format_strike
from bot.cards._facade import templates_facade

logger = logging.getLogger("bot.alert_templates")


@dataclass
class FNOAlertData:
    """Data container for F&O (Options / Futures / Gamma Blast) alerts."""

    contract: str
    underlying: str = "NIFTY"
    spot: float = 0.0
    action: str = "BUY"
    score: int = 85
    option_type: str = "CE"
    entry_range: str = ""
    premium: float = 0.0
    stop_loss: float = 0.0
    stop_loss_pct: str = "-25.0%"
    target_1: float = 0.0
    target_1_pct: str = "+30.0%"
    target_2: float = 0.0
    target_2_pct: str = "+55.0%"
    risk_reward: str = "1:2.5"
    no_chase_limit: Optional[str] = None
    vol_oi: float = 2.5
    imbalance: float = 2.0
    oi_change: int = 0
    trigger_reason: str = "Institutional order flow surge"
    when_to_buy: str = ""
    profit_rule: str = "Scale 50% & SL to Cost"
    conviction_score: Optional[dict[str, Any]] = None
    environment: str = "LIVE"
    in_market: bool = True
    action_title: Optional[str] = None
    expiry_date: Optional[str] = None
    expiry_type: Optional[str] = None
    dte: Optional[int] = None
    expiry_cycle: Optional[str] = None
    expiry_badge: Optional[str] = None
    lot_size: Optional[int] = None
    runner_strike: Optional[dict[str, Any]] = None
    hedge_plan: Optional[dict[str, Any]] = None
    tactical_sl: Optional[float] = None
    spot_invalidation_anchor: Optional[float] = None
    structural_spot_sl: Optional[float] = None
    disaster_stop_floor: Optional[float] = None
    is_do_not_miss: bool = False
    obv_divergence: Optional[str] = None
    dmi_triple_verdict: Optional[str] = None
    vsa_signal: Optional[str] = None
    avwap_bias: Optional[str] = None

    @classmethod
    def from_dict(
        cls,
        d: dict[str, Any],
        underlying: str = "NIFTY",
        spot: float = 0.0,
        conviction_score: Optional[dict[str, Any]] = None,
        in_market: bool = True,
    ) -> FNOAlertData:
        # Resolve contract first so we can query get_ltp if needed
        und = d.get("underlying", underlying)
        contract = d.get("contract")
        opt_type = str(d.get("option_type", d.get("type", "CE"))).upper()
        if not contract or contract.strip().endswith("OPTION"):
            strike = d.get("strike")
            if strike:
                contract = f"{und} {format_strike(strike)} {opt_type}"
            elif spot and spot > 0:
                from engine.alert_view_model import resolve_canonical_fno_lot_and_step

                _, step = resolve_canonical_fno_lot_and_step(und, spot=spot)
                atm_strike = round(spot / step) * step
                contract = f"{und} {format_strike(atm_strike)} {opt_type}"
            else:
                contract = f"{und} OPTION"

        is_fallback = False
        prem = float(
            d.get("premium", d.get("entry_price", d.get("ask", d.get("bid", d.get("ltp", 0.0)))))
            or 0.0
        )
        if prem <= 0.0 and d.get("entry_range"):
            m_pr = re.search(r"[\d,]+(?:\.\d+)?", str(d.get("entry_range")))
            if m_pr:
                try:
                    prem = float(m_pr.group(0).replace(",", ""))
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )

        if prem <= 0.05:
            is_fallback = True
            if spot and spot > 0:
                prem = round(spot * 0.008, 2)
            else:
                prem = 50.0

        # Strict Data Provenance Contract:
        # Zero compromise on data quality for real signals.
        # If real-time option quote was missing and fallback had to be used,
        # or if caller explicitly marked test/simulated, enforce environment="TEST".
        raw_env = str(d.get("environment", "LIVE")).upper()
        is_realtime = d.get("is_realtime", True)
        is_live = d.get("is_live", True)
        if (
            is_fallback
            or not is_realtime
            or not is_live
            or raw_env in ("TEST", "SIMULATED", "DEMO")
        ):
            final_env = "TEST"
        else:
            final_env = raw_env

        e_low = d.get("entry_low") or round(max(0.5, prem * 0.95), 2)
        e_high = d.get("entry_high") or round(prem * 1.03, 2)
        entry_range = d.get("entry_range") or f"₹{e_low:,.2f} – ₹{e_high:,.2f}"

        sl = float(d.get("stop_loss", round(prem * 0.75, 2)))
        risk_pts = max(1.0, round(prem - sl, 2))
        sl_pct = str(
            d.get("stop_loss_pct", f"-{round(((prem - sl) / max(0.1, prem)) * 100.0, 1)}%")
        )
        t1 = float(d.get("target_1", round(prem + (risk_pts * 1.8), 2)))
        t1_pct = str(d.get("target_1_pct", f"+{round(((t1 - prem) / max(0.1, prem)) * 100.0, 1)}%"))
        t2 = float(d.get("target_2", round(prem + (risk_pts * 3.2), 2)))
        t2_pct = str(d.get("target_2_pct", f"+{round(((t2 - prem) / max(0.1, prem)) * 100.0, 1)}%"))
        rr = str(d.get("risk_reward", "1:3.2"))

        no_chase = d.get("no_chase_limit") or d.get("no_chase")
        if not no_chase:
            when_wait = d.get("when_to_wait", "")
            match = re.search(r"₹([\d,]+(?:\.\d+)?)", when_wait)
            if match:
                no_chase = f"₹{match.group(1)}"
            else:
                no_chase = f"₹{round(prem * 1.15, 2):,.2f}"

        action_title = d.get("action_title")
        if action_title:
            action_title = templates_facade().format_contract_display(action_title)

        exp_date = d.get("expiry_date", d.get("expiry", d.get("expiry_contract")))
        exp_type = d.get("expiry_type", d.get("contract_cycle", d.get("cycle")))
        raw_dte = d.get("dte", d.get("days_to_expiry"))
        exp_info = templates_facade().resolve_expiry_cycle(
            contract=contract,
            expiry_date=exp_date,
            expiry_type=exp_type,
            dte=raw_dte,
            underlying=und,
        )

        lot_sz = d.get("lot_size")
        if not lot_sz:
            try:
                from engine.position_sizer import get_lot_size

                ls = get_lot_size(und or contract)
                if ls and ls > 1:
                    lot_sz = ls
            except Exception:
                lot_sz = None

        tactical_sl = float(d.get("tactical_sl", sl) or sl)
        spot_anchor = (
            d.get("spot_invalidation_anchor")
            or (d.get("metrics") or {}).get("spot_invalidation_anchor")
            or d.get("underlying_sl")
            or (d.get("actionable_plan") or {}).get("underlying_sl")
            or (d.get("actionable_plan") or {}).get("spot_invalidation_anchor")
        )
        spot_anchor_val = None
        if spot_anchor:
            try:
                spot_anchor_val = float(re.findall(r"[\d.]+", str(spot_anchor).replace(",", ""))[0])
            except Exception:
                spot_anchor_val = None

        disaster_floor = d.get("disaster_stop_floor") or (
            d.get("metrics", {}).get("disaster_stop_floor")
            if isinstance(d.get("metrics"), dict)
            else None
        )
        if not disaster_floor and prem > 0:
            disaster_floor = round(prem * 0.68, 2)
        elif disaster_floor:
            try:
                disaster_floor = float(disaster_floor)
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )

        return cls(
            contract=contract,
            underlying=und,
            spot=float(d.get("spot", spot) or 0.0),
            action=d.get("action", "BUY"),
            score=int(d.get("score", d.get("conviction_score", 85))),
            option_type=opt_type,
            entry_range=entry_range,
            premium=prem,
            stop_loss=sl,
            stop_loss_pct=sl_pct,
            target_1=t1,
            target_1_pct=t1_pct,
            target_2=t2,
            target_2_pct=t2_pct,
            risk_reward=rr,
            no_chase_limit=no_chase,
            vol_oi=float(d.get("vol_oi_ratio", d.get("vol_oi", 2.5))),
            imbalance=float(d.get("imbalance_ratio", d.get("imbalance", 2.0))),
            oi_change=int(d.get("oi_change", 0)),
            trigger_reason=d.get(
                "blast_reason",
                d.get("reason", d.get("summary", "Institutional order flow surge")),
            ),
            when_to_buy=d.get("when_to_buy", ""),
            profit_rule=d.get("profit_rule", "Scale 50% & SL to Cost"),
            conviction_score=conviction_score or d.get("conviction_score_dict"),
            environment=final_env,
            in_market=in_market,
            action_title=action_title,
            expiry_date=exp_info.get("expiry_date"),
            expiry_type=d.get("expiry_type", exp_info.get("cycle")),
            dte=exp_info.get("dte"),
            expiry_cycle=exp_info.get("cycle"),
            expiry_badge=exp_info.get("badge"),
            lot_size=lot_sz,
            runner_strike=d.get("runner_strike")
            or (d.get("actionable_plan") or {}).get("runner_strike")
            or (d.get("metrics") or {}).get("runner_strike_info"),
            hedge_plan=d.get("hedge_plan")
            or (d.get("actionable_plan") or {}).get("hedge_plan")
            or (d.get("metrics") or {}).get("hedge_plan"),
            tactical_sl=tactical_sl,
            spot_invalidation_anchor=spot_anchor_val,
            structural_spot_sl=spot_anchor_val,
            disaster_stop_floor=disaster_floor,
            is_do_not_miss=bool(d.get("is_do_not_miss", False)),
            obv_divergence=d.get("obv_divergence")
            or (d.get("metrics") or {}).get("obv_divergence"),
            dmi_triple_verdict=d.get("dmi_triple_verdict")
            or d.get("dmi_verdict")
            or (d.get("metrics") or {}).get("dmi_triple_verdict"),
            vsa_signal=d.get("vsa_signal") or (d.get("metrics") or {}).get("vsa_signal"),
            avwap_bias=d.get("avwap_bias") or (d.get("metrics") or {}).get("avwap_bias"),
        )


@dataclass
class EquityAlertData:
    """Data container for Equity execution readiness, breakouts, and swing setups."""

    symbol: str
    sector: str = "General"
    sector_icon: str = "🏢"
    ltp: float = 0.0
    status: str = "READY"  # "READY" | "STALK" | "IGNITED" | "EARLY_WARNING"
    setup_title: str = "Stage 2 Breakout"
    action: str = "BUY"
    entry_range: str = ""
    stop_loss: float = 0.0
    risk_pct: float = 0.0
    target_1: float = 0.0
    t1_pct: float = 0.0
    target_2: float = 0.0
    t2_pct: float = 0.0
    target_moonshot: Optional[float] = None
    risk_reward: float = 2.5
    no_chase_limit: Optional[str] = None
    rvol: float = 1.5
    oi_regime: str = "LONG_BUILDUP"
    strategic_score: int = 80
    tactical_score: int = 80
    catalysts: list[str] = field(default_factory=list)
    timeline: str = "3–10 Trading Days"
    quick_command: Optional[str] = None
    environment: str = "LIVE"
    in_market: bool = True
    is_do_not_miss: bool = False

    @classmethod
    def from_dict(cls, d: dict[str, Any], in_market: bool = True) -> EquityAlertData:
        symbol = d.get("symbol", "UNKNOWN")
        ltp = float(d.get("ltp", 0.0))
        is_fallback = False

        if ltp <= 0.0 and symbol and symbol != "UNKNOWN":
            try:
                from market.quotes import get_ltp

                real_ltp = get_ltp(symbol)
                if real_ltp and real_ltp > 0:
                    ltp = float(real_ltp)
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )

        if ltp <= 0.0:
            is_fallback = True
            ltp = 100.0  # safe test placeholder

        # Strict Data Provenance Contract: Enforce TEST when realtime quote is missing
        raw_env = str(d.get("environment", "LIVE")).upper()
        is_realtime = d.get("is_realtime", True)
        is_live = d.get("is_live", True)
        if (
            is_fallback
            or not is_realtime
            or not is_live
            or raw_env in ("TEST", "SIMULATED", "DEMO")
        ):
            final_env = "TEST"
        else:
            final_env = raw_env

        entry = float(d.get("entry_price", d.get("entry", ltp)))
        sl = float(d.get("stop_loss", ltp * 0.97))
        t1 = float(d.get("target_1", d.get("target", ltp * 1.05)))
        t2 = float(d.get("target_2", ltp * 1.08))
        rr = float(d.get("risk_reward_ratio", d.get("risk_reward", 2.0)))

        risk_pct = abs((entry - sl) / entry * 100) if entry else 0.0
        t1_pct = abs((t1 - entry) / entry * 100) if entry else 0.0
        t2_pct = abs((t2 - entry) / entry * 100) if entry else 0.0

        entry_range = d.get("entry_range") or f"₹{entry:,.2f}"

        no_chase = d.get("no_chase_limit") or d.get("no_chase")
        if not no_chase:
            when_wait = d.get("when_to_wait", "")
            match = re.search(r"₹([\d,]+(?:\.\d+)?)", when_wait)
            if match:
                no_chase = f"₹{match.group(1)}"
            elif entry > 0:
                no_chase = f"₹{entry * 1.018:,.2f}"

        catalysts = d.get("catalysts", [])
        if not catalysts and d.get("catalyst_summary"):
            catalysts = [c.strip() for c in d.get("catalyst_summary", "").split("·") if c.strip()]

        quick_cmd = d.get("quick_command") or f"/size {symbol} {entry:.2f} {sl:.2f}"

        strat_score = int(d.get("strategic_score", d.get("conviction_score", 80)))
        tact_score = int(d.get("tactical_score", strat_score))

        return cls(
            symbol=symbol,
            sector=d.get("sector", "General"),
            sector_icon=d.get("sector_icon", "🏢"),
            ltp=ltp,
            status=d.get("execution_status", d.get("stage", "READY")),
            setup_title=d.get("setup_title", d.get("headline", "Institutional Setup")),
            action=d.get("action", "BUY"),
            entry_range=entry_range,
            stop_loss=sl,
            risk_pct=risk_pct,
            target_1=t1,
            t1_pct=t1_pct,
            target_2=t2,
            t2_pct=t2_pct,
            target_moonshot=d.get("moonshot_target") or d.get("target_moonshot"),
            risk_reward=rr,
            no_chase_limit=no_chase,
            rvol=float(d.get("rvol", d.get("rvol_20d", 1.5))),
            oi_regime=d.get("options_oi_regime", "LONG_BUILDUP"),
            strategic_score=strat_score,
            tactical_score=tact_score,
            catalysts=catalysts,
            timeline=d.get("expected_timeline", "3–10 Trading Days"),
            quick_command=quick_cmd,
            environment=final_env,
            in_market=in_market,
            is_do_not_miss=bool(d.get("is_do_not_miss", False)),
        )
