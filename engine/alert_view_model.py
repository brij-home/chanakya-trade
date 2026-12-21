"""
engine/alert_view_model.py
──────────────────────────
Single Source of Truth View-Model helpers for Telegram (Pro & Free) and Desktop UI
rendering. Eliminates triplicated T1/T2 reachability, stale 1.002 breakeven multipliers,
misleading fixed -32% disaster labels, signed EV formatting bugs, and guessed lot/step math.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

logger = logging.getLogger("engine.alert_view_model")


def _extract_first_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if f == f else None
    m = re.search(r"[-+]?[\d,]+(?:\.\d+)?", str(val))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except (TypeError, ValueError):
        return None


def compute_display_cost_be(
    entry: Optional[float],
    *,
    lot_size: int = 0,
    exchange: str = "NFO",
    is_option: bool = True,
    is_bullish: bool = True,
    alert: Any = None,
    tick_buffer: int = 1,
) -> float:
    """Compute true cost-aware breakeven level for display and trailing stops.

    Uses alert.metrics['cost_be_price'] if already evaluated; otherwise calls
    calculate_cost_aware_breakeven_tick for option buyers to reflect Apr-2026
    statutory STT (0.15%), GST, SEBI, stamp duty, brokerage and tick buffer.
    Non-option equity longs keep +0.2% cushion cleanly.
    """
    if not entry or float(entry) <= 0:
        return 0.0
    e_val = float(entry)

    if alert is not None and isinstance(getattr(alert, "metrics", None), dict):
        cached = alert.metrics.get("cost_be_price")
        if cached is not None:
            try:
                c_f = float(cached)
                if c_f > 0:
                    return round(c_f, 2)
            except (TypeError, ValueError) as exc_cb:
                logger.debug(f"[AlertViewModel] Non-numeric cached cost_be_price skipped: {exc_cb}")

    if not (is_option and is_bullish):
        return round(e_val * 1.002 if is_bullish else max(0.05, e_val * 0.998), 2)

    try:
        from engine.alert_evaluator import _resolve_cost_aware_breakeven_stop

        class _ProxyAlert:
            pass

        if alert is not None:
            return _resolve_cost_aware_breakeven_stop(
                alert, e_val, is_option=True, is_bullish=True, tick_buffer=tick_buffer
            )
        p = _ProxyAlert()
        p.lot_size = lot_size or 65
        p.exchange = exchange
        p.symbol = "NIFTY"
        p.metrics = {}
        return _resolve_cost_aware_breakeven_stop(
            p, e_val, is_option=True, is_bullish=True, tick_buffer=tick_buffer
        )
    except Exception as exc:
        logger.debug(f"[AlertViewModel] Cost-BE display fallback: {exc}")
        return round(e_val * 1.008 + max(0, int(tick_buffer)) * 0.05, 2)


def resolve_display_disaster_pct(
    entry: Optional[float], disaster_stop: Optional[float]
) -> Optional[int]:
    """Compute actual integer percentage loss represented by a disaster floor."""
    if not entry or not disaster_stop:
        return None
    e_val = float(entry)
    d_val = float(disaster_stop)
    if e_val <= 0 or d_val <= 0:
        return None
    pct = int(round(((d_val - e_val) / e_val) * 100.0))
    return pct


def format_signed_ev_r(ev_val: Any) -> str:
    """Format expected value cleanly (e.g. '+0.85R' or '-0.25R'; never '+-0.25R')."""
    if ev_val is None or isinstance(ev_val, bool):
        return ""
    try:
        ev_num = float(ev_val)
        return f"{ev_num:+.2f}R"
    except (TypeError, ValueError):
        return ""


def resolve_canonical_fno_lot_and_step(
    underlying: str, spot: float = 0.0
) -> tuple[Optional[int], float]:
    """Resolve authoritative F&O lot size and strike interval via canonical symbol master."""
    lot_sz: Optional[int] = None
    step: float = 0.0
    sym_u = str(underlying or "").upper().strip()

    try:
        from market.symbol_master import get_strike_step

        step = float(get_strike_step(sym_u, spot=float(spot or 0.0)) or 0.0)
    except Exception:
        step = 0.0

    if step <= 0.0:
        if "BANKNIFTY" in sym_u or "SENSEX" in sym_u or "BANKEX" in sym_u:
            step = 100.0
        elif "MIDCPNIFTY" in sym_u:
            step = 25.0
        elif "NIFTY" in sym_u:
            step = 50.0
        elif spot > 1000:
            step = 20.0
        elif spot > 500:
            step = 10.0
        else:
            step = 5.0

    try:
        from engine.position_sizer import get_lot_size

        ls = int(get_lot_size(sym_u) or 0)
        if ls > 1:
            lot_sz = ls
    except Exception:
        lot_sz = None

    return lot_sz, step


def verify_milestone_physical_reach(
    alert: Any,
    milestone_type: str,
) -> tuple[str, dict[str, Any]]:
    """Shared T1/T2/FINAL physical reach guard used by both Pro and Free renderers.

    Prevents claiming TARGET_1 / TARGET_2 / FINAL_TARGET when current LTP has not reached
    the corresponding target level (downgrading safely to TARGET_0_5, TARGET_1, or TRAIL_RATCHET).
    """
    m_type = str(milestone_type or "TRAIL_RATCHET").upper().strip()
    cur_p = float(getattr(alert, "ltp", 0.0) or getattr(alert, "current_ltp", 0.0) or 0.0)
    act_p = getattr(alert, "actionable_plan", {}) or {}
    entry_p = _extract_first_float(
        getattr(alert, "initial_entry_premium", None)
        or getattr(alert, "entry_price", None)
        or getattr(alert, "trigger_level", None)
        or (act_p.get("recommended_entry") if isinstance(act_p, dict) else None)
        or getattr(alert, "ltp", None)
    )

    alert_type_raw = str(getattr(alert, "alert_type", "") or "").upper().replace(" ", "_")
    contract_txt = str(
        getattr(alert, "contract_symbol", None) or getattr(alert, "contract", None) or ""
    ).upper()
    is_opt = bool(
        getattr(alert, "option_type", None)
        or getattr(alert, "strike", None)
        or "PE" in contract_txt
        or "CE" in contract_txt
        or alert_type_raw
        in (
            "OPTIONS_MOMENTUM",
            "GAMMA_BLAST",
            "INDEX_CALL_SETUP",
            "INDEX_PUT_SETUP",
            "INDEX_MICRO_SCALP",
            "FNO_STOCK_MICRO_SCALP",
        )
    )

    t1_num = _extract_first_float(
        getattr(alert, "target_1", None)
        or (act_p.get("target_1") if isinstance(act_p, dict) else None)
        or getattr(alert, "target_level", None)
    )
    t2_num = _extract_first_float(
        getattr(alert, "target_2", None)
        or (act_p.get("target_2") if isinstance(act_p, dict) else None)
    )
    final_num = _extract_first_float(
        getattr(alert, "target_moonshot", None)
        or t2_num
        or t1_num
        or getattr(alert, "target_level", None)
    )

    if is_opt:
        if getattr(alert, "is_payoff_bullish", None) is not None:
            is_downward = not bool(getattr(alert, "is_payoff_bullish"))
        else:
            from engine.alert_expiry import is_option_seller

            is_downward = is_option_seller(alert)
    elif t1_num and entry_p and entry_p > 0:
        is_downward = t1_num < entry_p
    else:
        is_downward = str(getattr(alert, "direction", "BULLISH") or "BULLISH").upper() in (
            "BEARISH",
            "SHORT",
            "SELL",
        )

    if not t1_num and entry_p and getattr(alert, "stop_loss", None):
        sl_f = _extract_first_float(getattr(alert, "stop_loss", None))
        if sl_f and sl_f > 0:
            r_val = abs(entry_p - sl_f)
            if r_val > 0:
                t1_num = round(entry_p - r_val * 2.0 if is_downward else entry_p + r_val * 2.0, 2)

    def _reached(target_px: Optional[float], tol_pct: float = 0.002) -> bool:
        if target_px is None or target_px <= 0 or cur_p <= 0:
            return False
        return (
            (cur_p <= target_px * (1.0 + tol_pct))
            if is_downward
            else (cur_p >= target_px * (1.0 - tol_pct))
        )

    info = {
        "is_downward": is_downward,
        "t1": t1_num,
        "t2": t2_num,
        "final": final_num,
        "ltp": cur_p,
        "downgraded_from": None,
    }

    if m_type in ("TARGET_1", "TARGET_1_HIT", "T1_ACHIEVED"):
        if t1_num and not getattr(alert, "is_t1_achieved", False) and not _reached(t1_num, 0.002):
            info["downgraded_from"] = m_type
            return "TARGET_0_5", info
    elif m_type in ("TARGET_2", "TARGET_2_HIT", "T2_ACHIEVED"):
        if t2_num and not _reached(t2_num, 0.002):
            info["downgraded_from"] = m_type
            return ("TARGET_1" if _reached(t1_num, 0.002) else "TARGET_0_5"), info
    elif m_type in ("FINAL_TARGET", "FINAL_TARGET_ACHIEVED", "TARGET_ACHIEVED"):
        if (
            final_num
            and not getattr(alert, "is_target_hit", False)
            and not _reached(final_num, 0.005)
        ):
            info["downgraded_from"] = m_type
            return "TRAIL_RATCHET", info

    return m_type, info


def format_free_channel_bias(confluence: str) -> str:
    """Strip raw directional trade imperatives (BUY/SELL) from SEBI-educational Free Channel bias text."""
    text = str(confluence or "").strip()
    if not text:
        return "Institutional order flow confluence with structural VWAP alignment."
    text = re.sub(
        r"^(?:T-0\s+)?Explosive\s+(?:Up|Down)side\s+Mover:\s*", "", text, flags=re.IGNORECASE
    )
    text = re.sub(
        r"^(?:Intraday\s+)?(?:Momentum|Breakdown)\s+Spark:\s*", "", text, flags=re.IGNORECASE
    )
    text = re.sub(r"\s*\|\s*OTE:.*$", "", text)
    text = re.sub(
        r"\b(?:BUY|SELL|SHORT)\s+(?:CE|PE|CALL|PUT)\b", "setup momentum", text, flags=re.IGNORECASE
    )
    text = re.sub(r"\bAction\s*:\s*(?:BUY|SELL)\b[^.|]*", "", text, flags=re.IGNORECASE)
    return (
        text.strip().rstrip(" .|")
        or "Institutional order flow confluence with structural VWAP alignment."
    )


from engine.alert_view_models.contracts import (  # noqa: E402,F401
    FMCG_SYMBOLS,
    HOTEL_SYMBOLS,
    INDEX_EXPIRY_WEEKDAY,
    INDEX_SYMBOLS,
    RETAIL_SYMBOLS,
    SHORT_SECTOR_MAP,
    get_last_thursday_of_month,
    get_no_chase_comparator,
    resolve_expiry_cycle,
    shorten_sector_name,
)
from engine.alert_view_models.formatting import (  # noqa: E402,F401
    build_signal_ref,
    escape_tg,
    format_contract_display,
    format_price,
    format_short_pct,
    format_signal_badge_and_lot,
    generate_signal_ref,
    normalize_env_tag,
    parse_contract_components,
    strip_provenance_and_icons,
    wrap_expandable_blockquote,
)
from engine.alert_view_models.desktop_vm import (  # noqa: E402,F401
    build_alert_view_model,
)
from engine.alert_view_models.hedge_plan_vm import (  # noqa: E402,F401
    format_runway_progress_bar,
    humanize_decisive_action,
)

__all__ = [
    "compute_display_cost_be",
    "resolve_display_disaster_pct",
    "format_signed_ev_r",
    "resolve_canonical_fno_lot_and_step",
    "verify_milestone_physical_reach",
    "format_free_channel_bias",
    "INDEX_EXPIRY_WEEKDAY",
    "INDEX_SYMBOLS",
    "SHORT_SECTOR_MAP",
    "HOTEL_SYMBOLS",
    "RETAIL_SYMBOLS",
    "FMCG_SYMBOLS",
    "shorten_sector_name",
    "get_last_thursday_of_month",
    "resolve_expiry_cycle",
    "get_no_chase_comparator",
    "format_contract_display",
    "format_signal_badge_and_lot",
    "parse_contract_components",
    "build_signal_ref",
    "generate_signal_ref",
    "escape_tg",
    "format_price",
    "format_short_pct",
    "normalize_env_tag",
    "strip_provenance_and_icons",
    "wrap_expandable_blockquote",
    "humanize_decisive_action",
    "format_runway_progress_bar",
    "build_alert_view_model",
]
