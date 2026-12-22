"""
engine/council/evidence_packet.py
─────────────────────────────────
Layer 0: Immutable, provenance-tagged ``EvidencePacket`` shared across every
council seat, debate round, judge, UI view, and audit record.

Design invariants:
  - Zero fabricated prices, VIX, IV Rank, TBT depth, or lots.
  - Effective-dated regulatory metadata via ``market.rule_schedule``,
    ``market.instruments``, ``engine.charges``, and ``market.fno_ban``.
  - Explicit separation of ``obi_5`` (5-level L2) vs ``obi_50`` (NFO 50-level TBT).
  - Sandboxes external news/RSS text inside ``<untrusted_news_data>`` delimiters.
"""

from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any, Optional

from config.constants import FNO_INDEX_ROOTS, IST
from config.discovery_policy import get_discovery_policy
from config.quant_policy import classify_vix_regime, interpret_oi_pcr
from engine.alert_identity import canonical_alert_symbol

logger = logging.getLogger("engine.council.evidence_packet")

_BSE_INDEX_ROOTS: frozenset[str] = frozenset({"SENSEX", "BANKEX"})
_TAG_STRIP_RE = re.compile(r"</?\s*untrusted_news_data\s*>", re.IGNORECASE)


def sanitize_untrusted_text(raw: str, *, max_chars: int = 1200) -> str:
    """Escape embedded delimiter tags and truncate untrusted external text."""
    if not raw:
        return ""
    cleaned = _TAG_STRIP_RE.sub("[TAG_REMOVED]", str(raw))
    cleaned = cleaned.replace("\x00", "").strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + "..."
    return f"<untrusted_news_data>\n{cleaned}\n</untrusted_news_data>"


