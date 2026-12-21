"""
engine/fno_edge_synthesis.py
────────────────────────────
Causal Multi-Layer F&O Edge Synthesis (NSE/BSE Index Options First, Stock F&O Second).

Fuses ChanakyaTrade's independent institutional data layers into one fail-honest,
provenance-tagged confluence brief:
  1. Fyers Screener v3 Focus (momentum, 5m velocity, Futures OI buildup, coiling)
  2. Exchange-Aware Microstructure (NSE/NFO 50-level TBT OBI-50 vs BSE/BFO 5-level L2 capability)
  3. As-Of Option IV Surface & VRP Envelope (from TickWarehouse snapshots; UNAVAILABLE if absent)
  4. Effective-Dated Session & Regime Context (rule_schedule + verified live VIX only)
  5. Active Auto-Alert Stage (STALK / PRIMED / IGNITED) & Deployment Qualification Gate

Strict Safety Invariants:
  - Zero fabricated VIX, IV Rank, TBT depth, or synthetic BFO microstructure.
  - Strictly honors `config.discovery_policy` (default FNO_ONLY).
  - Never executes orders or overrides LIVE_EXECUTION_QUALIFIED blocks.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional

from config.constants import IST
from config.discovery_policy import get_discovery_policy
from engine.alert_identity import canonical_alert_symbol

logger = logging.getLogger("engine.fno_edge_synthesis")

_PRIORITY_INDICES: tuple[str, ...] = (
    "NIFTY",
    "BANKNIFTY",
    "SENSEX",
    "FINNIFTY",
    "MIDCPNIFTY",
    "BANKEX",
)
_BSE_INDEX_SYMBOLS: frozenset[str] = frozenset({"SENSEX", "BANKEX"})


def _safe_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        out = float(val)
        return out if out == out else None
    except (TypeError, ValueError):
        return None


def _read_live_vix_honest() -> dict[str, Any]:
    """Read live India VIX using canonical strict <=30s nonfuture LIVE validator."""
    try:
        from analysis.regime_governor import _fresh_live_vix

        vix_val = _fresh_live_vix(max_age_seconds=30.0)
        if vix_val is not None and vix_val > 0:
            return {"vix": round(float(vix_val), 2), "status": "LIVE", "provenance": "LIVE"}
    except Exception as exc:
        logger.debug("[FnoEdge] Honest VIX read skipped: %s", exc)
    return {"vix": None, "status": "UNAVAILABLE", "provenance": "UNAVAILABLE"}


def _read_session_context(now_dt: Optional[datetime] = None) -> dict[str, Any]:
    ref = now_dt or datetime.now(IST)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=IST)
    else:
        ref = ref.astimezone(IST)

    try:
        from market.rule_schedule import (
            cas_phase,
            cash_continuous_close,
            derivative_close,
            intraday_entry_cutoff,
            intraday_squareoff_cutoff,
            is_cas_derivative_dispersion_window,
            is_cas_window,
        )

        d = ref.date()
        return {
            "as_of": ref.isoformat(),
            "cash_close": cash_continuous_close(d, cas_eligible=False).strftime("%H:%M:%S"),
            "cash_cas_close": cash_continuous_close(d, cas_eligible=True).strftime("%H:%M:%S"),
            "derivative_close": derivative_close(d).strftime("%H:%M:%S"),
            "intraday_entry_cutoff": intraday_entry_cutoff(d).strftime("%H:%M:%S"),
            "intraday_squareoff_cutoff": intraday_squareoff_cutoff(d).strftime("%H:%M:%S"),
            "in_cas_window": bool(is_cas_window(ref)),
            "cas_phase": cas_phase(ref),
            "in_cas_dispersion_window": bool(is_cas_derivative_dispersion_window(ref)),
        }
    except Exception as exc:
        logger.debug("[FnoEdge] Rule schedule context fallback: %s", exc)
        return {"as_of": ref.isoformat(), "status": "UNAVAILABLE"}


def _inspect_microstructure(symbol: str) -> dict[str, Any]:
    """Inspect exchange-appropriate depth without synthesizing BFO TBT."""
    clean = canonical_alert_symbol(symbol).upper()
    is_bse = clean in _BSE_INDEX_SYMBOLS

    if is_bse:
        # Fyers TBT supports NSE/NFO only; BSE/BFO uses 5-level Data Socket depth.
        try:
            from market.order_book import analyze_symbol_order_book, get_depth_book

            snap = analyze_symbol_order_book(clean)
            snap_dict = snap.to_dict() if hasattr(snap, "to_dict") else {}
            prov = str(snap_dict.get("provenance") or "UNAVAILABLE").upper()
            ofi_meta = get_depth_book(clean).compute_ofi_metrics()
            return {
                "exchange": "BFO",
                "tbt_50_supported": False,
                "depth_capability": "L2_5_DEPTH_ONLY",
                "status": "AVAILABLE" if prov not in ("UNAVAILABLE", "MOCK", "") else "UNAVAILABLE",
                "provenance": prov,
                "obi": _safe_float(snap_dict.get("obi")),
                "spread_bps": _safe_float(snap_dict.get("spread_bps")),
                "ofi_normalized": ofi_meta.get("ofi_normalized")
                if ofi_meta.get("sample_count")
                else None,
                "hawkes_imbalance": ofi_meta.get("hawkes_imbalance")
                if ofi_meta.get("sample_count")
                else None,
            }
        except Exception as exc:
            return {
                "exchange": "BFO",
                "tbt_50_supported": False,
                "depth_capability": "L2_5_DEPTH_ONLY",
                "status": "UNAVAILABLE",
                "reason": str(exc),
            }

    try:
        from market.fyers_tbt_manager import fyers_tbt_manager
        from market.order_book import get_depth_book

        d50 = fyers_tbt_manager.get_50_depth(clean, allow_rest_fallback=False)
        ofi_meta = get_depth_book(clean).compute_ofi_metrics()
        if isinstance(d50, dict) and d50.get("status") not in (None, "UNAVAILABLE"):
            return {
                "exchange": "NFO",
                "tbt_50_supported": True,
                "depth_capability": "TBT_50_DEPTH",
                "status": str(d50.get("status") or "AVAILABLE"),
                "provenance": str(d50.get("provenance") or "TBT_50"),
                "obi_50": _safe_float(d50.get("obi_50")),
                "spread": _safe_float(d50.get("spread")),
                "wall_signal": d50.get("wall_signal"),
                "ofi_normalized": ofi_meta.get("ofi_normalized")
                if ofi_meta.get("sample_count")
                else None,
                "hawkes_imbalance": ofi_meta.get("hawkes_imbalance")
                if ofi_meta.get("sample_count")
                else None,
            }
    except Exception as exc:
        logger.debug("[FnoEdge] TBT lookup failed for %s: %s", clean, exc)

    return {
        "exchange": "NFO",
        "tbt_50_supported": True,
        "depth_capability": "TBT_50_DEPTH",
        "status": "UNAVAILABLE",
        "obi_50": None,
        "spread": None,
    }


def _inspect_iv_vrp(symbol: str) -> dict[str, Any]:
    """Read honest as-of IV surface and VRP envelope from TickWarehouse."""
    clean = canonical_alert_symbol(symbol).upper()
    try:
        from engine.iv_surface import (
            classify_vrp_strategy_envelope,
            get_cached_iv_surface,
        )

        snap = get_cached_iv_surface(clean, non_blocking=True, persist=False)
        env = classify_vrp_strategy_envelope(snap)
        if snap.status != "AVAILABLE":
            return {
                "status": "UNAVAILABLE",
                "reason": snap.unavailability_reason or "No archived option-chain snapshot",
                "iv_rank": None,
                "vrp_regime": env.get("vrp_regime", "UNKNOWN"),
                "strategy_bias": env.get("strategy_bias", "STANDARD_DEFINED_RISK"),
            }
        return {
            "status": "AVAILABLE",
            "as_of": snap.as_of,
            "atm_iv_30d": snap.atm_iv_30d,
            "realized_vol_20d": snap.realized_vol_20d,
            "vrp": snap.vrp,
            "term_structure_slope": snap.term_structure_slope,
            "skew_25d": snap.skew_25d,
            "iv_rank": snap.iv_rank,
            "iv_rank_status": env.get("iv_rank_status", "UNAVAILABLE"),
            "vrp_regime": env.get("vrp_regime", "UNKNOWN"),
            "strategy_bias": env.get("strategy_bias", "STANDARD_DEFINED_RISK"),
            "prefer_spread": bool(env.get("prefer_spread", False)),
        }
    except Exception as exc:
        return {
            "status": "UNAVAILABLE",
            "reason": str(exc),
            "iv_rank": None,
            "vrp_regime": "UNKNOWN",
            "strategy_bias": "STANDARD_DEFINED_RISK",
        }


def _collect_active_alerts_by_symbol() -> dict[str, list[dict[str, Any]]]:
    """Inspect active alerts already loaded in AutoAlertEngine without triggering scans."""
    out: dict[str, list[dict[str, Any]]] = {}
    try:
        import engine.auto_alert_engine as aae_mod

        eng = (
            aae_mod.get_auto_alert_engine()
            if hasattr(aae_mod, "get_auto_alert_engine")
            else getattr(aae_mod, "auto_alert_engine", None)
        )
        if eng is None:
            return out
        for al in eng.get_alerts(limit=100):
            sym = canonical_alert_symbol(
                getattr(al, "symbol", "") if not isinstance(al, dict) else al.get("symbol", "")
            ).upper()
            if not sym:
                continue
            item = {
                "alert_id": getattr(al, "alert_id", None)
                if not isinstance(al, dict)
                else al.get("alert_id"),
                "alert_type": getattr(al, "alert_type", None)
                if not isinstance(al, dict)
                else al.get("alert_type"),
                "direction": getattr(al, "direction", None)
                if not isinstance(al, dict)
                else al.get("direction"),
                "stage": getattr(al, "stage", None)
                if not isinstance(al, dict)
                else al.get("stage"),
                "confidence": _safe_float(
                    getattr(al, "confidence", None)
                    if not isinstance(al, dict)
                    else al.get("confidence")
                ),
            }
            out.setdefault(sym, []).append(item)
    except Exception as exc:
        logger.debug("[FnoEdge] Active alert lookup skipped: %s", exc)
    return out


def synthesize_fno_desk_edge(
    symbols: Optional[list[str]] = None,
    *,
    top_n: int = 12,
    include_eod_screener: bool = False,
    include_network_calendar: bool = False,
    include_feed_watchdog: bool = False,
) -> dict[str, Any]:
    """Build a causal, provenance-tagged multi-layer F&O desk confluence brief."""
    policy = get_discovery_policy()
    now_ist = datetime.now(IST)
    session_ctx = _read_session_context(now_ist)
    vix_ctx = _read_live_vix_honest()

    qual_snapshot: dict[str, Any] = {}
    try:
        from market.deployment_qualification import get_deployment_qualification_snapshot

        qual_snapshot = get_deployment_qualification_snapshot(as_of=now_ist.date())
    except Exception as exc:
        qual_snapshot = {"status": "UNAVAILABLE", "error": str(exc)}

    scr_snap = None
    try:
        from market.fyers_screener_funnel import get_fyers_screener_focus_snapshot

        scr_snap = get_fyers_screener_focus_snapshot(
            include_eod=include_eod_screener,
            strict_fno=policy.fno_only,
            non_blocking=True,
        )
    except Exception as exc:
        logger.debug("[FnoEdge] Screener focus fetch skipped: %s", exc)

    # Build priority candidate list: Index options first, then Stock F&O leaders
    ordered_roots: list[str] = []
    if symbols:
        for raw_s in symbols:
            r = canonical_alert_symbol(raw_s).upper()
            if r and r not in ordered_roots:
                ordered_roots.append(r)
    else:
        for idx in _PRIORITY_INDICES:
            ordered_roots.append(idx)
        if scr_snap is not None:
            for bucket_list in (
                scr_snap.intraday_movers,
                scr_snap.derivatives_oi_leaders,
                scr_snap.options_hot_underlyings,
                scr_snap.coiling_near_pivot,
            ):
                for s in bucket_list or []:
                    r = canonical_alert_symbol(s).upper()
                    if r and r not in ordered_roots:
                        ordered_roots.append(r)

    max_items = max(1, min(30, int(top_n)))
    ordered_roots = ordered_roots[:max_items]
    alerts_map = _collect_active_alerts_by_symbol()

    candidates_out: list[dict[str, Any]] = []
    for sym in ordered_roots:
        is_index = sym in _PRIORITY_INDICES
        scr_cand = (
            scr_snap.candidates.get(sym) if (scr_snap is not None and scr_snap.candidates) else None
        )
        screener_layer = (
            {
                "status": "AVAILABLE",
                "provenance": scr_snap.provenance,
                "score": round(float(scr_cand.score), 2),
                "direction": scr_cand.direction,
                "day_chg_pct": scr_cand.day_chg_pct,
                "chg_5m_pct": scr_cand.chg_5m_pct,
                "fut_oi_bias": scr_cand.fut_oi_bias,
                "fut_oi_chg_pct": scr_cand.fut_oi_chg_pct,
                "turnover_cr": scr_cand.turnover_cr,
                "matched_screens": list(scr_cand.matched_screens),
            }
            if scr_cand is not None
            else {
                "status": "UNAVAILABLE",
                "provenance": scr_snap.provenance if scr_snap is not None else "UNAVAILABLE",
            }
        )

        micro_layer = _inspect_microstructure(sym)
        iv_layer = _inspect_iv_vrp(sym)
        active_alerts = alerts_map.get(sym, [])

        try:
            from engine.event_risk_shield import evaluate_symbol_event_shield

            event_shield = evaluate_symbol_event_shield(
                sym,
                as_of_dt=now_ist,
                include_network_calendar=include_network_calendar,
            )
        except Exception as exc_sh:
            event_shield = {"symbol": sym, "shield_level": "PARTIAL_UNKNOWN", "error": str(exc_sh)}

        available_layers = sum(
            1
            for layer in (screener_layer, micro_layer, iv_layer)
            if layer.get("status") not in (None, "UNAVAILABLE")
        ) + (1 if vix_ctx["status"] == "LIVE" else 0)

        # Honest directional / microstructure alignment note
        alignment = "UNALIGNED_OR_INCOMPLETE"
        if available_layers == 0:
            alignment = "NO_LIVE_EVIDENCE"
        elif (
            screener_layer.get("status") == "AVAILABLE"
            and micro_layer.get("status") != "UNAVAILABLE"
        ):
            scr_dir = screener_layer.get("direction", "NEUTRAL")
            ofi_or_obi = (
                micro_layer.get("ofi_normalized")
                if micro_layer.get("ofi_normalized") is not None
                else (
                    micro_layer.get("obi_50")
                    if micro_layer.get("obi_50") is not None
                    else micro_layer.get("obi")
                )
            )
            if ofi_or_obi is not None:
                if (scr_dir == "BULLISH" and ofi_or_obi > 0.1) or (
                    scr_dir == "BEARISH" and ofi_or_obi < -0.1
                ):
                    alignment = "SCREENER_AND_BOOK_ALIGNED"
                elif (scr_dir == "BULLISH" and ofi_or_obi < -0.1) or (
                    scr_dir == "BEARISH" and ofi_or_obi > 0.1
                ):
                    alignment = "SCREENER_VS_BOOK_DIVERGENT"
                else:
                    alignment = "BALANCED_BOOK"
            else:
                alignment = "PARTIAL_EVIDENCE"
        elif available_layers > 0:
            alignment = "PARTIAL_EVIDENCE"

        if event_shield.get("shield_level") == "BLOCK_FRESH_ENTRY":
            gate_status = "BLOCKED_FNO_BAN"
        elif vix_ctx["status"] != "LIVE":
            gate_status = "OBSERVE_ONLY_VIX_UNAVAILABLE"
        elif event_shield.get("shield_level") == "ELEVATED_EVENT_RISK":
            gate_status = "ELEVATED_EVENT_RISK"
        elif alignment == "SCREENER_VS_BOOK_DIVERGENT":
            gate_status = "DIVERGENT_CAUTION"
        else:
            gate_status = "CONFLUENCE_READY" if available_layers >= 3 else "PARTIAL_CONTEXT"

        candidates_out.append(
            {
                "symbol": sym,
                "asset_tier": "INDEX_OPTIONS_PRIORITY" if is_index else "STOCK_FNO",
                "available_layers": available_layers,
                "max_layers": 4,
                "alignment": alignment,
                "gate_status": gate_status,
                "screener": screener_layer,
                "microstructure": micro_layer,
                "iv_vrp": iv_layer,
                "event_shield": event_shield,
                "active_alerts": active_alerts,
            }
        )

    # Sort: index priority first when scores are equal, then available_layers + screener score
    candidates_out.sort(
        key=lambda c: (
            1 if c["asset_tier"] == "INDEX_OPTIONS_PRIORITY" else 0,
            c["available_layers"],
            float((c["screener"] or {}).get("score") or 0.0),
        ),
        reverse=True,
    )

    feed_watchdog_summary: dict[str, Any] = {"status": "SKIPPED"}
    if include_feed_watchdog:
        try:
            from market.feed_watchdog import check_feed_watchdog

            feed_watchdog_summary = check_feed_watchdog()
        except Exception as exc_fw:
            feed_watchdog_summary = {"status": "UNAVAILABLE", "error": str(exc_fw)}

    return {
        "status": "ok",
        "as_of": now_ist.isoformat(),
        "discovery_policy": policy.to_dict(),
        "session": session_ctx,
        "vix": vix_ctx,
        "screener_provenance": scr_snap.provenance if scr_snap is not None else "UNAVAILABLE",
        "live_execution_qualified": bool(
            (qual_snapshot.get("global_safety_gates") or {}).get("live_execution_qualified", False)
            if isinstance(qual_snapshot, dict)
            else False
        ),
        "feed_watchdog": feed_watchdog_summary,
        "candidates_count": len(candidates_out),
        "candidates": candidates_out,
    }
