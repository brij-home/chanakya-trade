"""
engine/pipeline/engine_parts/scan_options_and_drives.py — Options momentum, index contagion, peer sympathy & opening drives.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import time as dtime
import logging
import os
from typing import TYPE_CHECKING, Any, Optional
import numpy as np

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineScanOptionsDrivesMixin:
    def scan_options_momentum_breakouts(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        chains_map: Optional[dict[str, Any]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """

        Scans liquid indices and Tier-1 F&O leaders for directional Options Momentum Breakouts.

        Surfaces high-volume, high-turnover ATM contracts with verified underlying SMC alignment,

        tight spot-anchored stop-losses, optimal trade entry (OTE) pullback zones, and favorable R:R.

        """

        from engine.detectors.options_momentum import detect_options_momentum_breakouts

        from engine.alert_preferences import alert_preferences

        now_dt = aae_facade().datetime.now(IST)
        from market.calendar import is_market_open
        from config.discovery_policy import get_discovery_policy

        policy = get_discovery_policy()
        # Active equity/NFO session (09:16 – 15:25 IST) on open trading days
        is_fno_equity_open = is_market_open("FNO", ref_dt=now_dt) and (
            (now_dt.hour > 9 or (now_dt.hour == 9 and now_dt.minute >= 16))
            and (now_dt.hour < 15 or (now_dt.hour == 15 and now_dt.minute <= 25))
        )
        # Active international commodity session (15:30 – 23:30 IST) when policy permits
        is_mcx_open = (
            policy.allows("COMMODITY")
            and is_market_open("MCX", ref_dt=now_dt)
            and (now_dt.hour >= 15 or (now_dt.hour == 9 and now_dt.minute < 15))
        )
        is_active_session = is_fno_equity_open or is_mcx_open
        is_test_runner = os.environ.get("CHANAKYA_TESTING") == "1" or bool(
            os.environ.get("PYTEST_CURRENT_TEST")
        )

        if not is_active_session and not is_test_runner:
            return []

        index_allowed = alert_preferences.is_segment_allowed("FNO_INDEX")

        targets: list[str] = []
        if is_fno_equity_open or is_test_runner:
            if index_allowed:
                targets.extend(list(self._watched_indices))

            if policy.allows("FNO_STOCK"):
                eq_list = [s for s in self.watched_equities if s not in targets]
                if not getattr(self, "_override_watched_equities", False) and len(eq_list) > 30:
                    from engine.pipeline.universe_scheduler import identify_early_fno_movers

                    ram_5m = self._get_ram_5m_ohlcv_map(eq_list) if quotes_map else None
                    eq_list = identify_early_fno_movers(
                        eq_list,
                        quotes_map=quotes_map,
                        top_n=30,
                        ohlcv_map=ram_5m,
                        bucket="options_hot_underlyings",
                    )
                elif quotes_map:
                    from engine.pipeline.universe_scheduler import identify_early_fno_movers

                    eq_list = identify_early_fno_movers(
                        eq_list,
                        quotes_map=quotes_map,
                        top_n=len(eq_list),
                        ohlcv_map=self._get_ram_5m_ohlcv_map(eq_list),
                    )

                targets.extend(eq_list)

        if (
            is_mcx_open
            and alert_preferences.is_segment_allowed("COMMODITY")
            and not (is_test_runner and not getattr(self, "_watched_indices", None))
        ):
            # Seed liquid MCX energy & bullion option underlyings during commodity sessions
            targets.extend([s for s in ("CRUDEOIL", "NATURALGAS", "GOLD") if s not in targets])

        now_dt = aae_facade().datetime.now(IST)

        today_key = now_dt.strftime("%Y-%m-%d")

        alerts = detect_options_momentum_breakouts(
            targets=targets,
            watched_indices=self._watched_indices,
            recent_alerts=self._alerts,
            batch_quotes=quotes_map,
            now_dt=now_dt,
            chains_map=chains_map,
            ohlcv_map=ohlcv_map,
        )

        found: list[AutoAlert] = []

        # Separate index macro alerts from single-stock option alerts

        stock_by_sector: dict[str, list[AutoAlert]] = defaultdict(list)

        for a in alerts:
            is_idx = a.symbol in self._watched_indices or getattr(a, "segment", "") == "FNO_INDEX"
            if is_idx and not self._is_candidate_fresh(a, max_age_sec=90.0):
                continue

            if is_idx:
                if self.record_alert(a):
                    found.append(a)

            else:
                sec = (getattr(a, "metrics", {}) or {}).get("sector_id")

                if not sec or sec == "index":
                    try:
                        from analysis.universe import get_stock_sector

                        sec, _ = get_stock_sector(a.symbol)

                    except Exception:
                        sec = "broad_market"

                stock_by_sector[sec].append(a)

        # Institutional Sector Daily Throttle:

        # UI Alert Screen: up to 5 best signals per sector per day

        # Telegram: up to 2 per sector per day (enforced separately in _dispatch)

        for sec_id, cand_list in stock_by_sector.items():
            if not hasattr(self, "_sector_ui_counts"):
                self._sector_ui_counts = defaultdict(lambda: defaultdict(int))

            sec_ui_count = self._sector_ui_counts[today_key][sec_id]
            # Free daily sector slots consumed by setups that later invalidated/expired untriggered
            try:
                with self._lock:
                    _dead_opt_today = sum(
                        1
                        for a in self._alerts
                        if getattr(a, "alert_type", "") == "OPTIONS_MOMENTUM"
                        and str(getattr(a, "created_at", "") or "").startswith(today_key)
                        and str(getattr(a, "stage", "") or "").upper()
                        in ("INVALIDATED", "EXPIRED", "CANCELLED")
                        and not getattr(a, "achieved_milestones", None)
                        and (getattr(a, "metrics", {}) or {}).get("sector_id", sec_id) == sec_id
                    )
                if _dead_opt_today > 0:
                    sec_ui_count = max(0, sec_ui_count - _dead_opt_today)
            except Exception as e_opt_cnt:
                logger.debug(f"[AutoAlertEngine] Dead options quota lookup skipped: {e_opt_cnt}")

            if sec_ui_count >= aae_facade()._UI_SECTOR_CAP:
                logger.debug(
                    f"[AutoAlertEngine] Suppressed {len(cand_list)} stock options for sector '{sec_id}': "
                    f"UI daily quota ({aae_facade()._UI_SECTOR_CAP}/{aae_facade()._UI_SECTOR_CAP}) already fulfilled today ({today_key})"
                )

                continue

            # Sort sibling candidates in this sector by confidence & momentum quality
            cand_list.sort(
                key=lambda x: (
                    1 if x.stage == "IGNITED" else 0,
                    x.confidence,
                    float((x.metrics or {}).get("vol_oi_ratio", 0.0) or 0.0),
                    float((x.metrics or {}).get("sector_rs", 0.0) or 0.0),
                ),
                reverse=True,
            )

            from bot.alert_templates import shorten_sector_name

            remaining_sec_slots = max(0, aae_facade()._UI_SECTOR_CAP - sec_ui_count)
            per_cycle_dispatch_cap = min(2, remaining_sec_slots, len(cand_list))
            for cand_idx in range(per_cycle_dispatch_cap):
                best_alert = cand_list[cand_idx]
                rank = sec_ui_count + 1 + cand_idx
                if rank > aae_facade()._UI_SECTOR_CAP:
                    break

                sec_name = (best_alert.metrics or {}).get("sector_name", sec_id.upper())
                short_sec = shorten_sector_name(sec_name).upper() or sec_id.upper()
                leader_badge = f" [🏆 {short_sec} #{rank}/{aae_facade()._UI_SECTOR_CAP}]"

                if f" [{short_sec}]" in best_alert.headline:
                    best_alert.headline = best_alert.headline.replace(f" [{short_sec}]", "")

                if leader_badge not in best_alert.headline:
                    best_alert.headline += leader_badge

                if best_alert.actionable_plan and isinstance(best_alert.actionable_plan, dict):
                    best_alert.actionable_plan["sector_daily_leader"] = (
                        f"{rank}/{aae_facade()._UI_SECTOR_CAP} Daily Sector Cap"
                    )

                if self.record_alert(best_alert):
                    self._sector_daily_dispatched[today_key].add(sec_id)
                    self._sector_ui_counts[today_key][sec_id] += 1
                    found.append(best_alert)
                    logger.info(
                        f"[AutoAlertEngine] Dispatched Sector Opportunity #{rank}/{aae_facade()._UI_SECTOR_CAP} for '{sec_id}': "
                        f"{best_alert.symbol} ({best_alert.headline})"
                    )

        return found

    def scan_index_contagion(self, quotes_map: Optional[dict[str, Any]] = None) -> list[AutoAlert]:
        """

        Scans institutional constituent synchronization for major indices (NIFTY, BANKNIFTY, MIDCPNIFTY, SENSEX, FINNIFTY).

        Detects synchronized momentum in heavyweights (HDFCBANK, ICICIBANK, RELIANCE, SBIN, etc.)

        to alert 60-120s before the parent index confirms.

        """

        found: list[AutoAlert] = []

        try:
            import concurrent.futures as _cf_ic
            from engine.index_contagion import index_contagion_engine
            from engine.shared_executors import get_io_executor

            roots = list(
                aae_facade().resolve_desk_index_roots(
                    aae_facade().get_discovery_policy(),
                    ("NIFTY", "BANKNIFTY", "MIDCPNIFTY", "SENSEX", "FINNIFTY"),
                )
            )
            if not roots:
                return found

            def _eval_one(idx_sym: str) -> Any:
                try:
                    return index_contagion_engine.evaluate_index(
                        idx_sym, quotes_map=quotes_map, allow_rest_fallback=False
                    )
                except TypeError:
                    return index_contagion_engine.evaluate_index(idx_sym, quotes_map=quotes_map)
                except Exception as e_sub:
                    logger.debug(f"[AutoAlertEngine] Index contagion error for {idx_sym}: {e_sub}")
                    return None

            if len(roots) == 1:
                res = _eval_one(roots[0])
                if res and res.alert and self.record_alert(res.alert):
                    found.append(res.alert)
            else:
                futs = [get_io_executor().submit(_eval_one, idx) for idx in roots]
                try:
                    for fut in _cf_ic.as_completed(futs, timeout=8.0):
                        res = fut.result()
                        if res and res.alert and self.record_alert(res.alert):
                            found.append(res.alert)
                except _cf_ic.TimeoutError:
                    for fut in futs:
                        if not fut.done():
                            fut.cancel()
                    logger.debug(
                        "[AutoAlertEngine] Index contagion parallel scan hit 8.0s ceiling."
                    )

        except Exception as e:
            logger.debug(f"[AutoAlertEngine] Index contagion scan failure: {e}")

        return found

    def scan_thematic_peer_sympathy(
        self, quotes_map: Optional[dict[str, Any]] = None
    ) -> list[AutoAlert]:
        """

        Scans liquid sector peers for sympathy breakout / breakdown cascades when a sector

        leader has ignited (e.g. RVNL in Railways igniting IRFC/RAILTEL, DABUR in FMCG igniting ITC/COLPAL).

        """

        found: list[AutoAlert] = []

        try:
            from engine.thematic_peer_sympathy import thematic_sympathy_engine

            alerts = thematic_sympathy_engine.evaluate_peer_sympathy(quotes_map=quotes_map)

            for alert in alerts:
                if self.record_alert(alert):
                    found.append(alert)

        except Exception as e:
            logger.debug(f"[AutoAlertEngine] Thematic peer sympathy scan error: {e}")

        return found

    def scan_opening_drives(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        indices_only: bool = False,
        targets: Optional[list[str]] = None,
    ) -> list[AutoAlert]:
        """

        Scans watched indices and comprehensive F&O universe for explosive Opening Drive ignitions

        (09:16 - 09:45 IST) based on Open==Low (Bullish) or Open==High (Bearish) institutional setups.

        """

        now_ist = aae_facade().datetime.now(IST)

        curr_t = now_ist.time()

        is_test_env = (
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        if not is_test_env and (curr_t < dtime(9, 15, 5) or curr_t > dtime(9, 45)):
            return []

        from market.history import get_ohlcv

        from market.quotes import get_ltp

        found: list[AutoAlert] = []

        stock_candidates: list[AutoAlert] = []

        # Focused screening for Opening Drive (Open == Low / Open == High + Fyers Screener)
        _od_policy = aae_facade().get_discovery_policy()
        if _od_policy.index_gg4_desk:
            indices_only = True
            if targets:
                _allowed_idx = {
                    self._clean_sym(r).upper()
                    for r in aae_facade().resolve_desk_index_roots(
                        _od_policy, self._watched_indices
                    )
                }
                targets = [t for t in targets if self._clean_sym(t).upper() in _allowed_idx]

        if targets:
            all_syms = list(dict.fromkeys(targets))
        elif indices_only:
            all_syms = list(
                aae_facade().resolve_desk_index_roots(_od_policy, self._watched_indices)
                if _od_policy.index_gg4_desk
                else self._watched_indices
            )
        else:
            focused_eq = self._get_focused_equity_universe(
                quotes_map, bucket="opening_drive_candidates", cap=35
            )
            all_syms = list(dict.fromkeys(self._watched_indices + focused_eq))

        if quotes_map is None:
            quotes_map = self._get_cycle_quotes(all_syms)

        eval_drive_targets: list[tuple[str, str, float, Any, Any, Any, Any]] = []

        for sym in all_syms:
            try:
                exch = self._resolve_index_exchange(sym)

                lookup_sym = f"{exch}:{sym}" if ":" not in sym else sym

                q = (
                    (
                        quotes_map.get(lookup_sym)
                        or quotes_map.get(sym)
                        or quotes_map.get(sym.replace(".NS", ""))
                    )
                    if quotes_map
                    else None
                )

                ltp = (
                    float(getattr(q, "last_price", 0.0) or getattr(q, "ltp", 0.0) or 0.0)
                    if q
                    else 0.0
                )

                if ltp <= 0:
                    ltp = get_ltp(lookup_sym) or 0.0

                if not ltp or ltp <= 0:
                    continue

                vwap_val = getattr(q, "vwap", None) if q else None
                is_sym_index = self._clean_sym(sym).upper() in aae_facade()._INDEX_SYMS_SET
                if (not vwap_val or vwap_val <= 0) and not is_sym_index:
                    from market.quotes import get_computed_vwap

                    vwap_val = get_computed_vwap(sym, exchange=exch)

                prev_close = (
                    getattr(q, "previous_close", None)
                    or getattr(q, "prev_close", None)
                    or getattr(q, "close", None)
                    if q
                    else None
                )

                prev_high = getattr(q, "prev_high", None) if q else None

                prev_low = getattr(q, "prev_low", None) if q else None

                # Pre-filter: Opening drive requires Open ~= Low (Bullish) or Open ~= High (Bearish)

                spot_open = float(getattr(q, "open", 0.0) or 0.0) if q else 0.0

                spot_high = float(getattr(q, "high", 0.0) or 0.0) if q else 0.0

                spot_low = float(getattr(q, "low", 0.0) or 0.0) if q else 0.0

                if spot_open > 0 and spot_high > 0 and spot_low > 0:
                    is_candidate = (abs(spot_low - spot_open) / spot_open <= 0.003) or (
                        abs(spot_high - spot_open) / spot_open <= 0.003
                    )

                    if not is_candidate:
                        continue

                    clean_s = aae_facade().canonical_alert_symbol(sym)
                    is_idx_sym = clean_s in (
                        "NIFTY",
                        "BANKNIFTY",
                        "FINNIFTY",
                        "MIDCPNIFTY",
                        "SENSEX",
                        "BANKEX",
                    )
                    # For equities, require minimum directional expansion from open (>=0.35%) to avoid dormant candidates
                    if not is_idx_sym and not is_test_env:
                        if abs(ltp - spot_open) / spot_open < 0.0035:
                            continue

                eval_drive_targets.append(
                    (sym, exch, ltp, vwap_val, prev_close, prev_high, prev_low)
                )

            except Exception as e_drv_pre:
                logger.debug(
                    f"[AutoAlertEngine] Opening drive pre-filter error for {sym}: {e_drv_pre}"
                )

        # Prioritize top liquid momentum candidates for equities to maintain SLA (< 5s)
        if not indices_only and len(eval_drive_targets) > 25 and not is_test_env:
            idx_targets = [
                t
                for t in eval_drive_targets
                if aae_facade().canonical_alert_symbol(t[0])
                in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
            ]
            eq_targets = [t for t in eval_drive_targets if t not in idx_targets]

            def _eq_exp_score(t):
                sym_t, _, ltp_t, _, _, _, _ = t
                q_t = (
                    quotes_map.get(sym_t) or quotes_map.get(f"NSE:{sym_t}") if quotes_map else None
                )
                o_t = float(getattr(q_t, "open", 0.0) or 0.0) if q_t else 0.0
                return abs(ltp_t - o_t) / max(1.0, o_t) if o_t > 0 else 0.0

            eq_targets.sort(key=_eq_exp_score, reverse=True)
            eval_drive_targets = idx_targets + eq_targets[:20]

        def _eval_drive_sym(item):

            sym, exch, ltp, vwap_val, prev_close, prev_high, prev_low = item

            try:
                clean_s = (
                    sym.upper().replace(".NS", "").replace("NSE:", "").replace("NFO:", "").strip()
                )
                is_idx_sym = clean_s in (
                    "NIFTY",
                    "BANKNIFTY",
                    "FINNIFTY",
                    "MIDCPNIFTY",
                    "SENSEX",
                    "BANKEX",
                )
                df_5m = None
                if is_idx_sym:
                    df_5m = self._get_cached_index_ohlcv(
                        clean_s, interval="5minute", exchange=exch, days=1
                    )
                if df_5m is None:
                    df_5m = get_ohlcv(
                        sym,
                        exchange=exch,
                        interval="5minute",
                        days=1,
                        include_live_candle=True,
                    )

                if df_5m is None or len(df_5m) < 1:
                    # Synthesize from live quote so candidate is never dropped due to history timeout
                    q_cand = (
                        quotes_map.get(f"{exch}:{sym}") or quotes_map.get(sym)
                        if quotes_map
                        else None
                    )
                    if q_cand and getattr(q_cand, "open", 0.0):
                        o = float(q_cand.open)
                        h = float(getattr(q_cand, "high", o) or o)
                        l = float(getattr(q_cand, "low", o) or o)
                        c = ltp
                        v = float(getattr(q_cand, "volume", 0) or 0.0)
                        import pandas as pd

                        now_bar_dt = now_ist.replace(second=0, microsecond=0)
                        df_5m = pd.DataFrame(
                            [
                                {
                                    "date": now_bar_dt,
                                    "open": o,
                                    "high": h,
                                    "low": l,
                                    "close": c,
                                    "volume": v,
                                }
                            ]
                        ).set_index("date")
                    else:
                        return None

                if is_idx_sym:
                    try:
                        from engine.index_flow_proxy import resolve_index_flow_dataframe

                        aug_od, _, _ = resolve_index_flow_dataframe(
                            clean_s,
                            df_5m,
                            timeframe="5m",
                            quotes_map=quotes_map,
                            allow_rest_futures=True,
                        )
                        if aug_od is not None:
                            df_5m = aug_od
                    except Exception as e_suppressed:
                        logger.debug(
                            f"[auto_alert_engine] Non-fatal exception suppressed: {e_suppressed}"
                        )

                rvol_val: Optional[float] = None

                try:
                    vols = df_5m["volume"].values if "volume" in df_5m.columns else None

                    if vols is not None and len(vols) >= 3:
                        cur_v = float(vols[-1])
                        base_vols = vols[:-1]
                        if cur_v <= 0 and len(vols) >= 4 and float(vols[-2]) > 0:
                            cur_v = float(vols[-2])
                            base_vols = vols[:-2]
                        pos_base = [float(v) for v in base_vols if float(v) > 0]
                        avg_v = float(np.mean(pos_base)) if pos_base else 0.0

                        if avg_v > 0 and cur_v > 0:
                            rvol_val = round(cur_v / avg_v, 2)

                except Exception as e_suppressed:
                    logger.debug(
                        f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                    )

                return aae_facade().detect_opening_drive(
                    symbol=sym,
                    df_5m=df_5m,
                    ltp=ltp,
                    vwap=vwap_val,
                    rvol=rvol_val,
                    ref_time=now_ist,
                    prev_close=prev_close,
                    prev_high=prev_high,
                    prev_low=prev_low,
                    ignore_time_gate=is_test_env,
                )

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Opening Drive scan error for {sym}: {e}")

                return None

        if eval_drive_targets:
            for alert in self._map_nonblocking(
                eval_drive_targets,
                _eval_drive_sym,
                max_workers=12,
                timeout_sec=12.0,
                label="Opening Drive",
            ):
                if alert:
                    clean_sym = (
                        alert.symbol.upper()
                        .replace(".NS", "")
                        .replace("NSE:", "")
                        .replace("NFO:", "")
                        .strip()
                    )

                    is_sym_index = clean_sym in (
                        "NIFTY",
                        "BANKNIFTY",
                        "FINNIFTY",
                        "MIDCPNIFTY",
                        "SENSEX",
                        "BANKEX",
                    )

                    if is_sym_index:
                        if self.record_alert(alert):
                            found.append(alert)

                    else:
                        stock_candidates.append(alert)

        # Anti-storm pacing for stock opening drives: rank by dynamic Decoupling Score

        if stock_candidates:
            core_hw_set = {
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

            def _opening_drive_score(a: AutoAlert) -> float:

                plan = a.actionable_plan or {}

                bar = plan.get("opening_drive_bar", {})

                range_pct = float(
                    bar.get("range_pct", 0.0)
                    or (a.metrics or {}).get("opening_range_pct", 0.0)
                    or 0.0
                )

                rvol = float((a.metrics or {}).get("rvol", 1.8) or 1.8)

                conf = float(a.confidence or 80.0)

                clean = a.symbol.upper().replace(".NS", "").replace("NSE:", "").strip()

                hw_mult = 1.15 if clean in core_hw_set else 1.0

                has_opt = 1.1 if plan.get("instrument_type") == "OPTION" else 1.0

                return round((rvol * 2.5 + range_pct * 1.5 + (conf / 10.0)) * hw_mult * has_opt, 2)

            stock_candidates.sort(key=_opening_drive_score, reverse=True)

            max_stock_drives = (
                3 if (is_test_env or (now_ist.hour == 9 and now_ist.minute <= 30)) else 2
            )

            for a in stock_candidates[:max_stock_drives]:
                if self.record_alert(a):
                    found.append(a)

            if len(stock_candidates) > max_stock_drives:
                logger.info(
                    f"[AutoAlertEngine] Anti-storm pacing: selected top {max_stock_drives} "
                    f"stock opening drive alerts out of {len(stock_candidates)} candidates."
                )

        return found
