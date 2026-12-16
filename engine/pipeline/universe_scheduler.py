"""
engine/pipeline/universe_scheduler.py
─────────────────────────────────────
Extracted universe velocity prioritization, strict FNO_ONLY target scheduling,
TBT dynamic grid rotation, and bounded slow-task concurrency isolation.
"""

from __future__ import annotations

import concurrent.futures
import inspect
import logging
import threading
import time
from datetime import datetime
from typing import Any, Callable, Optional, Sequence

from config.constants import IST
from config.discovery_policy import allows_context_symbol, get_discovery_policy
from engine.alert_identity import canonical_alert_symbol
from market.single_flight_cache import BoundedTTLCache

_SCREENER_BONUS_TTL_CACHE: BoundedTTLCache[tuple[str, int], dict[str, float]] = BoundedTTLCache(
    ttl_seconds=30.0,
    max_size=64,
    name="universe_screener_bonus",
)
_EARLY_MOVER_TTL_CACHE: BoundedTTLCache[tuple[str, int, int, int], list[str]] = BoundedTTLCache(
    ttl_seconds=10.0,
    max_size=32,
    name="universe_early_movers",
)
_SCREENER_BONUS_CACHE_LOCK = _SCREENER_BONUS_TTL_CACHE.lock
_SCREENER_BONUS_CACHE = _SCREENER_BONUS_TTL_CACHE._store
_EARLY_MOVER_CACHE_LOCK = _EARLY_MOVER_TTL_CACHE.lock
_EARLY_MOVER_CACHE = _EARLY_MOVER_TTL_CACHE._store


def reset_all() -> int:
    """Clear scheduler screener & early-mover caches."""
    return _SCREENER_BONUS_TTL_CACHE.clear() + _EARLY_MOVER_TTL_CACHE.clear()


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
    clean = canonical_alert_symbol(symbol).upper()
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
    clean = canonical_alert_symbol(symbol).upper()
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
        clean = canonical_alert_symbol(sym).upper()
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
    cached_bonus = _SCREENER_BONUS_TTL_CACHE.get(cache_key)
    if cached_bonus is not None:
        return dict(cached_bonus)
    bonus: dict[str, float] = {}
    try:
        from market.fyers_screener_funnel import get_fyers_focus_targets

        _kw: dict[str, Any] = {
            "top_n": max(6, int(top_n)),
            "candidate_pool": filtered,
        }
        try:
            if "non_blocking" in inspect.signature(get_fyers_focus_targets).parameters:
                _kw["non_blocking"] = True
        except (TypeError, ValueError) as exc_sig:
            logger.debug(f"[UniverseScheduler] Screener signature inspect skipped: {exc_sig}")
        leaders = get_fyers_focus_targets(bucket, **_kw)
        for idx, sym in enumerate(leaders):
            bonus[sym] = max(0.5, max_bonus - idx * 0.16)
        _SCREENER_BONUS_TTL_CACHE.set(cache_key, dict(bonus))
    except Exception:
        return {}
    return bonus


