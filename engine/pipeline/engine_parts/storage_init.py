"""
engine/pipeline/engine_parts/storage_init.py — Engine state & ledger initialization.
"""

from __future__ import annotations

import atexit
from collections import defaultdict, deque
from datetime import time as dtime
import logging
import threading
from typing import TYPE_CHECKING, Any, Optional
import weakref

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineStorageInitMixin:
    def _init_engine_state(
        self,
        max_buffer: int = 1000,
        repository: Any = None,
        lifecycle: Any = None,
    ) -> None:

        self._lock = threading.RLock()

        self._max_buffer = max_buffer

        self._repository = repository or aae_facade().alert_repository

        self._lifecycle = lifecycle or aae_facade().trade_lifecycle_manager

        self._alerts: list[AutoAlert] = []
        self._active_by_id: dict[str, AutoAlert] = {}
        self._active_by_symbol: dict[str, list[AutoAlert]] = {}
        self._active_by_underlying: dict[str, list[AutoAlert]] = {}
        self._active_alerts_cache: list[AutoAlert] = []
        self._indexed_alerts_list_id: int = id(self._alerts)
        self._indexed_alerts_count: int = 0
        self._pending_dirty_alerts: dict[str, AutoAlert] = {}
        self._pending_dirty_lock = threading.Lock()

        self._exiting_alert_ids: set[str] = set()

        self._cooldowns: dict[str, float] = {}  # signature -> timestamp

        self._cooldown_ttl = 600.0  # 10 minutes anti-spam per signature (reduced from 900s to enable PM re-evaluation)

        self._dispatched_milestones: set[str] = set()

        self._dispatch_cooldowns: dict[str, float] = {}

        self._stop_event = threading.Event()

        self._save_event = threading.Event()

        self._cached_index_ohlcv: dict[str, tuple[float, Any]] = {}

        self._cached_index_ohlcv_lock = threading.Lock()

        self._shared_intraday_cache: dict[tuple[str, str, int], tuple[float, Any]] = {}
        self._shared_intraday_cache_lock = threading.Lock()
        self._shared_intraday_inflight: dict[tuple[str, str], threading.Lock] = {}
        self._shared_intraday_inflight_lock = threading.Lock()
        self._pool_tls = threading.local()
        self._intraday_prewarm_started: bool = False

        # Staggered initial detector scheduling: interleave cadence runs across cycles to prevent cold-boot stampedes

        _now_init = aae_facade().time.time()

        self._detector_last_run: dict[str, float] = {
            # Each detector is paced to start on a distinct 15s cycle slot to ensure zero worker starvation
            "options_momentum": _now_init - 30.0,  # First run at +15s (Cycle 2)
            "orb": _now_init - 30.0,  # First run at +30s (Cycle 3)
            "sparks": _now_init - 0.0,  # First run at +45s (Cycle 4)
            "gamma_blasts": _now_init + 15.0,  # First run at +60s (Cycle 5)
            "trend_pullback": _now_init + 30.0,  # First run at +75s (Cycle 6)
            "mtf_ote_stoch_scalp": _now_init - 30.0,  # Immediate Cycle 1 fast-tier execution
            "squeeze": _now_init + 30.0,  # First run at +90s (Cycle 7)
            "turtle_soup": _now_init + 60.0,  # First run at +105s (Cycle 8)
            "predator_sweeps": _now_init + 75.0,  # First run at +120s (Cycle 9)
            "smc_ob_retest": _now_init + 75.0,  # First run at +135s (Cycle 10)
            "defined_risk_neutral": _now_init + 90.0,  # First run at +150s (Cycle 11)
            "pre_inflection": _now_init + 105.0,  # First run at +165s (Cycle 12)
            "incubation_triggers": _now_init + 120.0,  # First run at +180s (Cycle 13)
            "patterns": _now_init + 105.0,  # First run at +195s (Cycle 14)
            "pairs_arbitrage": _now_init + 90.0,  # First run at +210s (Cycle 15)
            "asymmetric": _now_init + 105.0,  # First run at +225s (Cycle 16)
            "precursor": _now_init + 120.0,  # First run at +240s (Cycle 17)
        }

        self._cached_orb_levels: dict[str, tuple[str, float, float, float, float]] = {}
        self._load_orb_levels_from_disk()

        # Dynamic universe staggered rotation counters for bounded detector cycles
        self._predator_rotation_step: int = 0
        self._ib_rotation_step: int = 0
        self._turtle_rotation_step: int = 0

        # In-Memory Universe Velocity Rotator cycle counter & cache (Frontier 4)
        self._universe_rotation_cycle: int = 0
        self._prioritized_targets_lock = threading.RLock()
        self._prioritized_targets_cache: list[str] = []
        self._prioritized_surge_set_cache: set[str] = set()
        self._prioritized_targets_ts: float = 0.0
        self._prioritized_targets_ttl: float = 30.0
        self._prioritized_targets_index_allowed: Optional[bool] = None
        self._prioritized_targets_profile: Optional[str] = None

        self._save_worker_thread: Optional[threading.Thread] = None

        self._poller_thread: Optional[threading.Thread] = None

        self._in_flight_guardian_thread: Optional[threading.Thread] = None

        self._index_scanner_thread: Optional[threading.Thread] = None

        self._is_running = False

        atexit.register(self._on_process_exit)

        # Watched indices & top liquid universe (strictly Core 4 benchmark indices)

        self._watched_indices = [
            "NIFTY",
            "BANKNIFTY",
            "MIDCPNIFTY",
            "SENSEX",
        ]

        self._default_watched_equities = [
            "RELIANCE",
            "TCS",
            "INFY",
            "HDFCBANK",
            "ICICIBANK",
            "MARUTI",
            "SBIN",
            "BHARTIARTL",
            "LT",
            "ITC",
        ]

        self._watched_equities = list(self._default_watched_equities)

        # Watched commodities universe (continuous monitoring 09:00 - 23:30 IST)

        self._watched_commodities = [
            "CRUDEOIL",
            "NATURALGAS",
            "GOLD",
            "SILVER",
            "COPPER",
            "ZINC",
            "ALUMINIUM",
        ]

        self._watched_currencies = [
            "USDINR",
            "EURINR",
            "GBPINR",
        ]

        # Watched 24x7 Crypto universe (Binance Spot/Futures & Deribit Options benchmarks)

        self._watched_crypto = [
            "BTCUSDT",
            "ETHUSDT",
            "SOLUSDT",
            "BNBUSDT",
        ]

        # Watched Multibagger & Compounder universe (~40+ high-growth equities)

        self._watched_multibaggers = aae_facade().get_multibagger_universe()

        self._crypto_listener_initialized = False

        self._crypto_tick_history: dict[str, deque] = defaultdict(lambda: deque(maxlen=20))

        self._crypto_last_surge_eval: dict[str, float] = {}

        self._domestic_tick_history: dict[str, deque] = defaultdict(lambda: deque(maxlen=25))

        self._domestic_last_surge_eval: dict[str, float] = {}

        self._sector_daily_dispatched: dict[str, set[str]] = defaultdict(set)

        # Telegram has a tighter 3-to-5 per-sector-per-day cap (separate from UI's 5)

        self._sector_daily_telegram: dict[str, dict[str, int]] = defaultdict(
            lambda: defaultdict(int)
        )

        # Index daily Telegram dispatch tracker (date -> count)

        self._daily_index_telegram: dict[str, int] = defaultdict(int)

        # Index session-half Telegram dispatch tracker (date -> {"FIRST_HALF": count, "SECOND_HALF": count})

        self._index_half_telegram: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

        # Sector hourly Telegram dispatch tracker (sector_id -> list[timestamps])

        self._sector_hourly_telegram: dict[str, list[float]] = defaultdict(list)

        self._hourly_telegram_dispatches: dict[str, list[float]] = {
            "INDEX": [],
            "STOCKS": [],
            "FNO_STOCK": [],
            "EQUITY": [],
        }

        self._hourly_index_directional: list[tuple[float, str]] = []

        self._hourly_fno_stock_directional: list[tuple[float, str]] = []

        self._cycle_quotes_cache: dict[str, Any] = {}

        self._cycle_quotes_ts: float = 0.0

        self._synthetic_quote_symbols: set[str] = set()
        self._cycle_quotes_lock = threading.Lock()
        self._cycle_quotes_ttl = 60.0  # 60s cycle cache
        self._prioritized_targets_cache: list[str] = []
        self._prioritized_targets_ts: float = 0.0
        self._prioritized_targets_lock = threading.RLock()
        self._prioritized_targets_ttl: float = 30.0  # 30s cache for target ranking
        self._prioritized_targets_index_allowed: Optional[bool] = None
        self._prioritized_targets_profile: Optional[str] = None
        self._directional_quarantine: dict[str, tuple[float, str]] = {}
        self._directional_failure_history: dict[tuple[str, str], list[float]] = {}
        self._session_closing_warned_date: Optional[str] = None
        self._session_closing_warned_mcx_date: Optional[str] = None
        self._eod_session_reviewed_date: Optional[str] = None
        self._index_put_scan_counts: dict[str, int] = defaultdict(int)
        self._index_put_scan_date: Optional[str] = None

        self._winner_cooldowns: dict[tuple[str, str], float] = {}

        self._stopped_strike_quarantine: dict[str, float] = {}

        self._stream_subscribed_symbols: set[str] = set()

        self._stream_subscribed_lock = threading.Lock()

        self._evaluating_symbols: dict[str, dict[str, Any]] = {}

        self._evaluating_symbols_lock = threading.Lock()

        self._alpha_bus_consumer: Optional[Any] = None

        self._load()

        # Seed dispatched milestones and daily sector quotas from loaded state across restarts
        with self._lock:
            for a in self._alerts:
                aid = getattr(a, "alert_id", "")
                sym = getattr(a, "symbol", "")
                atype = getattr(a, "alert_type", "")
                csym = getattr(a, "contract_symbol", "") or ""
                c_tag = csym if csym else sym
                if getattr(a, "in_flight_warning_sent", False) or a.stage == "IN_FLIGHT_WARNING":
                    self._dispatched_milestones.add(f"{sym}:{aid}:IN_FLIGHT_WARNING")
                    self._dispatched_milestones.add(f"{c_tag}:{aid}:IN_FLIGHT_WARNING")
                if a.is_invalidated or a.stage == "INVALIDATED":
                    if aid:
                        self._dispatched_milestones.add(f"{aid}:TERMINAL_EXIT")
                    self._dispatched_milestones.add(f"{sym}:{aid}:INVALIDATED")
                    self._dispatched_milestones.add(f"{c_tag}:{aid}:INVALIDATED")
                    self._dispatched_milestones.add(f"{sym}:{atype}:INVALIDATED")
                    self._dispatched_milestones.add(f"{c_tag}:{atype}:INVALIDATED")
                achieved = set(getattr(a, "achieved_milestones", []) or [])
                tstatus = getattr(a, "target_status", "") or ""
                astage = getattr(a, "stage", "") or ""
                if (
                    astage in ("RUNNER_EXIT", "PROFIT_SECURED", "BREAKEVEN_EXIT")
                    or "RUNNER_EXIT" in achieved
                    or tstatus in ("RUNNER_CLOSED", "RUNNER_EXIT", "PROFIT_SECURED")
                ):
                    if aid:
                        self._dispatched_milestones.add(f"{aid}:TERMINAL_EXIT")
                    self._dispatched_milestones.add(f"{sym}:{atype}:RUNNER_EXIT")
                    self._dispatched_milestones.add(f"{c_tag}:{aid}:RUNNER_EXIT")
                if (
                    "T0_5_ACHIEVED" in achieved
                    or astage in ("T0_5_ACHIEVED", "DE_RISK_0_5R")
                    or "T0_5" in tstatus
                    or "T0.5" in tstatus
                    or "TARGET_0_5" in tstatus
                ):
                    self._dispatched_milestones.add(f"{sym}:{atype}:T0_5")
                    self._dispatched_milestones.add(f"{c_tag}:{atype}:T0_5")
                    self._dispatched_milestones.add(f"{sym}:{aid}:T0_5")
                    self._dispatched_milestones.add(f"{c_tag}:{aid}:T0_5")
                if "T1_ACHIEVED" in achieved or astage == "T1_ACHIEVED" or "T1" in tstatus:
                    self._dispatched_milestones.add(f"{sym}:{atype}:T1")
                    self._dispatched_milestones.add(f"{c_tag}:{atype}:T1")
                    self._dispatched_milestones.add(f"{sym}:{aid}:T1")
                    self._dispatched_milestones.add(f"{c_tag}:{aid}:T1")
                if "T2_ACHIEVED" in achieved or astage == "T2_ACHIEVED" or "T2" in tstatus:
                    self._dispatched_milestones.add(f"{sym}:{atype}:T2")
                    self._dispatched_milestones.add(f"{c_tag}:{atype}:T2")
                    self._dispatched_milestones.add(f"{sym}:{aid}:T2")
                    self._dispatched_milestones.add(f"{c_tag}:{aid}:T2")
                if (
                    "FINAL_ACHIEVED" in achieved
                    or "TARGET_ACHIEVED" in achieved
                    or astage in ("TARGET_ACHIEVED", "COMPLETED")
                    or "FINAL" in tstatus
                ):
                    self._dispatched_milestones.add(f"{sym}:{atype}:FINAL")
                    self._dispatched_milestones.add(f"{c_tag}:{atype}:FINAL")
                    self._dispatched_milestones.add(f"{sym}:{aid}:FINAL")
                    self._dispatched_milestones.add(f"{c_tag}:{aid}:FINAL")

                # Seed winner cooldowns for index assets reaching target within the last 900s
                is_win_stage = (
                    "T1_ACHIEVED" in achieved
                    or astage in ("T1_ACHIEVED", "TARGET_ACHIEVED", "COMPLETED")
                    or "T1" in tstatus
                    or "FINAL" in tstatus
                )
                if is_win_stage and getattr(a, "direction", ""):
                    now_epoch = aae_facade().time.time()
                    a_ts = None
                    if getattr(a, "created_at", None):
                        try:
                            c_str = str(a.created_at).replace(" IST", "").strip()
                            a_dt = aae_facade().datetime.fromisoformat(c_str)
                            if a_dt.tzinfo is None:
                                a_dt = a_dt.replace(tzinfo=IST)
                            a_ts = a_dt.timestamp()
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                            )
                    if a_ts and (now_epoch - a_ts) < 900.0:
                        _raw_s = (getattr(a, "contract_symbol", "") or sym or "").upper()
                        for _idx_k in aae_facade()._INDEX_SYMS_SET:
                            if _idx_k in _raw_s:
                                self._winner_cooldowns[(_idx_k, a.direction.upper())] = a_ts
                                break

                # Seed sector daily cap ledger (UI: up to 5 per sector/day)
                is_stock_opt = (getattr(a, "segment", "") == "FNO_STOCK") or (
                    sym not in self._watched_indices
                    and atype in ("OPTIONS_MOMENTUM", "GAMMA_BLAST")
                )
                c_at = getattr(a, "created_at", "") or ""
                d_key = c_at.split(" ")[0] if " " in c_at else c_at[:10]
                sec = (getattr(a, "metrics", {}) or {}).get("sector_id")
                if not sec and sym not in self._watched_indices:
                    try:
                        from analysis.universe import get_stock_sector

                        sec, _ = get_stock_sector(sym)
                    except Exception:
                        sec = None
                if is_stock_opt and d_key and sec and sec != "index":
                    self._sector_daily_dispatched[d_key].add(sec)

                # Seed Telegram ledgers based on whether this alert was Telegram-dispatched
                if getattr(a, "telegram_dispatched", False):
                    seg_cl = getattr(a, "segment", "") or ""
                    is_idx_a = (
                        seg_cl == "FNO_INDEX"
                        or a.symbol in self._watched_indices
                        or any(
                            k in (a.contract_symbol or a.symbol).upper()
                            for k in (
                                "NIFTY",
                                "BANKNIFTY",
                                "MIDCP",
                                "SENSEX",
                                "FINNIFTY",
                                "BANKEX",
                            )
                        )
                    )
                    now_epoch = aae_facade().time.time()
                    a_epoch = None
                    a_time = None
                    if a.created_at:
                        try:
                            c_str = str(a.created_at).replace(" IST", "").strip()
                            a_dt = aae_facade().datetime.fromisoformat(c_str)
                            if a_dt.tzinfo is None:
                                a_dt = a_dt.replace(tzinfo=IST)
                            a_epoch = a_dt.timestamp()
                            a_time = a_dt.time()
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                            )
                    if is_idx_a:
                        if d_key:
                            self._daily_index_telegram[d_key] = (
                                self._daily_index_telegram.get(d_key, 0) + 1
                            )
                            a_half = (
                                "FIRST_HALF"
                                if (a_time and a_time < dtime(12, 30))
                                else "SECOND_HALF"
                            )
                            self._index_half_telegram[d_key][a_half] = (
                                self._index_half_telegram[d_key].get(a_half, 0) + 1
                            )
                        if a_epoch and (now_epoch - a_epoch) < 3600.0:
                            self._hourly_telegram_dispatches["INDEX"].append(a_epoch)
                            a_dir = (getattr(a, "direction", "") or "BULLISH").upper()
                            getattr(self, "_hourly_index_directional", []).append((a_epoch, a_dir))
                    else:
                        if d_key and sec and sec != "index":
                            sec_k = str(sec).lower()
                            self._sector_daily_telegram[d_key][sec_k] = (
                                self._sector_daily_telegram[d_key].get(sec_k, 0) + 1
                            )
                        if a_epoch and (now_epoch - a_epoch) < 3600.0:
                            self._hourly_telegram_dispatches["STOCKS"].append(a_epoch)
                            is_fno_a = (a.segment == "FNO_STOCK") or bool(
                                a.contract_symbol
                                and any(x in a.contract_symbol for x in ("CE", "PE"))
                            )
                            if is_fno_a:
                                self._hourly_telegram_dispatches.setdefault("FNO_STOCK", []).append(
                                    a_epoch
                                )
                                a_dir_stk = (getattr(a, "direction", "") or "BULLISH").upper()
                                getattr(self, "_hourly_fno_stock_directional", []).append(
                                    (a_epoch, a_dir_stk)
                                )
                            else:
                                self._hourly_telegram_dispatches.setdefault("EQUITY", []).append(
                                    a_epoch
                                )
                            if sec and sec != "index":
                                self._sector_hourly_telegram[str(sec).lower()].append(a_epoch)

        try:
            from engine.memory_guard import register_trim_callback

            register_trim_callback(self.trim_caches_for_memory_pressure)
        except Exception as exc_mem_reg:
            logger.debug(f"[AutoAlertEngine] Memory trim registration skipped: {exc_mem_reg}")

    def _extract_alert_index_keys_unlocked(self, alert: AutoAlert) -> tuple[str, str]:
        """Return (clean_symbol, underlying_root) keys for secondary alert indexes."""
        clean_sym = self._clean_sym(getattr(alert, "symbol", "") or "")
        metrics = getattr(alert, "metrics", None)
        raw_und = metrics.get("underlying") if isinstance(metrics, dict) else None
        und_key = self._clean_sym(str(raw_und)) if raw_und else ""
        if not und_key:
            idx_roots = aae_facade()._INDEX_SYMS_SET
            if clean_sym in idx_roots:
                und_key = clean_sym
            else:
                for root in idx_roots:
                    if clean_sym.startswith(root):
                        und_key = root
                        break
                if not und_key:
                    csym = str(getattr(alert, "contract_symbol", "") or "").upper()
                    for root in idx_roots:
                        if csym.startswith(root):
                            und_key = root
                            break
        return clean_sym, (und_key or clean_sym)

    def _rebuild_alert_indexes_unlocked(self) -> None:
        """Rebuild O(1) secondary lookup maps from `self._alerts` (caller holds self._lock)."""
        by_id: dict[str, AutoAlert] = {}
        by_sym: dict[str, list[AutoAlert]] = {}
        by_und: dict[str, list[AutoAlert]] = {}
        active_only: list[AutoAlert] = []
        for a in self._alerts:
            aid = getattr(a, "alert_id", None)
            if aid:
                by_id[aid] = a
            csym, und = self._extract_alert_index_keys_unlocked(a)
            if csym:
                by_sym.setdefault(csym, []).append(a)
            if und:
                by_und.setdefault(und, []).append(a)
            if csym and und != csym:
                by_und.setdefault(csym, []).append(a)
            if getattr(a, "is_active", True) and not getattr(a, "is_invalidated", False):
                active_only.append(a)
        self._active_by_id = by_id
        self._active_by_symbol = by_sym
        self._active_by_underlying = by_und
        self._active_alerts_cache = active_only
        self._sync_alert_index_watermark_unlocked()

    def _sync_alert_index_watermark_unlocked(self) -> None:
        self._indexed_alerts_list_id = id(self._alerts)
        self._indexed_alerts_count = len(self._alerts)
        if self._alerts:
            head, tail = self._alerts[0], self._alerts[-1]
            self._indexed_head_sig = (id(head), getattr(head, "alert_id", None))
            self._indexed_tail_sig = (id(tail), getattr(tail, "alert_id", None))
            try:
                self._indexed_head_ref = weakref.ref(head)
                self._indexed_tail_ref = weakref.ref(tail)
            except TypeError:
                self._indexed_head_ref = None
                self._indexed_tail_ref = None
        else:
            self._indexed_head_sig = (0, None)
            self._indexed_tail_sig = (0, None)
            self._indexed_head_ref = None
            self._indexed_tail_ref = None

    def _invalidate_alert_indexes_unlocked(self) -> None:
        """Reset secondary index structures and watermarks (used on full resets)."""
        for map_attr in ("_active_by_id", "_active_by_symbol", "_active_by_underlying"):
            m = getattr(self, map_attr, None)
            if isinstance(m, dict):
                m.clear()
        cache = getattr(self, "_active_alerts_cache", None)
        if isinstance(cache, list):
            cache.clear()
        self._indexed_alerts_count = -1
        self._indexed_alerts_list_id = -1
        self._indexed_head_sig = None
        self._indexed_tail_sig = None
        self._indexed_head_ref = None
        self._indexed_tail_ref = None

    def _ensure_alert_indexes_unlocked(self) -> None:
        """Lazy O(1) sync guard in case external code or tests mutated `self._alerts` directly."""
        if not hasattr(self, "_active_by_id"):
            self._rebuild_alert_indexes_unlocked()
            return
        if self._alerts:
            head, tail = self._alerts[0], self._alerts[-1]
            cur_head_sig = (id(head), getattr(head, "alert_id", None))
            cur_tail_sig = (id(tail), getattr(tail, "alert_id", None))
            href = getattr(self, "_indexed_head_ref", None)
            tref = getattr(self, "_indexed_tail_ref", None)
            head_alive_match = href is None or href() is head
            tail_alive_match = tref is None or tref() is tail
        else:
            cur_head_sig = (0, None)
            cur_tail_sig = (0, None)
            head_alive_match = True
            tail_alive_match = True
        if (
            id(self._alerts) != getattr(self, "_indexed_alerts_list_id", -1)
            or len(self._alerts) != getattr(self, "_indexed_alerts_count", -1)
            or cur_head_sig != getattr(self, "_indexed_head_sig", None)
            or cur_tail_sig != getattr(self, "_indexed_tail_sig", None)
            or not head_alive_match
            or not tail_alive_match
        ):
            self._rebuild_alert_indexes_unlocked()

    def _index_add_alert_unlocked(self, alert: AutoAlert, *, prepend: bool = True) -> None:
        """Insert a single alert into secondary indexes in O(1) (caller holds self._lock)."""
        self._ensure_alert_indexes_unlocked()
        aid = getattr(alert, "alert_id", None)
        if aid:
            self._active_by_id[aid] = alert
        csym, und = self._extract_alert_index_keys_unlocked(alert)
        for bucket_map, key in (
            (self._active_by_symbol, csym),
            (self._active_by_underlying, und),
            *(((self._active_by_underlying, csym),) if csym and und != csym else ()),
        ):
            if not key:
                continue
            lst = bucket_map.setdefault(key, [])
            if prepend:
                lst.insert(0, alert)
            else:
                lst.append(alert)
        if getattr(alert, "is_active", True) and not getattr(alert, "is_invalidated", False):
            if prepend:
                self._active_alerts_cache.insert(0, alert)
            else:
                self._active_alerts_cache.append(alert)
        self._sync_alert_index_watermark_unlocked()

    def _index_remove_alert_unlocked(self, alert: AutoAlert) -> None:
        """Remove a single alert from secondary indexes (caller holds self._lock)."""
        if not hasattr(self, "_active_by_id"):
            return
        aid = getattr(alert, "alert_id", None)
        if aid and self._active_by_id.get(aid) is alert:
            self._active_by_id.pop(aid, None)
        csym, und = self._extract_alert_index_keys_unlocked(alert)
        for bucket_map, key in (
            (self._active_by_symbol, csym),
            (self._active_by_underlying, und),
            *(((self._active_by_underlying, csym),) if csym and und != csym else ()),
        ):
            if key and key in bucket_map:
                bucket_map[key] = [a for a in bucket_map[key] if a is not alert]
                if not bucket_map[key]:
                    bucket_map.pop(key, None)
        self._active_alerts_cache = [a for a in self._active_alerts_cache if a is not alert]
        self._sync_alert_index_watermark_unlocked()

    def _get_alert_by_id_unlocked(self, alert_id: str) -> Optional[AutoAlert]:
        self._ensure_alert_indexes_unlocked()
        return self._active_by_id.get(alert_id)

    def _get_alerts_by_symbol_unlocked(self, clean_sym: str) -> list[AutoAlert]:
        self._ensure_alert_indexes_unlocked()
        return self._active_by_symbol.get(clean_sym, [])

    def _get_alerts_by_underlying_unlocked(self, und_sym: str) -> list[AutoAlert]:
        self._ensure_alert_indexes_unlocked()
        return self._active_by_underlying.get(und_sym, [])

    def _get_active_alerts_unlocked(self) -> list[AutoAlert]:
        self._ensure_alert_indexes_unlocked()
        return [
            a
            for a in self._active_alerts_cache
            if getattr(a, "is_active", True) and not getattr(a, "is_invalidated", False)
        ]
