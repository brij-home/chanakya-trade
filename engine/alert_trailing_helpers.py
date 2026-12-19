"""
engine/alert_trailing_helpers.py
────────────────────────────────
Strike roll recommendations, iceberg trailing anchors, cost-aware breakeven stop
floors, rate-limited phantom-tick logging, and live exchange high/low resolution.
Extracted cleanly from ``engine/alert_evaluator.py`` (re-exported there for compatibility).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional


logger = logging.getLogger("engine.alert_evaluator")


def calculate_strike_roll_recommendation(
    alert: Any,
    current_ltp: float,
    pnl_pct: float,
    is_bullish: bool,
) -> Optional[dict[str, Any]]:
    """
    Computes institutional strike roll / revolve recommendation for active options.
    Delegates to engine.strike_revolver.evaluate_strike_revolving to guarantee:
      1. Gamma & convexity reset (Delta 0.72+ -> ATM Delta ~0.50).
      2. Extraction of locked profits with 100% risk-free compounding.
      3. Strict bid-ask spread liquidity gating (<=3.0%).
      4. 0DTE afternoon rollover protection.
    """
    try:
        from engine.strike_revolver import evaluate_strike_revolving

        advisory = evaluate_strike_revolving(
            alert=alert,
            current_ltp=current_ltp,
            pnl_pct=pnl_pct,
            is_bullish=is_bullish,
        )
        if advisory:
            res_dict = advisory.to_dict()
            if hasattr(alert, "revolve_advisory"):
                setattr(alert, "revolve_advisory", res_dict)
            if hasattr(alert, "strike_roll_recommendation"):
                setattr(alert, "strike_roll_recommendation", res_dict)
            return res_dict
    except Exception as e:
        logger.warning(f"[AlertEvaluator] Strike revolve evaluation error: {e}", exc_info=True)

    return None


def resolve_iceberg_trailing_anchor(
    symbol: str,
    direction_is_bullish: bool,
    current_ltp: float,
    current_stop: float,
) -> tuple[Optional[float], Optional[str]]:
    """
    Inspects Fyers TBT 50-Depth for resting institutional iceberg walls between current_stop
    and current_ltp to anchor trailing stops with physical depth armor.
    Returns (anchored_stop_level, rationale_note).
    """
    try:
        from market.fyers_tbt_manager import FyersTbtManager, resolve_tradable_tbt_symbol

        tbt_mgr = FyersTbtManager()
        if not tbt_mgr.is_connected:
            return None, None

        lookup = resolve_tradable_tbt_symbol(symbol) or symbol
        depth = tbt_mgr.get_50_depth(lookup)
        if not depth or depth.get("status") in ("UNAVAILABLE", None):
            return None, None

        if direction_is_bullish:
            bid_walls = depth.get("bid_walls", [])
            valid_walls = [
                w for w in bid_walls if current_stop < float(w["price"]) <= (current_ltp * 0.9995)
            ]
            if valid_walls:
                top_wall = max(valid_walls, key=lambda w: float(w["price"]))
                wall_p = float(top_wall["price"])
                wall_q = int(top_wall["qty"])
                anchored_stop = round(wall_p * 0.999, 2)
                note = f"🧱 Institutional Bid Wall Shield: Trailed behind {wall_q:,} resting contracts at ₹{wall_p:,.2f}"
                return anchored_stop, note
        else:
            ask_walls = depth.get("ask_walls", [])
            valid_walls = [
                w for w in ask_walls if (current_ltp * 1.0005) <= float(w["price"]) < current_stop
            ]
            if valid_walls:
                top_wall = min(valid_walls, key=lambda w: float(w["price"]))
                wall_p = float(top_wall["price"])
                wall_q = int(top_wall["qty"])
                anchored_stop = round(wall_p * 1.001, 2)
                note = f"🧱 Institutional Ask Wall Shield: Trailed behind {wall_q:,} resting contracts at ₹{wall_p:,.2f}"
                return anchored_stop, note
    except Exception as e:
        logger.debug(f"[AlertEvaluator] Iceberg anchor resolution skipped: {e}")

    return None, None


def _resolve_cost_aware_breakeven_stop(
    alert: Any,
    entry: float,
    *,
    is_option: bool,
    is_bullish: bool,
    tick_buffer: int = 1,
) -> float:
    """Compute breakeven stop net of statutory charges (Apr-2026 STT/GST/brokerage) and slippage ticks."""
    if not entry or entry <= 0:
        return 0.0
    if not (is_option and is_bullish):
        return round(entry * 1.002 if is_bullish else max(0.05, entry * 0.998), 2)

    tick = 0.05
    exch_raw = str(getattr(alert, "exchange", "NFO") or "NFO").upper()
    exch = "BSE" if exch_raw in ("BSE", "BFO") else "NSE"
    sym = str(getattr(alert, "symbol", "") or "")
    lot_sz = 0
    try:
        lot_sz = int(getattr(alert, "lot_size", 0) or 0)
    except (TypeError, ValueError):
        lot_sz = 0
    if lot_sz <= 0:
        try:
            plan_d = getattr(alert, "actionable_plan", None) or {}
            lot_sz = int(plan_d.get("lot_size") or 0)
        except (TypeError, ValueError):
            lot_sz = 0
    if lot_sz <= 0:
        try:
            from engine.alert_identity import canonical_alert_symbol
            from engine.position_sizer import resolve_option_lot_size

            clean_u = canonical_alert_symbol(sym)
            lot_sz = int(resolve_option_lot_size(clean_u, exchange=exch_raw) or 0)
        except Exception:
            lot_sz = 0
    if lot_sz <= 0:
        lot_sz = 65

    try:
        from engine.charges import calculate_transaction_charges
        from engine.executable_risk_reward import calculate_cost_aware_breakeven_tick

        buy_charges = float(
            calculate_transaction_charges(
                price=entry,
                quantity=lot_sz,
                side="BUY",
                segment="OPTIONS",
                exchange=exch,
            ).total_charges
        )
        total_entry_cost = (entry * lot_sz) + buy_charges
        cost_be = calculate_cost_aware_breakeven_tick(
            remaining_qty=lot_sz,
            remaining_cost_basis=total_entry_cost,
            total_entry_cost=total_entry_cost,
            prior_net_exit_proceeds=0.0,
            tick_size=tick,
            segment="OPTIONS",
            exchange=exch,
        )
        if cost_be is not None and cost_be > entry:
            be_with_slip = round(float(cost_be) + max(0, int(tick_buffer)) * tick, 2)
            metrics_d = getattr(alert, "metrics", None)
            if isinstance(metrics_d, dict):
                metrics_d["cost_be_price"] = be_with_slip
            return be_with_slip
    except Exception as exc_be:
        logger.debug(f"[AlertEvaluator] Cost-BE fallback for {sym}: {exc_be}")

    fallback_be = round(entry * 1.008 + max(0, int(tick_buffer)) * tick, 2)
    metrics_d = getattr(alert, "metrics", None)
    if isinstance(metrics_d, dict):
        metrics_d["cost_be_price"] = fallback_be
    return fallback_be


_PHANTOM_WARN_LOCK = threading.Lock()
_PHANTOM_WARN_LAST: dict[tuple[str, str], float] = {}


def _should_log_phantom_warning(
    alert_id: str, side_key: str, *, cooldown_sec: float = 60.0
) -> bool:
    """Rate-limit repeated identical phantom-tick warnings per alert and direction."""
    now_m = time.monotonic()
    k = (str(alert_id or ""), str(side_key or ""))
    with _PHANTOM_WARN_LOCK:
        last = _PHANTOM_WARN_LAST.get(k)
        if last is not None and (now_m - last) < cooldown_sec:
            return False
        if len(_PHANTOM_WARN_LAST) >= 256:
            oldest_k = min(_PHANTOM_WARN_LAST, key=_PHANTOM_WARN_LAST.get)  # type: ignore[arg-type]
            _PHANTOM_WARN_LAST.pop(oldest_k, None)
        _PHANTOM_WARN_LAST[k] = now_m
        return True


def _resolve_live_exchange_hl(
    alert: Any,
    lookup_sym: str,
    day_high: float,
    day_low: float,
    current_ltp: float,
    *,
    is_bullish: bool,
    is_coherent: bool,
    is_testing_env: bool,
) -> tuple[float, float]:
    """Refresh stale creation-time alert high/low from live quotes & L2 book before rejecting ticks."""
    clean_s = lookup_sym.split(":", 1)[-1].strip()
    exch_sym_cands = [lookup_sym]
    if clean_s:
        for pref in (
            clean_s,
            f"NFO:{clean_s}",
            f"NSE:{clean_s}",
            f"BFO:{clean_s}",
            f"BSE:{clean_s}",
        ):
            if pref not in exch_sym_cands:
                exch_sym_cands.append(pref)

    # 1. Zero-latency WS/cache quote high/low refresh
    try:
        from market.quotes import get_quote

        ws_q = get_quote(exch_sym_cands, ws_only=True) or {}
        if isinstance(ws_q, dict):
            for c in exch_sym_cands:
                q_obj = ws_q.get(c)
                if q_obj is not None:
                    qh = float(getattr(q_obj, "high", 0.0) or 0.0)
                    ql = float(getattr(q_obj, "low", 0.0) or 0.0)
                    if qh > day_high:
                        day_high = qh
                    if ql > 0 and (day_low <= 0 or ql < day_low):
                        day_low = ql
                    if qh > 0 or ql > 0:
                        break
    except Exception as exc_ws_hl:
        logger.debug(f"[AlertEvaluator] WS OHLC refresh skipped for {lookup_sym}: {exc_ws_hl}")

    needs_bull_check = bool(
        is_bullish and day_high > 0 and is_coherent and current_ltp > day_high * 1.02
    )
    needs_bear_check = bool(
        (not is_bullish) and day_low > 0 and is_coherent and current_ltp < day_low * 0.98
    )

    # 2. Fresh OHLC lookup when threshold exceeded or missing in live runtime (fixes stale alert.metrics['high'])
    if (
        needs_bull_check or needs_bear_check or day_high <= 0 or day_low <= 0
    ) and not is_testing_env:
        try:
            from market.quotes import get_ohlc

            ohlc = get_ohlc(lookup_sym)
            if isinstance(ohlc, dict):
                lh = float(ohlc.get("high") or 0.0)
                ll = float(ohlc.get("low") or 0.0)
                if lh > day_high:
                    day_high = lh
                if ll > 0 and (day_low <= 0 or ll < day_low):
                    day_low = ll
        except Exception as exc_ohlc:
            logger.debug(
                f"[AlertEvaluator] Live get_ohlc fallback skipped for {lookup_sym}: {exc_ohlc}"
            )

    # 3. Fast-tick lag corroborate via live L2 order book before flagging phantom tick
    if not is_testing_env and is_coherent:
        still_above = bool(is_bullish and day_high > 0 and current_ltp > day_high * 1.02)
        still_below = bool((not is_bullish) and day_low > 0 and current_ltp < day_low * 0.98)
        if still_above or still_below:
            best_bid = 0.0
            best_ask = 0.0
            try:
                from market.order_book import get_depth_book

                for c in exch_sym_cands:
                    db = get_depth_book(c)
                    if db and (getattr(db, "best_bid", 0.0) or getattr(db, "best_ask", 0.0)):
                        best_bid = float(getattr(db, "best_bid", 0.0) or 0.0)
                        best_ask = float(getattr(db, "best_ask", 0.0) or 0.0)
                        break
            except Exception as exc_db:
                logger.debug(
                    f"[AlertEvaluator] Depth book sanity lookup skipped for {lookup_sym}: {exc_db}"
                )
            if best_bid <= 0 and best_ask <= 0:
                try:
                    from market.fyers_tbt_manager import fyers_tbt_manager

                    d_tbt = fyers_tbt_manager.get_depth(lookup_sym)
                    if isinstance(d_tbt, dict):
                        bids = d_tbt.get("bids") or []
                        asks = d_tbt.get("asks") or []
                        if bids:
                            best_bid = float(bids[0].get("price", 0.0) or 0.0)
                        if asks:
                            best_ask = float(asks[0].get("price", 0.0) or 0.0)
                except Exception as exc_tbt:
                    logger.debug(
                        f"[AlertEvaluator] TBT depth sanity skipped for {lookup_sym}: {exc_tbt}"
                    )

            ref_lo = best_bid if best_bid > 0 else best_ask
            ref_hi = best_ask if best_ask > 0 else best_bid
            if ref_lo > 0 and ref_hi > 0 and (ref_lo * 0.975 <= current_ltp <= ref_hi * 1.025):
                if still_above:
                    day_high = max(day_high, float(current_ltp))
                if still_below:
                    day_low = (
                        min(day_low, float(current_ltp)) if day_low > 0 else float(current_ltp)
                    )

    # Sync validated exchange extremes back to alert metadata so subsequent ticks stay fast & accurate
    metrics_ref = getattr(alert, "metrics", None)
    if isinstance(metrics_ref, dict):
        if day_high > float(metrics_ref.get("high") or 0.0):
            metrics_ref["high"] = day_high
        if day_low > 0 and (
            float(metrics_ref.get("low") or 0.0) <= 0
            or day_low < float(metrics_ref.get("low") or 0.0)
        ):
            metrics_ref["low"] = day_low
    if hasattr(alert, "high") and day_high > float(getattr(alert, "high", 0.0) or 0.0):
        try:
            alert.high = day_high
        except Exception as exc_sh:
            logger.debug(f"[AlertEvaluator] alert.high update skipped: {exc_sh}")
    if hasattr(alert, "low") and day_low > 0:
        try:
            cur_al = float(getattr(alert, "low", 0.0) or 0.0)
            if cur_al <= 0 or day_low < cur_al:
                alert.low = day_low
        except Exception as exc_sl:
            logger.debug(f"[AlertEvaluator] alert.low update skipped: {exc_sl}")
    return day_high, day_low