def _streaming_screener_bonus_map(
    filtered: Sequence[str],
    *,
    bucket: str = "intraday_movers",
    top_n: int = 30,
    max_bonus: float = 5.5,
) -> dict[str, float]:
    """Build symbol -> rank bonus map from the local vectorized StreamingScreener (<20 ms)."""
    bonus: dict[str, float] = {}
    try:
        from engine.streaming_screener import get_streaming_screener

        snap = get_streaming_screener().evaluate(top_n=max(10, int(top_n)))
        if snap.provenance == "UNAVAILABLE":
            return bonus
        pool_set = {canonical_alert_symbol(s).upper() for s in filtered if s}
        if bucket == "coiling_near_pivot":
            leaders = list(snap.coil_stalkers)
        elif bucket == "derivatives_oi_leaders":
            leaders = list(snap.futures_oi_leaders)
        else:
            leaders = list(
                dict.fromkeys(
                    list(snap.breakout_ignition)
                    + list(snap.futures_oi_leaders)
                    + list(snap.reversal_sweeps)
                    + list(snap.ranked_targets)
                )
            )
        ranked = [s for s in leaders if not pool_set or s in pool_set][: max(6, int(top_n))]
        for idx, sym in enumerate(ranked):
            bonus[sym] = max(0.6, max_bonus - idx * 0.16)
    except Exception as exc_ss:
        logger.debug("[UniverseScheduler] StreamingScreener bonus skipped: %s", exc_ss)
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

            return merge_screener_priority(
                filtered,
                top_screener_n=min(30, top_n),
                bucket=bucket,
                non_blocking=True,
            )[: max(1, int(top_n))]
        except Exception:
            return filtered[: max(1, int(top_n))]

    em_key = (str(bucket), max(1, int(top_n)), len(filtered), id(quotes_map))
    em_cached = _EARLY_MOVER_TTL_CACHE.get(em_key)
    if em_cached is not None:
        return list(em_cached)

    screener_rank_bonus = _screener_bonus_map(
        filtered, bucket=bucket, top_n=min(30, max(6, int(top_n)))
    )
    stream_bonus = _streaming_screener_bonus_map(
        filtered, bucket=bucket, top_n=min(30, max(6, int(top_n)))
    )
    for k_sb, v_sb in stream_bonus.items():
        if v_sb > screener_rank_bonus.get(k_sb, 0.0):
            screener_rank_bonus[k_sb] = v_sb

    active_movers: list[tuple[float, str]] = []
    quiet_pool: list[tuple[float, str]] = []
    for sym in filtered:
        clean = canonical_alert_symbol(sym).upper()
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
    _EARLY_MOVER_TTL_CACHE.set(em_key, list(res_list))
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
    stream_coil_bonus = _streaming_screener_bonus_map(
        filtered, bucket="coiling_near_pivot", top_n=min(30, top_n), max_bonus=3.0
    )
    for k_cb, v_cb in stream_coil_bonus.items():
        if v_cb > coil_bonus.get(k_cb, 0.0):
            coil_bonus[k_cb] = v_cb
    if not quotes_map:
        if coil_bonus:
            return sorted(
                filtered,
                key=lambda s: coil_bonus.get(canonical_alert_symbol(s).upper(), 0.0),
                reverse=True,
            )[: max(1, int(top_n))]
        return filtered[: max(1, int(top_n))]

    tight_coils: list[tuple[float, str]] = []
    fallback_pool: list[tuple[float, str]] = []
    for sym in filtered:
        clean = canonical_alert_symbol(sym).upper()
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
    stream_bonus = _streaming_screener_bonus_map(filtered, bucket="intraday_movers", top_n=35)
    for k_sb, v_sb in stream_bonus.items():
        if v_sb > screener_bonus.get(k_sb, 0.0):
            screener_bonus[k_sb] = v_sb

    scored = sorted(
        filtered,
        key=lambda s: (
            score_symbol_velocity(s, quotes_map, ohlcv_map=ohlcv_map)
            + screener_bonus.get(canonical_alert_symbol(s).upper(), 0.0)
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


def precompute_cycle_features(
    ohlcv_map: dict[str, Any],
    *,
    active_symbols: Sequence[str],
    compute_fn: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Compute SharedFeatureBus snapshots strictly for prioritized cycle symbols."""
    if compute_fn is None:
        from engine.feature_bus import compute_shared_features as compute_fn

    wanted: list[str] = []
    seen_wanted: set[str] = set()
    for sym in active_symbols or ():
        clean = canonical_alert_symbol(sym).upper()
        if clean and clean not in seen_wanted:
            seen_wanted.add(clean)
            wanted.append(clean)

    features_map: dict[str, Any] = {}
    for clean in wanted:
        df_5m = ohlcv_map.get(f"{clean}:5m")
        if df_5m is None or len(df_5m) < 15:
            continue
        fv = compute_fn(clean, df_5m, use_cache=True)
        if isinstance(fv, dict) and fv.get("status") == "AVAILABLE":
            features_map[clean] = fv
    return features_map


def resolve_active_scan_indices(
    watched_indices: Optional[Sequence[str]] = None,
    *,
    default_roots: Sequence[str] = DEFAULT_WATCHED_INDICES,
) -> list[str]:
    """Return active index scan roots obeying the discovery policy SSOT (`resolve_desk_index_roots`)."""
    from config.discovery_policy import get_discovery_policy, resolve_desk_index_roots

    policy = get_discovery_policy()
    policy_roots = list(
        resolve_desk_index_roots(policy, fallback=tuple(default_roots or DEFAULT_WATCHED_INDICES))
    )
    if not watched_indices:
        return policy_roots
    watched_set = {canonical_alert_symbol(s).upper() for s in watched_indices if s}
    if not watched_set:
        return policy_roots
    filtered = [r for r in policy_roots if canonical_alert_symbol(r).upper() in watched_set]
    return filtered or policy_roots


def resolve_cycle_shared_equity_targets(
    active_cycle_targets: Optional[Sequence[str]],
    *,
    exclude: Sequence[str] = (),
    max_targets: int = 10,
) -> Optional[list[str]]:
    """Normalize shared cycle equity targets so all detectors reuse warmed cycle chains/OHLCV."""
    if not active_cycle_targets:
        return None
    excluded = {canonical_alert_symbol(s).upper() for s in (exclude or ()) if s}
    out: list[str] = []
    seen: set[str] = set()
    cap = max(1, int(max_targets or 10))
    for sym in active_cycle_targets:
        clean = canonical_alert_symbol(sym).upper()
        if not clean or clean in seen or clean in excluded:
            continue
        seen.add(clean)
        out.append(clean)
        if len(out) >= cap:
            break
    return out or None


def warm_cycle_target_chains(
    active_targets: Sequence[str],
    *,
    chains_map: dict[str, Any],
    fetch_chain_fn: Optional[Callable[[str], Any]] = None,
    watched_indices: Sequence[str] = DEFAULT_WATCHED_INDICES,
    max_equity_chains: int = 10,
    max_workers: int = 3,
    wall_budget_sec: float = 5.5,
) -> None:
    """Concurrently pre-warm missing option chains within a strict wall-clock budget."""
    if not active_targets:
        return
    use_default_fetcher = fetch_chain_fn is None
    if fetch_chain_fn is None:
        from market.options import get_options_chain as fetch_chain_fn

    is_cached_fn = None
    if use_default_fetcher:
        try:
            from market.options import is_chain_cached_fresh as is_cached_fn
        except Exception:
            is_cached_fn = None

    idx_set = {canonical_alert_symbol(s).upper() for s in watched_indices}
    to_warm: list[tuple[str, str]] = []
    eq_budget = 0
    seen_clean: set[str] = set()
    _ocm_inst = None
    try:
        from market.oc_manager import get_oc_manager

        _ocm_inst = get_oc_manager()
    except Exception as _ocm_init_exc:
        logger.debug(f"[UniverseScheduler] OCM unavailable during cycle warmup: {_ocm_init_exc}")
    _idx_warm_set = {canonical_alert_symbol(w).upper() for w in (watched_indices or ()) if w}
    max_workers = max(1, min(int(max_workers or 3), 3))

    for tgt in active_targets:
        c_tgt = canonical_alert_symbol(tgt).upper()
        if not c_tgt or c_tgt in seen_clean:
            continue
        seen_clean.add(c_tgt)
        if _ocm_inst is not None and c_tgt not in _idx_warm_set:
            try:
                _ocm_inst.subscribe(c_tgt)
            except Exception as _sub_exc:
                logger.debug(f"[UniverseScheduler] OCM subscribe skipped for {c_tgt}: {_sub_exc}")
        if c_tgt in chains_map or tgt in chains_map:
            continue
        if _ocm_inst is not None:
            try:
                _ocm_cached = _ocm_inst.get_cached_chain(c_tgt)
                if _ocm_cached:
                    chains_map[c_tgt] = _ocm_cached
                    continue
            except Exception as _ocm_get_exc:
                logger.debug(
                    f"[UniverseScheduler] OCM cache read skipped for {c_tgt}: {_ocm_get_exc}"
                )
        if is_cached_fn is not None and is_cached_fn(c_tgt):
            try:
                cached_ch = fetch_chain_fn(c_tgt)
                if cached_ch:
                    chains_map[c_tgt] = cached_ch
                    chains_map[tgt] = cached_ch
                    continue
            except Exception as exc_hit:
                logger.debug(
                    f"[UniverseScheduler] Cached chain hydration skipped for {tgt}: {exc_hit}"
                )
        is_idx = c_tgt in idx_set
        if not is_idx:
            if eq_budget >= max_equity_chains:
                continue
            eq_budget += 1
        to_warm.append((tgt, c_tgt))

    if not to_warm:
        return

    deadline = time.monotonic() + max(0.5, float(wall_budget_sec))

    def _fetch_one(pair: tuple[str, str]) -> tuple[str, str, Any]:
        tgt, c_tgt = pair
        try:
            from market.fyers_rate_gate import set_thread_rate_deadline

            prev_dl = set_thread_rate_deadline(deadline)
        except Exception:
            set_thread_rate_deadline = None  # type: ignore[assignment]
            prev_dl = None
        try:
            if time.monotonic() >= deadline - 0.25:
                return tgt, c_tgt, None
            return tgt, c_tgt, fetch_chain_fn(c_tgt)
        except Exception as exc_ch:
            logger.debug(f"[UniverseScheduler] Target chain pre-warm skipped for {tgt}: {exc_ch}")
            return tgt, c_tgt, None
        finally:
            if set_thread_rate_deadline is not None:
                set_thread_rate_deadline(prev_dl)

    from engine.shared_executors import get_io_executor

    executor = get_io_executor()
    futs = [executor.submit(_fetch_one, pair) for pair in to_warm]
    try:
        for fut in concurrent.futures.as_completed(futs, timeout=max(0.5, float(wall_budget_sec))):
            tgt, c_tgt, ch = fut.result()
            if ch:
                chains_map[c_tgt] = ch
                chains_map[tgt] = ch
    except concurrent.futures.TimeoutError:
        for fut in futs:
            if not fut.done():
                fut.cancel()
        logger.debug(
            "[UniverseScheduler] Bounded tgt_chains warm reached %.1fs budget; proceeding with %d chains.",
            wall_budget_sec,
            len(chains_map),
        )


def prewarm_expiry_week_next_month_chains(
    active_targets: Sequence[str],
    *,
    chains_map: dict[str, Any],
    now_ist: Optional[Any] = None,
    watched_indices: Sequence[str] = DEFAULT_WATCHED_INDICES,
    wall_budget_sec: float = 4.0,
) -> dict[str, str]:
    """
    During single-stock physical delivery expiry week, concurrently pre-warm next-month
    option chains into `chains_map[f"{clean}:next_month:{next_exp}"]` + `chains_map[f"{clean}:next_month_expiry"]`
    so `scan_gamma.py` never serializes `get_expiries()` + `get_options_chain()` inside per-symbol loops.
    """
    resolved: dict[str, str] = {}
    if not active_targets:
        return resolved

    try:
        from config.constants import IST
        from datetime import datetime as _dt
        from engine.alert_expiry import (
            is_monthly_physical_expiry_week,
            resolve_recommended_derivative_expiry,
        )
        from market.options import get_expiries, get_options_chain
    except Exception:
        return resolved

    ref_dt = now_ist or _dt.now(IST)
    idx_set = {canonical_alert_symbol(s).upper() for s in (watched_indices or ()) if s}
    needs_next: list[tuple[str, str]] = []
    seen_clean: set[str] = set()

    for sym in active_targets:
        clean = canonical_alert_symbol(sym).upper()
        if not clean or clean in idx_set or clean in seen_clean:
            continue
        seen_clean.add(clean)
        if f"{clean}:next_month_expiry" in chains_map:
            resolved[clean] = str(chains_map[f"{clean}:next_month_expiry"])
            continue
        base_chain = chains_map.get(clean) or chains_map.get(sym)
        first_exp = getattr(base_chain[0], "expiry", None) if base_chain else None
        if not first_exp:
            continue
        try:
            if not is_monthly_physical_expiry_week(str(first_exp), symbol=clean, ref_dt=ref_dt):
                continue
        except Exception:
            continue
        needs_next.append((clean, str(first_exp)))

    if not needs_next:
        return resolved

    deadline = time.monotonic() + max(0.5, float(wall_budget_sec))

    def _warm_one(pair: tuple[str, str]) -> tuple[str, Optional[str], Any]:
        clean, _ = pair
        try:
            if time.monotonic() >= deadline - 0.2:
                return clean, None, None
            avail_exps = get_expiries(clean)
            exp_res = resolve_recommended_derivative_expiry(
                symbol=clean,
                instrument_type="OPTION",
                available_expiries=avail_exps,
                ref_dt=ref_dt,
            )
            if not exp_res.get("is_next_month_routed"):
                return clean, None, None
            next_exp_str = exp_res.get("recommended_expiry")
            if not next_exp_str or time.monotonic() >= deadline - 0.15:
                return clean, next_exp_str, None
            next_chain = get_options_chain(clean, expiry=next_exp_str)
            return clean, next_exp_str, next_chain
        except Exception as exc_nm:
            logger.debug(
                "[UniverseScheduler] Next-month pre-warm skipped for %s: %s", clean, exc_nm
            )
            return clean, None, None

    from engine.shared_executors import get_io_executor

    executor = get_io_executor()
    futs = [executor.submit(_warm_one, pair) for pair in needs_next]
    try:
        for fut in concurrent.futures.as_completed(futs, timeout=max(0.5, float(wall_budget_sec))):
            clean, next_exp_str, next_chain = fut.result()
            if next_exp_str:
                resolved[clean] = str(next_exp_str)
                chains_map[f"{clean}:next_month_expiry"] = str(next_exp_str)
                chains_map[f"{clean}:next_month:{next_exp_str}"] = next_chain or []
    except concurrent.futures.TimeoutError:
        for fut in futs:
            if not fut.done():
                fut.cancel()
    return resolved


def warm_armed_radar_daily_levels(
    shadow_syms: Sequence[str],
    *,
    quotes_map: Optional[dict[str, Any]] = None,
    ohlcv_map: Optional[dict[str, Any]] = None,
    wall_budget_sec: float = 2.5,
) -> dict[str, Any]:
    """Load/compute DailyLevels using cached RAM/disk/EOD frames only; backfill gaps in background."""
    from engine.daily_levels import daily_levels_store

    out: dict[str, Any] = {}
    if not shadow_syms:
        return out

    clean_syms: list[str] = []
    for sym in shadow_syms:
        clean = canonical_alert_symbol(sym).upper()
        if clean and clean not in clean_syms:
            clean_syms.append(clean)

    missing_for_local: list[str] = []
    for clean in clean_syms:
        dl = daily_levels_store.get_levels(clean, compute_if_missing=False)
        if dl is not None:
            out[clean] = dl
        else:
            missing_for_local.append(clean)

    if not missing_for_local:
        return out

    from market.ohlcv_utils import pick_ohlcv_from_map

    eod_frames: dict[str, Any] = {}
    need_eod_batch: list[str] = []
    for clean in missing_for_local:
        df_cand = pick_ohlcv_from_map(ohlcv_map, f"{clean}:day", clean) if ohlcv_map else None
        if df_cand is not None and not getattr(df_cand, "empty", True) and len(df_cand) >= 2:
            eod_frames[clean] = df_cand
        else:
            need_eod_batch.append(clean)

    if need_eod_batch:
        try:
            from engine.eod_store import get_cached_ohlcv_batch

            cached_batch = get_cached_ohlcv_batch(need_eod_batch, days=100)
            for b_sym, b_df in (cached_batch or {}).items():
                bc = canonical_alert_symbol(b_sym).upper()
                if b_df is not None and len(b_df) >= 2:
                    eod_frames[bc] = b_df
        except Exception as exc_eod:
            logger.debug(f"[UniverseScheduler] Armed radar cached EOD batch skipped: {exc_eod}")

    still_missing: list[str] = []
    deadline = time.monotonic() + max(0.3, float(wall_budget_sec))
    for clean in missing_for_local:
        if time.monotonic() >= deadline:
            still_missing.append(clean)
            continue
        df_day = eod_frames.get(clean)
        if df_day is None or len(df_day) < 2:
            still_missing.append(clean)
            continue
        exch = "BSE" if clean in ("SENSEX", "BANKEX") else "NSE"
        q_pre = None
        if quotes_map:
            q_pre = (
                quotes_map.get(f"{exch}:{clean}")
                or quotes_map.get(f"NSE:{clean}")
                or quotes_map.get(f"BSE:{clean}")
                or quotes_map.get(clean)
            )
        try:
            dl_c = daily_levels_store.compute_and_store(
                symbol=clean,
                exchange=exch,
                persist=False,
                preloaded_quote=q_pre,
                preloaded_df=df_day,
            )
            if dl_c is not None and dl_c.pdh > 0 and dl_c.pdl > 0:
                out[clean] = dl_c
            else:
                still_missing.append(clean)
        except Exception as exc_dl:
            logger.debug(
                f"[UniverseScheduler] Local DailyLevels compute skipped for {clean}: {exc_dl}"
            )
            still_missing.append(clean)

    if still_missing:
        targets_bg = list(still_missing[:24])

        def _bg_backfill_daily_levels() -> None:
            for bg_sym in targets_bg:
                try:
                    daily_levels_store.get_levels(bg_sym, compute_if_missing=True)
                except Exception as exc_bg_dl:
                    logger.debug(
                        f"[UniverseScheduler] Background DailyLevels backfill error for {bg_sym}: {exc_bg_dl}"
                    )

        background_task_runner.submit("armed-daily-levels-backfill", _bg_backfill_daily_levels)

    return out


def record_armed_radar_alerts(
    armed_states: Sequence[Any],
    *,
    shadow_ohlcv: dict[str, Any],
    quotes_map: Optional[dict[str, Any]],
    generate_alert_id_fn: Callable[..., str],
    alert_cls: Any,
    enrich_fno_fn: Callable[[Any], Any],
    record_alert_fn: Callable[[Any], bool],
    pool_tls: Any = None,
    budget_sec: float = 10.0,
    enable_seconds_confirmation: bool = True,
    seconds_verify_fn: Optional[Callable[[str, str], dict[str, Any]]] = None,
    max_seconds_checks: int = 5,
    allow_seconds_rest: bool = True,
) -> list[Any]:
    """Build, enrich, and record armed/triggered radar alerts within a strict budget."""
    import os
    import re
    from config.constants import IST_ZONE as _IST_ARM

    recorded: list[Any] = []
    if not armed_states:
        return recorded

    sec_checker = seconds_verify_fn
    if sec_checker is None and enable_seconds_confirmation:
        in_test_arm = bool(
            os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
        )
        if not in_test_arm:
            try:
                from engine.streaming_screener import verify_finalist_seconds_acceptance

                sec_checker = verify_finalist_seconds_acceptance
            except Exception as exc_sec_imp:
                logger.debug(
                    "[UniverseScheduler] 15S confirmation hook unavailable: %s", exc_sec_imp
                )
    sec_checks_done = 0

    now_arm = datetime.now(_IST_ARM)
    deadline = time.monotonic() + max(1.0, float(budget_sec))
    prev_dl = getattr(pool_tls, "deadline", None) if pool_tls is not None else None
    prev_rate_dl = None
    set_rate_dl = None
    try:
        from market.fyers_rate_gate import set_thread_rate_deadline as _arm_set_dl

        set_rate_dl = _arm_set_dl
        prev_rate_dl = _arm_set_dl(deadline)
    except Exception:
        set_rate_dl = None
    if pool_tls is not None:
        pool_tls.deadline = deadline

    try:
        # Prioritize TRIGGERED setups before ARMED setups so the strict wall budget serves highest urgency first
        ordered_states = sorted(
            [st for st in armed_states if st.stage in ("TRIGGERED", "ARMED")],
            key=lambda s: (
                0 if s.stage == "TRIGGERED" else 1,
                float(getattr(s, "distance_atr", 9.9) or 9.9),
            ),
        )
        eff_max_sec_checks = min(2, max(1, int(max_seconds_checks)))
        for st in ordered_states:
            if time.monotonic() >= (deadline - 0.5):
                logger.debug(
                    "[UniverseScheduler] Armed radar recording budget (%.1fs) reached; deferring remaining.",
                    budget_sec,
                )
                break
            if not st.stop_loss or not st.target_1 or st.spot <= 0:
                continue

            eff_stage = "IGNITED" if st.stage == "TRIGGERED" else "PRIMED"
            eff_conf = 84 if st.stage == "TRIGGERED" else 76
            eff_triggered_at = (
                now_arm.strftime("%Y-%m-%d %H:%M:%S IST") if st.stage == "TRIGGERED" else None
            )
            eff_signals = list(st.confirmation_reasons)
            sec_meta: Optional[dict[str, Any]] = None

            if (
                st.stage == "TRIGGERED"
                and enable_seconds_confirmation
                and sec_checker is not None
                and sec_checks_done < eff_max_sec_checks
                and time.monotonic() < (deadline - 3.0)
            ):
                sec_checks_done += 1
                try:
                    try:
                        sec_meta = sec_checker(
                            st.symbol,
                            st.direction,
                            allow_rest_fallback=allow_seconds_rest,
                        )
                    except TypeError:
                        sec_meta = (
                            sec_checker(st.symbol, st.direction) if allow_seconds_rest else None
                        )
                    if isinstance(sec_meta, dict) and sec_meta.get("status") == "AVAILABLE":
                        if sec_meta.get("accepted") is True:
                            eff_signals.append("15S_CONFIRMED")
                        elif sec_meta.get("accepted") is False:
                            eff_stage = "PRIMED"
                            eff_conf = max(65, eff_conf - 8)
                            eff_triggered_at = None
                            eff_signals.append("15S_ACCEPTANCE_PENDING")
                except Exception as exc_sec:
                    logger.debug(
                        "[UniverseScheduler] 15S confirmation skipped for %s: %s",
                        st.symbol,
                        exc_sec,
                    )

            seg_arm = "FNO_INDEX" if st.asset_class == "INDEX" else "FNO_STOCK"
            exch_arm = "BFO" if st.symbol in ("SENSEX", "BANKEX") else "NFO"
            dir_slug = "bull" if st.direction == "BULLISH" else "bear"
            anc_slug = re.sub(r"[^a-z0-9]+", "-", st.anchor_name.lower()).strip("-")
            aid_arm = generate_alert_id_fn(
                st.symbol,
                "LEVEL_ARMED_TRIGGER",
                session_date=now_arm.date(),
                variant=f"{anc_slug}-{dir_slug}",
            )
            arm_metrics: dict[str, Any] = {
                "anchor_name": st.anchor_name,
                "anchor_price": st.anchor_price,
                "distance_atr": st.distance_atr,
                "extension_atr": st.extension_atr,
                "lead_time_sec": st.lead_time_sec,
                "tbt_scout_promoted": st.tbt_scout_promoted,
                "signals": eff_signals,
            }
            if sec_meta is not None:
                arm_metrics["seconds_15s_acceptance"] = sec_meta

            arm_alert = alert_cls(
                alert_id=aid_arm,
                alert_type="LEVEL_ARMED_TRIGGER",
                stage=eff_stage,
                symbol=st.symbol,
                exchange=exch_arm,
                segment=seg_arm,
                direction=st.direction,
                headline=(
                    f"{st.symbol} {'TRIGGERED' if eff_stage == 'IGNITED' else 'ARMED Pre-Breakout'} "
                    f"@ {st.anchor_name} ₹{st.anchor_price:,.1f}"
                ),
                summary=(
                    f"Causal {st.direction} level setup near {st.anchor_name} "
                    f"(dist={st.distance_atr:.2f} ATR). {', '.join(st.confirmation_reasons[:3])}"
                ),
                ltp=float(st.spot),
                underlying_spot=float(st.spot),
                trigger_level=float(st.anchor_price),
                stop_loss=float(st.stop_loss),
                initial_stop_loss=float(st.stop_loss),
                structural_spot_sl=float(st.stop_loss),
                target_level=float(st.target_1),
                no_chase_boundary=float(st.no_chase_boundary)
                if st.no_chase_boundary is not None
                else None,
                confidence=eff_conf,
                created_at=now_arm.strftime("%Y-%m-%d %H:%M:%S IST"),
                triggered_at=eff_triggered_at,
                is_live=True,
                environment="LIVE",
                metrics=arm_metrics,
            )
            if record_alert_fn and time.monotonic() >= (deadline - 0.5):
                logger.debug(
                    "[UniverseScheduler] Armed radar budget elapsed before recording %s.",
                    st.symbol,
                )
                break
            try:
                from engine.signal_enrichment import enrich_alert_with_feature_bus

                enrich_alert_with_feature_bus(
                    arm_alert,
                    df_5m=shadow_ohlcv.get(st.symbol),
                    quotes_map=quotes_map,
                )
            except Exception as e_fb_arm:
                logger.debug(
                    f"[UniverseScheduler] Armed radar FeatureBus enrichment note: {e_fb_arm}"
                )
            if time.monotonic() >= (deadline - 1.5):
                logger.debug(
                    "[UniverseScheduler] Armed radar budget low before F&O enrichment for %s; deferring remaining.",
                    st.symbol,
                )
                break
            try:
                enrich_fno_fn(arm_alert)
            except Exception as e_fno_arm:
                logger.debug(f"[UniverseScheduler] Armed radar F&O enrichment note: {e_fno_arm}")
            if time.monotonic() >= (deadline - 0.4):
                logger.debug(
                    "[UniverseScheduler] Armed radar budget exhausted after enrichment for %s; deferring.",
                    st.symbol,
                )
                break
            if record_alert_fn(arm_alert):
                recorded.append(arm_alert)
    finally:
        if pool_tls is not None:
            pool_tls.deadline = prev_dl
        if set_rate_dl is not None:
            set_rate_dl(prev_rate_dl)

    return recorded


def pick_today_expiry_index(
    targets: Sequence[str],
    now_ist: Optional[datetime] = None,
) -> Optional[str]:
    """Identify which watched index expires today via canonical listed contracts or schedule."""
    ref_dt = now_ist or datetime.now(IST)
    today_d = ref_dt.date()
    try:
        from market.contract_selection import get_listed_contracts

        for idx in targets:
            try:
                listed = get_listed_contracts(idx, as_of=ref_dt)
                if any(getattr(c, "expiry", None) == today_d for c in listed):
                    return str(idx)
            except Exception as exc_lc:
                logger.debug(f"[UniverseScheduler] Listed expiry probe skipped for {idx}: {exc_lc}")
    except Exception as exc_imp:
        logger.debug(f"[UniverseScheduler] Contract expiry lookup skipped: {exc_imp}")
    try:
        from engine.alert_expiry import is_expiry_day

        return next(
            (str(idx) for idx in targets if is_expiry_day(idx, ref_date=today_d)),
            None,
        )
    except Exception as exc_ed:
        logger.debug(f"[UniverseScheduler] Effective-dated expiry check skipped: {exc_ed}")
    return None


def warm_index_cycle_context(
    index_roots: Sequence[str],
    *,
    chains_map: dict[str, Any],
    ohlcv_map: dict[str, Any],
    resolve_exchange_fn: Callable[[str], str],
    get_index_ohlcv_fn: Callable[..., Any],
    wall_budget_sec: float = 5.5,
) -> None:
    """Warm index chains (OCM RAM first, bounded concurrent REST for misses) and 5m OHLCV."""
    from engine.shared_executors import get_io_executor
    from market.oc_manager import get_oc_manager
    from market.options import get_options_chain

    oc_mgr = get_oc_manager()
    missing_chains: list[str] = []
    for c_sym in index_roots:
        try:
            cached_ch = oc_mgr.get_cached_chain(c_sym)
            if cached_ch:
                chains_map[c_sym] = cached_ch
            else:
                missing_chains.append(c_sym)
        except Exception as ce:
            logger.debug(f"[UniverseScheduler] Index chain lookup failed for {c_sym}: {ce}")
            missing_chains.append(c_sym)

    budget = max(0.5, float(wall_budget_sec))
    ohlcv_deadline = time.monotonic() + budget

    def _warm_index_ohlcv_one(c_sym: str) -> tuple[str, Any]:
        try:
            from market.fyers_rate_gate import set_thread_rate_deadline

            prev_dl = set_thread_rate_deadline(ohlcv_deadline)
        except Exception:
            set_thread_rate_deadline = None  # type: ignore[assignment]
            prev_dl = None
        try:
            if time.monotonic() >= ohlcv_deadline - 0.15:
                return c_sym, None
            exch = resolve_exchange_fn(c_sym)
            return c_sym, get_index_ohlcv_fn(c_sym, interval="5minute", exchange=exch, days=2)
        except Exception as oe:
            logger.debug(f"[UniverseScheduler] Index OHLCV warm failed for {c_sym}: {oe}")
            return c_sym, None
        finally:
            if set_thread_rate_deadline is not None:
                set_thread_rate_deadline(prev_dl)

    def _store_index_ohlcv(c_sym: str, df_5m: Any) -> None:
        if df_5m is None:
            return
        ohlcv_map[f"{c_sym}:5m"] = df_5m
        if f"{c_sym}:15m" not in ohlcv_map:
            try:
                from market.ohlcv_utils import resample_5m_to_15m

                df_15m = resample_5m_to_15m(df_5m, min_bars=6)
                if df_15m is not None:
                    ohlcv_map[f"{c_sym}:15m"] = df_15m
            except Exception as re_exc:
                logger.debug(f"[UniverseScheduler] 15m resample skipped for {c_sym}: {re_exc}")

    roots_list = list(index_roots)
    if len(roots_list) == 1:
        sym_0, df_0 = _warm_index_ohlcv_one(roots_list[0])
        _store_index_ohlcv(sym_0, df_0)
    elif roots_list:
        executor = get_io_executor()
        futs = [executor.submit(_warm_index_ohlcv_one, c_sym) for c_sym in roots_list]
        try:
            for fut in concurrent.futures.as_completed(futs, timeout=budget):
                sym_r, df_r = fut.result()
                _store_index_ohlcv(sym_r, df_r)
        except concurrent.futures.TimeoutError:
            for fut in futs:
                if not fut.done():
                    fut.cancel()
            logger.debug(
                "[UniverseScheduler] Bounded index OHLCV warm reached %.1fs budget; proceeding with %d frames.",
                budget,
                len(ohlcv_map),
            )

    try:
        from engine.eod_store import get_cached_ohlcv_batch

        missing_daily = [s for s in index_roots if f"{s}:day" not in ohlcv_map]
        if missing_daily:
            daily_batch = get_cached_ohlcv_batch(missing_daily, days=60) or {}
            for d_sym, d_df in daily_batch.items():
                if d_df is not None and len(d_df) > 0:
                    ohlcv_map.setdefault(f"{str(d_sym).upper()}:day", d_df)
    except Exception as de:
        logger.debug(f"[UniverseScheduler] Index daily EOD warm skipped: {de}")
    if missing_chains:
        rem_budget = max(1.5, min(budget, (ohlcv_deadline + budget) - time.monotonic()))
        warm_cycle_target_chains(
            missing_chains,
            chains_map=chains_map,
            fetch_chain_fn=get_options_chain,
            watched_indices=index_roots,
            max_equity_chains=0,
            max_workers=min(4, len(missing_chains)),
            wall_budget_sec=rem_budget,
        )


def run_armed_radar_pretrigger_pass(
    *,
    shadow_syms: Sequence[str],
    ohlcv_map: dict[str, Any],
    features_map: dict[str, Any],
    quotes_map: Optional[dict[str, Any]],
    get_shared_intraday_df_fn: Callable[..., Any],
    generate_alert_id_fn: Callable[..., str],
    alert_cls: Any,
    enrich_fno_fn: Callable[[Any], Any],
    record_alert_fn: Callable[[Any], bool],
    pool_tls: Any = None,
    budget_sec: float = 12.0,
) -> list[Any]:
    """Run Step 1.95 Armed-Level Pre-Trigger Radar within an explicit wall-clock deadline."""
    from types import SimpleNamespace
    from engine.daily_levels import calculate_intraday_cvd
    from engine.feature_bus import compute_shared_features
    from engine.level_state_machine import armed_radar
    from market.fyers_rate_gate import set_thread_rate_deadline as _arm_set_dl
    from market.fyers_tbt_manager import fyers_tbt_manager, resolve_tradable_tbt_symbol

    prev_dl = getattr(pool_tls, "deadline", None) if pool_tls is not None else None
    prev_rate_dl = None
    armed_deadline = time.monotonic() + max(2.0, float(budget_sec))
    try:
        prev_rate_dl = _arm_set_dl(armed_deadline)
        if pool_tls is not None:
            pool_tls.deadline = armed_deadline

        shadow_ohlcv: dict[str, Any] = {}
        for s_key, s_df in ohlcv_map.items():
            if isinstance(s_key, str) and s_key.endswith(":5m"):
                shadow_ohlcv[s_key[:-3]] = s_df

        from engine.market_data_bus import get_ohlcv_cached_first
        from engine.shared_executors import get_io_executor

        missing_bg: list[tuple[str, str]] = []
        for s_sym in shadow_syms:
            c_sym = canonical_alert_symbol(s_sym).upper()
            if c_sym not in shadow_ohlcv:
                if time.monotonic() >= (armed_deadline - 1.5):
                    break
                ex_sym = "BSE" if c_sym in ("SENSEX", "BANKEX") else "NSE"
                df_cached = get_ohlcv_cached_first(
                    c_sym,
                    exchange=ex_sym,
                    interval="5minute",
                    days=2,
                    min_bars=12,
                    ohlcv_map=ohlcv_map,
                    allow_rest_fallback=False,
                )
                if df_cached is not None and not df_cached.empty:
                    shadow_ohlcv[c_sym] = df_cached
                    ohlcv_map.setdefault(f"{c_sym}:5m", df_cached)
                elif len(missing_bg) < 4:
                    missing_bg.append((c_sym, ex_sym))

        import os as _os_arm

        if missing_bg and not (
            _os_arm.environ.get("CHANAKYA_TESTING") == "1"
            or "PYTEST_CURRENT_TEST" in _os_arm.environ
        ):

            def _bg_hydrate_shadow(pairs: list[tuple[str, str]]) -> None:
                for b_sym, b_exch in pairs:
                    try:
                        get_shared_intraday_df_fn(
                            b_sym,
                            b_exch,
                            interval="5m",
                            days=2,
                            min_bars=12,
                            is_test_env=False,
                        )
                    except Exception as exc_bg:
                        logger.debug(
                            "[UniverseScheduler] Background shadow hydration failed for %s: %s",
                            b_sym,
                            exc_bg,
                        )

            try:
                get_io_executor().submit(_bg_hydrate_shadow, missing_bg)
            except Exception as exc_sub:
                logger.debug("[UniverseScheduler] Background shadow submit skipped: %s", exc_sub)

        if not shadow_ohlcv or time.monotonic() >= (armed_deadline - 1.0):
            return []

        arm_daily_levels = warm_armed_radar_daily_levels(
            list(shadow_ohlcv.keys()),
            quotes_map=quotes_map,
            ohlcv_map=ohlcv_map,
            wall_budget_sec=2.0,
        )
        arm_cvd: dict[str, Any] = {}
        arm_depth: dict[str, dict[str, Any]] = {}
        arm_internals: dict[str, Any] = {}

        for c_sym, df_5 in shadow_ohlcv.items():
            if c_sym not in features_map and df_5 is not None and len(df_5) >= 15:
                try:
                    _fv_arm = compute_shared_features(c_sym, df_5, use_cache=True)
                    if isinstance(_fv_arm, dict) and _fv_arm.get("status") == "AVAILABLE":
                        features_map[c_sym] = _fv_arm
                except Exception as exc_fa:
                    logger.debug(
                        "[UniverseScheduler] Armed feature fill skipped for %s: %s", c_sym, exc_fa
                    )
            try:
                if df_5 is not None and len(df_5) >= 5:
                    _, cvd_slp, cvd_div = calculate_intraday_cvd(df_5)
                    arm_cvd[c_sym] = SimpleNamespace(
                        sample_count=len(df_5),
                        cvd_divergence=cvd_div,
                        cvd_bias=(
                            "BULLISH" if cvd_slp > 0 else ("BEARISH" if cvd_slp < 0 else "NEUTRAL")
                        ),
                    )
            except Exception as exc_cvd:
                logger.debug("[UniverseScheduler] Armed CVD skipped for %s: %s", c_sym, exc_cvd)
            try:
                tbt_k = resolve_tradable_tbt_symbol(c_sym) or c_sym
                dp = fyers_tbt_manager.get_50_depth(tbt_k)
                if isinstance(dp, dict) and dp.get("status") == "LIVE":
                    arm_depth[c_sym] = dp
            except Exception as exc_dp:
                logger.debug(
                    "[UniverseScheduler] Armed TBT depth skipped for %s: %s", c_sym, exc_dp
                )

        try:
            from engine.market_internals import compute_index_internals

            for idx_i in ("NIFTY", "BANKNIFTY", "SENSEX"):
                if idx_i in shadow_ohlcv:
                    rep_i = compute_index_internals(idx_i, ws_only=True)
                    if rep_i is not None and getattr(rep_i, "status", None) == "AVAILABLE":
                        arm_internals[idx_i] = rep_i
        except Exception as exc_mi:
            logger.debug("[UniverseScheduler] Armed market internals skipped: %s", exc_mi)

        if (armed_deadline - time.monotonic()) <= 0.5:
            return []

        armed_states = armed_radar.evaluate_universe(
            shadow_syms,
            ohlcv_5m_map=shadow_ohlcv,
            daily_levels_map=arm_daily_levels,
            internals_map=arm_internals,
            quotes_map=quotes_map,
            cvd_map=arm_cvd,
            depth_map=arm_depth,
            features_map=features_map,
            promote_tbt=True,
        )
        rem_arm_budget = armed_deadline - time.monotonic()
        if rem_arm_budget <= 0.5:
            return []
        return record_armed_radar_alerts(
            armed_states,
            shadow_ohlcv=shadow_ohlcv,
            quotes_map=quotes_map,
            generate_alert_id_fn=generate_alert_id_fn,
            alert_cls=alert_cls,
            enrich_fno_fn=enrich_fno_fn,
            record_alert_fn=record_alert_fn,
            pool_tls=pool_tls,
            budget_sec=min(4.0, rem_arm_budget),
            allow_seconds_rest=False,
        )
    finally:
        if pool_tls is not None:
            pool_tls.deadline = prev_dl
        _arm_set_dl(prev_rate_dl)
