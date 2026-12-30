"""engine/expiry_distortion_shield.py — Causal Expiry-Day Distortion & Flow-Persistence Shield.

Detects descriptive market-structure risk states where index prints can diverge from
broad cash participation (inspired by SEBI's July 2025 index-expiry distortion findings),
strictly WITHOUT asserting intent, spoofing, or legal manipulation:
  1. Heavyweight Concentration vs Breadth Divergence (top-2 constituent share of weighted
     move vs rest-of-basket participation; fully symmetric for BULL and BEAR moves).
  2. Expiry VWAP Window Aggression (15:00-15:30 IST bar-volume surge + reversal wick
     rejection relative to same-session median 5m bars; never raw daily RVOL).
  3. Resting Depth vs Executed Flow Persistence (discounts unexecuted resting depth when
     cancellations overwhelm executed volume, without labeling cancellations as spoofing).

Fail-closed honesty:
  - Missing quotes/bars/TBT inputs yield status="UNAVAILABLE" (never fabricated scores).
  - Outside active expiry VWAP windows, VWAP aggression reports "OUTSIDE_WINDOW".
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Optional

import numpy as np
import pandas as pd

from config.constants import IST
from engine.alert_identity import canonical_alert_symbol
from market.ohlcv_utils import isolate_session_bars, normalize_ohlcv_df
from market.rule_schedule import closing_vwap_window, is_expiring_index_contract


@dataclass(frozen=True)
class ConcentrationReport:
    status: str  # OK | UNAVAILABLE
    direction: str  # BULLISH | BEARISH | NEUTRAL
    reporting_count: int
    coverage_weight_pct: float
    weighted_move_pct: Optional[float]
    top2_symbols: list[str]
    top2_directional_share: Optional[float]
    rest_weighted_move_pct: Optional[float]
    breadth_adv_pct: Optional[float]
    breadth_dec_pct: Optional[float]
    concentrated_distortion: bool
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class VWAPWindowAggressionReport:
    status: str  # OK | OUTSIDE_WINDOW | UNAVAILABLE
    bar_impulse_ratio: Optional[float]
    recent_range_bps: Optional[float]
    reversal_wick_ratio: Optional[float]
    aggression_spike: bool
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FlowPersistenceReport:
    status: str  # OK | UNAVAILABLE
    executed_qty: float
    displayed_cancelled_qty: float
    cancel_to_fill_ratio: Optional[float]
    persistence_score: Optional[float]
    discount_resting_depth: bool
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ExpiryDistortionAssessment:
    index: str
    as_of_ist: str
    is_expiry: bool
    risk_level: str  # NORMAL | ELEVATED_WATCH | DISTORTION_VETO | UNAVAILABLE
    recommended_action: (
        str  # PASS | PREFER_SPREAD_OR_REDUCE | NO_TRADE_EXPIRY_DISTORTION | NO_DATA_PASS_THROUGH
    )
    signals_triggered: list[str] = field(default_factory=list)
    concentration: dict[str, Any] = field(default_factory=dict)
    vwap_window: dict[str, Any] = field(default_factory=dict)
    flow_persistence: dict[str, Any] = field(default_factory=dict)
    provenance: str = "UNAVAILABLE"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_ltp_chg(q: Any) -> tuple[float, Optional[float]]:
    if q is None:
        return 0.0, None
    if isinstance(q, dict):
        ltp = float(q.get("last_price") or q.get("ltp") or 0.0)
        raw_chg = q.get("change_pct")
    else:
        ltp = float(getattr(q, "last_price", 0.0) or getattr(q, "ltp", 0.0) or 0.0)
        raw_chg = getattr(q, "change_pct", None)
    if ltp <= 0 or raw_chg is None:
        return ltp, None
    try:
        chg = float(raw_chg)
    except (TypeError, ValueError):
        return ltp, None
    if not np.isfinite(chg):
        return ltp, None
    return ltp, chg


def evaluate_heavyweight_concentration(
    index_symbol: str,
    quotes_map: Optional[dict[str, Any]],
    *,
    min_reporting: int = 4,
    min_weighted_move_pct: float = 0.25,
    top2_share_threshold: float = 0.75,
    rest_flat_max_pct: float = 0.08,
) -> ConcentrationReport:
    """Measure whether top-2 heavyweights account for an outsized share of an index move."""
    from engine.constituent_lead_lag import INDEX_CONSTITUENT_WEIGHTS

    clean = canonical_alert_symbol(index_symbol).upper()
    weights = INDEX_CONSTITUENT_WEIGHTS.get(clean)
    if not weights or not quotes_map:
        return ConcentrationReport(
            status="UNAVAILABLE",
            direction="NEUTRAL",
            reporting_count=0,
            coverage_weight_pct=0.0,
            weighted_move_pct=None,
            top2_symbols=[],
            top2_directional_share=None,
            rest_weighted_move_pct=None,
            breadth_adv_pct=None,
            breadth_dec_pct=None,
            concentrated_distortion=False,
            reason="Missing constituent weights or quotes",
        )

    contribs: list[tuple[str, float, float, float]] = []
    total_w = 0.0
    adv_n = 0
    dec_n = 0
    for sym, w in weights.items():
        q = quotes_map.get(f"NSE:{sym}") or quotes_map.get(sym)
        ltp, chg = _extract_ltp_chg(q)
        if ltp <= 0 or chg is None:
            continue
        total_w += w
        contribs.append((sym, w, chg, w * chg))
        if chg > 0.05:
            adv_n += 1
        elif chg < -0.05:
            dec_n += 1

    if len(contribs) < max(3, int(min_reporting)) or total_w <= 0.0:
        return ConcentrationReport(
            status="UNAVAILABLE",
            direction="NEUTRAL",
            reporting_count=len(contribs),
            coverage_weight_pct=round(total_w * 100.0, 1),
            weighted_move_pct=None,
            top2_symbols=[],
            top2_directional_share=None,
            rest_weighted_move_pct=None,
            breadth_adv_pct=None,
            breadth_dec_pct=None,
            concentrated_distortion=False,
            reason=f"Insufficient constituent coverage ({len(contribs)}/{min_reporting})",
        )

    net_contrib = sum(c[3] for c in contribs)
    norm_move = net_contrib / total_w
    direction = (
        "BULLISH"
        if norm_move >= min_weighted_move_pct
        else ("BEARISH" if norm_move <= -min_weighted_move_pct else "NEUTRAL")
    )

    n_rep = len(contribs)
    adv_pct = round((adv_n / n_rep) * 100.0, 1)
    dec_pct = round((dec_n / n_rep) * 100.0, 1)

    if direction == "NEUTRAL":
        return ConcentrationReport(
            status="OK",
            direction="NEUTRAL",
            reporting_count=n_rep,
            coverage_weight_pct=round(total_w * 100.0, 1),
            weighted_move_pct=round(norm_move, 3),
            top2_symbols=[],
            top2_directional_share=0.0,
            rest_weighted_move_pct=round(norm_move, 3),
            breadth_adv_pct=adv_pct,
            breadth_dec_pct=dec_pct,
            concentrated_distortion=False,
            reason="Weighted constituent move inside neutral band",
        )

    sign = 1.0 if direction == "BULLISH" else -1.0
    # Rank by aligned directional contribution (symmetric for BULL and BEAR)
    ranked = sorted(contribs, key=lambda x: sign * x[3], reverse=True)
    top2 = ranked[:2]
    rest = ranked[2:]

    top2_syms = [x[0] for x in top2]
    top2_dir_contrib = sum(max(0.0, sign * x[3]) for x in top2)
    # Gross aligned contribution avoids division cancellation when losers offset gainers
    gross_aligned = sum(max(0.0, sign * x[3]) for x in contribs)
    top2_share = (top2_dir_contrib / gross_aligned) if gross_aligned > 1e-9 else 0.0

    rest_w = sum(x[1] for x in rest)
    rest_move = (sum(x[3] for x in rest) / rest_w) if rest_w > 1e-9 else 0.0

    breadth_stalls_or_opposes = (adv_pct < 50.0) if direction == "BULLISH" else (dec_pct < 50.0)
    rest_stalls = (sign * rest_move) <= rest_flat_max_pct
    distorted = bool(
        top2_share >= top2_share_threshold and (breadth_stalls_or_opposes or rest_stalls)
    )
    reason = (
        f"Top-2 ({', '.join(top2_syms)}) drive {top2_share * 100:.0f}% of aligned "
        f"{direction.lower()} move while remaining basket averages {rest_move:+.2f}%"
        if distorted
        else "Broad constituent participation aligned with weighted move"
    )
    return ConcentrationReport(
        status="OK",
        direction=direction,
        reporting_count=n_rep,
        coverage_weight_pct=round(total_w * 100.0, 1),
        weighted_move_pct=round(norm_move, 3),
        top2_symbols=top2_syms,
        top2_directional_share=round(top2_share, 3),
        rest_weighted_move_pct=round(rest_move, 3),
        breadth_adv_pct=adv_pct,
        breadth_dec_pct=dec_pct,
        concentrated_distortion=distorted,
        reason=reason,
    )


def evaluate_expiry_vwap_aggression(
    bars_5m: Optional[pd.DataFrame],
    *,
    as_of_dt: Optional[datetime] = None,
    is_expiry: bool = True,
    burst_bar_ratio: float = 2.2,
    reversal_wick_threshold: float = 0.55,
) -> VWAPWindowAggressionReport:
    """Detect abnormal bar-volume surge and wick rejection inside the 15:00-15:30 VWAP window."""
    ref = as_of_dt or datetime.now(IST)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=IST)
    else:
        ref = ref.astimezone(IST)

    if not closing_vwap_window(ref, is_expiry=is_expiry):
        return VWAPWindowAggressionReport(
            status="OUTSIDE_WINDOW",
            bar_impulse_ratio=None,
            recent_range_bps=None,
            reversal_wick_ratio=None,
            aggression_spike=False,
            reason="Outside 15:00-15:30 IST expiry VWAP window",
        )

    if bars_5m is None or len(bars_5m) < 8:
        return VWAPWindowAggressionReport(
            status="UNAVAILABLE",
            bar_impulse_ratio=None,
            recent_range_bps=None,
            reversal_wick_ratio=None,
            aggression_spike=False,
            reason="Insufficient intraday 5m bars for VWAP window check",
        )

    try:
        df = normalize_ohlcv_df(bars_5m.copy())
        sess = isolate_session_bars(df, session_date=ref.date())
    except Exception:
        sess = df if "df" in locals() else pd.DataFrame()

    if sess is None or len(sess) < 8:
        return VWAPWindowAggressionReport(
            status="UNAVAILABLE",
            bar_impulse_ratio=None,
            recent_range_bps=None,
            reversal_wick_ratio=None,
            aggression_spike=False,
            reason="Insufficient current-session 5m bars",
        )

    # Causal prefix: exclude any bars stamped strictly after ref
    naive_ref = ref.replace(tzinfo=None)
    if isinstance(sess.index, pd.DatetimeIndex):
        sess = sess[sess.index <= naive_ref]
    if len(sess) < 8:
        return VWAPWindowAggressionReport(
            status="UNAVAILABLE",
            bar_impulse_ratio=None,
            recent_range_bps=None,
            reversal_wick_ratio=None,
            aggression_spike=False,
            reason="Insufficient causal bars up to as_of_dt",
        )

    base_vols = pd.to_numeric(sess["volume"].iloc[:-1], errors="coerce").dropna()
    base_vols = base_vols[base_vols > 0]
    last_bar = sess.iloc[-1]
    last_vol = float(last_bar.get("volume") or 0.0)
    last_o = float(last_bar.get("open") or 0.0)
    last_h = float(last_bar.get("high") or 0.0)
    last_l = float(last_bar.get("low") or 0.0)
    last_c = float(last_bar.get("close") or 0.0)

    if len(base_vols) < 5 or last_vol <= 0 or last_h <= last_l or last_c <= 0:
        return VWAPWindowAggressionReport(
            status="UNAVAILABLE",
            bar_impulse_ratio=None,
            recent_range_bps=None,
            reversal_wick_ratio=None,
            aggression_spike=False,
            reason="Missing bar volume or non-positive range (spot index has no traded volume)",
        )

    med_vol = float(base_vols.median())
    bar_ratio = last_vol / med_vol if med_vol > 0 else 0.0
    rng = last_h - last_l
    range_bps = (rng / last_c) * 10_000.0
    upper_wick = max(0.0, last_h - max(last_o, last_c))
    lower_wick = max(0.0, min(last_o, last_c) - last_l)
    wick_ratio = max(upper_wick, lower_wick) / rng if rng > 0 else 0.0

    spike = bool(bar_ratio >= burst_bar_ratio and wick_ratio >= reversal_wick_threshold)
    reason = (
        f"Expiry VWAP bar volume {bar_ratio:.2f}x session median with {wick_ratio * 100:.0f}% rejection wick"
        if spike
        else "Expiry VWAP window bar volume and wick structure within normal bounds"
    )
    return VWAPWindowAggressionReport(
        status="OK",
        bar_impulse_ratio=round(bar_ratio, 2),
        recent_range_bps=round(range_bps, 1),
        reversal_wick_ratio=round(wick_ratio, 3),
        aggression_spike=spike,
        reason=reason,
    )


def evaluate_resting_vs_executed_persistence(
    *,
    executed_qty: Optional[float],
    displayed_cancelled_qty: Optional[float],
    displayed_added_qty: Optional[float] = None,
    min_total_events_qty: float = 100.0,
    high_cancel_to_fill_ratio: float = 8.0,
) -> FlowPersistenceReport:
    """Discount unexecuted resting depth when cancellations dwarf executed fills.

    Never characterizes cancelled resting orders as spoofing or unlawful intent.
    """
    if executed_qty is None or displayed_cancelled_qty is None:
        return FlowPersistenceReport(
            status="UNAVAILABLE",
            executed_qty=0.0,
            displayed_cancelled_qty=0.0,
            cancel_to_fill_ratio=None,
            persistence_score=None,
            discount_resting_depth=False,
            reason="Missing executed or cancelled depth quantities",
        )
    exec_q = max(0.0, float(executed_qty))
    canc_q = max(0.0, float(displayed_cancelled_qty))
    add_q = (
        max(0.0, float(displayed_added_qty))
        if displayed_added_qty is not None
        else (exec_q + canc_q)
    )
    if (exec_q + canc_q) < min_total_events_qty:
        return FlowPersistenceReport(
            status="UNAVAILABLE",
            executed_qty=exec_q,
            displayed_cancelled_qty=canc_q,
            cancel_to_fill_ratio=None,
            persistence_score=None,
            discount_resting_depth=False,
            reason="Insufficient resting/executed sample volume",
        )

    c2f = canc_q / max(1.0, exec_q)
    denom = max(1.0, add_q)
    persistence = max(0.0, min(1.0, exec_q / denom))
    discount = bool(c2f >= high_cancel_to_fill_ratio and persistence < 0.15)
    reason = (
        f"Low resting-depth persistence ({persistence * 100:.1f}% executed; cancel/fill {c2f:.1f}x); discount displayed walls"
        if discount
        else "Resting depth persistence within normal execution bounds"
    )
    return FlowPersistenceReport(
        status="OK",
        executed_qty=round(exec_q, 2),
        displayed_cancelled_qty=round(canc_q, 2),
        cancel_to_fill_ratio=round(c2f, 2),
        persistence_score=round(persistence, 3),
        discount_resting_depth=discount,
        reason=reason,
    )


def evaluate_expiry_distortion_shield(
    index_symbol: str,
    *,
    quotes_map: Optional[dict[str, Any]] = None,
    bars_5m: Optional[pd.DataFrame] = None,
    as_of_dt: Optional[datetime] = None,
    is_expiry: Optional[bool] = None,
    tbt_activity: Optional[dict[str, Any]] = None,
) -> ExpiryDistortionAssessment:
    """Combine constituent concentration, VWAP window aggression, and depth persistence."""
    ref = as_of_dt or datetime.now(IST)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=IST)
    else:
        ref = ref.astimezone(IST)

    clean = canonical_alert_symbol(index_symbol).upper()
    exp_flag = (
        bool(is_expiry) if is_expiry is not None else is_expiring_index_contract(clean, ref.date())
    )

    conc = evaluate_heavyweight_concentration(clean, quotes_map)
    vwap_rep = evaluate_expiry_vwap_aggression(bars_5m, as_of_dt=ref, is_expiry=exp_flag)
    flow_rep = evaluate_resting_vs_executed_persistence(
        executed_qty=(tbt_activity or {}).get("executed_qty"),
        displayed_cancelled_qty=(tbt_activity or {}).get("displayed_cancelled_qty"),
        displayed_added_qty=(tbt_activity or {}).get("displayed_added_qty"),
    )

    available_checks = [
        conc.status == "OK",
        vwap_rep.status == "OK",
        flow_rep.status == "OK",
    ]
    if not any(available_checks):
        return ExpiryDistortionAssessment(
            index=clean,
            as_of_ist=ref.strftime("%Y-%m-%d %H:%M:%S IST"),
            is_expiry=exp_flag,
            risk_level="UNAVAILABLE",
            recommended_action="NO_DATA_PASS_THROUGH",
            signals_triggered=[],
            concentration=conc.to_dict(),
            vwap_window=vwap_rep.to_dict(),
            flow_persistence=flow_rep.to_dict(),
            provenance="UNAVAILABLE",
        )

    triggered: list[str] = []
    if conc.concentrated_distortion:
        triggered.append("HEAVYWEIGHT_CONCENTRATION_DIVERGENCE")
    if vwap_rep.aggression_spike:
        triggered.append("EXPIRY_VWAP_WINDOW_AGGRESSION_SPIKE")
    if flow_rep.discount_resting_depth:
        triggered.append("LOW_RESTING_DEPTH_PERSISTENCE")

    if exp_flag and (
        (
            "HEAVYWEIGHT_CONCENTRATION_DIVERGENCE" in triggered
            and "EXPIRY_VWAP_WINDOW_AGGRESSION_SPIKE" in triggered
        )
        or len(triggered) >= 2
    ):
        risk_level = "DISTORTION_VETO"
        action = "NO_TRADE_EXPIRY_DISTORTION"
    elif triggered:
        risk_level = "ELEVATED_WATCH"
        action = "PREFER_SPREAD_OR_REDUCE"
    else:
        risk_level = "NORMAL"
        action = "PASS"

    return ExpiryDistortionAssessment(
        index=clean,
        as_of_ist=ref.strftime("%Y-%m-%d %H:%M:%S IST"),
        is_expiry=exp_flag,
        risk_level=risk_level,
        recommended_action=action,
        signals_triggered=triggered,
        concentration=conc.to_dict(),
        vwap_window=vwap_rep.to_dict(),
        flow_persistence=flow_rep.to_dict(),
        provenance="REAL/DERIVED",
    )


# ── Event-Driven High-Resolution Expiry Monitor (WS-only, 0 REST) ────────────

import threading as _threading
from datetime import time as _dtime

_MONITORED_INDICES: tuple[str, ...] = (
    "NIFTY",
    "BANKNIFTY",
    "FINNIFTY",
    "MIDCPNIFTY",
    "SENSEX",
    "BANKEX",
)
_STATE_LOCK = _threading.Lock()
_LATEST_STATES: dict[str, dict[str, Any]] = {}


def reset_all() -> None:
    """Clear in-memory latest expiry distortion states (for hermetic tests)."""
    with _STATE_LOCK:
        _LATEST_STATES.clear()


def is_high_res_expiry_monitor_window(
    as_of_dt: Optional[datetime] = None,
) -> tuple[bool, list[str]]:
    """Return ``(active, expiring_indices)`` strictly inside 14:55-15:30 IST on actual expiry days.

    Uses ``market.rule_schedule.is_expiring_index_contract`` (zero hardcoded weekday guesses).
    """
    ref = as_of_dt or datetime.now(IST)
    ref = ref.replace(tzinfo=IST) if ref.tzinfo is None else ref.astimezone(IST)
    t = ref.time()
    if not (_dtime(14, 55) <= t <= _dtime(15, 30)):
        return False, []
    expiring = [sym for sym in _MONITORED_INDICES if is_expiring_index_contract(sym, ref.date())]
    return bool(expiring), expiring


def get_latest_expiry_distortion_states() -> dict[str, dict[str, Any]]:
    """Return shallow snapshot of latest WS-derived expiry distortion assessments."""
    with _STATE_LOCK:
        return {k: dict(v) for k, v in _LATEST_STATES.items()}


def poll_active_expiry_distortion_monitor(
    *,
    as_of_dt: Optional[datetime] = None,
    quotes_map: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Run zero-REST WS-only distortion check strictly during expiring-index 14:55-15:30 IST."""
    active, expiring = is_high_res_expiry_monitor_window(as_of_dt)
    if not active:
        return {"status": "OUTSIDE_EXPIRY_WINDOW", "expiring_indices": []}

    ref = as_of_dt or datetime.now(IST)
    ref = ref.replace(tzinfo=IST) if ref.tzinfo is None else ref.astimezone(IST)
    from engine.constituent_lead_lag import INDEX_CONSTITUENT_WEIGHTS

    results: dict[str, dict[str, Any]] = {}
    for idx_sym in expiring:
        q_src = quotes_map
        if q_src is None:
            weights = INDEX_CONSTITUENT_WEIGHTS.get(idx_sym) or {}
            if weights:
                try:
                    from market.quotes import get_quote

                    q_src = get_quote([f"NSE:{s}" for s in weights], ws_only=True) or {}
                except Exception:
                    q_src = {}
        bars_5m = None
        try:
            from engine.market_matrix import get_market_matrix

            bars_5m = get_market_matrix().get_candles_df(idx_sym, timeframe="5m", limit=40)
        except Exception:
            bars_5m = None
        assessment = evaluate_expiry_distortion_shield(
            idx_sym,
            quotes_map=q_src,
            bars_5m=bars_5m,
            as_of_dt=ref,
            is_expiry=True,
        ).to_dict()
        results[idx_sym] = assessment

    with _STATE_LOCK:
        _LATEST_STATES.update(results)
    return {"status": "OK", "expiring_indices": expiring, "assessments": results}
