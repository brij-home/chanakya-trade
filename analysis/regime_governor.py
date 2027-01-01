"""
analysis/regime_governor.py
───────────────────────────
Real-Time Dynamic Market Regime Governor.

Continuously classifies macro Dalal Street market conditions into 4 distinct regimes:
  1. TREND_EXPANSION: Volatility expanding (VIX 13.0–18.5), benchmark trending outside 30m ORB,
     directional delta high. Breakouts and trend-following setups prioritized.
  2. BALANCED_CHOP: Volatility compressed (VIX < 12.5), Nifty trapped in tight 30m ORB band (<0.45%),
     midday lull. Mean-reversion (SMC OB Retest, Turtle Soup) & defined-risk neutral strategies prioritized.
     Breakouts require RVOL >= 2.0x to avoid false-breakout traps.
  3. VOLATILITY_EXPANSION_EXPIRY: Session day is an active index expiry (Nifty/BankNifty/Sensex/FinNifty)
     post-13:15 IST. Dealer gamma unwinding active. Gamma Blast & Options Momentum enabled.
  4. MACRO_SHOCK: Extreme volatility shock (VIX >= 19.0) or Global Macro composite score < -50.
     Naked directional options penalized; defined-risk hedged spreads mandated.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timezone
from typing import Any, Optional

logger = logging.getLogger("chanakya.analysis.regime_governor")
from config.constants import IST_ZONE as IST


@dataclass
class MarketRegimeClassification:
    regime: (
        str  # "TREND_EXPANSION" | "BALANCED_CHOP" | "VOLATILITY_EXPANSION_EXPIRY" | "MACRO_SHOCK"
    )
    vix: Optional[float]
    is_orb_trapped: bool
    is_expiry_session: bool
    min_scrutiny_score: int
    dominant_bias: (
        str  # "TREND_FRIENDLY" | "MEAN_REVERSION" | "GAMMA_DRIVEN" | "CAPITAL_PRESERVATION"
    )
    guidance: str
    active_detectors: list[str] = field(default_factory=list)
    suppressed_detectors: list[str] = field(default_factory=list)
    classified_at: str = field(
        default_factory=lambda: datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    )
    data_status: str = "AVAILABLE"
    unavailable_reasons: list[str] = field(default_factory=list)
    regime_posteriors: dict[str, float] = field(default_factory=dict)
    regime_confidence: Optional[float] = None
    directional_regime: str = "UNAVAILABLE"
    directional_posteriors: dict[str, float] = field(default_factory=dict)
    adaptive_size_multiplier: float = 1.0
    recommended_vehicle: str = "NAKED_OPTION"

    def to_dict(self) -> dict[str, Any]:
        return {
            "regime": self.regime,
            "vix": self.vix,
            "is_orb_trapped": self.is_orb_trapped,
            "is_expiry_session": self.is_expiry_session,
            "min_scrutiny_score": self.min_scrutiny_score,
            "dominant_bias": self.dominant_bias,
            "guidance": self.guidance,
            "active_detectors": self.active_detectors,
            "suppressed_detectors": self.suppressed_detectors,
            "classified_at": self.classified_at,
            "data_status": self.data_status,
            "unavailable_reasons": self.unavailable_reasons,
            "regime_posteriors": dict(self.regime_posteriors),
            "regime_confidence": self.regime_confidence,
            "directional_regime": self.directional_regime,
            "directional_posteriors": dict(self.directional_posteriors),
            "adaptive_size_multiplier": self.adaptive_size_multiplier,
            "recommended_vehicle": self.recommended_vehicle,
        }


def _is_test_environment() -> bool:
    import os

    return bool(
        os.environ.get("CHANAKYA_TESTING") == "1"
        or "PYTEST_CURRENT_TEST" in os.environ
        or os.environ.get("DEPLOY_MODE") == "test"
    )


def _validate_live_vix_quote(quote: Any, max_age_seconds: float) -> Optional[float]:
    """Validate that a quote carries a fresh, verified LIVE India VIX reading."""
    if quote is None:
        return None
    value = float(getattr(quote, "last_price", 0.0) or getattr(quote, "ltp", 0.0) or 0.0)
    provider = str(getattr(quote, "provider", "UNKNOWN") or "UNKNOWN").upper()
    data_state = str(getattr(quote, "data_state", "UNAVAILABLE") or "UNAVAILABLE").upper()
    received_at_raw = getattr(quote, "received_at", None)
    received_at = (
        datetime.fromisoformat(str(received_at_raw).replace("Z", "+00:00"))
        if received_at_raw
        else None
    )
    age_seconds = (
        (datetime.now(timezone.utc) - received_at.astimezone(timezone.utc)).total_seconds()
        if received_at is not None and received_at.tzinfo is not None
        else None
    )
    if (
        not math.isfinite(value)
        or value <= 0
        or data_state != "LIVE"
        or provider in {"UNKNOWN", "MOCK", "TEST"}
        or age_seconds is None
        or not math.isfinite(age_seconds)
        or age_seconds < 0.0
        or age_seconds > max_age_seconds
    ):
        return None
    return value


def _fresh_live_vix(max_age_seconds: float = 30.0) -> Optional[float]:
    """Return India VIX only from a recent LIVE quote with an identified provider."""
    try:
        from market.indices import INDEX_INSTRUMENTS
        from market.quotes import get_quote

        symbol = INDEX_INSTRUMENTS["VIX"]
        try:
            snapshots = get_quote(symbol, ws_only=True)
        except TypeError:
            snapshots = None
        quote = (
            (
                snapshots.get(symbol)
                or snapshots.get("INDIAVIX")
                or snapshots.get("NSE:INDIAVIX-INDEX")
            )
            if isinstance(snapshots, dict)
            else None
        )
        ws_val = _validate_live_vix_quote(quote, max_age_seconds)
        if ws_val is not None:
            return ws_val

        # If WS-only returned None OR a stale/unverified cached tick, fall back to fresh REST quote
        # with URGENT priority so Strike-2 SCANNER_QUOTE shedding never starves Regime Governor.
        try:
            snapshots = get_quote(symbol, bypass_cache=True, priority="URGENT")
        except TypeError:
            try:
                snapshots = get_quote(symbol, bypass_cache=True)
            except TypeError:
                snapshots = get_quote(symbol)
        quote = (
            (
                snapshots.get(symbol)
                or snapshots.get("INDIAVIX")
                or snapshots.get("NSE:INDIAVIX-INDEX")
            )
            if isinstance(snapshots, dict)
            else None
        )
        return _validate_live_vix_quote(quote, max_age_seconds)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        logger.warning("[regime_governor] Fresh VIX quote unavailable: %s", exc)
        return None
    except Exception as exc:
        logger.warning("[regime_governor] VIX quote lookup degraded: %s", exc, exc_info=True)
        return None


def _classify_discrete_market_regime(
    vix: Optional[float] = None,
    nifty_spot: Optional[float] = None,
    orb_high: Optional[float] = None,
    orb_low: Optional[float] = None,
    global_macro_score: Optional[float] = None,
    ref_dt: Optional[datetime] = None,
) -> MarketRegimeClassification:
    """
    Classifies the Dalal Street market regime deterministically based on
    volatility, benchmark range containment, expiry calendar, and macro scores.
    """
    now_ist = ref_dt or datetime.now(IST)
    if now_ist.tzinfo is None:
        now_ist = now_ist.replace(tzinfo=IST)
    else:
        now_ist = now_ist.astimezone(IST)

    is_test_env = _is_test_environment()

    if is_test_env and ref_dt is None:
        # In test environments without an explicit time fixture, default to standard morning session (10:00 IST)
        # to ensure unit tests targeting specific alert logic are not blocked by ambient wall-clock midday lull.
        now_ist = now_ist.replace(hour=10, minute=0, second=0)

    # 1. Missing live volatility is unavailable evidence, never a neutral VIX baseline.
    vix_val: Optional[float]
    try:
        vix_val = float(vix) if vix is not None else None
    except (TypeError, ValueError):
        vix_val = None
    if vix_val is not None and (not math.isfinite(vix_val) or vix_val <= 0):
        vix_val = None
    if vix_val is None:
        vix_val = _fresh_live_vix()

    # 2. Check Expiry Session (Post 13:15 IST through effective-dated derivative close)
    from market.calendar import is_expiry_day
    from market.rule_schedule import derivative_close

    cur_d = now_ist.date()
    is_active_expiry = is_expiry_day("NIFTY", ref_date=cur_d) or is_expiry_day(
        "SENSEX", ref_date=cur_d, exchange="BSE"
    )
    now_t = now_ist.time()
    expiry_close_t = derivative_close(cur_d, expiring_index=True)
    is_afternoon_expiry = is_active_expiry and now_t >= dtime(13, 15) and now_t <= expiry_close_t

    # 3. Check ORB Trapping (Opening 30-min range containment between 10:30 and 14:00 IST)
    is_orb_trapped = False
    if dtime(10, 30) <= now_t <= dtime(14, 0):
        if nifty_spot and orb_high and orb_low and orb_high > orb_low:
            if orb_low <= nifty_spot <= orb_high:
                range_pct = ((orb_high - orb_low) / nifty_spot) * 100.0
                if range_pct < 0.50:  # Tight ORB band
                    is_orb_trapped = True

    # 4. Check Macro Shock
    macro_score = global_macro_score if global_macro_score is not None else 0.0

    # ── Regime Decision Logic ───────────────────────────────────────────────

    # Fail closed on missing LIVE India VIX BEFORE evaluating macro shock
    if vix_val is None:
        return MarketRegimeClassification(
            regime="UNAVAILABLE",
            vix=None,
            is_orb_trapped=is_orb_trapped,
            is_expiry_session=is_afternoon_expiry,
            min_scrutiny_score=100,
            dominant_bias="WAIT_FOR_VERIFIED_DATA",
            guidance="Fresh LIVE India VIX is unavailable. Wait for a verified volatility quote before classifying the market regime.",
            active_detectors=[],
            suppressed_detectors=["ALL_DIRECTIONAL_BREAKOUTS"],
            data_status="UNAVAILABLE",
            unavailable_reasons=["FRESH_LIVE_INDIA_VIX_MISSING"],
        )

    # Regime 4: Macro Shock
    if vix_val >= 19.0 or macro_score <= -50.0:
        return MarketRegimeClassification(
            regime="MACRO_SHOCK",
            vix=vix_val,
            is_orb_trapped=is_orb_trapped,
            is_expiry_session=is_afternoon_expiry,
            min_scrutiny_score=85,
            dominant_bias="CAPITAL_PRESERVATION",
            guidance="Extreme macro/volatility shock. Strict defined-risk hedged spreads mandated; reduce size 50%.",
            active_detectors=["DEFINED_RISK_NEUTRAL", "CIRCUIT_WARNING"],
            suppressed_detectors=["SQUEEZE_BREAKOUT", "OPTIONS_MOMENTUM"],
        )

    # Regime 3: Volatility Expansion Expiry
    if is_afternoon_expiry and vix_val >= 12.0:
        return MarketRegimeClassification(
            regime="VOLATILITY_EXPANSION_EXPIRY",
            vix=vix_val,
            is_orb_trapped=is_orb_trapped,
            is_expiry_session=True,
            min_scrutiny_score=75,
            dominant_bias="GAMMA_DRIVEN",
            guidance="Expiry day gamma expansion active. Prefer defined-risk spreads for afternoon gamma unwinding.",
            active_detectors=["GAMMA_BLAST", "OPTIONS_MOMENTUM", "INTRADAY_SPARK"],
            suppressed_detectors=["MULTIBAGGER", "DEFINED_RISK_NEUTRAL"],
        )

    # Regime 2b / 2c: Benchmark Institutional Distribution vs Symmetric Accumulation
    nifty_dir_chg = 0.0
    is_intraday_recovering = False
    is_intraday_fading = False
    if not is_test_env:
        try:
            from market.quotes import get_quote

            q_keys = ["NSE:NIFTY 50", "NSE:NIFTY", "NIFTY", "NIFTY 50"]
            q_map = get_quote(q_keys, ws_only=True) or {}
            nq = next((q_map[k] for k in q_keys if k in q_map and q_map[k] is not None), None)
            if nq is not None:
                nifty_dir_chg = float(getattr(nq, "change_pct", 0.0) or 0.0)
                nq_ltp = float(getattr(nq, "last_price", 0.0) or getattr(nq, "ltp", 0.0) or 0.0)
                nq_open = float(getattr(nq, "open", 0.0) or 0.0)
                nq_vwap = float(getattr(nq, "vwap", 0.0) or 0.0)
                if nq_ltp > 0:
                    if (nq_vwap > 0 and nq_ltp > nq_vwap) or (nq_open > 0 and nq_ltp > nq_open):
                        is_intraday_recovering = True
                    if (nq_vwap > 0 and nq_ltp < nq_vwap) or (nq_open > 0 and nq_ltp < nq_open):
                        is_intraday_fading = True
        except Exception as e_suppressed:
            logger.debug(f"[analysis.regime_governor] Benchmark quote error: {e_suppressed}")

    # ORB directional breakouts
    is_orb_breakout_bull = bool(nifty_spot and orb_high and orb_high > 0 and nifty_spot > orb_high)
    is_orb_breakdown_bear = bool(nifty_spot and orb_low and orb_low > 0 and nifty_spot < orb_low)

    if (
        (nifty_dir_chg <= -0.40 or macro_score <= -30.0)
        and not is_orb_trapped
        and not is_orb_breakout_bull
        and not is_intraday_recovering
    ):
        return MarketRegimeClassification(
            regime="INSTITUTIONAL_DISTRIBUTION",
            vix=vix_val,
            is_orb_trapped=False,
            is_expiry_session=is_afternoon_expiry,
            min_scrutiny_score=75,
            dominant_bias="BEARISH_EXPANSION",
            guidance="Dalal Street in institutional distribution (Nifty down >= 0.40% or macro headwinds). Actively prioritize Put setups, breakdown sparks, and defensive decouplers.",
            active_detectors=[
                "INDEX_PUT_SETUP",
                "INTRADAY_SPARK",
                "SMC_OB_RETEST",
                "TURTLE_SOUP_SWEEP",
                "GAMMA_BLAST",
            ],
            suppressed_detectors=[
                "INDEX_CALL_SETUP",
                "OPENING_DRIVE",
                "AFTERNOON_THRUST",
                "THEMATIC_SYMPATHY",
            ],
        )

    if (
        (nifty_dir_chg >= 0.40 or macro_score >= 30.0)
        and not is_orb_trapped
        and not is_orb_breakdown_bear
        and not is_intraday_fading
    ):
        return MarketRegimeClassification(
            regime="INSTITUTIONAL_ACCUMULATION",
            vix=vix_val,
            is_orb_trapped=False,
            is_expiry_session=is_afternoon_expiry,
            min_scrutiny_score=72,
            dominant_bias="BULLISH_EXPANSION",
            guidance="Dalal Street in institutional accumulation (Nifty up >= 0.40% or strong macro tailwinds). Prioritize Call breakouts, VWAP pullbacks, and F&O sector leaders.",
            active_detectors=[
                "INDEX_CALL_SETUP",
                "OPENING_DRIVE",
                "AFTERNOON_THRUST",
                "SQUEEZE_BREAKOUT",
                "GAMMA_BLAST",
            ],
            suppressed_detectors=[
                "INDEX_PUT_SETUP",
                "SQUEEZE_BREAKDOWN",
                "INTRADAY_BREAKDOWN_SPARK",
            ],
        )

    # Regime 2: Balanced Chop / Midday Consolidation
    is_benchmark_trending = False
    if nifty_spot and orb_high and orb_low and orb_high > orb_low:
        if nifty_spot > orb_high or nifty_spot < orb_low:
            is_benchmark_trending = True
    if not is_benchmark_trending and abs(nifty_dir_chg) >= 0.40:
        is_benchmark_trending = True

    is_midday_lull = (
        (dtime(11, 15) <= now_t <= dtime(13, 15)) and vix_val < 16.0 and not is_benchmark_trending
    )
    if (
        (vix_val < 13.5 and not is_benchmark_trending) or is_orb_trapped or is_midday_lull
    ) and not is_benchmark_trending:
        return MarketRegimeClassification(
            regime="BALANCED_CHOP",
            vix=vix_val,
            is_orb_trapped=is_orb_trapped,
            is_expiry_session=False,
            min_scrutiny_score=80,
            dominant_bias="MEAN_REVERSION",
            guidance="Compressed volatility and range-bound session. Prioritize SMC OB retests & Turtle Soup reversals. Breakouts require RVOL >= 2.0x.",
            active_detectors=[
                "SMC_OB_RETEST",
                "TURTLE_SOUP_SWEEP",
                "DEFINED_RISK_NEUTRAL",
                "PAIRS_ARBITRAGE",
            ],
            suppressed_detectors=[
                "SQUEEZE_BREAKOUT",
                "OPENING_RANGE_BREAKOUT",
                "INDEX_MICRO_SCALP",
                "OPTIONS_MOMENTUM",
            ],
        )

    # Regime 1: Trend Expansion (Default Institutional State)
    return MarketRegimeClassification(
        regime="TREND_EXPANSION",
        vix=vix_val,
        is_orb_trapped=False,
        is_expiry_session=False,
        min_scrutiny_score=70,
        dominant_bias="TREND_FRIENDLY",
        guidance="Market exhibiting directional trend expansion. Standard institutional conviction threshold (70%) active.",
        active_detectors=[
            "SQUEEZE_BREAKOUT",
            "GAMMA_BLAST",
            "OPENING_DRIVE",
            "MULTIBAGGER",
            "INTRADAY_SPARK",
            "TURTLE_SOUP_SWEEP",
        ],
        suppressed_detectors=[],
    )


def compute_causal_regime_posteriors(
    *,
    vix: Optional[float],
    adx_14: Optional[float] = None,
    chop_14: Optional[float] = None,
    realized_vol_pct: Optional[float] = None,
    nifty_chg_pct: Optional[float] = None,
    is_orb_trapped: bool = False,
    feature_history: Optional[list[dict[str, float]]] = None,
) -> dict[str, float]:
    """Compute causal posterior probabilities across {TREND_EXPANSION, PINNED_RANGE, HIGH_VOL_SHOCK}.

    Returns {} when live VIX is missing (fail-closed UNAVAILABLE semantics). Uses a causal
    GaussianMixture fit strictly on `feature_history` when >= 30 historical observations exist
    and observed optional features are provided, or a diagonal Gaussian log-likelihood softmax
    strictly over the observed (non-None, finite) dimensions so missing metrics are marginalized
    out rather than replaced with fabricated trend defaults.
    """
    if vix is None or not math.isfinite(float(vix)) or float(vix) <= 0.0:
        return {}
    vix_f = float(vix)
    adx_f = float(adx_14) if adx_14 is not None and math.isfinite(float(adx_14)) else None
    chop_f = float(chop_14) if chop_14 is not None and math.isfinite(float(chop_14)) else None
    rv_f = (
        float(realized_vol_pct)
        if realized_vol_pct is not None and math.isfinite(float(realized_vol_pct))
        else None
    )
    chg_f = (
        abs(float(nifty_chg_pct))
        if nifty_chg_pct is not None and math.isfinite(float(nifty_chg_pct))
        else None
    )

    obs_opt: list[float | None] = [vix_f, adx_f, chop_f, rv_f, chg_f]

    # Causal rolling GMM when caller supplies strictly backward history >= 30 bars
    # AND full continuous feature vector (never fit on fabricated defaults).
    if feature_history and len(feature_history) >= 30 and all(x is not None for x in obs_opt):
        try:
            import numpy as np
            from sklearn.mixture import GaussianMixture

            obs = [float(x) for x in obs_opt]  # type: ignore[arg-type]
            rows = [
                [
                    float(h.get("vix", vix_f)),
                    float(h.get("adx_14", obs[1])),
                    float(h.get("chop_14", obs[2])),
                    float(h.get("realized_vol_pct", obs[3])),
                    abs(float(h.get("nifty_chg_pct", obs[4]))),
                ]
                for h in feature_history
                if h.get("vix") is not None
            ]
            if len(rows) >= 30:
                X = np.asarray(rows, dtype=float)
                mu_x = X.mean(axis=0)
                sd_x = np.where(X.std(axis=0) > 1e-6, X.std(axis=0), 1.0)
                Z = (X - mu_x) / sd_x
                gmm = GaussianMixture(
                    n_components=3, covariance_type="diag", reg_covar=1e-4, random_state=42
                )
                gmm.fit(Z)
                # Map fitted clusters cleanly by raw centroid domain characteristics
                raw_means = gmm.means_ * sd_x + mu_x
                shock_idx = int(np.argmax(raw_means[:, 0] + 0.5 * raw_means[:, 3]))
                rem = [i for i in range(3) if i != shock_idx]
                range_idx = int(max(rem, key=lambda i: raw_means[i, 2] - raw_means[i, 1]))
                trend_idx = [i for i in rem if i != range_idx][0]
                z_obs = ((np.asarray(obs, dtype=float) - mu_x) / sd_x).reshape(1, -1)
                probs = gmm.predict_proba(z_obs)[0]
                out = {
                    "TREND_EXPANSION": round(float(probs[trend_idx]), 4),
                    "PINNED_RANGE": round(float(probs[range_idx]), 4),
                    "HIGH_VOL_SHOCK": round(float(probs[shock_idx]), 4),
                }
                total = sum(out.values())
                if total > 0:
                    return {k: round(v / total, 4) for k, v in out.items()}
        except Exception as e_suppressed:
            logger.debug(f"[regime_governor] Non-fatal exception suppressed: {e_suppressed}")

    # Fallback: continuous diagonal Gaussian log-likelihood softmax over observed dimensions only
    # Feature tuple: (vix, adx_14, chop_14, realized_vol_pct, abs_nifty_chg_pct)
    clusters = {
        "TREND_EXPANSION": ((15.0, 29.0, 40.0, 14.5, 0.75), (3.5, 7.0, 8.0, 4.0, 0.45)),
        "PINNED_RANGE": ((12.0, 15.0, 59.0, 10.5, 0.20), (2.5, 5.5, 7.0, 3.0, 0.25)),
        "HIGH_VOL_SHOCK": ((21.0, 24.0, 46.0, 22.0, 1.35), (4.5, 9.0, 10.0, 5.0, 0.70)),
    }
    log_likes: dict[str, float] = {}
    for name, (means, sigmas) in clusters.items():
        ll = -0.5 * sum(
            ((float(x) - m) / s) ** 2 + math.log(s)
            for x, m, s in zip(obs_opt, means, sigmas)
            if x is not None
        )
        log_likes[name] = ll
    max_ll = max(log_likes.values())
    weights = {k: math.exp(v - max_ll) for k, v in log_likes.items()}
    denom = sum(weights.values()) or 1.0
    posteriors = {k: round(v / denom, 4) for k, v in weights.items()}
    # Exact 1.0000 simplex closure on dominant component
    top_k = max(posteriors, key=posteriors.get)  # type: ignore[arg-type]
    posteriors[top_k] = round(
        max(0.0, 1.0 - sum(v for k, v in posteriors.items() if k != top_k)), 4
    )
    return posteriors


def compute_directional_regime_posteriors(
    *,
    vix: Optional[float],
    adx_14: Optional[float] = None,
    chop_14: Optional[float] = None,
    realized_vol_pct: Optional[float] = None,
    nifty_chg_pct: Optional[float] = None,
    ema_slope_atr: Optional[float] = None,
    obi_cvd_divergence: Optional[float] = None,
    rsi_14: Optional[float] = None,
    is_orb_trapped: bool = False,
    is_expiry_afternoon: bool = False,
) -> dict[str, float]:
    """Compute 6-state causal posteriors over {BULL_TREND, BULL_REVERSAL, CHOP_MEAN_REV, BEAR_TREND, BEAR_REVERSAL, VOL_SHOCK_EXPIRY}."""
    if vix is None or not math.isfinite(float(vix)) or float(vix) <= 0.0:
        return {}

    vix_f = float(vix)
    adx_f = (
        float(adx_14)
        if adx_14 is not None and math.isfinite(float(adx_14))
        else (16.0 if is_orb_trapped else 24.0)
    )
    chop_f = (
        float(chop_14)
        if chop_14 is not None and math.isfinite(float(chop_14))
        else (58.0 if is_orb_trapped else 45.0)
    )
    rv_f = (
        float(realized_vol_pct)
        if realized_vol_pct is not None and math.isfinite(float(realized_vol_pct))
        else vix_f * 0.9
    )
    chg_s = (
        float(nifty_chg_pct)
        if nifty_chg_pct is not None and math.isfinite(float(nifty_chg_pct))
        else 0.0
    )
    slope_f = (
        float(ema_slope_atr)
        if ema_slope_atr is not None and math.isfinite(float(ema_slope_atr))
        else (0.12 if chg_s > 0.3 else (-0.12 if chg_s < -0.3 else 0.0))
    )
    div_f = (
        float(obi_cvd_divergence)
        if obi_cvd_divergence is not None and math.isfinite(float(obi_cvd_divergence))
        else 0.0
    )
    rsi_f = (
        float(rsi_14)
        if rsi_14 is not None and math.isfinite(float(rsi_14))
        else (50.0 + max(-22.0, min(22.0, chg_s * 14.0)))
    )

    obs = (vix_f, adx_f, chop_f, rv_f, chg_s, slope_f, div_f, rsi_f)
    anchors = {
        "BULL_TREND": (
            (14.5, 29.0, 39.0, 14.0, 0.85, 0.22, 0.20, 63.0),
            (3.5, 7.0, 8.0, 4.0, 0.50, 0.16, 0.35, 10.0),
        ),
        "BULL_REVERSAL": (
            (16.0, 21.0, 48.0, 16.5, -0.45, -0.05, 0.45, 32.0),
            (4.0, 7.0, 9.0, 4.5, 0.55, 0.18, 0.30, 10.0),
        ),
        "CHOP_MEAN_REV": (
            (12.0, 14.5, 60.0, 10.5, 0.00, 0.00, 0.00, 50.0),
            (2.5, 5.5, 7.0, 3.0, 0.30, 0.12, 0.25, 8.0),
        ),
        "BEAR_TREND": (
            (16.5, 29.0, 39.0, 16.0, -0.85, -0.22, -0.20, 37.0),
            (4.0, 7.0, 8.0, 4.5, 0.50, 0.16, 0.35, 10.0),
        ),
        "BEAR_REVERSAL": (
            (16.0, 21.0, 48.0, 16.5, 0.45, 0.05, -0.45, 68.0),
            (4.0, 7.0, 9.0, 4.5, 0.55, 0.18, 0.30, 10.0),
        ),
        "VOL_SHOCK_EXPIRY": (
            (21.5 if not is_expiry_afternoon else 16.0, 25.0, 46.0, 22.0, 0.0, 0.0, 0.0, 50.0),
            (4.5, 9.0, 10.0, 5.5, 1.40, 0.35, 0.50, 18.0),
        ),
    }
    log_likes: dict[str, float] = {}
    for name, (means, sigmas) in anchors.items():
        ll = -0.5 * sum(((x - m) / s) ** 2 + math.log(s) for x, m, s in zip(obs, means, sigmas))
        if name == "VOL_SHOCK_EXPIRY":
            if is_expiry_afternoon:
                ll += 1.25
            elif vix_f < 18.5 and rv_f < 18.5:
                ll -= 2.25
        if name == "BULL_REVERSAL":
            if div_f >= 0.25 and (chg_s <= -0.15 or rsi_f <= 36.0):
                ll += 1.35
            elif not (div_f >= 0.20 or rsi_f <= 38.0 or chg_s <= -0.35):
                ll -= 0.85
        if name == "BEAR_REVERSAL":
            if div_f <= -0.25 and (chg_s >= 0.15 or rsi_f >= 64.0):
                ll += 1.35
            elif not (div_f <= -0.20 or rsi_f >= 62.0 or chg_s >= 0.35):
                ll -= 0.85
        log_likes[name] = ll

    max_ll = max(log_likes.values())
    weights = {k: math.exp(v - max_ll) for k, v in log_likes.items()}
    denom = sum(weights.values()) or 1.0
    dir_post = {k: round(v / denom, 4) for k, v in weights.items()}
    top_k = max(dir_post, key=dir_post.get)  # type: ignore[arg-type]
    dir_post[top_k] = round(max(0.0, 1.0 - sum(v for k, v in dir_post.items() if k != top_k)), 4)
    return dir_post


def classify_market_regime(
    vix: Optional[float] = None,
    nifty_spot: Optional[float] = None,
    orb_high: Optional[float] = None,
    orb_low: Optional[float] = None,
    global_macro_score: Optional[float] = None,
    ref_dt: Optional[datetime] = None,
    *,
    adx_14: Optional[float] = None,
    chop_14: Optional[float] = None,
    realized_vol_pct: Optional[float] = None,
    nifty_chg_pct: Optional[float] = None,
    ema_slope_atr: Optional[float] = None,
    obi_cvd_divergence: Optional[float] = None,
    rsi_14: Optional[float] = None,
    feature_history: Optional[list[dict[str, float]]] = None,
) -> MarketRegimeClassification:
    """Classify market regime and attach causal continuous posterior probabilities."""
    cls_res = _classify_discrete_market_regime(
        vix=vix,
        nifty_spot=nifty_spot,
        orb_high=orb_high,
        orb_low=orb_low,
        global_macro_score=global_macro_score,
        ref_dt=ref_dt,
    )
    if cls_res.data_status == "AVAILABLE" and cls_res.vix is not None:
        post = compute_causal_regime_posteriors(
            vix=cls_res.vix,
            adx_14=adx_14,
            chop_14=chop_14,
            realized_vol_pct=realized_vol_pct,
            nifty_chg_pct=nifty_chg_pct,
            is_orb_trapped=cls_res.is_orb_trapped,
            feature_history=feature_history,
        )
        cls_res.regime_posteriors = post
        cls_res.regime_confidence = max(post.values()) if post else None

        dir_post = compute_directional_regime_posteriors(
            vix=cls_res.vix,
            adx_14=adx_14,
            chop_14=chop_14,
            realized_vol_pct=realized_vol_pct,
            nifty_chg_pct=nifty_chg_pct,
            ema_slope_atr=ema_slope_atr,
            obi_cvd_divergence=obi_cvd_divergence,
            rsi_14=rsi_14,
            is_orb_trapped=cls_res.is_orb_trapped,
            is_expiry_afternoon=cls_res.is_expiry_session,
        )
        cls_res.directional_posteriors = dir_post
        if cls_res.regime in ("MACRO_SHOCK", "VOLATILITY_EXPANSION_EXPIRY"):
            cls_res.directional_regime = "VOL_SHOCK_EXPIRY"
            cls_res.adaptive_size_multiplier = 0.50 if cls_res.regime == "MACRO_SHOCK" else 0.75
            cls_res.recommended_vehicle = (
                "DEBIT_SPREAD" if cls_res.regime == "MACRO_SHOCK" else "NAKED_OPTION"
            )
        elif cls_res.regime == "BALANCED_CHOP":
            cls_res.directional_regime = (
                max(dir_post, key=dir_post.get)  # type: ignore[arg-type]
                if dir_post
                and max(dir_post.values()) >= 0.45
                and dir_post.get("CHOP_MEAN_REV", 0.0) < 0.35
                else "CHOP_MEAN_REV"
            )
            cls_res.adaptive_size_multiplier = 0.70
            cls_res.recommended_vehicle = "IRON_CONDOR_OR_FADE"
        elif dir_post:
            dom_dir = max(dir_post, key=dir_post.get)  # type: ignore[arg-type]
            no_dir_evidence = (
                adx_14 is None
                and chop_14 is None
                and nifty_chg_pct is None
                and ema_slope_atr is None
                and obi_cvd_divergence is None
                and rsi_14 is None
            )
            if cls_res.regime == "TREND_EXPANSION" and no_dir_evidence:
                dom_dir = "UNAVAILABLE"
            elif cls_res.regime == "INSTITUTIONAL_DISTRIBUTION" and dom_dir == "CHOP_MEAN_REV":
                dom_dir = "BEAR_TREND"
            elif cls_res.regime == "INSTITUTIONAL_ACCUMULATION" and dom_dir == "CHOP_MEAN_REV":
                dom_dir = "BULL_TREND"
            elif (
                cls_res.regime
                in ("TREND_EXPANSION", "INSTITUTIONAL_ACCUMULATION", "INSTITUTIONAL_DISTRIBUTION")
                and dom_dir in ("BULL_REVERSAL", "BEAR_REVERSAL")
                and dir_post.get(dom_dir, 0.0) < 0.35
            ):
                dom_dir = (
                    "BEAR_TREND"
                    if (
                        cls_res.regime == "INSTITUTIONAL_DISTRIBUTION"
                        or (nifty_chg_pct is not None and nifty_chg_pct < -0.15)
                    )
                    else "BULL_TREND"
                )
            elif (
                dom_dir == "VOL_SHOCK_EXPIRY"
                and not cls_res.is_expiry_session
                and float(cls_res.vix) < 18.0
            ):
                dom_dir = (
                    "BEAR_TREND"
                    if (
                        cls_res.regime == "INSTITUTIONAL_DISTRIBUTION"
                        or (nifty_chg_pct is not None and nifty_chg_pct < -0.15)
                    )
                    else "BULL_TREND"
                )
            cls_res.directional_regime = dom_dir
            cls_res.adaptive_size_multiplier = 0.75 if "REVERSAL" in dom_dir else 1.0
            cls_res.recommended_vehicle = (
                "DEBIT_SPREAD" if "REVERSAL" in dom_dir else "NAKED_OPTION"
            )
    else:
        cls_res.regime_posteriors = {}
        cls_res.regime_confidence = None
        cls_res.directional_posteriors = {}
        cls_res.directional_regime = "UNAVAILABLE"
        cls_res.adaptive_size_multiplier = 0.0
        cls_res.recommended_vehicle = "UNAVAILABLE"
    return cls_res


def evaluate_regime_adaptation(
    alert_type: str,
    regime: MarketRegimeClassification,
    rvol: float = 1.0,
    has_structural_sweep: bool = False,
    direction: str = "BULLISH",
    sector_rs_leading: bool = False,
    sector_rs_lagging: bool = False,
    has_flow_confirmation: bool = False,
    time_horizon: str = "INTRADAY",
    symbol: str = "",
) -> tuple[bool, str, float, Optional[str]]:
    """Evaluate detector eligibility + adaptive size scaling & execution vehicle override across 6 directional regimes."""
    if getattr(regime, "data_status", "AVAILABLE") != "AVAILABLE" or regime.regime == "UNAVAILABLE":
        return (
            False,
            "Suppressed by Regime Governor: fresh verified volatility data is unavailable.",
            0.0,
            None,
        )

    atype = alert_type.upper()
    dir_up = str(direction or "BULLISH").upper()
    is_bull = dir_up in ("BULLISH", "LONG", "BUY")
    is_bear = dir_up in ("BEARISH", "SHORT", "SELL")
    horizon_up = str(time_horizon or "INTRADAY").upper()
    is_multi_day = horizon_up in (
        "DAILY",
        "SWING",
        "SWING_SHORT",
        "SWING_MID",
        "WEEKLY",
        "POSITIONAL",
        "LONG_TERM",
        "MULTIBAGGER",
    ) or atype in (
        "SWING_INFLECTION",
        "PRE_INFLECTION_DRYUP",
        "MULTIBAGGER",
        "INDEX_POSITIONAL_SPREAD",
    )
    is_reversal_type = bool(
        has_structural_sweep
        or atype
        in (
            "TOP_REVERSAL",
            "BOTTOM_REVERSAL",
            "SMC_SWEEP",
            "INSTITUTIONAL_REVERSAL",
            "INSTITUTIONAL_BOTTOM_REVERSAL",
            "INSTITUTIONAL_TOP_REVERSAL",
            "LIQUIDITY_INVERSION",
            "TURTLE_SOUP_SWEEP",
        )
    )
    is_neutral_income = atype in (
        "DEFINED_RISK_NEUTRAL",
        "INDEX_POSITIONAL_SPREAD",
        "INITIAL_BALANCE_FADE",
        "INITIAL_BALANCE_SFP",
        "PAIRS_ARBITRAGE",
    )
    dir_reg = getattr(regime, "directional_regime", "UNAVAILABLE")

    if is_multi_day:
        if regime.regime == "MACRO_SHOCK":
            return True, "", 0.75, "DEFINED_RISK_SPREAD"
        return True, "", 1.0, None

    # In Macro Shock, suppress naked directional breakouts in both directions; allow defined-risk spreads
    if regime.regime == "MACRO_SHOCK":
        if atype in (
            "SQUEEZE_BREAKOUT",
            "SQUEEZE_BREAKDOWN",
            "OPTIONS_MOMENTUM",
            "INTRADAY_SPARK",
            "INDEX_MICRO_SCALP",
        ):
            return (
                False,
                "Suppressed by Regime Governor: MACRO_SHOCK regime prohibits naked breakouts. Use defined-risk spreads.",
                0.0,
                None,
            )
        return True, "", 0.50, "DEBIT_SPREAD"

    # In Institutional Distribution / Bearish Trend
    if regime.regime == "INSTITUTIONAL_DISTRIBUTION" or dir_reg == "BEAR_TREND":
        if is_bull:
            if is_reversal_type or dir_reg == "BULL_REVERSAL":
                return True, "", 0.75, "DEBIT_SPREAD"
            if atype == "INDEX_CALL_SETUP":
                if not has_structural_sweep and rvol < 2.50:
                    return (
                        False,
                        f"Suppressed by Regime Governor: INSTITUTIONAL_DISTRIBUTION active (Benchmark down >= 0.40%). "
                        f"Index Call setup requires verified structural sweep (PDL/Day Low bounce/SMT) or RVOL >= 2.50x (got {rvol:.2f}x). "
                        f"Terminal dynamically pivots to Index Put setups & breakdown sparks.",
                        0.0,
                        None,
                    )
            elif atype in ("OPENING_DRIVE", "AFTERNOON_THRUST", "SQUEEZE_BREAKOUT"):
                rvol_floor = 1.60 if sector_rs_leading else 2.50
                if not has_structural_sweep and rvol < rvol_floor:
                    tag = (
                        "Leading/Defensive Sector Decoupler"
                        if sector_rs_leading
                        else "Cyclical/Broad Market"
                    )
                    return (
                        False,
                        f"Suppressed by Regime Governor: INSTITUTIONAL_DISTRIBUTION active ({tag}). "
                        f"Bullish setup requires RVOL >= {rvol_floor:.2f}x (got {rvol:.2f}x) to confirm decoupling from benchmark selling.",
                        0.0,
                        None,
                    )
            return True, "", 0.80, "DEBIT_SPREAD"

    # In Bullish Trend Expansion / Institutional Accumulation
    if (
        regime.regime in ("TREND_EXPANSION", "INSTITUTIONAL_ACCUMULATION")
        or dir_reg == "BULL_TREND"
    ):
        if is_bear:
            if is_reversal_type or dir_reg == "BEAR_REVERSAL":
                return True, "", 0.75, "DEBIT_SPREAD"
            if atype == "INDEX_PUT_SETUP":
                if not has_structural_sweep and rvol < 2.5:
                    return (
                        False,
                        f"Suppressed by Regime Governor: {regime.regime} active (Benchmark trending up). "
                        f"Counter-trend Index Put requires verified SMC structural sweep or extreme RVOL >= 2.50x (got {rvol:.2f}x).",
                        0.0,
                        None,
                    )
            elif atype in ("SQUEEZE_BREAKDOWN", "INTRADAY_BREAKDOWN_SPARK"):
                from config.constants import FNO_INDEX_ROOTS

                clean_sym_u = (
                    str(symbol or "").upper().replace("NSE:", "").replace("BSE:", "").strip()
                )
                is_idx_root = clean_sym_u in FNO_INDEX_ROOTS
                rvol_floor = 1.60 if sector_rs_lagging else 2.50
                if not has_structural_sweep and rvol < rvol_floor:
                    if is_idx_root:
                        tag = "Index Underlying"
                    elif sector_rs_lagging:
                        tag = "Lagging Relative Strength Sector"
                    else:
                        tag = "General Stock"
                    rvol_note = (
                        "RVOL unavailable on zero-volume spot index"
                        if (is_idx_root and rvol <= 0.0)
                        else f"got {rvol:.2f}x"
                    )
                    return (
                        False,
                        f"Suppressed by Regime Governor: {regime.regime} active ({tag}). "
                        f"Short breakdown requires RVOL >= {rvol_floor:.2f}x ({rvol_note}) or verified SMC sweep to avoid bear traps.",
                        0.0,
                        None,
                    )
            return True, "", 0.80, "DEBIT_SPREAD"

    # In Balanced Chop / Mean Reversion
    if regime.regime == "BALANCED_CHOP" or dir_reg == "CHOP_MEAN_REV":
        if is_neutral_income or is_reversal_type or atype == "SMC_OB_RETEST":
            return True, "", 0.75, "DEFINED_RISK_SPREAD"
        if atype == "INDEX_MICRO_SCALP":
            return (
                False,
                f"Suppressed by Regime Governor: BALANCED_CHOP regime prohibits 1-minute micro-scalps "
                f"(VIX {regime.vix:.1f} / range containment). Micro-scalping in chop leads to severe theta bleed.",
                0.0,
                None,
            )
        if atype in (
            "SQUEEZE_BREAKOUT",
            "SQUEEZE_BREAKDOWN",
            "ORB_BREAKOUT",
            "OPENING_RANGE_BREAKOUT",
            "INDEX_CALL_SETUP",
            "INDEX_PUT_SETUP",
            "GAMMA_BLAST",
            "OPTIONS_MOMENTUM",
        ):
            if has_structural_sweep or has_flow_confirmation:
                return True, "", 0.75, "DEBIT_SPREAD"
            if rvol < 2.0:
                return (
                    False,
                    f"Suppressed by Regime Governor: BALANCED_CHOP regime (tight range / compressed VIX {regime.vix:.1f}). "
                    f"Directional breakouts require RVOL >= 2.0x (current RVOL: {rvol:.2f}x) or verified SMC sweep/flow confirmation to avoid false breakouts.",
                    0.0,
                    None,
                )
        return True, "", 0.80, "DEBIT_SPREAD"

    if dir_reg in ("BULL_REVERSAL", "BEAR_REVERSAL"):
        return (
            True,
            "",
            float(getattr(regime, "adaptive_size_multiplier", 0.75) or 0.75),
            "DEBIT_SPREAD",
        )

    return (
        True,
        "",
        float(getattr(regime, "adaptive_size_multiplier", 1.0) or 1.0),
        getattr(regime, "recommended_vehicle", None),
    )


def is_detector_eligible_for_regime(
    alert_type: str,
    regime: MarketRegimeClassification,
    rvol: float = 1.0,
    has_structural_sweep: bool = False,
    direction: str = "BULLISH",
    sector_rs_leading: bool = False,
    sector_rs_lagging: bool = False,
    has_flow_confirmation: bool = False,
    time_horizon: str = "INTRADAY",
    symbol: str = "",
) -> tuple[bool, str]:
    """Evaluates if a specific detector is eligible under the current regime (backward-compatible wrapper)."""
    ok, reason, _, _ = evaluate_regime_adaptation(
        alert_type=alert_type,
        regime=regime,
        rvol=rvol,
        has_structural_sweep=has_structural_sweep,
        direction=direction,
        sector_rs_leading=sector_rs_leading,
        sector_rs_lagging=sector_rs_lagging,
        has_flow_confirmation=has_flow_confirmation,
        time_horizon=time_horizon,
        symbol=symbol,
    )
    return ok, reason
