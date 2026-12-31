"""
engine/alert_scrutiny.py
────────────────────────
Institutional Two-Tiered AI Sanity & Scrutiny Funnel for Real-Time Market Alerts.

Audits every candidate alert before dispatch to guarantee:
  1. Tier-1 Mathematical & Level Sanctity (0 Tokens, ~1–2 ms, via engine/pipeline/gates/):
     - Direction vs Stop-Loss vs Entry vs Targets coherence
     - Mathematical Risk:Reward ratio strictly >= 1:2.0 (target standard >= 1:2.5 to 1:3.0)
     - Strict "No Chase" boundary and liquidity / depth / trap / friction verification
  2. Tier-2 AI Devil's Advocate / Fast-LLM Auditor (< 2.5s timeout):
     - Structured audit of derivative flows, price action, and volume
     - Devil's Advocate failure-mode detection
  3. Fail-Safe Quantitative Fallback:
     - Deterministic quantitative scoring takes over seamlessly when LLM is unavailable.
"""

from __future__ import annotations

from datetime import datetime
import json
import logging
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from config.constants import IST
from engine.alert_identity import canonical_alert_symbol

if TYPE_CHECKING:
    from engine.pipeline.evaluation_receipt import EvaluationReceipt

logger = logging.getLogger("engine.alert_scrutiny")

COMMODITY_MIN_SL_FLOORS: dict[str, float] = {
    "CRUDEOIL": 80.0,
    "CRUDEOILM": 80.0,
    "NATURALGAS": 6.0,
    "NATGASMINI": 6.0,
    "GOLD": 250.0,
    "GOLDM": 250.0,
    "SILVER": 450.0,
    "SILVERM": 450.0,
    "COPPER": 6.0,
    "ZINC": 2.5,
    "ALUMINIUM": 2.5,
}

INDEX_MIN_SL_FLOORS: dict[str, float] = {
    "NIFTY": 25.0,
    "NIFTY 50": 25.0,
    "NIFTY50": 25.0,
    "BANKNIFTY": 65.0,
    "NIFTY BANK": 65.0,
    "FINNIFTY": 30.0,
    "NIFTY FIN SERVICE": 30.0,
    "MIDCPNIFTY": 18.0,
    "NIFTY MID SELECT": 18.0,
    "SENSEX": 85.0,
    "BSE SENSEX": 85.0,
    "BANKEX": 85.0,
}


def _active_drift_min_rr_override() -> float:
    try:
        from engine.drift import get_persisted_min_rr_override

        return float(get_persisted_min_rr_override())
    except Exception:
        return float(os.environ.get("CHANAKYA_MIN_RR_OVERRIDE", "0") or 0.0)


def _extract_nifty50_snapshot(*, ws_only: bool = True) -> tuple[float, float, Optional[float]]:
    """Return (ltp, vwap, change_pct) for NIFTY 50 via stream-first get_quote."""
    from market.quotes import get_quote

    nq_map = get_quote(["NSE:NIFTY 50"], ws_only=ws_only, auto_subscribe=False) or {}
    q_obj = (
        nq_map.get("NSE:NIFTY 50")
        or nq_map.get("NSE:NIFTY50-INDEX")
        or nq_map.get("NIFTY 50")
        or nq_map.get("NIFTY")
    )
    if q_obj is None:
        return 0.0, 0.0, None
    n_ltp = float(getattr(q_obj, "last_price", 0.0) or getattr(q_obj, "ltp", 0.0) or 0.0)
    n_vwap = float(getattr(q_obj, "vwap", 0.0) or 0.0)
    raw_chg = getattr(q_obj, "change_pct", None)
    n_chg = float(raw_chg) if raw_chg is not None else None
    return n_ltp, n_vwap, n_chg


def get_dynamic_index_min_sl_floor(
    symbol: str,
    spot: float = 0.0,
    atr_14: float = 0.0,
    vix: Optional[float] = None,
    atr_timeframe: Optional[str] = None,
) -> float:
    """
    Computes dynamic minimum stop loss floor for index futures or underlying spot
    scaled by verified India VIX (neutral 1.0x when unavailable) and live 5m ATR.
    """
    from analysis.dmi_filter import compute_vix_regime_scalar

    clean = canonical_alert_symbol(symbol).upper()
    base_floor = INDEX_MIN_SL_FLOORS.get(clean, 25.0)
    vix_scalar = compute_vix_regime_scalar(vix)

    tf_clean = str(atr_timeframe or "").strip().lower()
    use_atr = float(atr_14 or 0.0)
    if tf_clean in ("day", "daily", "1d", "week", "month"):
        use_atr = 0.0
    elif not tf_clean and spot > 0 and use_atr > (spot * 0.008):
        use_atr = 0.0

    if use_atr and use_atr > 0:
        return round(max(use_atr * 0.85 * vix_scalar, base_floor * 0.70 * vix_scalar), 1)
    return round(base_floor * vix_scalar, 1)


