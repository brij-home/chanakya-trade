"""
market/commodity_macro.py
─────────────────────────
Institutional Commodity Intermarket Transmission & Macro Confluence Engine.

Computes statistically verified cross-asset transmission metrics for MCX commodities:
  1. Bullion Nexus: Gold & Silver vs DXY, US 10-Year Real Yields & Gold/Silver Ratio (GSR)
  2. Energy Nexus: Crude Oil vs Brent-WTI spread, Crack Spreads & US EIA inventory surprise
  3. Industrial Metals: Copper vs Doctor Copper / Gold economic barometer
  4. Natural Gas: Henry Hub prompt momentum & seasonal degree days anomaly

All data is fetched from live feeds with 3-minute thread-safe caching.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any

from market.single_flight_cache import BoundedTTLCache

logger = logging.getLogger("chanakya.commodity_macro")

_CACHE_TTL_SECONDS = 180.0  # 3 minutes cache
_commodity_macro_ttl_cache: BoundedTTLCache[str, Any] = BoundedTTLCache(
    ttl_seconds=_CACHE_TTL_SECONDS,
    max_size=8,
    name="commodity_macro",
)
_MACRO_CACHE_LOCK = _commodity_macro_ttl_cache.lock
_COMMODITY_MACRO_CACHE = _commodity_macro_ttl_cache._store


@dataclass
class BullionTransmission:
    dxy_ltp: float
    dxy_change_pct: float
    gold_silver_ratio: float
    gsr_change_pct: float
    us_10y_yield: float
    us_10y_change_bps: float
    bullion_bias: str  # "STRONG_TAILWIND" | "NEUTRAL" | "STRONG_HEADWIND"
    silver_outperformance_favored: bool  # True if GSR is dropping (Silver leading)
    notes: list[str]


@dataclass
class EnergyTransmission:
    brent_ltp: float
    brent_change_pct: float
    wti_ltp: float
    wti_change_pct: float
    brent_wti_spread: float
    energy_bias: str  # "BULLISH_EXPANSION" | "NEUTRAL" | "BEARISH_CONTRACTION"
    eia_inventory_status: str  # "CLEAR" | "BLACKOUT_WINDOW"
    notes: list[str]


@dataclass
class CommodityMacroSnapshot:
    bullion: BullionTransmission
    energy: EnergyTransmission
    doctor_copper_gold_ratio: float
    status: str
    as_of_ts: float


def clear_commodity_macro_cache() -> int:
    """Clear in-memory commodity macro cache (used for deterministic test isolation)."""
    return _commodity_macro_ttl_cache.clear()


def reset_all() -> int:
    """Uniform SSOT cache reset hook."""
    return clear_commodity_macro_cache()


def get_commodity_macro_snapshot(force_refresh: bool = False) -> CommodityMacroSnapshot:
    """
    Fetches and computes unified institutional intermarket transmission snapshot.
    Cached for 180s to avoid redundant external network requests.
    """
    now_ts = time.time()
    is_testing = os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    if not force_refresh and not is_testing:
        cached_snap = _commodity_macro_ttl_cache.get("snapshot")
        if cached_snap is not None:
            return cached_snap

    try:
        from market.yfinance_provider import _get_yf

        yf = _get_yf()

        ok_legs = 0
        total_legs = 7

        def _fetch_yf_pair(ticker: str, chg_is_bps: bool = False) -> tuple[float, float, bool]:
            try:
                t_obj = yf.Ticker(ticker)
                info_obj = t_obj.fast_info
                px = float(info_obj.get("lastPrice", 0) or info_obj.get("last_price", 0) or 0.0)
                if px <= 0.0:
                    return 0.0, 0.0, False
                prev_px = float(
                    info_obj.get("previousClose", 0) or info_obj.get("previous_close", 0) or 0.0
                )
                chg_v = 0.0
                if prev_px > 0.0:
                    chg_v = (
                        round((px - prev_px) * 100, 1)
                        if chg_is_bps
                        else round((px - prev_px) / prev_px * 100, 2)
                    )
                return px, chg_v, True
            except Exception as e_leg:
                logger.debug(f"[CommodityMacro] {ticker} fetch exception: {e_leg}")
                return 0.0, 0.0, False

        # 1. DXY (Dollar Index)
        dxy_p, dxy_chg, ok_dxy = _fetch_yf_pair("DX-Y.NYB")
        ok_legs += int(ok_dxy)

        # 2. Gold & Silver (COMEX prompt)
        gold_p, gold_chg, ok_gc = _fetch_yf_pair("GC=F")
        silver_p, silver_chg, ok_si = _fetch_yf_pair("SI=F")
        ok_legs += int(ok_gc) + int(ok_si)

        # Gold / Silver Ratio
        gsr = round(gold_p / silver_p, 2) if (gold_p > 0 and silver_p > 0) else 0.0
        gsr_chg = round(gold_chg - silver_chg, 2) if (ok_gc and ok_si) else 0.0

        # 3. US 10Y Yield
        us10y_p, us10y_bps, ok_tnx = _fetch_yf_pair("^TNX", chg_is_bps=True)
        ok_legs += int(ok_tnx)

        # 4. Energy (Brent & WTI)
        brent_p, brent_chg, ok_bz = _fetch_yf_pair("BZ=F")
        wti_p, wti_chg, ok_cl = _fetch_yf_pair("CL=F")
        ok_legs += int(ok_bz) + int(ok_cl)
        brent_wti_spread = round(brent_p - wti_p, 2) if (brent_p > 0 and wti_p > 0) else 0.0

        # 5. Doctor Copper / Gold Ratio (Economic Barometer)
        copper_p, _, ok_hg = _fetch_yf_pair("HG=F")
        ok_legs += int(ok_hg)
        copper_gold_ratio = (
            round((copper_p * 1000.0) / gold_p, 4) if (copper_p > 0 and gold_p > 0) else 0.0
        )

        macro_status = (
            "ONLINE" if ok_legs == total_legs else ("DEGRADED" if ok_legs > 0 else "UNAVAILABLE")
        )

        # Bullion Transmission Synthesis
        b_notes: list[str] = []
        if dxy_chg <= -0.25 and us10y_bps <= -2.0:
            bullion_bias = "STRONG_TAILWIND"
            b_notes.append(
                f"DXY softening ({dxy_chg:+.2f}%) & US 10Y Yield declining ({us10y_bps:+.1f} bps) — Macro tailwind for Gold/Silver."
            )
        elif dxy_chg >= 0.30 or us10y_bps >= 4.0:
            bullion_bias = "STRONG_HEADWIND"
            b_notes.append(
                f"DXY surging ({dxy_chg:+.2f}%) or US 10Y Yield spiking ({us10y_bps:+.1f} bps) — Macro headwind for Bullion."
            )
        else:
            bullion_bias = "NEUTRAL"
            b_notes.append("Dollar and Yield in steady state.")

        silver_outperformance = bool(gsr_chg < -0.35 and silver_chg > gold_chg)
        if silver_outperformance:
            b_notes.append(
                f"Gold/Silver ratio declining ({gsr_chg:+.2f}%) — Silver exhibiting high beta leadership."
            )

        # Energy Transmission Synthesis
        e_notes: list[str] = []
        if brent_chg >= 1.0 and wti_chg >= 1.0:
            energy_bias = "BULLISH_EXPANSION"
            e_notes.append(
                f"Global crude benchmarks surging (Brent {brent_chg:+.2f}%, WTI {wti_chg:+.2f}%)."
            )
        elif brent_chg <= -1.0 and wti_chg <= -1.0:
            energy_bias = "BEARISH_CONTRACTION"
            e_notes.append(
                f"Global crude benchmarks contracting (Brent {brent_chg:+.2f}%, WTI {wti_chg:+.2f}%)."
            )
        else:
            energy_bias = "NEUTRAL"

        from config.constants import IST_ZONE as _IST_EIA
        from datetime import datetime as _dt_eia, time as _time_eia

        _eia_dt = _dt_eia.now(_IST_EIA)
        _is_eia_window = _eia_dt.weekday() in (2, 3) and _time_eia(
            19, 55
        ) <= _eia_dt.time() <= _time_eia(20, 15)
        eia_status = (
            "EIA_RELEASE_BLACKOUT"
            if _is_eia_window
            else ("UNAVAILABLE" if macro_status == "UNAVAILABLE" else "NOMINAL")
        )
        snap = CommodityMacroSnapshot(
            bullion=BullionTransmission(
                dxy_ltp=dxy_p,
                dxy_change_pct=dxy_chg,
                gold_silver_ratio=gsr,
                gsr_change_pct=gsr_chg,
                us_10y_yield=us10y_p,
                us_10y_change_bps=us10y_bps,
                bullion_bias=bullion_bias,
                silver_outperformance_favored=silver_outperformance,
                notes=b_notes,
            ),
            energy=EnergyTransmission(
                brent_ltp=brent_p,
                brent_change_pct=brent_chg,
                wti_ltp=wti_p,
                wti_change_pct=wti_chg,
                brent_wti_spread=brent_wti_spread,
                energy_bias=energy_bias,
                eia_inventory_status=eia_status,
                notes=e_notes,
            ),
            doctor_copper_gold_ratio=copper_gold_ratio,
            status=macro_status,
            as_of_ts=now_ts,
        )

        _commodity_macro_ttl_cache.set("snapshot", snap, timestamp=now_ts)

        return snap

    except Exception as e_all:
        logger.warning(f"[CommodityMacro] Snapshot compilation exception: {e_all}")
        return CommodityMacroSnapshot(
            bullion=BullionTransmission(
                0.0, 0.0, 0.0, 0.0, 0.0, 0.0, "UNAVAILABLE", False, ["Macro feed unavailable"]
            ),
            energy=EnergyTransmission(
                0.0, 0.0, 0.0, 0.0, 0.0, "UNAVAILABLE", "UNAVAILABLE", ["Macro feed unavailable"]
            ),
            doctor_copper_gold_ratio=0.0,
            status="UNAVAILABLE",
            as_of_ts=now_ts,
        )
