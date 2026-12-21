"""
engine/pipeline/engine_parts/enrichment.py — F&O option contract selection enrichment and intraday runway gating.
"""

from __future__ import annotations

from datetime import time as dtime
import logging
from typing import TYPE_CHECKING, Any

from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineEnrichmentMixin:
    def _enrich_fno_contract_if_applicable(self, alert: AutoAlert) -> None:
        """

        If the alert is for an NSE F&O underlying (e.g. RELIANCE, NIFTY, SBIN) and lacks

        contract/strike resolution, automatically resolves the liquid ATM option contract

        so option traders have 1-click frictionless execution parity.

        """

        try:
            if getattr(alert, "contract_symbol", None) or getattr(alert, "strike", None):
                return

            atype = str(getattr(alert, "alert_type", "") or "")

            if atype in (
                "INDEX_CALL_SETUP",
                "INDEX_PUT_SETUP",
                "OPTIONS_MOMENTUM",
                "OPTION_WRITE",
                "GAMMA_BLAST",
                "INDEX_MICRO_SCALP",
                "MULTIBAGGER",
                "STAGE_1_TO_2_EXPANSION",
                "RRG_SECTOR_ROTATION",
                "DCF_UNDERVALUED",
                "FORENSIC_GEM",
            ):
                return

            sym_raw = str(getattr(alert, "symbol", "") or "").upper()

            if sym_raw.startswith(("MCX:", "CRYPTO:", "BINANCE:", "DERIBIT:")):
                return

            if str(getattr(alert, "exchange", "") or "").upper() in (
                "MCX",
                "CRYPTO",
                "BINANCE",
                "DERIBIT",
            ) or str(getattr(alert, "segment", "") or "").upper() in (
                "COMMODITY",
                "CURRENCY",
                "CRYPTO",
            ):
                return

            # Prohibit futures passthrough on Indian equities/indices:

            # Auto-enrich any detector derivative setup into Option space (CE/PE) per user mandate.

            if str(getattr(alert, "derivative_type", "") or "").upper() in ("COMMODITY",):
                return

            clean_sym = self._clean_sym(alert.symbol)

            from engine.option_resolver import is_index_symbol, resolve_option_contract

            from engine.position_sizer import is_fno_symbol

            is_fno = is_index_symbol(clean_sym) or is_fno_symbol(clean_sym)

            if not is_fno:
                return

            direction = (getattr(alert, "direction", "") or "").upper()

            if direction in ("BULLISH", "LONG", "BUY"):
                opt_type = "CE"

            elif direction in ("BEARISH", "SHORT", "SELL"):
                opt_type = "PE"

            else:
                return

            spot = float(alert.underlying_spot or alert.ltp or 0.0)

            if spot <= 0:
                return

            # Negative Invariants & Snapshot Provenance Verification
            if not self._pool_has_budget(2.0):
                return

            from datetime import datetime, timezone

            from market.options import get_options_snapshot

            snapshot_res = get_options_snapshot(clean_sym)

            snapshot_contracts = (
                snapshot_res[0]
                if (isinstance(snapshot_res, tuple) and len(snapshot_res) >= 1)
                else None
            )

            source_info = (
                snapshot_res[3]
                if (isinstance(snapshot_res, tuple) and len(snapshot_res) >= 4)
                else {}
            )

            if isinstance(source_info, dict) and source_info:
                # 1. Stale snapshot rejection (>15s)

                as_of_raw = source_info.get("as_of") or source_info.get("observation_time")

                if as_of_raw:
                    try:
                        as_of_dt = datetime.fromisoformat(str(as_of_raw).replace("Z", "+00:00"))

                        if as_of_dt.tzinfo is None:
                            as_of_dt = as_of_dt.replace(tzinfo=timezone.utc)

                        age_sec = (datetime.now(timezone.utc) - as_of_dt).total_seconds()

                        if age_sec > 15.0:
                            _already_held = bool(
                                isinstance(getattr(alert, "audit_trail", None), list)
                                and any(
                                    isinstance(e, dict)
                                    and e.get("event_type") == "ENRICHMENT_HELD"
                                    and (e.get("details") or {}).get("reason") == "STALE_SNAPSHOT"
                                    for e in alert.audit_trail[-5:]
                                )
                            )
                            if not _already_held and hasattr(alert, "record_audit"):
                                alert.record_audit(
                                    "ENRICHMENT_HELD",
                                    f"F&O enrichment held: STALE_SNAPSHOT ({age_sec:.1f}s > 15s)",
                                    actor="FNO_ENRICHMENT_GATE",
                                    details={
                                        "reason": "STALE_SNAPSHOT",
                                        "age_seconds": age_sec,
                                        "source_info": source_info,
                                    },
                                )

                            return

                    except Exception as e_stale:
                        logger.debug(
                            f"[AutoAlertEngine] Stale snapshot timestamp check non-fatal: {e_stale}"
                        )

                # 2. Off-market snapshot rejection

                data_state = str(source_info.get("data_state", "") or "").upper()

                is_mkt_open = source_info.get("is_market_open", True)

                is_rt = source_info.get("is_realtime", True)

                if data_state == "OFF_MARKET" or not is_mkt_open or not is_rt:
                    _already_off_mkt = bool(
                        isinstance(getattr(alert, "audit_trail", None), list)
                        and any(
                            isinstance(e, dict)
                            and e.get("event_type") == "ENRICHMENT_HELD"
                            and (e.get("details") or {}).get("reason") == "OFF_MARKET_SNAPSHOT"
                            for e in alert.audit_trail[-5:]
                        )
                    )
                    if not _already_off_mkt and hasattr(alert, "record_audit"):
                        alert.record_audit(
                            "ENRICHMENT_HELD",
                            "F&O enrichment held: OFF_MARKET_SNAPSHOT",
                            actor="FNO_ENRICHMENT_GATE",
                            details={"reason": "OFF_MARKET_SNAPSHOT", "source_info": source_info},
                        )

                    return

                # 3. Simulated or mock provider rejection

                provider = str(source_info.get("provider", "") or "").upper()

                if "MOCK" in provider or "SIMULATED" in provider:
                    if hasattr(alert, "record_audit"):
                        alert.record_audit(
                            "ENRICHMENT_HELD",
                            f"F&O enrichment held: MOCK_OR_SIMULATED_PROVIDER ({provider})",
                            actor="FNO_ENRICHMENT_GATE",
                            details={"reason": "MOCK_OR_SIMULATED_PROVIDER", "provider": provider},
                        )

                    return

            underlying_sl = getattr(alert, "stop_loss", None) or getattr(alert, "sl_price", None)

            underlying_target = getattr(alert, "target_level", None) or getattr(
                alert, "target_price", None
            )

            strike_tier_val = getattr(alert, "strike_tier", None) or "ATM"

            if getattr(alert, "alert_type", "") in (
                "GAMMA_BLAST",
                "GAMMA_UNPIN",
                "0DTE_GAMMA_UNPIN",
            ):
                strike_tier_val = "HIGH_GAMMA_ASYMMETRY"

            prefer_spread_val = None

            vix_val = None

            try:
                from analysis.regime_governor import classify_market_regime

                reg_obj = classify_market_regime()

                if reg_obj and reg_obj.regime == "BALANCED_CHOP":
                    prefer_spread_val = True

                vix_val = getattr(reg_obj, "vix", None) if reg_obj else None

            except Exception as e_regime:
                logger.debug(
                    f"[AutoAlertEngine] Error classifying regime for spread preference: {e_regime}"
                )

            resolved = resolve_option_contract(
                symbol=clean_sym,
                spot=spot,
                direction=direction,
                underlying_sl=underlying_sl,
                underlying_target=underlying_target,
                strike_tier=strike_tier_val,
                prefer_spread=prefer_spread_val,
                india_vix=vix_val,
                contracts_override=snapshot_contracts,
                require_listed_contract=True,
            )

            if not resolved or not getattr(resolved, "contract_symbol", None):
                return

            # Check estimated pricing flag

            if getattr(resolved, "is_estimated", False):
                if hasattr(alert, "record_audit"):
                    alert.record_audit(
                        "ENRICHMENT_HELD",
                        "F&O enrichment held: ESTIMATED_PRICING",
                        actor="FNO_ENRICHMENT_GATE",
                        details={"reason": "ESTIMATED_PRICING"},
                    )

                return

            # Check active contract resolution in master

            target_contract = getattr(resolved, "contract_symbol", "")

            try:
                from market.contract_selection import resolve_active_contract

                active_res = resolve_active_contract(target_contract)

                if not getattr(active_res, "is_valid", True):
                    if hasattr(alert, "record_audit"):
                        alert.record_audit(
                            "ENRICHMENT_HELD",
                            f"F&O enrichment held: UNLISTED_CONTRACT ({getattr(active_res, 'rejection_reason', 'NOT_FOUND')})",
                            actor="FNO_ENRICHMENT_GATE",
                            details={
                                "reason": "UNLISTED_CONTRACT",
                                "rejection_reason": getattr(
                                    active_res, "rejection_reason", "NOT_FOUND"
                                ),
                            },
                        )

                    return

            except Exception as e_active:
                logger.debug(f"[AutoAlertEngine] Error verifying active contract: {e_active}")

            if resolved and getattr(resolved, "contract_symbol", None):
                alert.contract_symbol = resolved.contract_symbol

                alert.strike = getattr(resolved, "strike", None)

                alert.option_type = opt_type

                exp_val = getattr(resolved, "expiry_date", None)

                if not isinstance(exp_val, str):
                    exp_val = getattr(resolved, "expiry", None)

                exp = exp_val if isinstance(exp_val, str) else None

                if exp:
                    alert.expiry_date = exp

                new_seg = "FNO_INDEX" if is_index_symbol(clean_sym) else "FNO_STOCK"

                alert.segment = new_seg

                alert.underlying_spot = spot

                try:
                    lot_sz = int(getattr(resolved, "lot_size", 0) or 0)

                except (ValueError, TypeError):
                    lot_sz = 0

                if lot_sz > 0:
                    alert.lot_size = lot_sz

                # Preserve underlying spot baseline in metrics

                if not isinstance(alert.metrics, dict):
                    alert.metrics = {}

                alert.metrics["underlying_spot"] = spot

                if underlying_sl:
                    alert.metrics["underlying_sl"] = underlying_sl

                if underlying_target:
                    alert.metrics["underlying_target"] = underlying_target

                if isinstance(alert.actionable_plan, dict) and "target_2" in alert.actionable_plan:
                    try:
                        import re

                        _m = re.findall(
                            r"[\d.]+", str(alert.actionable_plan["target_2"]).replace(",", "")
                        )

                        if _m:
                            alert.metrics["underlying_target_2"] = float(_m[0])

                    except Exception as e_t2:
                        logger.debug(f"[AutoAlertEngine] Error parsing underlying_target_2: {e_t2}")

                if not isinstance(alert.actionable_plan, dict):
                    alert.actionable_plan = {}

                # Preserve spot execution levels before adapting to option ticket space

                if "entry_range" in alert.actionable_plan:
                    alert.metrics["spot_entry_range"] = alert.actionable_plan["entry_range"]

                if "stop_loss" in alert.actionable_plan:
                    alert.metrics["spot_stop_loss"] = alert.actionable_plan["stop_loss"]

                if "no_chase_boundary" in alert.actionable_plan:
                    alert.metrics["spot_no_chase_boundary"] = alert.actionable_plan[
                        "no_chase_boundary"
                    ]
                    alert.actionable_plan["spot_no_chase_boundary"] = alert.actionable_plan[
                        "no_chase_boundary"
                    ]

                elif alert.no_chase_boundary:
                    alert.metrics["spot_no_chase_boundary"] = alert.no_chase_boundary
                    alert.actionable_plan["spot_no_chase_boundary"] = alert.no_chase_boundary

                alert.actionable_plan["contract"] = resolved.contract_symbol

                alert.actionable_plan["strike"] = alert.strike

                alert.actionable_plan["option_type"] = opt_type

                alert.actionable_plan["expiry_date"] = exp

                alert.actionable_plan["segment"] = new_seg

                alert.derivative_type = "OPT"

                is_idx_sym = is_index_symbol(clean_sym)
                is_pure_option = (
                    is_idx_sym
                    or getattr(alert, "instrument_type", None) == "OPTION"
                    or aae_facade().is_alert_option_premium_level(alert)
                )

                # SEBI physical settlement next-month protection propagation
                is_next_month = getattr(resolved, "is_next_month_routed", False)
                alert.metrics["is_next_month_routed"] = is_next_month
                if is_next_month:
                    alert.metrics["rollover_series"] = "NEXT_MONTH"
                    alert.metrics["rollover_protected"] = True

                if is_pure_option:
                    alert.instrument_type = "OPTION"

                    alert.preferred_vehicle = "DEFINED_RISK_OPTION"

                    alert.actionable_plan["instrument_type"] = "OPTION"

                    alert.actionable_plan["preferred_vehicle"] = "DEFINED_RISK_OPTION"

                else:
                    alert.instrument_type = getattr(alert, "instrument_type", "EQUITY") or "EQUITY"

                    alert.actionable_plan["instrument_type"] = alert.instrument_type

                    alert.actionable_plan["option_vehicle"] = resolved.contract_symbol

                if alert.actionable_plan.get("action") in (
                    "BUY",
                    "SELL",
                    "BUY / LONG",
                    "SELL_SHORT_OR_BUY_PUT",
                    "BUY_FUTURES",
                    "SELL_SHORT_FUTURES",
                    "BUY_FUT",
                    "SHORT FUT",
                    None,
                    "",
                ):
                    alert.actionable_plan["action"] = "BUY_CALL" if opt_type == "CE" else "BUY_PUT"

                if hasattr(resolved, "as_dict") and callable(resolved.as_dict):
                    alert.actionable_plan["option_plan"] = resolved.as_dict()

                elif isinstance(getattr(resolved, "__dict__", None), dict):
                    alert.actionable_plan["option_plan"] = dict(resolved.__dict__)

                if lot_sz:
                    alert.actionable_plan["lot_size"] = lot_sz

                alert.actionable_plan["underlying_spot"] = f"₹{spot:,.2f}"

                if underlying_sl:
                    alert.actionable_plan["underlying_sl"] = f"₹{underlying_sl:,.2f}"

                    alert.actionable_plan["spot_invalidation_anchor"] = f"₹{underlying_sl:,.2f}"

                if underlying_target:
                    alert.actionable_plan["underlying_target"] = f"₹{underlying_target:,.2f}"

                # Safely extract option premium levels from resolved plan

                try:
                    opt_entry = float(getattr(resolved, "entry_premium", 0.0) or 0.0)

                except (ValueError, TypeError):
                    opt_entry = 0.0

                try:
                    opt_sl = float(getattr(resolved, "sl_premium", 0.0) or 0.0)

                except (ValueError, TypeError):
                    opt_sl = 0.0

                try:
                    opt_t1 = float(getattr(resolved, "t1_premium", 0.0) or 0.0)

                except (ValueError, TypeError):
                    opt_t1 = 0.0

                try:
                    opt_t2 = float(getattr(resolved, "t2_premium", 0.0) or 0.0)

                except (ValueError, TypeError):
                    opt_t2 = 0.0

                try:
                    opt_t3 = float(
                        getattr(resolved, "t3_premium", 0.0) or (opt_t2 * 1.25 if opt_t2 else 0.0)
                    )

                except (ValueError, TypeError):
                    opt_t3 = 0.0

                if opt_entry > 0:
                    opt_no_chase = round(opt_entry * 1.05, 2)

                    opt_entry_min = round(max(0.05, opt_sl + 0.1, opt_entry * 0.97), 2)

                    opt_entry_max = round(min(opt_no_chase - 0.05, opt_entry * 1.03), 2)

                    # Always populate dedicated option fields

                    alert.actionable_plan["option_entry"] = f"₹{opt_entry:,.2f}"

                    alert.actionable_plan["option_entry_range"] = (
                        f"₹{opt_entry_min:,.2f} – ₹{opt_entry_max:,.2f}"
                    )

                    if opt_sl > 0:
                        alert.actionable_plan["option_sl"] = f"₹{opt_sl:,.2f}"

                    if opt_t1 > 0:
                        alert.actionable_plan["option_target"] = f"₹{opt_t1:,.2f}"

                        alert.actionable_plan["option_target_1"] = f"₹{opt_t1:,.2f}"

                    if opt_t2 > 0:
                        alert.actionable_plan["option_target_2"] = f"₹{opt_t2:,.2f}"

                    if opt_t3 > 0:
                        alert.actionable_plan["option_target_3"] = f"₹{opt_t3:,.2f}"

                        alert.actionable_plan["option_runner_target"] = f"₹{opt_t3:,.2f}"

                    alert.actionable_plan["option_no_chase_boundary"] = f"₹{opt_no_chase:,.2f}"

                    alert.actionable_plan["recommended_entry"] = f"₹{opt_entry:,.2f}"

                    alert.actionable_plan["entry_range"] = (
                        f"₹{opt_entry_min:,.2f} – ₹{opt_entry_max:,.2f}"
                    )

                    if opt_sl > 0:
                        alert.actionable_plan["stop_loss"] = f"₹{opt_sl:,.2f}"

                    if opt_t1 > 0:
                        alert.actionable_plan["target"] = f"₹{opt_t1:,.2f}"

                        alert.actionable_plan["target_1"] = f"₹{opt_t1:,.2f}"

                    if opt_t2 > 0:
                        alert.actionable_plan["target_2"] = f"₹{opt_t2:,.2f}"

                    if opt_t3 > 0:
                        alert.actionable_plan["target_3"] = f"₹{opt_t3:,.2f}"

                        alert.actionable_plan["runner_target"] = f"₹{opt_t3:,.2f}"

                    alert.actionable_plan["no_chase_boundary"] = f"₹{opt_no_chase:,.2f}"

                    if (
                        is_pure_option
                        or aae_facade().is_alert_option_premium_level(alert)
                        or getattr(alert, "instrument_type", "") == "OPTION"
                    ):
                        alert.entry_price = opt_entry

                        alert.ltp = opt_entry

                        alert.trigger_level = opt_entry

                        if opt_sl > 0:
                            alert.stop_loss = opt_sl

                        if opt_t1 > 0:
                            alert.target_level = opt_t1

                            alert.target_1 = opt_t1

                        if opt_t2 > 0:
                            alert.target_2 = opt_t2

                        if opt_t3 > 0:
                            alert.target_3 = opt_t3

                    alert.option_premium = opt_entry

                    if opt_sl > 0:
                        alert.option_stop_loss = opt_sl

                    if opt_t1 > 0:
                        alert.option_target = opt_t1

                        alert.option_target_1 = opt_t1

                    if opt_t2 > 0:
                        alert.option_target_2 = opt_t2

                    if opt_t3 > 0:
                        alert.option_target_3 = opt_t3

        except Exception as e_fno:
            logger.debug(f"[AutoAlertEngine] F&O contract enrichment non-fatal exception: {e_fno}")

    @staticmethod
    def _resolve_intraday_option_runway(
        alert: AutoAlert,
        clean_target: str,
        is_idx_alert: bool,
        session_date: Any,
    ) -> tuple[dtime, dtime, bool]:
        """Resolve effective-dated (option_entry_cutoff, derivative_close, expiring_index).

        If the contract carries an explicit listed ``expiry_date``, never let the
        scheduled weekly expiry weekday override a different listed expiry date.
        """
        from market.rule_schedule import derivative_close, expiry_weekday, intraday_entry_cutoff

        exch_s = str(getattr(alert, "exchange", "") or "NSE").upper()
        raw_exp = str(getattr(alert, "expiry_date", "") or "").strip()[:10]
        if raw_exp and len(raw_exp) == 10:
            is_exp_idx = bool(is_idx_alert and raw_exp == session_date.isoformat())
        else:
            is_exp_idx = bool(
                is_idx_alert
                and expiry_weekday(
                    "BSE" if clean_target in ("SENSEX", "BANKEX") else exch_s, session_date
                )
                == session_date.weekday()
            )
        opt_entry_cutoff = intraday_entry_cutoff(
            session_date, is_derivative=True, expiring_index=is_exp_idx
        )
        close_t = derivative_close(session_date, expiring_index=is_exp_idx)
        return opt_entry_cutoff, close_t, is_exp_idx

    def _verify_tier1_cached(self, alert: AutoAlert) -> tuple[bool, str, dict[str, Any]]:
        """Deduplicate Tier-1 deterministic sanity checks across 00-SANITY, 00e, and Step 4 unless alert coordinates changed."""
        from engine.alert_scrutiny import alert_scrutiny_auditor

        sig_key = (
            getattr(alert, "alert_id", None),
            getattr(alert, "stage", None),
            getattr(alert, "trigger_level", None),
            getattr(alert, "stop_loss", None),
            getattr(alert, "target_level", None),
            getattr(alert, "contract_symbol", None),
            getattr(alert, "strike", None),
        )
        memo = getattr(alert, "_tier1_sanity_memo", None)
        if isinstance(memo, tuple) and len(memo) == 2 and memo[0] == sig_key:
            return memo[1]
        res = alert_scrutiny_auditor.verify_tier1_sanity(alert)
        try:
            setattr(alert, "_tier1_sanity_memo", (sig_key, res))
        except Exception as e_suppressed:
            logger.debug(f"[auto_alert_engine] Non-fatal exception suppressed: {e_suppressed}")
        return res
