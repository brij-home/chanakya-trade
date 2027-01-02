"""
engine/pipeline/engine_parts/admission_scrutiny.py — Post-lock plan sanitization, Tier-2 AI scrutiny, and F&O option enrichment.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    pass

logger = logging.getLogger("engine.auto_alert_engine")


class EngineAdmissionScrutinyMixin:
    def _adm_scrutiny_pre(self, state: Any) -> Optional[bool]:
        alert = state.alert
        is_plan_opt = state.is_plan_opt
        to_dispatch = state.to_dispatch
        if to_dispatch:
            try:
                from engine.thematic_peer_sympathy import thematic_sympathy_engine

                thematic_sympathy_engine.record_leader_alert(to_dispatch)
            except Exception as e_symp:
                logger.debug(f"[AutoAlertEngine] Sympathy leader registration error: {e_symp}")

            self._dispatch(to_dispatch)
            try:
                from engine.paper_shadow_executor import (
                    collect_spread_leg_symbols,
                    maybe_execute_shadow_paper_entry,
                )

                spread_legs = collect_spread_leg_symbols(to_dispatch)
                if spread_legs:
                    self._auto_subscribe_stream(
                        list(dict.fromkeys([to_dispatch.symbol] + spread_legs))
                    )
                maybe_execute_shadow_paper_entry(to_dispatch)
            except Exception as exc_pse:
                logger.debug(f"[AutoAlertEngine] Shadow paper entry skipped: {exc_pse}")
            return True

        # 3. Only if alert passed deduplication & cooldown: sanitize actionable plan

        if (
            alert.actionable_plan
            and isinstance(alert.actionable_plan, dict)
            and alert.stop_loss > 0
        ):
            entry_rg = alert.actionable_plan.get("entry_range")

            if entry_rg and isinstance(entry_rg, str):
                nums = re.findall(r"[\d,]+(?:\.\d+)?", entry_rg)

                if len(nums) >= 2:
                    try:
                        lower_val = float(nums[0].replace(",", ""))

                        upper_val = float(nums[1].replace(",", ""))

                        act = str(alert.actionable_plan.get("action", "")).upper()

                        is_opt = aae_facade().is_alert_option_premium_level(alert)

                        is_plan_opt = (
                            is_opt
                            or alert.actionable_plan.get("instrument_type") == "OPTION"
                            or "OPTION"
                            in str(alert.actionable_plan.get("preferred_vehicle", "")).upper()
                            or alert.option_premium is not None
                            or (
                                alert.actionable_plan.get("raw_contract")
                                and any(
                                    x in str(alert.actionable_plan.get("raw_contract")).upper()
                                    for x in ("CE", "PE")
                                )
                            )
                        )

                        # Isolate price coordinate system:

                        # If actionable plan is for an option vehicle while alert price levels are in spot/futures space,

                        # reference levels must be sourced from the option plan, NOT the underlying stock!

                        if is_plan_opt and not is_opt:
                            opt_sl_str = str(alert.actionable_plan.get("stop_loss", ""))

                            m_sl = re.findall(r"[\d,]+(?:\.\d+)?", opt_sl_str)

                            ref_sl = (
                                float(m_sl[0].replace(",", ""))
                                if m_sl
                                else float(
                                    alert.actionable_plan.get("trade_plan", {}).get(
                                        "invalidation_stop"
                                    )
                                    or 0.0
                                )
                            )

                            ref_ltp = float(
                                alert.option_premium
                                or alert.actionable_plan.get("trade_plan", {}).get("entry_price")
                                or ((lower_val + upper_val) / 2.0)
                            )

                            opt_t_str = str(alert.actionable_plan.get("target", ""))

                            m_t = re.findall(r"[\d,]+(?:\.\d+)?", opt_t_str)

                            ref_target = (
                                float(m_t[0].replace(",", ""))
                                if m_t
                                else float(
                                    alert.actionable_plan.get("trade_plan", {}).get("target_1")
                                    or 0.0
                                )
                            )

                            if ref_sl <= 0:
                                ref_sl = round(max(0.1, ref_ltp * 0.72), 1)

                        else:
                            ref_sl = alert.stop_loss

                            ref_ltp = alert.ltp

                            ref_target = alert.target_level

                        is_long = (
                            alert.direction in ("BULLISH", "LONG", "BUY")
                            or "BUY" in act
                            or (is_plan_opt and "SELL" not in act and "WRITE" not in act)
                        )

                        if is_long:
                            # Long position (Long Equity, Long Call CE, or Long Put PE):

                            # Entry Range must be strictly above Stop-Loss (StopLoss < Entry <= Target)

                            if lower_val <= ref_sl or lower_val <= 0:
                                step = (
                                    max(0.5, (ref_ltp - ref_sl) * 0.15)
                                    if ref_ltp > ref_sl
                                    else max(0.5, ref_sl * 0.05)
                                )

                                corr_lower = round(ref_sl + step, 1)

                                corr_upper = max(upper_val, round(corr_lower + max(0.5, step), 1))

                                if ref_ltp > 0:
                                    corr_lower = min(corr_lower, round(ref_ltp * 0.98, 1))

                                    corr_upper = max(corr_lower + 0.1, round(ref_ltp * 1.02, 1))

                                    # Strict target clamping: Long entry range must NEVER exceed or touch Target 1

                                    if ref_target > ref_ltp:
                                        max_allowed_upper = round(
                                            ref_ltp + 0.35 * (ref_target - ref_ltp), 1
                                        )

                                        corr_upper = min(
                                            corr_upper,
                                            max(corr_lower + 0.1, max_allowed_upper),
                                        )

                                    if corr_lower <= ref_sl:
                                        corr_lower = round(ref_sl + 0.5, 1)

                                        corr_upper = max(corr_lower + 0.5, corr_upper)

                                alert.actionable_plan["entry_range"] = (
                                    f"₹{corr_lower:,.1f} – ₹{corr_upper:,.1f}"
                                )

                        else:
                            # Short position (Cash Equity / Futures Short):

                            # Entry Range must be strictly below Stop-Loss (Target < Entry < StopLoss)

                            if upper_val >= ref_sl or upper_val <= 0:
                                step = (
                                    max(0.5, (ref_sl - ref_ltp) * 0.15)
                                    if ref_sl > ref_ltp
                                    else max(0.5, ref_sl * 0.05)
                                )

                                corr_upper = round(ref_sl - step, 1)

                                corr_lower = min(lower_val, round(corr_upper - max(0.5, step), 1))

                                if corr_lower <= 0:
                                    corr_lower = max(0.5, round(corr_upper * 0.95, 1))

                                if ref_ltp > 0:
                                    corr_upper = max(corr_upper, round(ref_ltp * 1.02, 1))

                                    corr_lower = min(corr_lower, round(ref_ltp * 0.98, 1))

                                    # Strict target clamping: Short entry range must NEVER drop below or touch Target 1

                                    if 0 < ref_target < ref_ltp:
                                        min_allowed_lower = round(
                                            ref_ltp - 0.35 * (ref_ltp - ref_target), 1
                                        )

                                        corr_lower = max(
                                            corr_lower,
                                            min(corr_upper - 0.1, min_allowed_lower),
                                        )

                                alert.actionable_plan["entry_range"] = (
                                    f"₹{corr_lower:,.1f} – ₹{corr_upper:,.1f}"
                                )

                    except Exception as e_suppressed:
                        logger.debug(
                            f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                        )
        if "collect_spread_leg_symbols" in locals():
            state.collect_spread_leg_symbols = locals()["collect_spread_leg_symbols"]
        if "maybe_execute_shadow_paper_entry" in locals():
            state.maybe_execute_shadow_paper_entry = locals()["maybe_execute_shadow_paper_entry"]
        if "thematic_sympathy_engine" in locals():
            state.thematic_sympathy_engine = locals()["thematic_sympathy_engine"]
        if "to_dispatch" in locals():
            state.to_dispatch = locals()["to_dispatch"]
        return None

    def _adm_scrutiny_enrich(self, state: Any) -> Optional[bool]:
        alert = state.alert
        _pre_policy_fp = state._pre_policy_fp
        _pre_policy_res = state._pre_policy_res
        compute_alert_policy_fingerprint = state.compute_alert_policy_fingerprint
        detector_circuit_breaker = state.detector_circuit_breaker
        enrich_alert_with_feature_bus = state.enrich_alert_with_feature_bus
        failure_reason = state.failure_reason
        is_fresh_setup = state.is_fresh_setup
        is_sim = state.is_sim
        now_ist = state.now_ist
        passed = state.passed
        sanity_flags = state.sanity_flags
        shadow_evaluator = state.shadow_evaluator
        v = state.v
        is_fresh_setup = (
            not alert.is_invalidated
            and alert.stage
            not in ("TRAILING_UPDATE", "T1_ACHIEVED", "TARGET_ACHIEVED", "COMPLETED", "EXPIRED")
            and "TARGET" not in (alert.target_status or "")
        )

        if is_fresh_setup and not is_sim:
            # Ensure RAM-cached 5m FeatureBus derivatives (slope, ROC, move_3b_atr) are populated
            # BEFORE Tier-1 sanity gates run so Gate 15 and slope guards apply across all detectors.
            try:
                if not isinstance(getattr(alert, "details", None), dict):
                    alert.details = {}
                if "feature_bus" not in alert.details:
                    from engine.market_matrix import get_market_matrix
                    from engine.signal_enrichment import enrich_alert_with_feature_bus

                    fb_sym = (
                        aae_facade()
                        .canonical_alert_symbol(str(getattr(alert, "symbol", "") or ""))
                        .upper()
                    )
                    df_5m_ram = None
                    if fb_sym:
                        cand_ram = get_market_matrix().get_candles_df(
                            fb_sym, timeframe="5m", limit=80, fallback_to_warehouse=False
                        )
                        if cand_ram is not None and len(cand_ram) > 0:
                            # Only attach RAM 5m candles if trailing bar is genuinely fresh (same IST date & <= 30m)
                            try:
                                last_ts = cand_ram.index[-1]
                                if hasattr(last_ts, "to_pydatetime"):
                                    last_dt = last_ts.to_pydatetime()
                                else:
                                    last_dt = last_ts
                                if getattr(last_dt, "tzinfo", None) is None:
                                    last_dt = last_dt.replace(tzinfo=IST)
                                else:
                                    last_dt = last_dt.astimezone(IST)
                                now_ist = aae_facade().datetime.now(IST)
                                if (
                                    last_dt.date() == now_ist.date()
                                    and abs((now_ist - last_dt).total_seconds()) <= 1800.0
                                ):
                                    df_5m_ram = cand_ram
                            except Exception:
                                df_5m_ram = None
                    if df_5m_ram is not None:
                        enrich_alert_with_feature_bus(alert, df_5m=df_5m_ram)
            except Exception as e_pre_fb:
                logger.debug(f"[AutoAlertEngine] Pre-sanity FeatureBus lookup note: {e_pre_fb}")

            # Populate real in-RAM L2 Order Book Imbalance & Spread on direct IGNITED alerts
            try:
                if not isinstance(alert.metrics, dict):
                    alert.metrics = {}
                if alert.metrics.get("obi_at_ignition") is None:
                    from market.order_book import get_depth_book

                    book_cand = None
                    for _bsym in (
                        getattr(alert, "contract_symbol", None),
                        getattr(alert, "symbol", None),
                    ):
                        if not _bsym:
                            continue
                        _b = get_depth_book(str(_bsym))
                        if _b and (_b.total_bid_qty + _b.total_ask_qty) > 0:
                            book_cand = _b
                            break
                    if book_cand is None and getattr(alert, "symbol", None):
                        try:
                            from engine.index_flow_proxy import resolve_front_month_index_future

                            _fut_ob = resolve_front_month_index_future(str(alert.symbol))
                            if _fut_ob:
                                _bf = get_depth_book(_fut_ob)
                                if _bf and (_bf.total_bid_qty + _bf.total_ask_qty) > 0:
                                    book_cand = _bf
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[auto_alert_engine] Non-fatal exception suppressed: {e_suppressed}"
                            )
                    if book_cand is not None:
                        alert.metrics["obi_at_ignition"] = round(float(book_cand.obi(n=5)), 4)
                        if book_cand.best_bid > 0 and book_cand.best_ask >= book_cand.best_bid:
                            _mid_b = (book_cand.best_bid + book_cand.best_ask) / 2.0
                            if _mid_b > 0:
                                alert.metrics["live_spread_pct"] = round(
                                    ((book_cand.best_ask - book_cand.best_bid) / _mid_b) * 100.0,
                                    3,
                                )
            except Exception as e_obi_rec:
                logger.debug(f"[AutoAlertEngine] Record-time OBI check skipped: {e_obi_rec}")

            # Tier 1 Deterministic Mathematical Sanity Gate (deduplicated across pipeline stages)

            passed, failure_reason, sanity_flags = self._verify_tier1_cached(alert)

            if not passed:
                logger.info(
                    f"[AutoAlertEngine] Tier-1 Sanity Veto for {alert.symbol} ({alert.alert_type}): {failure_reason}"
                )

                return False

            # Gated Alerts: Synchronously scrutinize with AI before posting

            clean_sym = (
                str(getattr(alert, "symbol", "") or "")
                .upper()
                .replace(".NS", "")
                .replace("NSE:", "")
                .replace("NFO:", "")
                .strip()
            )

            is_index_sym = clean_sym in (
                "NIFTY",
                "BANKNIFTY",
                "FINNIFTY",
                "MIDCPNIFTY",
                "SENSEX",
                "BANKEX",
            )

            is_gated = alert.alert_type in (
                # ── Momentum & breakout setups ─────────────────────────────────────────────
                "PRECURSOR_RADAR",
                "SQUEEZE_BREAKOUT",
                "SQUEEZE_BREAKDOWN",
                "INTRADAY_SPARK",
                "INTRADAY_BREAKOUT_SPARK",
                "INTRADAY_BREAKDOWN_SPARK",
                "CONFLUENCE_INFLECTION",
                "ASYMMETRIC_OPPORTUNITY",
                "STAGE_1_TO_2_EXPANSION",
                "PATTERN_COILING",
                "ORB_PRIMED",
                "ORB_BREAKOUT",
                "ORB_BREAKDOWN",
                "SMC_OB_RETEST",
                # ── Options-specific setups ────────────────────────────────────────────────
                "OPTIONS_MOMENTUM",
                "OPENING_DRIVE_IGNITION",
                "GAMMA_BLAST",
                "INDEX_CALL_SETUP",
                "INDEX_PUT_SETUP",
                "INDEX_MICRO_SCALP",
                "MTF_OTE_STOCH_SCALP",
                "SMT_SWEEP",
                "FNO_STOCK_MICRO_SCALP",
                "DEFINED_RISK_NEUTRAL",
                "GAMMA_UNPIN",
                "ORDER_FLOW_DIVERGENCE",
                "ORDER_BOOK_THRUST",
                "TREND_DAY_PULLBACK",
                "INITIAL_BALANCE",
                "BREAKOUT_RETEST",
                "INSTITUTIONAL_REVERSAL",
                "INSTITUTIONAL_BOTTOM_REVERSAL",
                "INSTITUTIONAL_TOP_REVERSAL",
                "CHART_PATTERN",
                "LIQUIDITY_INVERSION",
                "STRAT_SCALP",
                "DARVAS_BOX",
                "AFTERNOON_THRUST",
                "TURTLE_SOUP",
                "PREDATOR_LIQUIDITY_SWEEP",
                "SWING_INFLECTION",
                "INDEX_POSITIONAL",
                "PAIRS_ARBITRAGE",
                # ── Commodity & currency: macro-aware AI scrutiny filters session noise ───
                "COMMODITY_MOMENTUM",
                "CURRENCY_BREAKOUT",
            )

            if is_gated:
                from engine.alert_scrutiny import alert_scrutiny_auditor
                from engine.pipeline.record_stages import resolve_cycle_scrutiny_timeout

                _scrutiny_timeout, _needs_async_ai = resolve_cycle_scrutiny_timeout(self, alert)
                scrutiny = alert_scrutiny_auditor.scrutinize_alert(alert, timeout=_scrutiny_timeout)
                if scrutiny.status == "REJECTED" or scrutiny.score < 70:
                    logger.info(
                        f"[AutoAlertEngine] Tier-2 AI Scrutiny Rejection for {alert.symbol}: {scrutiny.trap_risk_warning or scrutiny.rejection_reason}"
                    )
                    return False
                if not isinstance(alert.metrics, dict):
                    alert.metrics = {}
                _scr_dict = scrutiny.to_dict()
                if str(_scr_dict.get("auditor_model") or "") == "QUANT_FALLBACK":
                    if _scrutiny_timeout <= 0.0:
                        _fb_reason = (
                            "ASYNC_DEFERRED_OR_BUDGET_EXHAUSTED"
                            if _needs_async_ai
                            else "LLM_COOLDOWN_ACTIVE"
                        )
                    else:
                        _fb_reason = "LLM_TIMEOUT_OR_ERROR"
                    _scr_dict["fallback_reason"] = _fb_reason
                alert.metrics["scrutiny"] = _scr_dict
                if _needs_async_ai and getattr(scrutiny, "auditor_model", "") != "FAST_LLM":
                    self._async_enrich_scrutiny(alert)

                try:
                    from engine.detector_circuit_breaker import detector_circuit_breaker

                    cb_ok, cb_m, cb_msg = detector_circuit_breaker.evaluate_alert_allowed(
                        alert.alert_type
                    )
                except Exception as e_cb_sync:
                    logger.warning(
                        f"[AutoAlertEngine] Sync scrutiny breaker check failed closed for {alert.alert_type}: {e_cb_sync}"
                    )
                    return False

                if not cb_ok:
                    logger.info(
                        f"[AutoAlertEngine] Detector HALTED during sync scrutiny for {alert.symbol}: {cb_msg}"
                    )
                    return False

                if not isinstance(alert.details, dict):
                    alert.details = {}
                raw_base_sync = int(
                    alert.details.get(
                        "_raw_base_confidence",
                        alert.confidence if alert.confidence is not None else 0,
                    )
                )
                if "_raw_base_confidence" not in alert.details:
                    alert.details["_raw_base_confidence"] = raw_base_sync
                alert.details["_cb_multiplier"] = float(cb_m)
                # Never let QUANT_FALLBACK or uncalibrated LLM scores silently inflate confidence upward
                # (LLMs may downgrade/veto weak setups; upward conviction comes strictly from verified evidence).
                _sync_aud_u = str(getattr(scrutiny, "auditor_model", "") or "").upper()
                best_sync = (
                    raw_base_sync
                    if "FALLBACK" in _sync_aud_u
                    else min(raw_base_sync, int(scrutiny.score))
                )
                from engine.pipeline.record_stages import cap_apex_confluence_confidence

                alert.confidence = cap_apex_confluence_confidence(
                    alert, best_sync, cb_multiplier=cb_m, apply_cb=True
                )

            else:
                # Urgent signals (Gamma Blast, Circuit Warning): attach initial verified status and trigger async AI enrichment

                if not isinstance(alert.metrics, dict):
                    alert.metrics = {}

                alert.metrics["scrutiny"] = {
                    "status": "QUANT_VERIFIED",
                    "score": alert.confidence,
                    "logic_confirmation": f"Tier-1 math & level sanity passed for {alert.alert_type}.",
                    "trap_risk_warning": "Urgent microsecond trigger; monitor structural pivot.",
                    "actionable_guidance": "Execute according to actionable plan; do not chase beyond trigger.",
                    "sanctity_matrix": sanity_flags,
                    "auditor_model": "TIER1_QUANT",
                    "audited_at": aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
                }

                self._async_enrich_scrutiny(alert)

        # 4b. Real-Time Microstructure & L2 Depth Enrichment

        try:
            from market.order_book import get_depth_book

            lookup_tgt = alert.contract_symbol or alert.symbol

            clean_lookup = self._clean_sym(lookup_tgt)

            depth_book = get_depth_book(clean_lookup)

            if depth_book.best_bid > 0 and depth_book.best_ask > 0:
                ref_px = alert.ltp or depth_book.best_bid

                if ref_px > 0 and alert.bid_ask_spread_pct is None:
                    alert.bid_ask_spread_pct = round((depth_book.spread / ref_px) * 100.0, 2)

                if alert.order_book_depth_imbalance is None:
                    _tbt_audit = (
                        (alert.metrics or {}).get("tbt_depth_audit")
                        if isinstance(getattr(alert, "metrics", None), dict)
                        else None
                    )
                    if (
                        isinstance(_tbt_audit, dict)
                        and str(_tbt_audit.get("tbt_status") or "").upper() == "LIVE"
                        and _tbt_audit.get("obi_50") is not None
                    ):
                        try:
                            alert.order_book_depth_imbalance = round(float(_tbt_audit["obi_50"]), 4)
                        except (TypeError, ValueError):
                            alert.order_book_depth_imbalance = depth_book.obi(5)
                    else:
                        alert.order_book_depth_imbalance = depth_book.obi(5)

                if alert.estimated_slippage_bps is None:
                    sweep = depth_book.simulate_sweep(
                        "BUY" if alert.direction == "BULLISH" else "SELL",
                        quantity=alert.lot_size or 1,
                    )

                    alert.estimated_slippage_bps = float(sweep.get("slippage_bps", 0.0))

                if not alert.execution_friction_badge:
                    if alert.bid_ask_spread_pct and alert.bid_ask_spread_pct > 1.5:
                        alert.execution_friction_badge = "⚠️ WIDE SPREAD — USE STRICT LIMIT"

                    elif alert.bid_ask_spread_pct and alert.bid_ask_spread_pct <= 0.5:
                        alert.execution_friction_badge = "⚡ PRIME LIQUIDITY — TIGHT SPREAD"

                    elif alert.bid_ask_spread_pct:
                        alert.execution_friction_badge = "✓ LIQUID — NORMAL DEPTH"

            if alert.actionable_plan and isinstance(alert.actionable_plan, dict):
                if alert.execution_friction_badge and not alert.actionable_plan.get(
                    "execution_friction_badge"
                ):
                    alert.actionable_plan["execution_friction_badge"] = (
                        alert.execution_friction_badge
                    )

                if alert.bid_ask_spread_pct is not None and not alert.actionable_plan.get(
                    "bid_ask_spread_pct"
                ):
                    alert.actionable_plan["bid_ask_spread_pct"] = alert.bid_ask_spread_pct

                if alert.estimated_slippage_bps is not None and not alert.actionable_plan.get(
                    "estimated_slippage_bps"
                ):
                    alert.actionable_plan["estimated_slippage_bps"] = alert.estimated_slippage_bps

                if alert.order_book_depth_imbalance is not None and not alert.actionable_plan.get(
                    "order_book_depth_imbalance"
                ):
                    alert.actionable_plan["order_book_depth_imbalance"] = (
                        alert.order_book_depth_imbalance
                    )

            # Closing Auction Session (CAS) / Pre-Close Quote Imbalance Context (SEBI Dec 7, 2026+)
            try:
                from market.rule_schedule import is_cas_window as _is_cas_win

                now_cas_dt = aae_facade().datetime.now(IST)
                if _is_cas_win(now_cas_dt):
                    from market.quotes import get_quote as _get_cas_q

                    cas_sym = alert.symbol
                    q_map = _get_cas_q(cas_sym, ws_only=True)
                    cas_q = q_map.get(cas_sym) or (next(iter(q_map.values())) if q_map else None)
                    if cas_q is not None:
                        imb = getattr(cas_q, "imbalance", None)
                        mkt_imb = getattr(cas_q, "mkt_imbalance", None)
                        ref_p = getattr(cas_q, "reference_price", None)
                        ind_p = getattr(cas_q, "indicative_price", None)
                        if any(v is not None for v in (imb, mkt_imb, ref_p, ind_p)):
                            if isinstance(getattr(alert, "metrics", None), dict):
                                alert.metrics["cas_context"] = {
                                    "cas_active": True,
                                    "imbalance": imb,
                                    "mkt_imbalance": mkt_imb,
                                    "reference_price": ref_p,
                                    "indicative_price": ind_p,
                                }
            except Exception as _e_cas:
                logger.debug(f"[AutoAlertEngine] CAS context note: {_e_cas}")

            # Real-Time L3 TBT Microstructure Enrichment (50-depth DOM, Micro-Price Skew, Spoof Warnings)

            try:
                from market.fyers_tbt_manager import fyers_tbt_manager

                with fyers_tbt_manager._depth_lock:
                    l3_snap = fyers_tbt_manager._depth_cache.get(
                        clean_lookup
                    ) or fyers_tbt_manager._depth_cache.get(alert.symbol)

                if l3_snap and isinstance(l3_snap, dict):
                    if not isinstance(alert.metrics, dict):
                        alert.metrics = {}

                    alert.metrics["l3_microstructure"] = {
                        "status": l3_snap.get("status", "LIVE"),
                        "obi_50": l3_snap.get("obi_50", 0.0),
                        "density_score": l3_snap.get("density_score", 0.0),
                        "micro_price": l3_snap.get("micro_price", 0.0),
                        "micro_price_skew_bps": l3_snap.get("micro_price_skew_bps", 0.0),
                        "order_flow_posture": l3_snap.get("order_flow_posture", "BALANCED"),
                        "fleeing_bid_wall_detected": l3_snap.get(
                            "fleeing_bid_wall_detected", False
                        ),
                        "fleeing_ask_wall_detected": l3_snap.get(
                            "fleeing_ask_wall_detected", False
                        ),
                        "fortress_bid_wall_confirmed": l3_snap.get(
                            "fortress_bid_wall_confirmed", False
                        ),
                        "fortress_ask_wall_confirmed": l3_snap.get(
                            "fortress_ask_wall_confirmed", False
                        ),
                        "spoof_trap_warning": l3_snap.get("spoof_trap_warning"),
                        "absorption_note": l3_snap.get("absorption_note"),
                    }

            except Exception as e_l3:
                logger.debug(f"[AutoAlertEngine] L3 TBT enrichment non-fatal: {e_l3}")

        except Exception as e_depth:
            logger.debug(f"[AutoAlertEngine] Depth enrichment error for {alert.symbol}: {e_depth}")

        # 4c. Enrich F&O contract details (ATM option strike/contract) for 1-click execution parity

        self._enrich_fno_contract_if_applicable(alert)

        # 5a. Offload synchronous network/CPU enrichment & pre-dispatch validation OUTSIDE self._lock
        # so margin/quote/gate work never starves real-time stop-loss & scanner threads.
        if not alert.original_call_time:
            alert.original_call_time = alert.created_at

        if not is_sim:
            try:
                from engine.signal_enrichment import (
                    enrich_alert_with_feature_bus,
                    preflight_fno_setup_margin,
                )

                if not isinstance(getattr(alert, "details", None), dict):
                    alert.details = {}
                if "feature_bus" not in alert.details:
                    enrich_alert_with_feature_bus(alert)
                _is_fast_scalp = str(
                    getattr(alert, "time_horizon", "") or ""
                ).upper() == "SCALP" or str(getattr(alert, "alert_type", "") or "").upper() in (
                    "INDEX_MICRO_SCALP",
                    "MTF_OTE_STOCH_SCALP",
                    "FNO_STOCK_MICRO_SCALP",
                )
                if not _is_fast_scalp and self._pool_has_budget(2.0):
                    preflight_fno_setup_margin(alert)
                if "unified_gate" not in alert.details:
                    from engine.pipeline.gate_evaluator import (
                        compute_alert_policy_fingerprint,
                        evaluate_unified_candidate_gates,
                    )

                    _cur_policy_fp = compute_alert_policy_fingerprint(alert)
                    _policy_unchanged = (
                        _pre_policy_res is not None
                        and _pre_policy_fp is not None
                        and _cur_policy_fp == _pre_policy_fp
                    )
                    ug = evaluate_unified_candidate_gates(
                        alert,
                        enforce_tournament_quarantine=True,
                        policy_result=_pre_policy_res if _policy_unchanged else None,
                    )
                    if not _policy_unchanged and _pre_policy_res is not None:
                        alert.details["post_enrichment_policy_refreshed"] = True
                        if not ug.accepted and hasattr(alert, "record_audit"):
                            alert.record_audit(
                                "POLICY_POST_ENRICHMENT_REFRESH",
                                f"Post-enrichment unified gate blocked candidate: {ug.reason}",
                                actor="UNIFIED_GATE",
                                details={
                                    "reason": ug.reason,
                                    "decision": ug.policy_result.decision,
                                },
                            )
                    alert.details["unified_gate"] = ug.to_dict()
                    # Enforce unified gate vehicle & sizing outputs onto the alert
                    if ug.recommended_vehicle and not getattr(alert, "preferred_vehicle", None):
                        alert.preferred_vehicle = str(ug.recommended_vehicle)
                    if isinstance(alert.metrics, dict):
                        if ug.regime_size_multiplier is not None:
                            alert.metrics["regime_size_multiplier"] = float(
                                ug.regime_size_multiplier
                            )
                        if ug.recommended_lots is not None:
                            alert.metrics["recommended_lots"] = int(ug.recommended_lots)
                    if isinstance(alert.actionable_plan, dict):
                        if ug.recommended_vehicle and not alert.actionable_plan.get(
                            "preferred_vehicle"
                        ):
                            alert.actionable_plan["preferred_vehicle"] = str(ug.recommended_vehicle)
                        if ug.regime_size_multiplier is not None:
                            alert.actionable_plan["regime_size_multiplier"] = float(
                                ug.regime_size_multiplier
                            )
                        if ug.recommended_lots is not None:
                            alert.actionable_plan["recommended_lots"] = int(ug.recommended_lots)
                    if isinstance(alert.metrics, dict):
                        alert.metrics["tournament_governance"] = ug.tournament_governance
                        if ug.abstain_recommended:
                            alert.metrics["conformal_abstain"] = True
                        if ug.conformal_interval is not None:
                            alert.metrics["conformal_interval"] = list(ug.conformal_interval)
                        if ug.shadow_quarantined:
                            alert.metrics["shadow_only"] = True
                            alert.metrics["shadow_quarantine_reason"] = ug.quarantine_reason
                        elif not ug.accepted:
                            alert.metrics["shadow_only"] = True
                            alert.metrics["shadow_quarantine_reason"] = str(
                                ug.reason or "UNIFIED_GATE_REJECTED"
                            )
                    from engine.cusum_watchdog import apply_cusum_to_candidate_alert

                    _cusum_gov = apply_cusum_to_candidate_alert(alert)
                    if (
                        ug.shadow_quarantined
                        or _cusum_gov.get("demoted_to_shadow")
                        or not ug.accepted
                    ):
                        try:
                            from engine.shadow_evaluator import shadow_evaluator

                            _gate_lbl = (
                                "TOURNAMENT_SHADOW_QUARANTINE"
                                if ug.shadow_quarantined
                                else "UNIFIED_META_GATE"
                            )
                            _snap_vec = getattr(alert, "decision_snapshot", {}) or {}
                            shadow_evaluator.record_suppressed_candidate_once(
                                alert=alert,
                                suppressed_by_gate=_gate_lbl,
                                suppression_reason=str(ug.reason or _gate_lbl),
                                feature_snapshot=(
                                    _snap_vec.get("feature_snapshot", _snap_vec)
                                    if isinstance(_snap_vec, dict)
                                    else {}
                                ),
                            )
                        except Exception as e_shadow_ug:
                            logger.debug(
                                f"[AutoAlertEngine] Shadow capture on unified gate skipped: {e_shadow_ug}"
                            )
                    # Record non-blocking LOW_DELIVERY_CHURN_SHADOW_VETO hits for ablation scoring
                    try:
                        _p_res = getattr(ug, "policy_result", None)
                        _gvs = getattr(_p_res, "gate_verdicts", None) or []
                        for _gv in _gvs:
                            _gname = getattr(_gv, "gate_name", "") or (
                                _gv.get("gate_name") if isinstance(_gv, dict) else ""
                            )
                            _gev = getattr(_gv, "evidence", None) or (
                                _gv.get("evidence") if isinstance(_gv, dict) else {}
                            )
                            if (
                                _gname == "LOW_DELIVERY_CHURN_SHADOW_VETO"
                                and isinstance(_gev, dict)
                                and _gev.get("would_veto")
                            ):
                                from engine.shadow_evaluator import shadow_evaluator

                                shadow_evaluator.record_suppressed_candidate_once(
                                    alert=alert,
                                    suppressed_by_gate="LOW_DELIVERY_CHURN_SHADOW_VETO",
                                    suppression_reason=str(
                                        getattr(_gv, "reason", "")
                                        or "Prior-session delivery z <= -1.5"
                                    ),
                                    feature_snapshot=_gev,
                                )
                                break
                    except Exception as e_shadow_dv:
                        logger.debug(
                            f"[AutoAlertEngine] Delivery churn shadow ablation skipped: {e_shadow_dv}"
                        )
                    if not ug.accepted and not ug.shadow_quarantined:
                        logger.info(
                            f"[AutoAlertEngine] Unified gate rejected {alert.symbol} ({alert.alert_type}): {ug.reason}"
                        )
                        return False
                try:
                    from engine.unified_regime_state import update_unified_regime_state

                    _fb = (
                        (alert.details.get("feature_bus") or {})
                        if isinstance(alert.details, dict)
                        else {}
                    )
                    _m = alert.metrics if isinstance(alert.metrics, dict) else {}
                    _uni_snap = update_unified_regime_state(
                        str(getattr(alert, "symbol", "") or ""),
                        day_archetype=_m.get("day_archetype") or _fb.get("day_archetype"),
                        cpr_type=_m.get("cpr_type") or _fb.get("cpr_type"),
                        adx_14=_fb.get("adx_14")
                        if _fb.get("adx_14") is not None
                        else _m.get("adx_14"),
                        chop_index=_fb.get("chop_index")
                        if _fb.get("chop_index") is not None
                        else _m.get("chop_index"),
                        adr_exhaustion_pct=_fb.get("adr_exhaustion_pct")
                        if _fb.get("adr_exhaustion_pct") is not None
                        else _m.get("adr_exhaustion_pct"),
                        net_gex_regime=_m.get("net_gex_regime") or _fb.get("net_gex_regime"),
                        live_vix=_m.get("live_vix"),
                        bocpd_break=bool(_m.get("bocpd_break") or _fb.get("bocpd_break")),
                        event_shield_active=bool(_m.get("event_shield_active")),
                    )
                    if isinstance(alert.metrics, dict):
                        alert.metrics["unified_regime"] = _uni_snap.to_dict()
                except Exception as e_ur:
                    logger.debug(f"[AutoAlertEngine] Unified regime state skipped: {e_ur}")
                try:
                    _m_ev = alert.metrics if isinstance(alert.metrics, dict) else {}
                    _ev_lvl = str(_m_ev.get("event_shield_level") or "").upper()
                    if _ev_lvl == "BLOCK_FRESH_ENTRY":
                        logger.info(
                            "[AutoAlertEngine] Event risk shield blocked %s (%s): %s",
                            alert.symbol,
                            alert.alert_type,
                            _ev_lvl,
                        )
                        return False
                    _ev_scale = _m_ev.get("event_lot_scale")
                    if _ev_scale is not None and 0.0 <= float(_ev_scale) < 1.0:
                        _cur_ev_sm = float(_m_ev.get("size_multiplier", 1.0) or 1.0)
                        _m_ev["size_multiplier"] = min(_cur_ev_sm, float(_ev_scale))
                        if isinstance(alert.actionable_plan, dict):
                            _ap_ev_sm = float(
                                alert.actionable_plan.get("size_multiplier", 1.0) or 1.0
                            )
                            alert.actionable_plan["size_multiplier"] = min(
                                _ap_ev_sm, float(_ev_scale)
                            )
                except (TypeError, ValueError) as exc_ev_g:
                    logger.debug("[AutoAlertEngine] Event shield sizing gate note: %s", exc_ev_g)
                try:
                    from engine.dynamic_risk import evaluate_intraday_drawdown_throttle

                    _m_dd = alert.metrics if isinstance(alert.metrics, dict) else {}
                    if (
                        "realized_r_today" in _m_dd
                        or "consecutive_losses_today" in _m_dd
                        or "same_strike_stops" in _m_dd
                    ):
                        _dd_res = evaluate_intraday_drawdown_throttle(
                            realized_r_today=float(_m_dd.get("realized_r_today") or 0.0),
                            consecutive_losses_today=int(
                                _m_dd.get("consecutive_losses_today") or 0
                            ),
                            same_strike_stops=int(_m_dd.get("same_strike_stops") or 0),
                        )
                        _m_dd["drawdown_throttle"] = _dd_res
                        _dd_action = str(_dd_res.get("action") or "").upper()
                        if _dd_action in ("BLOCK_REENTRY", "STAND_DOWN", "HALT", "BLOCK"):
                            logger.info(
                                "[AutoAlertEngine] Drawdown throttle blocked %s (%s): %s",
                                alert.symbol,
                                alert.alert_type,
                                _dd_res.get("reason") or _dd_action,
                            )
                            return False
                        if _dd_action == "HALF_SIZE":
                            _cur_sm = float(_m_dd.get("size_multiplier", 1.0) or 1.0)
                            _m_dd["size_multiplier"] = min(_cur_sm, 0.5)
                            if isinstance(alert.actionable_plan, dict):
                                _ap_sm = float(
                                    alert.actionable_plan.get("size_multiplier", 1.0) or 1.0
                                )
                                alert.actionable_plan["size_multiplier"] = min(_ap_sm, 0.5)
                except Exception as e_dd:
                    logger.debug(f"[AutoAlertEngine] Drawdown throttle check skipped: {e_dd}")
                try:
                    from engine.quant_shadow_telemetry import attach_quant_shadow_telemetry

                    attach_quant_shadow_telemetry(alert)
                except Exception as e_qsv2:
                    logger.debug(f"[AutoAlertEngine] quant_shadow_v2 telemetry skipped: {e_qsv2}")
            except Exception as e_enrich:
                logger.warning(
                    "[AutoAlertEngine] Signal enrichment/unified gate failed closed for %s (%s): %s",
                    alert.symbol,
                    alert.alert_type,
                    e_enrich,
                )
                return False
        if "is_sim" in locals():
            state.is_sim = locals()["is_sim"]
        return None
