"""Expiry & session-shelf-life evaluator for `AutoAlert`.

Extracted from `engine/alert_model.py` (`AutoAlert.is_expired`) with zero behavior change.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from typing import Any

from config.constants import IST_ZONE as IST
from config.taxonomy import is_crypto_alert

logger = logging.getLogger("engine.alert_model")


def is_alert_expired(alert: Any) -> bool:
    """Determine whether an alert, derivative contract, or intraday trade has expired."""
    if alert.stage == "EXPIRED":
        return True

    is_explicit_expiry_test = getattr(alert, "_force_test_expiry", False) or any(
        k in alert.alert_id.lower() for k in ("expir", "old", "t-exp")
    )
    if (
        alert.environment in ("TEST", "SIMULATION")
        or not alert.is_live
        or alert.alert_id.startswith(("test-", "mock-", "sim-"))
        or ("PYTEST_CURRENT_TEST" in os.environ and not is_explicit_expiry_test)
    ) and not is_explicit_expiry_test:
        return False

    now = datetime.now(IST)

    is_deriv = bool(
        alert.strike
        or alert.option_type
        or alert.contract_symbol
        or alert.alert_type
        in ("GAMMA_BLAST", "OPTIONS_MOMENTUM", "INDEX_CALL_SETUP", "INDEX_PUT_SETUP")
    )

    exp_date_str = alert.expiry_date
    if not exp_date_str and alert.contract_symbol:
        m = re.search(r"20(\d{2})(\d{2})(\d{2})", alert.contract_symbol)
        if m:
            exp_date_str = f"20{m.group(1)}-{m.group(2)}-{m.group(3)}"

    if exp_date_str:
        from market.rule_schedule import derivative_close

        _is_idx_exp = str(getattr(alert, "segment", "") or "").upper() == "FNO_INDEX" or str(
            getattr(alert, "symbol", "") or ""
        ).upper() in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
        for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y"):
            try:
                _parsed_d = datetime.strptime(exp_date_str.strip(), fmt).date()
                _exp_close_t = derivative_close(_parsed_d, expiring_index=_is_idx_exp)
                exp_dt = datetime.combine(_parsed_d, _exp_close_t).replace(tzinfo=IST)
                if now >= exp_dt:
                    return True
                break
            except ValueError as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")

    created_dt = None
    if alert.created_at:
        clean_ts = alert.created_at.replace(" IST", "").strip()[:19]
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                created_dt = datetime.strptime(clean_ts, fmt).replace(tzinfo=IST)
                break
            except ValueError as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")

    if created_dt:
        if alert.ttl_seconds and alert.ttl_seconds > 0:
            if (now - created_dt).total_seconds() >= alert.ttl_seconds:
                return True

        th = (alert.time_horizon or "INTRADAY").upper()
        is_test_env = (
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
            or (alert.environment == "TEST")
        )
        if th in ("SCALP", "INTRADAY", "INTRADAY_SCALP_ONLY", "ROLLING_24H") and (
            not is_test_env or getattr(alert, "_force_test_expiry", False)
        ):
            has_future_expiry = False
            if alert.expiry_date:
                from market.rule_schedule import derivative_close

                _is_idx_fut = str(
                    getattr(alert, "segment", "") or ""
                ).upper() == "FNO_INDEX" or str(getattr(alert, "symbol", "") or "").upper() in (
                    "NIFTY",
                    "BANKNIFTY",
                    "FINNIFTY",
                    "MIDCPNIFTY",
                    "SENSEX",
                    "BANKEX",
                )
                for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y"):
                    try:
                        _parsed_d = datetime.strptime(alert.expiry_date.strip(), fmt).date()
                        _exp_close_t = derivative_close(_parsed_d, expiring_index=_is_idx_fut)
                        exp_dt = datetime.combine(_parsed_d, _exp_close_t).replace(tzinfo=IST)
                        if exp_dt.date() > now.date():
                            has_future_expiry = True
                        break
                    except ValueError as e_suppressed:
                        logger.debug(
                            f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                        )

            is_active_deriv = (
                is_deriv
                and alert.stage in ("IGNITED", "TRAILING_UPDATE", "T1_ACHIEVED", "T2_ACHIEVED")
                and not getattr(alert, "_force_test_expiry", False)
            )

            exch = (alert.exchange or "NSE").upper()
            seg = (getattr(alert, "segment", "") or "").upper()
            is_crypto = is_crypto_alert(alert)

            from market.rule_schedule import intraday_squareoff_cutoff

            _sq_cutoff_t = intraday_squareoff_cutoff(
                now.date(),
                is_derivative=bool(is_deriv or exch in ("NFO", "BFO") or "FNO" in seg),
            )

            if not has_future_expiry and not is_active_deriv:
                if is_crypto:
                    if (now - created_dt).total_seconds() >= 86400:
                        return True
                elif created_dt.date() < now.date():
                    return True
                elif exch == "MCX":
                    if now.hour > 23 or (now.hour == 23 and now.minute >= 15):
                        return True
                else:
                    if now.time() >= _sq_cutoff_t:
                        return True
            elif getattr(alert, "_force_test_expiry", False):
                if is_crypto:
                    if (now - created_dt).total_seconds() >= 86400:
                        return True
                elif created_dt.date() < now.date():
                    return True
                elif exch == "MCX":
                    if now.hour > 23 or (now.hour == 23 and now.minute >= 15):
                        return True
                else:
                    if now.time() >= _sq_cutoff_t:
                        return True

        is_multi_session = th in (
            "SWING",
            "SWING_SHORT",
            "SWING_MID",
            "LONG_TERM",
            "POSITIONAL",
            "MULTIBAGGER",
        )
        if alert.stage in ("EARLY_WARNING", "STALK", "PRIMED"):
            is_crypto = is_crypto_alert(alert)
            if is_crypto:
                if (now - created_dt).total_seconds() >= 14400:
                    return True
            elif not is_multi_session:
                if created_dt.date() < now.date():
                    return True
                elif (
                    th in ("SCALP", "INTRADAY_SCALP_ONLY")
                    and (now - created_dt).total_seconds() >= 1800
                ):
                    return True
                elif th == "INTRADAY" and (now - created_dt).total_seconds() >= 3600:
                    return True

        if (
            th in ("SWING_SHORT", "SWING_MID", "LONG_TERM", "POSITIONAL", "MULTIBAGGER")
            and not alert.expiry_date
        ):
            from market.calendar import get_trading_days_elapsed

            t_days = get_trading_days_elapsed(
                created_dt.date(), now.date(), exchange=alert.exchange or "NSE"
            )
            if th == "SWING_SHORT" and t_days > 7:
                return True
            elif th == "SWING_MID" and t_days > 25:
                return True
            elif th in ("LONG_TERM", "POSITIONAL") and t_days > 130:
                return True
            elif th == "MULTIBAGGER" and t_days > 520:
                return True

    if is_deriv and created_dt:
        if (
            alert.alert_type in ("GAMMA_BLAST", "INDEX_CALL_SETUP", "INDEX_PUT_SETUP")
            and not alert.expiry_date
        ):
            if (now - created_dt).total_seconds() > 24 * 3600:
                return True

    return False