def _resolve_intraday_index_atr(
    alert: Any,
    metrics: Any,
    spot_val: float = 0.0,
) -> tuple[float, Optional[str]]:
    """Resolve intraday 5m/15m ATR strictly without allowing daily ATR to inflate SL floors."""
    m = metrics if isinstance(metrics, dict) else {}
    for key, tf_name in (
        ("atr_5m", "5m"),
        ("atr_15m", "15m"),
        ("atr_3m", "3m"),
        ("atr_1m", "1m"),
    ):
        val = float(m.get(key) or 0.0)
        if val > 0:
            return val, tf_name

    details = (
        getattr(alert, "details", None) if not isinstance(alert, dict) else alert.get("details")
    )
    fb = details.get("feature_bus") if isinstance(details, dict) else None
    if isinstance(fb, dict):
        fb_tf = str(fb.get("atr_timeframe") or "").strip().lower()
        for key, tf_name in (("atr_5m", "5m"), ("atr_15m", "15m"), ("atr_14", fb_tf or "5m")):
            if key == "atr_14" and fb_tf in ("day", "daily", "1d"):
                continue
            val = float(fb.get(key) or 0.0)
            if val > 0:
                return val, tf_name

    m_tf = str(m.get("atr_timeframe") or "").strip().lower()
    if m_tf in ("day", "daily", "1d", "week", "month"):
        return 0.0, m_tf

    raw_atr = float(m.get("atr") or m.get("atr_14") or 0.0)
    atr_daily_val = float(m.get("atr_daily") or 0.0)
    if raw_atr > 0 and atr_daily_val > 0 and abs(raw_atr - atr_daily_val) < 1e-3:
        return 0.0, "day"
    if spot_val > 0 and raw_atr > (spot_val * 0.008):
        return 0.0, None
    return raw_atr, (m_tf or None)


