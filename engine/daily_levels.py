"""
engine/daily_levels.py
──────────────────────
Centralized Pre-Market & Daily Reference Levels Engine.

Computes, maintains in memory (L1), and persists daily (L2) institutional
reference levels for Indian Markets (Indices & Equities):
  1. Previous Day Levels: PDH, PDL, PDC, PDO, ATR-14.
  2. Central Pivot Range (CPR): Pivot, TC, BC, Top, Bottom, Width %,
     Regime classification (NARROW_CPR, WIDE_CPR, AVERAGE_CPR).
  3. Camarilla Pivots: H5, H4, H3, L3, L4, L5.
  4. Classical Floor Pivots: R1, R2, R3, S1, S2, S3.
  5. Weekly Reference Levels: PWH, PWL, PWC.
  6. Pre-Market Indicative Auction Discovery (09:08–09:12 IST):
     - Indicative Open, Opening Gap Points, Gap %, Gap Classification
       (PRO_GAP_UP, PRO_GAP_DOWN, COMMON_GAP_UP, COMMON_GAP_DOWN, FLAT).
  7. Actionable Execution Blueprints with exact entry/exit/SL boundaries.

Provides sub-millisecond retrieval across detectors (index micro-scalp, swing inflections,
gap invalidation sentinel, etc.) eliminating redundant historical data fetching.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import numpy as np
import pandas as pd

from config.constants import IST
from config.paths import app_data_path
from engine.alert_identity import canonical_alert_symbol
from market.instruments import format_strike

logger = logging.getLogger("chanakya.engine.daily_levels")

BENCHMARK_INDICES = [
    "NIFTY",
    "BANKNIFTY",
    "FINNIFTY",
    "MIDCPNIFTY",
    "SENSEX",
    "BANKEX",
]

INDEX_INSTRUMENT_MAP: dict[str, str] = {
    "NIFTY": "NSE:NIFTY 50",
    "BANKNIFTY": "NSE:NIFTY BANK",
    "FINNIFTY": "NSE:NIFTY FIN SERVICE",
    "MIDCPNIFTY": "NSE:NIFTY MID SELECT",
    "SENSEX": "BSE:SENSEX",
    "BANKEX": "BSE:BANKEX",
    "NIFTYNXT50": "NSE:NIFTY NEXT 50",
    "NIFTY NEXT 50": "NSE:NIFTY NEXT 50",
    "NEXT50": "NSE:NIFTY NEXT 50",
}


@dataclass
class CPRGateResult:
    """Institutional Central Pivot Range (CPR) evaluation and safety gate result."""

    is_vetoed: bool = False
    veto_reason: Optional[str] = None
    is_narrow: bool = False
    is_wide: bool = False
    cpr_type: str = "NORMAL"  # NARROW | WIDE | NORMAL
    cpr_top: float = 0.0
    cpr_bottom: float = 0.0
    cpr_pivot: float = 0.0
    cpr_width_pct: float = 0.0
    cpr_data: dict[str, Any] = field(default_factory=dict)
    has_confluence: bool = False
    confluence_tag: Optional[str] = None


@dataclass
class DailyLevels:
    """Institutional Daily Reference Levels & Pre-Market Bias Data."""

    symbol: str
    canonical_symbol: str
    exchange: str
    session_date: str  # YYYY-MM-DD
    pdh: float
    pdl: float
    pdc: float
    pdo: float = 0.0
    atr_14: float = 0.0
    spot: float = 0.0
    cpr: dict[str, Any] = field(default_factory=dict)
    camarilla: dict[str, Any] = field(default_factory=dict)
    classic_pivots: dict[str, Any] = field(default_factory=dict)
    weekly: dict[str, Any] = field(default_factory=dict)
    monthly: dict[str, Any] = field(default_factory=dict)
    pre_open: dict[str, Any] = field(default_factory=dict)
    blueprint: dict[str, Any] = field(default_factory=dict)
    straddle: dict[str, Any] = field(default_factory=dict)
    virgin_cpr: dict[str, Any] = field(default_factory=dict)
    demand_blocks: list[dict[str, Any]] = field(default_factory=list)
    supply_blocks: list[dict[str, Any]] = field(default_factory=list)
    confluence_clusters: list[dict[str, Any]] = field(default_factory=list)
    updated_at: str = ""

    @property
    def atm_straddle_price(self) -> float:
        """Priced ATM Straddle (CE LTP + PE LTP) from nearest options chain."""
        return float(self.straddle.get("straddle_price", 0.0) or 0.0)

    @property
    def straddle_expected_high(self) -> float:
        """Upper boundary of expected move based on ATM Straddle."""
        return float(self.straddle.get("expected_high", 0.0) or 0.0)

    @property
    def straddle_expected_low(self) -> float:
        """Lower boundary of expected move based on ATM Straddle."""
        return float(self.straddle.get("expected_low", 0.0) or 0.0)

    @property
    def straddle_expansion_threshold(self) -> float:
        """Threshold where price move breaks out of expected noise into gamma expansion."""
        return float(self.straddle.get("expansion_threshold", 0.0) or 0.0)

    @property
    def pwh(self) -> float:
        """Previous Week High."""
        return float(self.weekly.get("pwh", 0.0) or 0.0)

    @property
    def pwl(self) -> float:
        """Previous Week Low."""
        return float(self.weekly.get("pwl", 0.0) or 0.0)

    @property
    def pwc(self) -> float:
        """Previous Week Close."""
        return float(self.weekly.get("pwc", 0.0) or 0.0)

    @property
    def pmh(self) -> float:
        """Previous Month High."""
        return float(self.monthly.get("pmh", 0.0) or 0.0)

    @property
    def pml(self) -> float:
        """Previous Month Low."""
        return float(self.monthly.get("pml", 0.0) or 0.0)

    @property
    def pmc(self) -> float:
        """Previous Month Close."""
        return float(self.monthly.get("pmc", 0.0) or 0.0)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def evaluate_cpr_gate(
        self,
        spot: float,
        direction: str = "BULLISH",
        boundary_proximity_pct: float = 0.0035,
    ) -> CPRGateResult:
        """Evaluates CPR overhead and core chop containment for this DailyLevels instance."""
        return evaluate_cpr_gate(
            symbol=self.canonical_symbol or self.symbol,
            spot=spot,
            direction=direction,
            dl=self,
            boundary_proximity_pct=boundary_proximity_pct,
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DailyLevels:
        return cls(
            symbol=data.get("symbol", ""),
            canonical_symbol=data.get("canonical_symbol", ""),
            exchange=data.get("exchange", "NSE"),
            session_date=data.get("session_date", ""),
            pdh=float(data.get("pdh", 0.0)),
            pdl=float(data.get("pdl", 0.0)),
            pdc=float(data.get("pdc", 0.0)),
            pdo=float(data.get("pdo", 0.0)),
            atr_14=float(data.get("atr_14", 0.0)),
            spot=float(data.get("spot", 0.0)),
            cpr=data.get("cpr") or {},
            camarilla=data.get("camarilla") or {},
            classic_pivots=data.get("classic_pivots") or {},
            weekly=data.get("weekly") or {},
            monthly=data.get("monthly") or {},
            pre_open=data.get("pre_open") or {},
            blueprint=data.get("blueprint") or {},
            straddle=data.get("straddle") or {},
            virgin_cpr=data.get("virgin_cpr") or {},
            demand_blocks=data.get("demand_blocks") or [],
            supply_blocks=data.get("supply_blocks") or [],
            confluence_clusters=data.get("confluence_clusters") or [],
            updated_at=data.get("updated_at", ""),
        )


class DailyLevelsStore:
    """
    Thread-safe Two-Tier Daily Levels Repository:
      - L1 In-Memory Fast Lookup: < 0.01 ms
      - L2 Daily File Persistence: data/daily_levels/{YYYY-MM-DD}.json
    """

    def __init__(self, persist_dir: Optional[Path] = None):
        self._lock = threading.RLock()
        self._memory_cache: dict[str, DailyLevels] = {}  # key: f"{session_date}:{canonical_symbol}"
        self._disk_loaded_sigs: dict[str, tuple[float, Optional[tuple[str, int]]]] = {}
        if persist_dir:
            self._persist_dir = Path(persist_dir)
        elif os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ:
            self._persist_dir = app_data_path("daily_levels")
            self._persist_dir.mkdir(parents=True, exist_ok=True)
        else:
            self._persist_dir = app_data_path("daily_levels")
            self._persist_dir.mkdir(parents=True, exist_ok=True)

        # Automatically purge stale historical session caches and load today's persisted levels
        is_test_env = (
            os.environ.get("CHANAKYA_TESTING") == "1"
            or os.environ.get("DEPLOY_MODE") == "test"
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )
        if not is_test_env:
            self.purge_stale_sessions(max_age_days=5)
        today_str = self._get_today_session_date()
        self.load_from_disk(today_str)

    @property
    def lock(self) -> threading.RLock:
        """Public lock accessor for cache registry observers."""
        return self._lock

    def _store_in_memory_cache(self, cache_key: str, dl: DailyLevels) -> None:
        """Store DailyLevels in memory cache with bounded capacity."""
        if len(self._memory_cache) >= 500:
            keys_to_drop = list(self._memory_cache.keys())[:100]
            for k in keys_to_drop:
                self._memory_cache.pop(k, None)
        self._memory_cache[cache_key] = dl

    def _get_today_session_date(self) -> str:
        return datetime.now(IST).strftime("%Y-%m-%d")

    def _get_file_path(self, session_date: str) -> Path:
        return self._persist_dir / f"daily_levels_{session_date}.json"

    def purge_stale_sessions(self, max_age_days: int = 5) -> int:
        """
        Purges memory cache and disk files older than max_age_days from today.
        Prevents cross-session stale cache bleed and memory accumulation.
        """
        today_date = datetime.now(IST).date()
        purged_mem = 0
        with self._lock:
            keys_to_remove = []
            for k in list(self._memory_cache.keys()):
                parts = k.split(":")
                if len(parts) >= 2:
                    try:
                        k_date = datetime.strptime(parts[0], "%Y-%m-%d").date()
                        if (today_date - k_date).days > max_age_days or (
                            today_date - k_date
                        ).days < 0:
                            keys_to_remove.append(k)
                    except Exception:
                        keys_to_remove.append(k)
            for k in keys_to_remove:
                self._memory_cache.pop(k, None)
                purged_mem += 1

        try:
            if hasattr(self, "_persist_dir") and self._persist_dir.exists():
                for p in self._persist_dir.glob("daily_levels_*.json"):
                    stem = p.stem.replace("daily_levels_", "")
                    try:
                        f_date = datetime.strptime(stem, "%Y-%m-%d").date()
                        if (today_date - f_date).days > max_age_days or (
                            today_date - f_date
                        ).days < 0:
                            p.unlink(missing_ok=True)
                    except Exception as e_purge:
                        logger.debug(f"[DailyLevels] Disk purge file parse error: {e_purge}")
        except Exception as e:
            logger.debug(f"[DailyLevels] Disk purge note: {e}")

        return purged_mem

    def get_levels(
        self,
        symbol: str,
        session_date: Optional[str] = None,
        compute_if_missing: bool = True,
    ) -> Optional[DailyLevels]:
        """
        Retrieves daily levels for a given symbol.
        Checks L1 in-memory cache first, then disk L2, and optionally computes on-demand.
        """
        clean = canonical_alert_symbol(symbol)
        s_date = session_date or self._get_today_session_date()
        cache_key = f"{s_date}:{clean}"

        with self._lock:
            if cache_key in self._memory_cache:
                dl = self._memory_cache[cache_key]
                if dl.pdh > 0 and dl.pdl > 0 and dl.pdc > 0:
                    return dl

        # Try loading from disk if not yet in memory
        self.load_from_disk(s_date)
        with self._lock:
            if cache_key in self._memory_cache:
                dl = self._memory_cache[cache_key]
                if dl.pdh > 0 and dl.pdl > 0 and dl.pdc > 0:
                    return dl

        if compute_if_missing:
            return self.compute_and_store(symbol=clean, session_date=s_date)

        return None

    def compute_and_store(
        self,
        symbol: str,
        exchange: Optional[str] = None,
        session_date: Optional[str] = None,
        persist: bool = True,
        preloaded_quote: Any = None,
        preloaded_df: Optional[pd.DataFrame] = None,
    ) -> Optional[DailyLevels]:
        """
        Computes previous day levels, CPR, Camarilla, Classical, Weekly, and Blueprint.
        Stores in L1 memory and persists to L2 disk file.
        """
        clean = canonical_alert_symbol(symbol)
        s_date = session_date or self._get_today_session_date()
        exch = exchange if exchange else ("BSE" if clean in ("SENSEX", "BANKEX") else "NSE")

        from market.history import get_ohlcv
        from market.quotes import get_quote

        # 1. Fetch quote for LTP & Prev Close
        inst = INDEX_INSTRUMENT_MAP.get(clean, f"{exch}:{clean}")
        if preloaded_quote is not None:
            q = preloaded_quote
        elif s_date == self._get_today_session_date():
            quotes = get_quote([inst])
            q = quotes.get(inst) or quotes.get(f"{exch}:{clean}") or quotes.get(clean)
        else:
            q = None

        ltp = float(getattr(q, "last_price", 0.0) or getattr(q, "ltp", 0.0) or 0.0) if q else 0.0
        prev_close_q = float(getattr(q, "close", 0.0) or 0.0) if q else 0.0

        # 2. Daily OHLCV to extract historical completed PDH, PDL, PDC, PDO
        pdh, pdl, pdc, pdo = 0.0, 0.0, prev_close_q, 0.0
        atr_14 = 0.0

        try:
            if preloaded_df is not None and not preloaded_df.empty:
                df_day = preloaded_df
            else:
                df_day = get_ohlcv(clean, exchange=exch, interval="day", days=100)
            if df_day is not None and len(df_day) >= 2:
                col_h = "high" if "high" in df_day.columns else "High"
                col_l = "low" if "low" in df_day.columns else "Low"
                col_c = "close" if "close" in df_day.columns else "Close"
                col_o = "open" if "open" in df_day.columns else "Open"

                # Parse target session date
                try:
                    s_dt = datetime.strptime(s_date, "%Y-%m-%d").date()
                except Exception:
                    s_dt = datetime.now(IST).date()

                # Exclude session-date bar and any post-session future bars so simulated/local clocks
                # never fail Rule 11 provenance check due to future-dated trailing bars in history.
                try:
                    _idx_dates = [
                        (
                            idx_v.date()
                            if hasattr(idx_v, "date")
                            else datetime.strptime(str(idx_v)[:10], "%Y-%m-%d").date()
                        )
                        for idx_v in df_day.index
                    ]
                    _hist_mask = [d_v < s_dt for d_v in _idx_dates]
                    if any(_hist_mask):
                        df_hist = df_day.loc[_hist_mask]
                    else:
                        df_hist = df_day
                except Exception:
                    df_hist = df_day

                bar_dt = df_hist.index[-1]
                bar_dt_str = (
                    bar_dt.strftime("%Y-%m-%d") if hasattr(bar_dt, "strftime") else str(bar_dt)[:10]
                )
                try:
                    bar_date = datetime.strptime(bar_dt_str, "%Y-%m-%d").date()
                    bar_age_days = (s_dt - bar_date).days
                except Exception:
                    bar_age_days = 999

                # Reject bars older than 5 calendar days (e.g. from months ago) or future dates
                is_test_env = (
                    os.environ.get("CHANAKYA_TESTING") == "1"
                    or os.environ.get("DEPLOY_MODE") == "test"
                    or ("PYTEST_CURRENT_TEST" in os.environ)
                )
                if not is_test_env and (bar_age_days > 5 or bar_age_days < 0):
                    if preloaded_df is not None:
                        logger.info(
                            f"[DailyLevels] Preloaded daily bar for {clean} is stale "
                            f"(bar date {bar_dt_str}, {bar_age_days}d old relative to {s_date}); "
                            "attempting fresh OHLCV recovery."
                        )
                    else:
                        logger.warning(
                            f"[DailyLevels] Stale historical daily bar for {clean}: "
                            f"bar date {bar_dt_str} is {bar_age_days} days old relative to session {s_date}. "
                            f"Rejecting stale OHLCV (Rule 11 Data Provenance)."
                        )
                    df_day = None
                else:
                    pdh = float(df_hist[col_h].iloc[-1])
                    pdl = float(df_hist[col_l].iloc[-1])
                    pdc = float(df_hist[col_c].iloc[-1])
                    pdo = float(df_hist[col_o].iloc[-1])
                    df_day = df_hist

                    # Compute ATR-14
                    if len(df_day) >= 15:
                        tr1 = df_day[col_h] - df_day[col_l]
                        tr2 = (df_day[col_h] - df_day[col_c].shift()).abs()
                        tr3 = (df_day[col_l] - df_day[col_c].shift()).abs()
                        tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
                        atr_14 = float(tr.rolling(14).mean().iloc[-1])
        except Exception as e:
            logger.debug(f"[DailyLevels] OHLCV fetch error for {clean}: {e}")

        # Parse target session date if not already parsed
        try:
            s_dt = datetime.strptime(s_date, "%Y-%m-%d").date()
        except Exception:
            s_dt = datetime.now(IST).date()

        # Sanity check against stale daily OHLCV bars (Rule 11 Data Provenance)
        # For index benchmarks, intraday spot diverges < 5% from PDC except in severe circuit halts.
        # For individual equities / stock F&O, earnings/breakouts routinely move 5% - 20%.
        # Reject if divergence exceeds threshold (5% for index, 22% for stocks) to prevent distorted pivots.
        is_index_sym = clean in INDEX_INSTRUMENT_MAP or "INDEX" in clean
        max_allowed_div = 0.05 if is_index_sym else 0.22
        if ltp > 0 and pdc > 0:
            divergence = abs(ltp - pdc) / ltp
            if divergence > max_allowed_div:
                logger.warning(
                    f"[DailyLevels] Daily bar close {pdc} diverges from live LTP {ltp} "
                    f"by {divergence * 100:.1f}% (>{max_allowed_div * 100:.1f}%) for {clean}. "
                    f"Rejecting stale levels to prevent distorted pivots (Rule 11)."
                )
                pdh, pdl, pdc, pdo = 0.0, 0.0, 0.0, 0.0

        if pdh <= 0 or pdl <= 0 or pdc <= 0:
            # Fallback 1: If preloaded batch was stale/divergent, attempt fresh direct OHLCV fetch
            if preloaded_df is not None:
                try:
                    fresh_df = get_ohlcv(clean, exchange=exch, interval="day", days=100)
                    if fresh_df is not None and len(fresh_df) >= 2:
                        col_h = "high" if "high" in fresh_df.columns else "High"
                        col_l = "low" if "low" in fresh_df.columns else "Low"
                        col_c = "close" if "close" in fresh_df.columns else "Close"
                        col_o = "open" if "open" in fresh_df.columns else "Open"

                        try:
                            _f_idx_dates = [
                                (
                                    idx_v.date()
                                    if hasattr(idx_v, "date")
                                    else datetime.strptime(str(idx_v)[:10], "%Y-%m-%d").date()
                                )
                                for idx_v in fresh_df.index
                            ]
                            _f_hist_mask = [d_v < s_dt for d_v in _f_idx_dates]
                            fresh_hist = (
                                fresh_df.loc[_f_hist_mask] if any(_f_hist_mask) else fresh_df
                            )
                        except Exception:
                            fresh_hist = fresh_df

                        last_dt = fresh_hist.index[-1]
                        last_dt_str = (
                            last_dt.strftime("%Y-%m-%d")
                            if hasattr(last_dt, "strftime")
                            else str(last_dt)[:10]
                        )
                        try:
                            fresh_age = (
                                s_dt - datetime.strptime(last_dt_str, "%Y-%m-%d").date()
                            ).days
                        except Exception:
                            fresh_age = 999
                        is_test_fb = (
                            os.environ.get("CHANAKYA_TESTING") == "1"
                            or os.environ.get("DEPLOY_MODE") == "test"
                            or ("PYTEST_CURRENT_TEST" in os.environ)
                        )
                        if not is_test_fb and (fresh_age > 5 or fresh_age < 0):
                            logger.warning(
                                f"[DailyLevels] Stale historical daily bar for {clean}: "
                                f"fallback bar date {last_dt_str} is {fresh_age} days old relative to session {s_date}. "
                                f"Rejecting stale OHLCV (Rule 11 Data Provenance)."
                            )
                        else:
                            f_pdc = float(fresh_hist[col_c].iloc[-1])
                            if ltp <= 0 or abs(ltp - f_pdc) / ltp <= max_allowed_div:
                                pdh = float(fresh_hist[col_h].iloc[-1])
                                pdl = float(fresh_hist[col_l].iloc[-1])
                                pdc = f_pdc
                                pdo = float(fresh_hist[col_o].iloc[-1])
                                df_day = fresh_hist
                                if len(fresh_hist) >= 15:
                                    tr1 = fresh_hist[col_h] - fresh_hist[col_l]
                                    tr2 = (fresh_hist[col_h] - fresh_hist[col_c].shift()).abs()
                                    tr3 = (fresh_hist[col_l] - fresh_hist[col_c].shift()).abs()
                                    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
                                    atr_14 = float(tr.rolling(14).mean().iloc[-1])
                                logger.info(
                                    f"[DailyLevels] Successfully recovered levels for {clean} via direct OHLCV fallback (pdc={pdc})"
                                )
                except Exception as e_fb:
                    logger.debug(f"[DailyLevels] Direct OHLCV fallback notice for {clean}: {e_fb}")

            # Fallback 2: Check previous persisted daily levels if available in memory cache,
            # verifying session recency (within 5 days) and spot coherence (<=5% divergence).
            if pdh <= 0 or pdl <= 0 or pdc <= 0:
                with self._lock:
                    for k, v in self._memory_cache.items():
                        if k.endswith(f":{clean}") and v.pdh > 0 and v.pdl > 0 and v.pdc > 0:
                            parts = k.split(":")
                            cached_date_str = parts[0]
                            try:
                                cached_date = datetime.strptime(cached_date_str, "%Y-%m-%d").date()
                                cache_age = (s_dt - cached_date).days
                            except Exception:
                                cache_age = 999
                            is_test_env = (
                                os.environ.get("CHANAKYA_TESTING") == "1"
                                or os.environ.get("DEPLOY_MODE") == "test"
                                or ("PYTEST_CURRENT_TEST" in os.environ)
                            )
                            if is_test_env or (0 <= cache_age <= 5):
                                if ltp <= 0 or abs(ltp - v.pdc) / ltp <= max_allowed_div:
                                    pdh, pdl, pdc = v.pdh, v.pdl, v.pdc
                                    pdo = v.pdo
                                    atr_14 = v.atr_14
                                    break

        # Fail-closed: Never fabricate arbitrary synthetic price ranges (Rule 11 Invariant)
        if pdh <= 0 or pdl <= 0 or pdc <= 0:
            logger.warning(
                f"[DailyLevels] Incomplete or stale daily data for {clean}: pdh={pdh}, pdl={pdl}, pdc={pdc}. "
                f"Returning None to avoid fabricating synthetic levels (Rule 11)."
            )
            return None

        # 3. Weekly & Monthly Reference Levels derived deterministically from real daily bars
        pwh, pwl, pwc = 0.0, 0.0, 0.0
        pmh, pml, pmc = 0.0, 0.0, 0.0

        if df_day is not None and len(df_day) >= 5:
            try:
                # Ensure DatetimeIndex for clean pandas resampling
                df_resample = df_day.copy()
                if not isinstance(df_resample.index, pd.DatetimeIndex):
                    df_resample.index = pd.to_datetime(df_resample.index)

                col_map = {col_o: "first", col_h: "max", col_l: "min", col_c: "last"}
                if "volume" in df_resample.columns:
                    col_map["volume"] = "sum"
                elif "Volume" in df_resample.columns:
                    col_map["Volume"] = "sum"

                # 3a. Weekly OHLCV (Friday-ending weeks) — select strictly completed prior week
                df_wk = df_resample.resample("W-FRI").agg(col_map).dropna()
                if len(df_wk) >= 1:
                    _ref_d = df_resample.index[-1].date()
                    _wk_idx = -2 if (len(df_wk) >= 2 and df_wk.index[-1].date() >= _ref_d) else -1
                    # If df_resample already ends on Friday/prior completed week, take the last completed bucket
                    if _wk_idx == -2 and _ref_d.weekday() == 4:
                        _wk_idx = -1
                    pwh = float(df_wk[col_h].iloc[_wk_idx])
                    pwl = float(df_wk[col_l].iloc[_wk_idx])
                    pwc = float(df_wk[col_c].iloc[_wk_idx])

                # 3b. Monthly OHLCV (Month-End) — select strictly completed prior month
                freq_month = "ME"
                try:
                    df_mo = df_resample.resample(freq_month).agg(col_map).dropna()
                except ValueError:
                    df_mo = df_resample.resample("M").agg(col_map).dropna()

                if len(df_mo) >= 1:
                    _ref_ym = (df_resample.index[-1].year, df_resample.index[-1].month)
                    _today_ym = (datetime.now(IST).year, datetime.now(IST).month)
                    _mo_idx = -2 if (len(df_mo) >= 2 and _ref_ym == _today_ym) else -1
                    pmh = float(df_mo[col_h].iloc[_mo_idx])
                    pml = float(df_mo[col_l].iloc[_mo_idx])
                    pmc = float(df_mo[col_c].iloc[_mo_idx])
            except Exception as e_resample:
                logger.debug(f"[DailyLevels] Resampling error for {clean}: {e_resample}")

        # Fallback to broker weekly endpoint if resampling was unavailable
        if pwh <= 0:
            try:
                df_wk = get_ohlcv(clean, exchange=exch, interval="week", days=30)
                if df_wk is not None and len(df_wk) >= 2:
                    col_h = "high" if "high" in df_wk.columns else "High"
                    col_l = "low" if "low" in df_wk.columns else "Low"
                    col_c = "close" if "close" in df_wk.columns else "Close"
                    pwh = float(df_wk[col_h].iloc[-2])
                    pwl = float(df_wk[col_l].iloc[-2])
                    pwc = float(df_wk[col_c].iloc[-2])
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.daily_levels] Non-fatal exception suppressed: {e_suppressed}"
                )

        # 4. CPR (Central Pivot Range) Calculation
        cpr_pivot = (pdh + pdl + pdc) / 3.0
        cpr_bc = (pdh + pdl) / 2.0
        cpr_tc = (cpr_pivot - cpr_bc) + cpr_pivot
        cpr_top = max(cpr_tc, cpr_bc)
        cpr_bottom = min(cpr_tc, cpr_bc)
        cpr_width_pct = abs(cpr_tc - cpr_bc) / max(1.0, cpr_pivot) * 100.0

        is_index = clean in BENCHMARK_INDICES
        try:
            from engine.index_calibration import get_calibrated_cpr_thresholds

            narrow_thr, wide_thr = get_calibrated_cpr_thresholds(clean, is_index=is_index)
        except Exception:
            narrow_thr = (
                0.22 if clean in ("BANKNIFTY", "SENSEX", "BANKEX") else (0.15 if is_index else 0.25)
            )
            wide_thr = 0.35 if is_index else 0.60
        is_narrow = cpr_width_pct <= narrow_thr
        is_wide = cpr_width_pct >= wide_thr
        cpr_regime = (
            "NARROW_CPR (Trend Day Expected)"
            if is_narrow
            else ("WIDE_CPR (Range/Chop Expected)" if is_wide else "AVERAGE_CPR")
        )

        cpr_dict = {
            "tc": round(cpr_tc, 2),
            "pivot": round(cpr_pivot, 2),
            "bc": round(cpr_bc, 2),
            "top": round(cpr_top, 2),
            "bottom": round(cpr_bottom, 2),
            "width_pct": round(cpr_width_pct, 4),
            "is_narrow": is_narrow,
            "is_wide": is_wide,
            "regime": cpr_regime,
        }

        # 5. Camarilla Pivots Calculation
        cam_range = max(0.01, pdh - pdl)
        cam_h5 = round((pdh / max(0.01, pdl)) * pdc, 2)
        cam_h4 = round(pdc + (cam_range * 1.1 / 2.0), 2)
        cam_h3 = round(pdc + (cam_range * 1.1 / 4.0), 2)
        cam_l3 = round(pdc - (cam_range * 1.1 / 4.0), 2)
        cam_l4 = round(pdc - (cam_range * 1.1 / 2.0), 2)
        cam_l5 = round(max(0.0, pdc - (cam_h5 - pdc)), 2)

        camarilla_dict = {
            "h5": cam_h5,
            "h4": cam_h4,
            "h3": cam_h3,
            "l3": cam_l3,
            "l4": cam_l4,
            "l5": cam_l5,
            "range": round(cam_range, 2),
        }

        # 6. Classical Floor Pivots
        r1 = round((2.0 * cpr_pivot) - pdl, 2)
        s1 = round((2.0 * cpr_pivot) - pdh, 2)
        r2 = round(cpr_pivot + cam_range, 2)
        s2 = round(cpr_pivot - cam_range, 2)
        r3 = round(pdh + 2.0 * (cpr_pivot - pdl), 2)
        s3 = round(pdl - 2.0 * (pdh - cpr_pivot), 2)

        classic_dict = {
            "r1": r1,
            "r2": r2,
            "r3": r3,
            "s1": s1,
            "s2": s2,
            "s3": s3,
        }

        # 7. Pre-Open & Gap Analysis
        pre_open_dict = {
            "price": 0.0,
            "gap_points": 0.0,
            "gap_pct": 0.0,
            "gap_type": "UNKNOWN",
            "opening_bias": "NEUTRAL",
            "auction_settled": False,
        }
        # If live quote has open price during pre-market or open market
        curr_open = float(getattr(q, "open", 0.0) or 0.0) if q else 0.0
        if curr_open > 0 and pdc > 0:
            gap_pts = curr_open - pdc
            gap_pct = round((gap_pts / pdc) * 100.0, 3)
            if curr_open > pdh:
                gap_type = "PRO_GAP_UP (Above PDH)"
                opening_bias = "BULLISH"
            elif curr_open < pdl:
                gap_type = "PRO_GAP_DOWN (Below PDL)"
                opening_bias = "BEARISH"
            elif gap_pct >= 0.20:
                gap_type = "COMMON_GAP_UP"
                opening_bias = "MILD_BULLISH"
            elif gap_pct <= -0.20:
                gap_type = "COMMON_GAP_DOWN"
                opening_bias = "MILD_BEARISH"
            else:
                gap_type = "FLAT_OPEN"
                opening_bias = "RANGEBOUND"

            pre_open_dict = {
                "price": round(curr_open, 2),
                "gap_points": round(gap_pts, 2),
                "gap_pct": gap_pct,
                "gap_type": gap_type,
                "opening_bias": opening_bias,
                "auction_settled": True,
            }

        # 8. Actionable Execution Blueprint & Pre-Market Strike Pre-Calculation
        from market.symbol_master import get_strike_step

        spot_price = ltp if ltp > 0 else pdc
        strike_step = get_strike_step(clean, spot=spot_price)
        bull_strike = round(round(cam_h4 / strike_step) * strike_step, 2)
        if bull_strike == int(bull_strike):
            bull_strike = int(bull_strike)
        bear_strike = round(round(cam_l4 / strike_step) * strike_step, 2)
        if bear_strike == int(bear_strike):
            bear_strike = int(bear_strike)

        blueprint = {
            "trend_long": f"Buy CE on 5m close above H4 (₹{cam_h4:,.1f}) target H5 (₹{cam_h5:,.1f})",
            "trend_short": f"Buy PE on 5m close below L4 (₹{cam_l4:,.1f}) target L5 (₹{cam_l5:,.1f})",
            "reversal_long": f"Buy CE on bullish rejection wick at L3/PDL (₹{cam_l3:,.1f} - ₹{pdl:,.1f}) with tight SL",
            "reversal_short": f"Buy PE on bearish rejection wick at H3/PDH (₹{cam_h3:,.1f} - ₹{pdh:,.1f}) with tight SL",
            "bull_strike": bull_strike,
            "bear_strike": bear_strike,
            "bull_contract": f"{clean} {format_strike(bull_strike)} CE",
            "bear_contract": f"{clean} {format_strike(bear_strike)} PE",
            "h4_trigger": round(cam_h4, 1),
            "l4_trigger": round(cam_l4, 1),
            "h5_target": round(cam_h5, 1),
            "l5_target": round(cam_l5, 1),
            "no_chase_boundary": round(cam_h4 * 1.008, 1),
            "action_guidance": "Wait for spot to reach key boundaries. Never chase in chop zone between L3 and H3.",
        }

        weekly_dict = {
            "pwh": round(pwh, 2),
            "pwl": round(pwl, 2),
            "pwc": round(pwc, 2),
        }

        monthly_dict = {
            "pmh": round(pmh, 2),
            "pml": round(pml, 2),
            "pmc": round(pmc, 2),
        }

        now_iso = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

        # 9. Institutional ATM Straddle Price & Expected Move Boundaries
        straddle_dict: dict[str, Any] = {}
        is_test = (
            os.environ.get("CHANAKYA_TESTING") == "1"
            or os.environ.get("DEPLOY_MODE") == "test"
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )
        if (
            is_index or clean in ("RELIANCE", "HDFCBANK", "INFY", "ICICIBANK", "TCS")
        ) and not is_test:
            try:
                from market.options import get_atm_straddle_metrics

                s_metrics = get_atm_straddle_metrics(clean, spot=spot_price)
                if s_metrics:
                    straddle_dict = s_metrics.to_dict()
            except Exception as e_straddle:
                logger.debug(f"[DailyLevels] Straddle calculation note for {clean}: {e_straddle}")

        # 10. Untested Virgin CPR Detection across previous sessions
        virgin_cpr_data: dict[str, Any] = {}
        try:
            virgin_cpr_data = detect_virgin_cpr(
                symbol=clean,
                history_df=df_day,
                current_price=spot_price,
                session_date=s_date,
            )
            cpr_dict["virgin_cpr"] = virgin_cpr_data
        except Exception as e_vcpr:
            logger.debug(f"[DailyLevels] Virgin CPR calculation note for {clean}: {e_vcpr}")

        # 11. Institutional Confluence & Liquidity Blocks (Demand & Supply)
        demand_blocks: list[dict[str, Any]] = []
        supply_blocks: list[dict[str, Any]] = []
        clusters_all: list[dict[str, Any]] = []
        try:
            from analysis.confluence_engine import find_confluence_clusters

            bull_clusters = find_confluence_clusters(
                symbol=clean,
                ltp=spot_price,
                direction="BULLISH",
                df=df_day,
                chain=[] if is_test else None,
                exchange=exch,
            )
            bear_clusters = find_confluence_clusters(
                symbol=clean,
                ltp=spot_price,
                direction="BEARISH",
                df=df_day,
                chain=[] if is_test else None,
                exchange=exch,
            )
            demand_blocks = [c.to_dict() for c in (bull_clusters or [])]
            supply_blocks = [c.to_dict() for c in (bear_clusters or [])]
            clusters_all = demand_blocks + supply_blocks

            if demand_blocks:
                top_d = demand_blocks[0]
                blueprint["primary_demand_zone"] = [top_d["bottom"], top_d["top"]]
                blueprint["demand_block_summary"] = top_d.get("summary", "")
                blueprint["retest_stalk_long"] = (
                    f"Stalk Long on retest of Demand Block (₹{top_d['bottom']:,.1f} - ₹{top_d['top']:,.1f}) "
                    f"with volume dry-up (<0.85x) and rejection candle (Hammer/Engulfing/Strat 2-1-2)."
                )
            if supply_blocks:
                top_s = supply_blocks[0]
                blueprint["primary_supply_zone"] = [top_s["bottom"], top_s["top"]]
                blueprint["supply_block_summary"] = top_s.get("summary", "")
                blueprint["retest_stalk_short"] = (
                    f"Stalk Short on retest of Supply Block (₹{top_s['bottom']:,.1f} - ₹{top_s['top']:,.1f}) "
                    f"with volume dry-up (<0.85x) and rejection candle (Shooting Star/Engulfing/Strat 2-1-2)."
                )
            blueprint["breakout_retest_rule"] = (
                "Wait for displacement candle + quiet retest pullback (RVOL < 0.85x). Do NOT market-chase."
            )
        except Exception as e_conf:
            logger.debug(f"[DailyLevels] Confluence calculation note for {clean}: {e_conf}")

        dl = DailyLevels(
            symbol=clean,
            canonical_symbol=clean,
            exchange=exch,
            session_date=s_date,
            pdh=round(pdh, 2),
            pdl=round(pdl, 2),
            pdc=round(pdc, 2),
            pdo=round(pdo, 2),
            atr_14=round(atr_14, 2),
            spot=round(ltp, 2),
            cpr=cpr_dict,
            camarilla=camarilla_dict,
            classic_pivots=classic_dict,
            weekly=weekly_dict,
            monthly=monthly_dict,
            pre_open=pre_open_dict,
            straddle=straddle_dict,
            virgin_cpr=virgin_cpr_data,
            demand_blocks=demand_blocks,
            supply_blocks=supply_blocks,
            confluence_clusters=clusters_all,
            blueprint=blueprint,
            updated_at=now_iso,
        )

        cache_key = f"{s_date}:{clean}"
        with self._lock:
            self._store_in_memory_cache(cache_key, dl)

        if persist:
            self.save_to_disk(s_date)
        return dl

    def update_preopen(
        self,
        symbol: str,
        pre_open_price: float,
        session_date: Optional[str] = None,
    ) -> Optional[DailyLevels]:
        """
        Updates pre-market auction open price and re-evaluates gap classification.
        """
        if pre_open_price <= 0:
            return None
        clean = canonical_alert_symbol(symbol)
        s_date = session_date or self._get_today_session_date()
        dl = self.get_levels(clean, session_date=s_date, compute_if_missing=True)
        if not dl:
            return None

        gap_pts = pre_open_price - dl.pdc
        gap_pct = round((gap_pts / max(1.0, dl.pdc)) * 100.0, 3)

        if pre_open_price > dl.pdh:
            gap_type = "PRO_GAP_UP (Above PDH)"
            bias = "BULLISH"
        elif pre_open_price < dl.pdl:
            gap_type = "PRO_GAP_DOWN (Below PDL)"
            bias = "BEARISH"
        elif gap_pct >= 0.20:
            gap_type = "COMMON_GAP_UP"
            bias = "MILD_BULLISH"
        elif gap_pct <= -0.20:
            gap_type = "COMMON_GAP_DOWN"
            bias = "MILD_BEARISH"
        else:
            gap_type = "FLAT_OPEN"
            bias = "RANGEBOUND"

        dl.pre_open = {
            "price": round(pre_open_price, 2),
            "gap_points": round(gap_pts, 2),
            "gap_pct": gap_pct,
            "gap_type": gap_type,
            "opening_bias": bias,
            "auction_settled": True,
        }
        dl.updated_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

        cache_key = f"{s_date}:{clean}"
        with self._lock:
            self._store_in_memory_cache(cache_key, dl)

        self.save_to_disk(s_date)
        return dl

    def prime_universe(
        self,
        symbols: Optional[list[str]] = None,
        session_date: Optional[str] = None,
    ) -> dict[str, DailyLevels]:
        """
        Pre-computes and caches daily levels for benchmark indices and watchlist symbols
        using high-throughput batch OHLCV and batch quote retrieval.
        """
        from engine.eod_store import get_ohlcv_batch
        from market.quotes import get_quote

        target_syms = symbols or BENCHMARK_INDICES
        s_date = session_date or self._get_today_session_date()
        results: dict[str, DailyLevels] = {}

        # 1. High-throughput single-pass batch fetch of daily historical bars from SQLite L1/L2
        clean_syms = [canonical_alert_symbol(s) for s in target_syms]
        try:
            df_batch = get_ohlcv_batch(clean_syms, days=100)
        except Exception as e_batch:
            logger.warning(f"[DailyLevels] Batch OHLCV fetch failed: {e_batch}")
            df_batch = {}

        # 2. Batch fetch quotes in Fyers Prime chunks (250/call vs 50) to reduce REST calls 5x
        quote_map: dict[str, Any] = {}
        try:
            chunk_size = 250
            for i in range(0, len(clean_syms), chunk_size):
                chunk = clean_syms[i : i + chunk_size]
                chunk_insts = [INDEX_INSTRUMENT_MAP.get(s, f"NSE:{s}") for s in chunk]
                q_res = get_quote(chunk_insts)
                for k, v in q_res.items():
                    c_k = canonical_alert_symbol(k)
                    quote_map[c_k] = v
        except Exception as e_quotes:
            logger.debug(f"[DailyLevels] Batch quote fetch note: {e_quotes}")

        # 3. Compute and store in-memory for each symbol
        for sym in target_syms:
            clean = canonical_alert_symbol(sym)
            try:
                p_quote = quote_map.get(clean)
                p_df = df_batch.get(clean)
                dl = self.compute_and_store(
                    sym,
                    session_date=s_date,
                    persist=False,
                    preloaded_quote=p_quote,
                    preloaded_df=p_df,
                )
                if dl:
                    results[sym] = dl
            except Exception as e:
                logger.warning(f"[DailyLevels] Priming failed for {sym}: {e}")

        self.save_to_disk(s_date)
        return results

    def save_to_disk(self, session_date: Optional[str] = None) -> None:
        """Persists today's in-memory levels to daily JSON file with Windows file-lock resilience."""
        s_date = session_date or self._get_today_session_date()
        file_path = self._get_file_path(s_date)

        with self._lock:
            payload: dict[str, Any] = {}
            prefix = f"{s_date}:"
            for k, dl in self._memory_cache.items():
                if k.startswith(prefix):
                    clean = k[len(prefix) :]
                    payload[clean] = dl.to_dict()

            if not payload:
                return

            # Merge with any existing persisted entries on disk so bounded/memory-guard
            # cache evictions never overwrite or wipe previously primed symbols.
            disk_source = file_path if file_path.exists() else None
            sidecars = list(file_path.parent.glob(f"{file_path.stem}.side.*.json"))
            if sidecars:
                newest_side = max(sidecars, key=lambda p: p.stat().st_mtime)
                if not disk_source or newest_side.stat().st_mtime > disk_source.stat().st_mtime:
                    disk_source = newest_side
            if disk_source and disk_source.exists():
                try:
                    existing_disk = json.loads(disk_source.read_text(encoding="utf-8"))
                    if isinstance(existing_disk, dict) and existing_disk:
                        merged = dict(existing_disk)
                        merged.update(payload)
                        payload = merged
                except Exception as exc_merge:
                    logger.debug(
                        f"[DailyLevels] Disk merge skipped for {disk_source.name}: {exc_merge}"
                    )

            try:
                from engine.storage.atomic_json import atomic_write_json

                try:
                    atomic_write_json(
                        file_path,
                        payload,
                        indent=None,
                        compact=True,
                        ensure_ascii=False,
                        fsync=False,
                    )
                except (PermissionError, OSError) as pe:
                    side_path = file_path.with_suffix(f".side.{int(time.time())}.json")
                    atomic_write_json(
                        side_path,
                        payload,
                        indent=None,
                        compact=True,
                        ensure_ascii=False,
                        fsync=False,
                    )
                    logger.warning(
                        f"[DailyLevels] Atomic replace locked ({pe}); safely persisted {len(payload)} levels to sidecar {side_path.name}"
                    )
                else:
                    # Clean up any promoted sidecars left behind from prior sessions
                    for side_f in file_path.parent.glob(f"{file_path.stem}.side.*.json"):
                        try:
                            side_f.unlink(missing_ok=True)
                        except OSError as exc_side:
                            logger.debug(
                                f"[DailyLevels] Sidecar cleanup note for {side_f.name}: {exc_side}"
                            )
                logger.debug(f"[DailyLevels] Persisted {len(payload)} levels to {file_path}")
                if hasattr(self, "_disk_loaded_sigs"):
                    self._disk_loaded_sigs.pop(s_date, None)
            except Exception as e:
                logger.error(f"[DailyLevels] Failed saving levels to {file_path}: {e}")

    def load_from_disk(self, session_date: Optional[str] = None) -> int:
        """Loads levels from daily JSON file (or newest sidecar) into L1 in-memory cache."""
        s_date = session_date or self._get_today_session_date()
        file_path = self._get_file_path(s_date)

        # Avoid re-globbing and re-parsing unchanged daily JSON across 20+ per-cycle lookups
        loaded_sigs = getattr(self, "_disk_loaded_sigs", None)
        if loaded_sigs is not None:
            with self._lock:
                sig_entry = loaded_sigs.get(s_date)
                if sig_entry is not None:
                    checked_at, prev_sig = sig_entry
                    if prev_sig is None:
                        if (time.monotonic() - checked_at) < 5.0 and not file_path.exists():
                            return 0
                    elif Path(prev_sig[0]).exists():
                        try:
                            if Path(prev_sig[0]).stat().st_mtime_ns == prev_sig[1]:
                                return 0
                        except OSError as exc_stat:
                            logger.debug(f"[DailyLevels] Signature stat skipped: {exc_stat}")

        target_path = file_path if file_path.exists() else None
        sidecars = list(file_path.parent.glob(f"{file_path.stem}.side.*.json"))
        if sidecars:
            newest_sidecar = max(sidecars, key=lambda p: p.stat().st_mtime)
            if not target_path or newest_sidecar.stat().st_mtime > target_path.stat().st_mtime:
                target_path = newest_sidecar
                # Try promoting sidecar to primary
                try:
                    os.replace(newest_sidecar, file_path)
                    target_path = file_path
                except Exception as e_replace:
                    logger.debug("Failed replacing sidecar to %s: %s", file_path, e_replace)

        if not target_path or not target_path.exists():
            legacy_repo_path = Path("data/daily_levels") / f"daily_levels_{s_date}.json"
            if legacy_repo_path.exists():
                target_path = legacy_repo_path
            else:
                if loaded_sigs is not None:
                    with self._lock:
                        loaded_sigs[s_date] = (time.monotonic(), None)
                return 0

        try:
            with open(target_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            loaded_count = 0
            try:
                sig_mtime = target_path.stat().st_mtime_ns
            except OSError:
                sig_mtime = 0
            with self._lock:
                for clean_sym, d in data.items():
                    dl = DailyLevels.from_dict(d)
                    cache_key = f"{s_date}:{clean_sym}"
                    self._store_in_memory_cache(cache_key, dl)
                    loaded_count += 1
                if loaded_sigs is not None:
                    loaded_sigs[s_date] = (time.monotonic(), (str(target_path), sig_mtime))
            logger.info(
                f"[DailyLevels] Loaded {loaded_count} levels for {s_date} from {target_path.name}"
            )
            return loaded_count
        except Exception as e:
            logger.warning(f"[DailyLevels] Failed loading levels from {target_path}: {e}")
            return 0

    def get_all_for_today(self, session_date: Optional[str] = None) -> dict[str, DailyLevels]:
        """Returns all cached levels for today's session."""
        s_date = session_date or self._get_today_session_date()
        self.load_from_disk(s_date)
        prefix = f"{s_date}:"
        with self._lock:
            return {
                k[len(prefix) :]: dl for k, dl in self._memory_cache.items() if k.startswith(prefix)
            }

    def get_daily_levels(
        self, symbol: str, session_date: Optional[str] = None
    ) -> Optional[DailyLevels]:
        """Alias for get_levels to maintain unified API parity."""
        return self.get_levels(symbol, session_date=session_date)

    def clear_memory_cache(self) -> int:
        """Evicts all cached DailyLevels from RAM and resets disk-load signatures."""
        with self._lock:
            cnt = len(self._memory_cache)
            self._memory_cache.clear()
            if hasattr(self, "_disk_loaded_sigs") and isinstance(self._disk_loaded_sigs, dict):
                self._disk_loaded_sigs.clear()
            return cnt


# Global Singleton Instance
daily_levels_store = DailyLevelsStore()
DailyLevelsEngine = DailyLevelsStore  # Class alias for detector compatibility

try:
    from market.single_flight_cache import ObservableCacheAdapter as _ObservableCacheAdapter

    _DAILY_LEVELS_CACHE_ADAPTER = _ObservableCacheAdapter(
        name="daily_levels",
        kind="DailyLevelsStore",
        lock=daily_levels_store.lock,
        store_getter=lambda: daily_levels_store._memory_cache,
        max_size=2048,
        purge_fn=daily_levels_store.purge_stale_sessions,
    )
except Exception as _dl_obs_err:
    logger.debug(f"[engine.daily_levels] Cache registry adapter skipped: {_dl_obs_err}")


def get_daily_levels(symbol: str, session_date: Optional[str] = None) -> Optional[DailyLevels]:
    """Public helper to get daily levels with L1 in-memory caching and L2 persistence."""
    return daily_levels_store.get_levels(symbol, session_date=session_date)


def compute_daily_levels_from_prices(
    symbol: str,
    pdh: float,
    pdl: float,
    pdc: float,
    pdo: float = 0.0,
    atr_14: float = 0.0,
    session_date: str = "",
    exchange: str = "NSE",
) -> DailyLevels:
    """
    Computes institutional DailyLevels (CPR, Camarilla, Classical Floor Pivots)
    directly from previous session OHLC prices.
    Eliminates duplicate mathematical formulas and ad-hoc dictionary builders across detectors.
    """
    clean = canonical_alert_symbol(symbol)
    s_date = session_date or datetime.now(IST).strftime("%Y-%m-%d")

    # 1. CPR Calculation
    cpr_pivot = (pdh + pdl + pdc) / 3.0
    cpr_bc = (pdh + pdl) / 2.0
    cpr_tc = (cpr_pivot - cpr_bc) + cpr_pivot
    cpr_top = max(cpr_tc, cpr_bc)
    cpr_bottom = min(cpr_tc, cpr_bc)
    cpr_width_pct = abs(cpr_tc - cpr_bc) / max(1.0, cpr_pivot) * 100.0

    is_index = clean in BENCHMARK_INDICES
    try:
        from engine.index_calibration import get_calibrated_cpr_thresholds

        narrow_thr, wide_thr = get_calibrated_cpr_thresholds(clean, is_index=is_index)
    except Exception:
        narrow_thr = (
            0.22 if clean in ("BANKNIFTY", "SENSEX", "BANKEX") else (0.15 if is_index else 0.25)
        )
        wide_thr = 0.35 if is_index else 0.60
    is_narrow = cpr_width_pct <= narrow_thr
    is_wide = cpr_width_pct >= wide_thr
    cpr_type = "NARROW" if is_narrow else ("WIDE" if is_wide else "NORMAL")
    cpr_regime = (
        "NARROW_CPR (Trend Day Expected)"
        if is_narrow
        else ("WIDE_CPR (Range/Chop Expected)" if is_wide else "AVERAGE_CPR")
    )

    cpr_dict = {
        "tc": round(cpr_tc, 2),
        "pivot": round(cpr_pivot, 2),
        "bc": round(cpr_bc, 2),
        "top": round(cpr_top, 2),
        "bottom": round(cpr_bottom, 2),
        "cpr_top": round(cpr_top, 2),
        "cpr_bottom": round(cpr_bottom, 2),
        "width_pct": round(cpr_width_pct, 4),
        "cpr_width_pct": round(cpr_width_pct, 4),
        "is_narrow": is_narrow,
        "is_wide": is_wide,
        "cpr_type": cpr_type,
        "regime": cpr_regime,
    }

    # 2. Camarilla Pivots
    cam_range = max(0.01, pdh - pdl)
    cam_h5 = round((pdh / max(0.01, pdl)) * pdc, 2)
    cam_h4 = round(pdc + (cam_range * 1.1 / 2.0), 2)
    cam_h3 = round(pdc + (cam_range * 1.1 / 4.0), 2)
    cam_l3 = round(pdc - (cam_range * 1.1 / 4.0), 2)
    cam_l4 = round(pdc - (cam_range * 1.1 / 2.0), 2)
    cam_l5 = round(max(0.0, pdc - (cam_h5 - pdc)), 2)

    camarilla_dict = {
        "h5": cam_h5,
        "h4": cam_h4,
        "h3": cam_h3,
        "l3": cam_l3,
        "l4": cam_l4,
        "l5": cam_l5,
        "range": round(cam_range, 2),
    }

    # 3. Classical Floor Pivots
    r1 = round((2.0 * cpr_pivot) - pdl, 2)
    s1 = round((2.0 * cpr_pivot) - pdh, 2)
    r2 = round(cpr_pivot + cam_range, 2)
    s2 = round(cpr_pivot - cam_range, 2)
    r3 = round(pdh + 2.0 * (cpr_pivot - pdl), 2)
    s3 = round(pdl - 2.0 * (pdh - cpr_pivot), 2)

    classic_dict = {
        "r1": r1,
        "r2": r2,
        "r3": r3,
        "s1": s1,
        "s2": s2,
        "s3": s3,
    }

    return DailyLevels(
        symbol=symbol,
        canonical_symbol=clean,
        exchange=exchange,
        session_date=s_date,
        pdh=pdh,
        pdl=pdl,
        pdc=pdc,
        pdo=pdo,
        atr_14=atr_14,
        cpr=cpr_dict,
        camarilla=camarilla_dict,
        classic_pivots=classic_dict,
    )


def evaluate_cpr_gate(
    symbol: str,
    spot: float,
    direction: str = "BULLISH",
    dl: Optional[DailyLevels] = None,
    session_date: Optional[str] = None,
    boundary_proximity_pct: float = 0.0035,
    is_reversal: bool = False,
) -> CPRGateResult:
    """
    Universal Single Source of Truth (SSOT) CPR Overhead, Chop Containment & Confluence Gate.

    Eliminates duplicated CPR unpacking, threshold parsing, and boundary testing across detectors.

    Rules Enforced:
      1. Wide CPR Core Chop Containment:
         - Spot trapped strictly inside Wide CPR core [Bottom < spot < Top] -> VETO
      2. Wide CPR Boundary Wall Collision (Breakouts):
         - Bullish: Spot testing Wide CPR Bottom resistance from below (or Top from below) within boundary_proximity_pct -> VETO
         - Bearish: Spot testing Wide CPR Top support from above (or Bottom from above) within boundary_proximity_pct -> VETO
      3. Reversal Setups (is_reversal=True, e.g. SMT Sweep):
         - Bearish reversal at/above CPR Top is an institutional short rejection -> Confluence tag CPR_TOP_CONFLUENCE
         - Bullish reversal at/below CPR Bottom is an institutional spring -> Confluence tag CPR_BOTTOM_CONFLUENCE
      4. Narrow CPR Expansion:
         - Identifies high-momentum trending regime for conviction boosting.
    """
    clean_sym = canonical_alert_symbol(symbol)
    if dl is None:
        try:
            dl = get_daily_levels(clean_sym, session_date=session_date)
        except Exception as e_dl:
            logger.debug(f"[CPRGate] get_daily_levels failed for {clean_sym}: {e_dl}")
            return CPRGateResult()

    if not dl or not dl.cpr:
        return CPRGateResult()

    cpr_data = dict(dl.cpr)
    cpr_width_pct = float(cpr_data.get("width_pct", 0.0) or 0.0)
    cpr_top = float(cpr_data.get("top", 0.0) or cpr_data.get("tc", 0.0) or 0.0)
    cpr_bottom = float(cpr_data.get("bottom", 0.0) or cpr_data.get("bc", 0.0) or 0.0)
    cpr_pivot = float(cpr_data.get("pivot", 0.0) or 0.0)

    is_idx = clean_sym in BENCHMARK_INDICES
    try:
        from engine.index_calibration import get_calibrated_cpr_thresholds

        narrow_thr, wide_thr = get_calibrated_cpr_thresholds(clean_sym, is_index=is_idx)
    except Exception:
        narrow_thr = (
            0.22 if clean_sym in ("BANKNIFTY", "SENSEX", "BANKEX") else (0.15 if is_idx else 0.25)
        )
        wide_thr = 0.35 if is_idx else 0.60
    is_narrow = bool(cpr_data.get("is_narrow")) or (cpr_width_pct <= narrow_thr)
    is_wide = bool(cpr_data.get("is_wide")) or (cpr_width_pct >= wide_thr)
    cpr_type = str(
        cpr_data.get("cpr_type", "NARROW" if is_narrow else ("WIDE" if is_wide else "NORMAL"))
    )

    dir_upper = direction.upper()
    is_vetoed = False
    veto_reason = None
    has_confluence = False
    confluence_tag = None

    # Check extrema confluence for reversal setups (SMT Sweep, Pinbar, Spring, Upthrust)
    if spot > 0:
        if cpr_top > 0 and abs(spot - cpr_top) / max(1.0, spot) <= 0.0025:
            has_confluence = True
            confluence_tag = "CPR_TOP_CONFLUENCE"
        elif cpr_bottom > 0 and abs(spot - cpr_bottom) / max(1.0, spot) <= 0.0025:
            has_confluence = True
            confluence_tag = "CPR_BOTTOM_CONFLUENCE"
        else:
            v_cpr = getattr(dl, "virgin_cpr", None) or cpr_data.get("virgin_cpr") or {}
            if v_cpr.get("has_virgin_cpr"):
                nearest_m = v_cpr.get("nearest_magnet") or {}
                m_pivot = float(nearest_m.get("pivot", 0.0) or 0.0)
                if m_pivot > 0 and abs(spot - m_pivot) / max(1.0, spot) <= 0.0025:
                    has_confluence = True
                    confluence_tag = "VIRGIN_CPR_MAGNET_CONFLUENCE"

    if is_wide and cpr_bottom > 0 and cpr_top > 0 and spot > 0:
        # Core chop containment: spot is strictly inside the CPR range
        if cpr_bottom < spot < cpr_top:
            is_vetoed = True
            veto_reason = f"Spot ₹{spot:,.1f} trapped inside Wide CPR core [₹{cpr_bottom:,.1f} - ₹{cpr_top:,.1f}]"
        elif not is_reversal:
            if dir_upper in ("BULLISH", "LONG", "CE", "BUY"):
                hit_bottom = (
                    spot <= cpr_bottom
                    and (cpr_bottom - spot) / max(1.0, spot) <= boundary_proximity_pct
                )
                hit_top = (
                    spot < cpr_top and (cpr_top - spot) / max(1.0, spot) <= boundary_proximity_pct
                )
                if hit_bottom or hit_top:
                    hit_wall = cpr_bottom if hit_bottom else cpr_top
                    is_vetoed = True
                    veto_reason = f"Spot ₹{spot:,.1f} testing Wide CPR resistance ₹{hit_wall:,.1f} (Proximity < {boundary_proximity_pct * 100:.2f}%)"
            elif dir_upper in ("BEARISH", "SHORT", "PE", "SELL"):
                hit_top = (
                    spot >= cpr_top and (spot - cpr_top) / max(1.0, spot) <= boundary_proximity_pct
                )
                hit_bottom = (
                    spot > cpr_bottom
                    and (spot - cpr_bottom) / max(1.0, spot) <= boundary_proximity_pct
                )
                if hit_top or hit_bottom:
                    hit_wall = cpr_top if hit_top else cpr_bottom
                    is_vetoed = True
                    veto_reason = f"Spot ₹{spot:,.1f} testing Wide CPR support ₹{hit_wall:,.1f} (Proximity < {boundary_proximity_pct * 100:.2f}%)"

    return CPRGateResult(
        is_vetoed=is_vetoed,
        veto_reason=veto_reason,
        is_narrow=is_narrow,
        is_wide=is_wide,
        cpr_type=cpr_type,
        cpr_top=cpr_top,
        cpr_bottom=cpr_bottom,
        cpr_pivot=cpr_pivot,
        cpr_width_pct=cpr_width_pct,
        cpr_data=cpr_data,
        has_confluence=has_confluence,
        confluence_tag=confluence_tag,
    )


def detect_virgin_cpr(
    symbol: str,
    history_df: Optional[pd.DataFrame] = None,
    current_price: float = 0.0,
    lookback_days: int = 5,
    session_date: Optional[str] = None,
) -> dict[str, Any]:
    """
    Detects Untested / Virgin Central Pivot Ranges (Virgin CPR) across recent sessions.

    A Virgin CPR is defined as a historical completed session where the entire intraday price
    range [Low, High] NEVER touched or intersected the CPR corridor [CPR Bottom, CPR Top].
    Furthermore, subsequent completed sessions must NOT have traded through or filled that corridor.

    Because the Central Pivot Range represents institutional fair value, an untested corridor
    leaves high-density latent liquidity and acts as a powerful mean-reversion magnet.

    Returns:
        dict containing:
          - has_virgin_cpr: bool
          - virgin_cprs: list of active virgin CPR records (sorted by proximity)
          - nearest_magnet: dict of the closest active virgin CPR
          - magnet_target: float (pivot price of closest virgin CPR)
          - magnet_bias: "MAGNET_ABOVE" | "MAGNET_BELOW" | "AT_MAGNET" | None
          - distance_pts: float
          - distance_pct: float
          - summary: str
    """
    clean = canonical_alert_symbol(symbol)
    s_date = session_date or datetime.now(IST).strftime("%Y-%m-%d")

    df = history_df
    if df is None or df.empty:
        try:
            from market.history import get_ohlcv

            exch = "BSE" if clean in ("SENSEX", "BANKEX") else "NSE"
            df = get_ohlcv(clean, exchange=exch, interval="day", days=max(20, lookback_days + 15))
        except Exception as e:
            logger.debug(f"[VirginCPR] Could not fetch daily bars for {clean}: {e}")
            df = None

    if df is None or len(df) < 2:
        return {
            "has_virgin_cpr": False,
            "virgin_cprs": [],
            "nearest_magnet": None,
            "magnet_target": None,
            "magnet_bias": None,
            "distance_pts": 0.0,
            "distance_pct": 0.0,
            "summary": "Insufficient historical daily data for Virgin CPR detection.",
        }

    # Normalize column names
    col_h = "high" if "high" in df.columns else "High"
    col_l = "low" if "low" in df.columns else "Low"
    col_c = "close" if "close" in df.columns else "Close"

    if not all(k in df.columns for k in (col_h, col_l, col_c)):
        return {
            "has_virgin_cpr": False,
            "virgin_cprs": [],
            "nearest_magnet": None,
            "magnet_target": None,
            "magnet_bias": None,
            "distance_pts": 0.0,
            "distance_pct": 0.0,
            "summary": "Missing OHLC columns for Virgin CPR detection.",
        }

    # If the last bar represents today's incomplete session, exclude it
    last_dt = df.index[-1]
    last_dt_str = (
        last_dt.strftime("%Y-%m-%d") if hasattr(last_dt, "strftime") else str(last_dt)[:10]
    )
    completed_df = df.iloc[:-1] if last_dt_str == s_date and len(df) > 1 else df

    total_bars = len(completed_df)
    if total_bars < 2:
        return {
            "has_virgin_cpr": False,
            "virgin_cprs": [],
            "nearest_magnet": None,
            "magnet_target": None,
            "magnet_bias": None,
            "distance_pts": 0.0,
            "distance_pct": 0.0,
            "summary": "Insufficient completed daily bars for Virgin CPR detection.",
        }

    max_scan = min(lookback_days, total_bars - 1)
    active_virgin_cprs: list[dict[str, Any]] = []

    ref_price = current_price if current_price > 0 else float(completed_df[col_c].iloc[-1])

    # Scan backwards from yesterday (idx = total_bars - 1)
    for offset in range(1, max_scan + 1):
        target_idx = total_bars - offset
        if target_idx < 1:
            break

        # Day target_idx CPR is calculated from target_idx - 1
        prev_h = float(completed_df[col_h].iloc[target_idx - 1])
        prev_l = float(completed_df[col_l].iloc[target_idx - 1])
        prev_c = float(completed_df[col_c].iloc[target_idx - 1])

        p = (prev_h + prev_l + prev_c) / 3.0
        bc = (prev_h + prev_l) / 2.0
        tc = (p - bc) + p
        cpr_top = max(tc, bc)
        cpr_bottom = min(tc, bc)

        # On day target_idx: did price touch this CPR corridor?
        day_h = float(completed_df[col_h].iloc[target_idx])
        day_l = float(completed_df[col_l].iloc[target_idx])

        # Virgin condition: day's Low was strictly above CPR Top, OR day's High was strictly below CPR Bottom
        is_virgin_on_day = (day_l > cpr_top) or (day_h < cpr_bottom)
        if not is_virgin_on_day:
            continue

        # Day target_idx was virgin. Check if any subsequent completed day filled/touched it
        filled = False
        for sub_idx in range(target_idx + 1, total_bars):
            sub_h = float(completed_df[col_h].iloc[sub_idx])
            sub_l = float(completed_df[col_l].iloc[sub_idx])
            if sub_l <= cpr_top and sub_h >= cpr_bottom:
                filled = True
                break

        if filled:
            continue

        # Still virgin and untouched
        target_dt = completed_df.index[target_idx]
        target_dt_str = (
            target_dt.strftime("%Y-%m-%d")
            if hasattr(target_dt, "strftime")
            else str(target_dt)[:10]
        )

        if ref_price > cpr_top:
            m_bias = "MAGNET_BELOW"
            dist_pts = round(ref_price - p, 2)
        elif ref_price < cpr_bottom:
            m_bias = "MAGNET_ABOVE"
            dist_pts = round(p - ref_price, 2)
        else:
            m_bias = "AT_MAGNET"
            dist_pts = 0.0

        dist_pct = round((dist_pts / max(1.0, ref_price)) * 100.0, 3)

        active_virgin_cprs.append(
            {
                "session_date": target_dt_str,
                "age_days": offset,
                "pivot": round(p, 2),
                "tc": round(tc, 2),
                "bc": round(bc, 2),
                "top": round(cpr_top, 2),
                "bottom": round(cpr_bottom, 2),
                "status": "UNTOUCHED",
                "magnet_bias": m_bias,
                "distance_pts": dist_pts,
                "distance_pct": dist_pct,
            }
        )

    if not active_virgin_cprs:
        return {
            "has_virgin_cpr": False,
            "virgin_cprs": [],
            "nearest_magnet": None,
            "magnet_target": None,
            "magnet_bias": None,
            "distance_pts": 0.0,
            "distance_pct": 0.0,
            "summary": f"No active untested Virgin CPR found in the last {max_scan} sessions.",
        }

    # Sort by absolute distance to ref_price
    active_virgin_cprs.sort(key=lambda x: x["distance_pts"])
    nearest = active_virgin_cprs[0]

    return {
        "has_virgin_cpr": True,
        "virgin_cprs": active_virgin_cprs,
        "nearest_magnet": nearest,
        "magnet_target": nearest["pivot"],
        "magnet_bias": nearest["magnet_bias"],
        "distance_pts": nearest["distance_pts"],
        "distance_pct": nearest["distance_pct"],
        "summary": (
            f"Active Untested Virgin CPR ({nearest['session_date']}) at ₹{nearest['pivot']:,.1f} "
            f"[₹{nearest['bottom']:,.1f} - ₹{nearest['top']:,.1f}] serves as {nearest['magnet_bias'].replace('_', ' ').lower()} "
            f"({nearest['distance_pts']:,.1f} pts / {nearest['distance_pct']:.2f}% away)."
        ),
    }


def prime_daily_levels(symbols: Optional[list[str]] = None) -> dict[str, DailyLevels]:
    """Public helper to prime daily levels for all major benchmarks and symbols."""
    return daily_levels_store.prime_universe(symbols)


@dataclass(frozen=True)
class InstitutionalVolumeProfile:
    """Institutional Multi-Tier Volume Profile & Microstructure Breakdown."""

    bar_rvol: float  # Immediate breakout impulse RVOL (vs rolling 5-bar / 20-bar baseline)
    tod_rvol: float  # Time-of-Day cumulative RVOL vs 90-day institutional U-curve
    hybrid_rvol: float  # Calibrated institutional blend (0.60 impulse + 0.40 TOD)
    cvd_val: float  # Cumulative Volume Delta (net buying vs selling pressure)
    cvd_slope: float  # 5-bar CVD momentum trajectory
    cvd_divergence: str  # 'BULLISH_ABSORPTION' | 'BEARISH_EXHAUSTION' | 'NEUTRAL'
    volume_surge_confirmed: bool  # True if volume dynamics mathematically validate setup

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_institutional_volume_profile(
    df_5m: Optional[pd.DataFrame],
    df_daily: Optional[pd.DataFrame] = None,
    current_vol: Optional[float] = None,
    required_rvol: float = 1.4,
    direction: str = "BULLISH",
) -> InstitutionalVolumeProfile:
    """
    Computes unified multi-tier volume profile blending:
      1. Immediate 5-bar breakout impulse RVOL (detects instant explosive volume injections)
      2. 20-bar rolling baseline (sustained momentum)
      3. Time-of-Day (TOD) cumulative RVOL against institutional 90-day U-curve
      4. Cumulative Volume Delta (CVD) divergence (catches absorption traps & exhaustion blow-offs)
    """
    if df_5m is None or len(df_5m) < 2:
        return InstitutionalVolumeProfile(
            bar_rvol=1.0,
            tod_rvol=1.0,
            hybrid_rvol=1.0,
            cvd_val=0.0,
            cvd_slope=0.0,
            cvd_divergence="NEUTRAL",
            volume_surge_confirmed=False,
        )

    col_v = (
        "volume" if "volume" in df_5m.columns else ("Volume" if "Volume" in df_5m.columns else None)
    )
    if not col_v:
        return InstitutionalVolumeProfile(
            bar_rvol=1.0,
            tod_rvol=1.0,
            hybrid_rvol=1.0,
            cvd_val=0.0,
            cvd_slope=0.0,
            cvd_divergence="NEUTRAL",
            volume_surge_confirmed=False,
        )

    vols = df_5m[col_v].astype(float).values
    if len(vols) == 0 or vols.sum() <= 0:
        return InstitutionalVolumeProfile(
            bar_rvol=1.0,
            tod_rvol=1.0,
            hybrid_rvol=1.0,
            cvd_val=0.0,
            cvd_slope=0.0,
            cvd_divergence="NEUTRAL",
            volume_surge_confirmed=False,
        )

    latest_v = (
        float(current_vol) if (current_vol is not None and current_vol > 0) else float(vols[-1])
    )

    # 1. Immediate 5-bar impulse RVOL vs rolling 5-bar mean
    lookback_5 = min(5, len(vols) - 1)
    if lookback_5 >= 1:
        ma_5 = float(np.mean(vols[-lookback_5 - 1 : -1]))
    else:
        ma_5 = float(vols[0])
    impulse_rvol_5 = round(latest_v / max(1.0, ma_5), 2) if ma_5 > 0 else 1.0

    # 2. 20-bar baseline RVOL vs rolling 20-bar SMA on 5m
    lookback_20 = min(20, len(vols) - 1)
    if lookback_20 >= 1:
        ma_20 = float(np.mean(vols[-lookback_20 - 1 : -1]))
    else:
        ma_20 = float(vols[0])
    bar_rvol_20 = round(latest_v / max(1.0, ma_20), 2) if ma_20 > 0 else 1.0

    bar_rvol = max(impulse_rvol_5, bar_rvol_20)

    # 3. Time-of-Day (TOD) cumulative RVOL if df_daily is present
    tod_rvol = bar_rvol
    if df_daily is not None and len(df_daily) >= 10:
        col_vd = (
            "volume"
            if "volume" in df_daily.columns
            else ("Volume" if "Volume" in df_daily.columns else None)
        )
        if col_vd:
            d_vols = df_daily[col_vd].astype(float).values
            avg_daily_vol = (
                float(np.mean(d_vols[-20:])) if len(d_vols) >= 20 else float(np.mean(d_vols))
            )
            if avg_daily_vol > 0:
                from engine.index_calibration import get_empirical_tod_volume_fraction

                intraday_bars = len(df_5m)
                expected_tod_fraction = get_empirical_tod_volume_fraction(intraday_bars)
                expected_tod_vol = avg_daily_vol * expected_tod_fraction
                cum_today_vol = float(vols.sum())
                tod_rvol = round(cum_today_vol / max(1.0, expected_tod_vol), 2)

    # 4. Hybrid RVOL blend
    if tod_rvol != bar_rvol:
        hybrid_rvol = round(0.60 * bar_rvol + 0.40 * tod_rvol, 2)
    else:
        hybrid_rvol = bar_rvol

    # 5. CVD Microstructure & Divergence
    cvd_val, cvd_slope, cvd_divergence = calculate_intraday_cvd(df_5m)

    # 6. Institutional Surge Confirmation
    dir_clean = str(direction or "BULLISH").upper()
    confirmed = False
    if hybrid_rvol >= required_rvol:
        # Standard threshold cleared, verify against institutional absorption traps
        if dir_clean in ("BULLISH", "CALL", "LONG") and cvd_divergence == "BEARISH_EXHAUSTION":
            confirmed = False  # Retail chasing into smart money sell orders
        elif dir_clean in ("BEARISH", "PUT", "SHORT") and cvd_divergence == "BULLISH_ABSORPTION":
            confirmed = False  # Retail selling into smart money absorption
        else:
            confirmed = True
    elif impulse_rvol_5 >= max(2.0, required_rvol):
        # Explosive single-bar volume impulse (e.g. news breakout or opening gap fill)
        if dir_clean in ("BULLISH", "CALL", "LONG") and cvd_divergence != "BEARISH_EXHAUSTION":
            confirmed = True
        elif dir_clean in ("BEARISH", "PUT", "SHORT") and cvd_divergence != "BULLISH_ABSORPTION":
            confirmed = True

    return InstitutionalVolumeProfile(
        bar_rvol=bar_rvol,
        tod_rvol=tod_rvol,
        hybrid_rvol=hybrid_rvol,
        cvd_val=cvd_val,
        cvd_slope=cvd_slope,
        cvd_divergence=cvd_divergence,
        volume_surge_confirmed=confirmed,
    )


def calculate_intraday_rvol(
    df_5m: Optional[pd.DataFrame],
    df_daily: Optional[pd.DataFrame] = None,
    current_vol: Optional[float] = None,
) -> float:
    """
    Calculates genuine Relative Volume (RVOL) using real intraday volume bars.
    Combines Bar-Level Volume Expansion and Time-of-Day (TOD) Relative Volume.
    Returns verified RVOL (e.g. 1.85 for 1.85x volume).
    If volume data is completely absent or 0, returns 1.0 (unexpanded baseline)
    with no synthetic exaggeration.
    """
    prof = compute_institutional_volume_profile(df_5m, df_daily, current_vol)
    return prof.hybrid_rvol


def calculate_intraday_cvd(
    df_5m: Optional[pd.DataFrame],
) -> tuple[float, float, str]:
    """
    Computes OHLCV Close-Location-Value (CLV) volume-delta proxy (NOT tick-level CVD)
    and directional divergence tags ('BULLISH_ABSORPTION', 'BEARISH_EXHAUSTION', 'NEUTRAL').

    Provenance: OHLCV_CLV_PROXY — Delta_i = Volume_i * ((Close - Low) - (High - Close)) / max(0.01, High - Low).
    Returns neutral (0.0, 0.0, 'NEUTRAL') if volume series is missing or non-positive.
    """
    if df_5m is None or len(df_5m) < 3:
        return 0.0, 0.0, "NEUTRAL"

    col_h = "high" if "high" in df_5m.columns else "High"
    col_l = "low" if "low" in df_5m.columns else "Low"
    col_c = "close" if "close" in df_5m.columns else "Close"
    col_v = (
        "volume" if "volume" in df_5m.columns else ("Volume" if "Volume" in df_5m.columns else None)
    )

    if not all(k in df_5m.columns for k in (col_h, col_l, col_c)) or not col_v:
        return 0.0, 0.0, "NEUTRAL"

    highs = df_5m[col_h].astype(float).values
    lows = df_5m[col_l].astype(float).values
    closes = df_5m[col_c].astype(float).values
    volumes = df_5m[col_v].astype(float).values
    if float(np.nansum(np.clip(volumes, 0.0, None))) <= 0.0:
        return 0.0, 0.0, "NEUTRAL"

    ranges = np.maximum(0.01, highs - lows)
    # Price close relative to bar extremes: -1.0 at absolute low, +1.0 at absolute high
    bar_pos = ((closes - lows) - (highs - closes)) / ranges
    deltas = volumes * bar_pos
    cvd_series = np.cumsum(deltas)
    current_cvd = float(cvd_series[-1])

    # 5-bar slope
    lookback = min(5, len(cvd_series) - 1)
    slope = (
        float((cvd_series[-1] - cvd_series[-1 - lookback]) / float(lookback))
        if lookback > 0
        else 0.0
    )

    divergence = "NEUTRAL"
    if len(closes) >= 6:
        price_change = float(closes[-1] - closes[-6])
        cvd_change = float(cvd_series[-1] - cvd_series[-6])

        # Bullish Absorption: Price falling or flat, but CVD delta rising strongly
        if price_change <= 0 and cvd_change > 0:
            divergence = "BULLISH_ABSORPTION"
        # Bearish Exhaustion: Price rising or flat, but CVD delta falling strongly
        elif price_change >= 0 and cvd_change < 0:
            divergence = "BEARISH_EXHAUSTION"

    return round(current_cvd, 1), round(slope, 2), divergence


def get_daily_levels_store() -> DailyLevelsStore:
    """Return global DailyLevelsStore singleton."""
    return daily_levels_store


def clear_daily_levels_cache() -> int:
    """Evicts all cached DailyLevels from RAM. Used by memory_guard."""
    return get_daily_levels_store().clear_memory_cache()


def reset_all() -> int:
    """Uniform SSOT cache reset hook for tests and memory guard."""
    return clear_daily_levels_cache()


try:
    from engine.memory_guard import register_trim_callback

    register_trim_callback(clear_daily_levels_cache)
except Exception as e_suppressed:
    logger.debug(f"[engine.daily_levels] Memory guard registration suppressed: {e_suppressed}")


@dataclass
class InitialBalanceData:
    """Market Profile Initial Balance (IB) Quantification & Dalton Day Archetype."""

    ib_high: float
    ib_low: float
    ib_range_pts: float
    ib_range_pct: float
    ib_midpoint: float
    day_archetype: str  # "TREND_DAY" | "NORMAL_DAY" | "NORMAL_VARIATION_DAY" | "FORMING"
    extension_status: str  # "INSIDE_IB" | "IBH_EXPANSION" | "IBL_EXPANSION" | "IBH_SWING_FAILURE" | "IBL_SWING_FAILURE" | "UNAVAILABLE"
    extension_target_1: float
    extension_target_2: float
    fade_recommendation: Optional[str]
    is_ib_complete: bool  # True post 10:15 IST (12x 5m bars)
    avg_ib_range: float
    relative_ib_ratio: float
    summary: str


def calculate_initial_balance(
    df_5m: Optional[pd.DataFrame],
    session_date: Optional[str] = None,
    atr_14: Optional[float] = None,
    current_spot: Optional[float] = None,
) -> InitialBalanceData:
    """
    Computes Dalton Market Profile Initial Balance (IB: 09:15-10:15 IST) and classifies Day Archetype.

    Initial Balance represents the opening discovery range. The relationship between IB Range and
    historical ATR dictates statistical breakout expectancy:
      - TREND_DAY (IB Range < 0.65x avg): Narrow coil. Directional expansion outside IB favored.
      - NORMAL_DAY (IB Range > 1.25x avg): Wide discovery. 80% of volume stays inside IB; fade extremes to POC.
      - NORMAL_VARIATION_DAY (0.65x to 1.25x avg): Moderate 1.5x-2.0x extension in afternoon.
      - SWING FAILURE PATTERN (SFP / 2B Reversal): Pierces IB extreme by <= 0.40%, fails to accept,
        and closes back inside balance -> generates high R:R mean-reversion counter-setup.
    """
    if df_5m is None or len(df_5m) == 0:
        return InitialBalanceData(
            ib_high=0.0,
            ib_low=0.0,
            ib_range_pts=0.0,
            ib_range_pct=0.0,
            ib_midpoint=0.0,
            day_archetype="FORMING",
            extension_status="UNAVAILABLE",
            extension_target_1=0.0,
            extension_target_2=0.0,
            fade_recommendation=None,
            is_ib_complete=False,
            avg_ib_range=0.0,
            relative_ib_ratio=1.0,
            summary="Market data unavailable for Initial Balance computation.",
        )

    col_h = "high" if "high" in df_5m.columns else "High"
    col_l = "low" if "low" in df_5m.columns else "Low"
    col_c = "close" if "close" in df_5m.columns else "Close"

    # Normalize to DatetimeIndex
    df_work = df_5m.copy()
    if not isinstance(df_work.index, pd.DatetimeIndex):
        ts_col = next(
            (c for c in ("timestamp", "datetime", "date", "Date") if c in df_work.columns), None
        )
        if ts_col:
            df_work.index = pd.to_datetime(df_work[ts_col])

    idx = df_work.index
    if isinstance(idx, pd.DatetimeIndex):
        if idx.tz is not None:
            idx_ist = idx.tz_convert(IST)
        else:
            idx_ist = idx.tz_localize(IST)
    else:
        idx_ist = idx

    if session_date:
        sess_mask = [str(t.date()) == str(session_date) for t in idx_ist]
        df_sess = df_work.iloc[sess_mask]
        idx_sess = idx_ist[sess_mask]
    else:
        latest_date = idx_ist[-1].date()
        sess_mask = [t.date() == latest_date for t in idx_ist]
        df_sess = df_work.iloc[sess_mask]
        idx_sess = idx_ist[sess_mask]

    if len(df_sess) == 0:
        return InitialBalanceData(
            ib_high=0.0,
            ib_low=0.0,
            ib_range_pts=0.0,
            ib_range_pct=0.0,
            ib_midpoint=0.0,
            day_archetype="FORMING",
            extension_status="UNAVAILABLE",
            extension_target_1=0.0,
            extension_target_2=0.0,
            fade_recommendation=None,
            is_ib_complete=False,
            avg_ib_range=0.0,
            relative_ib_ratio=1.0,
            summary="No session candles found for Initial Balance computation.",
        )

    from datetime import time as dtime

    # IB Window: 09:15 to 10:15 IST (first 12x 5m candles)
    ib_mask = [(t.time() >= dtime(9, 15) and t.time() < dtime(10, 15)) for t in idx_sess]
    df_ib = df_sess.iloc[ib_mask]

    is_complete = len(df_ib) >= 12 or any(t.time() >= dtime(10, 15) for t in idx_sess)

    if len(df_ib) == 0:
        first_h = float(df_sess[col_h].iloc[0])
        first_l = float(df_sess[col_l].iloc[0])
        return InitialBalanceData(
            ib_high=first_h,
            ib_low=first_l,
            ib_range_pts=round(first_h - first_l, 2),
            ib_range_pct=0.0,
            ib_midpoint=round((first_h + first_l) / 2.0, 2),
            day_archetype="FORMING",
            extension_status="INSIDE_IB",
            extension_target_1=first_h,
            extension_target_2=first_l,
            fade_recommendation=None,
            is_ib_complete=False,
            avg_ib_range=0.0,
            relative_ib_ratio=1.0,
            summary="Initial Balance forming (pre-10:15 IST).",
        )

    ib_high = float(df_ib[col_h].max())
    ib_low = float(df_ib[col_l].min())
    ib_range_pts = round(max(0.1, ib_high - ib_low), 2)
    ib_midpoint = round((ib_high + ib_low) / 2.0, 2)
    ib_range_pct = round((ib_range_pts / max(1.0, ib_midpoint)) * 100.0, 3)

    # Benchmark average IB range (~42% of 14-day ATR)
    if atr_14 and atr_14 > 0:
        avg_ib_range = round(atr_14 * 0.42, 2)
    else:
        avg_ib_range = ib_range_pts

    rel_ratio = round(ib_range_pts / max(1.0, avg_ib_range), 2)

    if not is_complete:
        archetype = "FORMING"
    elif rel_ratio < 0.65:
        archetype = "TREND_DAY"
    elif rel_ratio > 1.25:
        archetype = "NORMAL_DAY"
    else:
        archetype = "NORMAL_VARIATION_DAY"

    spot = float(current_spot if (current_spot and current_spot > 0) else df_sess[col_c].iloc[-1])

    # Evaluate post-IB candles for Extension vs SFP
    post_ib_mask = [t.time() >= dtime(10, 15) for t in idx_sess]
    df_post_ib = df_sess.iloc[post_ib_mask]

    status = "INSIDE_IB"
    t1 = ib_high if spot < ib_midpoint else ib_low
    t2 = ib_midpoint
    fade_rec = None

    if len(df_post_ib) > 0 and is_complete:
        post_h = float(df_post_ib[col_h].max())
        post_l = float(df_post_ib[col_l].min())
        recent_c = float(df_post_ib[col_c].iloc[-1])

        # 1. Check Swing Failure Pattern (SFP) / 2B Reversal
        # Bearish SFP: Swept above IB High (<= +0.45%) and closed back below IB High
        if (
            post_h > ib_high
            and ((post_h - ib_high) / ib_high) <= 0.0045
            and recent_c < ib_high
            and spot < ib_high
        ):
            status = "IBH_SWING_FAILURE"
            t1 = ib_midpoint
            t2 = ib_low
            fade_rec = (
                f"BEARISH SFP FAKEOUT: Spot swept IB High (₹{post_h:,.1f} > ₹{ib_high:,.1f}) but failed to accept. "
                f"Fade back into balance targeting IB Midpoint ₹{ib_midpoint:,.1f} and IB Low ₹{ib_low:,.1f}."
            )
        # Bullish SFP: Swept below IB Low (<= -0.45%) and closed back above IB Low
        elif (
            post_l < ib_low
            and ((ib_low - post_l) / ib_low) <= 0.0045
            and recent_c > ib_low
            and spot > ib_low
        ):
            status = "IBL_SWING_FAILURE"
            t1 = ib_midpoint
            t2 = ib_high
            fade_rec = (
                f"BULLISH SFP BEAR TRAP: Spot swept IB Low (₹{post_l:,.1f} < ₹{ib_low:,.1f}) but failed to accept. "
                f"Fade back into balance targeting IB Midpoint ₹{ib_midpoint:,.1f} and IB High ₹{ib_high:,.1f}."
            )
        # 2. Confirmed Directional Expansion (Two consecutive 5m closes outside IB)
        elif (
            len(df_post_ib) >= 2
            and (df_post_ib[col_c].iloc[-2:] > ib_high).all()
            and spot >= ib_high
        ):
            status = "IBH_EXPANSION"
            t1 = round(ib_high + 0.50 * ib_range_pts, 2)
            t2 = round(ib_high + 1.00 * ib_range_pts, 2)
            fade_rec = (
                f"BULLISH TREND EXPANSION: 2 consecutive closes accepted above IB High (₹{ib_high:,.1f}). "
                f"Trend Day runner targeting 1.5x IB ₹{t1:,.1f} and 2.0x IB ₹{t2:,.1f}."
            )
        elif (
            len(df_post_ib) >= 2 and (df_post_ib[col_c].iloc[-2:] < ib_low).all() and spot <= ib_low
        ):
            status = "IBL_EXPANSION"
            t1 = round(ib_low - 0.50 * ib_range_pts, 2)
            t2 = round(ib_low - 1.00 * ib_range_pts, 2)
            fade_rec = (
                f"BEARISH TREND EXPANSION: 2 consecutive closes accepted below IB Low (₹{ib_low:,.1f}). "
                f"Trend Day breakdown targeting 1.5x IB ₹{t1:,.1f} and 2.0x IB ₹{t2:,.1f}."
            )
        else:
            status = "INSIDE_IB"
            fade_rec = f"INSIDE BALANCE: Spot ₹{spot:,.1f} oscillating within IB [₹{ib_low:,.1f} – ₹{ib_high:,.1f}]."

    summary = (
        f"Initial Balance: High ₹{ib_high:,.1f} | Low ₹{ib_low:,.1f} | Range {ib_range_pts:,.1f} pts ({ib_range_pct:.2f}%). "
        f"Archetype: {archetype} (Ratio {rel_ratio:.2f}x). Status: {status}."
    )

    return InitialBalanceData(
        ib_high=ib_high,
        ib_low=ib_low,
        ib_range_pts=ib_range_pts,
        ib_range_pct=ib_range_pct,
        ib_midpoint=ib_midpoint,
        day_archetype=archetype,
        extension_status=status,
        extension_target_1=t1,
        extension_target_2=t2,
        fade_recommendation=fade_rec,
        is_ib_complete=is_complete,
        avg_ib_range=avg_ib_range,
        relative_ib_ratio=rel_ratio,
        summary=summary,
    )
