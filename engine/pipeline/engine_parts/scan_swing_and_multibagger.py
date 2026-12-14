"""
engine/pipeline/engine_parts/scan_swing_and_multibagger.py — Multibagger, swing inflection, index positional & F&O swing facades.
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


class EngineScanSwingMixin:
    @discovery_desk("CASH")
    def scan_multibagger_compounders(
        self,
        universe: Optional[list[str]] = None,
        top_n: int = 10,
        min_conviction: int = 65,
    ) -> list[AutoAlert]:
        """

        Scans broad high-growth compounder universe (~40+ stocks) for Multibagger and Stage 1-to-2 Expansion setups.

        Evaluates Minervini 8-point Trend Template, Stan Weinstein Stage 2 markup, VCP tightness,

        and forensic quality to surface long-term compounders with 6–24 Month horizons.

        """

        found: list[AutoAlert] = []

        try:
            target_universe = universe or self.watched_multibaggers

            alerts = aae_facade().detect_multibagger_breakouts(
                universe=target_universe,
                min_conviction=min_conviction,
                top_n=top_n,
            )

            for alert in alerts:
                if self.record_alert(alert):
                    found.append(alert)

        except Exception as e:
            logger.debug(f"[AutoAlertEngine] Multibagger scan error: {e}")

        return found

    @staticmethod
    def _swing_inflection_desk(*args, **kwargs) -> str:
        u = kwargs.get("universe")
        if not u and len(args) > 1:
            u = args[1]
        u_str = str(u or "").lower().strip()
        if u_str in ("fno", "fno_universe", "derivatives", "fno_stocks"):
            return "FNO_STOCK"
        return "CASH"

    @discovery_desk(_swing_inflection_desk)
    def scan_swing_inflections(
        self,
        universe: str = "nifty_total_market",
        min_score: int = 60,
        top_n: int = 40,
        min_turnover_cr: float = 0.5,
        use_local_cache: bool = True,
        bypass_inflection_cache: bool = False,
        exchange: str = "NSE",
    ) -> list[AutoAlert]:
        """

        Institutional multi-day swing & positional inflection discovery across NSE and BSE universe.

        Evaluates Minervini VCP, John Carter TTM Squeeze, Stan Weinstein Stage 1-to-2 markup,

        Wyckoff SMC springs, and JdK RRG sector leaders with forensic accounting verification.

        Records qualified setups into AutoAlertEngine and returns the list of new alerts.

        """

        from engine.detectors.swing_inflection import detect_swing_inflection_setups

        found: list[AutoAlert] = []

        try:
            alerts = detect_swing_inflection_setups(
                universe=universe,
                min_score=min_score,
                top_n=top_n,
                min_turnover_cr=min_turnover_cr,
                use_local_cache=use_local_cache,
                bypass_inflection_cache=bypass_inflection_cache,
                exchange=exchange,
            )

            for alert in alerts:
                if self.record_alert(alert):
                    found.append(alert)

            if found:
                logger.info(
                    f"[AutoAlertEngine] Recorded {len(found)} fresh institutional swing setups from universe '{universe}'."
                )

        except Exception as e:
            logger.error(f"[AutoAlertEngine] Swing inflection scan error: {e}", exc_info=True)

        return found

    @discovery_desk("FNO_INDEX")
    def scan_index_positional_setups(
        self,
        targets: Optional[list[str]] = None,
        quotes_map: Optional[dict[str, Any]] = None,
        chains_map: Optional[dict[str, Any]] = None,
        use_local_cache: bool = True,
    ) -> list[AutoAlert]:
        """Scan NIFTY, BANKNIFTY, SENSEX, MIDCPNIFTY for multi-day NRML defined-risk setups."""
        from engine.detectors.index_positional import (
            CORE_INDICES,
            _read_participant_oi_bias,
            detect_index_positional_setup,
        )
        from engine.eod_store import get_eod_df
        from market.history import get_ohlcv
        from market.indices import get_vix

        scan_syms = list(targets or CORE_INDICES)
        live_vix = None
        try:
            live_vix = get_vix()
        except Exception:
            live_vix = None
        poi_meta = _read_participant_oi_bias()
        now_dt = aae_facade().datetime.now(IST)

        def _eval_pos_sym(sym: str) -> list[AutoAlert]:
            if not self._pool_has_budget(1.0):
                return []
            try:
                clean = aae_facade().canonical_alert_symbol(sym).upper()
                exch = "BSE" if clean in ("SENSEX", "BANKEX") else "NSE"
                ltp_val = self.resolve_quote_ltp(clean, quotes_map=quotes_map)
                df_daily = None
                try:
                    df_daily = get_eod_df(clean, days=90)
                except Exception:
                    df_daily = None
                if (df_daily is None or len(df_daily) < 25) and not use_local_cache:
                    df_daily = get_ohlcv(clean, exchange=exch, interval="day", days=90)
                if df_daily is None or len(df_daily) < 25:
                    return []

                df_1h = None
                try:
                    df_1h = self._get_shared_intraday_df(
                        clean,
                        exch,
                        interval="60m",
                        days=15,
                        min_bars=20,
                        is_test_env=use_local_cache,
                    )
                except Exception:
                    df_1h = None

                chain = (chains_map or {}).get(clean) or (chains_map or {}).get(sym)
                alert = detect_index_positional_setup(
                    clean,
                    df_daily,
                    ltp=ltp_val,
                    df_hourly=df_1h,
                    vix=live_vix,
                    option_chain=chain,
                    as_of_dt=now_dt,
                    participant_oi=poi_meta,
                )
                return [alert] if alert is not None else []
            except Exception as exc_pos:
                logger.debug(f"[AutoAlertEngine] Index positional scan error ({sym}): {exc_pos}")
                return []

        return self._run_nonblocking_symbol_pool(
            scan_syms,
            _eval_pos_sym,
            timeout_sec=10.0,
            label="Index Positional",
            max_workers=4,
        )

    @discovery_desk("FNO_STOCK")
    def scan_fno_stock_swing_setups(
        self,
        min_score: int = 65,
        top_n: int = 20,
        min_turnover_cr: float = 1.0,
        use_local_cache: bool = True,
        bypass_inflection_cache: bool = False,
        exchange: str = "NSE",
        contracts_override: Optional[list[Any]] = None,
    ) -> list[AutoAlert]:
        """
        Institutional F&O Stock Swing & Positional Scanner under FNO_STOCK desk authority.
        Scans liquid NSE F&O underlying equities for multi-day setups (VCP, Carter Squeeze, SMC)
        and resolves actionable monthly derivative contracts (options/futures) with product='NRML'.
        Permitted under strict SESSION_FOCUS_MODE='FNO_ONLY'.
        """
        from engine.detectors.swing_inflection import (
            detect_bearish_fno_swing_setups,
            detect_swing_inflection_setups,
        )
        from engine.option_resolver import resolve_option_contract
        from market.instruments import is_derivative_eligible

        found: list[AutoAlert] = []
        try:
            raw_alerts = detect_swing_inflection_setups(
                universe="fno",
                min_score=min_score,
                top_n=top_n,
                min_turnover_cr=min_turnover_cr,
                use_local_cache=use_local_cache,
                bypass_inflection_cache=bypass_inflection_cache,
                exchange=exchange,
            )
            try:
                bearish_alerts = detect_bearish_fno_swing_setups(
                    universe="fno_universe",
                    min_score=max(65, min_score),
                    top_n=max(5, top_n // 2),
                    min_turnover_cr=min_turnover_cr,
                    use_local_cache=use_local_cache,
                    exchange=exchange,
                )
                raw_alerts = list(raw_alerts) + list(bearish_alerts)
            except Exception as e_bear:
                logger.debug(f"[AutoAlertEngine] Bearish F&O swing supplement note: {e_bear}")

            for alert in raw_alerts:
                clean_sym = aae_facade().canonical_alert_symbol(alert.symbol)
                spot_nc = float(alert.no_chase_boundary or 0.0)
                metrics_d = alert.metrics or {}
                plan_d = alert.actionable_plan or {}
                is_spot_extended = bool(
                    metrics_d.get("is_extended")
                    or plan_d.get("is_extended")
                    or (
                        spot_nc > 0
                        and (
                            (alert.direction == "BULLISH" and alert.ltp > spot_nc)
                            or (alert.direction == "BEARISH" and alert.ltp < spot_nc)
                        )
                    )
                )
                if is_spot_extended:
                    # Strict Zero-FOMO: never trigger immediate naked option buys on extended spot
                    alert.stage = "PRIMED"

                # Preserve underlying spot levels before derivative resolution
                if not alert.metrics:
                    alert.metrics = {}
                alert.metrics["underlying_sl"] = float(alert.stop_loss or 0.0)
                alert.metrics["underlying_target"] = float(alert.target_level or 0.0)
                if spot_nc > 0:
                    alert.metrics["spot_no_chase_boundary"] = spot_nc
                    alert.spot_no_chase_boundary = spot_nc

                in_ban = False
                try:
                    from market.fno_ban import is_in_fno_ban

                    in_ban = is_in_fno_ban(clean_sym)
                except Exception:
                    in_ban = False

                if in_ban:
                    alert.stage = "PRIMED"
                    alert.metrics["fno_ban_hold"] = True
                    alert.headline = f"[FNO_BAN_HOLD] {alert.headline}"
                elif is_derivative_eligible(clean_sym):
                    try:
                        plan = resolve_option_contract(
                            symbol=clean_sym,
                            spot=alert.ltp,
                            direction=alert.direction,
                            underlying_sl=alert.stop_loss,
                            underlying_target=alert.target_level,
                            prefer_options=True,
                            contracts_override=contracts_override,
                        )
                        if plan and plan.contract_symbol:
                            opt_entry = float(getattr(plan, "entry_premium", 0.0) or 0.0)
                            opt_sl = float(getattr(plan, "sl_premium", 0.0) or 0.0)
                            opt_t1 = float(getattr(plan, "t1_premium", 0.0) or 0.0)
                            opt_no_chase = round(opt_entry * 1.05, 1) if opt_entry > 0 else 0.0
                            alert.metrics["underlying_ltp"] = float(alert.ltp or 0.0)
                            if opt_entry > 0 and opt_sl > 0 and opt_t1 > 0:
                                alert.ltp = opt_entry
                                alert.trigger_level = opt_entry
                                alert.stop_loss = opt_sl
                                alert.initial_stop_loss = opt_sl
                                alert.target_level = opt_t1
                            alert.contract_symbol = plan.contract_symbol
                            alert.segment = "NFO"
                            alert.exchange = "NFO"
                            alert.lot_size = plan.lot_size
                            alert.product = "NRML"
                            alert.strike_price = plan.strike
                            alert.option_type = plan.option_type
                            alert.expiry_date = plan.expiry
                            if not alert.actionable_plan:
                                alert.actionable_plan = {}
                            alert.actionable_plan["contract_symbol"] = plan.contract_symbol
                            alert.actionable_plan["lot_size"] = plan.lot_size
                            alert.actionable_plan["product"] = "NRML"
                            alert.actionable_plan["recommended_entry"] = plan.entry_premium
                            alert.actionable_plan["stop_loss"] = f"₹{plan.sl_premium:,.1f}"
                            alert.actionable_plan["invalidation_stop"] = plan.sl_premium
                            alert.actionable_plan["target"] = f"₹{plan.t1_premium:,.1f}"
                            alert.actionable_plan["target_1"] = f"₹{plan.t1_premium:,.1f}"
                            alert.actionable_plan["target_2"] = f"₹{plan.t2_premium:,.1f}"
                            alert.actionable_plan["spot_no_chase_boundary"] = spot_nc
                            alert.actionable_plan["option_no_chase_boundary"] = opt_no_chase
                            alert.actionable_plan["no_chase_boundary"] = opt_no_chase
                            alert.actionable_plan["is_extended"] = is_spot_extended
                            prefix = (
                                "[FNO_SWING][WAIT_PULLBACK]" if is_spot_extended else "[FNO_SWING]"
                            )
                            alert.headline = f"{prefix} {alert.headline} -> {plan.contract_symbol} (Lot: {plan.lot_size})"
                    except Exception as e_opt:
                        logger.debug(
                            f"[AutoAlertEngine] Option resolution note for {clean_sym}: {e_opt}"
                        )

                if self.record_alert(alert):
                    found.append(alert)

            if found:
                logger.info(
                    f"[AutoAlertEngine] Recorded {len(found)} fresh institutional F&O stock swing setups."
                )
        except Exception as e:
            logger.error(f"[AutoAlertEngine] F&O swing scan error: {e}", exc_info=True)

        return found