@dataclass
class ScrutinyResult:
    """Institutional scrutiny verdict and risk analysis dossier."""

    status: str  # "APPROVED" | "REJECTED" | "QUANT_VERIFIED" | "PENDING_AI"
    score: int  # 0 to 100
    logic_confirmation: str
    trap_risk_warning: str
    actionable_guidance: str
    sanctity_matrix: dict[str, bool] = field(default_factory=dict)
    rejection_reason: Optional[str] = None
    auditor_model: str = "FAST_LLM"  # "FAST_LLM" | "QUANT_FALLBACK" | "DETERMINISTIC"
    audited_at: str = ""

    def __post_init__(self) -> None:
        if not self.audited_at:
            self.audited_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        # Structural safety invariant: fallback auditors may NEVER emit APPROVED
        if (
            "FALLBACK" in str(self.auditor_model or "").upper()
            and str(self.status or "").upper() == "APPROVED"
        ):
            self.status = "QUANT_VERIFIED"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class AlertScrutinyAuditor:
    """
    Evaluates market trade setups across Tier-1 mathematical invariants
    and Tier-2 AI Chief Risk Officer scrutiny.
    """

    def __init__(
        self, min_rr_ratio: Optional[float] = None, max_intraday_risk_pct: float = 8.0
    ) -> None:
        from config.constants import MIN_RR_BY_HORIZON

        base_rr = (
            float(min_rr_ratio)
            if min_rr_ratio is not None
            else float(MIN_RR_BY_HORIZON["INTRADAY_MIN"])
        )
        drift_rr = _active_drift_min_rr_override()
        self.min_rr_ratio = max(base_rr, drift_rr) if drift_rr > 0 else base_rr
        self.max_intraday_risk_pct = max_intraday_risk_pct
        self._cache: dict[str, tuple[float, ScrutinyResult]] = {}
        self._cache_lock = threading.Lock()
        self._cache_ttl = 180.0
        self._fast_provider: Optional[Any] = None
        self._regime_cache: Optional[tuple[float, str]] = None

    def verify_tier1_sanity(
        self, alert: Any, *, receipt: Optional[EvaluationReceipt] = None
    ) -> tuple[bool, str, dict[str, bool]]:
        """Validates price geometry, risk:reward, and chase boundaries in <2ms without LLM."""
        from engine.pipeline.gates import run_all_tier1_gates

        return run_all_tier1_gates(self, alert, receipt=receipt)

    def compile_predatory_pipeline_dossier(
        self, alert: Any, flags: dict[str, Any]
    ) -> dict[str, Any]:
        """Compile the 6-seat Predatory Execution Pipeline dossier."""
        from engine.pipeline.scrutiny_dossier import compile_predatory_pipeline_dossier

        return compile_predatory_pipeline_dossier(alert, flags)

    def speculative_pre_scrutinize(
        self, alert: Any, timeout: float = 3.0
    ) -> Optional[ScrutinyResult]:
        """Runs Tier-1 and Tier-2 scrutiny speculatively ahead of time on a PRIMED or STALK alert."""
        try:
            return self.scrutinize_alert(alert, timeout=timeout)
        except Exception as exc:
            logger.debug(f"[AlertScrutiny] Speculative pre-scrutiny failed: {exc}")
            return None

    def speculative_pre_scrutinize_async(self, alert: Any, timeout: float = 3.0) -> None:
        """Asynchronously triggers speculative pre-scrutiny in a background thread for a PRIMED alert."""
        sym = getattr(alert, "symbol", "") or (
            alert.get("symbol", "") if isinstance(alert, dict) else ""
        )
        direction = getattr(alert, "direction", "") or (
            alert.get("direction", "") if isinstance(alert, dict) else ""
        )
        contract = getattr(alert, "contract_symbol", "") or (
            alert.get("contract_symbol", "") if isinstance(alert, dict) else ""
        )
        strike = getattr(alert, "strike", None) or (
            alert.get("strike", None) if isinstance(alert, dict) else None
        )
        canonical_sym = canonical_alert_symbol(sym)
        family_key = f"SPEC:{canonical_sym}:{direction}:{contract or 'SPOT'}:{strike or '0'}"

        now = time.time()
        with self._cache_lock:
            if family_key in self._cache and (now - self._cache[family_key][0]) < self._cache_ttl:
                return

        def _worker() -> None:
            try:
                self.speculative_pre_scrutinize(alert, timeout=timeout)
            except Exception as exc:
                logger.debug(f"[AlertScrutiny] Background speculative pre-scrutiny error: {exc}")

        t = threading.Thread(target=_worker, daemon=True, name=f"SpecPreScrutiny-{canonical_sym}")
        t.start()

    def _adapt_climax_to_pullback(
        self, alert: Any, failure_reason_t1: str
    ) -> tuple[bool, str, dict[str, bool]]:
        """Downgrade chaseable parabolic/climax blocks into PRIMED LIMIT_ON_PULLBACK orders."""
        _ltp_a = float(getattr(alert, "ltp", 0.0) or 0.0)
        _trig_a = float(getattr(alert, "trigger_level", 0.0) or _ltp_a)
        _sl_a = float(getattr(alert, "stop_loss", 0.0) or 0.0)
        _t1_a = float(getattr(alert, "target_level", 0.0) or 0.0)
        _dir_a = str(getattr(alert, "direction", "BULLISH") or "BULLISH").upper()
        _is_opt_a = bool(getattr(alert, "option_type", None) in ("CE", "PE"))
        _up_payoff = _is_opt_a or _dir_a in ("BULLISH", "LONG", "BUY")
        _m_a = getattr(alert, "metrics", None)
        _m_a = _m_a if isinstance(_m_a, dict) else {}
        _plan_a = getattr(alert, "actionable_plan", None)
        _pb_target = 0.0
        if isinstance(_plan_a, dict) and _plan_a.get("fractal_limit_opt_entry"):
            try:
                _pb_target = float(_plan_a["fractal_limit_opt_entry"])
            except (TypeError, ValueError):
                _pb_target = 0.0
        if _pb_target <= 0 and not _is_opt_a and _trig_a > 0:
            _anchor_lv = float(_m_a.get("ema20") or _m_a.get("ema_20") or _m_a.get("vwap") or 0.0)
            if _anchor_lv > 0:
                _pb_target = round(0.5 * (_trig_a + _anchor_lv), 2)
        if _pb_target <= 0 and _trig_a > 0:
            _pb_target = round(
                (_trig_a * (0.93 if _is_opt_a else 0.994)) if _up_payoff else (_trig_a * 1.006),
                1 if _is_opt_a else 2,
            )
        _min_sl_buf = (
            max(0.03 * _sl_a, 0.5) if _is_opt_a else max(_sl_a * 0.002, abs(_trig_a - _sl_a) * 0.25)
        )
        _room_ok = (
            (_pb_target > (_sl_a + _min_sl_buf) and (_t1_a <= 0 or _t1_a > _pb_target))
            if _up_payoff
            else (_pb_target < (_sl_a - _min_sl_buf) and (_t1_a <= 0 or _t1_a < _pb_target))
        )
        if _pb_target > 0 and _sl_a > 0 and _room_ok:
            alert.stage = "PRIMED"
            alert.entry_type = "LIMIT_ON_PULLBACK"
            alert.trigger_level = _pb_target
            if not isinstance(_plan_a, dict):
                _plan_a = {}
                try:
                    alert.actionable_plan = _plan_a
                except Exception as _e_ap:
                    logger.debug(
                        f"[AlertScrutinyAuditor] Unable to attach actionable_plan: {_e_ap}"
                    )
            if isinstance(_plan_a, dict):
                _plan_a["entry_mode"] = "LIMIT_ON_PULLBACK"
                _plan_a["confirmation_rule"] = "LIMIT_ON_PULLBACK_OTE"
                _plan_a["execution_trigger"] = f"LIMIT_ON_PULLBACK_₹{_pb_target:,.1f}"
                if _is_opt_a:
                    _plan_a["broker_order_type"] = "BUY LIMIT"
            _m_a["climax_adapted_to_pullback"] = failure_reason_t1
            return self.verify_tier1_sanity(alert)
        return False, failure_reason_t1, {}

    def scrutinize_alert(
        self, alert: Any, timeout: float = 4.5, *, bypass_cache: bool = False
    ) -> ScrutinyResult:
        """Runs comprehensive Tier-1 and Tier-2 scrutiny with TTL cache and quant fallback."""
        sym = getattr(alert, "symbol", "") or (
            alert.get("symbol", "") if isinstance(alert, dict) else ""
        )
        atype = getattr(alert, "alert_type", "") or (
            alert.get("alert_type", "") if isinstance(alert, dict) else ""
        )
        direction = getattr(alert, "direction", "") or (
            alert.get("direction", "") if isinstance(alert, dict) else ""
        )
        contract = getattr(alert, "contract_symbol", "") or (
            alert.get("contract_symbol", "") if isinstance(alert, dict) else ""
        )
        strike = getattr(alert, "strike", None) or (
            alert.get("strike", None) if isinstance(alert, dict) else None
        )

        canonical_sym = canonical_alert_symbol(sym)
        # Include price bucket (0.25%), VIX band, and 15-minute slot so verdicts never go stale across regimes
        _px_raw = float(
            getattr(alert, "ltp", 0.0)
            or (alert.get("ltp", 0.0) if isinstance(alert, dict) else 0.0)
            or 0.0
        )
        _px_bucket = int(round(_px_raw / max(0.05, _px_raw * 0.0025))) if _px_raw > 0 else 0
        _metrics_ck = (
            getattr(alert, "metrics", None)
            or (alert.get("metrics", None) if isinstance(alert, dict) else None)
            or {}
        )
        _vix_ck = (
            _metrics_ck.get("india_vix") or _metrics_ck.get("vix")
            if isinstance(_metrics_ck, dict)
            else None
        )
        from config.quant_policy import classify_vix_regime

        _vix_band = classify_vix_regime(float(_vix_ck) if _vix_ck else None)
        _slot_15m = int(time.time() // 900)
        cache_key = (
            f"{canonical_sym}:{atype}:{direction}:{contract or 'SPOT'}:{strike or '0'}"
            f":px{_px_bucket}:{_vix_band}:s{_slot_15m}"
        )
        family_key = (
            f"SPEC:{canonical_sym}:{direction}:{contract or 'SPOT'}:{strike or '0'}"
            f":px{_px_bucket}:{_vix_band}"
        )
        alert_id_val = str(
            getattr(alert, "alert_id", "")
            or (alert.get("alert_id", "") if isinstance(alert, dict) else "")
        ).strip()
        alert_id_key = f"ALERT_ID:{alert_id_val}" if alert_id_val else ""
        now = time.time()

        def _commit_cache(res: ScrutinyResult) -> ScrutinyResult:
            try:
                _trig_s = float(
                    getattr(alert, "trigger_level", None) or getattr(alert, "ltp", 0.0) or 0.0
                )
                _sl_s = float(getattr(alert, "stop_loss", 0.0) or 0.0)
                _t1_s = float(getattr(alert, "target_level", 0.0) or 0.0)
                setattr(res, "_spec_anchor", (_trig_s, _sl_s, _t1_s))
            except Exception as e_suppressed:
                logger.debug(f"[alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")
            with self._cache_lock:
                if len(self._cache) > 500:
                    cutoff = now - self._cache_ttl
                    self._cache = {k: v for k, v in self._cache.items() if v[0] > cutoff}
                self._cache[cache_key] = (now, res)
                stage = str(
                    getattr(alert, "stage", "")
                    or (alert.get("stage", "") if isinstance(alert, dict) else "")
                ).upper()
                if stage in ("PRIMED", "STALK", "EARLY_WARNING", "COILING") or "_PRIMED" in atype:
                    self._cache[family_key] = (now, res)
                    if "_PRIMED" in atype:
                        for repl in ("_BREAKOUT", "_BREAKDOWN", ""):
                            k_rep = (
                                f"{canonical_sym}:{atype.replace('_PRIMED', repl)}:{direction}:"
                                f"{contract or 'SPOT'}:{strike or '0'}:px{_px_bucket}:{_vix_band}:s{_slot_15m}"
                            )
                            self._cache[k_rep] = (now, res)
                if alert_id_key:
                    self._cache[alert_id_key] = (now, res)
            return res

        passed_t1, failure_reason_t1, flags = self.verify_tier1_sanity(alert)
        if not passed_t1:
            _adaptable_prefixes = (
                "Parabolic Velocity Climax",
                "Climax Exhaustion",
                "Capitulation Exhaustion",
                "Oversold Exhaustion",
                "Mean Reversion Risk",
            )
            if (
                not isinstance(alert, dict)
                and any(str(failure_reason_t1).startswith(p) for p in _adaptable_prefixes)
                and str(getattr(alert, "entry_type", "") or "").upper() != "LIMIT_ON_PULLBACK"
                and "SPREAD" not in str(getattr(alert, "instrument_type", "") or "").upper()
            ):
                ok_ad, rsn_ad, flg_ad = self._adapt_climax_to_pullback(alert, failure_reason_t1)
                if ok_ad:
                    passed_t1, failure_reason_t1, flags = ok_ad, rsn_ad, flg_ad
                elif flg_ad:
                    failure_reason_t1, flags = rsn_ad, flg_ad

        if not passed_t1:
            return _commit_cache(
                ScrutinyResult(
                    status="REJECTED",
                    score=25,
                    logic_confirmation="Mathematical sanity gate failed.",
                    trap_risk_warning=f"Sanity Veto: {failure_reason_t1}",
                    actionable_guidance="Do not execute. Discarded due to structural invalidity.",
                    sanctity_matrix=flags,
                    rejection_reason=failure_reason_t1,
                    auditor_model="TIER1_GATE",
                )
            )

        if not bypass_cache:
            with self._cache_lock:
                if cache_key in self._cache:
                    ts, cached_res = self._cache[cache_key]
                    if (now - ts) < self._cache_ttl:
                        return cached_res
                if family_key in self._cache:
                    ts, cached_res = self._cache[family_key]
                    if (now - ts) < self._cache_ttl:
                        _trig_cur = float(
                            getattr(alert, "trigger_level", None)
                            or getattr(alert, "ltp", 0.0)
                            or 0.0
                        )
                        _sl_cur = float(getattr(alert, "stop_loss", 0.0) or 0.0)
                        _t1_cur = float(getattr(alert, "target_level", 0.0) or 0.0)
                        _cached_sig = getattr(cached_res, "_spec_anchor", None)
                        _drift_ok = True
                        if isinstance(_cached_sig, tuple) and len(_cached_sig) == 3:
                            _c_trig, _c_sl, _c_t1 = _cached_sig
                            if _c_trig > 0 and abs(_trig_cur - _c_trig) / _c_trig > 0.10:
                                _drift_ok = False
                            elif _c_sl > 0 and abs(_sl_cur - _c_sl) / _c_sl > 0.10:
                                _drift_ok = False
                            elif _c_t1 > 0 and abs(_t1_cur - _c_t1) / _c_t1 > 0.10:
                                _drift_ok = False
                        if _drift_ok:
                            logger.info(
                                f"[AlertScrutiny] Instant speculative pre-scrutiny cache hit for {canonical_sym} {atype} ({cached_res.status})"
                            )
                            return cached_res
                if alert_id_key and alert_id_key in self._cache:
                    ts, cached_res = self._cache[alert_id_key]
                    if (now - ts) < self._cache_ttl:
                        return cached_res

        pred_dossier = self.compile_predatory_pipeline_dossier(alert, flags)
        flags["predatory_pipeline"] = pred_dossier
        target_metrics = (
            alert.setdefault("metrics", {})
            if isinstance(alert, dict)
            else (
                alert.metrics
                if hasattr(alert, "metrics") and isinstance(alert.metrics, dict)
                else None
            )
        )
        if (
            not isinstance(target_metrics, dict)
            and hasattr(alert, "metrics")
            and not isinstance(alert, dict)
        ):
            alert.metrics = {}
            target_metrics = alert.metrics
        if isinstance(target_metrics, dict):
            target_metrics["predatory_pipeline"] = pred_dossier
            target_metrics["expected_value_r"] = pred_dossier.get("expected_value_r")
            for k in ("circuit_breaker",):
                if k in pred_dossier:
                    target_metrics[k] = pred_dossier[k]
            for fk in (
                "cheetah_mandate",
                "falcon_environment",
                "lead_lag_shock",
                "vpoc_speedway",
                "session_regime",
                "event_hedge_plan",
            ):
                if fk in flags:
                    target_metrics[fk] = flags[fk]

        cb_info = pred_dossier.get("circuit_breaker") or {}
        if cb_info.get("status") == "HALTED" or cb_info.get("detector_risk_state") == "HALTED":
            veto_msg = f"Detector Circuit Breaker HALTED for '{atype}': {cb_info.get('consecutive_losses', 0)} consecutive losses."
            logger.warning(f"[AlertScrutiny] Circuit Breaker VETO on {atype}: {veto_msg}")
            return _commit_cache(
                ScrutinyResult(
                    status="REJECTED",
                    score=15,
                    logic_confirmation="Halted by Rolling Kelly Governor",
                    trap_risk_warning=veto_msg,
                    actionable_guidance="Hold capital; detector is degraded until market regime normalizes.",
                    sanctity_matrix=flags,
                    rejection_reason=veto_msg,
                    auditor_model="QUANT_CIRCUIT_BREAKER",
                )
            )

        try:
            from engine.session_runway import evaluate_session_runway

            horiz = getattr(alert, "time_horizon", "INTRADAY") or "INTRADAY"
            seg = getattr(alert, "segment", "") or ""
            metrics_d = getattr(alert, "metrics", {}) or {}
            if not isinstance(metrics_d, dict):
                metrics_d = {}
            alert_rvol = float(
                metrics_d.get("rvol")
                or metrics_d.get("rvol_val")
                or flags.get("rvol")
                or getattr(alert, "rvol", 1.0)
                or 1.0
            )
            is_hedged_spread = bool(
                getattr(alert, "hedged_spread", None)
                or getattr(alert, "execution_style_mandate", "") == "HEDGED_SPREAD_MANDATORY"
                or (getattr(alert, "actionable_plan", {}) or {}).get("execution_style_mandate")
                == "HEDGED_SPREAD_MANDATORY"
            )
            is_apex = bool(
                getattr(alert, "confidence", 0) >= 90
                or metrics_d.get("conviction_tier") in ("APEX_CONFLUENCE", "SUPERPERFORMER")
            )
            runway_eval = evaluate_session_runway(
                symbol=sym,
                alert_type=atype,
                time_horizon=horiz,
                segment=seg,
                rvol=alert_rvol,
                direction=direction,
                is_hedged_spread=is_hedged_spread,
                is_apex=is_apex,
            )
            if not runway_eval.is_allowed:
                from config.constants import now_ist
                from market.rule_schedule import intraday_squareoff_cutoff

                _seg_s = str(seg or "").upper()
                _sq_s = intraday_squareoff_cutoff(
                    now_ist().date(),
                    is_derivative=("FNO" in _seg_s or "NFO" in _seg_s or "BFO" in _seg_s),
                ).strftime("%H:%M")
                logger.info(
                    f"[AlertScrutiny] Session Runway VETO for {sym} ({atype}): {runway_eval.veto_reason}"
                )
                return _commit_cache(
                    ScrutinyResult(
                        status="REJECTED",
                        score=20,
                        logic_confirmation="Session runway check failed.",
                        trap_risk_warning=f"Runway Veto: {runway_eval.veto_reason}",
                        actionable_guidance=f"Do not enter intraday trades without viable runway before {_sq_s} IST cutoff.",
                        sanctity_matrix=flags,
                        rejection_reason=runway_eval.veto_reason,
                        auditor_model="SESSION_RUNWAY_GATE",
                    )
                )
        except Exception as e_runway:
            logger.debug(f"[AlertScrutiny] Session runway check skipped: {e_runway}")

        min_score = self._compute_regime_scrutiny_threshold(alert)
        # Gate on pre-breaker _raw_base_confidence so PROBATION (0.75x) survives into scrutiny
        # (circuit-breaker multiplier is applied strictly once post-scrutiny, never double-gated).
        _details_d = getattr(alert, "details", None)
        _raw_pre_cb = (
            _details_d.get("_raw_base_confidence")
            if isinstance(_details_d, dict) and _details_d.get("_raw_base_confidence") is not None
            else getattr(alert, "confidence", 80.0)
        )
        confidence = float(_raw_pre_cb if _raw_pre_cb is not None else 80.0)
        if confidence < min_score:
            logger.info(
                f"[AlertScrutiny] Adaptive Regime Gate REJECTED: {canonical_sym} ({atype}) "
                f"confidence {confidence:.0f} < adaptive min_score {min_score}."
            )
            return _commit_cache(
                ScrutinyResult(
                    status="REJECTED",
                    score=int(round(confidence)),
                    logic_confirmation=f"Adaptive regime threshold not met ({confidence:.0f} < {min_score}).",
                    trap_risk_warning=(
                        f"Setup conviction ({confidence:.0f}) is below adaptive threshold ({min_score}) for current VIX/regime."
                    ),
                    actionable_guidance="Wait for stronger confirmation or higher-conviction structure.",
                    sanctity_matrix=flags,
                    rejection_reason=f"Confidence {confidence:.0f} < adaptive min_score {min_score}",
                    auditor_model="ADAPTIVE_REGIME_GATE",
                )
            )

        ev_raw = pred_dossier.get("expected_value_r")
        cb_info = pred_dossier.get("circuit_breaker") or {}
        is_cb_calibrated = (
            isinstance(cb_info, dict) and cb_info.get("calibration_status") == "CALIBRATED"
        )
        # Require >= 20 calibrated trades (not n=5) before skipping LLM scrutiny fast-track
        cb_samples = int(cb_info.get("sample_count") or 0) if isinstance(cb_info, dict) else 0
        if (
            ev_raw is not None
            and is_cb_calibrated
            and cb_samples >= 20
            and confidence >= 85
            and float(ev_raw) >= 1.5
        ):
            logger.info(
                f"[AlertScrutiny] Zero-Token High-Conviction Fast Track: {canonical_sym} ({atype}) "
                f"confidence {confidence:.0f} >= 85, calibrated EV {float(ev_raw):.1f}R. Approved quantitatively."
            )
            quant_high = self._generate_quantitative_fallback(alert, flags)
            quant_high.status = "APPROVED"
            quant_high.score = int(round(confidence))
            quant_high.auditor_model = "QUANT_HIGH_CONVICTION"
            return _commit_cache(quant_high)

        if timeout is not None and timeout > 0:
            try:
                llm_result = self._execute_fast_llm_scrutiny(
                    alert, flags, timeout=timeout, min_score=min_score
                )
                if llm_result:
                    return _commit_cache(llm_result)
            except Exception as e:
                logger.debug(f"[AlertScrutinyAuditor] Fast-LLM execution exception: {e}")

        fb_res = self._generate_quantitative_fallback(alert, flags)
        # Never poison the 180s TTL cache when LLM was intentionally skipped (timeout <= 0),
        # otherwise follow-up async enrichment hits the stale fallback and never calls FAST_LLM.
        if timeout is None or timeout > 0:
            return _commit_cache(fb_res)
        return fb_res

    def _compute_regime_scrutiny_threshold(self, alert: Any) -> int:
        """Computes the adaptive minimum scrutiny score based on the current market regime."""
        breakout_types = (
            "SQUEEZE_BREAKOUT",
            "OPTIONS_MOMENTUM",
            "GAMMA_BLAST",
            "INTRADAY_SPARK",
            "VOLUME_EXPANSION",
            "INTRADAY_MOVER_IGNITED",
            "ORB_BREAKOUT",
            "BREAKOUT",
        )
        atype = str(getattr(alert, "alert_type", "") or "").upper()
        if atype not in breakout_types:
            return 70

        try:
            from config.quant_policy import VIX_COMPRESSED_MAX, VIX_ELEVATED_MAX
            from market.indices import get_vix

            v_raw = get_vix()
            vix_val = float(v_raw.ltp if hasattr(v_raw, "ltp") else v_raw)
            if vix_val <= 0:
                return 75
            if vix_val < VIX_COMPRESSED_MAX or vix_val > VIX_ELEVATED_MAX:
                return 75
            try:
                from config.constants import now_ist
                from market.rule_schedule import is_cas_derivative_dispersion_window

                if is_cas_derivative_dispersion_window(now_ist()):
                    return 75
            except Exception as exc_cas:
                logger.debug("[AlertScrutiny] CAS dispersion check skipped: %s", exc_cas)
            return 70
        except Exception:
            return 75  # Fail-closed when VIX lookup throws on breakout setups

    def _defensive_parse_scrutiny_json(self, raw_text: str) -> dict[str, Any]:
        """Defensively extracts and repairs JSON from LLM output."""
        if not raw_text:
            return {}

        cleaned = raw_text.strip()
        if "```" in cleaned:
            m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
            if m:
                cleaned = m.group(1).strip()
            else:
                cleaned = re.sub(r"^```[a-zA-Z]*\n?", "", cleaned)
                cleaned = re.sub(r"\n?```$", "", cleaned).strip()

        start_idx = cleaned.find("{")
        if start_idx != -1:
            json_candidate = cleaned[start_idx:]
            end_idx = json_candidate.rfind("}")
            if end_idx != -1:
                full_json = json_candidate[: end_idx + 1]
                try:
                    return json.loads(full_json)
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )

            repaired = json_candidate
            quote_count = len(re.findall(r'(?<!\\)"', repaired))
            if quote_count % 2 != 0:
                repaired += '"'
            if not repaired.rstrip().endswith("}"):
                repaired += "}"
            try:
                return json.loads(repaired)
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )

        data: dict[str, Any] = {}
        for key in ("verdict", "logic_confirmation", "trap_risk_warning", "actionable_guidance"):
            m = re.search(rf'"{key}"\s*:\s*"([^"]*)"', raw_text)
            if m:
                data[key] = m.group(1).strip()
            else:
                m_trunc = re.search(rf'"{key}"\s*:\s*"([^"\n\r}}]+)', raw_text)
                if m_trunc:
                    data[key] = m_trunc.group(1).strip()

        sm = re.search(r'"score"\s*:\s*(\d+)', raw_text)
        if sm:
            try:
                data["score"] = int(sm.group(1))
            except ValueError as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )

        return data

    def _execute_fast_llm_scrutiny(
        self, alert: Any, flags: dict[str, bool], timeout: float = 8.5, min_score: int = 70
    ) -> Optional[ScrutinyResult]:
        """Invokes Fast-LLM with defensive timeout and strict JSON parsing."""
        import sys

        if (
            self._fast_provider is None
            and (os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ)
            and "agent.core" not in sys.modules
            and not any(
                os.environ.get(k, "").strip()
                for k in (
                    "AI_FAST_PROVIDER",
                    "AI_FAST_MODEL",
                    "AI_PROVIDER",
                    "GEMINI_API_KEY",
                    "GEMINI_API_KEYS",
                    "GOOGLE_API_KEY",
                    "OPENAI_API_KEY",
                    "ANTHROPIC_API_KEY",
                    "GROQ_API_KEY",
                    "DEEPSEEK_API_KEY",
                    "NVIDIA_API_KEY",
                    "OPENROUTER_API_KEY",
                )
            )
        ):
            return None

        from engine.llm_deadline import run_with_deadline_cooled

        prompt = self._build_scrutiny_prompt(alert)

        def _call() -> str:
            provider = self._fast_provider
            if provider is None:
                from agent.core import get_fast_provider

                provider = get_fast_provider()
                self._fast_provider = provider
            if not provider:
                return ""
            system_msg = (
                "You are an institutional quantitative market risk auditor. "
                "Analyze the trade setup strictly and return a valid JSON object ONLY with keys: "
                "verdict (APPROVED|REJECTED), score (0-100), logic_confirmation, trap_risk_warning, actionable_guidance."
            )
            chat_kwargs = {
                "messages": [
                    {"role": "system", "content": system_msg},
                    {"role": "user", "content": prompt},
                ],
                "stream": False,
                "enable_tools": False,
                "max_tokens": 500,
                "response_mime_type": "application/json",
                "thinking_level": "minimal",
                "thinking_budget": 0,
                "cache_mode": "off",
            }
            resp = provider.chat(**chat_kwargs)
            return str(resp or "").strip()

        try:
            raw_text = run_with_deadline_cooled(_call, timeout=timeout, label="alert-scrutiny")
        except Exception as e:
            logger.warning(
                "[AlertScrutinyAuditor] Fast-LLM unavailable after %.2fs: %s", timeout, e
            )
            return None

        if not raw_text:
            return None

        data = self._defensive_parse_scrutiny_json(raw_text)

        verdict = str(data.get("verdict") or "REJECTED").upper()
        try:
            score_raw = data.get("score")
            score = int(score_raw) if score_raw is not None else 0
        except (TypeError, ValueError):
            score = 0
        logic = str(data.get("logic_confirmation", "")).strip()
        trap = str(data.get("trap_risk_warning", "")).strip()
        guidance = str(data.get("actionable_guidance", "")).strip()

        if not logic or not trap:
            return None

        status = (
            "APPROVED"
            if verdict in ("APPROVED", "CONDITIONAL") and score >= min_score
            else "REJECTED"
        )
        if status == "REJECTED" and score >= 70 and min_score > 70:
            logger.info(
                f"[AlertScrutiny] Adaptive Regime Rejection: LLM score {score} < regime threshold {min_score} "
                f"(VIX compressed or Nifty ORB-trapped). Raising bar from 70 → {min_score}."
            )

        return ScrutinyResult(
            status=status,
            score=max(30, min(99, score)),
            logic_confirmation=logic,
            trap_risk_warning=trap,
            actionable_guidance=guidance,
            sanctity_matrix=flags,
            rejection_reason=trap if status == "REJECTED" else None,
            auditor_model="FAST_LLM",
        )

    def _build_scrutiny_prompt(self, alert: Any) -> str:
        """Constructs a compact, high-signal institutional JSON audit prompt."""
        from engine.pipeline.scrutiny_dossier import build_scrutiny_prompt

        return build_scrutiny_prompt(self, alert)

    def _generate_quantitative_fallback(self, alert: Any, flags: dict[str, bool]) -> ScrutinyResult:
        """Deterministic quantitative scoring when LLM provider is offline or times out."""
        from engine.pipeline.scrutiny_fallbacks import generate_quantitative_fallback

        return generate_quantitative_fallback(alert, flags, result_cls=ScrutinyResult)


alert_scrutiny_auditor = AlertScrutinyAuditor()


def scrutinize_alert(alert: Any, timeout: float = 4.5) -> ScrutinyResult:
    """Convenience module function dispatching to global alert_scrutiny_auditor."""
    return alert_scrutiny_auditor.scrutinize_alert(alert, timeout=timeout)


def speculative_pre_scrutinize_async(alert: Any, timeout: float = 3.0) -> None:
    """Convenience module function for async speculative pre-scrutiny."""
    alert_scrutiny_auditor.speculative_pre_scrutinize_async(alert, timeout=timeout)


# Re-exported at module bottom after singleton init to prevent circular import with engine.pipeline
from engine.pipeline.scrutiny_validators import (  # noqa: E402, F401
    validate_circuit_limit_headroom_gate,
    validate_l2_l3_resting_wall_gate,
    validate_market_breadth_alignment_gate,
    validate_option_spread_friction_gate,
    validate_physical_settlement_gate,
    validate_sector_rrg_alignment_gate,
    validate_statutory_friction_expectancy,
    validate_tbt_and_l2_depth_gate,
)
