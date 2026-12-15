"""
engine/pipeline/engine_parts/main_loop.py — Main periodic background scanner loop.
"""

from __future__ import annotations

from datetime import time as dtime
import logging
import os
from typing import TYPE_CHECKING

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    pass

logger = logging.getLogger("engine.auto_alert_engine")


class EngineMainLoopMixin:
    def _run_loop(self, interval: int) -> None:

        last_cleanup_time = 0.0
        _last_session_date_str = aae_facade().datetime.now(IST).strftime("%Y-%m-%d")

        # Fix 5: Fast-path index scan tracking (NIFTY/BANKNIFTY every ~20s during active session)

        _last_index_fast_scan: float = 0.0

        _last_multibagger_scan: float = 0.0
        if os.environ.get("CHANAKYA_TESTING") != "1" and not os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                from engine.session_rehydrator import ensure_session_rehydrated

                ensure_session_rehydrated(allow_rest_gap_fill=True)
            except Exception as _e_rehyd:
                logger.debug(f"[AutoAlertEngine] Pre-loop session rehydration skipped: {_e_rehyd}")

        while self._is_running and not self._stop_event.is_set():
            try:
                if os.environ.get("CHANAKYA_TESTING") != "1" and not os.environ.get(
                    "PYTEST_CURRENT_TEST"
                ):
                    try:
                        from engine.host_sentinel import host_sentinel

                        host_sentinel.sync_market_hours_sleep_guard()
                    except Exception as e_sentinel:
                        logger.debug(
                            f"[AutoAlertEngine] Host sentinel loop sync note: {e_sentinel}"
                        )

                now_loop = aae_facade().time.time()

                now_ist = aae_facade().datetime.now(IST)
                _cur_date_str = now_ist.strftime("%Y-%m-%d")
                if _cur_date_str != _last_session_date_str:
                    _last_session_date_str = _cur_date_str
                    with self._lock:
                        for _roll_attr in (
                            "_cooldowns",
                            "_dispatch_cooldowns",
                            "_dispatched_milestones",
                            "_sector_ui_counts",
                            "_daily_index_telegram",
                            "_sector_daily_telegram",
                        ):
                            _roll_obj = getattr(self, _roll_attr, None)
                            if _roll_obj is not None and hasattr(_roll_obj, "clear"):
                                _roll_obj.clear()
                    with getattr(
                        self, "_shared_intraday_inflight_lock", aae_facade().threading.Lock()
                    ):
                        _inf = getattr(self, "_shared_intraday_inflight", None)
                        if isinstance(_inf, dict):
                            _inf.clear()
                    try:
                        from engine.detectors.mtf_ote_stoch_payload import trim_session_baseline_oi

                        trim_session_baseline_oi(keep_session_date=_cur_date_str.replace("-", ""))
                    except Exception as _exc_roll_oi:
                        logger.debug(f"[AutoAlertEngine] Rollover OI trim note: {_exc_roll_oi}")

                now_t = now_ist.time()

                # Periodic cleanup of archived records older than 3 days (run once every 30 minutes)

                if (now_loop - last_cleanup_time) > 1800.0:
                    self.cleanup_archived_records(max_age_days=3)

                    last_cleanup_time = now_loop

                session = aae_facade().get_current_ist_session()

                from engine.alert_preferences import alert_preferences

                # Phase 0: Pre-Open Discovery & Directional Bias (09:05 - 09:14 IST)

                if (
                    now_ist.hour == 9
                    and 5 <= now_ist.minute <= 14
                    and not (
                        alert_preferences.is_segment_globally_disabled("FNO")
                        or alert_preferences.is_segment_globally_disabled("FNO_INDEX")
                    )
                ):
                    try:
                        self.scan_preopen_bias()

                    except Exception as e_pre:
                        logger.debug(f"[AutoAlertEngine] Pre-open bias scan error: {e_pre}")

                # Phase 1: Pure Domestic Equity & NFO Desk (09:15 - 15:30 IST)

                # Note: Index options are actively scanned every 10s by dedicated _run_index_scanner_loop.

                # In-flight trades are continuously guarded every 2s by dedicated _run_in_flight_guardian_loop.

                if session["equity_nfo"] and not (
                    alert_preferences.is_segment_globally_disabled("EQUITY")
                    and alert_preferences.is_segment_globally_disabled("FNO")
                ):
                    self.scan_equity_nfo_now()

                    # Opening Range Strike Radar (09:18 - 09:22 IST)

                    # Locks 3-min Opening Range (ORH / ORL) and broadcasts exact Breakout triggers

                    if dtime(9, 18) <= now_t <= dtime(9, 22):
                        today_date_str = aae_facade().datetime.now(IST).strftime("%Y%m%d")

                        if getattr(self, "_last_opening_range_radar_date", None) != today_date_str:
                            self.broadcast_opening_range_radar()

                            self._last_opening_range_radar_date = today_date_str

                    # ── Upgrade 3: Multi-Agent Council Arbitration (10-minute interval) ───

                    # Selects Top 2-3 Setup of the Day from all generated alerts.

                    # Stamps winners with council_rank in actionable_plan.

                    # Only runs every 10 minutes — deterministic, zero LLM tokens.

                    try:
                        from engine.council_arbitrator import (
                            run_council_arbitration,
                            should_run_arbitration,
                        )

                        if should_run_arbitration():
                            _sotd_ids = run_council_arbitration(self)

                            if _sotd_ids:
                                logger.info(
                                    f"[AutoAlertEngine] Council SOTD: {len(_sotd_ids)} winners selected "
                                    f"-> {_sotd_ids}"
                                )

                    except Exception as _arb_err:
                        logger.debug(
                            f"[AutoAlertEngine] Council arbitration error (non-fatal): {_arb_err}"
                        )

                # Phase 2: Currency Desk (15:30 - 17:00 IST strictly post-equity)

                if session["currency"] and not alert_preferences.is_segment_globally_disabled(
                    "CURRENCY"
                ):
                    try:
                        self.check_and_alert_invalidations(exchanges=["CDS"])

                        self.check_and_alert_in_flight_decay(exchanges=["CDS"])

                        self.check_and_alert_targets_and_trailing(exchanges=["CDS"])

                        self.scan_currency_now()

                    except Exception as _cds_err:
                        logger.warning(
                            f"[AutoAlertEngine] Currency desk scan error: {_cds_err}",
                            exc_info=True,
                        )

                # Phase 3: MCX Commodities Desk (09:00 - 23:30 IST continuous session)

                if session["commodity"] and not alert_preferences.is_segment_globally_disabled(
                    "COMMODITY"
                ):
                    try:
                        self.check_and_alert_invalidations(exchanges=["MCX"])

                        self.check_and_alert_in_flight_decay(exchanges=["MCX"])

                        self.check_and_alert_targets_and_trailing(exchanges=["MCX"])

                        self.scan_commodities_now()

                    except Exception as _mcx_err:
                        logger.warning(
                            f"[AutoAlertEngine] Commodity desk scan error: {_mcx_err}",
                            exc_info=True,
                        )

                # Phase 4: Automated Post-Market EOD Report (triggers at/after 15:45 IST)

                try:
                    from engine.eod_report_generator import check_and_trigger_daily_eod

                    check_and_trigger_daily_eod()

                except Exception as _eod_err:
                    logger.debug(f"[AutoAlertEngine] EOD trigger check: {_eod_err}")

                # Off-Market EOD Digest: Automatically screen Swing, Positional, and Multibaggers once post-market (15:45–23:59 IST) for the completed session.

                # Strictly runs ONCE per completed market session. Weekend/holiday hours analyze the exact same Friday data,

                # so scanning repeatedly across Saturday and Sunday produces duplicate alerts on static data.

                from market.rule_schedule import derivative_close

                _deriv_close_t = derivative_close(now_ist.date())
                is_offmarket_window = (
                    not session["equity_nfo"] and now_t >= _deriv_close_t
                ) or not session.get("is_market_open", False)

                if is_offmarket_window and not session["equity_nfo"]:
                    from market.calendar import get_latest_trading_day

                    effective_session_d = get_latest_trading_day(now_ist, exchange="NSE")

                    if callable(effective_session_d):
                        effective_session_d = effective_session_d()

                    session_slug = (
                        effective_session_d.strftime("%Y%m%d")
                        if hasattr(effective_session_d, "strftime")
                        else str(effective_session_d)[:10].replace("-", "")
                    )

                    if (
                        getattr(self, "_last_eod_digest_session", None) != session_slug
                        and getattr(self, "_last_eod_digest_date", None) != session_slug
                    ):
                        try:
                            from config.discovery_policy import get_discovery_policy

                            if get_discovery_policy().profile == "BALANCED":
                                self.scan_swing_inflections(
                                    universe="nifty_total_market", min_score=65, top_n=30
                                )
                            self.scan_index_positional_setups(use_local_cache=True)
                            self.scan_fno_stock_swing_setups(min_score=65, top_n=20)

                            self._last_eod_digest_session = session_slug

                            self._last_eod_digest_date = session_slug

                        except Exception as _pm_err:
                            logger.debug(
                                f"[AutoAlertEngine] Off-market swing scan error: {_pm_err}"
                            )

                # Pre-Market Priming & Level Preparation: Run between 08:30 and 09:14 IST

                # Primes precursor radars, computes/loads institutional daily levels (CPR, Camarilla, Classical, Weekly)

                if not session["equity_nfo"] and dtime(8, 30) <= now_t <= dtime(9, 14):
                    today_str = aae_facade().datetime.now(IST).strftime("%Y%m%d")

                    if getattr(self, "_last_premarket_scan_date", None) != today_str:
                        try:
                            from engine.daily_levels import prime_daily_levels

                            prime_daily_levels()

                            self.scan_precursor_radars()

                            self._last_premarket_scan_date = today_str

                        except Exception as _pr_err:
                            logger.debug(
                                f"[AutoAlertEngine] Pre-market radar priming error: {_pr_err}"
                            )

                    # Pre-market Call Auction Sentinel (09:08–09:14 IST)

                    # Real-time discovery of indicative opening prices, gap risk detection & SL invalidation

                    if dtime(9, 8) <= now_t <= dtime(9, 14):
                        try:
                            from engine.daily_levels import daily_levels_store

                            from market.quotes import get_quote

                            ind_instruments = [
                                ("NIFTY", "NSE:NIFTY 50"),
                                ("BANKNIFTY", "NSE:NIFTY BANK"),
                                ("FINNIFTY", "NSE:NIFTY FIN SERVICE"),
                                ("MIDCPNIFTY", "NSE:NIFTY MID SELECT"),
                                ("SENSEX", "BSE:SENSEX"),
                            ]

                            ind_quotes = get_quote([tag for _, tag in ind_instruments])

                            for s_name, i_tag in ind_instruments:
                                q_i = ind_quotes.get(i_tag)

                                if q_i and getattr(q_i, "open", 0) and q_i.open > 0:
                                    daily_levels_store.update_preopen(s_name, float(q_i.open))

                            # Execute pre-market opening gap sentinel on active swing setups

                            self.check_premarket_gap_invalidation()

                            # Pre-Market Index Strike Radar (09:10 - 09:14 IST)

                            # Dispatches ready-to-execute strikes so traders can arm watchlists before 09:15

                            if dtime(9, 10) <= now_t <= dtime(9, 14):
                                today_date_str = aae_facade().datetime.now(IST).strftime("%Y%m%d")

                                if (
                                    getattr(self, "_last_premarket_radar_date", None)
                                    != today_date_str
                                ):
                                    self.broadcast_premarket_strike_radar()

                                    self._last_premarket_radar_date = today_date_str

                        except Exception as _gap_err:
                            logger.debug(
                                f"[AutoAlertEngine] Pre-market auction sentinel error: {_gap_err}"
                            )

                # Phase 5: 24x7 Continuous Crypto Intelligence Desk (Binance Spot/Futures & Deribit Options)
                # Always preserve exit/lifecycle monitoring if active crypto exposure exists,
                # while keeping fresh crypto discovery gated to off-hours / BALANCED / explicit opt-in
                # so active Indian Equity/F&O sessions never suffer Deribit/Binance polling noise.
                if not alert_preferences.is_segment_globally_disabled("CRYPTO"):
                    with self._lock:
                        _has_active_crypto = any(
                            not a.is_invalidated
                            and not getattr(a, "is_archived", False)
                            and (getattr(a, "exchange", "") or "").upper()
                            in ("CRYPTO", "BINANCE", "DERIBIT")
                            for a in self._alerts
                        )
                    if _has_active_crypto:
                        self.check_and_alert_invalidations(exchanges=["CRYPTO"])
                        self.check_and_alert_in_flight_decay(exchanges=["CRYPTO"])
                        self.check_and_alert_targets_and_trailing(exchanges=["CRYPTO"])

                    try:
                        _pol = get_discovery_policy()
                    except Exception:
                        _pol = None
                    _crypto_discovery_allowed = (
                        os.environ.get("ENABLE_CRYPTO_STREAM", "").strip() == "1"
                        or (_pol is not None and _pol.profile == "BALANCED")
                        or (not session.get("equity_nfo") and (_pol is None or not _pol.fno_only))
                    )
                    if _crypto_discovery_allowed:
                        self.scan_crypto_now()

                # Phase 6: Practical & Optimized Positional / Multibagger Sweep

                # High-timeframe Daily & Weekly setups (Stage 2, Compounders) do NOT fluctuate

                # on minute ticks. Running every 300s 24x7 causes excessive CPU & network load on static data.

                # Optimized Cadence:

                # 1. During active equity sessions (09:15-15:30 IST): Sweep every 45 mins (2700s)

                # 2. Outside market hours / weekends: Sleep completely (run once at post-market EOD 15:45 IST or on-demand).

                if (
                    session["equity_nfo"]
                    and (now_loop - _last_multibagger_scan) >= aae_facade()._MULTIBAGGER_INTERVAL
                ):
                    try:
                        self.scan_multibagger_compounders()

                    except Exception as _mb_err:
                        logger.debug(
                            f"[AutoAlertEngine] Multibagger periodic sweep error: {_mb_err}"
                        )

                    _last_multibagger_scan = now_loop

                # Retry any alerts held by segment burst pacing cooldown once elapsed

                try:
                    self._retry_pacing_throttled_alerts()

                except Exception as _retry_err:
                    logger.debug(f"[AutoAlertEngine] Pacing retry loop error: {_retry_err}")

            except Exception as e:
                logger.warning(f"[AutoAlertEngine] Error in poll cycle: {e}", exc_info=True)

            # Dynamic Infra Throttling (Preserve Daytime Edge, Low-Power Post-15:30):

            # - Daytime (09:15-15:30 IST): Fast scan (interval, typically 15-30s).

            # - Evening (15:30-23:30 IST): Commodity/CDS low-power mode (max 45s).

            # - Night / Weekend (23:30-08:30 IST): Quiescent sleep mode (120s).

            try:
                if session.get("equity_nfo", False):
                    loop_sleep = float(interval)

                elif session.get("commodity", False) or session.get("currency", False):
                    loop_sleep = max(float(interval), 45.0)

                else:
                    loop_sleep = max(float(interval), 120.0)

            except Exception:
                loop_sleep = float(interval)

            if self._stop_event.wait(timeout=loop_sleep):
                break
