"""
engine/pipeline/engine_parts/target_selection.py — Watched universe properties and pure-equity classification helpers.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    INDEX_SCREENER_SCREENER_CAP,
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from datetime import datetime
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineTargetSelectionMixin:
    def _is_candidate_fresh(self, alert: AutoAlert, *, max_age_sec: float = 45.0) -> bool:
        """Return False if a newly scanned candidate aged beyond budget before record_alert()."""
        if getattr(alert, "environment", "") == "TEST" or not getattr(alert, "is_live", True):
            return True
        created_str = str(getattr(alert, "created_at", "") or "").replace(" IST", "").strip()[:19]
        if not created_str:
            return True
        for _fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                created_dt = aae_facade().datetime.strptime(created_str, _fmt).replace(tzinfo=IST)
                age_s = (aae_facade().datetime.now(IST) - created_dt).total_seconds()
                if age_s > max_age_sec:
                    logger.info(
                        f"[AutoAlertEngine] ⏱️ Dropped stale scanned candidate {getattr(alert, 'symbol', '')} "
                        f"({getattr(alert, 'alert_type', '')}): age={age_s:.1f}s > {max_age_sec:.0f}s budget."
                    )
                    return False
                return True
            except ValueError:
                continue
        return True

    def _should_run_detector(self, name: str, cadence_sec: float) -> bool:
        """Determines if a detector is eligible to run based on institutional cadence pacing."""
        from engine.scan_scheduler import should_run_detector

        return should_run_detector(
            self._detector_last_run,
            name,
            cadence_sec,
            lock=getattr(self, "_lock", None),
        )

    @property
    def watched_crypto(self) -> list[str]:
        """Returns liquid 24x7 Crypto pairs for continuous monitoring."""

        return list(getattr(self, "_watched_crypto", []))

    @property
    def watched_commodities(self) -> list[str]:
        """Returns liquid MCX commodity symbols for evening monitoring."""

        return list(getattr(self, "_watched_commodities", []))

    @property
    def watched_currencies(self) -> list[str]:
        """Returns liquid Currency CDS pairs for post-equity monitoring."""

        return list(getattr(self, "_watched_currencies", []))

    @property
    def watched_multibaggers(self) -> list[str]:
        """Returns broad universe of high-growth compounders and multibagger candidates."""

        return list(getattr(self, "_watched_multibaggers", []))

    @property
    def watched_equities(self) -> list[str]:
        """

        Dynamically returns the comprehensive high-liquidity universe to monitor.

        Combines:

          1. Default core bluechips (RELIANCE, TCS, INFY, etc.)

          2. Highest turnover institutional leaders (most_liquid_today, includes ADANIENT)

          3. Unusual volume surge candidates (volume_surges_rvol)

        """

        if getattr(self, "_override_watched_equities", False):
            return list(getattr(self, "_watched_equities", []))
        symbols_internal = list(getattr(self, "_watched_equities", []))
        default_equities = list(getattr(self, "_default_watched_equities", []))
        if symbols_internal and set(symbols_internal) != set(default_equities):
            return symbols_internal
        if hasattr(self, "_prioritized_equities") and self._prioritized_equities:
            return list(self._prioritized_equities)
        if aae_facade().get_discovery_policy().index_screener_desk:
            return aae_facade().get_screener_desk_equities(
                cap=INDEX_SCREENER_SCREENER_CAP,
                include_constituents=True,
                non_blocking=True,
            )
        symbols = list(symbols_internal)
        try:
            from analysis.universe import THEMATIC_PRESETS

            # 1. Complete liquid NSE F&O Universe (single-stock equities, excluding indices)
            index_exclusions = aae_facade()._INDEX_SYMS_SET | {"NIFTYNXT50", "NIFTYFPI"}
            fno_all = THEMATIC_PRESETS.get("fno_universe", {}).get("symbols", [])
            watched_idx = getattr(self, "_watched_indices", [])
            for s in fno_all:
                if s not in symbols and s not in watched_idx and s not in index_exclusions:
                    symbols.append(s)
            most_liquid = THEMATIC_PRESETS.get("most_liquid_today", {}).get("symbols", [])
            vol_surges = THEMATIC_PRESETS.get("volume_surges_rvol", {}).get("symbols", [])
            for s in most_liquid + vol_surges:
                if (
                    s not in symbols
                    and s not in self._watched_indices
                    and s not in index_exclusions
                ):
                    symbols.append(s)

            # High-turnover liquid F&O leaders across key sectors

            fno_leaders = [
                "COALINDIA",
                "HAL",
                "BEL",
                "TRENT",
                "VEDL",
                "HINDALCO",
                "TATASTEEL",
                "JINDALSTEL",
                "PFC",
                "RECLTD",
                "CANBK",
                "BANKBARODA",
                "PNB",
                "CHOLAFIN",
                "SHRIRAMFIN",
                "MUTHOOTFIN",
                "DIXON",
                "POLYCAB",
                "PERSISTENT",
                "COFORGE",
                "FEDERALBNK",
                "IDFCFIRSTB",
                "AUBANK",
                "ASHOKLEY",
                "HEROMOTOCO",
                "ADANIENT",
                "ADANIPORTS",
                "JSWSTEEL",
                "POWERGRID",
            ]

            for s in fno_leaders:
                if s not in symbols:
                    symbols.append(s)

            # 4. Live institutional turnover hydration: Fyers Screener v3 TX_AUX first, active_stocks fallback

            try:
                now_mono = aae_facade().time.monotonic()

                if not hasattr(self, "_active_stocks_cache") or (
                    now_mono - getattr(self, "_active_stocks_ts", 0.0) > 600.0
                ):
                    self._active_stocks_cache = []

                    self._active_stocks_ts = now_mono

                    liq_syms: list[str] = []
                    try:
                        from market.fyers_screener_funnel import get_fyers_focus_targets

                        liq_syms = get_fyers_focus_targets(
                            "liquid_leaders", top_n=35, non_blocking=True
                        )
                    except Exception as e_liq:
                        logger.debug(
                            f"[AutoAlertEngine] Fyers focus liquid_leaders skipped: {e_liq}"
                        )

                    if liq_syms:
                        self._active_stocks_cache = [
                            s for s in liq_syms if s not in self._watched_indices
                        ]
                    else:
                        from market.active_stocks import get_most_active

                        active = get_most_active(by="value", limit=30)

                        if active:
                            self._active_stocks_cache = [
                                item.symbol
                                for item in active
                                if item.symbol
                                and item.symbol not in self._watched_indices
                                and not item.symbol.startswith("NIFTY")
                            ]

                for s in getattr(self, "_active_stocks_cache", []):
                    if s not in symbols:
                        symbols.append(s)

            except Exception as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

        except Exception as e_suppressed:
            logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

        return symbols

    @watched_equities.setter
    def watched_equities(self, val: list[str]) -> None:

        self._watched_equities = list(val)

        self._override_watched_equities = True

    @staticmethod
    def _pick_df(mapping: Optional[dict[str, Any]], *keys: str) -> Any:
        """Safely retrieve first non-None DataFrame from mapping without triggering pandas truthiness."""
        if not isinstance(mapping, dict):
            return None
        for key in keys:
            df_cand = mapping.get(key)
            if df_cand is not None:
                return df_cand
        return None

    @staticmethod
    def _clean_sym(raw_sym: str) -> str:

        from engine.alert_identity import canonical_alert_symbol

        return canonical_alert_symbol(raw_sym)

    @staticmethod
    def _alert_date(al: AutoAlert) -> Optional[datetime.date]:

        ts = (al.created_at or al.triggered_at or "").replace(" IST", "").strip()[:10]

        if ts:
            try:
                return aae_facade().datetime.strptime(ts, "%Y-%m-%d").date()

            except ValueError as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

        return None

    @staticmethod
    def _alert_age_seconds(al: AutoAlert, ref_time_epoch: Optional[float] = None) -> float:

        if ref_time_epoch is None:
            ref_time_epoch = aae_facade().datetime.now(IST).timestamp()

        ts_str = al.created_at or al.triggered_at or ""

        if not ts_str:
            return 999999.0

        try:
            clean_ts = ts_str.replace(" IST", "").strip()

            dt_val = aae_facade().datetime.fromisoformat(clean_ts)

            if dt_val.tzinfo is None:
                dt_val = dt_val.replace(tzinfo=IST)

            return max(0.0, ref_time_epoch - dt_val.timestamp())

        except Exception:
            return 999999.0

    @classmethod
    def _is_same_session(
        cls,
        al: AutoAlert,
        alert_dt_date: Optional[datetime.date],
        max_age_seconds: float = 12 * 3600,
    ) -> bool:

        al_date = cls._alert_date(al)

        if al_date is None or alert_dt_date is None or al_date == alert_dt_date:
            return True

        return cls._alert_age_seconds(al) < max_age_seconds

    def is_pure_equity(self, alert: AutoAlert) -> bool:
        """

        Determines if an alert represents pure cash equity (non-derivative, non-index, non-commodity).

        """

        if not alert:
            return False

        from engine.alert_preferences import classify_alert_segment

        seg = classify_alert_segment(alert)

        if seg != "EQUITY":
            return False

        # Derivatives / options / futures checks

        if (
            getattr(alert, "contract_symbol", None)
            or getattr(alert, "strike", None)
            or getattr(alert, "option_type", None)
            or getattr(alert, "derivative_type", "") in ("OPT", "FUT")
        ):
            c_sym = str(getattr(alert, "contract_symbol", "") or "").upper()

            if any(k in c_sym for k in ("CE", "PE", "FUT")):
                return False

            if getattr(alert, "strike", None) or getattr(alert, "option_type", None):
                return False

        # Index check

        clean_target = self._clean_sym(alert.symbol)

        if clean_target in self._watched_indices or clean_target in aae_facade()._INDEX_SYMS_SET:
            return False

        if any(
            idx in (getattr(alert, "contract_symbol", "") or alert.symbol).upper()
            for idx in ("NIFTY", "BANKNIFTY", "MIDCP", "SENSEX", "FINNIFTY", "BANKEX")
        ):
            return False

        # Commodity / Crypto / Currency checks

        exch = str(getattr(alert, "exchange", "NSE") or "NSE").upper()

        if exch in ("MCX", "CRYPTO", "BINANCE", "DERIBIT", "CDS"):
            return False

        if alert.symbol.endswith("USDT") or clean_target in (
            "CRUDEOIL",
            "CRUDEOILM",
            "NATURALGAS",
            "NATGASMINI",
            "GOLD",
            "GOLDM",
            "SILVER",
            "SILVERM",
            "COPPER",
            "ZINC",
            "ALUMINIUM",
        ):
            return False

        return True

    def fits_pure_equity_setup(self, alert: AutoAlert) -> bool:
        """

        Evaluates whether a pure cash equity alert represents a valid, coherent trade setup

        with proper technical geometry (entry, stop-loss, target, risk:reward >= 1.4, within risk bounds).

        Such setups MUST NOT be throttled or suppressed by pacing governors.

        """

        if not self.is_pure_equity(alert):
            return False

        if getattr(alert, "is_invalidated", False):
            return False

        if getattr(alert, "stage", "") in ("INVALIDATED", "EXPIRED", "SCRATCHED"):
            return False

        ltp = float(getattr(alert, "ltp", 0.0) or 0.0)

        sl = float(getattr(alert, "stop_loss", 0.0) or 0.0)

        t1 = float(getattr(alert, "target_level", 0.0) or 0.0)

        direction = str(getattr(alert, "direction", "BULLISH") or "BULLISH").upper()

        entry = float(
            getattr(alert, "trigger_level", None)
            or getattr(alert, "entry_price", None)
            or ltp
            or 0.0
        )

        if ltp <= 0 or sl <= 0 or t1 <= 0 or entry <= 0:
            return False

        # Directional level geometry check

        if direction in ("BULLISH", "LONG", "BUY"):
            if not (sl < entry < t1):
                return False

            risk_pts = entry - sl

            reward_pts = t1 - entry

        elif direction in ("BEARISH", "SHORT", "SELL"):
            if not (t1 < entry < sl):
                return False

            risk_pts = sl - entry

            reward_pts = entry - t1

        else:
            return False

        if risk_pts <= 0:
            return False

        # Risk-to-Reward ratio check (institutional floor >= 1.4, or staged with T2 >= 1.4)

        rr_ratio = reward_pts / risk_pts

        if rr_ratio < 1.4:
            # Check T2 in actionable_plan or metrics if available

            t2_val = None

            plan = getattr(alert, "actionable_plan", {}) or {}

            if isinstance(plan, dict):
                raw_t2 = plan.get("target_2") or (plan.get("trade_plan") or {}).get("target_2")

                if raw_t2:
                    try:
                        clean_t2 = float(re.sub(r"[^\d.]", "", str(raw_t2)))

                        t2_val = clean_t2

                    except (ValueError, TypeError) as e:
                        logger.debug(f"[AutoAlertEngine] Plan target_2 parsing suppressed: {e}")

            if t2_val is None:
                metrics = getattr(alert, "metrics", {}) or {}

                if isinstance(metrics, dict) and metrics.get("target_2"):
                    try:
                        t2_val = float(metrics["target_2"])

                    except (ValueError, TypeError) as e:
                        logger.debug(f"[AutoAlertEngine] Metrics target_2 parsing suppressed: {e}")

            if t2_val is not None:
                t2_reward = (
                    (t2_val - entry)
                    if direction in ("BULLISH", "LONG", "BUY")
                    else (entry - t2_val)
                )

                if t2_reward > 0 and (t2_reward / risk_pts) >= 1.4 and rr_ratio >= 1.0:
                    rr_ratio = t2_reward / risk_pts

        if rr_ratio < 1.4:
            return False

        # Stop-loss risk bounds check (between 0.1% and 15.0%)

        risk_pct = (risk_pts / entry) * 100.0

        if risk_pct < 0.10 or risk_pct > 15.0:
            return False

        # Conviction floor

        conf = getattr(alert, "confidence", 0) or 0

        if conf < 60:
            return False

        return True
