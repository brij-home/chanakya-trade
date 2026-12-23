"""
engine/pipeline/gates/benchmark_macro_index.py — Deterministic Tier-1 scrutiny gate module.
"""

from __future__ import annotations

import logging
import os
from datetime import time as dtime

from config.constants import (
    IST,
)
from engine.pipeline.gates._facade import scrutiny_facade
from engine.pipeline.gates.context import Tier1Context

logger = logging.getLogger("engine.alert_scrutiny")


def run_benchmark_macro_index_gates(ctx: Tier1Context) -> tuple[bool, str, dict[str, bool]]:
    """Run deterministic Tier-1 benchmark_macro_index validation gates."""
    self = ctx.auditor
    alert = ctx.alert
    act_plan = ctx.act_plan
    alert_time = ctx.alert_time
    atype = ctx.atype
    clean_sym = ctx.clean_sym
    clean_ts = ctx.clean_ts
    direction = ctx.direction
    flags = ctx.flags
    is_breakout_type = ctx.is_breakout_type
    is_index = ctx.is_index
    is_index_sym = ctx.is_index_sym
    is_non_equity_desk = ctx.is_non_equity_desk
    is_test_runner = ctx.is_test_runner
    is_thrust = ctx.is_thrust
    metrics_dict = ctx.metrics_dict
    n_chg = ctx.n_chg
    n_chg_f = ctx.n_chg_f
    n_ltp = ctx.n_ltp
    n_vwap = ctx.n_vwap
    s = ctx.s
    sig = ctx.sig
    sym = ctx.sym
    time_horizon = ctx.time_horizon
    vix_val = ctx.vix_val
    # 14b. Institutional Index Macro Confluence & Benchmark Posture Gate:
    # Enforces Top-Down Macro Alignment for Index setups (NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY, SENSEX, BANKEX):
    # 1. Benchmark Gravitational Gate: Secondary indices (MIDCPNIFTY, FINNIFTY, BANKNIFTY) must NOT trade
    #    in opposition to the primary benchmark (NIFTY 50). Shorting a secondary index when NIFTY 50 is green
    #    and holding above session VWAP has an 80%+ failure probability.
    # 2. Heavyweight Locomotive Tug-of-War Gate: If HDFCBANK and ICICIBANK (>52% Bank Nifty weight) are in
    #    opposing directions and India VIX is low (<14.0), suppress naked directional breakout alerts.
    if is_index:
        # Query NIFTY 50 benchmark posture from metrics or in-memory cache
        n_ltp = 0.0
        n_vwap = 0.0
        n_chg = None
        if (
            isinstance(metrics_dict, dict)
            and "nifty_change_pct" in metrics_dict
            and metrics_dict["nifty_change_pct"] is not None
        ):
            n_chg = metrics_dict["nifty_change_pct"]
        else:
            try:
                n_ltp, n_vwap, n_chg = scrutiny_facade()._extract_nifty50_snapshot(ws_only=True)
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )

        is_index_bearish = (
            direction in ("BEARISH", "SHORT", "SELL")
            or getattr(alert, "option_type", "") == "PE"
            or atype == "INDEX_PUT_SETUP"
        )
        is_index_bullish = (
            direction in ("BULLISH", "LONG", "BUY")
            or getattr(alert, "option_type", "") == "CE"
            or atype == "INDEX_CALL_SETUP"
        )

        active_signals = (
            metrics_dict.get("signals") if isinstance(metrics_dict, dict) else None
        ) or []
        reversal_signals = frozenset(
            {
                "INTRADAY_CAPITULATION_REVERSAL",
                "INTRADAY_CAPITULATION_TOP",
                "TOP_REVERSAL",
                "BOTTOM_REVERSAL",
                "HIKKAKE_BULLISH",
                "HIKKAKE_BEARISH",
                "PDL_DEMAND_REJECTION",
                "DAY_LOW_DEMAND_BOUNCE",
                "FAILED_DAY_LOW_BREAKDOWN",
                "VWAP_RECLAIM",
                "DEMAND_ZONE_SWEEP",
                "BEARISH_EXHAUSTION_CE",
                "DOUBLE_BOTTOM_BREAKOUT",
                "PDH_SUPPLY_REJECTION",
                "DAY_HIGH_SUPPLY_REJECTION",
                "FAILED_DAY_HIGH_BREAKOUT",
                "VWAP_REJECTION",
                "SUPPLY_ZONE_SWEEP",
                "BEARISH_OB_CONFLUENCE",
                "DOUBLE_TOP_BREAKDOWN",
                "OPENING_RANGE_DISPLACEMENT",
            }
        )
        is_reversal_or_displacement = atype in (
            "SMC_OB_RETEST",
            "TOP_REVERSAL",
            "BOTTOM_REVERSAL",
        ) or any(s in reversal_signals for s in active_signals)

        # Benchmark Gravitational Alignment:
        if n_chg is not None:
            n_chg_f = float(n_chg)
            sym_spot = float(
                getattr(alert, "underlying_spot", 0.0)
                or (metrics_dict.get("spot", 0.0) if isinstance(metrics_dict, dict) else 0.0)
                or (
                    metrics_dict.get("underlying_spot", 0.0)
                    if isinstance(metrics_dict, dict)
                    else 0.0
                )
                or 0.0
            )
            if sym_spot <= 0.0 and getattr(alert, "strike", 0.0) and float(alert.strike) > 500.0:
                sym_spot = float(alert.strike)
            if sym_spot <= 0.0:
                sym_spot = float(getattr(alert, "ltp", 0.0) or 0.0)

            sym_day_low = float(
                (metrics_dict.get("day_low", 0.0) if isinstance(metrics_dict, dict) else 0.0) or 0.0
            )
            sym_day_high = float(
                (metrics_dict.get("day_high", 0.0) if isinstance(metrics_dict, dict) else 0.0)
                or 0.0
            )
            sym_bounce_from_low = (
                ((sym_spot - sym_day_low) / max(1.0, sym_day_low) * 100.0)
                if (sym_day_low > 0 and sym_spot > sym_day_low)
                else 0.0
            )
            sym_drop_from_high = (
                ((sym_day_high - sym_spot) / max(1.0, sym_day_high) * 100.0)
                if (sym_day_high > 0 and sym_spot < sym_day_high)
                else 0.0
            )
            sym_vwap = float(
                getattr(alert, "vwap", 0.0)
                or (metrics_dict.get("vwap", 0.0) if isinstance(metrics_dict, dict) else 0.0)
                or 0.0
            )
            sym_below_vwap_pct = (
                ((sym_vwap - sym_spot) / sym_vwap * 100.0)
                if (sym_vwap > 0 and sym_spot > 0 and sym_spot < sym_vwap)
                else 0.0
            )
            sym_above_vwap_pct = (
                ((sym_spot - sym_vwap) / sym_vwap * 100.0)
                if (sym_vwap > 0 and sym_spot > 0 and sym_spot > sym_vwap)
                else 0.0
            )

            hbcm_meta = metrics_dict.get("hbcm") if isinstance(metrics_dict, dict) else None
            hbcm_allows_short = True
            hbcm_allows_long = True
            if isinstance(hbcm_meta, dict) and hbcm_meta.get("total_heavyweights", 0) > 0:
                hb_bulls = hbcm_meta.get("bullish_count", 0)
                hb_bears = hbcm_meta.get("bearish_count", 0)
                # Shorting requires at least 1 falling constituent and no more than 2 rising
                hbcm_allows_short = (hb_bears >= 1) and (hb_bulls <= 2)
                # Buying calls requires at least 1 rising constituent and no more than 2 falling
                hbcm_allows_long = (hb_bulls >= 1) and (hb_bears <= 2)

            is_reversal_alert = bool(
                atype in ("TOP_REVERSAL", "BOTTOM_REVERSAL")
                or any(
                    sig
                    in (
                        "INTRADAY_CAPITULATION_REVERSAL",
                        "INTRADAY_CAPITULATION_TOP",
                        "TOP_REVERSAL",
                        "BOTTOM_REVERSAL",
                        "FAILED_DAY_LOW_BREAKDOWN",
                        "FAILED_DAY_HIGH_BREAKOUT",
                        "PDL_DEMAND_REJECTION",
                        "PDH_SUPPLY_REJECTION",
                        "DAY_LOW_DEMAND_BOUNCE",
                        "DAY_HIGH_SUPPLY_REJECTION",
                    )
                    for sig in (
                        (metrics_dict.get("signals") if isinstance(metrics_dict, dict) else [])
                        or []
                    )
                )
                or "CAPITULATION" in (getattr(alert, "headline", "") or "").upper()
                or "REVERSAL" in (getattr(alert, "headline", "") or "").upper()
                or "BOUNCE" in (getattr(alert, "headline", "") or "").upper()
                or "SUPPLY REJECTION" in (getattr(alert, "headline", "") or "").upper()
                or "DEMAND REJECTION" in (getattr(alert, "headline", "") or "").upper()
            )

            # Verified structural reversal sweeps (TOP_REVERSAL, BOTTOM_REVERSAL, V-top/V-bottom capitulation)
            # fire at the inflection before a full 0.30% displacement develops; routine breakouts require displacement + HBCM.
            _has_explicit_rev = bool(
                is_reversal_alert
                or (
                    isinstance(metrics_dict, dict)
                    and (
                        metrics_dict.get("has_structural_sweep")
                        or metrics_dict.get("is_structural_reversal")
                    )
                )
            )
            bullish_decoupled = bool(
                _has_explicit_rev
                or (
                    hbcm_allows_long and (sym_bounce_from_low >= 0.30 or sym_above_vwap_pct >= 0.30)
                )
            )
            bearish_decoupled = bool(
                _has_explicit_rev
                or (
                    hbcm_allows_short and (sym_drop_from_high >= 0.30 or sym_below_vwap_pct >= 0.30)
                )
            )

            # Counter-benchmark short trap: Nifty is green (>= +0.15%) and holding above VWAP without active pullback
            if is_index_bearish and not is_index_bullish:
                n_pullback = float(metrics_dict.get("nifty_pullback_from_high", 0.0) or 0.0)
                nifty_bullish = (
                    (n_chg_f >= 0.15)
                    and (n_ltp >= n_vwap if (n_ltp > 0 and n_vwap > 0) else True)
                    and (n_pullback < 0.25)
                )
                if clean_sym != "NIFTY":
                    if nifty_bullish and not bearish_decoupled:
                        flags["macro_regime_aligned"] = False
                        flags["benchmark_regime_valid"] = False
                        return (
                            False,
                            f"Benchmark Divergence Trap: Cannot short {clean_sym} (PE/Short) while primary benchmark NIFTY 50 is bullish (+{n_chg_f:.2f}%, above VWAP). Counter-trend secondary index shorts face >80% trap rate.",
                            flags,
                        )
                else:
                    # Direct NIFTY short into bullish benchmark markup
                    if nifty_bullish and not bearish_decoupled:
                        flags["macro_regime_aligned"] = False
                        flags["benchmark_regime_valid"] = False
                        return (
                            False,
                            f"Benchmark Divergence Trap: Cannot short NIFTY (PE/Short) while NIFTY 50 is structurally bullish (+{n_chg_f:.2f}%, holding above VWAP). Disallow counter-trend index shorts into benchmark markup.",
                            flags,
                        )
            # Counter-benchmark long trap: Nifty is red (<= -0.15%) and trading below VWAP without active rebound
            elif is_index_bullish and not is_index_bearish:
                n_bounce = float(metrics_dict.get("nifty_bounce_from_low", 0.0) or 0.0)
                nifty_bearish = (
                    (n_chg_f <= -0.15)
                    and (n_ltp <= n_vwap if (n_ltp > 0 and n_vwap > 0) else True)
                    and (n_bounce < 0.25)
                )
                if clean_sym != "NIFTY":
                    if nifty_bearish and not bullish_decoupled:
                        flags["macro_regime_aligned"] = False
                        flags["benchmark_regime_valid"] = False
                        return (
                            False,
                            f"Benchmark Divergence Trap: Cannot buy calls on {clean_sym} (CE/Long) while primary benchmark NIFTY 50 is bearish ({n_chg_f:.2f}%, below VWAP). Counter-trend long bets face heavy market drag.",
                            flags,
                        )
                else:
                    # Direct NIFTY call into bearish benchmark markdown
                    if nifty_bearish and not bullish_decoupled:
                        flags["macro_regime_aligned"] = False
                        flags["benchmark_regime_valid"] = False
                        return (
                            False,
                            f"Benchmark Divergence Trap: Cannot buy calls on NIFTY (CE/Long) while NIFTY 50 is structurally bearish ({n_chg_f:.2f}%, trading below VWAP). Disallow counter-trend index calls into benchmark markdown.",
                            flags,
                        )

        is_test_runner = (
            ("PYTEST_CURRENT_TEST" in os.environ)
            or (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
        )

        # Heavyweight Locomotive Tug-of-War Gate for Bank Nifty / Bankex:
        from market.indices import get_index_polarization

        is_mocked_pol = getattr(get_index_polarization, "__module__", "") != "market.indices"
        if (
            (not is_test_runner or is_mocked_pol)
            and clean_sym in ("BANKNIFTY", "BANKEX")
            and vix_val
            and vix_val < 14.0
        ):
            try:
                pol = get_index_polarization("BANKNIFTY")
                if pol and pol.is_polarized and pol.regime == "TUG_OF_WAR_CHOP":
                    act_plan = getattr(alert, "actionable_plan", {}) or {}
                    act_str = str(
                        act_plan.get("action", "") if isinstance(act_plan, dict) else ""
                    ).upper()
                    pref_vehicle = str(getattr(alert, "preferred_vehicle", "") or "").upper()
                    if "SPREAD" not in act_str and pref_vehicle != "SPREAD_ONLY":
                        flags["heavyweight_confluence_valid"] = False
                        flags["mandate_defined_risk_spread"] = True
                        return (
                            False,
                            f"Locomotive Tug-of-War Veto: {pol.summary} Naked directional options in low-vol chop (VIX {vix_val:.1f}) suffer rapid theta decay; mandate defined-risk spread.",
                            flags,
                        )
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )

        # Heavyweight Breadth Confluence Matrix (HBCM) Gate for Index setups:
        hbcm_meta = metrics_dict.get("hbcm") if isinstance(metrics_dict, dict) else None

        # 1. Hard Invariant Veto: Overwhelming Locomotive Contradiction
        # Regardless of whether a setup is labeled a breakout, breakdown, or mean-reversion reversal,
        # an index trade CANNOT fight overwhelming constituent locomotives.
        # E.g. Shorting when 0 heavyweights are falling or >=4 are bullish, or buying calls when 0 are rising.
        if isinstance(hbcm_meta, dict) and hbcm_meta.get("total_heavyweights", 0) > 0:
            hb_bulls = hbcm_meta.get("bullish_count", 0)
            hb_bears = hbcm_meta.get("bearish_count", 0)
            if is_index_bearish:
                # Structural reversal signals (capitulation top, failed breakouts,
                # supply zone sweeps) fire precisely when heavyweights are topping.
                # HBCM breadth is a lagging indicator at these inflection points — do NOT
                # apply the hard 0-locomotive veto to recognized structural reversals.
                if not is_reversal_or_displacement and (hb_bears == 0 or hb_bulls >= 4):
                    flags["heavyweight_confluence_valid"] = False
                    return (
                        False,
                        f"HBCM Locomotive Contradiction Veto: Cannot short {clean_sym} when constituent heavyweights are overwhelmingly bullish ({hb_bulls}/5 bullish, {hb_bears} bearish). Disallow put setups fighting index locomotive drivers.",
                        flags,
                    )
                if is_reversal_or_displacement and hb_bulls >= 3:
                    flags["heavyweight_confluence_valid"] = False
                    return (
                        False,
                        f"HBCM Locomotive Contradiction Veto: Mean-reversion short on {clean_sym} lacks constituent backing ({hb_bulls}/5 heavyweights still bullish above VWAP). Requires at least 3 heavyweights failing or neutral.",
                        flags,
                    )
            elif is_index_bullish:
                # Structural reversal signals (V-bottom capitulation, failed breakdowns,
                # demand zone sweeps) fire precisely when heavyweights are inflecting.
                # HBCM breadth is a lagging indicator at these inflection points — do NOT
                # apply the hard 0-locomotive veto to recognized structural reversals.
                if not is_reversal_or_displacement and (hb_bulls == 0 or hb_bears >= 4):
                    flags["heavyweight_confluence_valid"] = False
                    return (
                        False,
                        f"HBCM Locomotive Contradiction Veto: Cannot buy calls on {clean_sym} when constituent heavyweights are overwhelmingly bearish ({hb_bears}/5 bearish, {hb_bulls} bullish). Disallow call setups fighting index locomotive drivers.",
                        flags,
                    )
                if is_reversal_or_displacement and hb_bears >= 3:
                    flags["heavyweight_confluence_valid"] = False
                    return (
                        False,
                        f"HBCM Locomotive Contradiction Veto: Mean-reversion long on {clean_sym} lacks constituent backing ({hb_bears}/5 heavyweights still bearish below VWAP). Requires at least 3 heavyweights expanding or neutral.",
                        flags,
                    )

        # 2. Strict Confluence Gate for Breakouts/Breakdowns/Momentum:
        is_breakout_type = (
            atype
            in (
                "BREAKOUT",
                "ORB_BREAKOUT",
                "ORB_BREAKDOWN",
                "OPTIONS_MOMENTUM",
            )
            or any("BREAKOUT" in s or "BREAKDOWN" in s or "THRUST" in s for s in active_signals)
            or (
                atype in ("INDEX_CALL_SETUP", "INDEX_PUT_SETUP", "GAMMA_BLAST")
                and not is_reversal_or_displacement
            )
        )
        if is_breakout_type:
            if isinstance(hbcm_meta, dict):
                if hbcm_meta.get("hbcm_bypassed") or hbcm_meta.get("confluence_pass"):
                    flags["heavyweight_confluence_valid"] = True
                elif (
                    hbcm_meta.get("total_heavyweights", 0) > 0
                    and hbcm_meta.get("confluence_pass") is False
                ):
                    is_thrust_or_momentum = bool(
                        (metrics_dict or {}).get("is_institutional_thrust")
                        or (metrics_dict or {}).get("is_explosive_momentum")
                        or ((metrics_dict or {}).get("roc_momentum") or {}).get("is_accelerating")
                    )
                    # Leader-led VWAP acceptance override (RCA 2026-12-23 SENSEX +432 pt rally):
                    # When spot is clearly accepting >= 0.15% on the aligned side of VWAP AND
                    # at least 2 heavyweight leaders align (with <= 1 opposing), downgrade to
                    # conditional/reduced-size instead of hard-killing the entire move.
                    _u_sp_hb = float(
                        getattr(alert, "underlying_spot", 0.0)
                        or (metrics_dict or {}).get("spot")
                        or 0.0
                    )
                    _u_vw_hb = float((metrics_dict or {}).get("vwap") or 0.0)
                    _vwap_accepted_hb = bool(
                        _u_sp_hb > 0
                        and _u_vw_hb > 0
                        and (
                            (_u_sp_hb >= _u_vw_hb * 1.0015)
                            if is_index_bullish
                            else (_u_sp_hb <= _u_vw_hb * 0.9985)
                        )
                    )
                    _aligned_cnt_hb = int(
                        hbcm_meta.get("bullish_count" if is_index_bullish else "bearish_count") or 0
                    )
                    _opposed_cnt_hb = int(
                        hbcm_meta.get("bearish_count" if is_index_bullish else "bullish_count") or 0
                    )
                    is_leader_vwap_pass = bool(
                        _vwap_accepted_hb and _aligned_cnt_hb >= 2 and _opposed_cnt_hb <= 1
                    )
                    if is_thrust_or_momentum or is_leader_vwap_pass:
                        logger.info(
                            f"[AlertScrutiny] Heavyweight breadth override for {clean_sym} ({alert.direction}): "
                            f"{'Order-flow thrust / ROC acceleration' if is_thrust_or_momentum else f'Leader-led VWAP acceptance ({_aligned_cnt_hb} aligned, {_opposed_cnt_hb} opposed)'} confirmed."
                        )
                        flags["heavyweight_confluence_valid"] = True
                        if is_leader_vwap_pass and not is_thrust_or_momentum:
                            flags["hbcm_leader_reduced_size"] = True
                            if isinstance(metrics_dict, dict):
                                metrics_dict["hbcm_leader_reduced_size"] = True
                    else:
                        flags["heavyweight_confluence_valid"] = False
                        rej_msg = (
                            hbcm_meta.get("rejection_reason")
                            or "HBCM Veto: <4/5 heavyweights aligned with index breakout"
                        )
                        return (False, f"HBCM Confluence Veto: {rej_msg}", flags)
            elif not is_test_runner:
                try:
                    from engine.hbcm import evaluate_hbcm

                    _is_thrust = bool(
                        (metrics_dict or {}).get("is_institutional_thrust")
                        or (metrics_dict or {}).get("is_explosive_momentum")
                        or ((metrics_dict or {}).get("roc_momentum") or {}).get("is_accelerating")
                    )
                    target_dir = "BULLISH" if is_index_bullish else "BEARISH"
                    hbcm_eval = evaluate_hbcm(
                        clean_sym, target_dir, allow_weighted_fallback=_is_thrust
                    )
                    if hbcm_eval.total_heavyweights > 0 and not hbcm_eval.confluence_pass:
                        _u_sp_hb2 = float(
                            getattr(alert, "underlying_spot", 0.0)
                            or (metrics_dict or {}).get("spot")
                            or 0.0
                        )
                        _u_vw_hb2 = float((metrics_dict or {}).get("vwap") or 0.0)
                        _vwap_ok_hb2 = bool(
                            _u_sp_hb2 > 0
                            and _u_vw_hb2 > 0
                            and (
                                (_u_sp_hb2 >= _u_vw_hb2 * 1.0015)
                                if is_index_bullish
                                else (_u_sp_hb2 <= _u_vw_hb2 * 0.9985)
                            )
                        )
                        _al_hb2 = int(
                            getattr(
                                hbcm_eval,
                                "bullish_count" if is_index_bullish else "bearish_count",
                                0,
                            )
                            or 0
                        )
                        _op_hb2 = int(
                            getattr(
                                hbcm_eval,
                                "bearish_count" if is_index_bullish else "bullish_count",
                                0,
                            )
                            or 0
                        )
                        _leader_vwap_ok2 = bool(_vwap_ok_hb2 and _al_hb2 >= 2 and _op_hb2 <= 1)
                        if _is_thrust or _leader_vwap_ok2:
                            logger.info(
                                f"[AlertScrutiny] Heavyweight breadth override for {clean_sym} ({target_dir}): "
                                f"{'Thrust / momentum active' if _is_thrust else f'Leader-led VWAP acceptance ({_al_hb2} aligned, {_op_hb2} opposed)'}."
                            )
                            flags["heavyweight_confluence_valid"] = True
                            if _leader_vwap_ok2 and not _is_thrust:
                                flags["hbcm_leader_reduced_size"] = True
                                if isinstance(metrics_dict, dict):
                                    metrics_dict["hbcm_leader_reduced_size"] = True
                        else:
                            flags["heavyweight_confluence_valid"] = False
                            return (
                                False,
                                f"HBCM Confluence Veto: {hbcm_eval.rejection_reason}",
                                flags,
                            )
                except Exception as e_hbcm:
                    logger.debug(f"[AlertScrutiny] HBCM evaluation bypassed: {e_hbcm}")

        # Off-Cycle Weekend Theta Bleed Gate:
        alert_dt = scrutiny_facade().datetime.now(IST)
        if getattr(alert, "created_at", None):
            try:
                clean_ts = alert.created_at.replace(" IST", "").strip()
                alert_dt = scrutiny_facade().datetime.fromisoformat(clean_ts).replace(tzinfo=IST)
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )

    # 14d. Opening Auction Discovery Sanctity Filter (09:15–09:25 IST):
    # In the first 10 minutes of equity/options sessions, opening spread volatility,
    # overnight inventory rebalancing, and unanchored VWAP cause elevated whipsaw risk.
    # Routine breakouts require confirmed institutional volume (RVOL >= 2.0x or is_institutional_thrust)
    # to prevent opening false break stops (RCA: 40 opening chop post-mortems).
    _is_non_intraday_14d = atype in (
        "SWING_INFLECTION",
        "PRE_INFLECTION_DRYUP",
        "MULTIBAGGER",
        "RRG_SECTOR_ROTATION",
        "INDEX_POSITIONAL_SPREAD",
    ) or (
        time_horizon
        in (
            "DAILY",
            "WEEKLY",
            "POSITIONAL",
            "LONG_TERM",
            "MULTIBAGGER",
        )
        and atype != "STAGE_1_TO_2_EXPANSION"
    )
    is_opening_auction_window = (
        (dtime(9, 15) <= alert_time < dtime(9, 25))
        and not is_non_equity_desk
        and not _is_non_intraday_14d
    )
    enforce_opening_auction = os.environ.get("ENFORCE_OPENING_AUCTION_GATE") == "1"
    if is_opening_auction_window and (not is_test_runner or enforce_opening_auction):
        rvol_curr = float(
            (metrics_dict or {}).get("rvol", 0.0)
            or (metrics_dict or {}).get("tod_rvol", 0.0)
            or (metrics_dict or {}).get("futures_rvol", 0.0)
            or 0.0
        )
        opt_vol_oi = float((metrics_dict or {}).get("vol_oi_ratio", 0.0) or 0.0)
        is_thrust = bool(
            (metrics_dict or {}).get("is_institutional_thrust", False)
            or (metrics_dict or {}).get("institutional_thrust", False)
            or opt_vol_oi >= 1.5
        )
        # Cash index spot feeds do not carry exchange traded volume (rvol_curr == 0.0).
        # Only apply the < 2.0x volume veto to equities or to indices with measurable RVOL > 0.
        spot_volume_absent_index = bool(is_index or is_index_sym) and rvol_curr <= 0.0
        if not spot_volume_absent_index and rvol_curr < 2.0 and not is_thrust:
            flags["opening_auction_safe"] = False
            return (
                False,
                f"Opening Auction Discovery Veto: {sym} triggered at {alert_time.strftime('%H:%M:%S')} (< 09:25 IST) with ordinary volume (RVOL={rvol_curr:.1f}x < 2.0x). Breakout requires confirmed institutional thrust (RVOL >= 2.0x) or post-09:25 VWAP anchoring to avoid opening auction whipsaw.",
                flags,
            )
    flags["opening_auction_safe"] = True

    # 14e. Late-Session Exhaustion & MIS Square-Off Gate (Post-15:05 IST):
    # Prevent new intraday momentum alerts right before MIS auto-square-off (15:15 IST).
    is_intraday_momentum = time_horizon in ("INTRADAY", "SCALP", "INTRADAY_SCALP_ONLY") and (
        atype
        in (
            "INTRADAY_EQUITY",
            "INTRADAY_MOVER_SPARK",
            "INTRADAY_BREAKDOWN_SPARK",
            "SCALP",
        )
        or "ORB" in atype
    )
    if is_intraday_momentum and not is_non_equity_desk:
        from market.rule_schedule import (
            cash_continuous_close,
            derivative_close,
            intraday_entry_cutoff,
        )

        _dt_ref = scrutiny_facade().datetime.now(IST)
        if getattr(alert, "created_at", None):
            try:
                _clean_c = str(alert.created_at).replace(" IST", "").strip()
                _dt_ref = scrutiny_facade().datetime.fromisoformat(_clean_c)
                if _dt_ref.tzinfo is None:
                    _dt_ref = _dt_ref.replace(tzinfo=IST)
            except Exception as e_dt:
                logger.debug(f"[AlertScrutiny] Late-session date parse fallback: {e_dt}")
        _alert_d = _dt_ref.date()
        _seg_up = str(getattr(alert, "segment", "") or "").upper()
        _is_deriv_mom = (
            "FNO" in _seg_up
            or "NFO" in _seg_up
            or "BFO" in _seg_up
            or bool(getattr(alert, "contract_symbol", None))
        )
        if _is_deriv_mom:
            _mom_close = derivative_close(_alert_d)
        else:
            _cas_elig = False
            try:
                from market.instruments import is_derivative_eligible

                _cas_elig = bool(is_derivative_eligible(sym))
            except Exception:
                _cas_elig = False
            _mom_close = cash_continuous_close(_alert_d, cas_eligible=_cas_elig)
        _sq_cutoff = intraday_entry_cutoff(_alert_d, is_derivative=_is_deriv_mom)
        _late_start = dtime(15, 20) if _sq_cutoff >= dtime(15, 30) else dtime(15, 5)
        if _late_start <= alert_time <= _mom_close:
            flags["velocity_sustainable"] = False
            return (
                False,
                f"Late-Session Exhaustion Gate: {sym} triggered post-{_late_start.strftime('%H:%M')} IST ({alert_time.strftime('%H:%M:%S')}). Intraday MIS auto-square-off cutoff ({_sq_cutoff.strftime('%H:%M')} IST) prevents disciplined risk management.",
                flags,
            )
    if "alert_time" in locals():
        ctx.alert_time = locals()["alert_time"]
    if "atype" in locals():
        ctx.atype = locals()["atype"]
    if "clean_sym" in locals():
        ctx.clean_sym = locals()["clean_sym"]
    if "direction" in locals():
        ctx.direction = locals()["direction"]
    if "flags" in locals():
        ctx.flags = locals()["flags"]
    if "is_index" in locals():
        ctx.is_index = locals()["is_index"]
    if "is_non_equity_desk" in locals():
        ctx.is_non_equity_desk = locals()["is_non_equity_desk"]
    if "metrics_dict" in locals():
        ctx.metrics_dict = locals()["metrics_dict"]
    if "s" in locals():
        ctx.s = locals()["s"]
    if "sym" in locals():
        ctx.sym = locals()["sym"]
    if "time_horizon" in locals():
        ctx.time_horizon = locals()["time_horizon"]
    return True, "", flags
