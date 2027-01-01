"""
Expiry classification and option contract metadata helpers for ChanakyaTrade.
"""

from __future__ import annotations
import logging

logger = logging.getLogger("engine.alert_expiry")


from datetime import date, datetime, timedelta
from typing import Any, Optional
from config.constants import BSE_INDEX_OPTION_ROOTS, FNO_INDEX_ROOTS, IST_ZONE as IST
from market.instruments import canonical_symbol, parse_derivative_contract


def classify_expiry_type(expiry_str: Optional[str], symbol: Optional[str] = None) -> str:
    """Classify a contract using the effective-dated exchange calendar and holidays."""
    if not expiry_str:
        return "MONTHLY"
    try:
        parsed = None
        for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y"):
            try:
                parsed = datetime.strptime(expiry_str.strip(), fmt).date()
                break
            except ValueError:
                continue
        if parsed is None:
            return "MONTHLY"

        symbol_key = canonical_symbol(symbol)
        if symbol_key not in {"NIFTY", "SENSEX"}:
            return "MONTHLY"

        from market.calendar import (
            expiry_weekday,
            get_adjusted_expiry_date,
            get_monthly_expiry_for_month,
        )

        exchange = "BSE" if symbol_key == "SENSEX" else "NSE"
        if parsed == get_monthly_expiry_for_month(symbol_key, parsed.year, parsed.month):
            return "MONTHLY"
        target_weekday = expiry_weekday(exchange, parsed)
        exchange_code = "BSE" if exchange == "BSE" else "NFO"
        for offset in range(-6, 7):
            candidate = parsed + timedelta(days=offset)
            if candidate.weekday() == target_weekday:
                if get_adjusted_expiry_date(candidate, exchange_code) == parsed:
                    return "WEEKLY"
        return "MONTHLY"
    except Exception as exc:
        logger.warning("Expiry classification failed for %s on %s: %s", symbol, expiry_str, exc)
        return "MONTHLY"


