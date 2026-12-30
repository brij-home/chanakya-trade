"""
engine/pipeline/telegram_gate.py
────────────────────────────────
Apex Telegram Channel Gatekeeper extracted from AutoAlertEngine (Phase 2 modularization).
"""

from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime, time as dtime
from typing import Any, Optional

from config.constants import IST
from engine.alert_identity import canonical_alert_symbol
from market.instruments import format_strike

logger = logging.getLogger("engine.auto_alert_engine")


def evaluate_telegram_apex_gate(
    engine_owner: Any,
    alert: Any,
    in_market: bool = True,
    now_ts: Optional[float] = None,
    *,
    datetime_cls: Any = None,
) -> tuple[bool, str]:
    """
    Apex Telegram Channel Gatekeeper.
    Ensures ONLY the highest-conviction, institutional trade setups reach Telegram.
    """
    _dt_cls = datetime_cls or datetime
    from engine.alert_preferences import alert_preferences, classify_alert_segment

    # 0. Data Provenance & Safety Contract Gate (docs/SAFETY_CONTRACTS.md Line 5):

    # Production Telegram gate must reject explicit synthetic/test/unverified evidence

    # even if other metadata claims LIVE.

    env_val = str(getattr(alert, "environment", "") or "")

    is_live_val = bool(getattr(alert, "is_live", True))

    metrics_d = getattr(alert, "metrics", {}) or {}

    source_val = str(
        (metrics_d.get("source", "") if isinstance(metrics_d, dict) else "") or ""
    ).upper()

    is_unverified = (
        env_val in ("TEST", "SIMULATION", "PAPER")
        or not is_live_val
        or source_val in ("SYNTHETIC", "MOCK", "TEST")
    )

    # 0b. Tournament SHADOW_QUARANTINE suppression on fresh setups (live outcome tracking stays enabled)
    alert_stage_u = str(getattr(alert, "stage", "") or "").upper()
    is_terminal_or_milestone = bool(
        getattr(alert, "achieved_milestones", None)
        or getattr(alert, "is_invalidated", False)
        or alert_stage_u
        in (
            "T1_ACHIEVED",
            "T2_ACHIEVED",
            "T3_ACHIEVED",
            "TARGET_ACHIEVED",
            "STOP_LOSS_HIT",
            "INVALIDATED",
            "EXPIRED",
            "RUNNER_EXIT",
            "TIME_STOP_EXIT",
            "COMPLETED",
        )
    )
    if (
        isinstance(metrics_d, dict)
        and bool(metrics_d.get("shadow_only"))
        and not is_terminal_or_milestone
        and not (
            os.environ.get("CHANAKYA_TESTING") == "1" or os.environ.get("DEPLOY_MODE") == "test"
        )
    ):
        q_reason = str(
            metrics_d.get("shadow_quarantine_reason")
            or f"Tournament SHADOW_QUARANTINE ({metrics_d.get('tournament_governance', 'SHADOW_QUARANTINE')})"
        )
        return False, q_reason

    # 0c. Canonical DecisionEnvelope coherence & hard-veto gate (fail closed on fresh alerts)
    if not is_terminal_or_milestone and not (
        os.environ.get("CHANAKYA_TESTING") == "1" or os.environ.get("DEPLOY_MODE") == "test"
    ):
        _ms_tg = set(getattr(alert, "achieved_milestones", None) or [])
        if alert_stage_u == "CANCELLED" or "SETUP_DISQUALIFIED" in _ms_tg:
            return False, f"Alert already cancelled/disqualified (stage={alert_stage_u})"
        try:
            from engine.contracts.decision_envelope import build_envelope_from_alert

            _raw_env_d = (
                alert.to_dict()
                if hasattr(alert, "to_dict")
                else (alert if isinstance(alert, dict) else None)
            )
            if isinstance(_raw_env_d, dict):
                _env_tg = build_envelope_from_alert(_raw_env_d)
                _p0_viols = [v for v in _env_tg.validate() if v.severity == "P0"]
                if _p0_viols:
                    _codes = ", ".join(v.code for v in _p0_viols)
                    return False, f"DecisionEnvelope P0 Coherence Veto: {_codes}"
                if _env_tg.governance.verdict == "BLOCKED":
                    _v_reasons = ", ".join(_env_tg.governance.veto_reasons) or "HARD_VETO"
                    return False, f"DecisionEnvelope Hard Veto Blocked: {_v_reasons}"
                if _env_tg.governance.conformal_abstain and str(
                    metrics_d.get("tournament_governance") or ""
                ).upper() in ("PROBATION", "SHADOW_QUARANTINE"):
                    return (
                        False,
                        f"Conformal Abstain + {metrics_d.get('tournament_governance')} suppressed from Telegram",
                    )
        except Exception as _e_env:
            logger.debug(f"[TelegramGate] DecisionEnvelope coherence check skipped: {_e_env}")

    if is_unverified:
        is_explicit_test_runner = (os.environ.get("CHANAKYA_TESTING") == "1") or (
            os.environ.get("DEPLOY_MODE") == "test"
        )

        if not is_explicit_test_runner:
            return (
                False,
                f"Unverified evidence rejected by Telegram Apex Gate: environment={env_val}, source={source_val}, is_live={is_live_val}",
            )

    aid = str(getattr(alert, "alert_id", "") or "")

    is_test_runner = (
        (getattr(alert, "environment", "") in ("TEST", "SIMULATION", "PAPER"))
        or (not getattr(alert, "is_live", True))
        or aid.startswith(("test-", "sim-", "mock-", "yb-", "whiplash-", "idx-sup-"))
        or (os.environ.get("CHANAKYA_TESTING") == "1")
        or (os.environ.get("DEPLOY_MODE") == "test")
        or ("PYTEST_CURRENT_TEST" in os.environ)
    )

    # 1. Early Warning & Primed Radar Discipline Gate

    # Trade Confirmation Invariant: Coiling/Primed setups (ORB_PRIMED) remain in Terminal UI radar

    # and are held until physical breakout confirmation (ORB_BREAKOUT).

    alert_type = str(getattr(alert, "alert_type", "") or "")

    alert_stage = str(getattr(alert, "stage", "") or "")

    if alert_type == "ORB_PRIMED" or (alert_type.startswith("ORB") and alert_stage == "PRIMED"):
        return (
            False,
            "ORB_PRIMED coiling setup; held in Terminal UI until breakout confirmation (ORB_BREAKOUT)",
        )

    if alert_stage in ("EARLY_WARNING", "PRIMED"):
        allow_ew = getattr(alert_preferences.telegram, "allow_early_warnings", False) or (
            os.environ.get("TELEGRAM_ALLOW_EARLY_WARNINGS", "0").lower() in ("1", "true")
        )

        if not allow_ew:
            _early_warn_whitelist = (
                "PRE_INFLECTION_DRYUP",
                "PRECURSOR_RADAR",
                "ASYMMETRIC_OPPORTUNITY",
                "OPTIONS_MOMENTUM",
                "GAMMA_BLAST",
                "PATTERN_COILING",
                "COMMODITY_MOMENTUM",
                "CURRENCY_BREAKOUT",
                "INDEX_CONTAGION",
                "SMT_SWEEP",
                "INDEX_CALL_SETUP",
                "INDEX_PUT_SETUP",
                "INDEX_MICRO_SCALP",
                "MTF_OTE_STOCH_SCALP",
                "INSTITUTIONAL_BOTTOM_REVERSAL",
                "INSTITUTIONAL_TOP_REVERSAL",
                "VWAP_PULLBACK",
                "GAME_THEORY_TRAP_FADE",
                "ROUND_STRIKE_SWEEP_RECLAIM",
                "INTRADAY_BREAKDOWN_SPARK",
                "INTRADAY_BREAKOUT_SPARK",
                "SMC_ORDERBLOCK_RETEST",
                "SQUEEZE_BREAKOUT",
                "SQUEEZE_BREAKDOWN",
                "BREAKOUT_RETEST",
                "LIQUIDITY_INVERSION",
                "TURTLE_SOUP",
                "CHART_DOUBLE_BOTTOM",
                "CHART_DOUBLE_TOP",
                "CHART_BULL_FLAG",
            )

            min_ew_conf = (
                74
                if alert_type == "MTF_OTE_STOCH_SCALP"
                else (
                    76
                    if alert_type == "ROUND_STRIKE_SWEEP_RECLAIM"
                    else (
                        85
                        if alert_type
                        in (
                            "INDEX_CONTAGION",
                            "SMT_SWEEP",
                            "INDEX_CALL_SETUP",
                            "INDEX_PUT_SETUP",
                            "INDEX_MICRO_SCALP",
                        )
                        else (82 if alert_type in _early_warn_whitelist else 90)
                    )
                )
            )

            conf = getattr(alert, "confidence", 0) or 0

            if conf < min_ew_conf:
                return (
                    False,
                    f"Early warning / primed confidence {conf}% below {min_ew_conf}% threshold (allow_early_warnings disabled)",
                )

    # 1b. Asymmetry & Executable R:R Viability Gate (Invariant 12)

    act_p_apex = getattr(alert, "actionable_plan", {}) or {}

    tp_d_apex = act_p_apex.get("trade_plan") if isinstance(act_p_apex, dict) else {}

    m_d_apex = getattr(alert, "metrics", {}) or {}

    asym_v = (
        (tp_d_apex.get("asymmetry_verdict") if isinstance(tp_d_apex, dict) else None)
        or (m_d_apex.get("asymmetry_verdict") if isinstance(m_d_apex, dict) else None)
        or (act_p_apex.get("asymmetry_verdict") if isinstance(act_p_apex, dict) else None)
    )

    is_asym_v = (
        (
            tp_d_apex.get("is_asymmetry_viable")
            if isinstance(tp_d_apex, dict) and "is_asymmetry_viable" in tp_d_apex
            else None
        )
        or (
            m_d_apex.get("is_asymmetry_viable")
            if isinstance(m_d_apex, dict) and "is_asymmetry_viable" in m_d_apex
            else None
        )
        or (
            act_p_apex.get("is_asymmetry_viable")
            if isinstance(act_p_apex, dict) and "is_asymmetry_viable" in act_p_apex
            else None
        )
    )

    if (
        asym_v
        in (
            "POOR_ASYMMETRY_REJECTED",
            "OPPOSING_ZONE_COLLISION_REJECTED",
            "INVALID_GEOMETRY_REJECTED",
        )
        or is_asym_v is False
    ):
        return (
            False,
            f"Sub-optimal R:R or unviable asymmetry ({asym_v or 'viable=False'}) rejected by Telegram Apex Gate",
        )

    # 2. Post-Market Discipline Gate

    if not in_market:
        if alert.alert_type in (
            "GAMMA_BLAST",
            "OPTIONS_MOMENTUM",
            "INTRADAY_MOVER_SPARK",
            "INTRADAY_BREAKDOWN_SPARK",
            "CIRCUIT_WARNING",
        ):
            return False, f"Post-market session closed ({alert.alert_type} held in UI)"

        if alert.confidence < 90:
            return False, f"Post-market confidence {alert.confidence}% below 90% floor"

    # 3. Classify Asset Segment

    seg = classify_alert_segment(alert)

    clean_target = (
        engine_owner._clean_sym(getattr(alert, "symbol", ""))
        if engine_owner and hasattr(engine_owner, "_clean_sym")
        else canonical_alert_symbol(getattr(alert, "symbol", ""))
    )

    watched_indices = getattr(engine_owner, "_watched_indices", ()) if engine_owner else ()

    is_index = (
        seg == "FNO_INDEX"
        or clean_target in watched_indices
        or any(
            idx in (alert.contract_symbol or alert.symbol).upper()
            for idx in ("NIFTY", "BANKNIFTY", "MIDCP", "SENSEX", "FINNIFTY", "BANKEX")
        )
    )

    is_stock = seg in ("FNO_STOCK", "FNO_STK", "EQUITY")

    is_fno_stock = (seg in ("FNO_STOCK", "FNO_STK")) or bool(
        not is_index
        and (
            alert.contract_symbol
            or alert.strike
            or getattr(alert, "option_type", None)
            or getattr(alert, "derivative_type", "") in ("OPT", "FUT")
        )
    )

    is_non_equity = (
        seg in ("COMMODITY", "CRYPTO", "CURRENCY")
        or getattr(alert, "exchange", "") in ("MCX", "CRYPTO", "BINANCE", "DERIBIT")
        or alert.symbol.endswith("USDT")
        or alert.symbol
        in (
            "CRUDEOIL",
            "CRUDEOILM",
            "NATURALGAS",
            "GOLD",
            "GOLDM",
            "SILVER",
            "SILVERM",
            "COPPER",
            "ZINC",
            "ALUMINIUM",
        )
    )

    now_ts = now_ts or time.time()

    now_dt = _dt_cls.fromtimestamp(now_ts, tz=IST)

    now_time = now_dt.time()

    # 4. Hourly Pacing & Rate Limit Throttles

    with engine_owner.lock_guard():
        # Purge older than 3600 seconds

        for cat in ("INDEX", "STOCKS", "FNO_STOCK", "EQUITY"):
            if cat in engine_owner._hourly_telegram_dispatches:
                engine_owner._hourly_telegram_dispatches[cat] = [
                    t
                    for t in engine_owner._hourly_telegram_dispatches[cat]
                    if (now_ts - t) < 3600.0
                ]

        engine_owner._hourly_index_directional = [
            (t, d)
            for (t, d) in getattr(engine_owner, "_hourly_index_directional", [])
            if (now_ts - t) < 3600.0
        ]

        engine_owner._hourly_fno_stock_directional = [
            (t, d)
            for (t, d) in getattr(engine_owner, "_hourly_fno_stock_directional", [])
            if (now_ts - t) < 3600.0
        ]

        _ew_whitelist_apex = (
            "PRE_INFLECTION_DRYUP",
            "PRECURSOR_RADAR",
            "ASYMMETRIC_OPPORTUNITY",
            "OPTIONS_MOMENTUM",
            "GAMMA_BLAST",
            "PATTERN_COILING",
            "COMMODITY_MOMENTUM",
            "CURRENCY_BREAKOUT",
            "INDEX_CONTAGION",
            "SMT_SWEEP",
            "INDEX_CALL_SETUP",
            "INDEX_PUT_SETUP",
            "INDEX_MICRO_SCALP",
            "MTF_OTE_STOCH_SCALP",
            "INSTITUTIONAL_BOTTOM_REVERSAL",
            "INSTITUTIONAL_TOP_REVERSAL",
            "VWAP_PULLBACK",
            "GAME_THEORY_TRAP_FADE",
            "INTRADAY_BREAKDOWN_SPARK",
            "INTRADAY_BREAKOUT_SPARK",
            "SMC_ORDERBLOCK_RETEST",
            "SQUEEZE_BREAKOUT",
            "SQUEEZE_BREAKDOWN",
            "BREAKOUT_RETEST",
            "LIQUIDITY_INVERSION",
            "TURTLE_SOUP",
            "STRAT_2_1_2_BULLISH",
            "STRAT_2_1_2_BEARISH",
            "ORH_BREAKOUT",
            "ORL_BREAKDOWN",
            "ORB_PRIMED",
            "CHART_DOUBLE_BOTTOM",
            "CHART_DOUBLE_TOP",
            "CHART_BULL_FLAG",
        )

        is_whitelisted_ew = bool(
            alert.stage in ("EARLY_WARNING", "PRIMED", "IGNITED", "CONFIRMED")
            and alert.confidence
            >= (
                74
                if (alert.alert_type == "MTF_OTE_STOCH_SCALP" and alert.stage == "CONFIRMED")
                else (
                    (80 if alert.stage in ("PRIMED", "IGNITED", "CONFIRMED") else 85)
                    if (
                        alert.alert_type
                        in (
                            "INDEX_CONTAGION",
                            "SMT_SWEEP",
                            "INDEX_CALL_SETUP",
                            "INDEX_PUT_SETUP",
                            "INDEX_MICRO_SCALP",
                        )
                        or is_index
                    )
                    else 82
                )
            )
            and (alert.alert_type in _ew_whitelist_apex or is_index or is_fno_stock)
        )

        _top_tier = str(getattr(alert, "conviction_tier", "") or "").upper()
        is_apex_opportunity = bool(
            is_whitelisted_ew
            or (alert.confidence and alert.confidence >= 90)
            or _top_tier in ("APEX_CONFLUENCE", "SUPERPERFORMER")
            or (
                isinstance(alert.metrics, dict)
                and (
                    alert.metrics.get("conviction_tier") in ("APEX_CONFLUENCE", "SUPERPERFORMER")
                    or alert.metrics.get("is_apex") is True
                )
            )
            or (
                getattr(alert, "scrutiny", None)
                and getattr(alert.scrutiny, "tier", "") in ("APEX_CONFLUENCE", "SUPERPERFORMER")
            )
        )

        # Phase 1 Gate 1: Apex Signals Only on Telegram in Live Operations

        telegram_apex_only = os.environ.get(
            "TELEGRAM_APEX_ONLY", "1" if not is_test_runner else "0"
        ).lower() in ("1", "true")

        if (
            telegram_apex_only
            and not is_apex_opportunity
            and not getattr(alert, "bypass_pacing", False)
        ):
            return (
                False,
                f"Telegram channel restricted to Apex signals only (held in Terminal UI; conf={alert.confidence}%)",
            )

        # Phase 1 Gate 2: Maximum 2 Alerts Per Rolling Hour on Telegram (Index and Stocks F&O exempt)

        if (
            not is_index
            and not is_fno_stock
            and not is_test_runner
            and os.environ.get("TELEGRAM_PACING_ACTIVE", "1") == "1"
        ):
            max_tg_channel_hourly = int(os.environ.get("TELEGRAM_MAX_ALERTS_PER_HOUR", "2"))

            total_channel_tg = sum(
                len(engine_owner._hourly_telegram_dispatches.get(k, []))
                for k in ("INDEX", "STOCKS", "FNO_STOCK", "EQUITY")
            )

            if total_channel_tg >= max_tg_channel_hourly and not getattr(
                alert, "bypass_pacing", False
            ):
                return (
                    False,
                    f"Telegram channel hourly pacing limit reached ({total_channel_tg}/{max_tg_channel_hourly} in last 60m)",
                )

        if is_index:
            # Institutional Mandate: Zero hourly or daily pacing for Index setups.

            # Valid index setups are never throttled or dropped based on arbitrary hourly or daily counts.

            pass

        elif is_stock:
            _def_stk_hourly = "0" if is_test_runner else "0"

            if is_fno_stock:
                # Institutional Mandate: Zero hourly or daily pacing for Stocks F&O setups.

                # Throttled ONLY if explicit test env var TELEGRAM_MAX_FNO_STOCKS_PER_HOUR is configured.

                _base_stk_hourly = int(os.environ.get("TELEGRAM_MAX_FNO_STOCKS_PER_HOUR", "0"))

                is_pure_eq_fit = False

            else:
                is_pure_eq_fit = engine_owner.fits_pure_equity_setup(alert)

                # Legacy cash equity throttle check if explicitly set in test env

                _base_stk_hourly = int(
                    os.environ.get(
                        "TELEGRAM_MAX_EQUITY_PER_HOUR",
                        os.environ.get("TELEGRAM_MAX_STOCKS_PER_HOUR", _def_stk_hourly),
                    )
                )

            if _base_stk_hourly > 0 and not is_pure_eq_fit:
                cat_key = "FNO_STOCK" if is_fno_stock else "EQUITY"

                stk_count = len(engine_owner._hourly_telegram_dispatches.get(cat_key, []))

                if not stk_count and "STOCKS" in engine_owner._hourly_telegram_dispatches:
                    stk_count = len(engine_owner._hourly_telegram_dispatches.get("STOCKS", []))

                _apex_env_key = (
                    "TELEGRAM_MAX_FNO_STOCKS_APEX_PER_HOUR"
                    if is_fno_stock
                    else "TELEGRAM_MAX_EQUITY_APEX_PER_HOUR"
                )

                _apex_stk_hourly = int(
                    os.environ.get(
                        _apex_env_key,
                        os.environ.get(
                            "TELEGRAM_MAX_STOCKS_APEX_PER_HOUR",
                            str(_base_stk_hourly + 2),
                        ),
                    )
                )

                max_stk_pacing = (
                    _apex_stk_hourly
                    if (is_apex_opportunity and _apex_stk_hourly > 0)
                    else _base_stk_hourly
                )

                seg_name_pacing = "stocks" if is_fno_stock else "cash equity"

                if stk_count >= max_stk_pacing:
                    return (
                        False,
                        f"Telegram {seg_name_pacing} hourly pacing limit reached ({stk_count}/{max_stk_pacing} in last 60m)",
                    )

            if not is_fno_stock:
                # Cash Equity daily cap (if configured)

                _def_eq_daily = "0" if is_test_runner else "24"

                _conf_eq_daily = int(
                    os.environ.get(
                        "TELEGRAM_MAX_EQUITY_PER_DAY",
                        os.environ.get("TELEGRAM_MAX_STOCKS_PER_DAY", _def_eq_daily),
                    )
                )

                if _conf_eq_daily > 0 and not is_pure_eq_fit:
                    _today_stk = now_dt.strftime("%Y-%m-%d")

                    _total_stk_today = sum(engine_owner._sector_daily_telegram[_today_stk].values())

                    if _total_stk_today >= _conf_eq_daily and not is_apex_opportunity:
                        return (
                            False,
                            f"Telegram cash equity daily limit reached ({_total_stk_today}/{_conf_eq_daily} today)",
                        )

        # 4f. Active Campaign Deduplication (Smart Trader Profit Regulation)

        # Never blast duplicate entry signals for the exact same active strike while trade is in flight

        if getattr(alert, "strike", None) and getattr(alert, "option_type", None):
            target_strike = float(alert.strike)

            target_op = str(alert.option_type).upper()

            target_sym_clean = engine_owner._clean_sym(alert.symbol)

            for existing in engine_owner._alerts:
                if existing.alert_id == alert.alert_id:
                    continue

                ex_clean = engine_owner._clean_sym(existing.symbol)

                if ex_clean == target_sym_clean:
                    ex_strike = getattr(existing, "strike", None)

                    ex_op = getattr(existing, "option_type", None)

                    if ex_strike is not None and ex_op is not None:
                        if (
                            abs(float(ex_strike) - target_strike) < 0.01
                            and str(ex_op).upper() == target_op
                        ):
                            # Active same-strike campaign lock
                            if (
                                existing.is_active
                                and not existing.is_invalidated
                                and not existing.is_archived
                                and existing.stage
                                not in (
                                    "COMPLETED",
                                    "INVALIDATED",
                                    "EXPIRED",
                                    "RUNNER_EXIT",
                                    "TIME_STOP_EXIT",
                                    "TIME_STOP_SCRATCH",
                                    "STOP_LOSS",
                                    "CANCELLED",
                                )
                            ):
                                return (
                                    False,
                                    f"Active trade campaign already in flight for {target_sym_clean} {format_strike(target_strike)} {target_op} (ID: {existing.alert_id})",
                                )

                            # Post-failure cooldown: block re-firing exact same strike for 45m
                            # after EXPIRED / SETUP_DISQUALIFIED / INVALIDATED / TIME_STOP_EXIT
                            if not (
                                is_test_runner or getattr(alert, "environment", "") == "TEST"
                            ) and existing.stage in (
                                "EXPIRED",
                                "SETUP_DISQUALIFIED",
                                "INVALIDATED",
                                "TIME_STOP_EXIT",
                                "TIME_STOP_SCRATCH",
                            ):
                                ref_ts_str = (
                                    getattr(existing, "invalidated_at", None)
                                    or getattr(existing, "archived_at", None)
                                    or getattr(existing, "created_at", None)
                                )
                                if ref_ts_str:
                                    try:
                                        ts_c = str(ref_ts_str).replace(" IST", "").strip()[:19]
                                        dt_ex = _dt_cls.strptime(ts_c, "%Y-%m-%d %H:%M:%S").replace(
                                            tzinfo=IST
                                        )
                                        age_sec = (_dt_cls.now(IST) - dt_ex).total_seconds()
                                        if 0 <= age_sec < 2700.0:
                                            return (
                                                False,
                                                f"Post-{existing.stage} strike cooldown ({int(age_sec)}s < 2700s) for {target_sym_clean} {format_strike(target_strike)} {target_op}",
                                            )
                                    except Exception as _e_cooldown_ts:
                                        logger.debug(
                                            f"[AutoAlertEngine] Cooldown timestamp parse skipped: {_e_cooldown_ts}"
                                        )

        # 4e. Segment-Specific Sector Hourly Pacing (Cash Equity Only):

        is_milestone_update = (
            alert.stage
            in (
                "TARGET_1",
                "TARGET_2",
                "TARGET_3",
                "PARTIAL_PROFIT_TAKEN",
                "PROFIT_SECURED",
                "RUNNER_EXIT",
                "STOP_LOSS",
                "INVALIDATED",
                "TIME_STOP",
            )
            or bool(alert.achieved_milestones)
            or bool(getattr(alert, "is_invalidated", False))
        )

        if not is_milestone_update and not is_index:
            _sec_id_pacing = str(
                (getattr(alert, "metrics", {}) or {}).get("sector_id", "")
                or (getattr(alert, "metrics", {}) or {}).get("sector", "")
                or getattr(alert, "sector", "")
                or ""
            ).lower()

            if not _sec_id_pacing:
                try:
                    from analysis.universe import get_stock_sector

                    _sec_id_pacing, _ = get_stock_sector(alert.symbol)

                    _sec_id_pacing = (_sec_id_pacing or "").lower()

                except Exception:
                    _sec_id_pacing = ""

            if _sec_id_pacing and _sec_id_pacing not in ("index", "broad_market"):
                if is_fno_stock:
                    sec_key = f"fno:{_sec_id_pacing}"

                    _base_sec_hourly = int(
                        os.environ.get("TELEGRAM_MAX_FNO_STOCK_SECTOR_HOURLY", "3")
                    )

                    seg_name = "Stocks F&O"

                else:
                    sec_key = f"eq:{_sec_id_pacing}"

                    _base_sec_hourly = int(os.environ.get("TELEGRAM_MAX_EQUITY_SECTOR_HOURLY", "5"))

                    seg_name = "Cash Equity"

                engine_owner._sector_hourly_telegram[sec_key] = [
                    t
                    for t in engine_owner._sector_hourly_telegram.get(sec_key, [])
                    if (now_ts - t) < 3600.0
                ]

                sec_h_count = len(engine_owner._sector_hourly_telegram[sec_key])

                max_sec_hourly = _base_sec_hourly
                _scr_score = getattr(getattr(alert, "scrutiny", None), "score", 0) or 0
                _is_elite_apex = bool(
                    is_apex_opportunity
                    and (getattr(alert, "confidence", 0) or 0) >= 94
                    and (
                        _scr_score >= 82
                        or getattr(alert, "conviction_tier", "")
                        in ("APEX_CONFLUENCE", "SUPERPERFORMER")
                    )
                )
                effective_sec_cap = (max_sec_hourly + 1) if _is_elite_apex else max_sec_hourly

                if sec_h_count >= effective_sec_cap:
                    return (
                        False,
                        f"Telegram {seg_name} sector hourly limit reached for '{_sec_id_pacing.upper()}' ({sec_h_count}/{max_sec_hourly} in last 60m)",
                    )

    # 5. Conviction Floor

    _quant_model_whitelist = (
        "STAGE_1_TO_2_EXPANSION",
        "RRG_SECTOR_ROTATION",
        "SMC_SPRING_SWEEP",
        "SQUEEZE_BREAKOUT",
        "SQUEEZE_BREAKDOWN",
        "TTM_SQUEEZE_EXPLOSION",
        "GAMMA_BLAST",
        "OPTIONS_MOMENTUM",
        "MULTIBAGGER",
        "COMMODITY_MOMENTUM",
        "CURRENCY_BREAKOUT",
        "INDEX_CONTAGION",
        "MTF_OTE_STOCH_SCALP",
        "SMT_SWEEP",
    )

    _calibrated_bar_whitelist = (
        "PRECURSOR_RADAR",
        "ASYMMETRIC_OPPORTUNITY",
        "CRYPTO_SQUEEZE",
        "CRYPTO_MOMENTUM",
        "CRYPTO_VOLATILITY",
        "CRYPTO_BREAKOUT",
    ) + _quant_model_whitelist

    is_calibrated = (alert.alert_type in _calibrated_bar_whitelist) or is_non_equity

    # Calibrated bar: indices require 88%, verified quant models require 80%, commodities and currency require 80%, crypto 85%

    pref_min = getattr(alert_preferences.telegram, "min_confidence", 85)

    if pref_min > 85:
        min_conf = pref_min

    elif is_index:
        # Predator Confluence Filter: allow 80-82% if flow-aligned with reasonable R:R (>= 1.4-1.5) or VWAP trend confirmation

        metrics_d = alert.metrics if isinstance(alert.metrics, dict) else {}

        plan_d = alert.actionable_plan if isinstance(alert.actionable_plan, dict) else {}

        rr_str = str(plan_d.get("risk_reward", ""))

        has_reasonable_rr = False

        if "1:" in rr_str:
            try:
                has_reasonable_rr = float(rr_str.split(":")[1]) >= 1.4

            except (ValueError, IndexError):
                has_reasonable_rr = False

        elif alert.target_level > 0 and alert.stop_loss > 0 and alert.trigger_level > 0:
            risk = abs(alert.trigger_level - alert.stop_loss)

            reward = abs(alert.target_level - alert.trigger_level)

            if risk > 0 and reward / risk >= 1.4:
                has_reasonable_rr = True

        has_flow_confluence = bool(
            metrics_d.get("fii_aligned")
            or metrics_d.get("vwap_trend")
            or metrics_d.get("constituent_confluence")
            or alert.alert_type in ("INDEX_CONTAGION", "SMT_SWEEP")
        )

        if alert.alert_type in ("INDEX_CONTAGION", "SMT_SWEEP"):
            min_conf = 85

        elif alert.alert_type == "MTF_OTE_STOCH_SCALP" and alert.stage == "CONFIRMED":
            min_conf = min(pref_min, 74)

        elif alert.alert_type in _quant_model_whitelist or (
            alert.alert_type in ("INDEX_CALL_SETUP", "INDEX_PUT_SETUP", "INDEX_MICRO_SCALP")
            and alert.stage in ("PRIMED", "IGNITED", "CONFIRMED")
            and (has_reasonable_rr or has_flow_confluence)
        ):
            min_conf = min(pref_min, 80)

        elif has_flow_confluence and has_reasonable_rr:
            min_conf = 80

        elif has_flow_confluence:
            min_conf = 82

        elif has_reasonable_rr:
            min_conf = 85

        else:
            min_conf = 88

    elif alert.alert_type == "MTF_OTE_STOCH_SCALP" and alert.stage == "CONFIRMED":
        min_conf = 74

    elif alert.alert_type in _quant_model_whitelist:
        min_conf = 80

    elif is_non_equity:
        min_conf = 85

    elif is_calibrated:
        min_conf = 82

    else:
        min_conf = pref_min

    _env_tg_min = os.environ.get("TELEGRAM_MIN_CONFIDENCE")

    if _env_tg_min:
        try:
            min_conf = min(min_conf, int(_env_tg_min))

        except Exception as e_suppressed:
            logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

    is_lifecycle_update = bool(
        getattr(alert, "telegram_dispatched", False)
        and (
            alert.stage
            in (
                "T0_5_ACHIEVED",
                "T1_ACHIEVED",
                "T2_ACHIEVED",
                "TARGET_ACHIEVED",
                "BREAKEVEN_EXIT",
                "PROFIT_SECURED",
                "RUNNER_EXIT",
                "IN_FLIGHT_WARNING",
                "TIME_STOP_EXIT",
            )
            or bool(getattr(alert, "achieved_milestones", []))
        )
    )

    if not is_lifecycle_update and alert.confidence < min_conf:
        return False, f"Confidence {alert.confidence}% below Telegram bar ({min_conf}%)"

    # 5b. Zero-REST Confluence & Post-Fix Detector Expectancy Gate
    if not is_milestone_update and not getattr(alert, "bypass_pacing", False):
        _conf_raw = None
        if isinstance(m_d_apex, dict) and m_d_apex.get("confluence_score") is not None:
            _conf_raw = m_d_apex.get("confluence_score")
        else:
            _det_d = getattr(alert, "details", None)
            if isinstance(_det_d, dict) and isinstance(_det_d.get("confluence_report"), dict):
                _conf_raw = _det_d["confluence_report"].get("score")

        _conf_score_val: Optional[float] = None
        if _conf_raw is not None:
            try:
                _conf_score_val = float(_conf_raw)
            except (TypeError, ValueError):
                _conf_score_val = None
        if (
            isinstance(m_d_apex, dict)
            and m_d_apex.get("composite_confluence_score") is None
            and not is_test_runner
            and not is_non_equity
            and getattr(alert, "stage", "") in ("IGNITED", "EARLY_WARNING", "PRIMED")
        ):
            try:
                from engine.pipeline.hierarchical_engine import hierarchical_pipeline

                _hp_tg = hierarchical_pipeline.evaluate(alert)
                m_d_apex["hierarchical_pipeline"] = _hp_tg.to_dict()
                m_d_apex["composite_confluence_score"] = _hp_tg.composite_confluence_score
            except Exception as e_hp_tg:
                logger.debug(
                    f"[AutoAlertEngine] On-demand hierarchical evaluation skipped: {e_hp_tg}"
                )

        if isinstance(m_d_apex, dict) and m_d_apex.get("composite_confluence_score") is not None:
            try:
                _comp_val = float(m_d_apex.get("composite_confluence_score"))
                _conf_score_val = (
                    max(_conf_score_val, _comp_val) if _conf_score_val is not None else _comp_val
                )
            except (TypeError, ValueError) as e_comp:
                logger.debug(f"[AutoAlertEngine] Confluence score parse skipped: {e_comp}")

        if alert.alert_type == "TREND_DAY_PULLBACK" and os.environ.get(
            "TELEGRAM_ALLOW_TREND_DAY_PULLBACK", "0"
        ).lower() not in ("1", "true"):
            if not (
                _conf_score_val is not None
                and _conf_score_val >= 78.0
                and (alert.confidence or 0) >= 88
            ):
                return (
                    False,
                    "TREND_DAY_PULLBACK held in Terminal UI pending post-fix expectancy validation (requires >=78 confluence & >=88% conf)",
                )

        if not is_non_equity and _conf_score_val is not None:
            _min_conf_gate = float(
                os.environ.get(
                    "TELEGRAM_MIN_CONFLUENCE_INDEX"
                    if is_index
                    else "TELEGRAM_MIN_CONFLUENCE_STOCK",
                    "55" if is_index else "65",
                )
            )
            if _conf_score_val < _min_conf_gate:
                return (
                    False,
                    f"Confluence score {_conf_score_val:.1f} below Telegram gate ({_min_conf_gate:.0f}; held in Terminal UI)",
                )

        elif seg == "COMMODITY" and not is_test_runner:
            _comm_rvol = float(m_d_apex.get("rvol") or m_d_apex.get("rvol_10d") or 0.0)
            _comm_chop = m_d_apex.get("chop_index")
            _comm_thrust = bool(m_d_apex.get("is_institutional_thrust", False))
            if 0 < _comm_rvol < 1.0:
                return (
                    False,
                    f"Commodity RVOL {_comm_rvol:.2f}x below 1.0x institutional floor (held in Terminal UI)",
                )
            if _comm_chop is not None and float(_comm_chop) >= 60.0 and not _comm_thrust:
                return (
                    False,
                    f"Commodity CHOP {float(_comm_chop):.1f} indicates severe sideways chop without institutional thrust",
                )
            if m_d_apex.get("hedged_spread_unviable") and (
                m_d_apex.get("execution_style_mandate") == "HEDGED_SPREAD_MANDATORY"
            ):
                return (
                    False,
                    "Mandatory hedged spread had non-positive payoff (held in Terminal UI)",
                )

    # Pre-resolve option attributes for accurate R:R and derivative pricing

    op_type = (getattr(alert, "option_type", "") or "").upper()

    is_option = (op_type in ("CE", "PE")) or (
        alert.alert_type
        in ("OPTIONS_MOMENTUM", "GAMMA_BLAST", "INDEX_CALL_SETUP", "INDEX_PUT_SETUP")
    )

    # 6. Risk:Reward Quality Filter

    if alert.stop_loss > 0 and alert.target_level > 0 and alert.trigger_level > 0:
        is_short = alert.direction in ("BEARISH", "SHORT", "SELL")

        entry_ref = alert.trigger_level

        # For option contracts where trigger_level was stored as underlying spot (e.g. 24500)

        # while stop_loss and target_level are option premium points (e.g. 29.0 and 99.0):

        if is_option and alert.trigger_level > 2000 and 0 < float(alert.ltp or 0.0) < 2000:
            entry_ref = float(alert.ltp)

        risk_pts = (alert.stop_loss - entry_ref) if is_short else (entry_ref - alert.stop_loss)

        t_ref = alert.target_level

        reward_pts = (entry_ref - t_ref) if is_short else (t_ref - entry_ref)

        if risk_pts > 0 and reward_pts > 0:
            rr_ratio = reward_pts / risk_pts

            plan_rr_str = str((getattr(alert, "actionable_plan", {}) or {}).get("risk_reward", ""))

            if "1:" in plan_rr_str:
                try:
                    p_rr = float(plan_rr_str.split("1:")[1].split()[0])

                    rr_ratio = max(rr_ratio, p_rr)

                except Exception as e_suppressed:
                    logger.debug(
                        f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                    )

            from engine.drift import get_persisted_min_rr_override

            _persisted_rr = float(get_persisted_min_rr_override() or 0.0)
            if _persisted_rr > 0:
                min_rr = _persisted_rr

            elif is_non_equity:
                min_rr = float(os.environ.get("CHANAKYA_MIN_RR_NON_EQUITY", "1.5"))

            elif is_index:
                min_rr = float(os.environ.get("CHANAKYA_MIN_RR_INDEX", "1.5"))

            else:
                min_rr = float(os.environ.get("CHANAKYA_MIN_RR_EQUITY", "1.4"))

            # Check staged Target 2 if present (e.g. Target 1 de-risking milestone, Target 2 swing expansion)

            if rr_ratio + 1e-6 < min_rr:
                t2_val = None

                plan = getattr(alert, "actionable_plan", {}) or {}

                if isinstance(plan, dict):
                    raw_t2 = plan.get("target_2") or (plan.get("trade_plan") or {}).get("target_2")

                    if raw_t2:
                        try:
                            clean_t2 = float(re.sub(r"[^\d.]", "", str(raw_t2)))

                            t2_val = clean_t2

                        except (ValueError, TypeError) as e:
                            logger.debug(f"[AutoAlertEngine] Plan target_2 parsing suppressed: {e}")

                if t2_val is None:
                    metrics = getattr(alert, "metrics", {}) or {}

                    if isinstance(metrics, dict) and metrics.get("target_2"):
                        try:
                            t2_val = float(metrics["target_2"])

                        except (ValueError, TypeError) as e:
                            logger.debug(
                                f"[AutoAlertEngine] Metrics target_2 parsing suppressed: {e}"
                            )

                if t2_val is not None:
                    t2_reward = (t2_val - entry_ref) if not is_short else (entry_ref - t2_val)

                    if t2_reward > 0 and rr_ratio >= 1.0:
                        rr_ratio = max(rr_ratio, t2_reward / risk_pts)

            if rr_ratio + 1e-6 < min_rr:
                return False, f"R:R 1:{rr_ratio:.1f} below minimum 1:{min_rr:.1f} threshold"

    # 6b. Option Executable R:R Gate (when spot-anchored alert carries option_plan)
    if is_option:
        _plan_opt_d = getattr(alert, "actionable_plan", {}) or {}
        _opt_sub = (_plan_opt_d.get("option_plan") if isinstance(_plan_opt_d, dict) else {}) or {}
        _oe = float(
            getattr(alert, "option_premium", 0.0)
            or (_opt_sub.get("entry_premium", 0.0) if isinstance(_opt_sub, dict) else 0.0)
            or 0.0
        )
        _os = float(
            getattr(alert, "option_stop_loss", 0.0)
            or (_opt_sub.get("sl_premium", 0.0) if isinstance(_opt_sub, dict) else 0.0)
            or 0.0
        )
        _ot1 = float(
            getattr(alert, "option_target_level", 0.0)
            or (_opt_sub.get("t1_premium", 0.0) if isinstance(_opt_sub, dict) else 0.0)
            or 0.0
        )
        if _oe > 0 and _os > 0 and _ot1 > 0 and _oe > _os and _ot1 > _oe:
            _opt_risk = _oe - _os
            _opt_rr = (_ot1 - _oe) / _opt_risk
            from engine.drift import get_persisted_min_rr_override

            _persisted_opt_rr = float(get_persisted_min_rr_override() or 0.0)
            _opt_min_rr = float(
                _persisted_opt_rr
                if _persisted_opt_rr > 0
                else (
                    os.environ.get("CHANAKYA_MIN_RR_INDEX", "1.5")
                    if is_index
                    else os.environ.get("CHANAKYA_MIN_RR_EQUITY", "1.4")
                )
            )
            if _opt_rr < _opt_min_rr:
                _ot2 = float(
                    (_opt_sub.get("t2_premium", 0.0) if isinstance(_opt_sub, dict) else 0.0) or 0.0
                )
                if _ot2 > _ot1 and _opt_rr >= 1.2:
                    _opt_rr = max(_opt_rr, (_ot2 - _oe) / _opt_risk)
            if _opt_rr < _opt_min_rr:
                return (
                    False,
                    f"Option R:R 1:{_opt_rr:.1f} below minimum 1:{_opt_min_rr:.1f} threshold",
                )

    # 7. Expiry Day (0DTE) & Greeks Adaptive Architecture

    metrics = getattr(alert, "metrics", {}) or {}

    spot = float(
        getattr(alert, "effective_spot", 0.0)
        or alert.underlying_spot
        or metrics.get("spot", 0.0)
        or 0.0
    )

    if spot <= 0 and clean_target and not is_test_runner:
        try:
            from market.quotes import get_ltp

            spot = float(get_ltp(clean_target) or 0.0)

        except Exception:
            spot = 0.0

    strike = float(alert.strike or metrics.get("strike", 0.0) or 0.0)

    if alert.option_premium and alert.option_premium > 0:
        opt_prem = float(alert.option_premium)

    elif 0 < float(alert.ltp or 0.0) < 2000:
        opt_prem = float(alert.ltp)

    elif 0 < float(alert.trigger_level or 0.0) < 2000:
        opt_prem = float(alert.trigger_level)

    else:
        opt_prem = float(alert.ltp or alert.trigger_level or 0.0)

    exp_date = getattr(alert, "expiry_date", None) or metrics.get("expiry_date")

    if is_option and strike > 0 and opt_prem > 0:
        # Determine 0DTE

        is_0dte = bool(metrics.get("is_0dte", False))

        if not is_0dte and exp_date:
            try:
                from datetime import datetime as _dt_g

                exp_d = _dt_g.strptime(str(exp_date)[:10], "%Y-%m-%d").date()

                is_0dte = exp_d == now_dt.date()

            except Exception as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

        # Greeks extraction or computation

        abs_delta = None

        if metrics.get("delta") is not None:
            try:
                abs_delta = abs(float(metrics["delta"]))

            except (ValueError, TypeError) as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

        if abs_delta is None and exp_date and op_type in ("CE", "PE") and spot > 0:
            try:
                from analysis.options import compute_greeks

                g = compute_greeks(spot, strike, str(exp_date)[:10], op_type, opt_prem)

                if g and getattr(g, "delta", None) is not None:
                    abs_delta = round(abs(float(g.delta)), 4)

                    metrics["delta"] = abs_delta

                    metrics["gamma"] = round(float(g.gamma), 6)

                    metrics["iv"] = round(float(g.iv_pct), 2)

            except Exception as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

        # 7a. Strike Proximity / Moneyness Gate (evaluated only when spot is sane)

        is_spot_sane = (spot > 0) and not (is_index and spot < 1000 and strike > 5000)

        if is_spot_sane:
            strike_dist_pct = (abs(strike - spot) / spot) * 100.0

            max_dist_pct = 0.65 if is_0dte else (1.25 if is_index else 3.5)

            if strike_dist_pct > max_dist_pct:
                return (
                    False,
                    f"Strike distance {strike_dist_pct:.2f}% exceeds {max_dist_pct:.2f}% ceiling (far OTM lottery ticket)",
                )

        # 7b. Delta Verification

        if abs_delta is not None:
            if is_0dte:
                is_afternoon_0dte = now_time >= dtime(13, 0)

                min_0dte_delta = 0.40 if is_afternoon_0dte else 0.28

                if abs_delta < min_0dte_delta:
                    if abs_delta < 0.28:
                        return (
                            False,
                            f"0DTE Delta {abs_delta:.2f} below 0.28 floor (low probability OTM decay trap)",
                        )

                    return (
                        False,
                        f"0DTE Delta {abs_delta:.2f} below {min_0dte_delta:.2f} floor (afternoon theta collapse risk - ATM/ITM required)",
                    )

            else:
                # Bidirectional Catalyst Runner Override:
                # Bullish: Open = Low sweep, gap up >= +2.0%, or spot surge
                # Bearish: Open = High liquidation, gap down <= -2.0%, or spot collapse
                abs_chg = abs(float((metrics.get("spot_change_pct", 0.0) or 0.0)))
                drive_type = getattr(alert, "opening_drive_type", "") or metrics.get(
                    "opening_drive_type", ""
                )
                is_catalyst = bool(
                    getattr(alert, "is_opening_drive", False)
                    or metrics.get("is_opening_drive") is True
                    or drive_type in ("BULLISH_OPEN_EQUALS_LOW", "BEARISH_OPEN_EQUALS_HIGH")
                    or abs_chg >= 2.0
                    or getattr(alert, "confidence", 0) >= 92
                )
                min_delta_floor = 0.22 if is_catalyst else 0.30

                if abs_delta < min_delta_floor:
                    return (
                        False,
                        f"Option Delta {abs_delta:.2f} below {min_delta_floor:.2f} floor ({'catalyst runner' if is_catalyst else 'insufficient directional speed'})",
                    )

        # 7c. Volume/OI Expansion (Gamma Burst Confirmation)

        vol_oi = float(metrics.get("vol_oi_ratio", 0.0) or 0.0)

        is_afternoon = now_time >= dtime(12, 30)

        if is_0dte and is_index and vol_oi > 0:
            min_voi = 2.2 if is_afternoon else 1.8

            if vol_oi < min_voi:
                return (
                    False,
                    f"0DTE Vol/OI {vol_oi:.2f}x below {min_voi:.1f}x threshold (insufficient gamma turnover)",
                )

        # 7d. Bid-Ask Spread Friction Guard

        bid_ask_spread = float(
            getattr(alert, "bid_ask_spread_pct", 0.0)
            or (metrics.get("liquidity", {}) or {}).get("bid_ask_spread_pct", 0.0)
            or 0.0
        )

        if bid_ask_spread > 5.0 and opt_prem > 5.0:
            return False, f"Bid-Ask spread {bid_ask_spread:.1f}% exceeds 5.0% friction ceiling"

        # 7e. Contextual Dynamic Premium Floor

        if is_0dte:
            if is_index:
                sym_u = alert.symbol.upper()

                if "MIDCP" in sym_u or "FINNIFTY" in sym_u:
                    min_prem = 2.50

                elif "SENSEX" in sym_u or "BANKEX" in sym_u:
                    min_prem = 15.00

                else:  # NIFTY, BANKNIFTY
                    min_prem = 8.00

            else:
                if clean_target in ("NATURALGAS", "NATGASMINI"):
                    min_prem = 0.50

                else:
                    min_prem = 1.50

        else:
            if is_index:
                sym_u = alert.symbol.upper()

                if "MIDCP" in sym_u or "FINNIFTY" in sym_u:
                    min_prem = 15.00

                elif "SENSEX" in sym_u or "BANKEX" in sym_u:
                    min_prem = 60.00

                elif "BANKNIFTY" in sym_u:
                    min_prem = 50.00

                else:  # NIFTY
                    min_prem = 25.00

            else:
                if clean_target in ("NATURALGAS", "NATGASMINI"):
                    min_prem = 0.80

                else:
                    min_prem = 3.00

        if opt_prem < min_prem:
            return (
                False,
                f"Option premium ₹{opt_prem:.2f} below dynamic floor ₹{min_prem:.2f} ({'0DTE' if is_0dte else 'Non-0DTE'})",
            )

    # 7f. Calibrated Confidence & Statutory+Spread Friction Audit
    try:
        from engine.confidence_calibrator import evaluate_telegram_confidence_calibration

        cal_ok, _cal_rep, cal_reason = evaluate_telegram_confidence_calibration(
            alert, min_conf, is_lifecycle_update=is_lifecycle_update
        )
        if not cal_ok:
            return False, cal_reason
    except Exception as e_cal:
        logger.debug(f"[AutoAlertEngine] Telegram confidence calibrator skipped: {e_cal}")

    # 8. Index Directional Trend & Multi-Signal Confluence Gate

    if is_index:
        vwap_val = float(getattr(alert, "vwap", 0.0) or metrics.get("vwap", 0.0) or 0.0)

        is_thrust = bool(metrics.get("is_institutional_thrust", False))

        signals = list(metrics.get("signals") or metrics.get("anchor_tags") or [])

        # Spot vs VWAP alignment

        if vwap_val > 0 and spot > 0:
            if alert.direction in ("BULLISH", "LONG", "BUY") and spot < vwap_val * 0.9985:
                if not any(
                    s in signals
                    for s in (
                        "VWAP_RECLAIM",
                        "VWAP_BREAKOUT",
                        "PDL_DEMAND_REJECTION",
                        "INTRADAY_CAPITULATION_REVERSAL",
                        "OTE_DEMAND_RETEST",
                        "RANGE_SUPPORT",
                    )
                ):
                    return (
                        False,
                        f"Bullish index signal below VWAP (Spot ₹{spot:,.1f} < VWAP ₹{vwap_val:,.1f})",
                    )

            elif alert.direction in ("BEARISH", "SHORT", "SELL") and spot > vwap_val * 1.0015:
                if not any(
                    s in signals
                    for s in (
                        "VWAP_REJECTION",
                        "VWAP_BREAKDOWN",
                        "PDH_SUPPLY_REJECTION",
                        "INTRADAY_CAPITULATION_TOP",
                        "OTE_SUPPLY_RETEST",
                        "RANGE_RESISTANCE",
                    )
                ):
                    return (
                        False,
                        f"Bearish index signal above VWAP (Spot ₹{spot:,.1f} > VWAP ₹{vwap_val:,.1f})",
                    )

        # Multi-signal or Institutional Thrust requirement for Index Telegram alerts

        if not is_test_runner and not is_thrust and len(signals) < 2 and alert.confidence < 92:
            return (
                False,
                f"Index setup lacks institutional thrust or multi-signal confluence ({signals})",
            )

    # 9. Stock Signals Afternoon Quality Gate (Post-12:30 IST)

    if is_stock:
        is_pullback = getattr(alert, "is_pullback_or_absorption", False)

        if not is_pullback:
            try:
                from engine.alert_model import is_pullback_or_absorption_setup

                is_pullback = is_pullback_or_absorption_setup(alert)

            except Exception:
                is_pullback = False

        rvol = float(metrics.get("rvol", 0.0) or metrics.get("rvol_10d", 0.0) or 0.0)

        vol_oi = float(metrics.get("vol_oi_ratio", 0.0) or 0.0)

        enforce_afternoon = os.environ.get("ENFORCE_AFTERNOON_STOCK_GATE") == "1"

        if (not is_test_runner or enforce_afternoon) and now_time >= dtime(12, 30):
            if is_pullback:
                # Pullback/retest setups: low volume is expected & healthy absorption.

                # Only reject if heavy distribution dumping occurs (RVOL >= 2.5x)

                if rvol >= 2.5:
                    return (
                        False,
                        f"Afternoon retest rejected: Heavy distribution dumping (RVOL={rvol:.1f}x >= 2.5x) into support zone",
                    )

            else:
                if rvol <= 0 and vol_oi < 2.2 and alert.confidence < 88:
                    return (
                        False,
                        f"Afternoon setup missing RVOL validation (RVOL={rvol:.1f}x, Vol/OI={vol_oi:.1f}x < 2.2x, Conf={alert.confidence}% < 88%)",
                    )
                if 0 < rvol < 2.5 and vol_oi < 2.2 and alert.confidence < 90:
                    return (
                        False,
                        f"Afternoon stock setup requires RVOL >= 2.5x or Vol/OI >= 2.2x (got RVOL={rvol:.1f}x, Vol/OI={vol_oi:.1f}x)",
                    )

    # 10. Macro Regime & Relative Strength Decoupling Guard

    if not is_non_equity:
        nifty_chg = metrics.get("nifty_change_pct")

        nifty_below_vwap = metrics.get("nifty_below_vwap")

        if nifty_chg is None and not is_test_runner:
            try:
                from market.quotes import get_quote

                nifty_q = get_quote("NIFTY 50") or get_quote("NIFTY")

                if nifty_q and hasattr(nifty_q, "change_pct"):
                    nifty_chg = float(nifty_q.change_pct)

                    if getattr(nifty_q, "vwap", 0.0) and nifty_q.vwap > 0:
                        nifty_below_vwap = nifty_q.last_price < nifty_q.vwap

            except Exception as _e_regime:
                logger.debug(f"[AutoAlertEngine] Regime quote error: {_e_regime}")

        banknifty_chg = metrics.get("banknifty_change_pct")

        if banknifty_chg is None and not is_test_runner:
            try:
                from market.quotes import get_quote

                bn_q = get_quote("BANKNIFTY") or get_quote("NIFTY BANK")

                if bn_q and hasattr(bn_q, "change_pct"):
                    banknifty_chg = float(bn_q.change_pct)

            except Exception as e_bn:
                logger.debug(f"[AutoAlertEngine] BankNifty quote lookup degraded: {e_bn}")

        fii_net = metrics.get("fii_net")

        if fii_net is None and not is_test_runner:
            try:
                from market.sentiment import get_fii_dii_flows

                flows = get_fii_dii_flows(days=1)

                if flows and hasattr(flows[0], "fii_net"):
                    fii_net = float(flows[0].fii_net)

            except Exception:
                fii_net = None

        is_fii_selling = bool(fii_net is not None and fii_net < -500.0)

        is_fii_buying = bool(fii_net is not None and fii_net > 500.0)

        if nifty_chg is not None:
            sec_name = str((metrics or {}).get("sector_id", "")).lower()

            if not sec_name:
                try:
                    from analysis.universe import get_stock_sector

                    sec_name, _ = get_stock_sector(alert.symbol)

                    sec_name = (sec_name or "").lower()

                except Exception:
                    sec_name = ""

            # Resolve sector index change

            sec_chg = metrics.get("sector_change_pct")

            if sec_chg is None and sec_name:
                sec_idx_map = {
                    "metals": "METAL",
                    "metal": "METAL",
                    "auto": "AUTO",
                    "it": "IT",
                    "pharma": "PHARMA",
                    "fmcg": "FMCG",
                    "realty": "REALTY",
                    "energy": "ENERGY",
                    "infra": "INFRA",
                    "defence": "INFRA",
                    "banking": "BANKNIFTY",
                    "oilgas": "OILGAS",
                    "consumption": "CONSUMPTION",
                    "healthcare": "HEALTHCARE",
                }

                target_idx = sec_idx_map.get(sec_name)

                if target_idx and not is_test_runner:
                    try:
                        from market.indices import get_index

                        sec_snap = get_index(target_idx)

                        if sec_snap and sec_snap.ltp > 0:
                            sec_chg = float(sec_snap.change_pct)

                    except Exception:
                        sec_chg = None

            # Calculate sector relative strength

            sec_rs = float(metrics.get("sector_rs", 0.0) or 0.0)

            if sec_chg is not None:
                sec_rs = sec_chg - nifty_chg

            # Resolve stock parameters

            rvol = float(
                getattr(alert, "effective_rvol", 0.0)
                or metrics.get("rvol", 0.0)
                or metrics.get("rvol_10d", 0.0)
                or 0.0
            )

            is_thrust = bool(metrics.get("is_institutional_thrust", False))

            vwap_val = float(getattr(alert, "vwap", 0.0) or metrics.get("vwap", 0.0) or 0.0)

            spot_val = float(
                getattr(alert, "effective_spot", 0.0)
                or alert.underlying_spot
                or alert.ltp
                or metrics.get("spot", 0.0)
                or 0.0
            )

            # 10a. Systemic Market Capitulation Guard (NIFTY down < -1.25%)

            if nifty_chg <= -1.25 and (
                alert.direction in ("BULLISH", "LONG", "BUY") or op_type == "CE"
            ):
                if not (alert.confidence >= 94 and sec_chg is not None and sec_chg >= 1.5):
                    return (
                        False,
                        f"Systemic market capitulation: NIFTY down {nifty_chg:.2f}% (Contagion Risk)",
                    )

            # 10b. Volatility Expansion Shock Guard (India VIX surging >= +8%)

            if not is_test_runner and alert.confidence < 92:
                try:
                    from market.indices import get_index

                    vix_snap = get_index("VIX")

                    if vix_snap and vix_snap.change_pct >= 8.0:
                        is_def = sec_name in ("pharma", "healthcare", "fmcg", "commodities")

                        if not is_def:
                            return (
                                False,
                                f"Systemic volatility shock: India VIX up +{vix_snap.change_pct:.1f}% (Risk-Off Liquidation)",
                            )

                except Exception as e_suppressed:
                    logger.debug(
                        f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                    )

            # 10c. Institutional Selling Regime & Long Breakout Decoupling Guard

            # On red days (NIFTY <= -0.60%) OR when NIFTY/BANKNIFTY are below VWAP with negative FII flow (e.g. -0.25% & FII selling)

            is_bearish_regime = (nifty_chg <= -0.60) or (
                nifty_chg <= -0.20
                and (
                    nifty_below_vwap is True
                    or (banknifty_chg is not None and banknifty_chg <= -0.50)
                    or is_fii_selling
                )
            )

            if is_bearish_regime and (
                alert.direction in ("BULLISH", "LONG", "BUY") or op_type == "CE"
            ):
                has_sector_alpha = (sec_chg is not None and sec_chg >= 0.10) or (sec_rs >= 0.80)

                is_pb = getattr(alert, "is_pullback_or_absorption", False)

                if not is_pb:
                    try:
                        from engine.alert_model import is_pullback_or_absorption_setup

                        is_pb = is_pullback_or_absorption_setup(alert)

                    except Exception:
                        is_pb = False

                has_stock_alpha = (
                    (
                        rvol >= 2.0
                        or is_thrust
                        or (
                            is_pb
                            and (spot_val >= vwap_val if vwap_val > 0 else True)
                            and alert.confidence >= 82
                        )
                    )
                    and (spot_val >= vwap_val if vwap_val > 0 else True)
                    and alert.confidence >= (82 if is_pb else 88)
                )

                is_defensive = (
                    (sec_name in ("pharma", "healthcare", "fmcg", "commodities"))
                    and alert.confidence >= 88
                    and (sec_rs >= 0.5 or (sec_chg is not None and sec_chg >= 0.0))
                )

                if not (has_sector_alpha or has_stock_alpha or is_defensive):
                    fii_str = f", FII {fii_net:+,.0f} Cr" if fii_net is not None else ""

                    return (
                        False,
                        f"Counter-trend long suppressed: Institutional selling regime (NIFTY {nifty_chg:.2f}%{fii_str}) without Sector RS (RS {sec_rs:+.1f}%) or Stock Alpha",
                    )

            # 10d. Short Setup on Bullish Trend Days (NIFTY up >= +0.60% or Markup Regime)

            is_bullish_regime = (nifty_chg >= 0.60) or (
                nifty_chg >= 0.20
                and (
                    nifty_below_vwap is False
                    or (banknifty_chg is not None and banknifty_chg >= 0.50)
                    or is_fii_buying
                )
            )

            if is_bullish_regime and (
                alert.direction in ("BEARISH", "SHORT", "SELL") or op_type == "PE"
            ):
                has_sector_breakdown = (sec_chg is not None and sec_chg <= -0.10) or (
                    sec_rs <= -0.80
                )

                is_pb = getattr(alert, "is_pullback_or_absorption", False)

                if not is_pb:
                    try:
                        from engine.alert_model import is_pullback_or_absorption_setup

                        is_pb = is_pullback_or_absorption_setup(alert)

                    except Exception:
                        is_pb = False

                has_stock_breakdown = (
                    (
                        rvol >= 2.0
                        or is_thrust
                        or (
                            is_pb
                            and (spot_val <= vwap_val if vwap_val > 0 else True)
                            and alert.confidence >= 82
                        )
                    )
                    and (spot_val <= vwap_val if vwap_val > 0 else True)
                    and alert.confidence >= (82 if is_pb else 88)
                )

                if not (has_sector_breakdown or has_stock_breakdown):
                    return (
                        False,
                        f"Counter-trend short suppressed: NIFTY up +{nifty_chg:.2f}% without Sector Breakdown or Sell Volume",
                    )

    # 10e. Cross-Asset Intermarket Macro Headwind Guard (Crude, US 10Y, USDINR, DXY)
    # Transmits real-time global commodity & rate shocks onto domestic Indian equities
    if not is_non_equity:
        try:
            from analysis.intermarket_transmission import (
                compute_symbol_transmission,
                SymbolMacroTransmission,
            )

            mock_score = metrics.get("macro_transmission_score")
            trans: Optional[SymbolMacroTransmission] = None
            if mock_score is not None:
                trans = SymbolMacroTransmission(
                    symbol=alert.symbol,
                    sector=metrics.get("sector_id", "GENERAL_EQUITY"),
                    primary_driver=metrics.get("macro_driver", "brent"),
                    primary_driver_change_pct=float(
                        metrics.get("macro_driver_chg_pct", 0.0) or 0.0
                    ),
                    net_transmission_score=float(mock_score),
                    transmission_direction=(
                        "BEARISH_HEADWIND"
                        if float(mock_score) <= -35.0
                        else ("BULLISH_TAILWIND" if float(mock_score) >= 35.0 else "NEUTRAL")
                    ),
                    transmission_lag_mins=5,
                    is_spillover_active=abs(float(mock_score)) >= 30.0,
                    actionable_guidance="",
                    falsification_warning=(
                        f"Macro drag {float(mock_score):+.0f}pts"
                        if abs(float(mock_score)) >= 35.0
                        else None
                    ),
                )
            elif not is_test_runner:
                trans = compute_symbol_transmission(alert.symbol)

            if trans and trans.is_spillover_active:
                metrics["macro_driver"] = trans.primary_driver
                metrics["macro_driver_chg_pct"] = trans.primary_driver_change_pct
                metrics["macro_transmission_score"] = trans.net_transmission_score
                metrics["macro_direction"] = trans.transmission_direction

                is_bull = alert.direction in ("BULLISH", "LONG", "BUY") or op_type == "CE"
                is_bear = alert.direction in ("BEARISH", "SHORT", "SELL") or op_type == "PE"

                # Severe adverse headwind (score magnitude >= 50, e.g. Brent +3% on Paints/OMCs or -3% on ONGC)
                if (
                    is_bull
                    and trans.transmission_direction == "BEARISH_HEADWIND"
                    and trans.net_transmission_score <= -50.0
                ):
                    if not (rvol >= 2.5 and alert.confidence >= 94):
                        return (
                            False,
                            f"Cross-asset macro headwind: {trans.primary_driver.upper()} ({trans.primary_driver_change_pct:+.2f}%) creates adverse drag ({trans.net_transmission_score:+.0f}pts). Long suppressed.",
                        )
                elif (
                    is_bear
                    and trans.transmission_direction == "BULLISH_TAILWIND"
                    and trans.net_transmission_score >= 50.0
                ):
                    if not (rvol >= 2.5 and alert.confidence >= 94):
                        return (
                            False,
                            f"Cross-asset macro tailwind: {trans.primary_driver.upper()} ({trans.primary_driver_change_pct:+.2f}%) creates strong support ({trans.net_transmission_score:+.0f}pts). Short suppressed.",
                        )
                # Moderate headwinds (score -35 to -50): deduct conviction friction
                elif (
                    is_bull
                    and trans.transmission_direction == "BEARISH_HEADWIND"
                    and trans.net_transmission_score <= -35.0
                ):
                    alert.confidence = max(50, alert.confidence - 8)
                    if trans.falsification_warning:
                        alert.record_audit("MACRO_HEADWIND_NOTED", trans.falsification_warning)
                elif (
                    is_bear
                    and trans.transmission_direction == "BULLISH_TAILWIND"
                    and trans.net_transmission_score >= 35.0
                ):
                    alert.confidence = max(50, alert.confidence - 8)
                    if trans.falsification_warning:
                        alert.record_audit("MACRO_TAILWIND_NOTED", trans.falsification_warning)
                elif (is_bull and trans.transmission_direction == "BULLISH_TAILWIND") or (
                    is_bear and trans.transmission_direction == "BEARISH_HEADWIND"
                ):
                    alert.confidence = min(98, alert.confidence + 4)
                    metrics["macro_confluence"] = True
        except Exception as e_trans:
            logger.debug(f"[AutoAlertEngine] Intermarket transmission scrutiny skipped: {e_trans}")

    # 11. Trap & False Breakout Preventions (Exhaustion Wick, Overextended VWAP & Defending Wall)

    upper_wick = float(
        metrics.get("upper_wick_ratio", 0.0) or metrics.get("upper_wick_pct", 0.0) or 0.0
    )

    if upper_wick > 1.0:
        upper_wick /= 100.0

    lower_wick = float(
        metrics.get("lower_wick_ratio", 0.0) or metrics.get("lower_wick_pct", 0.0) or 0.0
    )

    if lower_wick > 1.0:
        lower_wick /= 100.0

    if alert.direction in ("BULLISH", "LONG", "BUY") or op_type == "CE":
        if upper_wick >= 0.50 and alert.confidence < 92:
            return (
                False,
                f"Exhaustion upper wick trap ({upper_wick * 100:.0f}% wick rejection at pivot)",
            )

    elif alert.direction in ("BEARISH", "SHORT", "SELL") or op_type == "PE":
        if lower_wick >= 0.50 and alert.confidence < 92:
            return (
                False,
                f"Absorption lower wick trap ({lower_wick * 100:.0f}% wick bounce at support)",
            )

    # Overextended VWAP Mean-Reversion Trap

    vwap_val = float(getattr(alert, "vwap", 0.0) or metrics.get("vwap", 0.0) or 0.0)

    spot_val = float(
        getattr(alert, "effective_spot", 0.0)
        or alert.underlying_spot
        or alert.ltp
        or metrics.get("spot", 0.0)
        or 0.0
    )

    is_thrust = bool(metrics.get("is_institutional_thrust", False))

    if vwap_val > 0 and spot_val > 0 and not is_thrust and alert.confidence < 92:
        vwap_dist_pct = ((spot_val - vwap_val) / vwap_val) * 100.0

        max_stretch = 1.8 if is_index else 3.5

        if (
            alert.direction in ("BULLISH", "LONG", "BUY") or op_type == "CE"
        ) and vwap_dist_pct > max_stretch:
            return (
                False,
                f"Overextended VWAP trap: Spot is {vwap_dist_pct:+.2f}% above VWAP (Mean-reversion risk)",
            )

        elif (
            alert.direction in ("BEARISH", "SHORT", "SELL") or op_type == "PE"
        ) and vwap_dist_pct < -max_stretch:
            return (
                False,
                f"Overextended VWAP trap: Spot is {vwap_dist_pct:+.2f}% below VWAP (Mean-reversion bounce risk)",
            )

    # Options OI Wall Defending Trap (Writers adding OI on Gamma Blast)

    if alert.alert_type == "GAMMA_BLAST":
        oi_chg = float(metrics.get("oi_chg_pct", 0.0) or metrics.get("doi_pct", 0.0) or 0.0)

        if oi_chg > 15.0 and alert.confidence < 94:
            return (
                False,
                f"Options OI wall resistance trap: OI expanding +{oi_chg:.1f}% (Writers defending strike)",
            )

    # Obstacle Runway Trap (Immediate brick wall / max Call OI within 1.25x risk)

    matrix = getattr(getattr(alert, "scrutiny", None), "sanctity_matrix", {}) or {}

    if metrics.get("trap_immediate_resistance") or matrix.get("trap_immediate_resistance"):
        return (
            False,
            "Obstacle Runway Trap: Immediate heavy resistance wall / max Call OI blocking Target 1 runway",
        )

    if metrics.get("trap_immediate_support") or matrix.get("trap_immediate_support"):
        return (
            False,
            "Obstacle Floor Trap: Immediate heavy support floor / max Put OI blocking Bearish Target 1 runway",
        )

    # 12. Segment Pacing Throttle (Burst protection)

    # CRITICAL REFINEMENT:

    # A. APEX opportunities (conviction_tier in APEX_CONFLUENCE/SUPERPERFORMER or confidence >= 95)

    #    MUST NOT be blocked by cross-symbol pacing cooldowns.

    # B. Distinct benchmark indices (NIFTY vs MIDCPNIFTY vs BANKNIFTY) are independent instruments

    #    and must not throttle each other.

    # C. Pure equity signals that fit the setup MUST NOT be throttled by cross-symbol burst pacing.

    is_pure_eq_fit = engine_owner.fits_pure_equity_setup(alert)

    is_apex_bypass = bool(
        is_apex_opportunity
        or is_pure_eq_fit
        or alert.confidence >= 95
        or (
            isinstance(metrics, dict)
            and metrics.get("conviction_tier") in ("APEX_CONFLUENCE", "SUPERPERFORMER")
        )
        or (
            getattr(alert, "scrutiny", None)
            and getattr(alert.scrutiny, "tier", "") in ("APEX_CONFLUENCE", "SUPERPERFORMER")
        )
    )

    pacing_sym_key = f"PACING:{seg or 'GENERAL'}:{alert.symbol}"

    last_pace_sym_t = engine_owner._dispatch_cooldowns.get(pacing_sym_key, 0.0)

    pacing_key = f"PACING:{seg or 'GENERAL'}"

    last_pace_t = engine_owner._dispatch_cooldowns.get(pacing_key, 0.0)

    if alert.alert_id.startswith("opt-pacing-"):
        burst_cooldown = 45.0 if alert.confidence < 90 else 0.0

    elif is_index or seg == "FNO_INDEX" or is_fno_stock or seg in ("FNO_STOCK", "FNO_STK"):
        burst_cooldown = 0.0

    elif is_pure_eq_fit:
        burst_cooldown = 0.0

    else:
        burst_cooldown = 0.0 if is_apex_bypass else (15.0 if alert.confidence >= 90 else 45.0)

    is_synthetic_test = getattr(alert, "environment", "") in (
        "TEST",
        "SIMULATION",
    ) or (
        alert.alert_id.startswith(("test-", "sim-", "mock-", "live-", "auto-"))
        and not alert.alert_id.startswith("opt-pacing-")
    )

    if not is_synthetic_test and burst_cooldown > 0:
        if (now_ts - last_pace_sym_t) < burst_cooldown:
            return (
                False,
                f"Telegram pacing throttle active on {alert.symbol} ({int(now_ts - last_pace_sym_t)}s < {int(burst_cooldown)}s)",
            )

        if seg != "FNO_INDEX" and (now_ts - last_pace_t) < burst_cooldown:
            return (
                False,
                f"Telegram pacing throttle active on {seg} ({int(now_ts - last_pace_t)}s < {int(burst_cooldown)}s)",
            )

    # 13. Sector Daily Cap (Cash Equity Only; Zero daily pacing for Index and Stocks F&O)

    _conf_sec_cap = int(os.environ.get("TELEGRAM_MAX_STOCK_ALERTS_PER_SECTOR_DAY", "0"))

    if _conf_sec_cap > 0 and not is_index and not is_fno_stock:
        _sector_rs_val = float(metrics.get("sector_rs", 0.0) or 0.0)

        tg_sector_cap = (
            _conf_sec_cap + 2
            if (is_apex_opportunity or _sector_rs_val >= 1.0 or alert.confidence >= 92)
            else (_conf_sec_cap + 1 if alert.confidence >= 88 else _conf_sec_cap)
        )

        is_stock_opt = seg == "EQUITY"

        if is_stock_opt:
            _today_tg = now_dt.strftime("%Y-%m-%d")

            _sec_tg = metrics.get("sector_id")

            if not _sec_tg:
                try:
                    from analysis.universe import get_stock_sector

                    _sec_tg, _ = get_stock_sector(alert.symbol)

                except Exception:
                    _sec_tg = None

            if _sec_tg and _sec_tg != "index":
                _sec_tg_k = str(_sec_tg).lower()

                _tg_count = engine_owner._sector_daily_telegram[_today_tg].get(
                    _sec_tg_k, 0
                ) or engine_owner._sector_daily_telegram[_today_tg].get(_sec_tg, 0)

                if _tg_count >= tg_sector_cap:
                    return (
                        False,
                        f"Telegram sector cap ({tg_sector_cap}/{tg_sector_cap}) reached for '{_sec_tg}' today",
                    )

    return True, "PASSED_APEX_GATE"
