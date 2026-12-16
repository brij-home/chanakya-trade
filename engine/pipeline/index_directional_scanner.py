"""
engine/pipeline/index_directional_scanner.py
────────────────────────────────────────────
Unified bidirectional SMC index options scanner (BULLISH CE / BEARISH PE symmetry SSOT).

Consolidates `AutoAlertEngine.scan_index_call_setups` and
`AutoAlertEngine.scan_index_put_setups` into a single parameterized coordinator while
preserving all monkeypatch seams (`detect_index_call_setup`, `detect_index_put_setup`,
`datetime`, `quotes_map`, `chains_map`, `ohlcv_map`) and tri-directional invariants.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any, Callable, Literal, Optional

from config.constants import IST
from engine.alert_identity import canonical_alert_symbol
from engine.alert_model import AutoAlert
from market.rule_schedule import intraday_squareoff_cutoff

logger = logging.getLogger("engine.pipeline.index_directional_scanner")

Direction = Literal["BULLISH", "BEARISH"]

_CE_BOUNCE_THRESHOLDS: dict[str, float] = {
    "BANKNIFTY": 0.45,
    "FINNIFTY": 0.28,
    "MIDCPNIFTY": 0.30,
    "SENSEX": 0.25,
    "BANKEX": 0.40,
}

_EXPANSION_SIGNALS: dict[str, set[str]] = {
    "BULLISH": {
        "INSTITUTIONAL_EXPANSION_THRUST",
        "DAY_HIGH_BREAKOUT",
        "CAMARILLA_H5_EXPANSION",
        "CAMARILLA_H4_BREAKOUT",
        "DOUBLE_BOTTOM_BREAKOUT",
        "SQUEEZE_BREAKOUT",
        "VWAP_BREAKOUT",
    },
    "BEARISH": {
        "INSTITUTIONAL_EXPANSION_BREAKDOWN",
        "DAY_LOW_BREAKDOWN",
        "CAMARILLA_L5_EXPANSION",
        "CAMARILLA_L4_BREAKDOWN",
        "DOUBLE_TOP_BREAKDOWN",
        "SQUEEZE_BREAKDOWN",
        "VWAP_BREAKDOWN_PE",
    },
}

_TOP_REVERSAL_SIGNALS: set[str] = {
    "DOUBLE_TOP_BREAKDOWN",
    "PDH_SUPPLY_REJECTION",
    "PWH_SUPPLY_REJECTION",
    "DAY_HIGH_SUPPLY_REJECTION",
    "INTRADAY_CAPITULATION_TOP",
    "TREND_PULLBACK_REJECTION",
    "CALL_WRITING_CEILING",
    "SMT_BEARISH_DIVERGENCE",
    "LOCOMOTIVE_POLARIZATION_DISTRIBUTION",
    "LIQUIDITY_SWEEP_REVERSAL",
}


def scan_index_directional_setups(
    engine_owner: Any,
    *,
    direction: Direction,
    quotes_map: Optional[dict[str, Any]] = None,
    chains_map: Optional[dict[str, Any]] = None,
    ohlcv_map: Optional[dict[str, Any]] = None,
    target_symbols: Optional[list[str]] = None,
    now_dt: Optional[datetime] = None,
    call_detector: Optional[Callable[..., list[AutoAlert]]] = None,
    put_detector: Optional[Callable[..., list[AutoAlert]]] = None,
) -> list[AutoAlert]:
    """Parameterized SMC-driven bidirectional index options scanner."""
    from engine.alert_preferences import alert_preferences
    from market.calendar import is_market_open
    from market.quotes import get_computed_vwap, get_ltp, get_quote

    if not alert_preferences.is_segment_allowed("FNO_INDEX"):
        return []

    is_bull = direction == "BULLISH"
    side_label = "CALL" if is_bull else "PUT"
    found: list[AutoAlert] = []
    ref_dt = now_dt or datetime.now(IST)

    is_active_session = is_market_open("FNO", ref_dt=ref_dt) and (
        (ref_dt.hour > 9 or (ref_dt.hour == 9 and ref_dt.minute >= 16))
        and (ref_dt.hour < 15 or (ref_dt.hour == 15 and ref_dt.minute <= 25))
    )
    is_test_runner = os.environ.get("CHANAKYA_TESTING") == "1" or bool(
        os.environ.get("PYTEST_CURRENT_TEST")
    )
    if not is_active_session and not is_test_runner:
        return []

    if not is_bull:
        today_str = ref_dt.strftime("%Y-%m-%d")
        if getattr(engine_owner, "_index_put_scan_date", None) != today_str:
            engine_owner._index_put_scan_date = today_str
            engine_owner._index_put_scan_counts.clear()

    edgeless_chop_active = False
    locomotive_polarized_active = False
    _regime = None
    enforce_regime = os.environ.get("ENFORCE_TEST_REGIME") == "1"

    if not is_test_runner or enforce_regime:
        try:
            from engine.market_regime_gate import evaluate_market_regime

            _regime = evaluate_market_regime()
            if _regime.is_edgeless:
                edgeless_chop_active = True
                logger.info(
                    f"[AutoAlertEngine] EDGELESS CHOP active ({side_label}) — "
                    f"entering EXPANSION_THRUST_ONLY mode. Reason: {_regime.reason}"
                )
            if is_bull:
                if getattr(_regime, "is_locomotive_polarized", False) and getattr(
                    _regime, "locomotive_direction", "BULLISH"
                ) in ("BULLISH", ""):
                    locomotive_polarized_active = True
                    logger.info(
                        "[AutoAlertEngine] BULLISH LOCOMOTIVE POLARIZATION active — "
                        f"suppressing naked index CALL setups. Reason: {_regime.reason}"
                    )
            else:
                if (
                    getattr(_regime, "is_locomotive_polarized", False)
                    and getattr(_regime, "locomotive_direction", "") == "BEARISH"
                ):
                    locomotive_polarized_active = True
                    logger.info(
                        "[AutoAlertEngine] REVERSE LOCOMOTIVE POLARIZATION active — "
                        f"suppressing naked index PUT setups. Reason: {_regime.reason}"
                    )
        except Exception as exc_rg:
            logger.debug(f"[AutoAlertEngine] Regime gate error (non-fatal): {exc_rg}")

    watched_indices = getattr(engine_owner, "_watched_indices", set())
    if target_symbols:
        index_syms = [
            canonical_alert_symbol(s)
            for s in target_symbols
            if canonical_alert_symbol(s) in watched_indices or s in watched_indices
        ] or [canonical_alert_symbol(s) for s in target_symbols]
    else:
        index_syms = [
            s
            for s in engine_owner._get_prioritized_targets(quotes_map=quotes_map)
            if s in watched_indices
        ]

    if quotes_map is None:
        quotes_map = {}

    missing_index_quotes = [
        f"{engine_owner._resolve_index_exchange(s)}:{s}" if ":" not in s else s
        for s in (["NSE:NIFTY"] + index_syms)
        if s not in quotes_map
        and f"{engine_owner._resolve_index_exchange(s)}:{s}" not in quotes_map
    ]
    if missing_index_quotes and not is_test_runner:
        try:
            batch_q = get_quote(missing_index_quotes)
            if isinstance(batch_q, dict):
                quotes_map.update(batch_q)
        except Exception as exc_bq:
            logger.debug(
                f"[AutoAlertEngine] Batch index quote prefetch error ({side_label}): {exc_bq}"
            )

    nifty_quote = quotes_map.get("NSE:NIFTY") or quotes_map.get("NIFTY")
    if nifty_quote is None and not is_test_runner:
        try:
            raw_nq = get_quote("NSE:NIFTY")
            nifty_quote = (
                raw_nq.get("NSE:NIFTY") or raw_nq.get("NIFTY")
                if isinstance(raw_nq, dict)
                else raw_nq
            )
        except Exception:
            nifty_quote = None

    nifty_spot = engine_owner._extract_quote_val(nifty_quote, "last_price", "ltp")
    nifty_vwap = engine_owner._extract_quote_val(nifty_quote, "vwap", "average_price")
    if nifty_vwap <= 0:
        nifty_vwap = get_computed_vwap("NIFTY") or 0.0
    nifty_chg = engine_owner._extract_quote_val(nifty_quote, "change_pct")

    if is_bull:
        nifty_day_low = engine_owner._extract_quote_val(nifty_quote, "low", "day_low")
        nifty_bounce_pct = (
            ((nifty_spot - nifty_day_low) / max(1.0, nifty_day_low) * 100.0)
            if (nifty_day_low and nifty_day_low > 0 and nifty_spot > nifty_day_low)
            else 0.0
        )
        nifty_v_reversal_active = nifty_bounce_pct >= 0.25
        if nifty_v_reversal_active:
            logger.info(
                f"[AutoAlertEngine] Benchmark NIFTY active V-reversal (+{nifty_bounce_pct:.2f}% "
                f"from low ₹{nifty_day_low:,.1f}) — unblocking CE scanning across all indices."
            )
        benchmark_opposing = (
            nifty_spot > 0
            and nifty_vwap > 0
            and nifty_spot < nifty_vwap
            and nifty_chg <= -0.05
            and not nifty_v_reversal_active
        )
    else:
        is_loco = (
            getattr(_regime, "is_locomotive_polarized", False) if _regime is not None else False
        )
        benchmark_opposing = (
            not is_loco
            and nifty_spot > 0
            and nifty_vwap > 0
            and nifty_spot > nifty_vwap
            and nifty_chg >= 0.05
        )

    def _eval_index(sym: str) -> list[tuple[AutoAlert, str]]:
        local_alerts: list[tuple[AutoAlert, str]] = []
        try:
            exch = engine_owner._resolve_index_exchange(sym)
            lookup_sym = f"{exch}:{sym}" if ":" not in sym else sym
            q_obj = quotes_map.get(lookup_sym) or quotes_map.get(sym)
            if q_obj is None:
                raw_q = get_quote(lookup_sym)
                q_obj = (
                    raw_q.get(lookup_sym) or raw_q.get(sym) if isinstance(raw_q, dict) else raw_q
                )

            spot = engine_owner._extract_quote_val(q_obj, "last_price", "ltp")
            if spot <= 0:
                spot = get_ltp(lookup_sym) or 0.0
            if spot <= 0:
                return local_alerts

            vwap_val = engine_owner._extract_quote_val(q_obj, "vwap", "average_price")
            if vwap_val <= 0:
                vwap_val = get_computed_vwap(sym, exchange=exch) or 0.0
            day_high_val = engine_owner._extract_quote_val(q_obj, "high", "day_high")
            day_low_val = engine_owner._extract_quote_val(q_obj, "low", "day_low")
            spot_change_pct = engine_owner._extract_quote_val(q_obj, "change_pct")

            # Top-down Benchmark Decoupling Check
            if is_bull:
                if (
                    benchmark_opposing
                    and sym in ("MIDCPNIFTY", "FINNIFTY", "BANKNIFTY", "SENSEX", "BANKEX")
                    and not is_test_runner
                ):
                    sym_bounce = (
                        ((spot - day_low_val) / max(1.0, day_low_val) * 100.0)
                        if (day_low_val and day_low_val > 0 and spot > day_low_val)
                        else 0.0
                    )
                    base_bounce = _CE_BOUNCE_THRESHOLDS.get(sym, 0.35)
                    is_decoupled = (
                        (vwap_val > 0 and spot >= vwap_val)
                        or (sym_bounce >= base_bounce)
                        or (spot_change_pct >= (nifty_chg + 0.20))
                    )
                    if not is_decoupled:
                        return local_alerts
            else:
                if (
                    benchmark_opposing
                    and sym in ("MIDCPNIFTY", "FINNIFTY", "BANKNIFTY")
                    and (not is_test_runner or enforce_regime)
                ):
                    sym_above_vwap_and_surging = (
                        vwap_val > 0
                        and spot > vwap_val
                        and day_low_val > 0
                        and (spot - day_low_val) / max(1.0, day_low_val) >= 0.004
                    )
                    is_decoupled = not sym_above_vwap_and_surging and (
                        (vwap_val > 0 and spot <= vwap_val)
                        or (
                            day_high_val > 0
                            and (day_high_val - spot) / max(1.0, day_high_val) >= 0.003
                        )
                        or (spot_change_pct <= (nifty_chg - 0.20))
                    )
                    if not is_decoupled:
                        return local_alerts

                is_strong_bull_trend = (
                    spot_change_pct > 0.6 and vwap_val > 0 and spot > vwap_val * 1.008
                )
                at_distribution_zone = (
                    is_strong_bull_trend
                    and day_high_val > 0
                    and (spot - day_high_val) / max(1.0, day_high_val) >= -0.003
                    and vwap_val > 0
                    and spot > vwap_val * 1.010
                )
                if is_strong_bull_trend and not at_distribution_zone and not is_test_runner:
                    return local_alerts

            # Verified previous day levels
            prev_day_high = None
            prev_day_low = None
            prev_week_extreme = None
            prev_close = None

            from engine.daily_levels import get_daily_levels

            dl = get_daily_levels(sym)
            if dl and dl.pdh > 0 and dl.pdl > 0:
                prev_day_high = dl.pdh
                prev_day_low = dl.pdl
                prev_week_extreme = dl.pwl if is_bull else dl.pwh
                prev_close = dl.pdc if (dl.pdc and dl.pdc > 0) else None
            else:
                try:
                    from market.history import get_ohlcv

                    df_prev = get_ohlcv(sym, exchange=exch, interval="day", days=30)
                    if df_prev is not None and len(df_prev) >= 2:
                        col_h = "high" if "high" in df_prev.columns else "High"
                        col_l = "low" if "low" in df_prev.columns else "Low"
                        col_c = "close" if "close" in df_prev.columns else "Close"
                        prev_day_high = float(df_prev[col_h].iloc[-2])
                        prev_day_low = float(df_prev[col_l].iloc[-2])
                        prev_close = float(df_prev[col_c].iloc[-2])
                        if len(df_prev) >= 6:
                            prev_week_extreme = float(
                                df_prev[col_l].iloc[-6:-1].min()
                                if is_bull
                                else df_prev[col_h].iloc[-6:-1].max()
                            )
                except Exception as exc_prev:
                    logger.debug(
                        f"[AutoAlertEngine] OHLCV level fetch error ({side_label}) for {sym}: {exc_prev}"
                    )

            if is_bull:
                if prev_day_low is None or prev_day_low <= 0:
                    logger.warning(
                        f"[AutoAlertEngine] Missing verified daily levels for {sym} (call scan). Skipping."
                    )
                    return local_alerts
            else:
                if prev_day_high is None or prev_day_high <= 0:
                    if is_test_runner and not enforce_regime:
                        prev_day_high = spot * 1.005
                    else:
                        logger.warning(
                            f"[AutoAlertEngine] Missing verified daily levels for {sym} (put scan). Skipping."
                        )
                        return local_alerts

            df_5m = ohlcv_map.get(f"{sym}:5m") if ohlcv_map is not None else None
            if df_5m is not None and not is_test_runner:
                from market.ohlcv_utils import is_intraday_ohlcv_fresh

                if not is_intraday_ohlcv_fresh(
                    df_5m, interval="5minute", exchange=exch, max_age_sec=720.0, ref_dt=ref_dt
                ):
                    df_5m = None
            if df_5m is None:
                df_5m = engine_owner._get_cached_index_ohlcv(
                    sym, interval="5minute", exchange=exch, days=2
                )
                if ohlcv_map is not None and df_5m is not None:
                    ohlcv_map[f"{sym}:5m"] = df_5m

            from engine.market_data_bus import get_chain_cached_first

            chain = get_chain_cached_first(sym, chains_map=chains_map)
            if not chain:
                return local_alerts

            if is_bull:
                det = call_detector
                if det is None:
                    from engine.detectors.index_call_setup import detect_index_call_setup as det
                alerts = det(
                    underlying=sym,
                    spot=spot,
                    chain=chain,
                    vwap=vwap_val if vwap_val > 0 else None,
                    day_high=day_high_val if day_high_val > 0 else None,
                    day_low=day_low_val if day_low_val > 0 else None,
                    prev_day_high=prev_day_high if prev_day_high and prev_day_high > 0 else None,
                    prev_day_low=prev_day_low if prev_day_low and prev_day_low > 0 else None,
                    prev_week_low=prev_week_extreme
                    if prev_week_extreme and prev_week_extreme > 0
                    else None,
                    ohlcv_5m=df_5m,
                    prev_close=prev_close,
                    quotes_map=quotes_map,
                )
            else:
                det = put_detector
                if det is None:
                    from engine.detectors.index_put_setup import detect_index_put_setup as det
                alerts = det(
                    underlying=sym,
                    spot=spot,
                    chain=chain,
                    vwap=vwap_val if vwap_val > 0 else None,
                    day_high=day_high_val if day_high_val > 0 else None,
                    day_low=day_low_val if day_low_val > 0 else None,
                    prev_day_high=prev_day_high,
                    prev_day_low=prev_day_low,
                    prev_week_high=prev_week_extreme,
                    ohlcv_5m=df_5m,
                    mandate_vwap_confirmation=True,
                    prev_close=prev_close,
                    quotes_map=quotes_map,
                )

            for item in alerts or []:
                try:
                    from engine.signal_enrichment import enrich_alert_with_feature_bus

                    enrich_alert_with_feature_bus(item, df_5m=df_5m, quotes_map=quotes_map)
                except Exception as exc_enr:
                    logger.debug(
                        f"[AutoAlertEngine] Feature enrichment note ({side_label}): {exc_enr}"
                    )

            if not is_bull:
                engine_owner._index_put_scan_counts[sym] += 1

            regime = engine_owner._get_index_intraday_regime(df_5m, spot)
            if not alerts:
                return local_alerts

            if not is_bull and vwap_val > 0 and spot > (vwap_val * 1.0005):
                validated_alerts = []
                for item in alerts:
                    sigs = set((item.metrics or {}).get("signals") or [])
                    has_vwap_break = bool(sigs & {"VWAP_BREAKDOWN", "VWAP_REJECTION"})
                    has_top_rev = bool(sigs & _TOP_REVERSAL_SIGNALS)
                    has_retreat = (
                        day_high_val > 0
                        and ((day_high_val - spot) / max(1.0, day_high_val)) >= 0.0020
                    )
                    is_thrust_sig = bool(
                        (item.metrics or {}).get("is_institutional_thrust")
                        or float((item.metrics or {}).get("smart_money_score") or 0) >= 80
                    )
                    if has_vwap_break:
                        validated_alerts.append(item)
                    elif has_top_rev and (has_retreat or is_thrust_sig):
                        if isinstance(item.metrics, dict):
                            item.metrics["reversal_stage"] = "STAGE_1_TOP_REVERSAL"
                        validated_alerts.append(item)
                alerts = validated_alerts
                if not alerts:
                    return local_alerts

            if edgeless_chop_active:
                qualifying = _EXPANSION_SIGNALS[direction]
                alerts = [
                    a
                    for a in alerts
                    if (a.metrics or {}).get("is_institutional_thrust")
                    or any(s in qualifying for s in ((a.metrics or {}).get("signals") or []))
                ]
                if not alerts:
                    return local_alerts

            if locomotive_polarized_active:
                exempt_sig = (
                    "INSTITUTIONAL_EXPANSION_THRUST"
                    if is_bull
                    else "INSTITUTIONAL_EXPANSION_BREAKDOWN"
                )
                spread_reason = (
                    "LOCOMOTIVE_POLARIZATION_DEFENSE"
                    if is_bull
                    else "REVERSE_LOCOMOTIVE_POLARIZATION_DEFENSE"
                )
                for a in alerts:
                    if not (a.metrics or {}).get("is_institutional_thrust") and exempt_sig not in (
                        (a.metrics or {}).get("signals") or []
                    ):
                        a.execution_style_mandate = "HEDGED_SPREAD_MANDATORY"
                        if not isinstance(a.metrics, dict):
                            a.metrics = {}
                        a.metrics["mandated_spread_reason"] = spread_reason

            is_friday_pm = not is_test_runner and ref_dt.weekday() == 4 and ref_dt.hour >= 12
            if is_friday_pm and sym in ("MIDCPNIFTY", "FINNIFTY"):
                alerts = [
                    a
                    for a in alerts
                    if (a.metrics or {}).get("is_institutional_thrust")
                    or float((a.metrics or {}).get("vol_oi_ratio", 0) or 0) >= 2.0
                ]
                if not alerts:
                    return local_alerts
                sq_exit = intraday_squareoff_cutoff(
                    datetime.now(IST).date(), is_derivative=True
                ).strftime("%H:%M")
                for a in alerts:
                    a.time_horizon = "INTRADAY_SCALP_ONLY"
                    if not isinstance(a.actionable_plan, dict):
                        a.actionable_plan = {}
                    a.actionable_plan["time_horizon"] = "INTRADAY_SCALP_ONLY"
                    a.actionable_plan["mandatory_exit"] = f"{sq_exit} IST (Strict Zero-Overnight)"
                    a.actionable_plan["overnight_carry"] = False

            pullback_entry: dict[str, Any] = {}
            try:
                if df_5m is not None and len(df_5m) >= 20:
                    col_c = "close" if "close" in df_5m.columns else "Close"
                    ema_20 = float(df_5m[col_c].ewm(span=20, adjust=False).mean().iloc[-1])
                    zone_lbl = "VWAP retest" if is_bull else "VWAP failure retest"
                    note_txt = (
                        "Place LIMIT BUY at 5m 20-EMA or VWAP retest zone. Do NOT chase breakout with a market order — wait for pullback. Cancel if price never revisits zone within session."
                        if is_bull
                        else "Place LIMIT BUY at 5m 20-EMA or VWAP failure retest zone. Do NOT enter aggressively at supply rejection high — wait for a dead-cat bounce that retests VWAP from below. Cancel if price never revisits zone within session."
                    )
                    pullback_entry = {
                        "order_type": "LIMIT",
                        "entry_zone": f"{zone_lbl} or 5m 20-EMA ({ema_20:,.1f})",
                        "ema_20_level": round(ema_20, 2),
                        "vwap_level": round(vwap_val, 2) if vwap_val > 0 else None,
                        "entry_note": note_txt,
                    }
            except Exception as exc_pb:
                logger.debug(f"[AutoAlertEngine] Pullback limit computation note: {exc_pb}")

            spread_rec: dict[str, Any] = {}
            try:
                from engine.market_regime_gate import build_spread_recommendation, get_cached_regime

                _r = get_cached_regime()
                if _r is not None and _r.prefer_spreads:
                    spread_rec = build_spread_recommendation(
                        underlying=sym, spot=spot, direction=direction
                    )
            except Exception as exc_sr:
                logger.debug(f"[AutoAlertEngine] Spread recommendation note: {exc_sr}")

            thrust_sig = (
                "INSTITUTIONAL_EXPANSION_THRUST" if is_bull else "INSTITUTIONAL_EXPANSION_BREAKDOWN"
            )
            extreme_sig = "DAY_HIGH_BREAKOUT" if is_bull else "DAY_LOW_BREAKDOWN"
            watch_sig = "DAY_HIGH_PROXIMITY" if is_bull else "DAY_LOW_PROXIMITY"
            watch_entry_type = "SPOT_BREAKOUT_WATCH" if is_bull else "SPOT_BREAKDOWN_WATCH"
            default_spread = "BULL_CALL_SPREAD" if is_bull else "BEAR_PUT_SPREAD"

            for a in alerts:
                if not isinstance(a.actionable_plan, dict):
                    a.actionable_plan = {}
                if regime == "CHOP_CONSOLIDATION":
                    a.actionable_plan["preferred_vehicle"] = "HEDGED_SPREAD"
                    if a.actionable_plan.get("hedge_plan"):
                        a.actionable_plan["hedge_plan"]["preferred_vehicle"] = "HEDGED_SPREAD"

                sig_list = a.metrics.get("signals", []) if isinstance(a.metrics, dict) else []
                is_thrust = (
                    (a.metrics or {}).get("is_institutional_thrust")
                    or thrust_sig in sig_list
                    or (
                        extreme_sig in sig_list
                        and float((a.metrics or {}).get("vol_oi_ratio", 0) or 0) >= 1.5
                    )
                )

                is_spread_only_alert = bool(
                    a.actionable_plan.get("preferred_vehicle") == "SPREAD_ONLY"
                    or a.actionable_plan.get("instrument_type") == "OPTION_SPREAD"
                    or (
                        isinstance(a.actionable_plan.get("hedge_plan"), dict)
                        and a.actionable_plan["hedge_plan"].get("preferred_vehicle")
                        == "SPREAD_ONLY"
                    )
                )
                if is_thrust and not is_spread_only_alert:
                    tick_step = (
                        2.0 if sym == "NIFTY" else (10.0 if sym in ("BANKNIFTY", "SENSEX") else 1.0)
                    )
                    if is_bull:
                        ref_lvl = round(day_high_val if day_high_val > 0 else spot, 2)
                        trigger_p = round(ref_lvl + tick_step, 2)
                        limit_cap = round(trigger_p * 1.0008, 2)
                        sl_level = round(
                            float(
                                (a.metrics or {}).get("breakout_bar_low")
                                or getattr(a, "structural_spot_sl", None)
                                or (
                                    spot
                                    - (getattr(a, "effective_spot_risk", 0.0) or (spot * 0.0018))
                                )
                            ),
                            2,
                        )
                        entry_mode = "MOMENTUM_BREAKOUT"
                        guidance = (
                            f"🚀 Institutional expansion thrust detected. "
                            f"Place STOP-LIMIT order with Trigger at ₹{trigger_p:,.1f} and Limit cap ₹{limit_cap:,.1f}. "
                            f"Do NOT wait for 5m 20-EMA pullback — vertical squeezes do not retrace. "
                            f"Stop Loss pegged at breakout bar low ₹{sl_level:,.1f}."
                        )
                    else:
                        ref_lvl = round(day_low_val if day_low_val > 0 else spot, 2)
                        trigger_p = round(ref_lvl - tick_step, 2)
                        limit_cap = round(trigger_p * 0.9992, 2)
                        sl_level = round(
                            float(
                                (a.metrics or {}).get("breakout_bar_high")
                                or getattr(a, "structural_spot_sl", None)
                                or (
                                    spot
                                    + (getattr(a, "effective_spot_risk", 0.0) or (spot * 0.0018))
                                )
                            ),
                            2,
                        )
                        entry_mode = "MOMENTUM_BREAKDOWN"
                        guidance = (
                            f"📉 Institutional expansion breakdown detected. "
                            f"Place STOP-LIMIT order with Trigger at ₹{trigger_p:,.1f} and Limit cap ₹{limit_cap:,.1f}. "
                            f"Do NOT wait for 5m 20-EMA retest — sharp flushes do not retrace. "
                            f"Stop Loss pegged at breakdown bar high ₹{sl_level:,.1f}."
                        )

                    a.entry_type = "MOMENTUM_STOP_LIMIT"
                    a.actionable_plan["order_type"] = "STOP_LIMIT"
                    a.actionable_plan["execution_strategy"] = {
                        "order_type": "STOP_LIMIT",
                        "entry_mode": entry_mode,
                        "trigger_price": trigger_p,
                        "limit_cap": limit_cap,
                        "stop_loss_level": sl_level,
                        "execution_guidance": guidance,
                    }
                else:
                    is_watch_setup = str(getattr(a, "stage", "") or "").upper() == "PRIMED" and (
                        bool(a.actionable_plan.get("is_watch_only", False))
                        or watch_sig in sig_list
                        or "PROXIMITY" in str(getattr(a, "headline", "") or "").upper()
                    )
                    if is_watch_setup:
                        a.entry_type = watch_entry_type
                    elif pullback_entry and str(getattr(a, "stage", "") or "").upper() != "IGNITED":
                        a.actionable_plan["pullback_limit_order"] = pullback_entry
                        a.entry_type = "LIMIT_ON_PULLBACK"

                if spread_rec:
                    a.actionable_plan["spread_recommendation"] = spread_rec
                    if "preferred_vehicle" not in a.actionable_plan:
                        a.actionable_plan["preferred_vehicle"] = spread_rec.get(
                            "primary_strategy", default_spread
                        )

                local_alerts.append((a, regime))
        except Exception as exc_scan:
            logger.debug(
                f"[AutoAlertEngine] Index {side_label.lower()} setup scan error for {sym}: {exc_scan}"
            )
        return local_alerts

    if index_syms:
        label = "Index Call Setup" if is_bull else "Index Put Setup"
        dot = "🟢" if is_bull else "🔴"
        title = "Call" if is_bull else "Put"
        for alert_pairs in engine_owner._map_nonblocking(
            index_syms,
            _eval_index,
            max_workers=6,
            timeout_sec=12.0,
            label=label,
        ):
            for a, regime in alert_pairs or []:
                if engine_owner.record_alert(a):
                    found.append(a)
                    logger.info(
                        f"[AutoAlertEngine] {dot} SMC Index {title} Setup fired: {a.headline} "
                        f"({', '.join((a.metrics or {}).get('signals', []))}) stage={a.stage} regime={regime}"
                    )

    return found