@dataclass(frozen=True)
class EvidencePacket:
    """Frozen snapshot of verified inputs for a single council evaluation."""

    decision_id: str
    symbol: str
    exchange: str
    as_of_ist: str
    is_index: bool
    is_bse: bool
    discovery_profile: str
    horizon: str
    direction_hint: str

    # Price & geometry
    ltp: Optional[float] = None
    ltp_provenance: str = "UNAVAILABLE"
    vwap: Optional[float] = None
    entry_band: Optional[str] = None
    stop_loss: Optional[float] = None
    target_1_2r: Optional[float] = None
    target_2_4r: Optional[float] = None
    runner_6r: Optional[float] = None
    no_chase_boundary: Optional[float] = None
    atr_14: Optional[float] = None
    day_change_pct: Optional[float] = None

    # Effective-dated rules & contract authority
    expiry_date: Optional[str] = None
    dte: Optional[int] = None
    resolved_lot_size: Optional[int] = None
    lot_transition_note: Optional[str] = None
    cas_phase: str = "UNKNOWN"
    in_cas_window: bool = False
    is_expiry_day: bool = False
    physical_expiry_week: bool = False
    expiry_2pct_elm_applicable: bool = False
    derivative_close: Optional[str] = None
    intraday_entry_cutoff: Optional[str] = None
    bfo_gtt_market_blocked: bool = False

    # Economics & risk gate
    net_rr: Optional[float] = None
    estimated_roundtrip_charges_inr: Optional[float] = None
    spread_bps: Optional[float] = None
    contract_turnover_cr: Optional[float] = None
    vol_oi_ratio: Optional[float] = None
    risk_gate_allowed: bool = False
    risk_gate_max_qty: int = 0
    risk_gate_max_capital: float = 0.0
    risk_gate_flags: tuple[str, ...] = ()
    risk_gate_reason: str = ""

    # Microstructure & flow (explicit L2 vs TBT separation)
    depth_capability: str = "UNAVAILABLE"
    depth_status: str = "UNAVAILABLE"
    obi_5: Optional[float] = None
    obi_50: Optional[float] = None
    causal_vpin: Optional[float] = None
    cvd_state: Optional[str] = None
    spoof_warning: Optional[str] = None
    tod_rvol: Optional[float] = None
    bar_rvol: Optional[float] = None
    adr_exhaustion_pct: Optional[float] = None
    cpr_type: Optional[str] = None
    structure_score: Optional[int] = None
    structure_regime: str = "UNAVAILABLE"

    # Volatility, PCR & MWPL
    live_vix: Optional[float] = None
    vix_status: str = "UNAVAILABLE"
    vix_regime: str = "UNAVAILABLE"
    atm_iv_30d: Optional[float] = None
    realized_vol_20d: Optional[float] = None
    vrp: Optional[float] = None
    skew_25d: Optional[float] = None
    term_structure_slope: Optional[float] = None
    iv_status: str = "UNAVAILABLE"
    vrp_strategy_bias: str = "STANDARD_DEFINED_RISK"
    pcr: Optional[float] = None
    pcr_regime: str = "UNAVAILABLE"
    pcr_verdict: str = "UNAVAILABLE"
    futeq_mwpl_pct: Optional[float] = None
    in_fno_ban: bool = False
    dealer_dex_note: str = (
        "Public OI cannot prove dealer inventory direction (model assumption only)."
    )

    # Macro, events, calibration & episodic memory
    event_shield_level: str = "UNKNOWN"
    event_reasons: tuple[str, ...] = ()
    nifty_change_pct: Optional[float] = None
    fii_net_cr: Optional[float] = None
    lead_lag_status: str = "UNAVAILABLE"
    detector_breaker_status: str = "UNCALIBRATED"
    detector_multiplier: float = 1.0
    meta_model_prob: Optional[float] = None
    meta_model_status: str = "UNCALIBRATED"
    episodic_sample_size: int = 0
    episodic_win_rate_pct: Optional[float] = None
    episodic_avg_mae_r: Optional[float] = None
    episodic_avg_mfe_r: Optional[float] = None
    episodic_provenance: str = "UNAVAILABLE"
    untrusted_news_block: str = ""
    raw_provenance: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_prompt_summary(self) -> str:
        """Compact, prefix-cache-friendly evidence table for LLM Red-Team / debate."""
        lines = [
            f"DECISION_ID: {self.decision_id} | SYMBOL: {self.symbol} ({self.exchange}) | AS_OF: {self.as_of_ist}",
            f"SCOPE: {self.discovery_profile} | HORIZON: {self.horizon} | DIRECTION_HINT: {self.direction_hint}",
            f"PRICE: ltp={self.ltp} ({self.ltp_provenance}) | vwap={self.vwap} | day_chg={self.day_change_pct}% | atr={self.atr_14}",
            f"LEVELS: sl={self.stop_loss} | t1_2r={self.target_1_2r} | t2_4r={self.target_2_4r} | runner_6r={self.runner_6r} | no_chase={self.no_chase_boundary} | net_rr={self.net_rr}",
            (
                f"RULES: expiry={self.expiry_date} (dte={self.dte}) | lot={self.resolved_lot_size}"
                f" | cas={self.cas_phase} (active={self.in_cas_window}) | expiry_day={self.is_expiry_day}"
                f" | phys_week={self.physical_expiry_week} | elm_2pct={self.expiry_2pct_elm_applicable}"
                f" | bfo_gtt_mkt_blk={self.bfo_gtt_market_blocked} | cutoff={self.intraday_entry_cutoff}"
            ),
            (
                f"ECONOMICS: stt_rt_inr={self.estimated_roundtrip_charges_inr} | spread_bps={self.spread_bps}"
                f" | opt_turn_cr={self.contract_turnover_cr} | vol_oi={self.vol_oi_ratio}"
                f" | mwpl_pct={self.futeq_mwpl_pct} | fno_ban={self.in_fno_ban}"
            ),
            (
                f"MICRO: cap={self.depth_capability} ({self.depth_status}) | obi_5={self.obi_5}"
                f" | obi_50={self.obi_50} | vpin={self.causal_vpin} | cvd={self.cvd_state}"
                f" | tod_rvol={self.tod_rvol} | bar_rvol={self.bar_rvol} | adr_exh={self.adr_exhaustion_pct}%"
                f" | cpr={self.cpr_type} | struct={self.structure_regime}({self.structure_score})"
            ),
            (
                f"VOL_OI: vix={self.live_vix} ({self.vix_status}/{self.vix_regime})"
                f" | iv30={self.atm_iv_30d} | rv20={self.realized_vol_20d} | vrp={self.vrp}"
                f" | skew25={self.skew_25d} | iv_status={self.iv_status} | bias={self.vrp_strategy_bias}"
                f" | pcr={self.pcr} ({self.pcr_regime}/{self.pcr_verdict})"
            ),
            (
                f"RISK_GATE: allowed={self.risk_gate_allowed} | max_qty={self.risk_gate_max_qty}"
                f" | max_cap={self.risk_gate_max_capital} | flags={list(self.risk_gate_flags)}"
                f" | reason={self.risk_gate_reason}"
            ),
            (
                f"EVENT_CALIB: shield={self.event_shield_level} | nifty_chg={self.nifty_change_pct}%"
                f" | fii_cr={self.fii_net_cr} | cb={self.detector_breaker_status}({self.detector_multiplier}x)"
                f" | meta={self.meta_model_status}({self.meta_model_prob})"
                f" | mem_n={self.episodic_sample_size} wr={self.episodic_win_rate_pct}% mae={self.episodic_avg_mae_r}R"
            ),
        ]
        if self.lot_transition_note:
            lines.append(f"LOT_NOTICE: {self.lot_transition_note}")
        if self.untrusted_news_block:
            lines.append(self.untrusted_news_block)
        return "\n".join(lines)


