"""
engine/pipeline/gates/benchmark_macro_equity.py — Deterministic Tier-1 scrutiny gate module.
"""

from __future__ import annotations

import logging
import os

from engine.pipeline.gates._facade import scrutiny_facade
from engine.pipeline.gates.context import Tier1Context

logger = logging.getLogger("engine.alert_scrutiny")


def run_benchmark_macro_equity_gates(ctx: Tier1Context) -> tuple[bool, str, dict[str, bool]]:
    """Run deterministic Tier-1 benchmark_macro_equity validation gates."""
    self = ctx.auditor
    alert = ctx.alert
    atype = ctx.atype
    clean_sym = ctx.clean_sym
    direction = ctx.direction
    exch_str = ctx.exch_str
    flags = ctx.flags
    is_test_runner = ctx.is_test_runner
    metrics_dict = ctx.metrics_dict
    opt_vol = ctx.opt_vol
    rvol_val = ctx.rvol_val
    seg_str = ctx.seg_str
    # 14. Macro Benchmark Gravitational Veto (NIFTY 50 Intraday Regime Alignment):
    # When NIFTY is in structural markdown (< VWAP & change <= -0.35%), individual equity breakouts
    # carry >75% failure rates due to index gravitational drag.
    # Conversely, in a runaway markup (> VWAP & change >= +0.40%), short equity breakdowns have high short squeeze risk.
    is_index = clean_sym in (
        "NIFTY",
        "NIFTY 50",
        "BANKNIFTY",
        "FINNIFTY",
        "MIDCPNIFTY",
        "SENSEX",
        "BANKEX",
    )
    exch_str = str(
        getattr(alert, "exchange", "") or (alert.get("exchange") if isinstance(alert, dict) else "")
    ).upper()
    seg_str = str(
        getattr(alert, "segment", "") or (alert.get("segment") if isinstance(alert, dict) else "")
    ).upper()
    is_non_equity_desk = (
        exch_str in ("MCX", "CDS", "CRYPTO", "BINANCE", "DERIBIT")
        or seg_str in ("COMMODITY", "CURRENCY", "CRYPTO")
        or clean_sym.endswith("USDT")
        or clean_sym
        in (
            "CRUDEOIL",
            "CRUDEOILM",
            "NATURALGAS",
            "NATGASMINI",
            "GOLD",
            "GOLDM",
            "SILVER",
            "SILVERM",
            "COPPER",
            "ZINC",
            "ALUMINIUM",
            "LEAD",
            "NICKEL",
        )
    )
    is_commodity_or_curr = is_non_equity_desk

    if not is_index and not is_commodity_or_curr:
        is_test_runner = (
            os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
        )
        nifty_data = metrics_dict.get("nifty_regime") if isinstance(metrics_dict, dict) else None
        nifty_change = None
        nifty_below_vwap = None

        if isinstance(nifty_data, dict):
            nifty_change = nifty_data.get("change_pct")
            nifty_below_vwap = nifty_data.get("is_below_vwap")
        elif isinstance(metrics_dict, dict):
            if "nifty_change_pct" in metrics_dict:
                nifty_change = metrics_dict["nifty_change_pct"]
            if "nifty_below_vwap" in metrics_dict:
                nifty_below_vwap = metrics_dict["nifty_below_vwap"]

        # If benchmark context wasn't passed directly, resolve via stream-first get_quote
        if nifty_change is None and not is_test_runner:
            try:
                n_ltp, n_vwap, n_chg = scrutiny_facade()._extract_nifty50_snapshot(ws_only=False)
                if n_ltp > 0 and n_chg is not None:
                    nifty_change = n_chg
                    nifty_below_vwap = (n_ltp < n_vwap) if n_vwap > 0 else (n_chg < 0)
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )

        if nifty_change is None and not is_test_runner:
            try:
                from market.indices import get_index

                idx_snap = get_index("NIFTY 50") or get_index("NIFTY")
                if idx_snap and getattr(idx_snap, "change_pct", None) is not None:
                    nifty_change = float(idx_snap.change_pct)
                    nifty_below_vwap = (
                        (idx_snap.ltp < idx_snap.vwap)
                        if getattr(idx_snap, "vwap", 0.0) > 0
                        else (nifty_change < 0)
                    )
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )

        if nifty_change is not None:
            try:
                n_chg_f = float(nifty_change)
                flags["nifty_change_pct"] = n_chg_f
                is_nifty_markdown = (n_chg_f <= -0.35) and (nifty_below_vwap is not False)
                is_nifty_markup = (n_chg_f >= 0.40) and (nifty_below_vwap is False)

                # Defensive sector check (Pharma & FMCG can decouple during market sell-offs)
                sec_name = str(
                    (
                        metrics_dict.get("sector_name") or metrics_dict.get("sector")
                        if isinstance(metrics_dict, dict)
                        else ""
                    )
                    or getattr(alert, "sector_name", "")
                    or getattr(alert, "sector", "")
                ).upper()
                rrg_quad = str(
                    (metrics_dict.get("rrg_quadrant") if isinstance(metrics_dict, dict) else "")
                    or getattr(alert, "rrg_quadrant", "")
                ).upper()
                # Institutional Decoupler Recognition (SEPA / Outperforming Leaders):
                # A stock with massive independent institutional participation, high RVOL, or explosive option volume
                # is an institutional leader decoupling from market drag (e.g. SWIGGY +4.16%, Call +254%).
                vol_oi_val = float((metrics_dict or {}).get("vol_oi_ratio", 0.0) or 0.0)
                opt_vol = int((metrics_dict or {}).get("volume", 0) or 0)
                opt_pch = float(
                    (metrics_dict or {}).get("pchange", 0.0)
                    or (metrics_dict or {}).get("option_pchange", 0.0)
                    or (metrics_dict or {}).get("opt_pchange", 0.0)
                    or 0.0
                )
                spot_chg = float(
                    (metrics_dict or {}).get("spot_change_pct", 0.0)
                    or (metrics_dict or {}).get("change_pct", 0.0)
                    or 0.0
                )
                rvol_val = float(
                    (metrics_dict or {}).get("rvol", 0.0)
                    or (metrics_dict or {}).get("tod_rvol", 0.0)
                    or 0.0
                )

                # Explicit decoupler tag from upstream scan engine (highest precedence)
                upstream_decoupler_tag = str(
                    getattr(alert, "decoupler_status", "")
                    or (metrics_dict or {}).get("decoupler_status", "")
                    or ""
                ).upper()
                is_upstream_decoupler = upstream_decoupler_tag == "VERIFIED_DECOUPLER"

                is_defensive_leader = bool(
                    any(d in sec_name for d in ("PHARMA", "FMCG", "HEALTH", "CONSUMER"))
                    and (spot_chg >= 0.5 or rrg_quad in ("LEADING", "IMPROVING"))
                )
                is_options_surge_decoupler = bool(
                    vol_oi_val >= 2.0 and opt_vol >= 3000 and (opt_pch >= 20.0 or spot_chg >= 1.5)
                )
                is_equity_momentum_decoupler = bool(
                    spot_chg >= 2.0 and (rvol_val >= 1.8 or rrg_quad in ("LEADING", "IMPROVING"))
                )
                is_rrg_momentum_decoupler = bool(
                    rrg_quad in ("LEADING", "IMPROVING") and (spot_chg >= 1.0 or rvol_val >= 1.5)
                )
                sec_rs_val = float((metrics_dict or {}).get("sector_rs", 0.0) or 0.0)
                sec_chg_val = float((metrics_dict or {}).get("sector_change_pct", 0.0) or 0.0)
                is_thematic_decoupler = bool(
                    any(
                        d in sec_name
                        for d in (
                            "DEFENCE",
                            "RAIL",
                            "ENERGY",
                            "CAPITAL",
                            "INFRA",
                            "EMS",
                            "TECH",
                            "SOLAR",
                            "CONSUMER",
                        )
                    )
                    and spot_chg >= 1.5
                    and (sec_rs_val >= 0.80 or sec_chg_val >= 0.20 or rvol_val >= 2.0)
                )

                is_opening_drive_decoupler = bool(
                    (
                        atype in ("OPENING_DRIVE", "OPENING_DRIVE_IGNITION")
                        or (metrics_dict or {}).get("setup") == "OPENING_DRIVE"
                    )
                    and (
                        (metrics_dict or {}).get("open_pattern") in ("OPEN_EQUALS_LOW", "OPEN_LOW")
                        or (metrics_dict or {}).get("open_low_matched") is True
                    )
                    and (
                        rvol_val >= 1.5
                        or float((metrics_dict or {}).get("rvol", 0.0) or 0.0) >= 1.5
                    )
                    and (
                        spot_chg >= 0.4
                        or float((metrics_dict or {}).get("day_change_pct", 0.0) or 0.0) >= 0.4
                        or float((metrics_dict or {}).get("opening_range_pct", 0.0) or 0.0) >= 0.35
                    )
                )

                is_high_rvol_breakout_decoupler = bool(
                    rvol_val >= 2.0
                    and (
                        float((metrics_dict or {}).get("range_pct", 0.0) or 0.0) >= 0.8
                        or spot_chg >= 0.8
                        or float((metrics_dict or {}).get("day_change_pct", 0.0) or 0.0) >= 0.8
                    )
                )

                is_trend_pullback_decoupler = bool(
                    (
                        atype
                        in (
                            "TREND_DAY_PULLBACK",
                            "trend-pullback",
                            "SMC_OB_RETEST",
                            "PRE_INFLECTION_DRYUP",
                        )
                        or getattr(alert, "is_pullback_or_absorption", False)
                    )
                    and (
                        rvol_val >= 1.0
                        or float((metrics_dict or {}).get("rvol", 0.0) or 0.0) >= 1.0
                    )
                    and (sec_rs_val >= 0.40 or sec_chg_val >= 0.0 or is_defensive_leader)
                )

                is_verified_decoupler = bool(
                    is_upstream_decoupler
                    or is_opening_drive_decoupler
                    or is_high_rvol_breakout_decoupler
                    or is_defensive_leader
                    or is_options_surge_decoupler
                    or is_equity_momentum_decoupler
                    or is_rrg_momentum_decoupler
                    or is_thematic_decoupler
                    or is_trend_pullback_decoupler
                )

                # Bullish equity alert during severe NIFTY markdown:
                if (
                    direction in ("BULLISH", "LONG", "BUY")
                    or (atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "CE")
                ) and is_nifty_markdown:
                    if not is_verified_decoupler:
                        flags["macro_regime_aligned"] = False
                        flags["benchmark_regime_valid"] = False
                        return (
                            False,
                            f"Benchmark Gravitational Veto: NIFTY 50 in structural markdown ({n_chg_f:.2f}%, below VWAP). Bullish equity breakouts face >75% failure probability during market sell-offs. Mandate short/put setups or leading defensive decouplers.",
                            flags,
                        )
                    else:
                        flags["benchmark_regime_valid"] = True
                        flags["decoupler_status"] = "VERIFIED_DECOUPLER"
                        if isinstance(metrics_dict, dict):
                            metrics_dict["decoupler_status"] = "VERIFIED_DECOUPLER"

                # Bearish equity alert during strong NIFTY markup:
                if (
                    direction in ("BEARISH", "SHORT", "SELL")
                    or (atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "PE")
                ) and is_nifty_markup:
                    is_short_breakdown_decoupler = bool(
                        is_upstream_decoupler
                        or rrg_quad == "LAGGING"
                        or (
                            (
                                atype in ("OPENING_DRIVE", "OPENING_DRIVE_IGNITION")
                                or (metrics_dict or {}).get("setup") == "OPENING_DRIVE"
                            )
                            and (
                                (metrics_dict or {}).get("open_pattern")
                                in ("OPEN_EQUALS_HIGH", "OPEN_HIGH")
                                or (metrics_dict or {}).get("open_high_matched") is True
                            )
                            and (
                                rvol_val >= 1.5
                                or float((metrics_dict or {}).get("rvol", 0.0) or 0.0) >= 1.5
                            )
                        )
                        or (
                            vol_oi_val >= 2.0
                            and opt_vol >= 3000
                            and (opt_pch >= 20.0 or spot_chg <= -1.5)
                        )
                        or (
                            (
                                atype
                                in (
                                    "TREND_DAY_PULLBACK",
                                    "trend-pullback",
                                    "SMC_OB_RETEST",
                                    "PRE_INFLECTION_DRYUP",
                                )
                                or getattr(alert, "is_pullback_or_absorption", False)
                            )
                            and (
                                rvol_val >= 1.0
                                or float((metrics_dict or {}).get("rvol", 0.0) or 0.0) >= 1.0
                            )
                            and (sec_rs_val <= -0.40 or rrg_quad == "LAGGING")
                        )
                        or (spot_chg <= -2.0 and (rvol_val >= 1.8 or rrg_quad == "LAGGING"))
                    )
                    if not is_short_breakdown_decoupler:
                        flags["macro_regime_aligned"] = False
                        flags["benchmark_regime_valid"] = False
                        return (
                            False,
                            f"Benchmark Gravitational Veto: NIFTY 50 in strong structural markup (+{n_chg_f:.2f}%, above VWAP). Short equity breakdowns have high short-covering squeeze risk.",
                            flags,
                        )
                    else:
                        flags["benchmark_regime_valid"] = True
                        flags["decoupler_status"] = "VERIFIED_DECOUPLER"
                        if isinstance(metrics_dict, dict):
                            metrics_dict["decoupler_status"] = "VERIFIED_DECOUPLER"

            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )
    flags["macro_regime_aligned"] = True
    flags.setdefault("benchmark_regime_valid", True)
    if "atype" in locals():
        ctx.atype = locals()["atype"]
    if "clean_sym" in locals():
        ctx.clean_sym = locals()["clean_sym"]
    if "direction" in locals():
        ctx.direction = locals()["direction"]
    if "flags" in locals():
        ctx.flags = locals()["flags"]
    if "is_commodity_or_curr" in locals():
        ctx.is_commodity_or_curr = locals()["is_commodity_or_curr"]
    if "is_index" in locals():
        ctx.is_index = locals()["is_index"]
    if "is_non_equity_desk" in locals():
        ctx.is_non_equity_desk = locals()["is_non_equity_desk"]
    if "is_test_runner" in locals():
        ctx.is_test_runner = locals()["is_test_runner"]
    if "metrics_dict" in locals():
        ctx.metrics_dict = locals()["metrics_dict"]
    if "n_chg" in locals():
        ctx.n_chg = locals()["n_chg"]
    if "n_chg_f" in locals():
        ctx.n_chg_f = locals()["n_chg_f"]
    if "n_ltp" in locals():
        ctx.n_ltp = locals()["n_ltp"]
    if "n_vwap" in locals():
        ctx.n_vwap = locals()["n_vwap"]
    if "rvol_val" in locals():
        ctx.rvol_val = locals()["rvol_val"]
    return True, "", flags
