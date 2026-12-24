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
        self._is_syncing = False

    def get_sync_status(self) -> Dict[str, Any]:
        """Return operational state of periodic synchronization engine."""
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

        return {
            "status": "SUCCESS" if not errors else "PARTIAL",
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
        active_snap = mwpl_snap or snap
        if active_snap is None:
            return {"status": "UNAVAILABLE", "session_date": today_str}

        with self._lock:
            self._last_fno_ban_sync_date = today_str
        return {
            "status": "SUCCESS",
            "session_date": active_snap.as_of_date,
            "banned_count": len(active_snap.banned_symbols),
            "banned_symbols": list(active_snap.banned_symbols),
            "mwpl_limits_count": len(getattr(active_snap, "mwpl_limits", {}) or {}),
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

        with self._lock:
            self._last_participant_oi_sync_date = today_str
        return {
            "status": "SUCCESS",
            "as_of_date": getattr(summary, "as_of_date", today_str),
            "provenance": getattr(summary, "provenance", "LIVE_NSE"),
            "market_bias": getattr(summary, "market_bias", "NEUTRAL"),
        }

    def sync_daily_udiff_bhavcopy(self, force: bool = False) -> Dict[str, Any]:
        """Synchronize official free NSE/BSE UDiFF CM & FO bhavcopies into the Parquet lake."""
        from data.exchange_udiff_sync import ExchangeUDiFFSync
        from market.calendar import is_trading_day

        now_ist = datetime.now(IST)
        today_str = now_ist.strftime("%Y-%m-%d")
        if not force and not is_trading_day(now_ist.date(), exchange="NSE"):
            return {"status": "SKIPPED", "reason": f"{today_str} is not an NSE trading day"}

        try:
            res = ExchangeUDiFFSync().sync_all(today_str)
            ok_count = sum(1 for v in (res or {}).values() if getattr(v, "status", "") == "OK")
            if ok_count > 0:
                with self._lock:
                    self._last_udiff_sync_date = today_str
            return {
                "status": "SUCCESS"
                if ok_count == len(res or {}) and ok_count > 0
                else ("PARTIAL" if ok_count > 0 else "UNAVAILABLE"),
                "session_date": today_str,
                "segments_ok": ok_count,
                "segments_total": len(res or {}),
                "total_rows": sum(
                    int(getattr(v, "rows_written", 0) or 0) for v in (res or {}).values()
                ),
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
                    "SENSEX",
                    "INDIAVIX",
                    "RELIANCE",
                    "TCS",
                    "HDFCBANK",
                    "INFY",
                    "ICICIBANK",
                ]
            else:
                for _must in ("NIFTY", "BANKNIFTY", "SENSEX", "INDIAVIX"):
                    if _must not in symbols:
                        symbols.append(_must)

            # 2. Delta-sync EOD bars
            res = sync_universe_eod(symbols, force=force, exchange="NSE")

            # 3. Sanity envelope audit
            repair_res = repair_eod_store_anomalies()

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

            logger.info(
                f"[DataSync] EOD sync completed for {len(symbols)} symbols. "
                f"Updated: {res.get('updated_symbols', 0)}, New bars: {res.get('total_new_bars', 0)}, "
                f"Tick segments compacted: {tick_compacted}, expired partitions purged: {tick_purged}."
            )
            return {
                "status": "SUCCESS",
                "timestamp": now_ist.isoformat(),
                "universe": universe,
                "symbols_count": len(symbols),
                "sync_result": res,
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

        return {
            "status": "SUCCESS",
            "timestamp": now_ist.isoformat(),
            "results": results,
        }

    # ── 4. Deep Full Re-Sync from Scratch ────────────────────────────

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

        # Check 1: Post-Market EOD sync (Runs between 16:00 and 19:00 IST on trading days)
        if 16 <= now_ist.hour < 19:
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
                    from engine.data_health_contract import evaluate_data_health_contract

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
                except Exception as exc_dh:
                    logger.debug(f"[DataSync] DataHealthContract check skipped: {exc_dh}")

            await asyncio.to_thread(_compact_ticks)

        # Check 1a: Official NSE EOD F&O Ban / MWPL & Participant OI (published ~18:00-19:30 IST)
        if now_ist.weekday() < 5 and 18 <= now_ist.hour < 21:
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

        # Check 2: Saturday Fundamentals Sync (Runs Saturday between 02:00 and 06:00 IST)
        if now_ist.weekday() == 5 and 2 <= now_ist.hour < 6:
            if self._last_fundamentals_sync_date != today_str:
                await asyncio.to_thread(self.sync_weekly_fundamentals)

        # Check 3: Sunday Master Sync (Runs Sunday between 04:00 and 07:00 IST)
        if now_ist.weekday() == 6 and 4 <= now_ist.hour < 7:
            if self._last_master_sync_date != today_str:
                await asyncio.to_thread(self.sync_weekly_symbol_master)

    async def _scheduler_loop(self) -> None:
        """
        Continuous background event loop running cadence checks every 15 minutes,
        with an immediate settling check on startup (2.0s delay).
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
                now_loop = datetime.now(IST)
                in_preopen_window = now_loop.weekday() < 5 and (
                    (now_loop.hour == 8 and now_loop.minute >= 30)
                    or (now_loop.hour == 9 and now_loop.minute <= 5)
                )
                await asyncio.sleep(60 if in_preopen_window else 900)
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
            now_loop = datetime.now(IST)
            in_preopen_window = now_loop.weekday() < 5 and (
                (now_loop.hour == 8 and now_loop.minute >= 30)
                or (now_loop.hour == 9 and now_loop.minute <= 5)
            )
            if self._stop_event.wait(timeout=60.0 if in_preopen_window else 900.0):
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
            from analysis.universe import get_universe_symbols

            syms = get_universe_symbols(universe_name)
            if syms:
                return list(syms)
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.data_sync_scheduler] Non-fatal exception suppressed: {e_suppressed}"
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
