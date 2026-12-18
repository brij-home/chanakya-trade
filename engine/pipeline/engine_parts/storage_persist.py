"""
engine/pipeline/engine_parts/storage_persist.py — Background WAL persistence worker, JSON save/load & rehabilitation.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
from typing import TYPE_CHECKING, Optional

from config.constants import (
    IST,
    MULTI_SESSION_HORIZONS,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineStoragePersistMixin:
    def _run_save_worker(self) -> None:
        """

        Background persistence worker thread.

        Coalesces burst save requests and offloads disk I/O and SQLite transactions

        completely outside critical alert evaluation loops.

        """

        logger.info("[AutoAlertEngine] Background persistence worker active")

        while not self._stop_event.is_set():
            try:
                if not self._save_event.wait(timeout=1.0):
                    continue

                self._save_event.clear()

                # Coalescing window: allow fast bursts of updates to settle

                aae_facade().time.sleep(0.1)

                self._flush_pending_dirty_alerts()

                is_test_env = (
                    "PYTEST_CURRENT_TEST" in os.environ
                    or "pytest" in sys.modules
                    or os.environ.get("CHANAKYA_TESTING") == "1"
                )

                with self._lock:
                    if not is_test_env:
                        snapshot = [
                            a
                            for a in self._alerts
                            if getattr(a, "environment", "") not in ("TEST", "MOCK", "SYNTHETIC")
                            and not (getattr(a, "metrics", {}) or {}).get("is_test")
                            and not (getattr(a, "alert_id", "") or "").startswith("test-")
                        ]
                    else:
                        snapshot = list(self._alerts)

                self._repository.save(snapshot)

            except Exception as e:
                logger.warning(f"[AutoAlertEngine] Background persistence worker error: {e}")

    def _flush_pending_dirty_alerts(self) -> int:
        """Persist queued single-alert updates in one batched SQLite WAL transaction."""
        pending_lock = getattr(self, "_pending_dirty_lock", None)
        pending_map = getattr(self, "_pending_dirty_alerts", None)
        if not pending_map:
            return 0
        if pending_lock is not None:
            with pending_lock:
                batch = list(pending_map.values())
                pending_map.clear()
        else:
            batch = list(pending_map.values())
            pending_map.clear()
        if not batch:
            return 0
        is_test_env = (
            "PYTEST_CURRENT_TEST" in os.environ
            or "pytest" in sys.modules
            or os.environ.get("CHANAKYA_TESTING") == "1"
        )
        if is_test_env:
            return 0
        try:
            from engine.sqlite_store import alert_sqlite_store

            return int(alert_sqlite_store.save_alerts_batch(batch) or 0)
        except Exception as e_batch:
            logger.debug(f"[AutoAlertEngine] Batched dirty-alert flush note: {e_batch}")
            return 0

    def _save(self, sync: bool = False, single_alert: Optional[AutoAlert] = None) -> None:
        """

        Persists alerts to disk and SQLite store.

        If single_alert is provided while running asynchronously, queues it for a batched
        SQLite WAL transaction on the background worker rather than committing per alert.

        In test environments or on shutdown flush (sync=True), writes synchronously.

        """

        is_test_env = (
            "PYTEST_CURRENT_TEST" in os.environ
            or "pytest" in sys.modules
            or os.environ.get("CHANAKYA_TESTING") == "1"
        )

        if single_alert is not None:
            self._shutdown_flushed = False
            if getattr(self, "_is_running", False) and not sync and not is_test_env:
                pending_lock = getattr(self, "_pending_dirty_lock", None)
                pending_map = getattr(self, "_pending_dirty_alerts", None)
                aid = getattr(single_alert, "alert_id", None) or str(id(single_alert))
                if pending_map is not None:
                    if pending_lock is not None:
                        with pending_lock:
                            pending_map[aid] = single_alert
                    else:
                        pending_map[aid] = single_alert
            else:
                try:
                    self._repository.save_single_alert(single_alert)
                except Exception as e_row:
                    logger.debug(f"[AutoAlertEngine] Row-level save note: {e_row}")

        if sync or is_test_env or not getattr(self, "_is_running", False):
            if sync:
                self._flush_pending_dirty_alerts()
            with self._lock:
                if not is_test_env:
                    snapshot = [
                        a
                        for a in self._alerts
                        if getattr(a, "environment", "") not in ("TEST", "MOCK", "SYNTHETIC")
                        and not (getattr(a, "metrics", {}) or {}).get("is_test")
                        and not (getattr(a, "alert_id", "") or "").startswith("test-")
                    ]
                else:
                    snapshot = list(self._alerts)

            self._repository.save(snapshot)

        else:
            self._save_event.set()

    def _on_process_exit(self) -> None:
        """Emergency fail-safe persistence flush on interpreter termination."""
        if getattr(self, "_shutdown_flushed", False):
            return
        try:
            self._save(sync=True)

        except Exception as e_suppressed:
            logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

    def _sanitize_legacy_alerts_unlocked(self) -> int:
        """

        Permanently purges bogus/quarantined alerts that violate institutional quality gates.

        Delegates sanitization logic to AlertRepository.

        """

        surviving, purged = self._repository.sanitize_legacy_alerts(self._alerts)

        self._alerts = surviving
        self._rebuild_alert_indexes_unlocked()

        self._save()

        return purged

    def _deduplicate_symbols_unlocked(self) -> int:
        """

        Deduplicates multiple concurrent active alerts for the same symbol/contract.

        Delegates deduplication logic to AlertRepository.

        """

        surviving, purged = self._repository.deduplicate_symbols(self._alerts)

        if purged > 0:
            self._alerts = surviving
            self._rebuild_alert_indexes_unlocked()

            self._save()

            logger.info(f"[AutoAlertEngine] Deduplicated {purged} concurrent active alert copies.")

        return purged

    def _load(self) -> None:

        try:
            alerts = self._repository.load()

            is_test_env = (
                "PYTEST_CURRENT_TEST" in os.environ
                or "pytest" in sys.modules
                or os.environ.get("CHANAKYA_TESTING") == "1"
            )

            retention_days = int(
                os.environ.get("ALERT_HISTORY_RETENTION_DAYS", "3" if is_test_env else "30")
            )

            with self._lock:
                self._alerts = alerts
                self._rebuild_alert_indexes_unlocked()

                # 1. Automatically reap and archive expired derivative alerts

                self._reap_expired_alerts_unlocked(purge=False)

                # 2. Permanently purge legacy alerts violating institutional quality gates

                self._sanitize_legacy_alerts_unlocked()

                # 3. Deduplicate multiple iterations of the same symbol (keep only latest active)

                self._deduplicate_symbols_unlocked()

                # 4. Periodically prune stale / invalidated / archived records (30 days in live, 3 in test)

                self._prune_expired_archived_unlocked(max_age_days=retention_days)

                # 5. Seed EOD digest session tracker if latest completed trading day was already screened

                try:
                    from market.calendar import get_latest_trading_day

                    latest_td = get_latest_trading_day(
                        aae_facade().datetime.now(IST), exchange="NSE"
                    )

                    if callable(latest_td):
                        latest_td = latest_td()

                    latest_td_str = (
                        latest_td.strftime("%Y%m%d")
                        if hasattr(latest_td, "strftime")
                        else str(latest_td)[:10].replace("-", "")
                    )

                    for a in self._alerts:
                        aid = getattr(a, "alert_id", "") or ""

                        if latest_td_str in aid and getattr(a, "time_horizon", "") in (
                            "SWING_SHORT",
                            "SWING_MID",
                            "SWING",
                            "POSITIONAL",
                            "MULTIBAGGER",
                        ):
                            self._last_eod_digest_session = latest_td_str

                            self._last_eod_digest_date = latest_td_str

                            break

                except Exception as _seed_err:
                    logger.debug(f"[AutoAlertEngine] EOD digest session seed error: {_seed_err}")

            is_test_env = (
                "PYTEST_CURRENT_TEST" in os.environ
                or "pytest" in sys.modules
                or os.environ.get("CHANAKYA_TESTING") == "1"
            )

            if not is_test_env:
                with self._lock:
                    active_swings = [
                        a
                        for a in self._alerts
                        if a.is_active
                        and (getattr(a, "time_horizon", None) or "").upper()
                        in MULTI_SESSION_HORIZONS
                    ]

                from market.calendar import is_market_open

                is_live_mkt = is_market_open("NSE")

                if len(active_swings) < 5 and not is_live_mkt:
                    threading.Thread(
                        target=self._async_prime_swings,
                        daemon=True,
                        name="AutoAlertEngine-SwingPriming",
                    ).start()

        except Exception as e:
            logger.error(f"[AutoAlertEngine] _load error: {e}", exc_info=True)

            if not hasattr(self, "_alerts") or self._alerts is None:
                self._alerts = []

    def _async_prime_swings(self) -> None:
        """Asynchronously prime initial swing setups without blocking hot startup path."""

        try:
            from config.discovery_policy import get_discovery_policy

            if get_discovery_policy().profile == "BALANCED":
                self.scan_swing_inflections(
                    universe="nifty_total_market", min_score=65, top_n=25, use_local_cache=True
                )
            self.scan_index_positional_setups(use_local_cache=True)
            self.scan_fno_stock_swing_setups(min_score=65, top_n=20, use_local_cache=True)

        except Exception as _prime_err:
            logger.debug(f"[AutoAlertEngine] Startup swing priming error: {_prime_err}")

    def rehabilitate_falsely_invalidated_options(self) -> int:
        """
        Targeted migration utility to rehabilitate alerts falsely marked as INVALIDATED
        by legacy Put SL calculation bugs where reported LTP >= SL.
        Isolated from critical path _load() into an explicit migration method.
        """
        with self._lock:
            today_d = aae_facade().datetime.now(IST).date()
            rehab_count = 0
            for a in self._alerts:
                al_d = self._alert_date(a)
                if al_d and al_d < today_d:
                    continue
                if a.is_invalidated and "T1_ACHIEVED" in (a.achieved_milestones or []):
                    a.is_invalidated = False
                    a.invalidation_reason = None
                    a.invalidated_at = None
                    a.is_archived = False
                    a.archived_at = None
                    a.archive_reason = None
                    a.stage = "RUNNER_EXIT"
                    a.target_status = "RUNNER_CLOSED"
                    if "RUNNER_EXIT" not in (a.achieved_milestones or []):
                        a.achieved_milestones = list(a.achieved_milestones or []) + ["RUNNER_EXIT"]
                    tag = "[TEST]" if (a.environment == "TEST" or not a.is_live) else "[LIVE]"
                    a.headline = (
                        f"🏁 {tag} RUNNER CLOSED (PROFIT SECURED): {a.contract_symbol or a.symbol}"
                    )
                    rehab_count += 1
                    continue
                if a.is_invalidated and a.invalidation_reason:
                    m = re.search(
                        r"Option premium collapsed to ₹([\d.]+)\s*\(breached stop-loss ₹([\d.]+)\)",
                        a.invalidation_reason,
                    )
                    if m:
                        try:
                            reported_ltp = float(m.group(1))
                            reported_sl = float(m.group(2))
                            if reported_ltp >= reported_sl:
                                logger.info(
                                    f"[AutoAlertEngine] Rehabilitating falsely invalidated option alert {a.symbol} ({a.alert_id}): "
                                    f"reported LTP ₹{reported_ltp} >= SL ₹{reported_sl}"
                                )
                                a.is_invalidated = False
                                a.invalidation_reason = None
                                a.invalidated_at = None
                                a.is_archived = False
                                a.archived_at = None
                                a.archive_reason = None
                                vol_oi = float(
                                    a.metrics.get("vol_oi_ratio", 0.0) if a.metrics else 0.0
                                )
                                a.stage = "IGNITED" if vol_oi >= 2.5 else "EARLY_WARNING"
                                tag = (
                                    "[TEST]"
                                    if (a.environment == "TEST" or not a.is_live)
                                    else "[LIVE]"
                                )
                                opt_type = a.option_type or (
                                    "PE" if a.direction == "BEARISH" else "CE"
                                )
                                strike_fmt = (
                                    aae_facade().format_strike(a.strike) if a.strike else ""
                                )
                                a.headline = (
                                    f"⚡ {tag} {opt_type} GAMMA BLAST {a.stage.replace('_', ' ')}: "
                                    f"{a.symbol} {strike_fmt} {opt_type}"
                                ).strip()
                                a.summary = f"{opt_type} gamma setup active. Holding above stop-loss ₹{a.stop_loss:.1f}."
                                rehab_count += 1
                                try:
                                    from engine.learning_engine import pattern_learning_engine

                                    pattern_learning_engine.clear_symbol_lockout(a.symbol)
                                except Exception as e_suppressed:
                                    logger.debug(
                                        f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                                    )
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                            )
            if rehab_count > 0:
                self._save()
            return rehab_count

    def sync_from_wal_if_stale(self, *, min_interval_sec: float = 0.75) -> bool:
        """Refresh Control-plane alert buffer from SQLite WAL when Compute updates alerts."""
        try:
            from config.runtime_profile import is_broker_ws_delegated_to_compute

            if not is_broker_ws_delegated_to_compute():
                return False
        except Exception:
            return False

        is_test_env = (
            "PYTEST_CURRENT_TEST" in os.environ
            or "pytest" in sys.modules
            or os.environ.get("CHANAKYA_TESTING") == "1"
        )
        if is_test_env and os.environ.get("CHANAKYA_FORCE_WAL_SYNC_TEST") != "1":
            return False

        sync_lock = getattr(self, "_wal_sync_lock", None)
        if sync_lock is None:
            sync_lock = threading.Lock()
            self._wal_sync_lock = sync_lock

        with sync_lock:
            now_m = aae_facade().time.monotonic()
            last_chk = float(getattr(self, "_last_wal_sync_check_mono", 0.0) or 0.0)
            if min_interval_sec > 0.0 and (now_m - last_chk) < min_interval_sec:
                return False
            self._last_wal_sync_check_mono = now_m
            try:
                from engine.sqlite_store import alert_sqlite_store

                wm = alert_sqlite_store.get_alerts_watermark()
            except Exception as exc_wm:
                logger.debug(f"[AutoAlertEngine] WAL watermark check skipped: {exc_wm}")
                return False

            if wm == getattr(self, "_last_wal_watermark", None):
                return False

            try:
                alerts = self._repository.load()
                max_buf = int(getattr(self, "_max_buffer", 1000) or 1000)
                with self._lock:
                    self._alerts = list(alerts[:max_buf])
                    self._rebuild_alert_indexes_unlocked()
                self._last_wal_watermark = wm
                return True
            except Exception as exc_sync:
                logger.debug(f"[AutoAlertEngine] Control WAL sync skipped: {exc_sync}")
                return False
