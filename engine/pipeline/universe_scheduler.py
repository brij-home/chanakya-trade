"""
engine/pipeline/universe_scheduler.py
─────────────────────────────────────
Extracted universe velocity prioritization, strict FNO_ONLY target scheduling,
TBT dynamic grid rotation, and bounded slow-task concurrency isolation.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional, Sequence

_SCREENER_BONUS_CACHE_LOCK = threading.Lock()
_SCREENER_BONUS_CACHE: dict[tuple[str, int], tuple[float, dict[str, float]]] = {}
_EARLY_MOVER_CACHE_LOCK = threading.Lock()
_EARLY_MOVER_CACHE: dict[tuple[str, int, int, int], tuple[float, list[str]]] = {}

from config.discovery_policy import allows_context_symbol, get_discovery_policy

logger = logging.getLogger("engine.pipeline.universe_scheduler")

DEFAULT_WATCHED_INDICES: tuple[str, ...] = (
    "NIFTY",
    "BANKNIFTY",
    "FINNIFTY",
    "MIDCPNIFTY",
    "SENSEX",
    "BANKEX",
)


def _extract_signed_15m_impulse_pct(
    symbol: str,
    quote: Any,
    ohlcv_map: Optional[dict[str, Any]] = None,
) -> float:
    """Measure recent signed 15m (3 x 5m bars) price move % to catch bull & bear reversals."""
    is_d = isinstance(quote, dict)
    q_imp = float(
        (
            quote.get("chg_15m") or quote.get("accel_15m_pct")
            if is_d
            else (getattr(quote, "chg_15m", 0.0) or getattr(quote, "accel_15m_pct", 0.0))
        )
        or 0.0
    )
    if abs(q_imp) > 0 or not ohlcv_map:
        return q_imp
    clean = symbol.upper().replace("NSE:", "").replace("BSE:", "").strip()
    df = None
    for k in (f"{clean}:5m", clean, symbol):
        cand = ohlcv_map.get(k)
        if cand is not None:
            df = cand
            break
    if df is not None and len(df) >= 4:
        try:
            col = "close" if "close" in df.columns else "Close"
            c_now = float(df[col].iloc[-1] or 0.0)
            c_prev = float(df[col].iloc[-4] or 0.0)
            if c_prev > 0 and c_now > 0:
                return (c_now - c_prev) / c_prev * 100.0
        except Exception as e_imp:
            logger.debug(f"[UniverseScheduler] 15m impulse calc skipped for {clean}: {e_imp}")
    return 0.0


def score_symbol_velocity(
    symbol: str,
    quotes_map: dict[str, Any],
    *,
    lot_size: Optional[int] = None,
    ohlcv_map: Optional[dict[str, Any]] = None,
) -> float:
    """Rank equity/F&O symbol priority symmetrically from day change, signed 15m impulse & TOD RVOL."""
    clean = symbol.upper().replace("NSE:", "").replace("BSE:", "").strip()
    q = quotes_map.get(f"NSE:{clean}") or quotes_map.get(f"BSE:{clean}") or quotes_map.get(symbol)
    if not q:
        return 0.0

    is_d = isinstance(q, dict)
    raw_chg = float((q.get("change_pct") if is_d else getattr(q, "change_pct", 0.0)) or 0.0)
    chg = abs(raw_chg)
    signed_15m = _extract_signed_15m_impulse_pct(symbol, q, ohlcv_map=ohlcv_map)
    imp_15m = abs(signed_15m)
    effective_move = max(chg, imp_15m * 1.6)
    vol = float((q.get("volume") if is_d else getattr(q, "volume", 0.0)) or 0.0)
    ltp = float(
        (
            (q.get("last_price") or q.get("ltp"))
            if is_d
            else (getattr(q, "last_price", 0.0) or getattr(q, "ltp", 0.0))
        )
        or 0.0
    )
    turnover_cr = (ltp * vol) / 1e7 if (ltp > 0 and vol > 0) else 0.0
    rvol_p = float(
        (
            (q.get("rvol") or q.get("bar_rvol") or q.get("volume_surge"))
            if is_d
            else (
                getattr(q, "rvol", 0.0)
                or getattr(q, "bar_rvol", 0.0)
                or getattr(q, "volume_surge", 0.0)
            )
        )
        or 1.0
    )

    if lot_size is None:
        try:
            from engine.position_sizer import get_lot_size

            lot_sz = get_lot_size(clean) or 1
        except Exception:
            lot_sz = 1
    else:
        lot_sz = max(1, int(lot_size))

    is_fno = lot_sz > 1
    is_liquid = (
        (vol > 300_000) or (turnover_cr >= 10.0) or (is_fno and (vol / max(1, lot_sz) >= 60))
    )
    rvol_boost = 1.4 if (rvol_p >= 1.75 and effective_move >= 0.40) else 1.0
    drive_boost = 1.0
    # Use active 15m impulse sign during intraday reversals so both bull V-reversals and bear fades qualify
    active_dir = signed_15m if imp_15m >= 0.50 else raw_chg
    if effective_move >= 0.50 and ltp > 0:
        open_p = float((q.get("open") if is_d else getattr(q, "open", 0.0)) or 0.0)
        high_p = float((q.get("high") if is_d else getattr(q, "high", 0.0)) or 0.0)
        low_p = float((q.get("low") if is_d else getattr(q, "low", 0.0)) or 0.0)
        day_rng = high_p - low_p
        if day_rng > 0:
            close_pos = (ltp - low_p) / day_rng
            if (active_dir > 0 and close_pos >= 0.72) or (active_dir < 0 and close_pos <= 0.28):
                drive_boost *= 1.30
            if open_p > 0:
                if (raw_chg > 0 and (open_p - low_p) / ltp <= 0.004) or (
                    raw_chg < 0 and (high_p - open_p) / ltp <= 0.004
                ):
                    drive_boost *= 1.15
            if (day_rng / ltp) * 100.0 >= 1.5 and rvol_p >= 1.5:
                drive_boost *= 1.20
    if imp_15m >= 0.75:
        drive_boost *= 1.25

    return effective_move * (1.5 if is_liquid else 1.0) * rvol_boost * drive_boost


def _filter_policy_equities(equities: Sequence[str]) -> list[str]:
    """Filter symbol list honoring active config.discovery_policy."""
    policy = get_discovery_policy()
    filtered: list[str] = []
    for sym in equities:
        clean = sym.upper().replace("NSE:", "").replace("BSE:", "").strip()
        if not clean:
            continue
        if policy.fno_only and not allows_context_symbol(sym if ":" in sym else f"NSE:{clean}"):
            continue
        filtered.append(sym)
    return filtered


def _screener_bonus_map(
    filtered: Sequence[str],
    *,
    bucket: str = "intraday_movers",
    top_n: int = 30,
    max_bonus: float = 5.0,
) -> dict[str, float]:
    """Build symbol -> rank bonus map from cached Fyers Screener v3 focus bucket (30s TTL)."""
    cache_key = (str(bucket), max(6, int(top_n)))
    now_m = time.monotonic()
    with _SCREENER_BONUS_CACHE_LOCK:
        cached = _SCREENER_BONUS_CACHE.get(cache_key)
        if cached and (now_m - cached[0]) < 30.0:
            return dict(cached[1])
    bonus: dict[str, float] = {}
    try:
        from market.fyers_screener_funnel import get_fyers_focus_targets

        leaders = get_fyers_focus_targets(
            bucket,
            top_n=max(6, int(top_n)),
            candidate_pool=filtered,
        )
        for idx, sym in enumerate(leaders):
            bonus[sym] = max(0.5, max_bonus - idx * 0.16)
        with _SCREENER_BONUS_CACHE_LOCK:
            _SCREENER_BONUS_CACHE[cache_key] = (time.monotonic(), dict(bonus))
    except Exception:
        return {}
    return bonus


def identify_early_fno_movers(
    equities: Sequence[str],
    quotes_map: Optional[dict[str, Any]],
    *,
    top_n: int = 60,
    min_move_pct: float = 0.5,
    ohlcv_map: Optional[dict[str, Any]] = None,
    bucket: str = "intraday_movers",
) -> list[str]:
    """Zero-chain full-F&O pre-filter surfacing Fyers Screener leaders + 15m reversals."""
    filtered = _filter_policy_equities(equities)

    if not quotes_map:
        try:
            from market.fyers_screener_funnel import merge_screener_priority

            return merge_screener_priority(filtered, top_screener_n=min(30, top_n), bucket=bucket)[
                : max(1, int(top_n))
            ]
        except Exception:
            return filtered[: max(1, int(top_n))]

    em_key = (str(bucket), max(1, int(top_n)), len(filtered), id(quotes_map))
    now_em = time.monotonic()
    with _EARLY_MOVER_CACHE_LOCK:
        em_cached = _EARLY_MOVER_CACHE.get(em_key)
        if em_cached and (now_em - em_cached[0]) < 10.0:
            return list(em_cached[1])

    screener_rank_bonus = _screener_bonus_map(
        filtered, bucket=bucket, top_n=min(30, max(6, int(top_n)))
    )

    active_movers: list[tuple[float, str]] = []
    quiet_pool: list[tuple[float, str]] = []
    for sym in filtered:
        clean = sym.upper().replace("NSE:", "").replace("BSE:", "").replace("-EQ", "").strip()
        q = quotes_map.get(f"NSE:{clean}") or quotes_map.get(f"BSE:{clean}") or quotes_map.get(sym)
        score = score_symbol_velocity(
            sym, quotes_map, ohlcv_map=ohlcv_map
        ) + screener_rank_bonus.get(clean, 0.0)
        chg = (
            abs(
                float(
                    (q.get("change_pct") if isinstance(q, dict) else getattr(q, "change_pct", 0.0))
                    or 0.0
                )
            )
            if q
            else 0.0
        )
        imp_15m = abs(_extract_signed_15m_impulse_pct(sym, q, ohlcv_map=ohlcv_map)) if q else 0.0
        if (
            chg >= float(min_move_pct)
            or imp_15m >= float(min_move_pct)
            or clean in screener_rank_bonus
        ):
            active_movers.append((score, sym))
        else:
            quiet_pool.append((score, sym))

    active_movers.sort(key=lambda item: item[0], reverse=True)
    quiet_pool.sort(key=lambda item: item[0], reverse=True)
    ranked = [sym for _, sym in active_movers] + [sym for _, sym in quiet_pool]
    res_list = ranked[: max(1, int(top_n))]
    with _EARLY_MOVER_CACHE_LOCK:
        if len(_EARLY_MOVER_CACHE) >= 32:
            _EARLY_MOVER_CACHE.clear()
        _EARLY_MOVER_CACHE[em_key] = (time.monotonic(), list(res_list))
    return res_list


def identify_coiling_fno_candidates(
    equities: Sequence[str],
    quotes_map: Optional[dict[str, Any]],
    *,
    top_n: int = 40,
    max_range_pct: float = 1.8,
    max_abs_chg: float = 1.4,
) -> list[str]:
    """Select tight-range liquid F&O names suited for pre-inflection dryups & non-directional coils."""
    filtered = _filter_policy_equities(equities)
    coil_bonus = _screener_bonus_map(
        filtered, bucket="coiling_near_pivot", top_n=min(30, top_n), max_bonus=2.5
    )
    if not quotes_map:
        if coil_bonus:
            return sorted(
                filtered,
                key=lambda s: coil_bonus.get(
                    s.upper().replace("NSE:", "").replace("-EQ", "").strip(), 0.0
                ),
                reverse=True,
            )[: max(1, int(top_n))]
        return filtered[: max(1, int(top_n))]

    tight_coils: list[tuple[float, str]] = []
    fallback_pool: list[tuple[float, str]] = []
    for sym in filtered:
        clean = sym.upper().replace("NSE:", "").replace("BSE:", "").replace("-EQ", "").strip()
        q = quotes_map.get(f"NSE:{clean}") or quotes_map.get(f"BSE:{clean}") or quotes_map.get(sym)
        if not q:
            continue
        is_d = isinstance(q, dict)
        ltp = float(
            (
                (q.get("last_price") or q.get("ltp"))
                if is_d
                else (getattr(q, "last_price", 0.0) or getattr(q, "ltp", 0.0))
            )
            or 0.0
        )
        high_p = float((q.get("high") if is_d else getattr(q, "high", 0.0)) or 0.0)
        low_p = float((q.get("low") if is_d else getattr(q, "low", 0.0)) or 0.0)
        vol = float((q.get("volume") if is_d else getattr(q, "volume", 0.0)) or 0.0)
        abs_chg = abs(
            float((q.get("change_pct") if is_d else getattr(q, "change_pct", 0.0)) or 0.0)
        )
        rng_pct = ((high_p - low_p) / ltp * 100.0) if (ltp > 0 and high_p >= low_p) else 99.0
        turnover_cr = (ltp * vol) / 1e7 if (ltp > 0 and vol > 0) else 0.0
        liq_weight = min(3.0, 1.0 + turnover_cr / 25.0)
        near_pivot_boost = coil_bonus.get(clean, 0.0)
        # Tighter compression & higher liquidity rank higher; already extended >max_abs_chg goes to fallback
        if abs_chg <= max_abs_chg and rng_pct <= max_range_pct and ltp > 0:
            compression_score = (liq_weight / max(0.20, rng_pct)) + near_pivot_boost
            tight_coils.append((compression_score, sym))
        else:
            fallback_pool.append((turnover_cr + near_pivot_boost * 10.0, sym))

    tight_coils.sort(key=lambda x: x[0], reverse=True)
    fallback_pool.sort(key=lambda x: x[0], reverse=True)
    combined = [s for _, s in tight_coils] + [s for _, s in fallback_pool]
    return combined[: max(1, int(top_n))]


def prioritize_equities_by_velocity(
    equities: Sequence[str],
    quotes_map: dict[str, Any],
    *,
    rotate_tbt: bool = False,
    ohlcv_map: Optional[dict[str, Any]] = None,
) -> list[str]:
    """Sort watched equities strictly honoring config.discovery_policy, Fyers Screener v3 & velocity rank."""
    filtered = _filter_policy_equities(equities)
    screener_bonus = _screener_bonus_map(filtered, bucket="intraday_movers", top_n=35)

    scored = sorted(
        filtered,
        key=lambda s: (
            score_symbol_velocity(s, quotes_map, ohlcv_map=ohlcv_map)
            + screener_bonus.get(
                s.upper().replace("NSE:", "").replace("BSE:", "").replace("-EQ", "").strip(), 0.0
            )
        ),
        reverse=True,
    )
    if rotate_tbt and scored:
        try:
            from market.fyers_tbt_manager import fyers_tbt_manager

            fyers_tbt_manager.auto_rotate_dynamic_grid(scored[:6])
        except Exception as exc_rot:
            logger.debug(f"[UniverseScheduler] TBT dynamic grid rotation skipped: {exc_rot}")
    return scored


def select_mission_focus_equities(
    equities: Sequence[str],
    quotes_map: Optional[dict[str, Any]] = None,
    *,
    bucket: str = "intraday_movers",
    top_n: int = 30,
    ohlcv_map: Optional[dict[str, Any]] = None,
) -> list[str]:
    """Return a tight mission-typed F&O shortlist merging Fyers Screener v3 + local velocity."""
    if bucket == "coiling_near_pivot":
        return identify_coiling_fno_candidates(equities, quotes_map=quotes_map, top_n=top_n)
    return identify_early_fno_movers(
        equities,
        quotes_map=quotes_map,
        top_n=top_n,
        ohlcv_map=ohlcv_map,
        bucket=bucket,
    )


def schedule_cycle_targets(
    watched_equities: Sequence[str],
    quotes_map: dict[str, Any],
    *,
    watched_indices: Sequence[str] = DEFAULT_WATCHED_INDICES,
    max_targets: int = 30,
) -> list[str]:
    """Compose active scan slice prioritizing F&O indices followed by top-velocity F&O stocks."""
    ranked_eq = prioritize_equities_by_velocity(watched_equities, quotes_map, rotate_tbt=False)
    combined = list(dict.fromkeys(list(watched_indices) + ranked_eq))
    return combined[: max(1, int(max_targets))]


class BoundedBackgroundRunner:
    """Runs slow non-critical IO/LLM/compaction jobs off the live scan/trigger critical path."""

    def __init__(self, max_in_flight: int = 2) -> None:
        self._sem = threading.Semaphore(max(1, int(max_in_flight)))

    def submit(self, name: str, fn: Callable[[], Any]) -> bool:
        if not self._sem.acquire(blocking=False):
            logger.debug(f"[BoundedBackgroundRunner] Skipping '{name}': pool saturated.")
            return False

        def _worker() -> None:
            try:
                fn()
            except Exception as exc:
                logger.debug(f"[BoundedBackgroundRunner] Task '{name}' error: {exc}")
            finally:
                self._sem.release()

        t = threading.Thread(target=_worker, daemon=True, name=f"bg-{name[:24]}")
        t.start()
        return True


background_task_runner = BoundedBackgroundRunner(max_in_flight=3)
