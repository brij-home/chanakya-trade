"""engine/quant_shadow_telemetry.py — Non-Invasive Shadow Telemetry Adapter (Waves 18-20).

Computes and attaches `alert.metrics["quant_shadow_v2"]` strictly in shadow observation mode:
  - Never blocks, mutates, or overrides legacy live `alert.confidence` or gate decisions.
  - Zero fabricated defaults: missing data stays None / UNAVAILABLE.
  - Enables clean >= 40-session Stage 0->4 burn-in ablation before any promotion.
"""

from __future__ import annotations

import logging
import math
import os
from datetime import datetime
from typing import Any, Optional, Sequence

import numpy as np

from config.constants import IST

logger = logging.getLogger("engine.quant_shadow_telemetry")


def is_quant_shadow_v2_enabled() -> bool:
    return os.environ.get("CHANAKYA_QUANT_SHADOW_V2", "1").strip() != "0"


def _safe_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        out = float(val)
        return out if math.isfinite(out) else None
    except (TypeError, ValueError):
        return None


def _extract_pillar_inputs(alert: Any, metrics: dict[str, Any]) -> dict[str, Optional[float]]:
    """Map already-computed live alert metrics onto [-1, +1] orthogonal pillar inputs (zero defaults)."""
    dir_u = str(getattr(alert, "direction", "NEUTRAL") or "NEUTRAL").upper()
    sign = (
        1.0
        if dir_u in ("BULLISH", "LONG", "BUY")
        else (-1.0 if dir_u in ("BEARISH", "SHORT", "SELL") else 0.0)
    )

    # Participation / momentum from TOD-RVOL or bar impulse ratio
    rvol = _safe_float(metrics.get("tod_rvol") or metrics.get("hybrid_rvol") or metrics.get("rvol"))
    part: Optional[float] = None
    if rvol is not None and rvol > 0:
        # Map 1.0x -> 0.0, 2.5x -> +1.0 (signed by direction)
        mag = max(-1.0, min(1.0, (rvol - 1.0) / 1.5))
        part = round(mag * sign, 4) if sign != 0 else None

    # Microstructure flow from OBI / MLOFI
    obi = _safe_float(
        metrics.get("mlofi_composite")
        if metrics.get("mlofi_composite") is not None
        else metrics.get("obi_50")
    )
    micro = round(max(-1.0, min(1.0, obi)), 4) if (obi is not None and -1.0 <= obi <= 1.0) else None

    # Options surface from VRP sign (negative VRP favorable for buyers, positive for neutral sellers)
    vrp = _safe_float(metrics.get("vrp"))
    opt_surf: Optional[float] = None
    if vrp is not None:
        raw_s = max(-1.0, min(1.0, -vrp / 6.0))
        opt_surf = round(raw_s * sign, 4) if sign != 0 else round(-raw_s, 4)

    return {
        "participation_momentum": part,
        "microstructure_flow": micro,
        "options_surface": opt_surf,
    }


