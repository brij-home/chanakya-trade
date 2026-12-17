"""
engine/streaming_screener.py
────────────────────────────
High-Speed Local Vectorized F&O Streaming Screener (Contiguous NumPy Engine).

Replaces custom server-side screener polling with a <20 ms local cross-sectional
evaluator over live Fyers Prime `FyersDataSocket` ticks, front-month Stock Futures
(`NFO:*FUT`), `LiveCandleWeaver` bars, `daily_levels_store`, and `fno_ban` MWPL data,
blended with non-blocking Fyers `/screeners/standard` (`ow001`/`ow002`/`fw001`/`fw002`)
anomaly scouting.

Strict Safety & Provenance Guarantees:
  - Strictly honors `config.discovery_policy` (`FNO_ONLY`, `INDEX_SCREENER_DESK`,
    `INDEX_GG4_DESK`, `FNO_PRIORITY`, `BALANCED`).
  - Zero fabricated prices, RVOL, or OI baselines: missing inputs remain None/NaN.
  - Strictly excludes NSE F&O ban-list symbols from fresh discovery shortlists.
  - Prefix-causal: reads only completed/current session prefix bars and live RAM ticks.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, Sequence

import numpy as np

from config.constants import IST
from config.discovery_policy import (
    allows_context_symbol,
    get_discovery_policy,
    resolve_desk_index_roots,
)
from engine.alert_identity import canonical_alert_symbol

logger = logging.getLogger("engine.streaming_screener")

_DEFAULT_CACHE_TTL_SEC = 5.0
_QUOTES_V2_SYNC_INTERVAL_SEC = 90.0
_MAX_SPREAD_PCT_DEFAULT = 0.25


def _is_testing_env() -> bool:
    return bool(
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or ("PYTEST_CURRENT_TEST" in os.environ)
    )


def _safe_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        out = float(val)
        return out if math.isfinite(out) else None
    except (TypeError, ValueError):
        return None


@dataclass
class StreamingCandidate:
    """Vectorized cross-sectional F&O screening result for one underlying."""

    symbol: str
    asset_class: str = "FNO_STOCK"  # FNO_INDEX | FNO_STOCK
    direction: str = "NEUTRAL"  # BULLISH | BEARISH | NEUTRAL
    mission_bucket: str = "FNO_WATCH"  # INDEX_OPTIONS_PRIORITY | FNO_BREAKOUT_IGNITION | FNO_COIL_STALKER | FNO_REVERSAL_SWEEP | FNO_FUT_FLOW
    score: float = 0.0
    ltp: float = 0.0
    day_chg_pct: Optional[float] = None
    ret_5m_pct: Optional[float] = None
    ret_15m_pct: Optional[float] = None
    tod_rvol: Optional[float] = None
    atr_5m: Optional[float] = None
    dist_vwap_atr: Optional[float] = None
    dist_pdh_atr: Optional[float] = None
    dist_pdl_atr: Optional[float] = None
    kc_squeeze_on: bool = False
    nr7: bool = False
    bar_cvd_slope: Optional[float] = None
    bbo_spread_pct: Optional[float] = None
    fut_symbol: str = ""
    fut_ltp: Optional[float] = None
    fut_basis_pct: Optional[float] = None
    fut_oi: Optional[int] = None
    fut_oi_chg_pct: Optional[float] = None
    fut_buildup_regime: str = ""
    fyers_anomaly_score: float = 0.0
    fno_ban_status: str = "UNKNOWN"
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StreamingScreenerSnapshot:
    """Cross-sectional snapshot emitted by the local NumPy streaming screener."""

    provenance: str = "UNAVAILABLE"  # LIVE_STREAMING_MATRIX | PARTIAL_MATRIX | UNAVAILABLE
    as_of: str = ""
    discovery_profile: str = "FNO_ONLY"
    latency_ms: float = 0.0
    evaluated_count: int = 0
    streamed_spots_count: int = 0
    streamed_futures_count: int = 0
    ban_filtered_count: int = 0
    anomaly_scout_age_sec: Optional[float] = None
    index_priority: list[str] = field(default_factory=list)
    breakout_ignition: list[str] = field(default_factory=list)
    coil_stalkers: list[str] = field(default_factory=list)
    reversal_sweeps: list[str] = field(default_factory=list)
    futures_oi_leaders: list[str] = field(default_factory=list)
    ranked_targets: list[str] = field(default_factory=list)
    candidates: dict[str, StreamingCandidate] = field(default_factory=dict)

    def to_dict(self, top_n: int = 35) -> dict[str, Any]:
        cap = max(1, int(top_n))
        top_rows = [
            self.candidates[s].to_dict() for s in self.ranked_targets[:cap] if s in self.candidates
        ]
        return {
            "provenance": self.provenance,
            "as_of": self.as_of,
            "discovery_profile": self.discovery_profile,
            "latency_ms": round(self.latency_ms, 2),
            "evaluated_count": self.evaluated_count,
            "streamed_spots_count": self.streamed_spots_count,
            "streamed_futures_count": self.streamed_futures_count,
            "ban_filtered_count": self.ban_filtered_count,
            "anomaly_scout_age_sec": self.anomaly_scout_age_sec,
            "buckets": {
                "index_priority": list(self.index_priority),
                "breakout_ignition": list(self.breakout_ignition),
                "coil_stalkers": list(self.coil_stalkers),
                "reversal_sweeps": list(self.reversal_sweeps),
                "futures_oi_leaders": list(self.futures_oi_leaders),
            },
            "ranked_targets": list(self.ranked_targets[:cap]),
            "top_candidates": top_rows,
        }


def _compute_5m_bar_metrics(
    bars: list[dict[str, Any]],
    current_ltp: float,
) -> tuple[
    float,
    float,
    float,
    float,
    float,
    float,
    bool,
    bool,
    float,
]:
    """Extract prefix-causal 5m returns, ATR(14), bar volume velocity, squeeze, NR7, CVD slope."""
    if not bars:
        return (
            float("nan"),
            float("nan"),
            float("nan"),
            float("nan"),
            float("nan"),
            float("nan"),
            False,
            False,
            float("nan"),
        )
    n = len(bars)
    highs = [float(b.get("high", 0.0) or 0.0) for b in bars]
    lows = [float(b.get("low", 0.0) or 0.0) for b in bars]
    closes = [float(b.get("close", 0.0) or 0.0) for b in bars]
    vols = [max(0.0, float(b.get("volume", 0.0) or 0.0)) for b in bars]

    ref_px = current_ltp if current_ltp > 0 else closes[-1]
    ret_5m = (
        ((ref_px - closes[-2]) / closes[-2]) * 100.0
        if (n >= 2 and closes[-2] > 0 and ref_px > 0)
        else float("nan")
    )
    ret_15m = (
        ((ref_px - closes[-4]) / closes[-4]) * 100.0
        if (n >= 4 and closes[-4] > 0 and ref_px > 0)
        else float("nan")
    )

    atr_5m = float("nan")
    if n >= 6:
        win = min(14, n)
        start_i = n - win
        tr_sum = 0.0
        for idx_b in range(start_i, n):
            pc = closes[idx_b - 1] if idx_b > 0 else closes[0]
            hi = highs[idx_b]
            lo = lows[idx_b]
            tr_val = hi - lo
            d1 = abs(hi - pc)
            d2 = abs(lo - pc)
            if d1 > tr_val:
                tr_val = d1
            if d2 > tr_val:
                tr_val = d2
            tr_sum += tr_val
        atr_val = tr_sum / win
        if math.isfinite(atr_val) and atr_val > 0:
            atr_5m = atr_val

    vol_last = float("nan")
    vol_prior_avg = float("nan")
    if n >= 6 and vols[-2] > 0:
        pos = [v for v in vols[:-2] if v > 0]
        if len(pos) >= 2:
            vol_last = vols[-2]
            vol_prior_avg = sum(pos) / len(pos)

    nr7 = False
    squeeze_on = False
    last_rng = highs[-1] - lows[-1]
    if n >= 7 and last_rng > 0:
        min_r7 = min(highs[k] - lows[k] for k in range(n - 7, n))
        nr7 = last_rng <= (min_r7 + 1e-9)
    if n >= 20 and math.isfinite(atr_5m) and atr_5m > 0:
        c20 = closes[-20:]
        bb_mid = sum(c20) / 20.0
        bb_var = sum((x - bb_mid) * (x - bb_mid) for x in c20) / 20.0
        bb_std = math.sqrt(bb_var)
        bb_up = bb_mid + 2.0 * bb_std
        bb_lo = bb_mid - 2.0 * bb_std
        kc_up = bb_mid + 1.5 * atr_5m
        kc_lo = bb_mid - 1.5 * atr_5m
        squeeze_on = (bb_up < kc_up) and (bb_lo > kc_lo)

    cvd_slope = float("nan")
    if n >= 4:
        d3 = [float(b.get("delta", 0.0) or 0.0) for b in bars[-3:]]
        if d3[0] != 0.0 or d3[1] != 0.0 or d3[2] != 0.0:
            cvd_slope = d3[0] + d3[1] + d3[2]

    return (
        ret_5m,
        ret_15m,
        atr_5m,
        vol_last,
        vol_prior_avg,
        last_rng if n >= 1 else float("nan"),
        squeeze_on,
        nr7,
        cvd_slope,
    )


class StreamingScreener:
    """In-RAM vectorized cross-sectional F&O screener with short TTL coalescing."""

    def __init__(self, cache_ttl_sec: float = _DEFAULT_CACHE_TTL_SEC) -> None:
        self._cache_ttl_sec = max(0.5, float(cache_ttl_sec))
        self._lock = threading.Lock()
        self._cached: dict[str, tuple[float, StreamingScreenerSnapshot]] = {}
        self._last_quotes_v2_sync_mono: float = 0.0

    def clear_cache(self) -> None:
        with self._lock:
            self._cached.clear()
            self._last_quotes_v2_sync_mono = 0.0

    def sync_fno_baselines_via_quotes_v2(
        self,
        symbols: Optional[Sequence[str]] = None,
        *,
        matrix: Optional[Any] = None,
        dispatcher: Optional[Any] = None,
        min_interval_sec: float = _QUOTES_V2_SYNC_INTERVAL_SEC,
        force: bool = False,
    ) -> int:
        """Backfill missing prev_close / OI / quiet WS ticks in 1 bulk POST quotes_v2 call."""
        if not force and _is_testing_env() and dispatcher is None:
            return 0
        now_m = time.monotonic()
        with self._lock:
            if not force and (now_m - self._last_quotes_v2_sync_mono) < float(min_interval_sec):
                return 0
            self._last_quotes_v2_sync_mono = now_m

        policy = get_discovery_policy()
        if policy.index_gg4_desk and symbols is None:
            return 0

        if matrix is None:
            from engine.market_matrix import get_market_matrix

            matrix = get_market_matrix()

        ticks_snap = matrix.get_all_latest_ticks_snapshot()
        now_wall = time.time()

        probe_syms: list[str] = []
        if symbols is not None:
            probe_syms = list(dict.fromkeys(str(s).strip() for s in symbols if s))
        else:
            from config.market_universes import FNO_EQUITY_SYMBOLS
            from market.indices import INDEX_INSTRUMENTS
            from market.ws_subscription_manager import get_ws_subscription_manager

            roots = list(resolve_desk_index_roots(policy)) + (
                list(sorted(FNO_EQUITY_SYMBOLS)) if not policy.index_screener_desk else []
            )
            if policy.index_screener_desk:
                from config.constants import INDEX_SCREENER_SCREENER_CAP
                from config.discovery_policy import get_screener_desk_equities

                roots.extend(
                    get_screener_desk_equities(
                        cap=INDEX_SCREENER_SCREENER_CAP,
                        include_constituents=True,
                        non_blocking=True,
                    )
                )
            for r in roots:
                clean_r = canonical_alert_symbol(r).upper()
                probe_syms.append(INDEX_INSTRUMENTS.get(clean_r, f"NSE:{clean_r}-EQ"))
            fut_map = get_ws_subscription_manager().get_subscribed_futures_map()
            probe_syms.extend(fut_map.values())

        # Filter to only symbols missing prev_close, missing OI (for FUT), or stale (>90s)
        need_sync: list[str] = []
        seen_q: set[str] = set()
        for raw_s in probe_syms:
            if not raw_s or raw_s in seen_q:
                continue
            seen_q.add(raw_s)
            clean = canonical_alert_symbol(raw_s).upper()
            tk = ticks_snap.get(clean)
            if tk is None:
                need_sync.append(raw_s)
                continue
            ltp_ok = float(tk.get("ltp", 0.0) or 0.0) > 0
            prev_ok = float(tk.get("prev_close", 0.0) or 0.0) > 0
            ts_age = now_wall - float(tk.get("timestamp", 0.0) or 0.0)
            is_fut = raw_s.upper().endswith("FUT")
            oi_ok = (not is_fut) or (int(tk.get("oi", 0) or 0) > 0)
            if not (ltp_ok and prev_ok and oi_ok) or ts_age > 90.0:
                need_sync.append(raw_s)

        if not need_sync:
            return 0

        if dispatcher is None:
            from market.quote_dispatcher import get_quote_dispatcher

            dispatcher = get_quote_dispatcher()

        from market.fyers_rate_gate import FyersCallCategory

        quotes_map = dispatcher.fetch_quotes_bulk_v2(
            need_sync[:1000],
            category=FyersCallCategory.SCANNER_QUOTE,
        )
        if not quotes_map:
            return 0
        return int(matrix.seed_quote_baselines(quotes_map))

    def evaluate(
        self,
        *,
        universe: Optional[Sequence[str]] = None,
        matrix: Optional[Any] = None,
        fut_map: Optional[dict[str, str]] = None,
        screener_snapshot: Optional[Any] = None,
        force_refresh: bool = False,
        max_spread_pct: float = _MAX_SPREAD_PCT_DEFAULT,
        top_n: int = 40,
    ) -> StreamingScreenerSnapshot:
        """Evaluate the cross-sectional F&O universe in contiguous NumPy arrays (<20 ms)."""
        t0 = time.perf_counter()
        policy = get_discovery_policy()
        now_ist = datetime.now(IST)
        as_of_str = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")
        cache_key = (
            f"{policy.profile}:{len(universe) if universe else 'AUTO'}:"
            f"{round(max_spread_pct, 3)}:{int(top_n)}"
        )

        if not force_refresh and universe is None:
            with self._lock:
                hit = self._cached.get(cache_key)
                if hit and (time.monotonic() - hit[0]) < self._cache_ttl_sec:
                    return hit[1]

        if matrix is None:
            from engine.market_matrix import get_market_matrix

            matrix = get_market_matrix()

        ticks_snap = matrix.get_all_latest_ticks_snapshot()
        if fut_map is None:
            try:
                from market.ws_subscription_manager import get_ws_subscription_manager

                fut_map = get_ws_subscription_manager().get_subscribed_futures_map()
            except Exception as exc_fm:
                logger.debug("[StreamingScreener] Futures map lookup skipped: %s", exc_fm)
                fut_map = {}

        # Resolve target roots honoring discovery_policy
        index_roots = list(resolve_desk_index_roots(policy))
        index_set = set(index_roots)

        raw_roots: list[str] = []
        if universe is not None:
            for s in universe:
                c = canonical_alert_symbol(str(s)).upper()
                if c and c not in raw_roots:
                    raw_roots.append(c)
        elif policy.index_gg4_desk:
            raw_roots = list(index_roots)
        elif policy.index_screener_desk:
            from config.constants import INDEX_SCREENER_SCREENER_CAP
            from config.discovery_policy import get_screener_desk_equities

            raw_roots = list(index_roots)
            for s in get_screener_desk_equities(
                cap=INDEX_SCREENER_SCREENER_CAP, include_constituents=True, non_blocking=True
            ):
                if s not in raw_roots:
                    raw_roots.append(s)
        else:
            from config.market_universes import FNO_EQUITY_SYMBOLS

            raw_roots = list(index_roots) + [
                s for s in sorted(FNO_EQUITY_SYMBOLS) if s not in index_set
            ]

        # Enforce discovery_policy scope on every root
        clean_roots: list[str] = []
        for r in raw_roots:
            if r in index_set:
                clean_roots.append(r)
            elif policy.allows("FNO_STOCK") and allows_context_symbol(f"NSE:{r}"):
                clean_roots.append(r)

        if not clean_roots:
            return StreamingScreenerSnapshot(
                provenance="UNAVAILABLE",
                as_of=as_of_str,
                discovery_profile=policy.profile,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        # Read non-blocking Fyers v3 anomaly scout overlay + NSE F&O ban snapshot + DailyLevels
        if screener_snapshot is None and not policy.index_gg4_desk:
            try:
                from market.fyers_screener_funnel import get_fyers_screener_focus_snapshot

                screener_snapshot = get_fyers_screener_focus_snapshot(
                    include_eod=False,
                    strict_fno=policy.fno_only,
                    non_blocking=True,
                )
            except Exception as exc_scr:
                logger.debug("[StreamingScreener] Anomaly scout lookup skipped: %s", exc_scr)
                screener_snapshot = None

        ban_set: set[str] = set()
        mwpl_map: dict[str, float] = {}
        try:
            from market.fno_ban import get_fno_ban_snapshot

            ban_snap = get_fno_ban_snapshot()
            ban_set = {str(s).upper().strip() for s in (ban_snap.banned_symbols or []) if s}
            mwpl_map = {
                str(k).upper().strip(): float(v)
                for k, v in (ban_snap.mwpl_utilization or {}).items()
                if v is not None
            }
        except Exception as exc_ban:
            logger.debug("[StreamingScreener] Ban snapshot lookup skipped: %s", exc_ban)

        dl_store = None
        try:
            from engine.daily_levels import daily_levels_store

            dl_store = daily_levels_store
        except Exception as exc_dl:
            logger.debug("[StreamingScreener] DailyLevels store unavailable: %s", exc_dl)

        scr_cands = (
            getattr(screener_snapshot, "candidates", {}) or {}
            if screener_snapshot is not None
            else {}
        )
        scr_age = _safe_float(getattr(screener_snapshot, "cache_age_sec", None))

        n = len(clean_roots)
        arr_ltp = np.full(n, np.nan, dtype=np.float64)
        arr_prev = np.full(n, np.nan, dtype=np.float64)
        arr_open = np.full(n, np.nan, dtype=np.float64)
        arr_high = np.full(n, np.nan, dtype=np.float64)
        arr_low = np.full(n, np.nan, dtype=np.float64)
        arr_atp = np.full(n, np.nan, dtype=np.float64)
        arr_spread = np.full(n, np.nan, dtype=np.float64)
        arr_ret5m = np.full(n, np.nan, dtype=np.float64)
        arr_ret15m = np.full(n, np.nan, dtype=np.float64)
        arr_atr5m = np.full(n, np.nan, dtype=np.float64)
        arr_vol_last = np.full(n, np.nan, dtype=np.float64)
        arr_vol_avg = np.full(n, np.nan, dtype=np.float64)
        arr_cvd_slope = np.full(n, np.nan, dtype=np.float64)
        arr_pdh = np.full(n, np.nan, dtype=np.float64)
        arr_pdl = np.full(n, np.nan, dtype=np.float64)
        arr_fut_ltp = np.full(n, np.nan, dtype=np.float64)
        arr_fut_prev = np.full(n, np.nan, dtype=np.float64)
        arr_fut_oi = np.full(n, np.nan, dtype=np.float64)
        arr_fut_open_oi = np.full(n, np.nan, dtype=np.float64)
        arr_anom = np.zeros(n, dtype=np.float64)

        mask_squeeze = np.zeros(n, dtype=bool)
        mask_nr7 = np.zeros(n, dtype=bool)
        mask_banned = np.zeros(n, dtype=bool)
        mask_index = np.zeros(n, dtype=bool)

        fut_syms_by_idx: list[str] = [""] * n
        streamed_spots = 0
        streamed_futures = 0

        for idx, root in enumerate(clean_roots):
            is_idx = root in index_set
            mask_index[idx] = is_idx
            mask_banned[idx] = (not is_idx) and (root in ban_set)

            tk = ticks_snap.get(root)
            ltp_val = float(tk.get("ltp", 0.0) or 0.0) if tk else 0.0
            if ltp_val > 0:
                streamed_spots += 1
                arr_ltp[idx] = ltp_val
                p_c = float(tk.get("prev_close", 0.0) or 0.0)
                if p_c > 0:
                    arr_prev[idx] = p_c
                d_o = float(tk.get("open", 0.0) or 0.0)
                if d_o > 0:
                    arr_open[idx] = d_o
                d_h = float(tk.get("high", 0.0) or 0.0)
                if d_h > 0:
                    arr_high[idx] = d_h
                d_l = float(tk.get("low", 0.0) or 0.0)
                if d_l > 0:
                    arr_low[idx] = d_l
                atp_v = float(tk.get("atp", 0.0) or 0.0)
                if atp_v > 0:
                    arr_atp[idx] = atp_v
                bid_v = float(tk.get("bid", 0.0) or 0.0)
                ask_v = float(tk.get("ask", 0.0) or 0.0)
                if bid_v > 0 and ask_v >= bid_v:
                    arr_spread[idx] = ((ask_v - bid_v) / ltp_val) * 100.0

            # Daily levels (PDH/PDL/PDC) from RAM/disk cache (0 REST calls)
            if dl_store is not None:
                try:
                    dl = dl_store.get_levels(root, compute_if_missing=False)
                    if dl is not None:
                        if getattr(dl, "pdh", 0.0) > 0:
                            arr_pdh[idx] = float(dl.pdh)
                        if getattr(dl, "pdl", 0.0) > 0:
                            arr_pdl[idx] = float(dl.pdl)
                        if not math.isfinite(arr_prev[idx]) and getattr(dl, "pdc", 0.0) > 0:
                            arr_prev[idx] = float(dl.pdc)
                except Exception as exc_dl_r:
                    logger.debug("[StreamingScreener] DailyLevels read skip %s: %s", root, exc_dl_r)

            # 5m bars from in-RAM LiveCandleWeaver
            try:
                bars = matrix.candle_weaver.get_candles(
                    root, timeframe="5m", limit=24, include_active=True
                )
                r5, r15, atr5, vl, vavg, _last_rng, sqz, nr7, cvd_s = _compute_5m_bar_metrics(
                    bars, ltp_val
                )
                arr_ret5m[idx] = r5
                arr_ret15m[idx] = r15
                arr_atr5m[idx] = atr5
                arr_vol_last[idx] = vl
                arr_vol_avg[idx] = vavg
                arr_cvd_slope[idx] = cvd_s
                mask_squeeze[idx] = sqz
                mask_nr7[idx] = nr7
            except Exception as exc_bar:
                logger.debug("[StreamingScreener] Bar read skip %s: %s", root, exc_bar)

            # Front-month Future telemetry from MarketMatrix (keyed by canonical_alert_symbol(fut_sym))
            fut_raw = fut_map.get(root, "")
            if fut_raw:
                fut_syms_by_idx[idx] = fut_raw
                fut_clean = canonical_alert_symbol(fut_raw).upper()
                ftk = ticks_snap.get(fut_clean) or ticks_snap.get(fut_raw.upper())
                if ftk and float(ftk.get("ltp", 0.0) or 0.0) > 0:
                    streamed_futures += 1
                    arr_fut_ltp[idx] = float(ftk["ltp"])
                    fp_c = float(ftk.get("prev_close", 0.0) or 0.0)
                    if fp_c > 0:
                        arr_fut_prev[idx] = fp_c
                    foi = int(ftk.get("oi", 0) or 0)
                    if foi > 0:
                        arr_fut_oi[idx] = float(foi)
                    fo_oi = int(ftk.get("open_oi", 0) or 0)
                    if fo_oi > 0:
                        arr_fut_open_oi[idx] = float(fo_oi)
                    # For spot indices (zero cash volume), fallback VWAP/ATP to front-month future ATP
                    if is_idx and not math.isfinite(arr_atp[idx]):
                        fatp = float(ftk.get("atp", 0.0) or 0.0)
                        if fatp > 0:
                            arr_atp[idx] = fatp

            # Fyers v3 anomaly scout score overlay (never overrides missing live spot)
            sc = scr_cands.get(root)
            if sc is not None:
                arr_anom[idx] = float(getattr(sc, "score", 0.0) or 0.0)

        # ── Contiguous NumPy Vectorized Evaluation ──────────────────────────────────
        with np.errstate(divide="ignore", invalid="ignore"):
            ref_prev = np.where(np.isfinite(arr_prev) & (arr_prev > 0), arr_prev, arr_open)
            day_chg_pct = np.where(
                np.isfinite(arr_ltp) & np.isfinite(ref_prev) & (ref_prev > 0),
                ((arr_ltp - ref_prev) / ref_prev) * 100.0,
                np.nan,
            )
            rvol = np.where(
                np.isfinite(arr_vol_last) & np.isfinite(arr_vol_avg) & (arr_vol_avg > 0),
                arr_vol_last / arr_vol_avg,
                np.nan,
            )
            intraday_rng_pct = np.where(
                np.isfinite(arr_high)
                & np.isfinite(arr_low)
                & np.isfinite(arr_ltp)
                & (arr_ltp > 0)
                & (arr_high >= arr_low),
                ((arr_high - arr_low) / arr_ltp) * 100.0,
                np.nan,
            )
            dist_vwap_atr = np.where(
                np.isfinite(arr_ltp)
                & np.isfinite(arr_atp)
                & np.isfinite(arr_atr5m)
                & (arr_atr5m > 0),
                (arr_ltp - arr_atp) / arr_atr5m,
                np.nan,
            )
            dist_pdh_atr = np.where(
                np.isfinite(arr_ltp)
                & np.isfinite(arr_pdh)
                & np.isfinite(arr_atr5m)
                & (arr_atr5m > 0),
                (arr_ltp - arr_pdh) / arr_atr5m,
                np.nan,
            )
            dist_pdl_atr = np.where(
                np.isfinite(arr_ltp)
                & np.isfinite(arr_pdl)
                & np.isfinite(arr_atr5m)
                & (arr_atr5m > 0),
                (arr_ltp - arr_pdl) / arr_atr5m,
                np.nan,
            )
            fut_basis_pct = np.where(
                np.isfinite(arr_fut_ltp) & np.isfinite(arr_ltp) & (arr_ltp > 0),
                ((arr_fut_ltp - arr_ltp) / arr_ltp) * 100.0,
                np.nan,
            )
            fut_oi_chg_pct = np.where(
                np.isfinite(arr_fut_oi) & np.isfinite(arr_fut_open_oi) & (arr_fut_open_oi > 0),
                ((arr_fut_oi - arr_fut_open_oi) / arr_fut_open_oi) * 100.0,
                np.nan,
            )
            fut_chg_pct = np.where(
                np.isfinite(arr_fut_ltp) & np.isfinite(arr_fut_prev) & (arr_fut_prev > 0),
                ((arr_fut_ltp - arr_fut_prev) / arr_fut_prev) * 100.0,
                np.where(np.isfinite(arr_fut_ltp), day_chg_pct, np.nan),
            )

            live_mask = np.isfinite(arr_ltp) & (arr_ltp > 0)
            spread_ok = (~np.isfinite(arr_spread)) | (arr_spread <= float(max_spread_pct))
            eligible_mask = live_mask & (~mask_banned) & spread_ok

            abs_day = np.where(np.isfinite(day_chg_pct), np.abs(day_chg_pct), 0.0)
            abs_5m = np.where(np.isfinite(arr_ret5m), np.abs(arr_ret5m), 0.0)
            abs_15m = np.where(np.isfinite(arr_ret15m), np.abs(arr_ret15m), 0.0)
            rvol_eff = np.where(np.isfinite(rvol), rvol, 0.0)
            abs_vwap = np.where(np.isfinite(dist_vwap_atr), np.abs(dist_vwap_atr), 0.0)
            abs_oi_chg = np.where(np.isfinite(fut_oi_chg_pct), np.abs(fut_oi_chg_pct), 0.0)

            near_key_level = (
                (np.isfinite(dist_pdh_atr) & (np.abs(dist_pdh_atr) <= 0.55))
                | (np.isfinite(dist_pdl_atr) & (np.abs(dist_pdl_atr) <= 0.55))
                | (np.isfinite(dist_vwap_atr) & (abs_vwap <= 0.45))
            )

            breakout_mask = eligible_mask & (
                ((rvol_eff >= 1.35) & ((abs_15m >= 0.35) | (abs_day >= 0.85)))
                | ((abs_15m >= 0.65) & (abs_day >= 1.0))
            )
            range_compressed = np.isfinite(intraday_rng_pct) & (intraday_rng_pct <= 1.65)
            coil_mask = (
                eligible_mask
                & (mask_squeeze | mask_nr7 | range_compressed)
                & (abs_day <= 2.2)
                & (near_key_level | mask_squeeze | mask_nr7)
            )
            reversal_mask = (
                eligible_mask
                & (abs_vwap >= 1.25)
                & np.isfinite(day_chg_pct)
                & np.isfinite(arr_ret5m)
                & ((day_chg_pct * arr_ret5m) < 0.0)
                & (abs_5m >= 0.25)
            )
            fut_flow_mask = eligible_mask & np.isfinite(fut_oi_chg_pct) & (abs_oi_chg >= 2.0)

            # Composite score: symmetric across bull & bear moves, rewarding RVOL, Futures OI, and anomaly confluence
            move_term = np.maximum(abs_day, np.maximum(abs_15m * 1.8, abs_5m * 2.5))
            rvol_term = np.clip(rvol_eff - 1.0, 0.0, 4.0) * 1.1
            coil_term = np.where(coil_mask, 1.8, 0.0)
            oi_term = np.clip(abs_oi_chg * 0.15, 0.0, 2.5)
            anom_term = np.clip(arr_anom * 0.12, 0.0, 2.5)
            spread_pen = np.where(spread_ok, 0.0, -5.0)
            raw_score = np.where(
                live_mask,
                move_term + rvol_term + coil_term + oi_term + anom_term + spread_pen,
                np.clip(arr_anom * 0.20, 0.0, 4.0),
            )

        # Build structured candidates & mission buckets
        candidates: dict[str, StreamingCandidate] = {}
        index_priority: list[str] = []
        breakout_ignition: list[str] = []
        coil_stalkers: list[str] = []
        reversal_sweeps: list[str] = []
        futures_oi_leaders: list[str] = []
        ban_filtered_count = int(np.sum(mask_banned))

        for idx, root in enumerate(clean_roots):
            is_idx = bool(mask_index[idx])
            ltp_v = float(arr_ltp[idx]) if math.isfinite(arr_ltp[idx]) else 0.0
            d_chg = _safe_float(day_chg_pct[idx])
            r5 = _safe_float(arr_ret5m[idx])
            r15 = _safe_float(arr_ret15m[idx])
            rv = _safe_float(rvol[idx])
            atr5 = _safe_float(arr_atr5m[idx])
            dv = _safe_float(dist_vwap_atr[idx])
            dpdh = _safe_float(dist_pdh_atr[idx])
            dpdl = _safe_float(dist_pdl_atr[idx])
            cvd_s = _safe_float(arr_cvd_slope[idx])
            spr = _safe_float(arr_spread[idx])
            f_ltp = _safe_float(arr_fut_ltp[idx])
            f_bas = _safe_float(fut_basis_pct[idx])
            f_oi = int(arr_fut_oi[idx]) if math.isfinite(arr_fut_oi[idx]) else None
            f_oi_c = _safe_float(fut_oi_chg_pct[idx])
            f_chg = _safe_float(fut_chg_pct[idx])

            # Futures buildup regime classification
            f_regime = ""
            if f_oi_c is not None and f_chg is not None and abs(f_oi_c) >= 0.5:
                if f_oi_c > 0 and f_chg > 0:
                    f_regime = "LONG_BUILDUP"
                elif f_oi_c > 0 and f_chg < 0:
                    f_regime = "SHORT_BUILDUP"
                elif f_oi_c < 0 and f_chg > 0:
                    f_regime = "SHORT_COVERING"
                elif f_oi_c < 0 and f_chg < 0:
                    f_regime = "LONG_UNWINDING"

            # Symmetric directional inference
            dir_val = "NEUTRAL"
            if r15 is not None and abs(r15) >= 0.25:
                dir_val = "BULLISH" if r15 > 0 else "BEARISH"
            elif d_chg is not None and abs(d_chg) >= 0.25:
                dir_val = "BULLISH" if d_chg > 0 else "BEARISH"
            elif f_regime in ("LONG_BUILDUP", "SHORT_COVERING"):
                dir_val = "BULLISH"
            elif f_regime in ("SHORT_BUILDUP", "LONG_UNWINDING"):
                dir_val = "BEARISH"

            # Mission classification & human-readable reasons
            reasons: list[str] = []
            if is_idx:
                mission = "INDEX_OPTIONS_PRIORITY"
                reasons.append("INDEX_PRIORITY")
            elif bool(breakout_mask[idx]):
                mission = "FNO_BREAKOUT_IGNITION"
                reasons.append("BREAKOUT_IGNITION")
            elif bool(reversal_mask[idx]):
                mission = "FNO_REVERSAL_SWEEP"
                reasons.append("VWAP_REVERSAL_SWEEP")
            elif bool(coil_mask[idx]):
                mission = "FNO_COIL_STALKER"
                reasons.append("COIL_PRE_INFLECTION")
            elif bool(fut_flow_mask[idx]):
                mission = "FNO_FUT_FLOW"
                reasons.append(f_regime or "FUT_OI_SURGE")
            else:
                mission = "FNO_WATCH"

            if rv is not None and rv >= 1.35:
                reasons.append(f"RVOL={rv:.2f}x")
            if bool(mask_squeeze[idx]):
                reasons.append("KC_SQUEEZE")
            if bool(mask_nr7[idx]):
                reasons.append("NR7")
            if f_regime:
                reasons.append(f_regime)
            if arr_anom[idx] > 0:
                reasons.append(f"FYERS_ANOM={arr_anom[idx]:.1f}")

            mwpl_v = mwpl_map.get(root)
            if is_idx:
                ban_st = "ELIGIBLE"
            elif bool(mask_banned[idx]):
                ban_st = "BANNED"
            elif mwpl_v is not None and mwpl_v >= 88.0:
                ban_st = "HIGH_MWPL"
            elif ban_set or mwpl_map:
                ban_st = "ELIGIBLE"
            else:
                ban_st = "UNKNOWN"

            cand = StreamingCandidate(
                symbol=root,
                asset_class="FNO_INDEX" if is_idx else "FNO_STOCK",
                direction=dir_val,
                mission_bucket=mission,
                score=round(float(raw_score[idx]), 2),
                ltp=round(ltp_v, 2),
                day_chg_pct=round(d_chg, 2) if d_chg is not None else None,
                ret_5m_pct=round(r5, 2) if r5 is not None else None,
                ret_15m_pct=round(r15, 2) if r15 is not None else None,
                tod_rvol=round(rv, 2) if rv is not None else None,
                atr_5m=round(atr5, 4) if atr5 is not None else None,
                dist_vwap_atr=round(dv, 2) if dv is not None else None,
                dist_pdh_atr=round(dpdh, 2) if dpdh is not None else None,
                dist_pdl_atr=round(dpdl, 2) if dpdl is not None else None,
                kc_squeeze_on=bool(mask_squeeze[idx]),
                nr7=bool(mask_nr7[idx]),
                bar_cvd_slope=round(cvd_s, 2) if cvd_s is not None else None,
                bbo_spread_pct=round(spr, 3) if spr is not None else None,
                fut_symbol=fut_syms_by_idx[idx],
                fut_ltp=round(f_ltp, 2) if f_ltp is not None else None,
                fut_basis_pct=round(f_bas, 3) if f_bas is not None else None,
                fut_oi=f_oi,
                fut_oi_chg_pct=round(f_oi_c, 2) if f_oi_c is not None else None,
                fut_buildup_regime=f_regime,
                fyers_anomaly_score=round(float(arr_anom[idx]), 2),
                fno_ban_status=ban_st,
                reasons=reasons,
            )
            candidates[root] = cand

            if is_idx:
                index_priority.append(root)
            elif ban_st != "BANNED" and ltp_v > 0 and bool(spread_ok[idx]):
                if bool(breakout_mask[idx]):
                    breakout_ignition.append(root)
                if bool(coil_mask[idx]):
                    coil_stalkers.append(root)
                if bool(reversal_mask[idx]):
                    reversal_sweeps.append(root)
                if bool(fut_flow_mask[idx]):
                    futures_oi_leaders.append(root)

        # Sort buckets descending by composite score
        breakout_ignition.sort(key=lambda s: candidates[s].score, reverse=True)
        coil_stalkers.sort(key=lambda s: candidates[s].score, reverse=True)
        reversal_sweeps.sort(key=lambda s: candidates[s].score, reverse=True)
        futures_oi_leaders.sort(
            key=lambda s: abs(candidates[s].fut_oi_chg_pct or 0.0) + candidates[s].score,
            reverse=True,
        )

        # Compose symmetric ranked_targets: indices first, then balanced bull/bear stock F&O
        eq_eligible = [
            candidates[r]
            for r in clean_roots
            if r not in index_set and candidates[r].fno_ban_status != "BANNED"
        ]
        eq_eligible.sort(key=lambda c: c.score, reverse=True)
        bulls = [c for c in eq_eligible if c.direction == "BULLISH"]
        bears = [c for c in eq_eligible if c.direction == "BEARISH"]

        ranked_eq: list[str] = []
        for c in bulls[:10] + bears[:10]:
            if c.symbol not in ranked_eq:
                ranked_eq.append(c.symbol)
        for s in breakout_ignition + futures_oi_leaders + coil_stalkers + reversal_sweeps:
            if s not in ranked_eq:
                ranked_eq.append(s)
        for c in eq_eligible:
            if c.symbol not in ranked_eq:
                ranked_eq.append(c.symbol)
            if len(ranked_eq) >= max(10, int(top_n)):
                break

        ranked_targets = list(dict.fromkeys(index_priority + ranked_eq))[: max(5, int(top_n))]

        if streamed_spots > 0:
            provenance = (
                "LIVE_STREAMING_MATRIX"
                if streamed_spots >= min(len(clean_roots), 3)
                else "PARTIAL_MATRIX"
            )
        elif any(arr_anom > 0):
            provenance = "PARTIAL_MATRIX"
        else:
            provenance = "UNAVAILABLE"

        snap = StreamingScreenerSnapshot(
            provenance=provenance,
            as_of=as_of_str,
            discovery_profile=policy.profile,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            evaluated_count=n,
            streamed_spots_count=streamed_spots,
            streamed_futures_count=streamed_futures,
            ban_filtered_count=ban_filtered_count,
            anomaly_scout_age_sec=scr_age,
            index_priority=index_priority,
            breakout_ignition=breakout_ignition[:25],
            coil_stalkers=coil_stalkers[:25],
            reversal_sweeps=reversal_sweeps[:20],
            futures_oi_leaders=futures_oi_leaders[:25],
            ranked_targets=ranked_targets,
            candidates=candidates,
        )
        if universe is None:
            with self._lock:
                self._cached[cache_key] = (time.monotonic(), snap)
        return snap


_GLOBAL_STREAMING_SCREENER = StreamingScreener()


def get_streaming_screener() -> StreamingScreener:
    """Return global singleton StreamingScreener instance."""
    return _GLOBAL_STREAMING_SCREENER


def archive_screener_snapshot(
    snapshot: StreamingScreenerSnapshot,
    *,
    base_dir: Optional[Path] = None,
    retain_days: int = 14,
) -> Optional[Path]:
    """Persist timestamped screener snapshot for Milestone D replay and prune stale date folders."""
    if snapshot.provenance == "UNAVAILABLE" or not snapshot.ranked_targets:
        return None
    try:
        import shutil
        from datetime import timedelta
        import pyarrow as pa
        import pyarrow.parquet as pq
        from config.paths import app_data_path

        root_dir = base_dir or (app_data_path("tick_warehouse") / "screener_snapshots")
        now_d = datetime.now(IST).date()
        day_dir = root_dir / f"date={now_d.strftime('%Y%m%d')}"
        day_dir.mkdir(parents=True, exist_ok=True)
        out_path = day_dir / f"snap_{int(time.time() * 1000)}_{os.getpid()}.parquet"

        rows = [
            {
                "as_of": snapshot.as_of,
                "profile": snapshot.discovery_profile,
                "provenance": snapshot.provenance,
                "symbol": sym,
                "asset_class": snapshot.candidates[sym].asset_class,
                "direction": snapshot.candidates[sym].direction,
                "mission_bucket": snapshot.candidates[sym].mission_bucket,
                "score": float(snapshot.candidates[sym].score),
                "ltp": float(snapshot.candidates[sym].ltp),
                "day_chg_pct": snapshot.candidates[sym].day_chg_pct,
                "ret_15m_pct": snapshot.candidates[sym].ret_15m_pct,
                "tod_rvol": snapshot.candidates[sym].tod_rvol,
                "fut_basis_pct": snapshot.candidates[sym].fut_basis_pct,
                "fut_oi_chg_pct": snapshot.candidates[sym].fut_oi_chg_pct,
                "fyers_anomaly_score": float(snapshot.candidates[sym].fyers_anomaly_score),
            }
            for sym in snapshot.ranked_targets
            if sym in snapshot.candidates
        ]
        if not rows:
            return None
        table = pa.Table.from_pylist(rows)
        tmp_path = out_path.with_suffix(".tmp")
        pq.write_table(table, tmp_path, compression="snappy")
        from engine.storage.atomic_json import _replace_with_windows_retry

        _replace_with_windows_retry(tmp_path, out_path)
        if retain_days > 0:
            cutoff_tag = (now_d - timedelta(days=int(retain_days))).strftime("%Y%m%d")
            for p_dir in root_dir.glob("date=*"):
                part_date = p_dir.name.replace("date=", "", 1)
                if (
                    p_dir.is_dir()
                    and len(part_date) == 8
                    and part_date.isdigit()
                    and part_date < cutoff_tag
                ):
                    shutil.rmtree(p_dir, ignore_errors=True)
        return out_path
    except Exception as exc_arch:
        logger.debug("[StreamingScreener] Snapshot archive skipped: %s", exc_arch)
        return None


def verify_finalist_seconds_acceptance(
    symbol: str,
    direction: str,
    *,
    broker: Optional[Any] = None,
    resolution: str = "15S",
    min_bars: int = 4,
    allow_rest_fallback: bool = True,
) -> dict[str, Any]:
    """Confirm finalist breakout acceptance on RAM TickWarehouse or Prime 15S/30S bars (fail-honest)."""
    clean = canonical_alert_symbol(symbol).upper()
    df = None
    try:
        from config.constants import BSE_INDEX_OPTION_ROOTS
        from market.tick_warehouse import get_tick_warehouse

        wh = get_tick_warehouse()
        exch_wh = "BSE" if clean in BSE_INDEX_OPTION_ROOTS else "NSE"
        iv_sec = 30 if str(resolution).upper().startswith("30") else 15
        for cand_s in (
            f"{exch_wh}:{clean}",
            f"{exch_wh}:{clean}-INDEX",
            f"{exch_wh}:{clean}-EQ",
            clean,
        ):
            cand_df = wh.build_seconds_bars(cand_s, interval_sec=iv_sec)
            if cand_df is not None and len(cand_df) >= min_bars:
                df = cand_df
                break
    except Exception as exc_wh:
        logger.debug(
            "[StreamingScreener] TickWarehouse 15S check skipped for %s: %s", clean, exc_wh
        )

    if df is None or len(df) < min_bars:
        if not allow_rest_fallback:
            return {"symbol": clean, "status": "UNAVAILABLE", "accepted": None}
        if broker is None:
            try:
                from brokers.session import get_data_broker

                broker = get_data_broker()
            except Exception as exc_brk:
                logger.debug(
                    "[StreamingScreener] Data broker lookup skipped for %s: %s", clean, exc_brk
                )
                broker = None
        if broker is None or not hasattr(broker, "get_historical"):
            return {"symbol": clean, "status": "UNAVAILABLE", "accepted": None}

        try:
            from datetime import timedelta

            now_ist = datetime.now(IST)
            exch = "BSE" if clean in ("SENSEX", "BANKEX") else "NSE"
            df = broker.get_historical(
                clean,
                exchange=exch,
                interval=resolution,
                from_date=now_ist - timedelta(minutes=20),
                to_date=now_ist,
            )
            if df is None or len(df) < min_bars:
                return {"symbol": clean, "status": "UNAVAILABLE", "accepted": None}
        except Exception as exc_hist:
            logger.debug(
                "[StreamingScreener] Seconds acceptance REST fetch skipped for %s: %s",
                clean,
                exc_hist,
            )
            return {"symbol": clean, "status": "UNAVAILABLE", "accepted": None}

    try:
        cols = {str(c).lower(): c for c in df.columns}
        c_col = cols.get("close")
        h_col = cols.get("high")
        l_col = cols.get("low")
        if not (c_col and h_col and l_col):
            return {"symbol": clean, "status": "UNAVAILABLE", "accepted": None}
        tail = df.iloc[-min_bars:]
        closes = tail[c_col].astype(float)
        highs = tail[h_col].astype(float)
        lows = tail[l_col].astype(float)
        last_c = float(closes.iloc[-1])
        rng = float(highs.max() - lows.min())
        if last_c <= 0 or rng <= 0:
            return {"symbol": clean, "status": "UNAVAILABLE", "accepted": None}
        pos = (last_c - float(lows.min())) / rng
        is_bull = str(direction or "").upper() in ("BULLISH", "BUY", "LONG", "CE")
        accepted = bool(pos >= 0.60) if is_bull else bool(pos <= 0.40)
        return {
            "symbol": clean,
            "status": "AVAILABLE",
            "resolution": resolution,
            "bars": len(tail),
            "close_pos_in_20m_range": round(pos, 3),
            "accepted": accepted,
        }
    except Exception as exc_sec:
        logger.debug(
            "[StreamingScreener] Seconds acceptance check skipped for %s: %s", clean, exc_sec
        )
        return {"symbol": clean, "status": "UNAVAILABLE", "accepted": None}


def get_streaming_target_boosts(
    *,
    is_gg4_desk: bool = False,
    override_watched: bool = False,
    top_n: int = 35,
) -> tuple[set[str], dict[str, float]]:
    """Return `(surge_set, bonus_scores)` from the latest StreamingScreener pass."""
    surge_set: set[str] = set()
    bonus_scores: dict[str, float] = {}
    if is_gg4_desk or override_watched:
        return surge_set, bonus_scores
    try:
        snap = get_streaming_screener().evaluate(top_n=top_n)
        if snap.provenance == "UNAVAILABLE":
            return surge_set, bonus_scores
        for sym in snap.breakout_ignition[:15] + snap.futures_oi_leaders[:10]:
            surge_set.add(sym)
        for sym, cand in snap.candidates.items():
            if cand.fno_ban_status != "BANNED" and cand.score > 0:
                bonus_scores[sym] = float(cand.score)
    except Exception as exc_boost:
        logger.debug("[StreamingScreener] Target boost lookup skipped: %s", exc_boost)
    return surge_set, bonus_scores


def run_screener_walkforward_ablation(
    bars: Any,
    raw_entries: Sequence[int],
    *,
    streaming_entries: Optional[Sequence[int]] = None,
    confirmed_15s_entries: Optional[Sequence[int]] = None,
    direction: str = "BULLISH",
    horizon_bars: int = 12,
    pt_r: float = 2.0,
    sl_r: float = 1.0,
    segment: str = "FNO",
    slippage_bps: float = 5.0,
    quantity: int = 1,
) -> dict[str, Any]:
    """Compare baseline vs StreamingScreener vs 15S-confirmed F&O entries via Triple-Barrier replay.

    Enforces chronological holdout discipline via `engine.options_replay.run_detector_ablation_comparison`.
    """
    from engine.options_replay import (
        evaluate_triple_barrier_outcomes,
        run_detector_ablation_comparison,
    )

    raw_idx = [int(i) for i in raw_entries]
    stream_idx = (
        [int(i) for i in streaming_entries] if streaming_entries is not None else list(raw_idx)
    )
    conf_idx = (
        [int(i) for i in confirmed_15s_entries]
        if confirmed_15s_entries is not None
        else list(stream_idx)
    )

    stage_stream = run_detector_ablation_comparison(
        bars,
        raw_idx,
        stream_idx,
        direction=direction,
        horizon_bars=horizon_bars,
        pt_r=pt_r,
        sl_r=sl_r,
        segment=segment,
        slippage_bps=slippage_bps,
        quantity=quantity,
    )
    stage_15s = run_detector_ablation_comparison(
        bars,
        stream_idx,
        conf_idx,
        direction=direction,
        horizon_bars=horizon_bars,
        pt_r=pt_r,
        sl_r=sl_r,
        segment=segment,
        slippage_bps=slippage_bps,
        quantity=quantity,
    )
    final_eval = evaluate_triple_barrier_outcomes(
        bars,
        conf_idx,
        direction=direction,
        horizon_bars=horizon_bars,
        pt_r=pt_r,
        sl_r=sl_r,
        segment=segment,
        slippage_bps=slippage_bps,
        quantity=quantity,
    )
    calibrated = stage_stream["status"] == "CALIBRATED" and stage_15s["status"] == "CALIBRATED"
    return {
        "status": "CALIBRATED" if calibrated else "UNCALIBRATED",
        "baseline_count": len(raw_idx),
        "streaming_count": len(stream_idx),
        "confirmed_15s_count": len(conf_idx),
        "stage_streaming_vs_baseline": stage_stream,
        "stage_15s_vs_streaming": stage_15s,
        "final_summary": {k: v for k, v in final_eval.items() if k != "outcomes"},
    }


def run_cycle_streaming_screener_sync(
    engine_obj: Any,
    *,
    is_test: bool = False,
    is_gg4_desk: bool = False,
) -> tuple[list[str], list[str]]:
    """Schedule baseline quotes_v2 sync, evaluate matrix, archive snapshot, and return focus tails."""
    if is_test or is_gg4_desk:
        return [], []
    try:
        from engine.pipeline.universe_scheduler import background_task_runner

        ss = get_streaming_screener()
        background_task_runner.submit(
            "quotes-v2-fno-sync",
            ss.sync_fno_baselines_via_quotes_v2,
        )
        snap = ss.evaluate(top_n=35)
        if snap.provenance == "UNAVAILABLE":
            return [], []
        last_arch = float(getattr(engine_obj, "_last_screener_archive_ts", 0.0) or 0.0)
        if (time.monotonic() - last_arch) >= 60.0:
            engine_obj._last_screener_archive_ts = time.monotonic()
            background_task_runner.submit(
                "archive-screener-snap",
                lambda s=snap: archive_screener_snapshot(s),
            )
        return list(snap.coil_stalkers[:10]), list(snap.breakout_ignition[:10])
    except Exception as exc_sync:
        logger.debug("[StreamingScreener] Cycle sync skipped: %s", exc_sync)
        return [], []
