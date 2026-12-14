"""
engine/pipeline/engine_parts/scan_asymmetric_dryup.py — Asymmetric opportunities, pre-inflection dryup & incubation triggers.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    IST,
)
from config.discovery_policy import discovery_desk
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineScanAsymmetricDryupMixin:
    def scan_asymmetric_opportunities(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        targets: Optional[list[str]] = None,
    ) -> list[AutoAlert]:
        """Scans for high-asymmetry (min 1:3.0 R:R) setups: Pocket Pivot, MWPL Squeeze, 200-EMA dip, 0DTE Gamma."""

        found: list[AutoAlert] = []

        try:
            from engine.asymmetric_radar import asymmetric_radar

            from engine.position_sizer import is_fno_symbol

            opps = asymmetric_radar.scan_asymmetric_opportunities(
                top_n=6, quotes_map=quotes_map, universe=targets
            )

            now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

            for opp in opps:
                clean_opp_sym = opp.symbol.upper().replace("NSE:", "").replace("MCX:", "").strip()

                clean_setup = (getattr(opp, "setup_type", "") or "opp").lower().replace("_", "-")

                # ── Canonical alert ID per Invariant #17: generate_alert_id() only ──

                alert_id = aae_facade().generate_alert_id(
                    clean_opp_sym,
                    f"ASYM_{clean_setup.upper().replace('-', '_')}",
                )

                if "JACKPOT" in clean_setup.upper() or "JACKPOT" in str(
                    getattr(opp, "setup_type", "")
                ):
                    headline = f"🚀 [JACKPOT MOMENTUM IGNITION] {opp.symbol} {opp.option_type or ''}: Multi-Pillar Coiling Release (R:R {opp.risk_reward})"

                else:
                    headline = f"🎯 [LOW RISK : HIGH REWARD] {opp.setup_label}: {opp.symbol} (R:R {opp.risk_reward})"

                rollover_note = (
                    " | 🎯 NEXT-MONTH ROLLOVER: SEBI Physical Delivery Safe"
                    if opp.is_next_month_routed
                    else ""
                )

                summary = (
                    f"{opp.catalyst_summary} SL: ₹{opp.stop_loss:,.1f} | "
                    f"T1 (+2R): ₹{opp.target_1:,.1f} | T2 (+4R): ₹{opp.target_2:,.1f} | Moonshot: ₹{opp.target_moonshot:,.1f}{rollover_note}"
                )

                if opp.exchange == "MCX" or getattr(opp, "setup_type", "") == "COMMODITY":
                    asym_seg = "COMMODITY"

                elif (
                    opp.symbol in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX")
                    or getattr(opp, "setup_type", "") == "EXPIRY_0DTE_GAMMA"
                ):
                    asym_seg = "FNO_INDEX"

                elif (
                    getattr(opp, "segment", "") in ("FNO", "FNO_STOCK")
                    or opp.contract_symbol
                    or getattr(opp, "futures_contract_symbol", None)
                    or is_fno_symbol(opp.symbol)
                ):
                    asym_seg = "FNO_STOCK"

                else:
                    asym_seg = "EQUITY"

                plan = {
                    "action": opp.setup_type,
                    "segment": asym_seg,
                    "entry_range": opp.entry_range,
                    "stop_loss": f"₹{opp.stop_loss:,.1f}",
                    "target": f"₹{opp.target_1:,.1f}",
                    "target_2": f"₹{opp.target_2:,.1f}",
                    "target_moonshot": f"₹{opp.target_moonshot:,.1f}",
                    "risk_reward": opp.risk_reward,
                    "when_to_buy": opp.when_to_buy,
                    "when_to_wait": opp.when_to_wait,
                    "profit_rule": opp.profit_rule,
                    "trade_plan": {
                        "entry_price": opp.entry_price,
                        "invalidation_stop": opp.stop_loss,
                        "target_1": opp.target_1,
                        "target_2": opp.target_2,
                        "target_3": opp.target_moonshot,
                        "risk_reward": opp.risk_reward,
                    },
                }

                # Preserve Spot baseline levels

                plan["spot_entry_range"] = opp.entry_range

                plan["spot_stop_loss"] = opp.stop_loss

                plan["spot_target_1"] = opp.target_1

                if opp.contract_symbol:
                    plan["contract"] = opp.contract_symbol

                    plan["instrument"] = opp.contract_symbol

                    plan["instrument_type"] = "OPTION"

                    plan["option_type"] = opp.option_type

                    if opp.option_premium:
                        plan["option_entry_range"] = (
                            f"₹{round(opp.option_premium * 0.96, 1):,.1f} – ₹{round(opp.option_premium * 1.04, 1):,.1f}"
                        )

                    if opp.option_stop_loss:
                        plan["option_stop_loss"] = f"₹{opp.option_stop_loss:,.1f}"

                        plan["option_sl"] = f"₹{opp.option_stop_loss:,.1f}"

                    if opp.option_target_1:
                        plan["option_target"] = f"₹{opp.option_target_1:,.1f}"

                        plan["option_target_1"] = f"₹{opp.option_target_1:,.1f}"

                    if opp.option_target_2:
                        plan["option_target_2"] = f"₹{opp.option_target_2:,.1f}"

                    plan["underlying_spot"] = f"₹{opp.ltp:,.1f}"

                    plan["underlying_sl"] = f"₹{opp.stop_loss:,.1f}"

                    plan["underlying_target"] = f"₹{opp.target_1:,.1f}"

                    plan["option_plan"] = {
                        "contract_symbol": opp.contract_symbol,
                        "strike": opp.strike,
                        "option_type": opp.option_type,
                        "expiry_date": opp.expiry_date,
                        "entry_premium": opp.option_premium,
                        "entry_range": plan.get("option_entry_range"),
                        "sl_premium": opp.option_stop_loss,
                        "t1_premium": opp.option_target_1,
                        "t2_premium": opp.option_target_2,
                        "lot_size": opp.lot_size,
                        "instrument_type": "OPTION",
                    }

                    plan["option_contract"] = opp.contract_symbol

                    plan["option_entry"] = (
                        f"₹{opp.option_premium:,.1f}" if opp.option_premium else None
                    )

                    plan["lot_size"] = opp.lot_size

                # ── Zero-Futures Invariant: Strictly NO futures plans for F&O setups ──

                # ── Wire Defined-Risk Hedged Spread ───────────────────────────

                if getattr(opp, "hedge_plan", None):
                    plan["hedge_plan"] = opp.hedge_plan

                elif opp.contract_symbol and opp.option_premium and opp.strike:
                    try:
                        from engine.options_hedging import build_defined_risk_hedge_plan

                        plan["hedge_plan"] = build_defined_risk_hedge_plan(
                            symbol=opp.symbol,
                            direction=opp.direction,
                            spot=opp.ltp,
                            strike=opp.strike,
                            opt_type=opp.option_type or "CE",
                            opt_ltp=opp.option_premium,
                            lot_size=opp.lot_size,
                            asymmetric_r_r=True,
                        )

                    except Exception as e_suppressed:
                        logger.debug(
                            f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                        )

                if getattr(
                    opp, "primary_execution_style", None
                ) == "DEFINED_RISK_SPREAD" and plan.get("hedge_plan"):
                    plan["primary_execution_style"] = "DEFINED_RISK_SPREAD"

                    plan["execution_style_mandate"] = opp.execution_style_mandate

                    plan["hedged_spread"] = plan["hedge_plan"]

                    plan["action"] = f"{opp.setup_type} (DEFINED_RISK_SPREAD)"

                if opp.is_next_month_routed:
                    plan["is_next_month_routed"] = True

                    plan["derivative_safeguard"] = opp.derivative_safeguard

                if opp.setup_type == "IRON_CONDOR_PINNING" or getattr(opp, "short_pe", None):
                    plan["short_pe"] = opp.short_pe

                    plan["short_ce"] = opp.short_ce

                    plan["long_pe"] = opp.long_pe

                    plan["long_ce"] = opp.long_ce

                    plan["corridor_low"] = opp.corridor_low

                    plan["corridor_high"] = opp.corridor_high

                    plan["net_credit"] = opp.net_credit

                    plan["max_risk"] = opp.max_risk

                resolved_opp_exp = opp.expiry_date or (
                    opp.metrics.get("expiry_date") if isinstance(opp.metrics, dict) else None
                )

                if resolved_opp_exp:
                    plan["expiry_date"] = resolved_opp_exp

                has_opt_leg = bool(opp.contract_symbol and opp.option_premium)

                alert = aae_facade().AutoAlert(
                    alert_id=alert_id,
                    alert_type="ASYMMETRIC_OPPORTUNITY",
                    stage="EARLY_WARNING",
                    symbol=opp.symbol,
                    exchange=opp.exchange,
                    direction=opp.direction,
                    headline=headline,
                    summary=summary,
                    # ── Root fields ALWAYS in Underlying Spot units ────────────────
                    # Option contract metadata (contract_symbol, strike, option_type)
                    # must NOT be set at the AutoAlert root for ASYMMETRIC_OPPORTUNITY
                    # alerts — they live exclusively in actionable_plan["option_plan"]
                    # (already populated above). Setting them here triggers is_deriv=True
                    # in the template, which suppresses F&O Alternative / Futures
                    # Preferred lines and replaces Spot CMP with confusing Opt CMP.
                    ltp=opp.ltp,
                    trigger_level=opp.entry_price or opp.ltp,
                    target_level=opp.target_1,
                    stop_loss=opp.stop_loss,
                    # Option premium stored for display purposes only (not trading levels)
                    option_premium=opp.option_premium if has_opt_leg else None,
                    underlying_spot=opp.ltp,
                    # Lot size: resolved from the corrected get_lot_size (65 for NIFTY, etc.)
                    lot_size=opp.lot_size if (opp.lot_size and opp.lot_size > 1) else None,
                    # Derivative contract identity stays in actionable_plan["option_plan"]
                    strike=None,
                    option_type=None,
                    contract_symbol=None,
                    expiry_date=resolved_opp_exp,
                    segment=(
                        "FNO_INDEX"
                        if opp.symbol
                        in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
                        or getattr(opp, "segment", "") in ("INDEX", "FNO_INDEX")
                        else asym_seg
                    ),
                    confidence=opp.conviction_score,
                    created_at=now_iso,
                    is_live=True,
                    environment="LIVE",
                    metrics=opp.to_dict(),
                    actionable_plan=plan,
                )

                if self.record_alert(alert):
                    found.append(alert)

        except Exception as e:
            logger.debug(f"[AutoAlertEngine] Asymmetric opportunities scan error: {e}")

        return found

    def scan_pre_inflection_dryup(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        targets: Optional[list[str]] = None,
    ) -> list[AutoAlert]:
        """

        Scans liquid universe for early-warning Volume Dry-Up and Range Compression at Fair Value.

        Alerts ON OR BEFORE TIME to avoid FOMO and allow disciplined position accumulation.

        """

        now_ts = aae_facade().time.time()

        if hasattr(self, "_cached_pre_inflection") and self._cached_pre_inflection:
            ts, alerts = self._cached_pre_inflection

            if (now_ts - ts) < 120.0:
                return list(alerts)

        from engine.alert_identity import canonical_alert_symbol
        from engine.eod_store import get_cached_ohlcv_batch

        found: list[AutoAlert] = []
        nifty_chg_ctx: Optional[float] = None
        if quotes_map:
            nq = (
                quotes_map.get("NSE:NIFTY 50")
                or quotes_map.get("NSE:NIFTY50-INDEX")
                or quotes_map.get("NSE:NIFTY")
                or quotes_map.get("NIFTY 50")
                or quotes_map.get("NIFTY")
            )
            if nq:
                nifty_chg_ctx = float(getattr(nq, "change_pct", 0.0) or 0.0)

        if targets is not None and len(targets) > 0:
            target_list = list(targets)
        else:
            eq_cands = list(self.watched_equities)
            if quotes_map and len(eq_cands) > 40:
                from engine.pipeline.universe_scheduler import (
                    identify_coiling_fno_candidates,
                    identify_early_fno_movers,
                )

                coilers = identify_coiling_fno_candidates(eq_cands, quotes_map=quotes_map, top_n=35)
                ram_5m = self._get_ram_5m_ohlcv_map(eq_cands)
                movers = identify_early_fno_movers(
                    eq_cands, quotes_map=quotes_map, top_n=90, ohlcv_map=ram_5m
                )
                merged_cands = list(dict.fromkeys(coilers + movers))
                cycle_n = int(getattr(self, "_dryup_cycle_counter", 0) or 0)
                self._dryup_cycle_counter = cycle_n + 1
                target_list = self._select_staggered_targets(
                    merged_cands,
                    cycle_step=cycle_n,
                    base_targets=[],
                    max_total_targets=65,
                    anchor_count=35,
                    max_pool_depth=125,
                )
            else:
                target_list = self._get_focused_equity_universe(
                    quotes_map, bucket="coiling_near_pivot", cap=65
                )
        clean_targets = [canonical_alert_symbol(s) for s in target_list]
        eod_cache: dict[str, Any] = {}
        try:
            eod_cache = get_cached_ohlcv_batch(clean_targets, days=60)
        except Exception as e_eod:
            logger.debug(f"[AutoAlertEngine] Batch EOD load error in pre-inflection: {e_eod}")

        for sym in target_list:
            if not self._pool_has_budget(2.0):
                break
            try:
                clean_sym = canonical_alert_symbol(sym)

                df = self._pick_df(eod_cache, clean_sym, sym)
                if df is None or len(df) < 25:
                    try:
                        from engine.eod_store import get_eod_df

                        df = get_eod_df(clean_sym, days=60)
                    except Exception:
                        df = None

                if df is None or len(df) < 25:
                    continue

                ltp = float(df["close"].iloc[-1])
                sym_prev_c: Optional[float] = None

                if quotes_map:
                    q = quotes_map.get(clean_sym) or quotes_map.get(f"NSE:{clean_sym}")

                    if q:
                        ltp = float(getattr(q, "last_price", getattr(q, "ltp", ltp)))
                        pc_q = float(getattr(q, "prev_close", 0.0) or 0.0)
                        if pc_q > 0:
                            sym_prev_c = pc_q

                alert = aae_facade().detect_pre_inflection_dryup(
                    clean_sym,
                    df,
                    ltp,
                    nifty_change_pct=nifty_chg_ctx,
                    prev_close=sym_prev_c,
                )

                if alert and self._pool_has_budget(1.5) and self.record_alert(alert):
                    found.append(alert)

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Pre-inflection dry-up error for {sym}: {e}")

        self._cached_pre_inflection = (now_ts, found)

        return found

    @discovery_desk("CASH")
    def scan_incubation_triggers(
        self, quotes_map: Optional[dict[str, Any]] = None
    ) -> list[AutoAlert]:
        """

        Evaluates incubated multi-horizon setups; generates high-priority alerts

        when any setup transitions into 🔥 TRIGGER_READY at its breakout pivot.

        """

        from engine.incubation_radar import evaluate_incubated_pipeline

        found: list[AutoAlert] = []

        try:
            reports = evaluate_incubated_pipeline(quotes_map=quotes_map)

            for rep in reports:
                if rep.get("status") == "PROMOTED_TO_TRIGGER_READY" or "TRIGGER_READY" in rep.get(
                    "new_state", ""
                ):
                    sym = rep["symbol"]

                    ltp = float(rep.get("current_ltp", 0.0))

                    pivot = float(rep.get("pivot_price", 0.0))

                    now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

                    headline = (
                        f"🔥 INCUBATION TRIGGER READY: {sym} at ₹{ltp:,.1f} (Pivot ₹{pivot:,.1f})"
                    )

                    summary = (
                        f"Incubated setup has coiled to its breakout pivot (₹{pivot:,.1f}). "
                        f"Cycle ETA is TODAY (Trigger Ready). Actionable entry ticket armed."
                    )

                    alert_id = aae_facade().generate_alert_id(
                        sym,
                        "incubation-trigger",
                        session_date=aae_facade().datetime.now(IST).date(),
                    )

                    alert = aae_facade().AutoAlert(
                        alert_id=alert_id,
                        alert_type="INCUBATION_TRIGGER",
                        stage="ACTIONABLE",
                        symbol=sym,
                        exchange="NSE",
                        direction="BULLISH",
                        headline=headline,
                        summary=summary,
                        ltp=ltp,
                        trigger_level=pivot,
                        confidence=92,
                        created_at=now_iso,
                        is_live=True,
                    )

                    if self.record_alert(alert):
                        found.append(alert)

        except Exception as e:
            logger.debug(f"[AutoAlertEngine] Incubation trigger scan error: {e}")

        return found