def get_expiry_metadata(
    expiry_str: Optional[str],
    expiry_type: Optional[str] = None,
    symbol: Optional[str] = None,
    contract_symbol: Optional[str] = None,
    ref_date: Optional[date] = None,
) -> dict[str, Any]:
    """
    Computes human-readable month name, weekly date indicator, DTE, and formatted badge string.
    """
    now = ref_date if ref_date is not None else datetime.now(IST).date()
    dt = None
    if expiry_str:
        for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y"):
            try:
                dt = datetime.strptime(expiry_str.strip(), fmt).date()
                break
            except ValueError:
                continue

    # Fallback to contract_symbol parsing if expiry_str is missing or unparsed
    if not dt and contract_symbol:
        parsed_c = parse_derivative_contract(str(contract_symbol))
        if parsed_c and parsed_c.expiry_date:
            try:
                raw_exp = parsed_c.expiry_date
                if isinstance(raw_exp, datetime):
                    dt = raw_exp.date()
                elif isinstance(raw_exp, date):
                    dt = raw_exp
                else:
                    dt = datetime.strptime(str(raw_exp).strip(), "%Y-%m-%d").date()
                if not expiry_type:
                    expiry_type = classify_expiry_type(
                        dt.strftime("%Y-%m-%d"), symbol or parsed_c.underlying
                    )
            except Exception as e_p:
                logger.debug(
                    f"[engine.alert_expiry] parse_derivative_contract date conversion error: {e_p}"
                )

        import re

        csym = canonical_symbol(str(contract_symbol))

        # 1. Broker YYYYMMDD format: e.g. HAL202609294800PE, UNITDSPR202609291380PE, M&M202610272950PE
        m_yyyymmdd = re.search(
            r"([A-Za-z0-9_&]+?)(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])\d*(?:CE|PE)", csym
        )
        if m_yyyymmdd:
            _, yyyy_str, mm_str, dd_str = m_yyyymmdd.groups()
            try:
                dt = date(int(yyyy_str), int(mm_str), int(dd_str))
                if not expiry_type:
                    expiry_type = classify_expiry_type(dt.strftime("%Y-%m-%d"), symbol)
            except ValueError:
                dt = None

        # 2. Weekly NSE Index Option: e.g. NIFTY2692425000CE
        if not dt:
            clean_und = (
                (symbol or "")
                .upper()
                .replace("MCX:", "")
                .replace("NFO:", "")
                .replace("NSE:", "")
                .strip()
            )
            is_weekly_idx = clean_und in ("NIFTY", "SENSEX")
            if is_weekly_idx:
                m_weekly = re.search(r"^([A-Z]+)(\d{2})([1-9OND])(0[1-9]|[12]\d|3[01])", csym)
                if m_weekly:
                    yr = 2000 + int(m_weekly.group(2))
                    m_code = m_weekly.group(3)
                    m_idx = (
                        10
                        if m_code == "O"
                        else (11 if m_code == "N" else (12 if m_code == "D" else int(m_code)))
                    )
                    day = int(m_weekly.group(4))
                    try:
                        dt = date(yr, m_idx, day)
                        if not expiry_type:
                            expiry_type = "WEEKLY"
                    except ValueError as e_suppressed:
                        logger.debug(
                            f"[engine.alert_expiry] Non-fatal exception suppressed: {e_suppressed}"
                        )

        # 3. Monthly Contract: e.g. NIFTY26SEP25000CE, RELIANCE26SEPFUT, GOLD26SEP154000CE
        if not dt:
            m_monthly = re.search(r"(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)", csym)
            if m_monthly:
                yr = 2000 + int(m_monthly.group(1))
                m_str = m_monthly.group(2)
                month_names = [
                    "JAN",
                    "FEB",
                    "MAR",
                    "APR",
                    "MAY",
                    "JUN",
                    "JUL",
                    "AUG",
                    "SEP",
                    "OCT",
                    "NOV",
                    "DEC",
                ]
                if m_str in month_names:
                    m_idx = month_names.index(m_str) + 1
                    clean_underlying = (symbol or "").upper().replace("MCX:", "").strip()
                    from market.instruments import COMMODITY_SYMBOLS

                    is_comm = clean_underlying in COMMODITY_SYMBOLS or any(
                        csym.startswith(c) for c in COMMODITY_SYMBOLS
                    )
                    if is_comm:
                        try:
                            from engine.greeks_manager import get_mcx_prompt_expiry_and_dte

                            comm_sym = (
                                clean_underlying
                                if clean_underlying in COMMODITY_SYMBOLS
                                else next(
                                    (c for c in COMMODITY_SYMBOLS if csym.startswith(c)), "CRUDEOIL"
                                )
                            )
                            exp_date_str, _ = get_mcx_prompt_expiry_and_dte(comm_sym)
                            dt = datetime.strptime(exp_date_str, "%Y-%m-%d").date()
                            if not expiry_type:
                                expiry_type = "MONTHLY"
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[engine.alert_expiry] Non-fatal exception suppressed: {e_suppressed}"
                            )
                    if not dt:
                        try:
                            dt = get_monthly_contract_expiry(yr, m_idx)
                            if not expiry_type:
                                expiry_type = "MONTHLY"
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[engine.alert_expiry] Non-fatal exception suppressed: {e_suppressed}"
                            )

    if not dt:
        return {
            "formatted": None,
            "month_name": None,
            "dte": None,
            "is_weekly": expiry_type == "WEEKLY",
            "is_monthly": expiry_type != "WEEKLY",
            "weekday": None,
        }

    month_name = dt.strftime("%b %Y")
    weekday = dt.strftime("%a")
    dte = (dt - now).days
    is_weekly = (expiry_type == "WEEKLY") or (classify_expiry_type(expiry_str, symbol) == "WEEKLY")

    if is_weekly:
        formatted = f"{dt.strftime('%d-%b-%Y')} ({weekday}) Weekly Expiry"
    else:
        formatted = f"{month_name} Monthly Expiry ({dt.strftime('%d-%b-%Y')})"

    return {
        "formatted": formatted,
        "month_name": month_name,
        "dte": dte,
        "is_weekly": is_weekly,
        "is_monthly": not is_weekly,
        "weekday": weekday,
        "raw_date": dt.strftime("%Y-%m-%d"),
    }


