"""
engine/event_risk_shield.py
───────────────────────────
Official-Exchange & Regulatory Risk Shield (Fyers-Independent Thin Hybrid Layer).

Covers the compliance, positioning, and event-risk domains that Fyers API v3 does
not expose natively, strictly as deterministic risk/eligibility gates (never alpha):
  1. NSE Clearing F&O Ban Period & Proactive MWPL Tier (BANNED / IMMINENT / WATCH / UNKNOWN)
  2. SEBI Stock F&O Physical-Delivery Settlement Quarantine (E-4..expiry window)
  3. Confirmed NSE Corporate Event Calendar & Corporate Actions (D-0..D+2)
  4. Scheduled Macro / RBI Policy & Effective-Dated Expiry / CAS 2.0 Boundaries
  5. EOD NSE Participant-Wise OI Positioning Context (FII/Pro/Client)

Zero Fabrication Invariant:
  - Missing ban snapshots yield UNKNOWN/PARTIAL_UNKNOWN, never NOT_BANNED.
  - Only confirmed exchange filings trigger corporate event risk flags; seasonal
    month heuristics never fabricate an upcoming earnings block.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Optional

from config.constants import IST
from engine.alert_identity import canonical_alert_symbol

logger = logging.getLogger("engine.event_risk_shield")

_INDEX_ROOTS: frozenset[str] = frozenset(
    {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX"}
)


def _parse_iso_date(raw_date: str) -> Optional[date]:
    txt = str(raw_date or "").strip()
    if not txt:
        return None
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(txt[:11], fmt).date()
        except ValueError:
            continue
    return None


def evaluate_symbol_event_shield(
    symbol: str,
    *,
    as_of_dt: Optional[datetime] = None,
    include_network_calendar: bool = False,
    governance_filings: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Evaluate official exchange ban, settlement quarantine, and event risk for a symbol."""
    ref = as_of_dt or datetime.now(IST)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=IST)
    else:
        ref = ref.astimezone(IST)
    today_d = ref.date()
    today_str = today_d.isoformat()
    clean = canonical_alert_symbol(symbol).upper()
    is_index = clean in _INDEX_ROOTS

    reasons: list[str] = []
    block_fresh = False
    elevated = False
    unknown_compliance = False

    # 1. NSE F&O Ban & MWPL Tier
    ban_status = "NOT_BANNED"
    mwpl_tier: dict[str, Any] = {
        "symbol": clean,
        "tier": "INDEX_EXEMPT" if is_index else "UNAVAILABLE",
        "mwpl_utilization_pct": None,
        "lot_scale": 1.0,
        "allow_fresh_entry": True,
    }
    ban_as_of = ""
    ban_prov = "UNAVAILABLE"
    try:
        from market.fno_ban import (
            evaluate_mwpl_risk_tier,
            get_fno_ban_snapshot,
            get_fno_ban_status,
        )

        snap = get_fno_ban_snapshot()
        ban_as_of = str(getattr(snap, "as_of_date", "") or "")
        ban_prov = str(getattr(snap, "provenance", "UNAVAILABLE") or "UNAVAILABLE")
        ban_status = get_fno_ban_status(clean, session_date=today_str)
        mwpl_tier = evaluate_mwpl_risk_tier(clean)

        if ban_status == "BANNED":
            block_fresh = True
            reasons.append("NSE_FNO_BAN_ACTIVE")
        elif ban_status == "UNKNOWN" and not is_index:
            unknown_compliance = True
            reasons.append("NSE_FNO_BAN_STATUS_UNKNOWN")

        if mwpl_tier.get("tier") == "IMMINENT_BAN_RISK":
            elevated = True
            reasons.append("MWPL_IMMINENT_BAN_RISK_GE_85PCT")
        elif mwpl_tier.get("tier") == "ELEVATED_MWPL_WATCH":
            reasons.append("MWPL_WATCH_GE_75PCT")
    except Exception as exc:
        if not is_index:
            unknown_compliance = True
            reasons.append(f"FNO_BAN_CHECK_ERROR:{exc}")

    # 2. Physical-Delivery Settlement Quarantine (Single Stock F&O only)
    physical_quarantined = False
    if not is_index:
        try:
            from engine.market_dynamics_governor import is_stock_option_quarantined

            physical_quarantined = bool(is_stock_option_quarantined(clean, today_d, ref.time()))
            if physical_quarantined:
                elevated = True
                reasons.append("STOCK_PHYSICAL_SETTLEMENT_QUARANTINE")
        except Exception as exc:
            logger.debug("[EventShield] Quarantine check skipped for %s: %s", clean, exc)

    # 3. Confirmed Exchange Events / Corporate Actions (D-0..D+2; no seasonal guesses)
    upcoming_events: list[dict[str, Any]] = []
    if include_network_calendar and not is_index:
        try:
            from market.events import get_corporate_actions, get_earnings_calendar

            for ev in get_earnings_calendar(symbols=[clean], days=3):
                ev_d = _parse_iso_date(getattr(ev, "date", ""))
                days_away = (ev_d - today_d).days if ev_d else None
                if days_away is not None and 0 <= days_away <= 2:
                    elevated = True
                    reasons.append(f"CONFIRMED_NSE_EVENT_D+{days_away}")
                upcoming_events.append(
                    {
                        "type": "NSE_EVENT",
                        "date": getattr(ev, "date", ""),
                        "purpose": getattr(ev, "purpose", ""),
                        "days_away": days_away,
                    }
                )
            for act in get_corporate_actions(clean, n=3):
                ex_d = _parse_iso_date(getattr(act, "ex_date", ""))
                days_away = (ex_d - today_d).days if ex_d else None
                if days_away is not None and 0 <= days_away <= 2:
                    elevated = True
                    reasons.append(f"CONFIRMED_CORP_ACTION_D+{days_away}")
                upcoming_events.append(
                    {
                        "type": "CORPORATE_ACTION",
                        "ex_date": getattr(act, "ex_date", ""),
                        "action": getattr(act, "action", ""),
                        "days_away": days_away,
                    }
                )
        except Exception as exc:
            logger.debug("[EventShield] Network event fetch skipped for %s: %s", clean, exc)

    # 4. Effective-Dated Expiry & CAS Session Flags
    is_weekly_expiry = False
    is_monthly_expiry = False
    try:
        from market.calendar import get_adjusted_expiry_date, get_nearest_weekly_expiry
        from market.rule_schedule import monthly_expiry

        if clean in ("NIFTY", "SENSEX"):
            wk_exp = get_nearest_weekly_expiry(clean, ref_date=today_d)
            is_weekly_expiry = wk_exp == today_d
        exch_code = "BFO" if clean in ("SENSEX", "BANKEX") else "NFO"
        mo_exp = get_adjusted_expiry_date(
            monthly_expiry(today_d.year, today_d.month, exchange=exch_code), exch_code
        )
        is_monthly_expiry = mo_exp == today_d
        if is_weekly_expiry or is_monthly_expiry:
            reasons.append(
                "INDEX_OR_CONTRACT_EXPIRY_SESSION" if is_index else "MONTHLY_EXPIRY_SESSION"
            )
    except Exception as exc:
        logger.debug("[EventShield] Expiry check skipped for %s: %s", clean, exc)

    # 5. Live LODR Corporate-Governance Event-Risk Shield (zero LLM, zero hot-path network)
    eff_gov_filings = governance_filings
    gov_provenance = "NOT_PROVIDED"
    if eff_gov_filings is None and not is_index:
        try:
            from engine.governance_rss_poller import get_cached_governance_filings

            cached_filings = get_cached_governance_filings(clean)
            if cached_filings is not None:
                eff_gov_filings = cached_filings
                gov_provenance = "CACHED_NSE_FEED"
        except Exception as exc_gc:
            logger.debug("[EventShield] Cached LODR lookup skipped for %s: %s", clean, exc_gc)
    elif eff_gov_filings is not None:
        gov_provenance = "CALLER_SUPPLIED"

    governance_report: dict[str, Any] = {
        "symbol": clean,
        "status": "UNAVAILABLE",
        "allow_fresh_entry": True,
        "flags": [],
        "filings_evaluated": 0,
        "provenance": gov_provenance,
    }
    if eff_gov_filings is not None and not is_index:
        try:
            from engine.governance_event_shield import evaluate_governance_filings

            g_rep = evaluate_governance_filings(
                clean,
                eff_gov_filings,
                as_of_dt=ref,
            )
            governance_report = g_rep.to_dict()
            if g_rep.status == "CRITICAL_RED_FLAG":
                block_fresh = True
                elevated = True
                for fl in g_rep.flags:
                    reasons.append(f"LODR_GOVERNANCE_{fl.get('category', 'CRITICAL')}")
            elif g_rep.status == "ELEVATED_RISK":
                elevated = True
                for fl in g_rep.flags:
                    reasons.append(f"LODR_GOVERNANCE_{fl.get('category', 'ELEVATED')}")
        except Exception as exc_gov:
            logger.debug("[EventShield] Governance filing check skipped for %s: %s", clean, exc_gov)

    # 6. Historical/Scheduled Sovereign Monetary Policy Event Window (RBI MPC Dec 2-4, 2026)
    # Preserved strictly date-bounded for historical replay accuracy; zero impact after Dec 4, 2026.
    if date(2026, 12, 2) <= today_d <= date(2026, 12, 4):
        reasons.append("RBI_MPC_DEC2026_WINDOW")

    # 7. NCL 15% Additional Exposure Margin Advisory (NCL/CMPT/77998 eff. 2027-01-01; non-blocking)
    exposure_margin_adv: dict[str, Any] = {
        "symbol": clean,
        "status": "INDEX_EXEMPT" if is_index else "UNKNOWN",
        "additional_margin_pct": 0.0 if is_index else None,
        "effective_date": None,
        "circular_ref": None,
        "provenance": "RULE_SCHEDULE" if is_index else "UNAVAILABLE",
        "non_cumulative_with_asm": True,
    }
    try:
        from market.ncl_exposure_margin import get_ncl_exposure_margin_advisory

        exposure_margin_adv = get_ncl_exposure_margin_advisory(clean, as_of=today_d)
        if exposure_margin_adv.get("status") == "ACTIVE_15PCT":
            reasons.append("NCL_ADDITIONAL_EXPOSURE_MARGIN_15PCT")
    except Exception as exc_em:
        logger.debug("[EventShield] NCL exposure margin check skipped for %s: %s", clean, exc_em)

    if block_fresh:
        shield_level = "BLOCK_FRESH_ENTRY"
    elif elevated:
        shield_level = "ELEVATED_EVENT_RISK"
    elif unknown_compliance:
        shield_level = "PARTIAL_UNKNOWN"
    else:
        shield_level = "NORMAL"

    return {
        "symbol": clean,
        "is_index": is_index,
        "as_of": ref.isoformat(),
        "shield_level": shield_level,
        "allow_fresh_entry": not block_fresh,
        "lot_scale": float(mwpl_tier.get("lot_scale", 1.0)),
        "fno_ban": {
            "status": ban_status,
            "provenance": ban_prov,
            "as_of_date": ban_as_of,
            "mwpl_tier": mwpl_tier.get("tier"),
            "mwpl_utilization_pct": mwpl_tier.get("mwpl_utilization_pct"),
        },
        "physical_delivery_quarantine": physical_quarantined,
        "additional_exposure_margin": exposure_margin_adv,
        "expiry_session": {
            "is_weekly_expiry": is_weekly_expiry,
            "is_monthly_expiry": is_monthly_expiry,
        },
        "governance_risk": governance_report,
        "upcoming_exchange_events": upcoming_events,
        "reasons": reasons,
    }


