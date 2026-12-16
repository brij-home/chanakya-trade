"""
engine/index_contagion.py
─────────────────────────
Index Heavyweight Lead-Lag Contagion & Constituent Synchronization Engine.

Continuously monitors top weighted constituents of NIFTY 50 and BANKNIFTY:
  - BANKNIFTY: HDFCBANK (~28%), ICICIBANK (~24%), SBIN (~10%), AXISBANK (~9%), KOTAKBANK (~9%)
  - NIFTY 50: HDFCBANK (~11%), RELIANCE (~9.5%), ICICIBANK (~8%), INFY (~5.5%), TCS (~4%), LT (~3.8%), SBIN (~3%), BHARTIARTL (~3.5%)

When >= 70% of constituent weighting synchronizes directionally (reclaiming VWAP,
surging on Time-of-Day RVOL, and pressing Day Highs), fires an institutional
early-warning alert for the parent index 60-120 seconds *before* the index spot confirms.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from engine.alert_identity import generate_alert_id
from engine.alert_model import AutoAlert
from engine.feature_bus import INDEX_CONSTITUENT_WEIGHTS

logger = logging.getLogger("engine.index_contagion")
from config.constants import IST_ZONE as IST

# ── Institutional Constituent Weightings (SSOT: engine.feature_bus) ───────────────────────

INDEX_CONSTITUENTS: dict[str, dict[str, float]] = {
    k: dict(v) for k, v in INDEX_CONSTITUENT_WEIGHTS.items()
}


@dataclass
class ConstituentStatus:
    symbol: str
    weight: float
    ltp: float
    change_pct: float
    vwap: float
    is_above_vwap: bool
    tod_rvol: float
    dist_from_high_pct: float
    dist_from_low_pct: float
    direction: str  # "BULLISH" | "BEARISH" | "NEUTRAL"
    score: float  # -3.0 to +3.0


@dataclass
class IndexContagionResult:
    index_name: str
    spot: float
    vwap: float
    change_pct: float
    bullish_weight_pct: float
    bearish_weight_pct: float
    net_impulse_score: float
    leading_constituents: list[str] = field(default_factory=list)
    alert: Optional[AutoAlert] = None


class IndexContagionEngine:
    """
    Evaluates institutional constituent synchronization for major Indian indices.
    """

    def __init__(self) -> None:
        self._cooldowns: dict[str, float] = {}
        self._cooldown_ttl = 600.0  # 10 minutes between duplicate contagion alerts

    def evaluate_index(
        self,
        index_name: str,
        quotes_map: Optional[dict[str, Any]] = None,
        ref_dt: Optional[datetime] = None,
        allow_rest_fallback: bool = True,
    ) -> Optional[IndexContagionResult]:
        """
        Evaluates constituent synchronization for a specific index.
        """
        clean_idx = index_name.upper().replace("NSE:", "").replace("BSE:", "").strip()
        if clean_idx in ("NIFTY 50", "NIFTY50"):
            clean_idx = "NIFTY"
        elif clean_idx in ("NIFTY BANK", "BANK"):
            clean_idx = "BANKNIFTY"
        elif clean_idx in ("NIFTY FIN SERVICE", "NIFTY FINANCIAL SERVICES"):
            clean_idx = "FINNIFTY"
        elif clean_idx in ("NIFTY MID SELECT", "NIFTY MIDCAP SELECT", "MIDCAP"):
            clean_idx = "MIDCPNIFTY"
        elif clean_idx in ("BSE SENSEX", "SENSEX-INDEX"):
            clean_idx = "SENSEX"

        weights = INDEX_CONSTITUENTS.get(clean_idx)
        if not weights:
            return None

        from market.quotes import get_quote, get_ltp
        from engine.auto_alert_engine import compute_time_of_day_rvol

        now_dt = ref_dt or datetime.now(IST)
        now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")

        # 1. Resolve index quote
        if clean_idx == "SENSEX":
            idx_sym = "BSE:SENSEX"
            symbols_to_fetch = [idx_sym, "BSE:SENSEX-INDEX"] + [f"NSE:{s}" for s in weights.keys()]
        elif clean_idx == "MIDCPNIFTY":
            idx_sym = "NSE:NIFTY MID SELECT"
            symbols_to_fetch = [idx_sym, "NSE:MIDCPNIFTY"] + [f"NSE:{s}" for s in weights.keys()]
        elif clean_idx == "FINNIFTY":
            idx_sym = "NSE:NIFTY FIN SERVICE"
            symbols_to_fetch = [idx_sym, "NSE:FINNIFTY-INDEX", "NSE:FINNIFTY"] + [
                f"NSE:{s}" for s in weights.keys()
            ]
        else:
            idx_sym = f"NSE:{clean_idx}"
            symbols_to_fetch = [idx_sym] + [f"NSE:{s}" for s in weights.keys()]

        if not quotes_map:
            try:
                try:
                    quotes_map = (
                        get_quote(symbols_to_fetch, ws_only=True)
                        if not allow_rest_fallback
                        else get_quote(symbols_to_fetch)
                    )
                except TypeError:
                    quotes_map = get_quote(symbols_to_fetch) if allow_rest_fallback else {}
            except Exception as e:
                logger.debug(f"[IndexContagion] Failed to fetch quotes: {e}")
                return None
        else:
            missing = [
                s
                for s in symbols_to_fetch
                if s not in quotes_map
                and s.replace("NSE:", "").replace("BSE:", "") not in quotes_map
            ]
            if missing:
                try:
                    use_ws_only = not allow_rest_fallback
                    if not use_ws_only:
                        try:
                            from market.websocket import ws_manager as _ws_mgr

                            use_ws_only = bool(getattr(_ws_mgr, "connected", False))
                        except Exception as e_ws:
                            logger.debug(
                                f"[IndexContagion] WS status probe skipped for missing quotes: {e_ws}"
                            )
                            use_ws_only = False
                    if not use_ws_only:
                        try:
                            from market.fyers_rate_gate import get_fyers_rate_gate

                            rg_stat = get_fyers_rate_gate().get_status()
                            use_ws_only = str(rg_stat.get("congestion_tier", "")).upper() == "RED"
                        except Exception as e_rg:
                            logger.debug(f"[IndexContagion] Rate-gate status probe skipped: {e_rg}")
                    try:
                        fetched = (
                            get_quote(missing, ws_only=True) if use_ws_only else get_quote(missing)
                        )
                    except TypeError:
                        # Support test stubs monkeypatching get_quote(syms) without ws_only kwarg.
                        fetched = get_quote(missing) if allow_rest_fallback else {}
                    if fetched:
                        quotes_map = {**quotes_map, **fetched}
                except Exception as e:
                    logger.debug(
                        f"[IndexContagion] Failed to fetch missing constituent quotes: {e}"
                    )

        idx_q = (
            quotes_map.get(idx_sym)
            or quotes_map.get(clean_idx)
            or quotes_map.get(f"NSE:{clean_idx}")
            or quotes_map.get(f"BSE:{clean_idx}")
            or (quotes_map.get("BSE:SENSEX-INDEX") if clean_idx == "SENSEX" else None)
            or (quotes_map.get("NSE:MIDCPNIFTY") if clean_idx == "MIDCPNIFTY" else None)
            or (quotes_map.get("NSE:FINNIFTY-INDEX") if clean_idx == "FINNIFTY" else None)
            or (quotes_map.get("NSE:NIFTY FIN SERVICE") if clean_idx == "FINNIFTY" else None)
            or (quotes_map.get("NSE:FINNIFTY") if clean_idx == "FINNIFTY" else None)
        )
        idx_ltp = float(getattr(idx_q, "last_price", 0.0) or getattr(idx_q, "ltp", 0.0) or 0.0)
        if idx_ltp <= 0 and allow_rest_fallback:
            idx_ltp = get_ltp(idx_sym) or get_ltp(clean_idx)
            if idx_ltp <= 0 and clean_idx == "SENSEX":
                idx_ltp = get_ltp("BSE:SENSEX-INDEX")
            elif idx_ltp <= 0 and clean_idx == "MIDCPNIFTY":
                idx_ltp = get_ltp("NSE:MIDCPNIFTY")
            elif idx_ltp <= 0 and clean_idx == "FINNIFTY":
                idx_ltp = get_ltp("NSE:NIFTY FIN SERVICE") or get_ltp("NSE:FINNIFTY-INDEX")
        if idx_ltp <= 0:
            return None

        idx_vwap = float(getattr(idx_q, "vwap", 0.0) or 0.0)
        if idx_vwap <= 0:
            idx_exch = "BSE" if clean_idx in ("SENSEX", "BANKEX") else "NSE"
            try:
                from analysis.technical import compute_latest_session_vwap
                from engine.market_data_bus import get_ohlcv_cached_first

                ram_df = get_ohlcv_cached_first(
                    clean_idx,
                    exchange=idx_exch,
                    interval="5minute",
                    days=1,
                    min_bars=3,
                    allow_rest_fallback=False,
                )
                if ram_df is not None and not ram_df.empty:
                    idx_vwap = float(compute_latest_session_vwap(ram_df) or 0.0)
            except Exception:
                idx_vwap = 0.0
            if idx_vwap <= 0 and allow_rest_fallback:
                try:
                    from market.quotes import get_computed_vwap

                    idx_vwap = float(get_computed_vwap(clean_idx, exchange=idx_exch) or 0.0)
                except Exception:
                    idx_vwap = 0.0
        if idx_vwap <= 0:
            idx_vwap = idx_ltp
        idx_chg = float(getattr(idx_q, "change_pct", 0.0) or 0.0)
        if idx_chg == 0.0 and idx_ltp > 0:
            try:
                from engine.daily_levels import daily_levels_store

                dl_idx = daily_levels_store.get_levels(clean_idx, compute_if_missing=False)
                pdc_val = float(getattr(dl_idx, "pdc", 0.0) or 0.0) if dl_idx else 0.0
                if pdc_val > 0:
                    idx_chg = round(((idx_ltp - pdc_val) / pdc_val) * 100.0, 2)
            except Exception as e_pdc:
                logger.debug(
                    f"[IndexContagion] DailyLevels PDC fallback skipped for {clean_idx}: {e_pdc}"
                )

        # 2. Evaluate each constituent
        total_tracked_weight = sum(weights.values())
        reporting_weight = 0.0
        bullish_weight = 0.0
        bearish_weight = 0.0
        weighted_impulse = 0.0
        leading_bulls: list[str] = []
        leading_bears: list[str] = []

        for sym, weight in weights.items():
            q = quotes_map.get(f"NSE:{sym}") or quotes_map.get(sym)
            ltp = float(getattr(q, "last_price", 0.0) or getattr(q, "ltp", 0.0) or 0.0)
            if ltp <= 0:
                continue
            reporting_weight += weight

            vwap = float(getattr(q, "vwap", 0.0) or ltp)
            chg = float(getattr(q, "change_pct", 0.0) or 0.0)
            vol = int(getattr(q, "volume", 0) or 0)
            day_high = float(getattr(q, "high", 0.0) or ltp)
            day_low = float(getattr(q, "low", 0.0) or ltp)

            # 20D average volume fallback (standard 5M shares for big banks, 3M for Reliance/Infy)
            avg_daily_vol = 5_000_000.0 if "BANK" in sym else 3_000_000.0
            rvol = compute_time_of_day_rvol(vol, avg_daily_vol, ref_dt=now_dt)

            dist_from_high = max(0.0, (day_high - ltp) / max(1.0, day_high) * 100.0)
            dist_from_low = max(0.0, (ltp - day_low) / max(1.0, day_low) * 100.0)

            # Score logic:
            # Bullish impulse: Above VWAP, positive change, near day high, active RVOL
            c_score = 0.0
            is_above_vwap = ltp >= (vwap * 0.999)
            is_below_vwap = ltp <= (vwap * 1.001)

            # Institutional impulse bar:
            # Minimum 0.40% move required, OR 0.25% if confirmed by active volume (RVOL >= 1.2x).
            # Flat sub-0.35% noise with zero volume is disqualified from triggering contagion.
            is_bull_impulse = is_above_vwap and (chg >= 0.40 or (chg >= 0.25 and rvol >= 1.2))
            is_bear_impulse = is_below_vwap and (chg <= -0.40 or (chg <= -0.25 and rvol >= 1.2))

            if is_bull_impulse:
                c_score += 1.0
                if chg >= 0.70:
                    c_score += 1.0
                if dist_from_high <= 0.35:
                    c_score += 0.5
                if rvol >= 1.2:
                    c_score += 0.5
                bullish_weight += weight
                rvol_tag = f", RVOL {rvol:.1f}x" if vol > 0 else ""
                leading_bulls.append(f"{sym} (+{chg:.1f}%{rvol_tag})")
            elif is_bear_impulse:
                c_score -= 1.0
                if chg <= -0.70:
                    c_score -= 1.0
                if dist_from_low <= 0.35:
                    c_score += 0.5
                if rvol >= 1.2:
                    c_score += 0.5
                bearish_weight += weight
                rvol_tag = f", RVOL {rvol:.1f}x" if vol > 0 else ""
                leading_bears.append(f"{sym} ({chg:.1f}%{rvol_tag})")

            weighted_impulse += c_score * weight

        norm_denom = (
            reporting_weight
            if reporting_weight >= (total_tracked_weight * 0.5)
            else total_tracked_weight
        )
        bullish_pct = round((bullish_weight / total_tracked_weight) * 100.0, 1)
        bearish_pct = round((bearish_weight / total_tracked_weight) * 100.0, 1)
        net_score = round(weighted_impulse / max(norm_denom, 1e-6), 2)

        result = IndexContagionResult(
            index_name=clean_idx,
            spot=idx_ltp,
            vwap=idx_vwap,
            change_pct=idx_chg,
            bullish_weight_pct=bullish_pct,
            bearish_weight_pct=bearish_pct,
            net_impulse_score=net_score,
            leading_constituents=leading_bulls if bullish_pct >= bearish_pct else leading_bears,
        )

        # 3. Generate Alert if Synchronization threshold (>= 68% weight) is met
        # AND Index spot is directionally aligned with VWAP (not sitting dead-flat at VWAP)
        # For Bullish: spot must hold above VWAP (>= vwap * 1.0003) or index change >= +0.10%
        # For Bearish: spot must hold below VWAP (<= vwap * 0.9997) or index change <= -0.10%
        alert = None
        is_index_bull_active = idx_ltp >= (idx_vwap * 1.0003) or idx_chg >= 0.10
        is_index_bear_active = idx_ltp <= (idx_vwap * 0.9997) or idx_chg <= -0.10

        if bullish_pct >= 68.0 and net_score >= 1.2 and is_index_bull_active:
            alert = self._create_contagion_alert(
                index_name=clean_idx,
                direction="BULLISH",
                spot=idx_ltp,
                vwap=idx_vwap,
                change_pct=idx_chg,
                sync_pct=bullish_pct,
                leading=leading_bulls,
                now_iso=now_iso,
                quotes_map=quotes_map,
                allow_rest_fallback=allow_rest_fallback,
            )
        elif bearish_pct >= 68.0 and net_score <= -1.2 and is_index_bear_active:
            alert = self._create_contagion_alert(
                index_name=clean_idx,
                direction="BEARISH",
                spot=idx_ltp,
                vwap=idx_vwap,
                change_pct=idx_chg,
                sync_pct=bearish_pct,
                leading=leading_bears,
                now_iso=now_iso,
                quotes_map=quotes_map,
                allow_rest_fallback=allow_rest_fallback,
            )

        result.alert = alert
        return result

    def _create_contagion_alert(
        self,
        index_name: str,
        direction: str,
        spot: float,
        vwap: float,
        change_pct: float,
        sync_pct: float,
        leading: list[str],
        now_iso: str,
        quotes_map: Optional[dict[str, Any]] = None,
        allow_rest_fallback: bool = True,
    ) -> Optional[AutoAlert]:
        """Creates an early-warning institutional contagion alert."""
        from engine.trade_plan import calculate_trade_plan

        is_bull = direction == "BULLISH"
        act_dir = "BUY" if is_bull else "SELL"

        tp = None
        try:
            tp = calculate_trade_plan(
                symbol=index_name,
                direction=act_dir,
                spot=spot,
                timeframe="INTRADAY",
                exchange="BFO" if index_name == "SENSEX" else "NFO",
                has_active_blast=True,
            )
        except Exception as e_tp:
            logger.debug(f"[IndexContagion] Trade plan failed: {e_tp}")

        if tp is None:
            logger.info(
                "[IndexContagion] Holding %s %s: verified underlying trade plan unavailable.",
                index_name,
                direction,
            )
            return None
        is_viable = bool(getattr(tp, "is_asymmetry_viable", False))
        asym_verdict = str(getattr(tp, "asymmetry_verdict", "UNAVAILABLE"))
        asym_note = str(getattr(tp, "asymmetry_note", ""))
        sl = tp.invalidation_stop
        t1 = tp.target_1
        t2 = tp.target_2
        t3 = tp.target_3
        rr_str = f"1:{tp.rr_t1}"
        tp_dict = tp.as_dict()

        # Day Extreme Exhaustion Guard:
        # If spot is pressing within 0.10% of Day High (Bullish) or Day Low (Bearish)
        # while extended >= 0.25% from VWAP, fatigue/mean-reversion risk is severe.
        day_high = 0.0
        day_low = 0.0
        if isinstance(quotes_map, dict):
            idx_q = quotes_map.get(index_name) or quotes_map.get(f"NSE:{index_name}")
            if idx_q:
                day_high = float(
                    getattr(idx_q, "high", 0.0) or getattr(idx_q, "day_high", 0.0) or 0.0
                )
                day_low = float(getattr(idx_q, "low", 0.0) or getattr(idx_q, "day_low", 0.0) or 0.0)

        vwap_dist_pct = abs(spot - vwap) / max(1.0, vwap) * 100.0
        if is_bull and day_high > 0 and spot >= (day_high * 0.9990) and vwap_dist_pct >= 0.25:
            is_viable = False
            asym_verdict = "DAY_HIGH_FATIGUE_TRAP"
            asym_note = (
                f"Index spot is pinned against Day High (₹{day_high:,.1f}) and +{vwap_dist_pct:.2f}% from VWAP. "
                f"High risk of exhaustion trap; await consolidation pullback to VWAP."
            )
        elif not is_bull and day_low > 0 and spot <= (day_low * 1.0010) and vwap_dist_pct >= 0.25:
            is_viable = False
            asym_verdict = "DAY_LOW_FATIGUE_TRAP"
            asym_note = (
                f"Index spot is pinned against Day Low (₹{day_low:,.1f}) and -{vwap_dist_pct:.2f}% from VWAP. "
                f"High risk of exhaustion bounce; await consolidation pullback to VWAP."
            )

        levels = (sl, t1, t2, t3)
        if any(
            not math.isfinite(float(level or 0.0)) or float(level or 0.0) <= 0 for level in levels
        ):
            logger.info(
                "[IndexContagion] Holding %s %s: trade plan contains unavailable price anchors.",
                index_name,
                direction,
            )
            return None

        # Fail-closed guard: Non-viable setups (fatigue trap or poor R:R) MUST NOT emit alerts
        if not is_viable:
            logger.info(
                f"[IndexContagion] Non-viable setup for {index_name} {direction}: "
                f"{asym_verdict} ({asym_note}). Suppressing alert."
            )
            return None

        # Terminal ADR & Camarilla H5/L5 Exhaustion Guard
        try:
            from engine.daily_levels import get_daily_levels

            clean_idx = (
                index_name.replace("NSE:", "").replace("BSE:", "").replace("INDEX:", "").upper()
            )
            s_date = now_iso[:10] if now_iso and len(now_iso) >= 10 else None
            dl = get_daily_levels(clean_idx, session_date=s_date)
            session_mismatch = (
                isinstance(getattr(dl, "session_date", None), str)
                and bool(s_date)
                and dl.session_date != s_date
            )
            if dl and not session_mismatch:
                cam = dl.camarilla or {}
                h5 = float(cam.get("h5", 0.0) or 0.0)
                l5 = float(cam.get("l5", 0.0) or 0.0)
                atr = float(dl.atr_14 or 0.0)
                if is_bull:
                    if h5 > 0 and spot >= h5 * 0.9990:
                        logger.info(
                            f"[IndexContagion] Suppressed for {index_name}: Spot ₹{spot:,.1f} reached/exceeded Camarilla H5 ceiling ₹{h5:,.1f}."
                        )
                        return None
                    if atr > 0 and day_low > 0 and (spot - day_low) >= (1.25 * atr):
                        logger.info(
                            f"[IndexContagion] Suppressed for {index_name}: Spot ₹{spot:,.1f} reached Terminal ADR expansion (+{spot - day_low:.1f} pts >= 1.25x ATR {atr:.1f})."
                        )
                        return None
                else:
                    if l5 > 0 and spot <= l5 * 1.0010:
                        logger.info(
                            f"[IndexContagion] Suppressed for {index_name}: Spot ₹{spot:,.1f} reached/exceeded Camarilla L5 floor ₹{l5:,.1f}."
                        )
                        return None
                    if atr > 0 and day_high > 0 and (day_high - spot) >= (1.25 * atr):
                        logger.info(
                            f"[IndexContagion] Suppressed for {index_name}: Spot ₹{spot:,.1f} reached Terminal ADR expansion (-{day_high - spot:.1f} pts >= 1.25x ATR {atr:.1f})."
                        )
                        return None
        except Exception as e_dl:
            logger.debug(f"[IndexContagion] Daily levels check skipped for {index_name}: {e_dl}")

        leaders_str = ", ".join(leading[:3]) if leading else "Core heavyweights"
        tag = "🚀 HEAVYWEIGHT CONTAGION" if is_bull else "🔻 HEAVYWEIGHT BREAKDOWN"

        # Resolve a broker-realtime option chain and exact currently listed contract.
        opt_type = "CE" if is_bull else "PE"
        atm_contract = None
        opt_plan = None
        opt_ltp = None
        opt_strike = None
        opt_contract_sym = None
        opt_expiry = None
        opt_sl = None
        opt_t1 = None
        opt_t2 = None
        opt_t3 = None
        try:
            from datetime import datetime

            from config.constants import IST
            from market.contract_selection import get_listed_contracts
            from market.options import get_options_snapshot
            from engine.trade_plan import calculate_option_execution_plan

            try:
                chain, _, _, source_info = get_options_snapshot(
                    index_name, allow_rest_fallback=allow_rest_fallback
                )
            except TypeError:
                chain, _, _, source_info = get_options_snapshot(index_name)
            if (
                str(source_info.get("source", "")).upper()
                not in ("BROKER_REST", "BROKER_SWR_CACHED")
                or str(source_info.get("data_state", "")).upper() != "LIVE"
                or source_info.get("is_realtime") is not True
                or source_info.get("is_market_open") is not True
            ):
                logger.info(
                    "[IndexContagion] Holding %s: option chain is not broker-realtime during the active session.",
                    index_name,
                )
                return None
            as_of_raw = str(source_info.get("as_of") or "")
            as_of = datetime.fromisoformat(as_of_raw.replace("Z", "+00:00"))
            if as_of.tzinfo is None:
                return None
            as_of = as_of.astimezone(IST)
            exchange = "BSE" if index_name in ("SENSEX", "BANKEX") else "NSE"
            listed = get_listed_contracts(index_name, exchange=exchange, as_of=as_of)
            listed_by_key = {
                (
                    contract.symbol.rsplit(":", 1)[-1].upper(),
                    contract.option_type,
                    contract.strike,
                ): contract
                for contract in listed
            }
            if chain:
                # Institutional ATM Proximity Gate:
                # Strike must be within 2.0% of index spot (typically within 150-500 pts for 20k-25k indices).
                # Rejects strikes that are 1000-2000 points OTM (which Zerodha and exchange RMS reject).
                max_allowed_dist_pct = 0.020
                matching = [
                    c
                    for c in chain
                    if str(getattr(c, "option_type", "")).upper() == opt_type
                    and math.isfinite(float(getattr(c, "last_price", 0.0) or 0.0))
                    and float(getattr(c, "last_price", 0.0) or 0.0) > 0
                    and int(getattr(c, "oi", 0) or 0) > 0
                    and int(getattr(c, "volume", 0) or 0) > 0
                    and (abs(float(getattr(c, "strike", 0.0)) - spot) / max(1.0, spot))
                    <= max_allowed_dist_pct
                    and (
                        str(getattr(c, "symbol", "")).rsplit(":", 1)[-1].upper(),
                        opt_type,
                        float(getattr(c, "strike", 0.0)),
                    )
                    in listed_by_key
                ]
                if matching:
                    matching.sort(key=lambda c: abs(float(getattr(c, "strike", 0.0)) - spot))
                    atm_contract = matching[0]
                    opt_ltp = float(atm_contract.last_price)
                    opt_strike = float(atm_contract.strike)
                    selected = listed_by_key[
                        (
                            str(getattr(atm_contract, "symbol", "")).rsplit(":", 1)[-1].upper(),
                            opt_type,
                            opt_strike,
                        )
                    ]
                    option_expiry = datetime.strptime(
                        str(atm_contract.expiry)[:10], "%Y-%m-%d"
                    ).date()
                    if option_expiry != selected.expiry:
                        return None
                    opt_contract_sym = selected.symbol
                    opt_expiry = option_expiry.isoformat()
                    lot_sz = int(selected.lot_size)
                    if lot_sz <= 0:
                        return None
                    opt_plan = calculate_option_execution_plan(
                        trade_plan=tp,
                        option_type=opt_type,
                        strike=opt_strike,
                        expiry=opt_expiry,
                        option_ltp=opt_ltp,
                        lot_size=lot_sz,
                        contract_symbol=opt_contract_sym,
                    )
                    if not isinstance(opt_plan, dict):
                        return None
                    try:
                        opt_sl = float(opt_plan.get("sl_premium") or 0.0)
                        opt_t1 = float(opt_plan.get("t1_premium") or 0.0)
                        opt_t2 = float(opt_plan.get("t2_premium") or 0.0)
                        opt_t3 = float(opt_plan.get("t3_premium") or 0.0)
                    except (TypeError, ValueError, OverflowError):
                        return None
                    if any(
                        not math.isfinite(level) or level <= 0
                        for level in (opt_sl, opt_t1, opt_t2, opt_t3)
                    ):
                        return None
                    rr_str = str(opt_plan.get("option_rr") or rr_str)
        except Exception as e_opt:
            logger.info(
                "[IndexContagion] Option contract resolution unavailable for %s: %s",
                index_name,
                e_opt,
            )
            return None

        if not opt_ltp or not opt_contract_sym or not opt_plan:
            logger.info(
                "[IndexContagion] Holding %s: no liquid, listed option contract is available.",
                index_name,
            )
            return None
        headline = (
            f"{tag}: {opt_contract_sym} @ ₹{opt_ltp:,.1f} ({sync_pct:.0f}% Weight {direction})"
        )
        summary = (
            f"Institutional {index_name} constituent synchronization ({sync_pct:.0f}% aligned). "
            f"ATM Option: {opt_contract_sym} @ ₹{opt_ltp:,.1f} (SL ₹{opt_sl:,.1f} | T1 ₹{opt_t1:,.1f}). "
            f"Leaders: {leaders_str}. Index spot at ₹{spot:,.1f} (VWAP ₹{vwap:,.1f})."
        )
        alert_ltp = opt_ltp
        alert_sl = opt_sl
        alert_t1 = opt_t1
        entry_range_str = f"₹{round(opt_ltp * 0.98, 1):,.1f} – ₹{round(opt_ltp * 1.02, 1):,.1f}"
        when_to_buy_str = (
            f"Buy {opt_contract_sym} on limit/ask while {index_name} spot holds above ₹{vwap:,.1f}."
        )

        # Calibrated institutional confidence scoring (0 - 95%)
        # Base: 60 pts
        # + Synchronization contribution (up to 16 pts): sync_pct * 0.16
        # + Leader impulse strength: average move of leaders >= 0.8% gets +10 pts, >= 0.5% gets +5 pts
        # + Volume confirmation: +5 pts if active RVOL observed in leaders
        # + Index trend: +4 pts if spot clearly extended from VWAP (>0.15%)
        conf_score = 60.0 + (sync_pct * 0.16)

        # Evaluate leader magnitude
        import re

        leader_chgs = []
        for l_str in leading:
            m = re.search(r"([+-]?\d+\.?\d*)%", l_str)
            if m:
                try:
                    leader_chgs.append(abs(float(m.group(1))))
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.index_contagion] Non-fatal exception suppressed: {e_suppressed}"
                    )
        avg_lead_chg = (sum(leader_chgs) / len(leader_chgs)) if leader_chgs else 0.0
        if avg_lead_chg >= 0.8:
            conf_score += 10.0
        elif avg_lead_chg >= 0.5:
            conf_score += 5.0

        # Volume confirmation
        has_active_rvol = any("RVOL" in l_str for l_str in leading)
        if has_active_rvol:
            conf_score += 5.0

        # VWAP trend separation
        vwap_dist_pct = abs(spot - vwap) / max(1.0, vwap) * 100.0
        if vwap_dist_pct >= 0.15:
            conf_score += 4.0

        final_conf = min(95, max(65, int(conf_score)))

        return AutoAlert(
            alert_id=generate_alert_id(index_name, "INDEX_CONTAGION", variant=direction.lower()),
            alert_type="INDEX_CONTAGION",
            stage="EARLY_WARNING",
            symbol=index_name,
            exchange="BFO" if index_name == "SENSEX" else "NFO",
            direction=direction,
            headline=headline,
            summary=summary,
            ltp=alert_ltp,
            trigger_level=alert_ltp,
            target_level=alert_t1,
            stop_loss=alert_sl,
            strike=opt_strike,
            option_type=opt_type if opt_strike else None,
            contract_symbol=opt_contract_sym,
            expiry_date=opt_expiry,
            option_premium=opt_ltp,
            underlying_spot=spot,
            segment="FNO_INDEX",
            metrics={
                "sync_pct": sync_pct,
                "direction": direction,
                "leaders": leading[:4],
                "vwap": round(vwap, 1),
                "change_pct": round(change_pct, 2),
                "option_contract": opt_contract_sym,
                "option_premium": opt_ltp,
                "spot": spot,
                "underlying_ltp": spot,
                "underlying_symbol": index_name,
                "day_high": day_high,
                "day_low": day_low,
            },
            actionable_plan={
                "action": f"WAIT_CONFIRMATION ({asym_verdict})"
                if not is_viable
                else f"BUY {opt_type}",
                "instrument": opt_contract_sym,
                "instrument_type": "OPTION",
                "segment": "FNO_INDEX",
                "contract": opt_contract_sym,
                "strike": opt_strike,
                "option_type": opt_type,
                "recommended_entry": f"₹{alert_ltp:,.2f}",
                "entry_range": entry_range_str,
                "stop_loss": f"₹{alert_sl:,.1f}",
                "target": f"₹{alert_t1:,.1f}",
                "target_1": f"₹{alert_t1:,.1f}",
                "target_2": f"₹{opt_t2:,.1f}" if opt_t2 else f"₹{round(alert_t1 * 1.3, 1):,.1f}",
                "target_3": f"₹{opt_t3:,.1f}" if opt_t3 else f"₹{round(alert_t1 * 1.6, 1):,.1f}",
                "underlying_spot": f"₹{spot:,.1f}",
                "underlying_sl": f"₹{sl:,.1f}",
                "underlying_target": f"₹{t1:,.1f}",
                "underlying_target_2": f"₹{t2:,.1f}" if t2 else None,
                "underlying_target_3": f"₹{t3:,.1f}" if t3 else None,
                "risk_reward": rr_str,
                "is_asymmetry_viable": is_viable,
                "asymmetry_verdict": asym_verdict,
                "asymmetry_note": asym_note,
                "trade_plan": tp_dict,
                "option_plan": opt_plan,
                "when_to_buy": (
                    f"DO NOT ENTER NAKED {opt_type} ({asym_verdict}). Wait for confirmed 5m breakdown close below support."
                    if not is_viable
                    else when_to_buy_str
                ),
                "when_to_wait": (
                    f"⛔ ASYMMETRY GUARD: {asym_note}. Do not chase into support."
                    if not is_viable
                    else "Do not chase if spot extends > 0.6% from VWAP without retest"
                ),
                "profit_rule": "Scale 50% at T1, move SL to breakeven, trail runner on 5m 20-EMA.",
            },
            confidence=final_conf,
            created_at=now_iso,
        )


index_contagion_engine = IndexContagionEngine()