def get_next_expiry_opportunity(
    alert: Any,
    exp_info: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """
    Identifies if the trade benefits from rolling/targeting the next expiry
    with explicit institutional rationale (theta decay, multi-session hold, pin risk).
    """
    is_deriv = bool(
        getattr(alert, "strike", None)
        or getattr(alert, "option_type", None)
        or getattr(alert, "contract_symbol", None)
        or getattr(alert, "derivative_type", None) == "FUT"
        or getattr(alert, "alert_type", None) in ("GAMMA_BLAST", "FUTURES")
    )
    if not is_deriv:
        return None

    dte = exp_info.get("dte")
    plan = getattr(alert, "actionable_plan", {}) or {}
    trade_plan = plan.get("trade_plan", {}) if isinstance(plan, dict) else {}
    has_overrun_risk = trade_plan.get("session_overrun_risk", False)
    theta_drag = trade_plan.get("theta_drag_pct_of_gain", 0)

    # Opportunity triggers: DTE <= 4 days OR multi-session carry OR high theta drag
    if (dte is not None and dte <= 4) or has_overrun_risk or theta_drag >= 1.0:
        if exp_info.get("is_weekly"):
            rec = "Next Weekly or Monthly Expiry"
            justification = (
                f"Current weekly contract has elevated theta decay risk ({dte if dte is not None else '<4'} DTE). "
                "Targeting the next weekly or monthly expiry affords sufficient runway for the thesis to materialize "
                "without severe gamma pin-risk or rapid premium decay."
            )
        else:
            rec = "Next Monthly Expiry (Oct 2026)"
            justification = (
                f"Current monthly contract is in terminal decay cycle ({dte if dte is not None else '≤4'} DTE). "
                "Rolling to the next monthly cycle provides 30+ sessions of runway and eliminates overnight theta drain."
            )
        return {
            "recommended_contract": rec,
            "tag": "THETA-HEDGED ROLL",
            "justification": justification,
            "dte": dte,
        }
    return None


def is_alert_option_premium_level(alert: Any) -> bool:
    """
    Determines if an alert's primary numerical price levels (ltp, stop_loss, target_level)
    represent option contract premiums rather than underlying equity/spot prices.
    Returns True for pure option strategies (OPTIONS_MOMENTUM, OPTION_WRITE, GAMMA_BLAST with option_type)
    or when alert.contract_symbol represents an active option contract.
    Returns False for underlying stock/index setups even if an option recommendation is attached.
    Safely handles both object/dataclass instances and dictionaries.
    """

    def _g(key: str, default: Any = None) -> Any:
        if isinstance(alert, dict):
            return alert.get(key, default)
        return getattr(alert, key, default)

    sym_u = str(_g("symbol", "") or "").upper()
    if sym_u.endswith(" CE") or sym_u.endswith(" PE") or " CE " in sym_u or " PE " in sym_u:
        return True

    atype = str(_g("alert_type", "") or "")
    if atype in (
        "OPTIONS_MOMENTUM",
        "OPTION_WRITE",
        "INDEX_CALL_SETUP",
        "INDEX_PUT_SETUP",
        "INDEX_MICRO_SCALP",
        "FNO_STOCK_MICRO_SCALP",
    ):
        return True
    if atype == "GAMMA_BLAST" and (_g("option_type", None) or " CE" in sym_u or " PE" in sym_u):
        return True

    if atype == "COMMODITY_MOMENTUM":
        deriv = str(_g("derivative_type", "") or "").upper()
        csym_check = str(_g("contract_symbol", "") or "").upper()
        ltp = float(_g("ltp", 0.0) or 0.0)
        opt_prem = _g("option_premium", None)
        if opt_prem is not None and float(opt_prem) > 0 and ltp > 0:
            prem = float(opt_prem)
            return abs(ltp - prem) <= max(5.0, prem * 0.35)
        stk_val = _g("strike", None)
        if stk_val is not None and float(stk_val) > 0 and ltp > 0:
            stk = float(stk_val)
            if abs(ltp - stk) <= (stk * 0.35):
                return False
        if deriv == "OPT" or csym_check.endswith("CE") or csym_check.endswith("PE"):
            return True
        return False

    # If the alert's LTP, trigger, or SL has explicitly been mapped to option premium space, it IS option premium levels
    opt_prem = _g("option_premium", None)
    ltp = float(_g("ltp", 0.0) or 0.0)
    trig = float(_g("trigger_level", 0.0) or _g("entry_price", 0.0) or 0.0)
    sl = float(_g("stop_loss", 0.0) or 0.0)
    deriv = str(_g("derivative_type", "") or "").upper()
    spot_val = _g("underlying_spot", None)
    csym = _g("contract_symbol")
    otype = _g("option_type")
    has_opt_contract = bool(
        csym or otype in ("CE", "PE") or deriv == "OPT" or " CE" in sym_u or " PE" in sym_u
    )

    if opt_prem is not None and float(opt_prem) > 0:
        prem = float(opt_prem)
        if ltp > 0 and abs(ltp - prem) <= max(1.0, prem * 0.15):
            return True
        if trig > 0 and abs(trig - prem) <= max(1.0, prem * 0.15):
            return True

    if spot_val is not None and float(spot_val) > 0 and has_opt_contract:
        s_val = float(spot_val)
        if (
            (ltp > 0 and ltp < s_val * 0.35)
            or (trig > 0 and trig < s_val * 0.35)
            or (sl > 0 and sl < s_val * 0.35)
        ):
            return True

    if spot_val is not None and float(spot_val) > 0 and ltp > 0:
        if ltp < float(spot_val) * 0.35 and (
            deriv == "OPT"
            or _g("exchange") == "NFO"
            or str(_g("segment", "")).upper() in ("NFO", "FNO_STOCK", "FNO_INDEX")
            or _g("contract_symbol")
            or _g("option_type") in ("CE", "PE")
        ):
            return True

    # Underlying stock/index setups are anchored to spot even if an option recommendation is attached
    if atype in (
        "BREAKOUT",
        "BREAKDOWN",
        "BREAKOUT_RETEST",
        "MOMENTUM_BREAKOUT",
        "ASYMMETRIC_OPPORTUNITY",
        "SQUEEZE_BREAKOUT",
        "SQUEEZE_BREAKDOWN",
        "INTRADAY_BREAKOUT_SPARK",
        "INTRADAY_BREAKDOWN_SPARK",
        "INTRADAY_SPARK",
        "ORB_BREAKOUT",
        "ORB_BREAKDOWN",
        "ORB_PRIMED",
        "ORB_RETEST",
        "OPENING_RANGE_BREAKOUT",
        "THEMATIC_SYMPATHY_IGNITION",
        "THEMATIC_EXPANSION",
        "SMC_OB_RETEST",
        "SMC_ORDERBLOCK_RETEST",
        "SMC_SWEEP",
        "PREDATOR_SWEEP",
        "LIQUIDITY_PURGE",
        "LIQUIDITY_INVERSION",
        "TURTLE_SOUP",
        "TURTLE_SOUP_SWEEP",
        "VWAP_REVERSAL",
        "GAP_AND_GO",
        "POCKET_PIVOT",
        "PRECURSOR_RADAR",
        "CIRCUIT_WARNING",
        "MULTIBAGGER",
        "STAGE_1_TO_2_EXPANSION",
        "RRG_SECTOR_ROTATION",
        "SWING_INFLECTION",
        "CRYPTO_MOMENTUM",
        "CRYPTO",
        "CRYPTO_BREAKOUT",
    ) or atype.startswith(("CHART_", "INSTITUTIONAL_", "STRAT_")):
        return False

    if _g("exchange", "") == "CRYPTO" or _g("segment", "") == "CRYPTO":
        deriv = str(_g("derivative_type", "") or "").upper()
        csym_check = str(_g("contract_symbol", "") or "").upper()
        if deriv != "OPT" and not csym_check.endswith(("CE", "PE")):
            return False

    csym = str(_g("contract_symbol", "") or "").upper()
    opt_t = str(_g("option_type", "") or "").upper()
    ltp = float(_g("ltp", 0.0) or 0.0)
    opt_prem = _g("option_premium", None)
    stk_val = _g("strike", None)

    # If option_premium is provided and ltp differs significantly from it, ltp is the spot price
    if opt_prem is not None and float(opt_prem) > 0 and ltp > 0:
        prem = float(opt_prem)
        if abs(ltp - prem) > max(5.0, prem * 0.35):
            return False

    # If strike is provided and ltp is near the strike (within 35%), ltp is the underlying spot price
    if stk_val is not None and float(stk_val) > 0 and ltp > 0:
        stk = float(stk_val)
        if abs(ltp - stk) <= (stk * 0.35):
            if atype not in (
                "OPTIONS_MOMENTUM",
                "OPTION_WRITE",
                "INDEX_CALL_SETUP",
                "INDEX_PUT_SETUP",
                "INDEX_MICRO_SCALP",
                "FNO_STOCK_MICRO_SCALP",
                "GAMMA_BLAST",
            ):
                return False

    # If an option contract is explicitly attached with strike/premium, levels are option premiums
    if (csym.endswith("CE") or csym.endswith("PE") or opt_t in ("CE", "PE")) and (
        opt_prem is not None or stk_val is not None
    ):
        return True

    if atype == "GAMMA_BLAST" and (
        opt_t in ("CE", "PE") or csym.endswith("CE") or csym.endswith("PE")
    ):
        return True

    has_opt_marker = bool(csym or opt_t in ("CE", "PE") or stk_val is not None)
    if not has_opt_marker:
        return False

    # Check contract_symbol pattern for option contracts (e.g. NIFTY24500CE, MAZDOCK2400CE on NFO/NSE)
    if csym and (csym.endswith("CE") or csym.endswith("PE")):
        return True

    if opt_t in ("CE", "PE") and stk_val is not None:
        return True

    # Check if ltp is close to option_premium (within 25% tolerance) for other derivatives
    if opt_prem is not None and float(opt_prem) > 0 and ltp > 0:
        prem = float(opt_prem)
        return abs(ltp - prem) <= max(2.0, prem * 0.25)

    return False


def is_option_seller(alert: Any) -> bool:
    """
    Determines if an option alert represents option writing/selling (short premium, short volatility),
    where profit is realized on premium decay (downward price movement of the option).
    Returns False for option buyers (long CE / long PE) which profit on premium expansion (upward).
    Strictly prevents mistaking short equity/futures setups (e.g. action='SELL_ORB_BREAKDOWN') for option writing.
    Follows Invariant 10 (Zero AI Hallucinations) & Invariant 20 (SSOT & Provenance).
    """

    def _g(key: str, default: Any = None) -> Any:
        if isinstance(alert, dict):
            return alert.get(key, default)
        return getattr(alert, key, default)

    atype = str(_g("alert_type", "") or "").upper()
    if atype in (
        "OPTION_WRITE",
        "SHORT_STRADDLE",
        "SHORT_STRANGLE",
        "DEFINED_RISK_NEUTRAL",
        "IRON_CONDOR",
    ):
        return True

    deriv = str(_g("derivative_type", "") or "").upper()
    if deriv in ("OPTION_SELL", "SHORT_OPTION", "WRITE"):
        return True

    if str(_g("option_write", False)).lower() in ("true", "1"):
        return True

    plan = _g("actionable_plan") or {}
    if isinstance(plan, dict):
        strat = str(plan.get("strategy_type", "")).upper()
        if strat in (
            "CREDIT_SPREAD",
            "SHORT_STRADDLE",
            "SHORT_STRANGLE",
            "BEAR_CALL_SPREAD",
            "BULL_PUT_SPREAD",
            "IRON_CONDOR",
            "ASYMMETRIC_IRON_CONDOR",
            "DEFINED_RISK_NEUTRAL",
            "SHORT_CONDOR",
        ):
            return True

        act = str(plan.get("action", "")).upper()
        if act in (
            "SELL_OPTION",
            "WRITE_OPTION",
            "SHORT_OPTION",
            "WRITE",
            "SELL_CE",
            "SELL_PE",
            "SHORT_CE",
            "SHORT_PE",
        ):
            return True

    # Check structural premium levels if this is an option premium level alert
    if is_alert_option_premium_level(alert):
        sl = float(_g("stop_loss", 0.0) or 0.0)
        tgt = float(_g("target_level", 0.0) or _g("target_1", 0.0) or 0.0)
        entry = float(
            _g("initial_entry_premium", 0.0)
            or _g("option_premium", 0.0)
            or _g("trigger_level", 0.0)
            or 0.0
        )
        if entry > 0 and sl > entry and 0 < tgt < entry:
            return True

    return False


def _parse_expiry_date(expiry_str: Optional[str]) -> Optional[datetime.date]:
    """Internal helper to parse varied Indian exchange expiry string formats."""
    if hasattr(expiry_str, "date"):
        return expiry_str.date()
    from datetime import date as ddate

    if isinstance(expiry_str, ddate):
        return expiry_str
    if not expiry_str:
        return None
    clean = str(expiry_str).split("T")[0].split(" ")[0].strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y", "%Y%m%d", "%d%b%Y", "%d%b%y", "%d-%B-%Y"):
        try:
            return datetime.strptime(clean, fmt).date()
        except ValueError:
            continue
    return None


def is_0dte_expiry(expiry_str: Optional[str], ref_dt: Optional[datetime] = None) -> bool:
    """Returns True if the option contract expires on the current session date (0 DTE)."""
    exp_d = _parse_expiry_date(expiry_str)
    if not exp_d:
        return False
    now_d = (ref_dt or datetime.now(IST)).date()
    return exp_d == now_d


def is_0dte_afternoon(expiry_str: Optional[str], ref_dt: Optional[datetime] = None) -> bool:
    """
    Returns True if today is expiry day AND the current session is in the afternoon
    theta decay acceleration phase (>= 12:30 IST).
    """
    now_dt = ref_dt or datetime.now(IST)
    if not is_0dte_expiry(expiry_str, ref_dt=now_dt):
        return False
    from datetime import time as dtime

    return now_dt.time() >= dtime(12, 30)


def is_expiry_day(symbol: str, ref_date: Optional[Any] = None) -> bool:
    """Returns True if the given symbol (index or equity) expires on the given calendar date."""
    d = ref_date or datetime.now(IST).date()
    if isinstance(d, datetime):
        d = d.date()
    clean = symbol.upper().replace("NSE:", "").replace("BSE:", "").strip()
    if clean in FNO_INDEX_ROOTS:
        from market.rule_schedule import expiry_weekday

        exch = "BSE" if clean in BSE_INDEX_OPTION_ROOTS else "NSE"
        return d.weekday() == expiry_weekday(exch, d)
    return False


def is_date_in_e4_physical_expiry_window(exp_d: date, now_d: date, exchange: str = "NSE") -> bool:
    """Return True when ``now_d`` lies in the conservative union of:
    (a) the calendar week containing ``exp_d`` (from Monday), and
    (b) the 4th preceding eligible exchange trading session (E-4) through ``exp_d``.
    """
    if now_d > exp_d or exp_d < date(2000, 1, 1):
        return False
    week_monday = exp_d - timedelta(days=exp_d.weekday())
    e4_start = exp_d
    try:
        from market.calendar import is_trading_day

        trading_back = 0
        probe = exp_d
        for _ in range(21):
            probe = probe - timedelta(days=1)
            if is_trading_day(probe, exchange=exchange):
                trading_back += 1
                e4_start = probe
                if trading_back >= 4:
                    break
    except Exception as exc_cal:
        logger.debug(f"[engine.alert_expiry] E-4 trading-day lookup fallback: {exc_cal}")
        e4_start = exp_d - timedelta(days=4)
    start_d = min(week_monday, e4_start, exp_d - timedelta(days=4))
    return start_d <= now_d <= exp_d


def is_monthly_physical_expiry_week(
    expiry_str: Optional[Any] = None,
    symbol: Optional[str] = None,
    ref_dt: Optional[datetime] = None,
    available_expiries: Optional[list[str]] = None,
) -> bool:
    """
    Returns True if a single-stock derivative lies inside its E-4 physical-settlement
    expiry window (union of expiry calendar week and 4 preceding eligible trading sessions).
    """
    clean_sym = canonical_symbol(symbol)
    from market.instruments import INDEX_SYMBOLS

    if clean_sym in INDEX_SYMBOLS:
        return False

    now_d = (ref_dt or datetime.now(IST)).date()
    exch = "BSE" if clean_sym in ("SENSEX", "BANKEX") else "NSE"

    if expiry_str:
        exp_d = _parse_expiry_date(expiry_str)
        if not exp_d:
            return False
        return is_date_in_e4_physical_expiry_window(exp_d, now_d, exchange=exch)

    # 1. Calendar settlement status: check if now_d is within monthly physical settlement window
    is_settle, dte_settle = check_monthly_physical_settlement_status(
        clean_sym, ref_dt=ref_dt or datetime.now(IST)
    )
    if is_settle:
        return True

    # 2. If available_expiries passed, check expiries in the current calendar month
    if available_expiries:
        month_avail = [
            p
            for exp in available_expiries
            if (p := _parse_expiry_date(exp)) is not None
            and p.year == now_d.year
            and p.month == now_d.month
        ]
        if month_avail:
            for p in month_avail:
                if p >= now_d:
                    return is_date_in_e4_physical_expiry_window(p, now_d, exchange=exch)
            return False

    # 3. Check dynamic expiries for single-stock derivatives if available
    if clean_sym:
        try:
            from market.options import get_expiries

            exps = get_expiries(clean_sym)
            if exps:
                # Find expiries in the same month/year as now_d
                month_exps = [
                    p
                    for exp in exps
                    if (p := _parse_expiry_date(exp)) is not None
                    and p.year == now_d.year
                    and p.month == now_d.month
                ]
                if month_exps:
                    for p in month_exps:
                        if p >= now_d:
                            return is_date_in_e4_physical_expiry_window(p, now_d, exchange=exch)
                    return False
        except Exception as e_suppressed:
            logger.debug(f"[engine.alert_expiry] Non-fatal exception suppressed: {e_suppressed}")

    # 4. Effective-dated calendar fallback using the canonical NFO schedule
    this_month_expiry = get_monthly_contract_expiry(now_d.year, now_d.month)
    if now_d > this_month_expiry:
        next_expiry = get_next_monthly_expiry_date(ref_dt)
        return is_date_in_e4_physical_expiry_window(next_expiry, now_d, exchange=exch)
    return is_date_in_e4_physical_expiry_window(this_month_expiry, now_d, exchange=exch)


def check_monthly_physical_settlement_status(
    symbol: Optional[str] = None,
    ref_dt: Optional[datetime] = None,
) -> tuple[bool, int]:
    """
    Convenience helper returning (is_settlement_week, dte_days) based on the
    canonical effective-dated NFO monthly expiry calendar and E-4 trading window.
    """
    now_d = (ref_dt or datetime.now(IST)).date()
    clean_sym = canonical_symbol(symbol)
    from market.instruments import INDEX_SYMBOLS

    if clean_sym in INDEX_SYMBOLS:
        return (False, 999)

    expiry = get_monthly_contract_expiry(now_d.year, now_d.month)
    if now_d > expiry:
        expiry = get_next_monthly_expiry_date(ref_dt)
    dte = (expiry - now_d).days
    exch = "BSE" if clean_sym in ("SENSEX", "BANKEX") else "NSE"
    return (is_date_in_e4_physical_expiry_window(expiry, now_d, exchange=exch), dte)


def get_last_thursday_of_month(year: int, month: int) -> "date":
    """
    Compatibility name retained for callers; returns the canonical NFO monthly expiry.
    """
    return get_monthly_contract_expiry(year, month)


def get_next_monthly_expiry_date(ref_dt: Optional[datetime] = None) -> "date":
    """
    Returns the canonical monthly expiry of the subsequent month.
    Used during monthly settlement week to route stock options and stock futures
    into the next series, bypassing SEBI physical delivery margin surges and gamma crush.
    """
    now_d = (ref_dt or datetime.now(IST)).date()
    if now_d.month == 12:
        next_year = now_d.year + 1
        next_month = 1
    else:
        next_year = now_d.year
        next_month = now_d.month + 1
    return get_monthly_contract_expiry(next_year, next_month)


def resolve_recommended_derivative_expiry(
    symbol: str,
    instrument_type: str = "OPTION",
    current_expiry: Optional[str] = None,
    available_expiries: Optional[list[str]] = None,
    ref_dt: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Institutional expiry selector for Indian Equities and Indices (Options & Futures).

    - Indices (NIFTY/BANKNIFTY/FINNIFTY/SENSEX):
      Cash settled by SEBI. Zero physical delivery risk. Preserves nearest weekly or monthly expiry.

    - Equities (Single-Stock Options & Single-Stock Futures):
      Mandatory SEBI Physical Delivery settlement.
      During settlement week (DTE <= 4), exchanges enforce staggered margins (25% -> 100% full lot value).
      Automatically routes trade intent to the Next-Month series to ensure:
        1. Zero physical delivery margin risk (30+ DTE).
        2. Zero broker RMS forced midday square-off.
        3. Alignment with institutional FII/DII rollover liquidity.
        4. Elimination of severe gamma/theta decay traps.
    """
    now_dt = ref_dt or datetime.now(IST)
    now_d = now_dt.date()
    clean_sym = canonical_symbol(symbol)
    is_idx = clean_sym in (
        "NIFTY",
        "BANKNIFTY",
        "FINNIFTY",
        "MIDCPNIFTY",
        "SENSEX",
        "BANKEX",
    )

    # 1. Parse current near expiry
    near_exp_d = None
    if current_expiry:
        near_exp_d = _parse_expiry_date(current_expiry)
    elif available_expiries:
        for exp in available_expiries:
            p = _parse_expiry_date(exp)
            if p and p >= now_d:
                near_exp_d = p
                break

    if not near_exp_d:
        # Default to the canonical current-month exchange expiry.
        near_exp_d = get_monthly_contract_expiry(now_d.year, now_d.month)
        if near_exp_d < now_d:
            near_exp_d = get_next_monthly_expiry_date(now_dt)

    dte = (near_exp_d - now_d).days

    # 2. Indices: Cash settled -> remain on current weekly or monthly expiry
    if is_idx:
        return {
            "recommended_expiry": near_exp_d.strftime("%Y-%m-%d"),
            "is_next_month_routed": False,
            "series": "CURRENT_SERIES",
            "reason": "Cash settled index — no physical delivery margin risk.",
            "margin_risk": "NORMAL",
            "badge": "CASH_SETTLED_INDEX",
        }

    # 3. Single-Stock Derivatives: Check for SEBI Physical Settlement Expiry Week (DTE <= 4)
    if dte <= 4:
        # Find next-month expiry date from available_expiries if provided, else compute
        next_exp_d = None
        if available_expiries:
            for exp in available_expiries:
                p = _parse_expiry_date(exp)
                # Next monthly expiry must be at least 15 days out
                if p and (p - now_d).days > 15:
                    next_exp_d = p
                    break

        if not next_exp_d:
            next_exp_d = get_next_monthly_expiry_date(now_dt)

        inst_label = (
            "stock futures" if instrument_type.upper().startswith("FUT") else "stock options"
        )
        return {
            "recommended_expiry": next_exp_d.strftime("%Y-%m-%d"),
            "near_expiry": near_exp_d.strftime("%Y-%m-%d"),
            "is_next_month_routed": True,
            "series": "NEXT_MONTH",
            "reason": (
                f"SEBI Physical Settlement Week (DTE={dte}): Near-month {inst_label} carry delivery "
                f"margin and settlement risk. Automatically routed to Next-Month series."
            ),
            "margin_risk": "PROTECTED",
            "badge": "🎯 NEXT-MONTH ROLLOVER",
        }

    # Normal trading period (DTE > 4)
    return {
        "recommended_expiry": near_exp_d.strftime("%Y-%m-%d"),
        "is_next_month_routed": False,
        "series": "CURRENT_MONTH",
        "reason": "Normal trading cycle (DTE > 4) — high near-month liquidity.",
        "margin_risk": "NORMAL",
        "badge": "CURRENT_MONTH",
    }


def extract_contract_expiry_date(contract_symbol: str) -> Optional[date]:
    """
    Extracts the expiration calendar date from any Indian derivative contract symbol.
    Supports:
      - Broker YYYYMMDD format: e.g. M&M202609293050PE, HAL202609294800PE
      - Standard NSE weekly format: e.g. NIFTY2692425000CE
      - NSE monthly format: e.g. M&M26OCT2800CE, RELIANCE26OCTFUT
    """
    if not contract_symbol:
        return None
    csym = canonical_symbol(str(contract_symbol))

    import re

    # 1. Broker YYYYMMDD format: e.g. M&M202609293050PE
    m_yyyymmdd = re.search(
        r"([A-Za-z0-9_&]+?)(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])\d*(?:CE|PE)?", csym
    )
    if m_yyyymmdd:
        _, yyyy_str, mm_str, dd_str = m_yyyymmdd.groups()
        try:
            return date(int(yyyy_str), int(mm_str), int(dd_str))
        except ValueError as e_val:
            logger.debug("Failed parsing yyyymmdd expiry date for %s: %s", csym, e_val)

    # 2. Standard monthly format: e.g. M&M26OCT2800CE, RELIANCE26OCTFUT
    m_monthly = re.search(r"([A-Za-z0-9_&]+?)(\d{2})([A-Z]{3})(?:\d+)?(?:CE|PE|FUT)?", csym)
    if m_monthly:
        yr_str, mon_str = m_monthly.group(2), m_monthly.group(3)
        month_map = {
            "JAN": 1,
            "FEB": 2,
            "MAR": 3,
            "APR": 4,
            "MAY": 5,
            "JUN": 6,
            "JUL": 7,
            "AUG": 8,
            "SEP": 9,
            "OCT": 10,
            "NOV": 11,
            "DEC": 12,
        }
        if mon_str in month_map:
            try:
                yr = 2000 + int(yr_str)
                mo = month_map[mon_str]
                from market.calendar import get_monthly_expiry_for_month

                return get_monthly_expiry_for_month(csym, yr, mo)
            except Exception as e_parse:
                logger.debug("Failed parsing monthly expiry date for %s: %s", csym, e_parse)

    # 3. Weekly NSE Index Option: e.g. NIFTY2692425000CE
    m_weekly = re.search(r"^([A-Z]+)(\d{2})([1-9OND])(0[1-9]|[12]\d|3[01])", csym)
    if m_weekly:
        yr = 2000 + int(m_weekly.group(2))
        m_code = m_weekly.group(3)
        m_idx = (
            10
            if m_code == "O"
            else (11 if m_code == "N" else (12 if m_code == "D" else int(m_code)))
        )
        day = int(m_weekly.group(4))
        try:
            return date(yr, m_idx, day)
        except ValueError as e_val:
            logger.debug("Failed parsing weekly expiry date for %s: %s", csym, e_val)

    return None


def is_contract_expired(contract_symbol: str, current_date: Optional[date] = None) -> bool:
    """Return True if contract is expired (delegates to market.instruments.is_contract_expired SSOT)."""
    from datetime import time as dtime
    from market.instruments import is_contract_expired as _ssot_is_contract_expired

    today = current_date or datetime.now(IST).date()
    ref_dt = datetime.combine(today, dtime(0, 0), tzinfo=IST) if current_date is not None else None
    if _ssot_is_contract_expired(contract_symbol, ref_dt=ref_dt):
        return True
    exp_date = extract_contract_expiry_date(contract_symbol)
    return bool(exp_date and exp_date < today)


def purge_expired_option_contracts(
    symbols: list[str], current_date: Optional[date] = None
) -> list[str]:
    """Filter out expired derivative contract symbols from active monitoring universe."""
    today = current_date or datetime.now(IST).date()
    return [s for s in symbols if not is_contract_expired(s, today)]


def get_monthly_contract_expiry(year: int, month: int):
    from market.rule_schedule import monthly_expiry
    from market.calendar import get_adjusted_expiry_date

    return get_adjusted_expiry_date(monthly_expiry(year, month), "NFO")