def build_quant_shadow_snapshot(
    alert: Any,
    *,
    df_bars: Any = None,
    chain: Optional[Sequence[dict[str, Any]]] = None,
    depth_book: Any = None,
    expiry_samples: Optional[Sequence[tuple[float, float]]] = None,
    as_of_dt: Optional[datetime] = None,
) -> dict[str, Any]:
    """Assemble a null-honest shadow telemetry snapshot from Wave 18-19 quant primitives."""
    ref_dt = as_of_dt or datetime.now(IST)
    if ref_dt.tzinfo is None:
        ref_dt = ref_dt.replace(tzinfo=IST)
    else:
        ref_dt = ref_dt.astimezone(IST)

    metrics = getattr(alert, "metrics", None)
    if not isinstance(metrics, dict):
        metrics = {}
    details = getattr(alert, "details", None)
    if not isinstance(details, dict):
        details = {}

    sym = str(getattr(alert, "symbol", "") or "").upper().strip()
    spot = (
        _safe_float(
            getattr(alert, "underlying_spot", None)
            or metrics.get("spot")
            or getattr(alert, "ltp", None)
        )
        or 0.0
    )
    vix = _safe_float(metrics.get("india_vix") or metrics.get("vix"))
    vpin = _safe_float(metrics.get("vpin"))
    vrp = _safe_float(metrics.get("vrp"))
    dte_raw = metrics.get("dte") if metrics.get("dte") is not None else getattr(alert, "dte", None)
    dte = int(dte_raw) if (dte_raw is not None and not isinstance(dte_raw, bool)) else None
    cb_m = _safe_float(details.get("_cb_multiplier"))
    if cb_m is None:
        cb_m = 1.0

    snap: dict[str, Any] = {
        "schema_version": 2,
        "mode": "SHADOW_ONLY",
        "as_of_ist": ref_dt.strftime("%Y-%m-%d %H:%M:%S IST"),
        "rv_suite": None,
        "bocpd": None,
        "spot_shifted_gex": None,
        "ssvi": None,
        "expiry_vwap": None,
        "mlofi": None,
        "orthogonal_shadow": None,
    }

    # Resolve non-blocking in-memory caches when live pipeline omits explicit raw frames
    exch = str(
        getattr(alert, "exchange", "") or ("BSE" if sym in ("SENSEX", "BANKEX") else "NSE")
    ).upper()
    if df_bars is None and sym:
        try:
            from engine.market_data_bus import get_ohlcv_cached_first

            cached_df = get_ohlcv_cached_first(
                sym,
                exchange="NSE" if exch == "NFO" else ("BSE" if exch == "BFO" else exch),
                interval="5m",
                days=3,
                min_bars=8,
                allow_rest_fallback=False,
            )
            if cached_df is not None and len(cached_df) >= 3:
                df_bars = cached_df
        except Exception as exc_df_ram:
            logger.debug("[quant_shadow_v2] RAM bar lookup skipped for %s: %s", sym, exc_df_ram)

    if chain is None and sym:
        try:
            from market.oc_manager import get_oc_manager

            cached_chain = get_oc_manager().get_cached_chain(sym)
            if cached_chain:
                chain = cached_chain
        except Exception as exc_ch_ram:
            logger.debug("[quant_shadow_v2] RAM chain lookup skipped for %s: %s", sym, exc_ch_ram)

    if depth_book is None and sym:
        try:
            from market.order_book import get_depth_book

            contract_sym = str(getattr(alert, "contract_symbol", "") or "").upper().strip()
            for cand_bk in [contract_sym, sym] if contract_sym else [sym]:
                bk = get_depth_book(cand_bk)
                if bk is not None and getattr(bk, "bids", None) and getattr(bk, "asks", None):
                    depth_book = bk
                    break
        except Exception as exc_bk_ram:
            logger.debug(
                "[quant_shadow_v2] RAM depth book lookup skipped for %s: %s", sym, exc_bk_ram
            )

    # 1. Range-based RV suite + causal BOCPD on supplied bars
    if df_bars is not None and len(df_bars) >= 3:
        try:
            cols = {str(c).lower(): c for c in df_bars.columns}
            if {"open", "high", "low", "close"}.issubset(cols.keys()):
                from analysis.volatility_estimators import compute_rv_suite

                snap["rv_suite"] = compute_rv_suite(
                    df_bars[cols["open"]].to_numpy(dtype=float),
                    df_bars[cols["high"]].to_numpy(dtype=float),
                    df_bars[cols["low"]].to_numpy(dtype=float),
                    df_bars[cols["close"]].to_numpy(dtype=float),
                )
            if "close" in cols and len(df_bars) >= 8:
                from analysis.bocpd import run_bocpd

                closes = np.asarray(df_bars[cols["close"]].to_numpy(dtype=float), dtype=np.float64)
                valid_c = closes[np.isfinite(closes) & (closes > 0)]
                if len(valid_c) >= 12:
                    log_r = np.diff(np.log(valid_c))
                    # Strictly causal expanding standardization (zero future mean/std look-ahead)
                    burn = 5
                    causal_z: list[float] = []
                    for i_r in range(burn, len(log_r)):
                        hist = log_r[:i_r]
                        sd_h = float(np.std(hist, ddof=1))
                        if sd_h > 1e-12:
                            causal_z.append(float((log_r[i_r] - float(np.mean(hist))) / sd_h))
                    if len(causal_z) >= 6:
                        snap["bocpd"] = run_bocpd(causal_z).to_dict()
        except Exception as exc_bars:
            logger.debug("[quant_shadow_v2] Bars analytics skipped for %s: %s", sym, exc_bars)

    # 2. Vectorized spot-shifted Zero-Gamma flip + Arbitrage-free SSVI fit
    if chain and spot > 0:
        try:
            from analysis.spot_shifted_gex import compute_spot_shifted_zero_gamma
            from market.instruments import get_fno_lot_size

            default_lot = int(get_fno_lot_size(sym) or 1) if sym else 1
            default_t_y = max(0.05, float(dte if dte is not None else 7.0)) / 365.0
            norm_contracts: list[dict[str, Any]] = []
            for row in chain:
                if isinstance(row, dict):
                    if row.get("iv_decimal") and row.get("t_years") and row.get("lot_size"):
                        norm_contracts.append(row)
                        continue
                    rk = row.get("strike")
                    rot = row.get("option_type") or row.get("type")
                    roi = row.get("oi")
                    riv = row.get("iv_decimal") or row.get("iv")
                    rt = row.get("t_years")
                    rdte = row.get("dte") or row.get("dte_days")
                    rlot = row.get("lot_size")
                else:
                    rk = getattr(row, "strike", None)
                    rot = getattr(row, "option_type", None)
                    roi = getattr(row, "oi", None)
                    riv = getattr(row, "iv_decimal", None) or getattr(row, "iv", None)
                    rt = getattr(row, "t_years", None)
                    rdte = getattr(row, "dte", None)
                    rlot = getattr(row, "lot_size", None)
                if rk is None or roi is None or riv is None:
                    continue
                iv_f = float(riv)
                iv_dec = iv_f / 100.0 if iv_f > 2.5 else iv_f
                t_y = (
                    float(rt)
                    if rt
                    else (max(0.05, float(rdte)) / 365.0 if rdte is not None else default_t_y)
                )
                norm_contracts.append(
                    {
                        "strike": float(rk),
                        "option_type": str(rot or "").upper(),
                        "oi": float(roi),
                        "iv_decimal": iv_dec,
                        "t_years": t_y,
                        "lot_size": float(rlot or default_lot),
                    }
                )

            gex_res = (
                compute_spot_shifted_zero_gamma(norm_contracts, spot=spot)
                if norm_contracts
                else None
            )
            if gex_res is not None:
                snap["spot_shifted_gex"] = gex_res.to_dict()
        except Exception as exc_gex:
            logger.debug("[quant_shadow_v2] Spot-shifted GEX skipped for %s: %s", sym, exc_gex)

        try:
            from engine.iv_surface_store import fit_ssvi_surface_for_chain

            ssvi_res = fit_ssvi_surface_for_chain(
                list(chain), spot=spot, dte_days=dte, underlying=sym, as_of_dt=ref_dt
            )
            if ssvi_res is not None:
                snap["ssvi"] = ssvi_res
        except Exception as exc_ssvi:
            logger.debug("[quant_shadow_v2] SSVI fit skipped for %s: %s", sym, exc_ssvi)

    # 3. Indicative 15:00-15:30 expiry VWAP tracker (expiry or CAS windows)
    if dte == 0 or expiry_samples:
        try:
            from engine.expiry_vwap_tracker import compute_indicative_expiry_vwap

            ev_snap = compute_indicative_expiry_vwap(
                sym,
                samples=expiry_samples,
                live_spot=spot if spot > 0 else None,
                as_of_dt=ref_dt,
                is_expiry=(dte == 0),
            )
            snap["expiry_vwap"] = ev_snap.to_dict()
        except Exception as exc_ev:
            logger.debug("[quant_shadow_v2] Expiry VWAP skipped for %s: %s", sym, exc_ev)

    # 4. 5-band MLOFI + Stoikov micro-price drift
    if depth_book is not None and hasattr(depth_book, "compute_mlofi_bands"):
        try:
            mlofi_res = depth_book.compute_mlofi_bands()
            snap["mlofi"] = mlofi_res
        except Exception as exc_ml:
            logger.debug("[quant_shadow_v2] MLOFI skipped for %s: %s", sym, exc_ml)

    # 5. Orthogonal 6-pillar shadow score & structure recommendation (CB applied strictly last)
    try:
        from engine.orthogonal_scoring import compute_orthogonal_score

        p_in = _extract_pillar_inputs(alert, metrics)
        if snap["mlofi"] and snap["mlofi"].get("mlofi_composite") is not None:
            p_in["microstructure_flow"] = _safe_float(snap["mlofi"]["mlofi_composite"])

        gex_reg = (
            snap["spot_shifted_gex"]["regime_short_both"]
            if snap["spot_shifted_gex"]
            else str(metrics.get("gamma_regime") or "UNAVAILABLE").upper()
        )
        bocpd_brk = bool(snap["bocpd"]["regime_break_detected"]) if snap["bocpd"] else False
        spot_sl_d = _safe_float(metrics.get("spot_sl_distance"))
        opt_risk_pct = _safe_float(metrics.get("option_risk_pct"))

        orth = compute_orthogonal_score(
            direction=str(getattr(alert, "direction", "NEUTRAL") or "NEUTRAL"),
            participation_momentum=p_in["participation_momentum"],
            microstructure_flow=p_in["microstructure_flow"],
            options_surface=p_in["options_surface"],
            vpin=vpin,
            cb_multiplier=cb_m,
            spot=spot,
            spot_sl_distance=spot_sl_d,
            option_risk_pct=opt_risk_pct,
            live_vix=vix,
            vrp=vrp,
            dte=dte,
            net_gex_regime=gex_reg,
            is_wide_cpr=bool(metrics.get("is_wide_cpr", False)),
            bocpd_break=bocpd_brk,
        )
        snap["orthogonal_shadow"] = orth.to_dict()
    except Exception as exc_orth:
        logger.debug("[quant_shadow_v2] Orthogonal shadow score skipped for %s: %s", sym, exc_orth)

    return snap


def attach_quant_shadow_telemetry(
    alert: Any,
    *,
    df_bars: Any = None,
    chain: Optional[Sequence[dict[str, Any]]] = None,
    depth_book: Any = None,
    expiry_samples: Optional[Sequence[tuple[float, float]]] = None,
    as_of_dt: Optional[datetime] = None,
) -> Optional[dict[str, Any]]:
    """Attach `alert.metrics['quant_shadow_v2']` without mutating live scores or blocking dispatch."""
    if not is_quant_shadow_v2_enabled():
        return None
    snap = build_quant_shadow_snapshot(
        alert,
        df_bars=df_bars,
        chain=chain,
        depth_book=depth_book,
        expiry_samples=expiry_samples,
        as_of_dt=as_of_dt,
    )
    metrics = getattr(alert, "metrics", None)
    if isinstance(metrics, dict):
        metrics["quant_shadow_v2"] = snap
    return snap
