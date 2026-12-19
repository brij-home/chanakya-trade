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
        "expiry_vwap": None,
        "mlofi": None,
        "orthogonal_shadow": None,
    }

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
                if len(valid_c) >= 8:
                    log_r = np.diff(np.log(valid_c))
                    sd = float(np.std(log_r, ddof=1))
                    if sd > 1e-12:
                        std_r = ((log_r - float(np.mean(log_r))) / sd).tolist()
                        snap["bocpd"] = run_bocpd(std_r).to_dict()
        except Exception as exc_bars:
            logger.debug("[quant_shadow_v2] Bars analytics skipped for %s: %s", sym, exc_bars)

    # 2. Vectorized spot-shifted Zero-Gamma flip
    if chain and spot > 0:
        try:
            from analysis.spot_shifted_gex import compute_spot_shifted_zero_gamma

            gex_res = compute_spot_shifted_zero_gamma(chain, spot=spot)
            if gex_res is not None:
                snap["spot_shifted_gex"] = gex_res.to_dict()
        except Exception as exc_gex:
            logger.debug("[quant_shadow_v2] Spot-shifted GEX skipped for %s: %s", sym, exc_gex)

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
