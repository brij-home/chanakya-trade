"""
engine/data_sync_scheduler.py
─────────────────────────────
Autonomous Production Data Synchronization Engine for ChanakyaTrade.

Manages periodic data freshness across all tiers:
  1. Post-Market Daily EOD Bars Sync (16:00 & 18:30 IST):
     - Delta-syncs historical daily bars for NIFTY 500, F&O universe, indices, and MCX.
     - Runs physical envelope repair and SQLite WAL checkpoint with TRUNCATE.
  2. Weekly Fundamentals & Forensics Sync (Saturday 02:00 IST):
     - Batch refreshes balance sheet metrics (PE, PB, ROE, ROCE, Debt/Equity)
       and forensic accounting models (Beneish M-Score, Altman Z, Piotroski F).
  3. Weekly Corporate & Symbol Master Refresh (Sunday 04:00 IST):
     - Synchronizes canonical exchange symbol masters and F&O contract specifications.
  4. Deep Full Re-Sync from Scratch (Monthly / On-Demand):
     - Deep recalibration: cleans split/bonus drifts, re-downloads multi-year bars,
       recomputes century compounders and inflection archetypes, and executes VACUUM.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

logger = logging.getLogger("engine.data_sync")

from config.constants import IST


class DataSyncScheduler:
    """
    Central coordinator for periodic, multi-tier data synchronization.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._task: Optional[asyncio.Task] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._running = False
        self._last_eod_sync_date: Optional[str] = None
        self._last_fundamentals_sync_date: Optional[str] = None
        self._last_master_sync_date: Optional[str] = None
        self._last_premarket_sync_date: Optional[str] = None
        self._last_token_refresh_date: Optional[str] = None
        self._last_fno_ban_sync_date: Optional[str] = None
        self._last_eod_fno_ban_sync_date: Optional[str] = None
        self._last_participant_oi_sync_date: Optional[str] = None
        self._last_udiff_sync_date: Optional[str] = None
        self._last_offpeak_fno_sync_date: Optional[str] = None
        self._last_matrix_warmup_date: Optional[str] = None
        self._last_events_sync_date: Optional[str] = None
        self._last_tick_compact_date: Optional[str] = None
        self._last_weekly_hygiene_week: Optional[str] = None
        self._last_lodr_rss_slot: Optional[str] = None
        self._last_monthly_audit_month: Optional[str] = None
        self._is_syncing = False

    def _hydrate_persisted_latches(self) -> None:
        """Hydrate last successful run dates from durable platform.db:data_sync_runs."""
        try:
            from engine.eod_quality import get_last_successful_sync_dates

            persisted = get_last_successful_sync_dates()
            mapping = (
                ("sync_daily_eod", "_last_eod_sync_date"),
                ("sync_weekly_fundamentals", "_last_fundamentals_sync_date"),
                ("sync_weekly_symbol_master", "_last_master_sync_date"),
                ("sync_premarket_levels", "_last_premarket_sync_date"),
                ("sync_broker_tokens", "_last_token_refresh_date"),
                ("sync_daily_fno_ban", "_last_fno_ban_sync_date"),
                ("sync_daily_participant_oi", "_last_participant_oi_sync_date"),
                ("sync_daily_udiff_bhavcopy", "_last_udiff_sync_date"),
                ("sync_monthly_edge_audit", "_last_monthly_audit_month"),
            )
            with self._lock:
                for job_key, attr_name in mapping:
                    val = persisted.get(job_key)
                    if not getattr(self, attr_name, None) and val:
                        if attr_name == "_last_monthly_audit_month":
                            setattr(self, attr_name, str(val)[:7])
                        else:
                            setattr(self, attr_name, val)
        except Exception as exc:
            logger.debug("[DataSync] Persisted latch hydration note: %s", exc)

    def _record_run(
        self,
        job_name: str,
        session_date: str,
        status: str,
        *,
        rows_ok: int = 0,
        rows_failed: int = 0,
        error_summary: str = "",
    ) -> None:
        try:
            from engine.eod_quality import record_sync_run

            record_sync_run(
                job_name=job_name,
                session_date=session_date,
                status=status,
                rows_ok=rows_ok,
                rows_failed=rows_failed,
                error_summary=error_summary,
            )
        except Exception as exc:
            logger.debug("[DataSync] Sync run persistence skipped for %s: %s", job_name, exc)

    def get_sync_status(self) -> Dict[str, Any]:
        """Return operational state of periodic synchronization engine (hydrated from SQLite)."""
        self._hydrate_persisted_latches()
        with self._lock:
            return {
                "running": self._running,
                "is_syncing": self._is_syncing,
                "last_eod_sync_date": self._last_eod_sync_date,
                "last_fundamentals_sync_date": self._last_fundamentals_sync_date,
                "last_master_sync_date": self._last_master_sync_date,
                "last_premarket_sync_date": self._last_premarket_sync_date,
                "last_token_refresh_date": self._last_token_refresh_date,
                "last_fno_ban_sync_date": self._last_fno_ban_sync_date,
                "last_eod_fno_ban_sync_date": self._last_eod_fno_ban_sync_date,
                "last_participant_oi_sync_date": self._last_participant_oi_sync_date,
                "last_udiff_sync_date": self._last_udiff_sync_date,
                "last_matrix_warmup_date": self._last_matrix_warmup_date,
                "last_events_sync_date": self._last_events_sync_date,
                "last_tick_compact_date": self._last_tick_compact_date,
                "last_lodr_rss_slot": self._last_lodr_rss_slot,
                "last_monthly_audit_month": self._last_monthly_audit_month,
            }

    # ── 0a. Morning Broker Daily Token & TOTP Refresh ───────────────

    def sync_broker_tokens(self, force: bool = False) -> Dict[str, Any]:
        """
        Morning Broker Token Refresh Engine (06:15 - 07:30 IST):
        Refreshes Fyers and Shoonya OAuth tokens headlessly via TOTP + PIN.
        Eliminates daily morning manual login interruptions for institutional autonomy.
        """
        from market.calendar import is_trading_day
        import os

        now_ist = datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")

        if not force:
            if not is_trading_day(now_ist.date(), exchange="NSE"):
                return {"status": "SKIPPED", "reason": f"{today_str} is not an NSE trading day"}

        refreshed = []
        errors = []

        # 1. Fyers Headless TOTP Refresh
        try:
            if os.environ.get("FYERS_FY_ID") and os.environ.get("FYERS_TOTP_SECRET"):
                from brokers.fyers import FyersAPI

                b = FyersAPI()
                if not b.is_authenticated() or force:
                    b.complete_login()
                    refreshed.append("fyers")
                else:
                    refreshed.append("fyers (valid)")
        except Exception as e_f:
            logger.warning(f"[DataSync] Fyers automated token refresh failed: {e_f}")
            errors.append(f"fyers: {e_f}")

        # 2. Shoonya Headless TOTP Refresh (disabled unless explicitly opted in via ENABLE_SHOONYA=1)
        if os.environ.get("ENABLE_SHOONYA") == "1":
            try:
                if os.environ.get("SHOONYA_USER") and os.environ.get("SHOONYA_TOTP_SECRET"):
                    from brokers.shoonya import ShoonyaAPI

                    s = ShoonyaAPI()
                    if not s.is_authenticated() or force:
                        s.login()
                        refreshed.append("shoonya")
                    else:
                        refreshed.append("shoonya (valid)")
            except Exception as e_s:
                logger.warning(f"[DataSync] Shoonya automated token refresh failed: {e_s}")
                errors.append(f"shoonya: {e_s}")

        # 3. Flattrade Headless TOTP Refresh (hot standby auto-recovery across daily date rollover)
        try:
            from brokers.flattrade import FlattradeAPI
            from config.credentials import get_credential

            ft_uid = (
                get_credential("FLATTRADE_USER_ID", secret=False, required=False)
                or os.environ.get("FLATTRADE_USER_ID", "")
            ).strip()
            ft_totp = (
                get_credential("FLATTRADE_TOTP_SECRET", secret=True, required=False)
                or os.environ.get("FLATTRADE_TOTP_SECRET", "")
            ).strip()
            if ft_uid and ft_totp:
                ft = FlattradeAPI()
                if not ft.is_authenticated(headless_retry=False) or force:
                    ft.complete_login()
                    refreshed.append("flattrade")
                else:
                    refreshed.append("flattrade (valid)")
        except Exception as e_ft:
            logger.warning(f"[DataSync] Flattrade automated token refresh failed: {e_ft}")
            errors.append(f"flattrade: {e_ft}")

        # 4. Re-verify global broker session mappings
        try:
            from brokers.session import _try_auto_restore_sessions

            _try_auto_restore_sessions()
        except Exception as e_sess:
            logger.debug(f"[DataSync] Auto-restore session note: {e_sess}")

        with self._lock:
            self._last_token_refresh_date = today_str
        status_tok = "SUCCESS" if not errors else "PARTIAL"
        self._record_run(
            "sync_broker_tokens",
            today_str,
            status_tok,
            rows_ok=len(refreshed),
            rows_failed=len(errors),
            error_summary="; ".join(errors),
        )

        return {
            "status": status_tok,
            "refreshed_brokers": refreshed,
            "errors": errors,
            "session_date": today_str,
        }

    # ── 0. Pre-Market Daily Levels Priming ───────────────────────────

    def sync_premarket_levels(
        self, force: bool = False, session_date: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Pre-market Priming Engine (08:30 - 09:12 IST):
        Pre-computes and primes DailyLevels (CPR, Camarilla, Classic Pivots, ATR-14,
        Straddle Bounds) for benchmark indices and the full F&O universe.
        Ensures sub-millisecond retrieval (<0.01ms) the millisecond the 09:15 opening bell rings.
        """
        from analysis.universe import THEMATIC_PRESETS
        from config.discovery_policy import get_discovery_policy
        from engine.daily_levels import get_daily_levels_store
        from market.calendar import is_trading_day

        now_ist = datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")
        target_session = session_date or today_str

        if not force:
            if not is_trading_day(now_ist.date(), exchange="NSE"):
                return {"status": "SKIPPED", "reason": f"{today_str} is not an NSE trading day"}

        policy = get_discovery_policy()
        indices = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"]
        fno_list = (
            THEMATIC_PRESETS.get("fno_universe", {}).get("symbols", [])
            if (not policy.index_gg4_desk and policy.allows("FNO_STOCK"))
            else []
        )
        all_targets = indices + [s for s in fno_list if s not in indices]
        logger.info(
            f"[DataSync] Starting pre-market DailyLevels priming ({len(all_targets)} instruments, profile={policy.profile}) for session {target_session}..."
        )
        store = get_daily_levels_store()

        primed = store.prime_universe(symbols=all_targets, session_date=target_session)
        self._last_premarket_sync_date = target_session
        self._record_run(
            "sync_premarket_levels",
            target_session,
            "COMPLETED",
            rows_ok=len(primed),
            rows_failed=max(0, len(all_targets) - len(primed)),
        )
        logger.info(
            f"[DataSync] Pre-market priming complete: {len(primed)} instruments cached in L1 RAM and disk for session {target_session}."
        )
        return {
            "status": "COMPLETED",
            "primed_count": len(primed),
            "session_date": target_session,
            "indices_count": len(indices),
            "fno_count": len(fno_list),
        }

    def sync_daily_fno_ban(self, force: bool = False) -> Dict[str, Any]:
        """Synchronize daily NSE F&O Ban Period securities from official exchange circular/CSV."""
        from market.calendar import is_trading_day
        from market.fno_ban import fetch_and_record_nse_fno_ban, fetch_and_record_nse_mwpl_limits

        now_ist = datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")

        if not force and not is_trading_day(now_ist.date(), exchange="NSE"):
            return {"status": "SKIPPED", "reason": f"{today_str} is not an NSE trading day"}

        snap = fetch_and_record_nse_fno_ban()
        mwpl_snap = fetch_and_record_nse_mwpl_limits(ref_date=now_ist)
        ncl_margin_count = 0
        try:
            from market.ncl_exposure_margin import fetch_and_record_ncl_exposure_margin

            em_snap = fetch_and_record_ncl_exposure_margin()
            if em_snap is not None:
                ncl_margin_count = len(em_snap.symbols)
        except Exception as exc_em:
            logger.debug("[DataSync] NCL exposure margin refresh skipped: %s", exc_em)
        active_snap = mwpl_snap or snap
        if active_snap is None:
            return {"status": "UNAVAILABLE", "session_date": today_str}

        with self._lock:
            self._last_fno_ban_sync_date = today_str
        self._record_run(
            "sync_daily_fno_ban",
            active_snap.as_of_date or today_str,
            "SUCCESS",
            rows_ok=len(getattr(active_snap, "mwpl_limits", {}) or {}),
        )
        return {
            "status": "SUCCESS",
            "session_date": active_snap.as_of_date,
            "banned_count": len(active_snap.banned_symbols),
            "banned_symbols": list(active_snap.banned_symbols),
            "mwpl_limits_count": len(getattr(active_snap, "mwpl_limits", {}) or {}),
            "ncl_exposure_margin_15pct_count": ncl_margin_count,
        }

    def sync_daily_participant_oi(self, force: bool = False) -> Dict[str, Any]:
        """Synchronize EOD NSE Participant-wise Open Interest (FII/DII/Pro/Client)."""
        from market.calendar import is_trading_day
        from market.participant_oi import get_latest_participant_oi

        now_ist = datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")

        if not force and not is_trading_day(now_ist.date(), exchange="NSE"):
            return {"status": "SKIPPED", "reason": f"{today_str} is not an NSE trading day"}

        summary = get_latest_participant_oi(force_refresh=True)
        if getattr(summary, "status", "UNAVAILABLE") == "UNAVAILABLE":
            return {"status": "UNAVAILABLE", "session_date": today_str}

        active_as_of = str(getattr(summary, "as_of_date", "") or today_str)[:10]
        with self._lock:
            self._last_participant_oi_sync_date = active_as_of
        self._record_run(
            "sync_daily_participant_oi",
            active_as_of,
            "SUCCESS",
            rows_ok=1,
        )
        return {
            "status": "SUCCESS",
            "as_of_date": active_as_of,
            "provenance": getattr(summary, "provenance", "LIVE_NSE"),
            "market_bias": getattr(summary, "market_bias", "NEUTRAL"),
        }

    def sync_daily_udiff_bhavcopy(
        self, force: bool = False, *, lookback_trading_days: int = 5
    ) -> Dict[str, Any]:
        """Synchronize official free NSE/BSE UDiFF CM & FO bhavcopies with gap self-heal."""
        from data.exchange_udiff_sync import ExchangeUDiFFSync
        from market.calendar import is_trading_day

        now_ist = datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")
        if not force and not is_trading_day(now_ist.date(), exchange="NSE"):
            return {"status": "SKIPPED", "reason": f"{today_str} is not an NSE trading day"}

        try:
            syncer = ExchangeUDiFFSync()
            res = syncer.sync_all(today_str)
            ok_count = sum(1 for v in (res or {}).values() if getattr(v, "status", "") == "OK")
            gap_res = syncer.sync_missing_recent_dates(
                lookback_trading_days=lookback_trading_days,
                as_of=now_ist.date(),
            )
            gap_ok = sum(
                1
                for day_map in (gap_res or {}).values()
                for v in day_map.values()
                if getattr(v, "status", "") == "OK"
            )
            out_status = (
                "SUCCESS"
                if ok_count == len(res or {}) and ok_count > 0
                else ("PARTIAL" if (ok_count + gap_ok) > 0 else "UNAVAILABLE")
            )
            # Only latch today in RAM when ALL segments succeeded; PARTIAL must retry in-process.
            if out_status == "SUCCESS":
                with self._lock:
                    self._last_udiff_sync_date = today_str
            reconcile_dates = sorted(
                {
                    today_str,
                    *(
                        str(d_k)[:10]
                        for d_k, dm in (gap_res or {}).items()
                        if any(getattr(v, "status", "") == "OK" for v in (dm or {}).values())
                    ),
                }
            )
            reconcile_res: Dict[str, Any] = {}
            if ok_count > 0 or gap_ok > 0:
                try:
                    from engine.eod_quality import reconcile_eod_with_udiff_cm

                    reconcile_res = reconcile_eod_with_udiff_cm(trade_dates=reconcile_dates)
                except Exception as exc_rec:
                    logger.debug("[DataSync] UDiFF->EOD reconciliation note: %s", exc_rec)
                try:
                    from market.pit_universe import build_pit_membership_from_udiff_fo

                    pit_res = build_pit_membership_from_udiff_fo(persist=True)
                    logger.debug(
                        "[DataSync] PIT F&O membership refreshed: %s", pit_res.get("status")
                    )
                except Exception as exc_pit:
                    logger.debug("[DataSync] PIT F&O membership refresh note: %s", exc_pit)
            total_rows = sum(int(getattr(v, "rows_written", 0) or 0) for v in (res or {}).values())
            seg_failures = []
            for seg_key, seg_res in (res or {}).items():
                seg_status = getattr(seg_res, "status", "UNKNOWN")
                if seg_status != "OK":
                    seg_errs = getattr(seg_res, "errors", None) or []
                    err_txt = str(seg_errs[0])[:100] if seg_errs else seg_status
                    seg_failures.append(f"{seg_key}:{seg_status}({err_txt})")
            err_summary = "; ".join(seg_failures)[:360] if seg_failures else ""
            self._record_run(
                "sync_daily_udiff_bhavcopy",
                today_str,
                out_status,
                rows_ok=total_rows,
                rows_failed=max(0, len(res or {}) - ok_count),
                error_summary=err_summary,
            )
            return {
                "status": out_status,
                "session_date": today_str,
                "segments_ok": ok_count,
                "segments_total": len(res or {}),
                "gap_segments_healed": gap_ok,
                "total_rows": total_rows,
                "eod_reconcile": reconcile_res,
            }
        except Exception as exc:
            logger.warning(f"[DataSync] UDiFF bhavcopy sync failed: {exc}")
            return {"status": "ERROR", "session_date": today_str, "error": str(exc)[:180]}

    # ── 1. Daily EOD Bar Sync ────────────────────────────────────────

    def sync_daily_eod(self, force: bool = False, universe: str = "NIFTY500") -> Dict[str, Any]:
        """
        Execute post-market EOD synchronization across monitored universes.
        """
        from engine.eod_store import repair_eod_store_anomalies, sync_universe_eod
        from market.calendar import is_trading_day

        now_ist = datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")

        if not force:
            from market.rule_schedule import derivative_close as _sched_deriv_close

            if not is_trading_day(now_ist.date(), exchange="NSE"):
                return {"status": "SKIPPED", "reason": f"{today_str} is not an NSE trading day"}
            _eod_cutoff = _sched_deriv_close(now_ist.date())
            if now_ist.time() < _eod_cutoff:
                return {
                    "status": "SKIPPED",
                    "reason": f"Market is still active (EOD sync runs post {_eod_cutoff.strftime('%H:%M')} IST)",
                }

        logger.info(f"[DataSync] Starting post-market EOD sync for universe '{universe}'...")
        with self._lock:
            self._is_syncing = True

        try:
            # 1. Resolve symbols from universe (always include canonical 10y benchmark indices & INDIAVIX)
            symbols = list(self._resolve_universe_symbols(universe) or [])
            if not symbols:
                symbols = [
                    "NIFTY",
                    "BANKNIFTY",
                    "FINNIFTY",
                    "MIDCPNIFTY",
                    "SENSEX",
                    "BANKEX",
                    "INDIAVIX",
                    "RELIANCE",
                    "TCS",
                    "HDFCBANK",
                    "INFY",
                    "ICICIBANK",
                ]
            else:
                for _must in (
                    "NIFTY",
                    "BANKNIFTY",
                    "FINNIFTY",
                    "MIDCPNIFTY",
                    "SENSEX",
                    "BANKEX",
                    "INDIAVIX",
                ):
                    if _must not in symbols:
                        symbols.append(_must)

            # 2. Primary cash-equity EOD source: official NSE udiff_cm Parquet (0 REST calls, unadjusted + delivery%)
            udiff_primary: Dict[str, Any] = {}
            try:
                from engine.eod_quality import reconcile_eod_with_udiff_cm

                udiff_primary = reconcile_eod_with_udiff_cm(trade_dates=[today_str])
            except Exception as exc_up:
                logger.debug(f"[DataSync] udiff_cm primary reconcile skipped: {exc_up}")

            # 3. Delta-sync remaining stale symbols (indices, INDIAVIX, new/renamed listings, fallback)
            res = sync_universe_eod(symbols, force=force, exchange="NSE")

            # 4. Sanity envelope audit
            repair_res = repair_eod_store_anomalies()

            # 4b. Refresh read-only post-close alpha snapshots (0 extra REST calls)
            try:
                from alpha.post_close_bundle import refresh_post_close_alpha_snapshots

                refresh_post_close_alpha_snapshots()
            except Exception as exc_alpha:
                logger.warning(f"[DataSync] Post-close alpha snapshot refresh skipped: {exc_alpha}")

            # 4. Truncate checkpoint WAL
            self._checkpoint_wal()

            # 5. Post-market columnar warehouse compaction & retention enforcement
            tick_compacted = 0
            tick_purged = 0
            try:
                from engine.tick_warehouse import get_tick_warehouse

                wh = get_tick_warehouse()
                tick_purged = wh.purge_expired_partitions()
                tick_compacted = wh.compact_all_partitions()
            except Exception as e_tw:
                logger.debug(f"[DataSync] Tick warehouse post-market compaction note: {e_tw}")

            with self._lock:
                self._last_eod_sync_date = today_str
            self._record_run(
                "sync_daily_eod",
                today_str,
                "SUCCESS",
                rows_ok=int(res.get("synced_count", 0) or 0),
                rows_failed=int(res.get("failed_count", 0) or 0),
            )

            logger.info(
                f"[DataSync] EOD sync completed for {len(symbols)} symbols. "
                f"Synced: {res.get('synced_count', 0)}, Failed: {res.get('failed_count', 0)}, "
                f"Tick segments compacted: {tick_compacted}, expired partitions purged: {tick_purged}."
            )
            return {
                "status": "SUCCESS",
                "timestamp": now_ist.isoformat(),
                "universe": universe,
                "symbols_count": len(symbols),
                "sync_result": res,
                "udiff_primary": udiff_primary,
                "envelope_repairs": repair_res,
                "tick_compacted": tick_compacted,
                "tick_purged": tick_purged,
            }
        except Exception as e:
            logger.error(f"[DataSync] EOD sync failure: {e}", exc_info=True)
            return {"status": "ERROR", "error": str(e)}
        finally:
            with self._lock:
                self._is_syncing = False
            gc.collect()

    # ── 1b. Off-Peak Fyers Prime Intraday / Seconds / Expired Backfill ──

    def sync_offpeak_fno_prime_backfill(
        self,
        symbols: Optional[List[str]] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Run off-peak Fyers Prime 5m intraday + 30S seconds + expired F&O backfill."""
        from engine.historical_warehouse import HistoricalWarehouse
        from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker

        now_ist = datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")
        if not force and get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_HISTORICAL):
            return {"status": "SKIPPED", "reason": "DATA_HISTORICAL circuit open"}

        targets = list(symbols or ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"])
        core_four = ["NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY"]
        try:
            wh = HistoricalWarehouse()
            intraday_counts = wh.sync_universe(
                targets,
                exchange=None,
                interval="5minute",
                days=10,
                max_workers=2,
            )
            prime_extra = wh.capture_offpeak_seconds_and_expired(
                symbols=core_four,
                seconds_interval="30S",
                expired_underlyings=core_four,
            )
            with self._lock:
                self._last_offpeak_fno_sync_date = today_str
            return {
                "status": "SUCCESS",
                "timestamp": now_ist.isoformat(),
                "intraday_counts": intraday_counts,
                "prime_extra": prime_extra,
            }
        except Exception as exc:
            logger.debug(f"[DataSync] Off-peak Fyers Prime backfill note: {exc}")
            return {"status": "ERROR", "error": str(exc)}

    def warm_market_matrix_from_warehouse(
        self,
        symbols: Optional[List[str]] = None,
        days: int = 3,
        interval: str = "5minute",
        force: bool = False,
    ) -> Dict[str, Any]:
        """Pre-warm MarketMatrix RAM candle buffers from local Parquet warehouse (0 REST calls)."""
        from engine.historical_warehouse import HistoricalWarehouse
        from engine.market_matrix import get_market_matrix

        now_ist = datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")
        with self._lock:
            if not force and self._last_matrix_warmup_date == today_str:
                return {"status": "SKIPPED", "reason": "already_warmed_today"}

        wh = HistoricalWarehouse()
        matrix = get_market_matrix()
        tf_key = wh._interval_key(interval)
        tf_folder = wh.base_dir / tf_key

        targets: List[str] = []
        if symbols:
            targets = [str(s) for s in symbols if s]
        else:
            seen: set[str] = set()
            for base_sym in ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"]:
                if base_sym not in seen:
                    seen.add(base_sym)
                    targets.append(base_sym)
            try:
                for sym in self._resolve_universe_symbols("NIFTY_FNO") or []:
                    if sym not in seen:
                        seen.add(sym)
                        targets.append(sym)
            except Exception as _u_err:
                logger.debug(f"[DataSync] Matrix warmup universe resolve note: {_u_err}")
            if tf_folder.exists():
                for child in sorted(tf_folder.iterdir()):
                    sym_name = child.stem if child.is_file() else child.name
                    if sym_name and sym_name not in seen and len(targets) < 300:
                        seen.add(sym_name)
                        targets.append(sym_name)

        seeded_symbols = 0
        seeded_bars = 0
        for sym in targets:
            try:
                df = wh.load_bars(sym, interval=interval, days=max(1, int(days)))
                if df is not None and not df.empty:
                    added = matrix.seed_historical_candles(sym, tf_key, df)
                    if added > 0:
                        seeded_symbols += 1
                        seeded_bars += added
            except Exception as _seed_err:
                logger.debug(f"[DataSync] Matrix warmup skip {sym}: {_seed_err}")

        with self._lock:
            self._last_matrix_warmup_date = today_str
        rehydrate_res: dict[str, Any] = {}
        try:
            from engine.session_rehydrator import ensure_session_rehydrated

            rehydrate_res = ensure_session_rehydrated(
                now_dt=now_ist,
                allow_rest_gap_fill=True,
                force=force,
            )
        except Exception as _rehyd_err:
            logger.debug(f"[DataSync] Session rehydration note: {_rehyd_err}")
        logger.info(
            f"[DataSync] Pre-open Parquet -> MarketMatrix warmup: {seeded_symbols} symbols, "
            f"{seeded_bars} {tf_key} bars loaded (0 REST calls)."
        )
        return {
            "status": "SUCCESS",
            "timestamp": now_ist.isoformat(),
            "interval": tf_key,
            "seeded_symbols": seeded_symbols,
            "seeded_bars": seeded_bars,
            "rehydration": rehydrate_res,
        }

    def sync_daily_event_calendar(self, force: bool = False) -> Dict[str, Any]:
        """Pre-warm earnings & RBI event calendars into disk + SingleFlightCache (once per day)."""
        now_ist = datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")
        with self._lock:
            if not force and self._last_events_sync_date == today_str:
                return {"status": "SKIPPED", "reason": "already_synced_today"}

        from market.events import get_earnings_calendar, get_rbi_calendar

        earnings_cnt = 0
        rbi_cnt = 0
        try:
            earnings_cnt = len(get_earnings_calendar(days=21) or [])
        except Exception as _e_ec:
            logger.debug(f"[DataSync] Event calendar earnings warmup note: {_e_ec}")
        try:
            rbi_cnt = len(get_rbi_calendar() or [])
        except Exception as _e_rc:
            logger.debug(f"[DataSync] Event calendar RBI warmup note: {_e_rc}")

        with self._lock:
            self._last_events_sync_date = today_str
        return {
            "status": "SUCCESS",
            "timestamp": now_ist.isoformat(),
            "earnings_count": earnings_cnt,
            "rbi_count": rbi_cnt,
        }

    # ── 2. Weekly Fundamentals & Forensics ───────────────────────────

    def sync_weekly_fundamentals(self, limit: int = 500, force: bool = False) -> Dict[str, Any]:
        """
        Batch synchronizes balance sheet fundamentals and forensic accounting models.
        """
        from analysis.forensic import audit_company_forensics
        from analysis.fundamental import get_fundamental_snapshot
        from engine.eod_store import save_forensics_batch, save_fundamentals_batch

        now_ist = datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")

        logger.info(f"[DataSync] Starting weekly fundamentals & forensics sync (limit={limit})...")
        with self._lock:
            self._is_syncing = True

        try:
            symbols = self._resolve_universe_symbols("NIFTY500")[:limit]
            funds_dict: Dict[str, Dict[str, Any]] = {}
            forensics_dict: Dict[str, Dict[str, Any]] = {}

            for sym in symbols:
                try:
                    snap = get_fundamental_snapshot(sym)
                    if snap:
                        funds_dict[sym] = snap
                except Exception as e_f:
                    logger.debug(f"[DataSync] Fundamental fetch error for {sym}: {e_f}")

                try:
                    audit = audit_company_forensics(sym)
                    if audit:
                        forensics_dict[sym] = audit.as_dict()
                except Exception as e_aud:
                    logger.debug(f"[DataSync] Forensic fetch error for {sym}: {e_aud}")

            saved_funds = save_fundamentals_batch(funds_dict)
            saved_forensics = save_forensics_batch(forensics_dict)

            self._checkpoint_wal()
            with self._lock:
                self._last_fundamentals_sync_date = today_str
            self._record_run(
                "sync_weekly_fundamentals",
                today_str,
                "SUCCESS",
                rows_ok=int(saved_funds or 0) + int(saved_forensics or 0),
            )

            return {
                "status": "SUCCESS",
                "timestamp": now_ist.isoformat(),
                "fundamentals_saved": saved_funds,
                "forensics_saved": saved_forensics,
            }
        except Exception as e:
            logger.error(f"[DataSync] Fundamentals sync failure: {e}", exc_info=True)
            return {"status": "ERROR", "error": str(e)}
        finally:
            with self._lock:
                self._is_syncing = False
            gc.collect()

    # ── 3. Weekly Symbol Master Sync ─────────────────────────────────

    def sync_weekly_symbol_master(self, force: bool = False) -> Dict[str, Any]:
        """
        Downloads and verifies fresh symbol masters for NSE and BSE.
        """
        from market.symbol_master import _cache_path, load_master

        now_ist = datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")

        logger.info("[DataSync] Starting weekly symbol master sync...")
        results = {}
        for market in ("NSE_CM", "NSE_FO", "BSE_CM", "BSE_FO"):
            try:
                master_data = load_master(market, force=force, offline_fallback=not force)
                results[market] = {
                    "status": "SUCCESS",
                    "count": len(master_data or {}),
                    "path": str(_cache_path(market)),
                }
            except Exception as e:
                results[market] = {"status": "ERROR", "error": str(e)}

        with self._lock:
            self._last_master_sync_date = today_str
        ok_m = sum(1 for v in results.values() if v.get("status") == "SUCCESS")
        err_m = len(results) - ok_m
        self._record_run(
            "sync_weekly_symbol_master",
            today_str,
            "SUCCESS" if err_m == 0 else "PARTIAL",
            rows_ok=ok_m,
            rows_failed=err_m,
        )

        return {
            "status": "SUCCESS",
            "timestamp": now_ist.isoformat(),
            "results": results,
        }

    # ── 4. Deep Full Re-Sync from Scratch ────────────────────────────

    def sync_weekly_hygiene(self, *, force: bool = False) -> Dict[str, Any]:
        """Weekly off-market maintenance sweep: compact lake/bars, reap locks, audit quality & integrity."""
        now_ist = datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")
        iso = now_ist.isocalendar()
        week_key = f"{iso.year}-W{iso.week:02d}"
        with self._lock:
            if not force and self._last_weekly_hygiene_week == week_key:
                return {"status": "SKIPPED", "reason": "already_ran_this_week", "week": week_key}

        t_res: Dict[str, Any] = {"week": week_key, "session_date": today_str}
        errors: list[str] = []
        try:
            from engine.historical_warehouse import HistoricalWarehouse

            t_res["historical_segments_compacted"] = HistoricalWarehouse().compact_all()
        except Exception as exc_hw:
            errors.append(f"hist_compact:{exc_hw}")
        try:
            from scripts.compact_lake import compact_lake_recursive, reap_stale_warehouse_locks

            t_res["lake_compact"] = compact_lake_recursive(execute=True, min_files=2)
            t_res["locks_reaped"] = reap_stale_warehouse_locks(execute=True)
        except Exception as exc_cl:
            errors.append(f"lake_compact:{exc_cl}")
        try:
            from engine.eod_quality import audit_eod_quality

            t_res["eod_quality_status"] = audit_eod_quality().get("status")
        except Exception as exc_eq:
            errors.append(f"eod_quality:{exc_eq}")
        try:
            from engine.foundation_integrity import run_foundation_integrity_audit

            fi = run_foundation_integrity_audit()
            t_res["foundation_verdict"] = fi.get("verdict")
            t_res["foundation_issue_counts"] = fi.get("issue_counts")
        except Exception as exc_fi:
            errors.append(f"foundation_integrity:{exc_fi}")
        try:
            from engine.truth_cadence_jobs import run_weekly_truth_digest

            wd = run_weekly_truth_digest(now_dt=now_ist, dispatch_telegram=True)
            t_res["weekly_truth_digest_status"] = wd.get("status")
        except Exception as exc_wd:
            errors.append(f"weekly_truth_digest:{exc_wd}")

        status = "SUCCESS" if not errors else "PARTIAL"
        with self._lock:
            if status == "SUCCESS":
                self._last_weekly_hygiene_week = week_key
        self._record_run(
            "sync_weekly_hygiene",
            today_str,
            status,
            rows_ok=int(t_res.get("historical_segments_compacted") or 0),
            rows_failed=len(errors),
            error_summary="; ".join(errors),
        )
        t_res["status"] = status
        t_res["errors"] = errors
        return t_res

    def sync_monthly_edge_audit(self, *, force: bool = False) -> Dict[str, Any]:
        """Monthly (EOM) local-only PIT membership rebuild + causal edge benchmark audit."""
        now_ist = datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")
        month_key = now_ist.strftime("%Y-%m")
        with self._lock:
            if not force and self._last_monthly_audit_month == month_key:
                return {"status": "SKIPPED", "reason": "already_ran_this_month", "month": month_key}
        try:
            from engine.truth_cadence_jobs import run_monthly_edge_audit

            res = run_monthly_edge_audit(now_dt=now_ist)
            with self._lock:
                self._last_monthly_audit_month = month_key
            self._record_run(
                "sync_monthly_edge_audit",
                today_str,
                "SUCCESS",
                rows_ok=int((res.get("pit_membership_rebuild") or {}).get("symbols_count") or 0),
            )
            return res
        except Exception as exc:
            logger.warning(f"[DataSync] Monthly edge audit failed: {exc}")
            self._record_run(
                "sync_monthly_edge_audit",
                today_str,
                "ERROR",
                error_summary=str(exc)[:180],
            )
            return {"status": "ERROR", "month": month_key, "error": str(exc)[:180]}

    def run_full_system_resync(self, universe: str = "NIFTY500") -> Dict[str, Any]:
        """
        Deep institutional recalibration:
        1. Force re-downloads 2 years of clean EOD bars to eliminate split/bonus drifts.
        2. Recalculates all Century Compounders & Inflection candidates.
        3. Vacuums SQLite databases to reclaim disk space.
        """
        from engine.eod_store import clear_l1_caches, repair_eod_store_anomalies, sync_universe_eod

        now_ist = datetime.now(IST)
        logger.info(f"[DataSync] Starting DEEP FULL RE-SYNC from scratch for '{universe}'...")
        with self._lock:
            self._is_syncing = True

        try:
            # 1. Flush in-memory L1 caches
            clear_l1_caches()

            # 2. Re-download clean bars with force=True
            symbols = self._resolve_universe_symbols(universe)
            eod_res = sync_universe_eod(symbols, force=True, exchange="NSE")

            # 3. Re-verify envelope sanity
            repair_res = repair_eod_store_anomalies()

            # 4. Checkpoint WAL and VACUUM
            self._checkpoint_wal(vacuum=True)

            return {
                "status": "SUCCESS",
                "timestamp": now_ist.isoformat(),
                "universe": universe,
                "eod_result": eod_res,
                "repair_result": repair_res,
            }
        except Exception as e:
            logger.error(f"[DataSync] Deep full re-sync failed: {e}", exc_info=True)
            return {"status": "ERROR", "error": str(e)}
        finally:
            with self._lock:
                self._is_syncing = False
            gc.collect()

    # ── Background Daemon Scheduler ──────────────────────────────────

    async def _check_cadence(self) -> None:
        """Evaluate cadence triggers based on current time and session state."""
        import time as _time

        _cad_t0 = _time.monotonic()
        try:
            await self._check_cadence_inner()
        finally:
            try:
                from engine.observability import get_registry

                _elapsed_ms = (_time.monotonic() - _cad_t0) * 1000.0
                get_registry().record_queue_sample(
                    "data_sync_scheduler",
                    depth=0,
                    oldest_age_ms=_elapsed_ms,
                    capacity=1,
                    warn_age_ms=120_000.0,
                )
            except Exception as exc_obs:
                logger.debug("[DataSync] Queue telemetry emit skipped: %s", exc_obs)

    async def _check_cadence_inner(self) -> None:
        """Inner cadence evaluation wrapped with real RED queue-age timing."""
        now_ist = datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")

        # Check -1: Daily Morning Broker Token Refresh (post-06:35 IST after Fyers 06:30 reset)
        if ((now_ist.hour == 6 and now_ist.minute >= 35) or now_ist.hour == 7) and (
            now_ist.weekday() < 5 and self._last_token_refresh_date != today_str
        ):
            await asyncio.to_thread(self.sync_broker_tokens)

        # Check -0.5: Pre-open Fyers Prime auth watchdog (06:35-09:14 IST, Telegram alert once at >=08:45 IST)
        if now_ist.weekday() < 5 and (
            (now_ist.hour == 6 and now_ist.minute >= 35)
            or now_ist.hour in (7, 8)
            or (now_ist.hour == 9 and now_ist.minute < 15)
        ):
            try:
                from engine.fyers_preopen_watchdog import check_preopen_fyers_auth

                await asyncio.to_thread(check_preopen_fyers_auth, now_dt=now_ist)
            except Exception as exc_pw:
                logger.debug(f"[DataSync] Pre-open Fyers auth watchdog note: {exc_pw}")

        # Check 0: Pre-Market Priming & Trading Hours Level Integrity (Weekdays)
        # If pre-market (08:30+) or active trading hours (up to derivative_close), ensure today's levels & F&O ban list are fresh
        from market.rule_schedule import derivative_close

        _deriv_close = derivative_close(now_ist.date())
        if now_ist.weekday() < 5 and (now_ist.hour >= 8 and now_ist.time() <= _deriv_close):
            # Pre-open Parquet -> MarketMatrix warmup (08:45+ IST or cold intraday restart, 0 REST)
            if (
                now_ist.hour > 8 or now_ist.minute >= 45
            ) and self._last_matrix_warmup_date != today_str:
                await asyncio.to_thread(self.warm_market_matrix_from_warehouse)
            if (
                now_ist.hour == 8
                and now_ist.minute >= 45
                and self._last_master_sync_date != today_str
            ):
                await asyncio.to_thread(self.sync_weekly_symbol_master, False)
            if self._last_fno_ban_sync_date != today_str:
                await asyncio.to_thread(self.sync_daily_fno_ban)
            if self._last_events_sync_date != today_str:
                await asyncio.to_thread(self.sync_daily_event_calendar)
            if self._last_premarket_sync_date != today_str:
                from config.discovery_policy import get_discovery_policy
                from engine.daily_levels import get_daily_levels_store

                _dl_policy = get_discovery_policy()
                _premarket_min = 4 if _dl_policy.index_gg4_desk else 200
                store = get_daily_levels_store()
                cached_count = len(store.get_all_for_today(today_str))
                if cached_count < _premarket_min:
                    logger.info(
                        f"[DataSync] Session level check: {cached_count} levels cached; priming universe (profile={_dl_policy.profile}) for {today_str}..."
                    )
                    await asyncio.to_thread(self.sync_premarket_levels)
                else:
                    self._last_premarket_sync_date = today_str
                    logger.debug(
                        f"[DataSync] Pre-market levels verified on disk/RAM ({cached_count} symbols for {today_str})."
                    )
            else:
                from config.discovery_policy import get_discovery_policy
                from engine.daily_levels import get_daily_levels_store

                _dl_policy = get_discovery_policy()
                _integrity_min = 4 if _dl_policy.index_gg4_desk else 10
                store = get_daily_levels_store()
                cached_count = len(store.get_all_for_today(today_str))
                if cached_count < _integrity_min:
                    logger.warning(
                        f"[DataSync] DailyLevels store under-populated ({cached_count} < {_integrity_min} for {today_str}); re-priming universe..."
                    )
                    await asyncio.to_thread(self.sync_premarket_levels)

            # Active-session index option-chain snapshot archival (builds real L2/IV replay lake)
            if now_ist.time().hour >= 9 and (
                now_ist.time().hour > 9 or now_ist.time().minute >= 15
            ):
                try:
                    from engine.option_chain_archiver import archive_active_index_option_chains

                    await asyncio.to_thread(archive_active_index_option_chains)
                except Exception as exc_oc:
                    logger.debug(f"[DataSync] Option-chain archive sweep skipped: {exc_oc}")

            # Event-driven 60s expiry-day distortion monitor (zero REST / WS-only, 14:55-15:30 IST)
            try:
                from engine.expiry_distortion_shield import (
                    is_high_res_expiry_monitor_window,
                    poll_active_expiry_distortion_monitor,
                )

                _exp_active, _exp_idxs = is_high_res_expiry_monitor_window(now_ist)
                if _exp_active:
                    res_ed = await asyncio.to_thread(
                        poll_active_expiry_distortion_monitor, as_of_dt=now_ist
                    )
                    for _idx, _asmt in ((res_ed or {}).get("assessments") or {}).items():
                        if _asmt.get("risk_level") in ("ELEVATED_WATCH", "DISTORTION_VETO"):
                            logger.warning(
                                "[DataSync] ExpiryDistortion %s=%s (%s)",
                                _idx,
                                _asmt.get("risk_level"),
                                ",".join(_asmt.get("signals_triggered") or []),
                            )
            except Exception as exc_ed:
                logger.debug(f"[DataSync] Expiry distortion monitor skipped: {exc_ed}")

        # Check 0.5: EOH Hourly Cached LODR Corporate-Announcement Poll (08:00-20:59 IST weekdays)
        _lodr_slot = f"{today_str}:{now_ist.hour:02d}"
        if (
            now_ist.weekday() < 5
            and 8 <= now_ist.hour <= 20
            and self._last_lodr_rss_slot != _lodr_slot
        ):
            try:
                from engine.governance_rss_poller import poll_lodr_governance_announcements

                res_lodr = await asyncio.to_thread(
                    poll_lodr_governance_announcements, now_dt=now_ist
                )
                if isinstance(res_lodr, dict) and res_lodr.get("status") in ("SUCCESS", "BACKOFF"):
                    with self._lock:
                        self._last_lodr_rss_slot = _lodr_slot
            except Exception as exc_lodr:
                logger.debug(f"[DataSync] LODR governance RSS poll skipped: {exc_lodr}")

        # Check 1: Post-Market EOD sync (runs post-16:00 IST until done — survives post-19:00 restarts)
        self._hydrate_persisted_latches()
        if now_ist.weekday() < 5 and now_ist.hour >= 16:
            try:
                from engine.truth_cadence_jobs import reconcile_dropin_contract_notes

                await asyncio.to_thread(reconcile_dropin_contract_notes)
            except Exception as exc_cn:
                logger.debug(f"[DataSync] Contract-note inbox sweep skipped: {exc_cn}")
            if self._last_eod_sync_date != today_str:
                await asyncio.to_thread(self.sync_daily_eod)

        # Check 1c: Evening/Night TickWarehouse Compaction Sweep (re-checks per 3h slot to absorb late writes)
        _compact_slot = f"{today_str}:{now_ist.hour // 3}"
        if now_ist.hour >= 16 and self._last_tick_compact_date != _compact_slot:

            def _compact_ticks() -> None:
                from engine.tick_warehouse import get_tick_warehouse

                wh = get_tick_warehouse()
                wh.purge_expired_partitions()
                compacted = wh.compact_all_partitions(rollup_closed=True)
                try:
                    from engine.historical_warehouse import historical_warehouse

                    historical_warehouse.compact_all()
                except Exception as e_hw:
                    logger.debug(f"[DataSync] HistoricalWarehouse compaction note: {e_hw}")
                with self._lock:
                    self._last_tick_compact_date = _compact_slot
                logger.info(
                    f"[DataSync] Off-market TickWarehouse compaction sweep absorbed {compacted} segment(s) (slot={_compact_slot})."
                )
                try:
                    from engine.data_health_contract import (
                        evaluate_data_health_contract,
                        maybe_dispatch_weekly_cliff_digest,
                    )

                    dh = evaluate_data_health_contract()
                    if dh.get("status") == "OK":
                        logger.info(
                            f"[DataSync] DataHealthContract: OK {dh.get('checks_ok')}/{dh.get('checks_total')}"
                        )
                    else:
                        bad_checks = [
                            k
                            for k, v in (dh.get("checks") or {}).items()
                            if (v or {}).get("status") != "OK"
                        ]
                        logger.warning(
                            f"[DataSync] DataHealthContract: {dh.get('status')} "
                            f"{dh.get('checks_ok')}/{dh.get('checks_total')} (non-OK={bad_checks})"
                        )
                    maybe_dispatch_weekly_cliff_digest(dh)
                except Exception as exc_dh:
                    logger.debug(f"[DataSync] DataHealthContract check skipped: {exc_dh}")

            await asyncio.to_thread(_compact_ticks)

        # Check 1a: Official NSE EOD F&O Ban / MWPL, Participant OI & UDiFF (extended to 23:00 IST for expiry-day drops)
        if now_ist.weekday() < 5 and 18 <= now_ist.hour < 23:
            if self._last_eod_fno_ban_sync_date != today_str:
                res_ban = await asyncio.to_thread(self.sync_daily_fno_ban, force=True)
                if isinstance(res_ban, dict) and res_ban.get("status") == "SUCCESS":
                    with self._lock:
                        self._last_eod_fno_ban_sync_date = today_str
            if self._last_participant_oi_sync_date != today_str:
                await asyncio.to_thread(self.sync_daily_participant_oi)
            if self._last_udiff_sync_date != today_str:
                await asyncio.to_thread(self.sync_daily_udiff_bhavcopy)

        # Check 1b: Off-Peak Fyers Prime F&O Intraday + Seconds + Expired Archive Backfill
        # Runs off-market (16:00-20:00 or 07:30-08:55 IST) so zero live-market DATA budget is impacted.
        in_post_offpeak = 16 <= now_ist.hour < 20
        in_pre_offpeak = (now_ist.hour == 7 and now_ist.minute >= 30) or (
            now_ist.hour == 8 and now_ist.minute <= 55
        )
        if now_ist.weekday() < 5 and (in_post_offpeak or in_pre_offpeak):
            if self._last_offpeak_fno_sync_date != today_str:
                await asyncio.to_thread(self.sync_offpeak_fno_prime_backfill)

        # Check 2: Weekly off-market hygiene sweep (Friday >= 17:00 IST or weekend)
        iso_now = now_ist.isocalendar()
        _wk_key = f"{iso_now.year}-W{iso_now.week:02d}"
        if (now_ist.weekday() >= 5 or (now_ist.weekday() == 4 and now_ist.hour >= 17)) and (
            self._last_weekly_hygiene_week != _wk_key
        ):
            await asyncio.to_thread(self.sync_weekly_hygiene)

        # Check 2: Saturday Fundamentals Sync (Runs Saturday between 02:00 and 06:00 IST)
        if now_ist.weekday() == 5 and 2 <= now_ist.hour < 6:
            if self._last_fundamentals_sync_date != today_str:
                await asyncio.to_thread(self.sync_weekly_fundamentals)

        # Check 3: Sunday Master Sync (Runs Sunday between 04:00 and 07:00 IST)
        if now_ist.weekday() == 6 and 4 <= now_ist.hour < 7:
            if self._last_master_sync_date != today_str:
                await asyncio.to_thread(self.sync_weekly_symbol_master)

        # Check 4: EOM Monthly Edge Audit (1st weekend or days 1-3 post-19:00 IST; local-only, durable latch)
        _month_key = now_ist.strftime("%Y-%m")
        _in_monthly_win = (now_ist.day <= 7 and now_ist.weekday() >= 5) or (
            now_ist.day <= 3 and now_ist.hour >= 19
        )
        if _in_monthly_win and self._last_monthly_audit_month != _month_key:
            await asyncio.to_thread(self.sync_monthly_edge_audit)

    @staticmethod
    def _next_poll_interval_sec(now_dt: Optional[datetime] = None) -> float:
        """SSOT cadence interval: 60s in pre-open or expiry 14:55-15:30 IST, else 900s."""
        now_loop = now_dt or datetime.now(IST)
        if now_loop.weekday() >= 5:
            return 900.0
        in_preopen = (now_loop.hour == 8 and now_loop.minute >= 30) or (
            now_loop.hour == 9 and now_loop.minute <= 5
        )
        if in_preopen:
            return 60.0
        try:
            from engine.expiry_distortion_shield import is_high_res_expiry_monitor_window

            if is_high_res_expiry_monitor_window(now_loop)[0]:
                return 60.0
        except Exception as exc_exp:
            logger.debug(f"[DataSync] Expiry monitor window check fallback: {exc_exp}")
        return 900.0

    async def _scheduler_loop(self) -> None:
        """
        Continuous background event loop running cadence checks every 15 minutes
        (60s in pre-open / expiry VWAP monitor windows), with 12s boot stagger.
        """
        try:
            # Stagger initial boot cadence check (12s) so live streams and auto-alert warmup settle first
            await asyncio.sleep(12.0)
            if self._running:
                await self._check_cadence()
        except asyncio.CancelledError:
            return
        except Exception as e_boot:
            logger.debug(f"[DataSync] Initial boot cadence check note: {e_boot}")

        while self._running:
            try:
                await asyncio.sleep(self._next_poll_interval_sec())
                await self._check_cadence()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[DataSync] Error in scheduler loop: {e}", exc_info=True)

    def _thread_scheduler_loop(self) -> None:
        """Dedicated background thread loop when started outside an asyncio event loop."""
        # Stagger initial boot cadence check (12s) so live streams and auto-alert warmup settle first
        if self._stop_event.wait(timeout=12.0):
            return
        while self._running and not self._stop_event.is_set():
            try:
                asyncio.run(self._check_cadence())
            except Exception as e:
                logger.error(f"[DataSync] Error in thread scheduler loop: {e}", exc_info=True)
            if self._stop_event.wait(timeout=self._next_poll_interval_sec()):
                break

    def start(self) -> None:
        """Starts background periodic synchronization scheduler."""
        with self._lock:
            if self._running:
                return
            self._running = True
            self._stop_event.clear()
            try:
                loop = asyncio.get_running_loop()
                self._task = loop.create_task(self._scheduler_loop())
                logger.info(
                    "[DataSync] Background data synchronization scheduler started (asyncio)."
                )
            except RuntimeError:
                self._thread = threading.Thread(
                    target=self._thread_scheduler_loop,
                    daemon=True,
                    name="DataSyncScheduler-Loop",
                )
                self._thread.start()
                logger.info(
                    "[DataSync] Background data synchronization scheduler started (thread)."
                )

    def stop(self) -> None:
        """Stops background periodic synchronization scheduler."""
        with self._lock:
            self._running = False
            self._stop_event.set()
            if self._task and not self._task.done():
                self._task.cancel()
            self._task = None
            self._thread = None
            logger.info("[DataSync] Data synchronization scheduler stopped.")

    # ── Helpers ──────────────────────────────────────────────────────

    def _resolve_universe_symbols(self, universe_name: str) -> List[str]:
        """Resolve universe tickers from centralized analysis.universe module."""
        try:
            from analysis.universe import get_universe

            syms = get_universe(universe_name)
            if syms:
                return list(syms)
        except Exception as exc_u:
            logger.debug(
                "[engine.data_sync_scheduler] get_universe fallback for %s: %s",
                universe_name,
                exc_u,
            )

        # Fallback to nifty500.json
        try:
            import json
            from pathlib import Path

            p = Path("data/universes/nifty500.json")
            if p.exists():
                data = json.loads(p.read_text(encoding="utf-8"))
                return [d.get("symbol") for d in data if d.get("symbol")]
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.data_sync_scheduler] Non-fatal exception suppressed: {e_suppressed}"
            )

        return []

    def _checkpoint_wal(self, vacuum: bool = False) -> None:
        """Run SQLite WAL checkpoint, payload compaction, and incremental/full vacuum across core DBs."""
        from config.paths import app_data_path
        from engine.db_pool import vacuum_sqlite_db

        try:
            from engine.sqlite_store import alert_sqlite_store

            alert_sqlite_store.compact_bloated_payloads()
        except Exception as e_cmp:
            logger.debug(f"[DataSync] Alert payload compaction note: {e_cmp}")

        try:
            from engine.eod_store import _get_db_path as _get_eod_db_path

            eod_db = _get_eod_db_path()
        except Exception:
            eod_db = app_data_path("eod_bars.db")

        from storage.consolidated_topology import resolve_store_path

        db_targets = list(
            dict.fromkeys(
                [
                    eod_db,
                    app_data_path("instrument_master.db"),
                    app_data_path("iv_history.db"),
                    app_data_path("market_data.db"),
                    resolve_store_path("alerts", "chanakya_ledger.db"),
                    resolve_store_path("platform", "analysis_cache.db"),
                    resolve_store_path("oms", "orders.db"),
                ]
            )
        )
        for db_path in db_targets:
            if not db_path.exists():
                continue
            try:
                vacuum_sqlite_db(db_path, full=vacuum)
            except Exception as e:
                logger.debug(f"[DataSync] WAL checkpoint/vacuum note for {db_path.name}: {e}")


# Canonical singleton
data_sync_scheduler = DataSyncScheduler()