def _safe_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        out = float(val)
        return out if out == out else None
    except (TypeError, ValueError):
        return None


def _parse_expiry_date(raw: Optional[str]) -> Optional[date]:
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except (TypeError, ValueError):
        return None


def build_evidence_packet(
    symbol: str,
    exchange: str = "NSE",
    *,
    decision_id: Optional[str] = None,
    horizon: str = "INTRADAY",
    direction_hint: str = "NEUTRAL",
    expiry_date: Optional[str] = None,
    alert_type: str = "",
    ltp_override: Optional[float] = None,
    news_headlines: Optional[list[str]] = None,
    overrides: Optional[dict[str, Any]] = None,
    now_dt: Optional[datetime] = None,
    allow_network: bool = True,
) -> EvidencePacket:
    """Assemble an immutable ``EvidencePacket`` from verified SSOT modules.

    ``overrides`` lets deterministic tests and alert pipelines pass already-fetched
    snapshots without duplicate I/O. Missing external feeds remain ``None`` /
    ``UNAVAILABLE`` — zero fabricated defaults.
    """
    import uuid

    ov = dict(overrides or {})
    ref = now_dt or datetime.now(IST)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=IST)
    else:
        ref = ref.astimezone(IST)
    today_d = ref.date()

    clean_sym = canonical_alert_symbol(symbol).upper()
    exch_u = (exchange or "NSE").upper().strip()
    is_index = clean_sym in FNO_INDEX_ROOTS
    is_bse = clean_sym in _BSE_INDEX_ROOTS or exch_u in ("BSE", "BFO")
    dec_id = decision_id or f"cnl-{clean_sym}-{ref.strftime('%Y%m%d')}-{uuid.uuid4().hex[:6]}"
    policy = get_discovery_policy()
    provenance: dict[str, str] = {}

    # 1. Effective-dated session schedule (CAS Dec 7 2026, close split, cutoffs)
    cas_phase_val = str(ov.get("cas_phase") or "UNKNOWN")
    in_cas = bool(ov.get("in_cas_window", False))
    deriv_close_s: Optional[str] = None
    entry_cutoff_s: Optional[str] = None
    try:
        from market.rule_schedule import (
            cas_phase as _cas_phase,
            derivative_close,
            intraday_entry_cutoff,
            is_cas_window,
        )

        cas_phase_val = str(ov.get("cas_phase") or _cas_phase(ref))
        in_cas = bool(ov["in_cas_window"]) if "in_cas_window" in ov else bool(is_cas_window(ref))
        deriv_close_s = derivative_close(today_d).strftime("%H:%M:%S")
        entry_cutoff_s = intraday_entry_cutoff(today_d, is_derivative=True).strftime("%H:%M:%S")
        provenance["schedule"] = "RULE_SCHEDULE_SSOT"
    except Exception as exc_sc:
        logger.debug("[EvidencePacket] rule_schedule lookup skipped: %s", exc_sc)

    # 2. Canonical expiry-dated lot size (captures Jan 2027 SENSEX 20 -> 25 transition)
    exp_d = _parse_expiry_date(expiry_date or ov.get("expiry_date"))
    dte_val: Optional[int] = int(ov["dte"]) if ov.get("dte") is not None else None
    if dte_val is None and exp_d is not None:
        dte_val = max(0, (exp_d - today_d).days)
    is_exp_day = bool(ov.get("is_expiry_day", dte_val == 0 if dte_val is not None else False))
    phys_week = bool(ov.get("physical_expiry_week", False))
    if not phys_week and not is_index and exp_d is not None:
        try:
            from engine.alert_expiry import is_monthly_physical_expiry_week

            phys_week = bool(is_monthly_physical_expiry_week(exp_d.isoformat(), symbol=clean_sym))
        except Exception as exc_px:
            logger.debug("[EvidencePacket] physical expiry check skipped: %s", exc_px)

    lot_size: Optional[int] = int(ov["resolved_lot_size"]) if ov.get("resolved_lot_size") else None
    lot_note: Optional[str] = None
    if lot_size is None:
        try:
            from market.instruments import get_fno_lot_size

            lot_val = get_fno_lot_size(clean_sym, expiry_date=exp_d.isoformat() if exp_d else None)
            if lot_val and lot_val > 0:
                lot_size = int(lot_val)
                provenance["lot_size"] = "INSTRUMENTS_MASTER_SSOT"
        except Exception as exc_lot:
            logger.debug("[EvidencePacket] lot size lookup skipped: %s", exc_lot)
    if clean_sym == "SENSEX":
        if exp_d is None:
            lot_note = "SENSEX lot transition: 20 for Nov/Dec 2026 expiries, 25 for Jan 2027+ expiries (BSE 20260930-58)."
        elif exp_d.year >= 2027:
            lot_note = "SENSEX Jan 2027+ expiry uses revised lot size 25 (BSE 20260930-58)."
        else:
            lot_note = "SENSEX Dec 2026 expiry uses lot size 20 (Jan 2027+ switches to 25)."

    # 3. Live quote & VIX (strict <=30s non-future LIVE validator)
    ltp_val = _safe_float(ltp_override if ltp_override is not None else ov.get("ltp"))
    ltp_prov = str(
        ov.get("ltp_provenance") or ("OVERRIDE" if ltp_val and ltp_val > 0 else "UNAVAILABLE")
    )
    if (ltp_val is None or ltp_val <= 0) and allow_network:
        try:
            from market.quotes import get_ltp

            q_px = _safe_float(get_ltp(f"{exch_u}:{clean_sym}"))
            if q_px and q_px > 0:
                ltp_val = q_px
                ltp_prov = "LIVE_QUOTE"
        except Exception as exc_q:
            logger.debug("[EvidencePacket] Quote lookup skipped for %s: %s", clean_sym, exc_q)

    vix_val = _safe_float(ov.get("live_vix"))
    vix_status = str(ov.get("vix_status") or ("LIVE" if vix_val and vix_val > 0 else "UNAVAILABLE"))
    if vix_val is None and allow_network:
        try:
            from analysis.regime_governor import _fresh_live_vix

            lv = _fresh_live_vix(max_age_seconds=30.0)
            if lv is not None and lv > 0:
                vix_val = round(float(lv), 2)
                vix_status = "LIVE"
        except Exception as exc_vix:
            logger.debug("[EvidencePacket] Honest VIX lookup skipped: %s", exc_vix)
    vix_reg = classify_vix_regime(vix_val)

    # 4. Exchange-aware microstructure capability (NFO 50-depth vs BFO 5-depth)
    depth_cap = str(ov.get("depth_capability") or ("L2_5_DEPTH_ONLY" if is_bse else "TBT_50_DEPTH"))
    depth_status = str(ov.get("depth_status") or "UNAVAILABLE")
    obi_5 = _safe_float(ov.get("obi_5"))
    obi_50 = _safe_float(ov.get("obi_50"))
    spread_bps = _safe_float(ov.get("spread_bps"))
    spoof_warn = ov.get("spoof_warning")

    if depth_status == "UNAVAILABLE" and allow_network:
        try:
            if is_bse:
                from market.order_book import analyze_symbol_order_book

                snap_b = analyze_symbol_order_book(clean_sym)
                sd = snap_b.to_dict() if hasattr(snap_b, "to_dict") else {}
                if sd.get("provenance") not in (None, "", "UNAVAILABLE", "MOCK"):
                    depth_status = "AVAILABLE"
                    obi_5 = _safe_float(sd.get("obi")) if obi_5 is None else obi_5
                    spread_bps = (
                        _safe_float(sd.get("spread_bps")) if spread_bps is None else spread_bps
                    )
            else:
                from market.fyers_tbt_manager import fyers_tbt_manager

                d50 = fyers_tbt_manager.get_50_depth(clean_sym, allow_rest_fallback=False)
                if isinstance(d50, dict) and d50.get("status") not in (None, "UNAVAILABLE"):
                    lvls = int(d50.get("depth_levels") or 50)
                    depth_status = str(d50.get("status"))
                    raw_obi = _safe_float(d50.get("obi_50"))
                    if lvls <= 5:
                        obi_5 = raw_obi if obi_5 is None else obi_5
                    else:
                        obi_50 = raw_obi if obi_50 is None else obi_50
                    spoof_warn = spoof_warn or d50.get("spoof_trap_warning")
        except Exception as exc_dep:
            logger.debug("[EvidencePacket] Depth lookup skipped for %s: %s", clean_sym, exc_dep)

    # 5. IV / VRP envelope (honest UNAVAILABLE if archive absent)
    iv_status = str(ov.get("iv_status") or "UNAVAILABLE")
    iv_30 = _safe_float(ov.get("atm_iv_30d"))
    rv_20 = _safe_float(ov.get("realized_vol_20d"))
    vrp_val = _safe_float(ov.get("vrp"))
    skew_25 = _safe_float(ov.get("skew_25d"))
    term_sl = _safe_float(ov.get("term_structure_slope"))
    vrp_bias = str(ov.get("vrp_strategy_bias") or "STANDARD_DEFINED_RISK")
    if iv_status == "UNAVAILABLE" and allow_network:
        try:
            from engine.iv_surface import classify_vrp_strategy_envelope, get_cached_iv_surface

            iv_snap = get_cached_iv_surface(clean_sym, non_blocking=True, persist=False)
            env = classify_vrp_strategy_envelope(iv_snap)
            if iv_snap.status == "AVAILABLE":
                iv_status = "AVAILABLE"
                iv_30 = _safe_float(iv_snap.atm_iv_30d)
                rv_20 = _safe_float(iv_snap.realized_vol_20d)
                vrp_val = _safe_float(iv_snap.vrp)
                skew_25 = _safe_float(iv_snap.skew_25d)
                term_sl = _safe_float(iv_snap.term_structure_slope)
                vrp_bias = str(env.get("strategy_bias") or vrp_bias)
        except Exception as exc_iv:
            logger.debug("[EvidencePacket] IV surface lookup skipped: %s", exc_iv)

    # 6. Event shield & FutEq MWPL ban check
    shield_level = str(ov.get("event_shield_level") or "UNKNOWN")
    shield_reasons: tuple[str, ...] = tuple(str(x) for x in (ov.get("event_reasons") or ()))
    in_ban = bool(ov.get("in_fno_ban", False))
    mwpl_pct = _safe_float(ov.get("futeq_mwpl_pct"))
    if shield_level == "UNKNOWN" and allow_network:
        try:
            from engine.event_risk_shield import evaluate_symbol_event_shield

            sh = evaluate_symbol_event_shield(
                clean_sym, as_of_dt=ref, include_network_calendar=False
            )
            shield_level = str(sh.get("shield_level") or "UNKNOWN")
            if shield_level == "BLOCK_FRESH_ENTRY":
                in_ban = True
            if sh.get("mwpl_pct") is not None:
                mwpl_pct = _safe_float(sh.get("mwpl_pct"))
            shield_reasons = tuple(str(r) for r in (sh.get("reasons") or [])[:4])
        except Exception as exc_sh:
            logger.debug("[EvidencePacket] Event shield skipped: %s", exc_sh)

    # 7. Canonical OI-PCR interpretation
    pcr_val = _safe_float(ov.get("pcr"))
    pcr_regime, _, pcr_verdict, _ = interpret_oi_pcr(pcr_val, is_index=is_index)

    # 8. Post-Apr-2026 roundtrip charges estimate
    est_charges = _safe_float(ov.get("estimated_roundtrip_charges_inr"))
    if est_charges is None and ltp_val and ltp_val > 0 and lot_size and lot_size > 0:
        try:
            from engine.charges import calculate_roundtrip_charges

            seg = "OPTIONS" if "OPT" in alert_type.upper() else "FUTURES"
            ref_px = (
                min(ltp_val, 300.0)
                if (seg == "OPTIONS" and is_index and ltp_val > 1000)
                else ltp_val
            )
            _, _, tot_c = calculate_roundtrip_charges(
                entry_price=ref_px,
                exit_price=ref_px,
                quantity=lot_size,
                segment=seg,
            )
            est_charges = round(float(tot_c), 2) if tot_c is not None else None
        except Exception as exc_ch:
            logger.debug("[EvidencePacket] Charges estimate skipped: %s", exc_ch)

    # 9. Risk gate constraints (real compute_allowed_actions, zero missing-price bug)
    rg_allowed = bool(ov.get("risk_gate_allowed", False))
    rg_max_qty = int(ov.get("risk_gate_max_qty", 0) or 0)
    rg_max_cap = float(ov.get("risk_gate_max_capital", 0.0) or 0.0)
    rg_flags: tuple[str, ...] = tuple(str(x) for x in (ov.get("risk_gate_flags") or ()))
    rg_reason = str(ov.get("risk_gate_reason") or "")
    if "risk_gate_allowed" not in ov:
        try:
            from engine.risk_gate import compute_allowed_actions

            rg_dir = (
                "BEARISH"
                if direction_hint.upper() in ("BEARISH", "SELL", "SHORT", "PE")
                else (
                    "BULLISH"
                    if direction_hint.upper() in ("BULLISH", "BUY", "LONG", "CE")
                    else "BOTH"
                )
            )
            allowed = compute_allowed_actions(
                clean_sym,
                exch_u,
                prices={clean_sym: ltp_val} if (ltp_val and ltp_val > 0) else None,
                vix=vix_val,
                dte=dte_val,
                direction=rg_dir,  # type: ignore[arg-type]
            )
            rg_allowed = bool(allowed.allowed)
            rg_max_qty = int(allowed.max_qty)
            rg_max_cap = float(allowed.max_capital)
            rg_flags = tuple(allowed.flags)
            rg_reason = str(allowed.block_reason or "")
        except Exception as exc_rg:
            rg_allowed = False
            rg_reason = f"Risk gate evaluation error: {exc_rg}"

    # 10. Calibration & episodic memory analogues (fail-honest)
    cb_status = str(ov.get("detector_breaker_status") or "UNCALIBRATED")
    cb_mult = float(ov.get("detector_multiplier", 1.0) or 1.0)
    if alert_type and "detector_breaker_status" not in ov:
        try:
            from engine.detector_circuit_breaker import detector_circuit_breaker

            cm = detector_circuit_breaker.get_metrics(alert_type)
            cb_status = str(getattr(cm, "status", "UNCALIBRATED") or "UNCALIBRATED")
            cb_mult = float(getattr(cm, "confidence_multiplier", 1.0) or 1.0)
        except Exception as exc_cb:
            logger.debug("[EvidencePacket] Circuit breaker skipped: %s", exc_cb)

    ep_n = int(ov.get("episodic_sample_size", 0) or 0)
    ep_wr = _safe_float(ov.get("episodic_win_rate_pct"))
    ep_mae = _safe_float(ov.get("episodic_avg_mae_r"))
    ep_mfe = _safe_float(ov.get("episodic_avg_mfe_r"))
    ep_prov = str(ov.get("episodic_provenance") or "UNAVAILABLE")
    if ep_n == 0 and allow_network and direction_hint.upper() not in ("NEUTRAL", "UNAVAILABLE"):
        try:
            from engine.episodic_memory import get_episodic_memory_store

            res_ep = get_episodic_memory_store().query_analogous_episodes(
                clean_sym,
                direction_hint,
                vix_regime=vix_reg if vix_reg != "UNAVAILABLE" else "NORMAL_IV",
            )
            if res_ep.sample_size > 0:
                ep_n = res_ep.sample_size
                ep_wr = res_ep.win_rate_pct
                ep_mae = res_ep.avg_mae_r
                ep_mfe = res_ep.avg_mfe_r
                ep_prov = "EPISODIC_STORE_FORWARD_PATH"
        except Exception as exc_ep:
            logger.debug("[EvidencePacket] Episodic memory skipped: %s", exc_ep)

    news_block = ""
    if news_headlines:
        joined = "\n".join(f"- {str(h)[:200]}" for h in news_headlines[:5] if h)
        if joined:
            news_block = sanitize_untrusted_text(joined)

    # Canonical 2R / 4R / 6R geometry if SL provided alongside LTP
    sl_val = _safe_float(ov.get("stop_loss"))
    t1_val = _safe_float(ov.get("target_1_2r"))
    t2_val = _safe_float(ov.get("target_2_4r"))
    run_val = _safe_float(ov.get("runner_6r"))
    if ltp_val and sl_val and ltp_val > 0 and sl_val > 0 and sl_val != ltp_val:
        risk = abs(ltp_val - sl_val)
        is_long = sl_val < ltp_val
        t1_val = (
            t1_val
            if t1_val is not None
            else round(ltp_val + (2.0 * risk if is_long else -2.0 * risk), 2)
        )
        t2_val = (
            t2_val
            if t2_val is not None
            else round(ltp_val + (4.0 * risk if is_long else -4.0 * risk), 2)
        )
        run_val = (
            run_val
            if run_val is not None
            else round(ltp_val + (6.0 * risk if is_long else -6.0 * risk), 2)
        )

    return EvidencePacket(
        decision_id=dec_id,
        symbol=clean_sym,
        exchange=exch_u,
        as_of_ist=ref.isoformat(),
        is_index=is_index,
        is_bse=is_bse,
        discovery_profile=str(policy.profile),
        horizon=horizon.upper(),
        direction_hint=direction_hint.upper(),
        ltp=ltp_val,
        ltp_provenance=ltp_prov,
        vwap=_safe_float(ov.get("vwap")),
        entry_band=ov.get("entry_band"),
        stop_loss=sl_val,
        target_1_2r=t1_val,
        target_2_4r=t2_val,
        runner_6r=run_val,
        no_chase_boundary=_safe_float(ov.get("no_chase_boundary")),
        atr_14=_safe_float(ov.get("atr_14")),
        day_change_pct=_safe_float(ov.get("day_change_pct")),
        expiry_date=exp_d.isoformat() if exp_d else None,
        dte=dte_val,
        resolved_lot_size=lot_size,
        lot_transition_note=lot_note,
        cas_phase=cas_phase_val,
        in_cas_window=in_cas,
        is_expiry_day=is_exp_day,
        physical_expiry_week=phys_week,
        expiry_2pct_elm_applicable=bool(is_exp_day),
        derivative_close=deriv_close_s,
        intraday_entry_cutoff=entry_cutoff_s,
        bfo_gtt_market_blocked=bool(is_bse),
        net_rr=_safe_float(ov.get("net_rr")),
        estimated_roundtrip_charges_inr=est_charges,
        spread_bps=spread_bps,
        contract_turnover_cr=_safe_float(ov.get("contract_turnover_cr")),
        vol_oi_ratio=_safe_float(ov.get("vol_oi_ratio")),
        risk_gate_allowed=rg_allowed,
        risk_gate_max_qty=rg_max_qty,
        risk_gate_max_capital=rg_max_cap,
        risk_gate_flags=rg_flags,
        risk_gate_reason=rg_reason,
        depth_capability=depth_cap,
        depth_status=depth_status,
        obi_5=obi_5,
        obi_50=obi_50,
        causal_vpin=_safe_float(ov.get("causal_vpin")),
        cvd_state=ov.get("cvd_state"),
        spoof_warning=spoof_warn,
        tod_rvol=_safe_float(ov.get("tod_rvol")),
        bar_rvol=_safe_float(ov.get("bar_rvol")),
        adr_exhaustion_pct=_safe_float(ov.get("adr_exhaustion_pct")),
        cpr_type=ov.get("cpr_type"),
        structure_score=int(ov["structure_score"])
        if ov.get("structure_score") is not None
        else None,
        structure_regime=str(ov.get("structure_regime") or "UNAVAILABLE"),
        live_vix=vix_val,
        vix_status=vix_status,
        vix_regime=vix_reg,
        atm_iv_30d=iv_30,
        realized_vol_20d=rv_20,
        vrp=vrp_val,
        skew_25d=skew_25,
        term_structure_slope=term_sl,
        iv_status=iv_status,
        vrp_strategy_bias=vrp_bias,
        pcr=pcr_val,
        pcr_regime=pcr_regime,
        pcr_verdict=pcr_verdict,
        futeq_mwpl_pct=mwpl_pct,
        in_fno_ban=in_ban,
        event_shield_level=shield_level,
        event_reasons=shield_reasons,
        nifty_change_pct=_safe_float(ov.get("nifty_change_pct")),
        fii_net_cr=_safe_float(ov.get("fii_net_cr")),
        lead_lag_status=str(ov.get("lead_lag_status") or "UNAVAILABLE"),
        detector_breaker_status=cb_status,
        detector_multiplier=cb_mult,
        meta_model_prob=_safe_float(ov.get("meta_model_prob")),
        meta_model_status=str(ov.get("meta_model_status") or "UNCALIBRATED"),
        episodic_sample_size=ep_n,
        episodic_win_rate_pct=ep_wr,
        episodic_avg_mae_r=ep_mae,
        episodic_avg_mfe_r=ep_mfe,
        episodic_provenance=ep_prov,
        untrusted_news_block=news_block,
        raw_provenance=provenance,
    )