def get_market_event_shield_overview(
    symbols: Optional[list[str]] = None,
    *,
    include_network_calendar: bool = False,
) -> dict[str, Any]:
    """Return market-wide official-exchange & regulatory shield summary."""
    now_ist = datetime.now(IST)
    participant_oi: dict[str, Any] = {"status": "UNAVAILABLE"}
    try:
        from market.participant_oi import get_latest_participant_oi

        poi = get_latest_participant_oi(force_refresh=False)
        participant_oi = {
            "status": getattr(poi, "status", "UNAVAILABLE"),
            "provenance": getattr(poi, "provenance", "UNAVAILABLE"),
            "as_of_date": getattr(poi, "as_of_date", ""),
            "market_bias": getattr(poi, "market_bias", "NEUTRAL"),
            "fii_index_long_ratio": getattr(poi, "fii_index_long_ratio", None),
            "fii_net_index_futures": getattr(poi, "fii_net_index_futures", None),
        }
    except Exception as exc:
        participant_oi = {"status": "UNAVAILABLE", "reason": str(exc)}

    ban_overview: dict[str, Any] = {"status": "UNAVAILABLE"}
    try:
        from market.fno_ban import get_fno_ban_snapshot

        snap = get_fno_ban_snapshot()
        ban_overview = {
            "status": "AVAILABLE" if snap.provenance != "EMPTY_DEFAULT" else "UNKNOWN",
            "provenance": snap.provenance,
            "as_of_date": snap.as_of_date,
            "banned_count": len(snap.banned_symbols),
            "banned_symbols": list(snap.banned_symbols),
            "mwpl_limits_count": len(getattr(snap, "mwpl_limits", {}) or {}),
        }
    except Exception as exc:
        ban_overview = {"status": "UNAVAILABLE", "reason": str(exc)}

    exposure_margin_overview: dict[str, Any] = {"status": "UNAVAILABLE"}
    try:
        from market.ncl_exposure_margin import get_ncl_exposure_margin_snapshot

        em_snap = get_ncl_exposure_margin_snapshot()
        exposure_margin_overview = {
            "status": "AVAILABLE" if em_snap.provenance != "EMPTY_DEFAULT" else "UNKNOWN",
            "provenance": em_snap.provenance,
            "effective_date": em_snap.effective_date,
            "circular_ref": em_snap.circular_ref,
            "margin_pct": em_snap.margin_pct,
            "symbols_count": len(em_snap.symbols),
        }
    except Exception as exc_emo:
        exposure_margin_overview = {"status": "UNAVAILABLE", "reason": str(exc_emo)}

    rbi_events: list[dict[str, Any]] = []
    if include_network_calendar:
        try:
            from market.events import get_rbi_calendar

            for r in get_rbi_calendar()[:3]:
                rbi_events.append(
                    {
                        "date": getattr(r, "date", ""),
                        "event": getattr(r, "event", ""),
                        "published_at": getattr(r, "published_at", None),
                    }
                )
        except Exception as exc:
            logger.debug("[EventShield] RBI calendar fetch skipped: %s", exc)

    symbol_reports = [
        evaluate_symbol_event_shield(
            s, as_of_dt=now_ist, include_network_calendar=include_network_calendar
        )
        for s in (symbols or ["NIFTY", "BANKNIFTY", "SENSEX"])
    ]

    return {
        "status": "ok",
        "as_of": now_ist.isoformat(),
        "fno_ban_overview": ban_overview,
        "ncl_exposure_margin_overview": exposure_margin_overview,
        "participant_oi": participant_oi,
        "rbi_events": rbi_events,
        "symbols": symbol_reports,
    }
