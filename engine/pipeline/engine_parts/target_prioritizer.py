"""
engine/pipeline/engine_parts/target_prioritizer.py — Priority target selection and RAM 5m map helpers.
"""

from __future__ import annotations

from datetime import time as dtime
import logging
import os
import threading
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    INDEX_GG4_DESK_ROOTS,
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    pass

logger = logging.getLogger("engine.auto_alert_engine")


class EngineTargetPrioritizerMixin:
    def _get_prioritized_targets(
        self,
        max_targets: Optional[int] = None,
        quotes_map: Optional[dict[str, Any]] = None,
        stagger_rotate: bool = True,
        cycle_index: Optional[int] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[str]:
        """Returns targets prioritized dynamically by Real-Time Velocity Score & Expiry."""

        now_m = aae_facade().time.monotonic()
        from engine.alert_preferences import alert_preferences

        policy_cur = aae_facade().get_discovery_policy()
        if quotes_map is None:
            try:
                _q_syms = aae_facade().resolve_desk_quote_symbols(
                    policy_cur, self.watched_equities if policy_cur.index_screener_desk else None
                )
                quotes_map = (
                    self._get_cycle_quotes(_q_syms) if _q_syms else self._get_cycle_quotes()
                )
            except Exception:
                quotes_map = None
        if policy_cur.index_gg4_desk:
            gg4_idx = [
                s for s in INDEX_GG4_DESK_ROOTS if alert_preferences.is_segment_allowed("FNO_INDEX")
            ]
            return gg4_idx[:max_targets] if max_targets else gg4_idx
        index_allowed = alert_preferences.is_segment_allowed("FNO_INDEX")
        lock = getattr(self, "_prioritized_targets_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._prioritized_targets_lock = lock
        cached_targets = None
        cached_surge_set = None
        with lock:
            cache = getattr(self, "_prioritized_targets_cache", None)
            surge_set_cache = getattr(self, "_prioritized_surge_set_cache", set())
            ts = getattr(self, "_prioritized_targets_ts", 0.0)
            ttl = getattr(self, "_prioritized_targets_ttl", 30.0)
            if (
                cache
                and getattr(self, "_prioritized_targets_index_allowed", None) == index_allowed
                and getattr(self, "_prioritized_targets_profile", None) == policy_cur.profile
                and (now_m - ts < ttl)
            ):
                cached_targets = list(cache)
                cached_surge_set = set(surge_set_cache)
        if cached_targets is not None:
            return self._slice_and_rotate_targets(
                targets=cached_targets,
                surge_set=cached_surge_set or set(),
                max_targets=max_targets,
                stagger_rotate=stagger_rotate,
                cycle_index=cycle_index,
            )
        targets: list[str] = []
        if index_allowed:
            watched_idx = list(
                aae_facade().resolve_desk_index_roots(
                    policy_cur, getattr(self, "_watched_indices", None)
                )
            )
            try:
                from engine.index_velocity import get_prioritized_index_symbols

                targets = get_prioritized_index_symbols(
                    watched_idx, quotes_map=quotes_map, ohlcv_map=ohlcv_map
                )
            except Exception:
                targets = list(watched_idx)
            now_ist = aae_facade().datetime.now(IST)
            from engine.pipeline.universe_scheduler import pick_today_expiry_index

            today_expiry = pick_today_expiry_index(targets, now_ist=now_ist)
            if today_expiry and today_expiry in targets and targets[0] != today_expiry:
                targets.remove(today_expiry)
                targets.insert(0, today_expiry)

        # Prioritize active momentum equities and opening drive heavyweights

        from engine.streaming_screener import get_streaming_target_boosts

        surge_set, stream_bonus_scores = get_streaming_target_boosts(
            is_gg4_desk=policy_cur.index_gg4_desk,
            override_watched=bool(getattr(self, "_override_watched_equities", False)),
        )
        try:
            from market.quotes import _QUOTE_CACHE, _quote_cache_lock

            now_ist = aae_facade().datetime.now(IST)
            today_slug = now_ist.strftime("%Y%m%d")

            is_opening_session = dtime(9, 15) <= now_ist.time() <= dtime(9, 45)
            is_orb_session = dtime(9, 30) <= now_ist.time() <= dtime(10, 30)

            core_heavyweights = {
                "RELIANCE",
                "HDFCBANK",
                "ICICIBANK",
                "INFY",
                "TCS",
                "SBIN",
                "AXISBANK",
                "KOTAKBANK",
                "TATASTEEL",
                "LT",
                "BHARTIARTL",
                "ITC",
            }

            active_movers: list[tuple[float, str]] = []

            other_equities: list[str] = []

            _qc_snap: dict[str, Any] = {}
            _qc_now = aae_facade().time.time()
            with _quote_cache_lock:
                for _qk in list(self.watched_equities):
                    _qclean = (
                        _qk.replace(".NS", "")
                        .replace("NSE:", "")
                        .replace("BSE:", "")
                        .strip()
                        .upper()
                    )
                    for _k in (_qclean, f"NSE:{_qclean}", f"BSE:{_qclean}", f"{_qclean}.NS", _qk):
                        if _k in _QUOTE_CACHE and _k not in _qc_snap:
                            _q_ts, _q_val = _QUOTE_CACHE[_k]
                            if (_qc_now - _q_ts) <= 90.0:
                                _qc_snap[_k] = _q_val

            for s in self.watched_equities:
                clean = s.replace(".NS", "").replace("NSE:", "").replace("BSE:", "").strip().upper()
                cached_q = None
                for key in (clean, f"NSE:{clean}", f"BSE:{clean}", f"{clean}.NS", s):
                    if quotes_map and key in quotes_map:
                        cached_q = quotes_map[key]
                        break
                    if self._cycle_quotes_cache and key in self._cycle_quotes_cache:
                        cached_q = self._cycle_quotes_cache[key]
                        break
                    if key in _qc_snap:
                        cached_q = _qc_snap[key]
                        break

                chg = abs(getattr(cached_q, "change_pct", 0.0) or 0.0) if cached_q else 0.0
                open_p = float(getattr(cached_q, "open", 0.0) or 0.0) if cached_q else 0.0
                ltp_p = (
                    float(
                        getattr(cached_q, "last_price", 0.0) or getattr(cached_q, "ltp", 0.0) or 0.0
                    )
                    if cached_q
                    else 0.0
                )
                intraday_chg = (
                    (abs(ltp_p - open_p) / open_p * 100.0) if (open_p > 0 and ltp_p > 0) else 0.0
                )
                effective_move = max(chg, intraday_chg)
                q_vol = float(getattr(cached_q, "volume", 0.0) or 0.0) if cached_q else 0.0
                rvol_val = (
                    float(
                        getattr(cached_q, "rvol", 0.0) or getattr(cached_q, "bar_rvol", 0.0) or 0.0
                    )
                    if cached_q
                    else 0.0
                )
                if q_vol > 0:
                    try:
                        from engine.detectors.intraday_spark import get_cached_avg_vol_only

                        _cached_av_vol = get_cached_avg_vol_only(clean)
                        if _cached_av_vol and _cached_av_vol > 0:
                            rvol_val = aae_facade().compute_time_of_day_rvol(
                                q_vol,
                                _cached_av_vol,
                                ref_dt=now_ist if "now_ist" in locals() else None,
                            )
                    except Exception as e_rvol_cache:
                        logger.debug(
                            f"[AutoAlertEngine] Session avg-vol RVOL fallback for {clean}: {e_rvol_cache}"
                        )

                if effective_move >= 3.0 or rvol_val >= 2.2:
                    surge_set.add(s)
                    surge_set.add(clean)

                orb_break_boost = False
                if is_orb_session and ltp_p > 0:
                    orb_cached = (
                        self._cached_orb_levels.get(f"NSE:{clean}")
                        or self._cached_orb_levels.get(f"BSE:{clean}")
                        or self._cached_orb_levels.get(clean)
                    )
                    if orb_cached and orb_cached[0] == today_slug:
                        _, orh_c, orl_c, _, _ = orb_cached
                        is_fresh_bull_orb = orh_c > 0 and 0.0 < ((ltp_p - orh_c) / orh_c) <= 0.012
                        is_fresh_bear_orb = orl_c > 0 and 0.0 < ((orl_c - ltp_p) / orl_c) <= 0.012
                        if is_fresh_bull_orb or is_fresh_bear_orb:
                            orb_break_boost = True
                            surge_set.add(s)
                            surge_set.add(clean)
                    else:
                        high_p = float(getattr(cached_q, "high", 0.0) or 0.0) if cached_q else 0.0
                        low_p = float(getattr(cached_q, "low", 0.0) or 0.0) if cached_q else 0.0
                        at_day_extreme = (high_p > 0 and ltp_p >= high_p * 0.997) or (
                            low_p > 0 and ltp_p <= low_p * 1.003
                        )
                        if at_day_extreme and effective_move >= 1.25:
                            orb_break_boost = True

                is_hw = clean in core_heavyweights
                threshold = (
                    0.20
                    if (is_opening_session and is_hw)
                    else (0.80 if is_opening_session else 1.20)
                )
                early_rvol_breakout = (rvol_val >= 1.75 and effective_move >= 0.40) or (
                    is_hw and effective_move >= 0.30 and rvol_val >= 1.35
                )

                ss_boost = stream_bonus_scores.get(clean, 0.0)
                if (
                    effective_move >= threshold
                    or early_rvol_breakout
                    or orb_break_boost
                    or ss_boost >= 1.5
                ):
                    prio_score = max(
                        effective_move * (1.35 if rvol_val >= 1.75 else 1.0),
                        ss_boost,
                    )
                    if orb_break_boost:
                        prio_score = max(prio_score, effective_move) * 1.30
                    active_movers.append((prio_score, s))
                else:
                    other_equities.append(s)

            active_movers.sort(key=lambda x: x[0], reverse=True)

            # Sector RRG + Live Intraday Sector Rotation Booster (Bidirectional):
            # Promote equities whose parent sectors are actively rotating in daily RRG OR surging >=1.0% intraday
            sector_boosted: list[str] = []
            try:
                import inspect as _insp_rrg
                from analysis.sector_rotation import get_directional_sector_constituents
                from analysis.universe import get_stock_sector

                _rrg_kw: dict[str, Any] = {}
                try:
                    if (
                        "non_blocking"
                        in _insp_rrg.signature(get_directional_sector_constituents).parameters
                    ):
                        _rrg_kw["non_blocking"] = True
                except (TypeError, ValueError) as exc_sig:
                    logger.debug(
                        f"[AutoAlertEngine] RRG constituents signature check skipped: {exc_sig}"
                    )
                dir_constituents = get_directional_sector_constituents(**_rrg_kw)
                rotating_syms = dir_constituents.get("BULLISH", set()) | dir_constituents.get(
                    "BEARISH", set()
                )
                # Zero-REST live intraday sector breadth from cached quotes
                sec_moves: dict[str, list[float]] = {}
                sym_sec_map: dict[str, str] = {}
                for s in self.watched_equities:
                    clean_s = (
                        s.replace(".NS", "").replace("NSE:", "").replace("BSE:", "").strip().upper()
                    )
                    sid, _ = get_stock_sector(clean_s)
                    if sid and sid != "index":
                        sym_sec_map[clean_s] = sid
                        cq = None
                        for k in (clean_s, f"NSE:{clean_s}", f"BSE:{clean_s}", f"{clean_s}.NS", s):
                            if quotes_map and k in quotes_map:
                                cq = quotes_map[k]
                                break
                            if self._cycle_quotes_cache and k in self._cycle_quotes_cache:
                                cq = self._cycle_quotes_cache[k]
                                break
                        if cq is not None:
                            c_pct = float(getattr(cq, "change_pct", 0.0) or 0.0)
                            sec_moves.setdefault(sid, []).append(c_pct)
                hot_intraday_sectors = {
                    sid
                    for sid, vals in sec_moves.items()
                    if len(vals) >= 2 and abs(sum(vals) / len(vals)) >= 1.0
                }
                for s in other_equities:
                    clean_u = s.replace(".NS", "").replace("NSE:", "").strip().upper()
                    if clean_u not in core_heavyweights and (
                        clean_u in rotating_syms or sym_sec_map.get(clean_u) in hot_intraday_sectors
                    ):
                        sector_boosted.append(s)
            except Exception as _e_sec_boost:
                logger.debug(
                    f"[AutoAlertEngine] Bidirectional Sector RRG booster error: {_e_sec_boost}"
                )

            sector_boosted_set = set(sector_boosted)

            if is_opening_session:
                # During opening drive window, ensure remaining heavyweights and leading sector constituents precede broad market equities

                hw_remaining = [
                    s
                    for s in other_equities
                    if s.replace(".NS", "").replace("NSE:", "").strip().upper() in core_heavyweights
                ]

                non_hw_remaining = [
                    s
                    for s in other_equities
                    if s.replace(".NS", "").replace("NSE:", "").strip().upper()
                    not in core_heavyweights
                    and s not in sector_boosted_set
                ]

                sorted_equities = (
                    [s for _, s in active_movers] + sector_boosted + hw_remaining + non_hw_remaining
                )

            else:
                remaining_other = [s for s in other_equities if s not in sector_boosted_set]
                sorted_equities = [s for _, s in active_movers] + sector_boosted + remaining_other

        except Exception as _e_sort:
            logger.debug(f"[AutoAlertEngine] Prioritizing targets sorting fallback: {_e_sort}")
            sorted_equities = list(self.watched_equities)

        for s in sorted_equities:
            if not index_allowed and (
                s in self._watched_indices
                or s
                in (
                    "NIFTY",
                    "BANKNIFTY",
                    "FINNIFTY",
                    "MIDCPNIFTY",
                    "SENSEX",
                    "BANKEX",
                    "NIFTYNXT50",
                    "NIFTYFPI",
                )
            ):
                continue

            if s not in targets:
                targets.append(s)

        with lock:
            self._prioritized_targets_cache = list(targets)
            self._prioritized_surge_set_cache = set(surge_set)

            self._prioritized_targets_ts = now_m

            self._prioritized_targets_index_allowed = index_allowed
            self._prioritized_targets_profile = policy_cur.profile

        return self._slice_and_rotate_targets(
            targets=targets,
            surge_set=surge_set,
            max_targets=max_targets,
            stagger_rotate=stagger_rotate,
            cycle_index=cycle_index,
        )

    def _rank_candidates_by_velocity(
        self, candidates: list[str], quotes_map: Optional[dict[str, Any]] = None
    ) -> list[str]:
        """Rank equity candidates by live intraday turnover (Cr) and velocity (abs change %)."""
        if not quotes_map or not candidates:
            return list(candidates)

        def _v_score(sym: str) -> float:
            q = quotes_map.get(f"NSE:{sym}") or quotes_map.get(sym)
            if not q:
                return 0.0
            chg = abs(float(getattr(q, "change_pct", 0.0) or 0.0))
            vol = float(getattr(q, "volume", 0.0) or 0.0)
            ltp = float(getattr(q, "last_price", 0.0) or getattr(q, "ltp", 0.0) or 0.0)
            turnover_cr = (ltp * vol) / 1e7 if (ltp > 0 and vol > 0) else 0.0
            from engine.position_sizer import get_lot_size

            lot_sz = get_lot_size(sym) or 1
            is_fno = lot_sz > 1
            is_liquid = (
                (vol > 300000) or (turnover_cr >= 10.0) or (is_fno and (vol / max(1, lot_sz) >= 60))
            )
            return chg * (1.5 if is_liquid else 1.0)

        return sorted(candidates, key=_v_score, reverse=True)

    def _select_staggered_targets(
        self,
        eq_candidates: list[str],
        cycle_step: int,
        base_targets: list[str],
        max_total_targets: int = 15,
        anchor_count: int = 5,
        max_pool_depth: int = 50,
    ) -> list[str]:
        """
        Dynamically selects targets for a detector cycle, guaranteeing len(targets) <= max_total_targets
        while rotating through the top `max_pool_depth` candidates across cycles.
        """
        targets = list(base_targets)
        if not eq_candidates:
            return targets[:max_total_targets]

        remaining_budget = max(0, max_total_targets - len(targets))
        if remaining_budget == 0:
            return targets[:max_total_targets]

        # 1. Anchors: Top high-velocity candidates up to anchor_count
        anchors = []
        for s in eq_candidates:
            if len(anchors) >= min(anchor_count, remaining_budget):
                break
            if s not in targets:
                anchors.append(s)
                targets.append(s)

        remaining_budget = max(0, max_total_targets - len(targets))
        if remaining_budget == 0:
            return targets[:max_total_targets]

        # 2. Pool for rotation: from anchor_count up to max_pool_depth
        pool = [s for s in eq_candidates[anchor_count:max_pool_depth] if s not in targets]
        if not pool:
            pool = [s for s in eq_candidates if s not in targets]

        if pool:
            chunk_size = remaining_budget
            num_chunks = max(1, (len(pool) + chunk_size - 1) // chunk_size)
            chunk_idx = cycle_step % num_chunks
            start_idx = chunk_idx * chunk_size
            rotating = pool[start_idx : start_idx + chunk_size]
            if len(rotating) < chunk_size and len(pool) > len(rotating):
                wrap_needed = chunk_size - len(rotating)
                for item in pool[:wrap_needed]:
                    if item not in rotating:
                        rotating.append(item)
            for s in rotating:
                if len(targets) >= max_total_targets:
                    break
                targets.append(s)

        return targets[:max_total_targets]

    def _get_ram_5m_ohlcv_map(self, symbols: list[str]) -> dict[str, Any]:
        """Collect available 5m & 15m candle tails strictly from in-RAM MarketMatrix (10s TTL cache)."""
        if (
            os.environ.get("CHANAKYA_TESTING") == "1"
            or os.environ.get("DEPLOY_MODE") == "test"
            or "PYTEST_CURRENT_TEST" in os.environ
        ):
            return {}
        now_m = aae_facade().time.monotonic()
        c_lock = getattr(self, "_ram_5m_cache_lock", None)
        if c_lock is None:
            c_lock = threading.Lock()
            self._ram_5m_cache_lock = c_lock
        with c_lock:
            cached = getattr(self, "_ram_5m_cache_entry", None)
            if cached and cached[0] == len(symbols) and (now_m - cached[1]) < 10.0:
                return dict(cached[2])
        out: dict[str, Any] = {}
        try:
            from market.ohlcv_utils import get_fresh_ram_candles

            for sym in symbols:
                clean = aae_facade().canonical_alert_symbol(sym).upper()
                df5 = get_fresh_ram_candles(
                    clean, timeframe="5m", limit=60, max_age_sec=720.0, min_bars=4
                )
                if df5 is not None:
                    out[f"{clean}:5m"] = df5
                    out[f"NSE:{clean}:5m"] = df5
                df15 = get_fresh_ram_candles(
                    clean, timeframe="15m", limit=45, max_age_sec=1500.0, min_bars=4
                )
                if df15 is not None:
                    out[f"{clean}:15m"] = df15
                    out[f"NSE:{clean}:15m"] = df15
        except Exception as e_mm:
            logger.debug(f"[AutoAlertEngine] RAM 5m/15m hydration skipped: {e_mm}")
        with c_lock:
            self._ram_5m_cache_entry = (len(symbols), aae_facade().time.monotonic(), out)
        return out

    def _get_focused_equity_universe(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        *,
        bucket: str = "intraday_movers",
        cap: int = 35,
    ) -> list[str]:
        """Return screener-narrowed F&O equity focus list (preserving explicit test overrides)."""
        base_eq = list(self.watched_equities)
        if getattr(self, "_override_watched_equities", False) or len(base_eq) <= cap:
            return base_eq
        try:
            from engine.pipeline.universe_scheduler import select_mission_focus_equities

            ram_5m = self._get_ram_5m_ohlcv_map(base_eq) if quotes_map else None
            return select_mission_focus_equities(
                base_eq,
                quotes_map=quotes_map,
                bucket=bucket,
                top_n=cap,
                ohlcv_map=ram_5m,
            )
        except Exception as e_f:
            logger.debug(f"[AutoAlertEngine] Focused universe resolution fallback: {e_f}")
            if quotes_map:
                return self._rank_candidates_by_velocity(base_eq, quotes_map=quotes_map)[:cap]
            return base_eq[:cap]

    def _select_staggered_focused(
        self,
        base_indices: list[str],
        quotes_map: Optional[dict[str, Any]],
        *,
        counter_attr: str,
        bucket: str = "intraday_movers",
        max_total_targets: int = 15,
        anchor_count: int = 5,
        max_pool_depth: int = 40,
    ) -> list[str]:
        """Select staggered targets from active cycle focus leaders instead of full 220+ universe."""
        from engine.pipeline.universe_scheduler import (
            resolve_active_scan_indices,
            resolve_cycle_shared_equity_targets,
        )

        active_base = resolve_active_scan_indices(
            getattr(self, "_watched_indices", None), default_roots=base_indices
        )
        if aae_facade().get_discovery_policy().index_gg4_desk:
            return active_base
        shared_state = getattr(self, "_active_cycle_shared_equities", None)
        shared_list = None
        if (
            isinstance(shared_state, tuple)
            and len(shared_state) == 2
            and aae_facade().time.monotonic() <= float(shared_state[0] or 0.0)
        ):
            shared_list = resolve_cycle_shared_equity_targets(
                shared_state[1],
                exclude=active_base,
                max_targets=max(8, max_total_targets),
            )
        focused = self._get_focused_equity_universe(
            quotes_map=quotes_map,
            bucket=bucket,
            cap=max_pool_depth,
        )
        ranked = self._rank_candidates_by_velocity(focused, quotes_map) if quotes_map else focused
        if shared_list:
            shared_set = set(shared_list)
            ranked = list(shared_list) + [s for s in ranked if s not in shared_set]
        step = int(getattr(self, counter_attr, 0) or 0)
        setattr(self, counter_attr, step + 1)
        return self._select_staggered_targets(
            eq_candidates=ranked,
            cycle_step=step,
            base_targets=active_base,
            max_total_targets=max_total_targets,
            anchor_count=anchor_count,
            max_pool_depth=max_pool_depth,
        )

    def _select_early_mover_targets(
        self,
        quotes_map: Optional[dict[str, Any]],
        *,
        base_targets: Any = (),
        max_total_targets: int = 30,
        anchor_count: int = 12,
        max_pool_depth: int = 60,
        counter_attr: str = "_scalp_cycle_counter",
    ) -> list[str]:
        """Select velocity-prioritized + staggered F&O targets without static truncation."""
        eq_cands = list(self.watched_equities)
        base_list = list(base_targets)
        if quotes_map:
            from engine.pipeline.universe_scheduler import identify_early_fno_movers

            ram_5m = self._get_ram_5m_ohlcv_map(eq_cands)
            ranked_eq = identify_early_fno_movers(
                eq_cands, quotes_map=quotes_map, top_n=max_pool_depth, ohlcv_map=ram_5m
            )
            cycle_n = int(getattr(self, counter_attr, 0) or 0)
            setattr(self, counter_attr, cycle_n + 1)
            return self._select_staggered_targets(
                ranked_eq,
                cycle_step=cycle_n,
                base_targets=base_list,
                max_total_targets=max_total_targets,
                anchor_count=anchor_count,
                max_pool_depth=max_pool_depth,
            )

        focused_fallback = self._get_focused_equity_universe(
            quotes_map=None, bucket="intraday_movers", cap=max_total_targets
        )
        targets = list(base_list)
        for eq_sym in focused_fallback:
            if eq_sym not in targets:
                targets.append(eq_sym)
        return targets[:max_total_targets]
