"""
engine/alert_preferences.py
───────────────────────────
Institutional Alert Routing & Preferences Management.

Controls which market segments (FNO, EQUITY, COMMODITY, CURRENCY) are permitted
across delivery channels (UI Live Feed, Telegram Push, Desktop/Audio Chimes)
and background scanning engines.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Optional

from config.paths import app_data_path
from config.taxonomy import (  # noqa: F401
    ALLOWED_FNO_INDEX_TELEGRAM_SYMBOLS,
    CANONICAL_SEGMENTS,
    CANONICAL_VEHICLES,
    CDS_CURRENCY_SYMBOLS,
    DEFAULT_TELEGRAM_CHAT_IDS,
    INDEX_SYMBOLS,
    MCX_COMMODITY_SYMBOLS,
    SEGMENT_ALIASES,
    VEHICLE_ALIASES,
    classify_alert_segment,
    classify_execution_vehicle,
    classify_instrument_profile,
    is_crypto_alert,
    is_fno_index_channel_allowed,
    normalize_segment_list,
    normalize_vehicle_list,
)
from engine.alert_preferences_schema import AlertPreferences, ChannelPreferences  # noqa: F401

logger = logging.getLogger("chanakya.alert_preferences")


class AlertPreferencesManager:
    """Thread-safe persistent alert preferences manager."""

    _instance: Optional[AlertPreferencesManager] = None
    _lock = threading.RLock()

    def __new__(cls) -> AlertPreferencesManager:
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self) -> None:
        if getattr(self, "_initialized", False):
            return
        self._initialized = True
        self._pref_file: Path = app_data_path("alert_preferences.json")
        self._preferences: AlertPreferences = AlertPreferences()
        self._load()

    def _load(self) -> None:
        """Loads preferences from disk, or initializes defaults."""
        with self._lock:
            try:
                if self._pref_file.exists():
                    text = self._pref_file.read_text(encoding="utf-8")
                    data = json.loads(text)
                    if isinstance(data, dict):
                        self._preferences = AlertPreferences.from_dict(data)
                        if self._preferences.telegram.min_confidence > 85:
                            self._preferences.telegram.min_confidence = 85
                        return
            except Exception as e:
                logger.warning(f"Error loading alert preferences from {self._pref_file}: {e}")
            self._preferences = AlertPreferences()

    def _save(self) -> None:
        """Persists current preferences to disk safely."""
        with self._lock:
            try:
                self._pref_file.parent.mkdir(parents=True, exist_ok=True)
                tmp_file = self._pref_file.with_suffix(".tmp")
                tmp_file.write_text(
                    json.dumps(self._preferences.to_dict(), indent=2),
                    encoding="utf-8",
                )
                tmp_file.replace(self._pref_file)
            except Exception as e:
                logger.error(f"Failed to persist alert preferences to {self._pref_file}: {e}")

    @property
    def telegram(self) -> ChannelPreferences:
        return self._preferences.telegram

    @property
    def ui(self) -> ChannelPreferences:
        return self._preferences.ui

    @property
    def desktop(self) -> ChannelPreferences:
        return self._preferences.desktop

    @property
    def sound(self) -> ChannelPreferences:
        return self._preferences.sound

    def get_preferences(self) -> dict[str, Any]:
        """Returns current alert preferences as a serializable dict."""
        with self._lock:
            return self._preferences.to_dict()

    def update_preferences(self, data: dict[str, Any]) -> dict[str, Any]:
        """
        Updates preferences from a partial or full dictionary and persists them.
        Accepts:
          - allowed_segments: list of segment strings (e.g. ['FNO', 'EQUITY'] or ['ALL'])
          - telegram: dict of channel settings or list of segments
          - ui: dict of channel settings or list of segments
          - desktop: dict of channel settings
          - sound: dict of channel settings
          - pause_disabled_scanners: bool
        """
        with self._lock:
            # 1. Master allowed segments
            if "allowed_segments" in data:
                self._preferences.allowed_segments = normalize_segment_list(
                    data["allowed_segments"]
                )

            # 2. Channel updates
            for ch_name in ("telegram", "ui", "desktop", "sound"):
                if ch_name in data:
                    ch_val = data[ch_name]
                    target_ch: ChannelPreferences = getattr(self._preferences, ch_name)
                    if isinstance(ch_val, dict):
                        if "enabled" in ch_val:
                            target_ch.enabled = bool(ch_val["enabled"])
                        if "allowed_segments" in ch_val:
                            target_ch.allowed_segments = normalize_segment_list(
                                ch_val["allowed_segments"]
                            )
                        if "allowed_vehicles" in ch_val:
                            target_ch.allowed_vehicles = normalize_vehicle_list(
                                ch_val["allowed_vehicles"]
                            )
                        if "min_confidence" in ch_val:
                            target_ch.min_confidence = int(ch_val["min_confidence"])
                        if "allow_early_warnings" in ch_val:
                            target_ch.allow_early_warnings = bool(ch_val["allow_early_warnings"])
                        if "allow_milestones" in ch_val:
                            target_ch.allow_milestones = bool(ch_val["allow_milestones"])
                    elif isinstance(ch_val, (list, str)):
                        target_ch.allowed_segments = normalize_segment_list(ch_val)

            if "pause_disabled_scanners" in data:
                self._preferences.pause_disabled_scanners = bool(data["pause_disabled_scanners"])

            if "fno_chat_id" in data:
                val = data["fno_chat_id"]
                self._preferences.fno_chat_id = str(val).strip() if val else None

            if "fno_index_chat_id" in data:
                val = data["fno_index_chat_id"]
                self._preferences.fno_index_chat_id = str(val).strip() if val else None

            if "free_index_chat_id" in data:
                val = data["free_index_chat_id"]
                self._preferences.free_index_chat_id = str(val).strip() if val else None

            if "free_index_enabled" in data:
                self._preferences.free_index_enabled = bool(data["free_index_enabled"])

            if "mcx_chat_id" in data:
                val = data["mcx_chat_id"]
                self._preferences.mcx_chat_id = str(val).strip() if val else None

            if "currency_chat_id" in data:
                val = data["currency_chat_id"]
                self._preferences.currency_chat_id = str(val).strip() if val else None

            if "equity_chat_id" in data:
                val = data["equity_chat_id"]
                self._preferences.equity_chat_id = str(val).strip() if val else None

            self._save()
            return self._preferences.to_dict()

    def get_free_index_chat_id(self) -> Optional[str]:
        """Returns target chat ID for Free Index Channel (-1004298387260)."""
        with self._lock:
            env_id = os.environ.get("TELEGRAM_FREE_INDEX_CHAT_ID", "").strip()
            if env_id:
                return env_id
            if self._preferences.free_index_chat_id:
                return self._preferences.free_index_chat_id
            if os.environ.get("CHANAKYA_TESTING") != "1":
                return "-1004298387260"
            return None

    def is_free_index_enabled(self) -> bool:
        """Returns True if Free Index Channel routing is enabled."""
        with self._lock:
            env_flag = os.environ.get("TELEGRAM_FREE_INDEX_ENABLED", "").strip().lower()
            if env_flag in ("0", "false", "no"):
                return False
            if env_flag in ("1", "true", "yes"):
                return True
            return bool(self._preferences.free_index_enabled)

    def set_allowed_segments(
        self,
        segments: list[str] | str,
        channel: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        Convenience method to set allowed segments for a specific channel or globally.
        If channel is None, updates master + mirrors to telegram and ui.
        """
        valid_segs = normalize_segment_list(segments)

        if channel:
            ch_clean = channel.lower().strip()
            return self.update_preferences({ch_clean: {"allowed_segments": valid_segs}})

        return self.update_preferences(
            {
                "allowed_segments": valid_segs,
                "telegram": {"allowed_segments": valid_segs},
                "ui": {"allowed_segments": valid_segs},
                "desktop": {"allowed_segments": valid_segs},
                "sound": {"allowed_segments": valid_segs},
            }
        )

    def is_fno_index_symbol_allowed(self, symbol: str) -> bool:
        """Returns True if the symbol is permitted on the F&O Index Telegram channel."""
        with self._lock:
            return self._preferences.is_fno_index_symbol_allowed(symbol)

    def is_segment_allowed(self, segment: str, channel: str = "ui") -> bool:
        """Checks whether a specific segment is allowed for a given channel."""
        with self._lock:
            seg_upper = (segment or "").upper()
            if channel == "telegram":
                return self._preferences.telegram.is_segment_allowed(seg_upper)
            elif channel == "desktop":
                return self._preferences.desktop.is_segment_allowed(seg_upper)
            elif channel == "sound":
                return self._preferences.sound.is_segment_allowed(seg_upper)
            # Default UI channel
            return self._preferences.ui.is_segment_allowed(seg_upper)

    def explain_alert_allowed(self, alert: Any, channel: str = "ui") -> tuple[bool, str]:
        """
        Evaluates whether an alert is permitted to be dispatched/displayed on a given channel.
        Returns (is_allowed: bool, explanation: str).
        """
        with self._lock:
            seg = classify_alert_segment(alert)
            ch_pref = getattr(self._preferences, channel, self._preferences.ui)

            if not ch_pref.enabled:
                return False, f"Channel '{channel}' is disabled in preferences"

            # F&O Index Telegram Whitelist:
            # Telegram FNO_INDEX channel is strictly restricted to Nifty, Banknifty, Midcp, and Sensex.
            # Other indices (FINNIFTY, BANKEX, NIFTYNXT50, sectoral indices) are suppressed from Telegram.
            if channel == "telegram" and seg == "FNO_INDEX":
                sym = (
                    alert.get("symbol") if isinstance(alert, dict) else getattr(alert, "symbol", "")
                )
                if not self.is_fno_index_symbol_allowed(sym):
                    return False, f"Symbol '{sym}' not in Telegram F&O Index whitelist"

            if not ch_pref.is_segment_allowed(seg):
                # Hedging Exemption on FNO_INDEX:
                # If directional FNO_INDEX is disabled, allow index alerts ONLY if explicitly
                # flagged as a hedging signal (portfolio hedge, delta neutral hedge, beta hedge).
                if seg == "FNO_INDEX":
                    is_hedge = False
                    if isinstance(alert, dict):
                        is_hedge = bool(
                            alert.get("is_hedge")
                            or alert.get("purpose") == "HEDGE"
                            or (alert.get("actionable_plan") or {}).get("is_hedge")
                            or (alert.get("metrics") or {}).get("is_hedge")
                        )
                    else:
                        is_hedge = bool(
                            getattr(alert, "is_hedge", False)
                            or getattr(alert, "purpose", "") == "HEDGE"
                            or (getattr(alert, "actionable_plan", {}) or {}).get("is_hedge")
                            or (getattr(alert, "metrics", {}) or {}).get("is_hedge")
                        )
                    if not is_hedge:
                        return (
                            False,
                            f"Segment '{seg}' is disabled for {channel} (non-hedging signal)",
                        )
                else:
                    return False, f"Segment '{seg}' is disabled for {channel}"

            # Strict Zero-Futures Invariant Gate:
            # Prohibit any directional futures signals across all segments (index, stocks, commodities).
            # User mandate: strictly naked options or hedged spreads only; no futures signals in UI or Telegram.
            contract_val = (
                str(alert.get("contract_symbol") or alert.get("contract") or "").upper()
                if isinstance(alert, dict)
                else str(
                    getattr(alert, "contract_symbol", "") or getattr(alert, "contract", "") or ""
                ).upper()
            )
            deriv_val = (
                str(alert.get("derivative_type") or "").upper()
                if isinstance(alert, dict)
                else str(getattr(alert, "derivative_type", "") or "").upper()
            )
            act_val = (
                str(alert.get("action") or "").upper()
                if isinstance(alert, dict)
                else str(getattr(alert, "action", "") or "").upper()
            )
            alt_val = (
                str(alert.get("alert_type") or "").upper()
                if isinstance(alert, dict)
                else str(getattr(alert, "alert_type", "") or "").upper()
            )
            pref_veh = (
                str(
                    (alert.get("actionable_plan") or {}).get("preferred_vehicle")
                    or alert.get("preferred_vehicle")
                    or ""
                ).upper()
                if isinstance(alert, dict)
                else str(
                    (getattr(alert, "actionable_plan", {}) or {}).get("preferred_vehicle")
                    or getattr(alert, "preferred_vehicle", "")
                    or ""
                ).upper()
            )
            is_hedge_flag = bool(
                (
                    alert.get("is_hedge")
                    or alert.get("purpose") == "HEDGE"
                    or (alert.get("actionable_plan") or {}).get("is_hedge")
                    or (alert.get("metrics") or {}).get("is_hedge")
                )
                if isinstance(alert, dict)
                else (
                    getattr(alert, "is_hedge", False)
                    or getattr(alert, "purpose", "") == "HEDGE"
                    or (getattr(alert, "actionable_plan", {}) or {}).get("is_hedge")
                    or (getattr(alert, "metrics", {}) or {}).get("is_hedge")
                )
            )

            is_future_signal = bool(
                "FUT" in contract_val
                or deriv_val == "FUT"
                or pref_veh == "FUTURES"
                or alt_val in ("INDEX_FUTURES", "FUTURES", "STOCK_FUTURES")
                or act_val in ("BUY_FUTURES", "SELL_SHORT_FUTURES", "BUY FUT", "SHORT FUT")
            )
            if is_future_signal and not is_hedge_flag:
                logger.info(
                    f"[AlertPreferences] Suppressed futures signal for {contract_val or deriv_val or alt_val}: "
                    f"User mandate enforces naked options or hedged spreads only."
                )
                return (
                    False,
                    "Futures signals prohibited; user mandate enforces naked options or hedging only",
                )

            veh = classify_execution_vehicle(alert)
            if not ch_pref.is_vehicle_allowed(veh):
                return False, f"Execution vehicle '{veh}' is disabled for {channel}"

            # Extract confidence and stage
            if isinstance(alert, dict):
                conf = int(alert.get("confidence") or alert.get("conviction_score") or 75)
                stage = str(alert.get("stage") or "").upper()
                is_invalidated = bool(alert.get("is_invalidated") or stage == "INVALIDATED")
                target_status = str(alert.get("target_status") or "").upper()
            else:
                conf = int(
                    getattr(alert, "confidence", 75) or getattr(alert, "conviction_score", 75) or 75
                )
                stage = str(getattr(alert, "stage", "") or "").upper()
                is_invalidated = bool(
                    getattr(alert, "is_invalidated", False) or stage == "INVALIDATED"
                )
                target_status = str(getattr(alert, "target_status", "") or "").upper()

            is_milestone = (
                is_invalidated
                or stage
                in (
                    "T0_5_ACHIEVED",
                    "DE_RISK_0_5R",
                    "TARGET_0_5",
                    "T0.5_ACHIEVED",
                    "SCALE_1_ACHIEVED",
                    "T1_ACHIEVED",
                    "T2_ACHIEVED",
                    "TARGET_ACHIEVED",
                    "TRAILING_UPDATE",
                    "INVALIDATED",
                    "IN_FLIGHT_WARNING",
                    "BREAKEVEN_EXIT",
                    "PROFIT_SECURED",
                    "RUNNER_EXIT",
                    "TIME_STOP_EXIT",
                )
                or "T0_5" in target_status
                or "T0.5" in target_status
                or "DE_RISK" in target_status
                or "T1" in target_status
                or "T2" in target_status
                or ("TARGET" in target_status and "PENDING" not in target_status)
                or "FINAL" in target_status
            )

            # Milestones check
            if is_milestone:
                if not ch_pref.allow_milestones:
                    return False, "Milestone updates disabled in preferences"
                # Zero-Ghost Lifecycle Invariant: Suppress downstream milestones on Telegram
                # if the original trade signal was never dispatched to Telegram!
                if channel == "telegram":
                    tg_disp = (
                        alert.get("telegram_dispatched", False)
                        if isinstance(alert, dict)
                        else getattr(alert, "telegram_dispatched", False)
                    )
                    if not tg_disp:
                        return (
                            False,
                            "Zero-Ghost invariant: initial trade setup was not dispatched to Telegram",
                        )
                return True, "Allowed milestone"

            # Early warning / Primed / Stalk check — threshold mirrors _dispatch() gate:
            # 82% for high-conviction positional, structural, and crypto types, 90% for all others.
            if stage in ("EARLY_WARNING", "PRIMED", "STALK") and not ch_pref.allow_early_warnings:
                if isinstance(alert, dict):
                    alt_type = str(alert.get("alert_type") or "").upper()
                else:
                    alt_type = str(getattr(alert, "alert_type", "") or "").upper()
                _early_warn_whitelisted_types = (
                    "PRE_INFLECTION_DRYUP",
                    "PRECURSOR_RADAR",
                    "ASYMMETRIC_OPPORTUNITY",
                    "OPTIONS_MOMENTUM",
                    "GAMMA_BLAST",
                    "COMMODITY_MOMENTUM",
                    "CURRENCY_BREAKOUT",
                    "SMC_ORDERBLOCK_RETEST",
                    "SQUEEZE_BREAKOUT",
                    "SQUEEZE_BREAKDOWN",
                    "BREAKOUT_RETEST",
                    "LIQUIDITY_INVERSION",
                    "TURTLE_SOUP",
                    "CHART_DOUBLE_BOTTOM",
                    "CHART_DOUBLE_TOP",
                    "CHART_BULL_FLAG",
                    # Crypto early-warning types (funding squeeze build-up,
                    # Deribit max pain gravity pull, SMC OB approach)
                    "CRYPTO_SQUEEZE",
                    "CRYPTO_MOMENTUM",
                    "CRYPTO_VOLATILITY",
                )
                if alt_type in _early_warn_whitelisted_types:
                    # Special class: 82% bar. If passed, allow — do NOT re-block with general min_confidence.
                    if conf < 82:
                        return (
                            False,
                            f"Early warning confidence {conf}% below required 82% threshold",
                        )
                    return True, "Allowed whitelisted early warning"
                else:
                    # General early-warning: require 90%
                    if conf < 90:
                        return (
                            False,
                            f"Early warning confidence {conf}% below required 90% threshold",
                        )

            # General confidence threshold (applies to IGNITED, IN_FLIGHT, etc. — not whitelisted EARLY_WARNING)
            if isinstance(alert, dict):
                alt_type = str(alert.get("alert_type") or "").upper()
            else:
                alt_type = str(getattr(alert, "alert_type", "") or "").upper()

            effective_min_conf = ch_pref.min_confidence
            _quant_models_80 = (
                "PRE_INFLECTION_DRYUP",
                "STAGE_1_TO_2_EXPANSION",
                "RRG_SECTOR_ROTATION",
                "SMC_SPRING_SWEEP",
                "SQUEEZE_BREAKOUT",
                "SQUEEZE_BREAKDOWN",
                "TTM_SQUEEZE_EXPLOSION",
                "GAMMA_BLAST",
                "OPTIONS_MOMENTUM",
                "MULTIBAGGER",
                "COMMODITY_MOMENTUM",
                "CURRENCY_BREAKOUT",
            )
            _calibrated_bar_types = (
                "PRE_INFLECTION_DRYUP",
                "PRECURSOR_RADAR",
                "ASYMMETRIC_OPPORTUNITY",
                "CRYPTO_SQUEEZE",
                "CRYPTO_MOMENTUM",
                "CRYPTO_VOLATILITY",
                "CRYPTO_BREAKOUT",
            ) + _quant_models_80

            pref_min = ch_pref.min_confidence
            if pref_min > 85:
                effective_min_conf = pref_min
            elif alt_type in _quant_models_80:
                effective_min_conf = min(pref_min, 80)
            elif alt_type in _calibrated_bar_types or seg in ("COMMODITY", "CURRENCY", "CRYPTO"):
                effective_min_conf = min(pref_min, 82)

            if channel == "telegram" and os.environ.get("TELEGRAM_MIN_CONFIDENCE"):
                try:
                    effective_min_conf = min(
                        effective_min_conf, int(os.environ["TELEGRAM_MIN_CONFIDENCE"])
                    )
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_preferences] Non-fatal exception suppressed: {e_suppressed}"
                    )

            if conf < effective_min_conf:
                return False, f"Confidence {conf}% below {channel} threshold {effective_min_conf}%"

            if channel == "telegram":
                try:
                    from engine.confidence_calibrator import (
                        evaluate_telegram_confidence_calibration,
                    )

                    cal_ok, _cal_rep, cal_reason = evaluate_telegram_confidence_calibration(
                        alert, effective_min_conf, is_lifecycle_update=False
                    )
                    if not cal_ok:
                        return False, cal_reason
                except Exception as e_cal:
                    logger.debug(
                        f"[engine.alert_preferences] Confidence calibration check skipped: {e_cal}"
                    )

            return True, "Allowed"

    def is_alert_allowed(self, alert: Any, channel: str = "ui") -> bool:
        """
        Evaluates whether an alert is permitted to be dispatched/displayed on a given channel.
        Checks segment membership, confidence threshold, and lifecycle stage rules.
        """
        allowed, _ = self.explain_alert_allowed(alert, channel=channel)
        return allowed

    def is_segment_globally_disabled(self, segment: str) -> bool:
        """
        Returns True if a segment is disabled across ALL channels (UI, Telegram, Desktop).
        Used by the background scanner to skip polling loops entirely if configured.
        """
        with self._lock:
            if not self._preferences.pause_disabled_scanners:
                return False
            seg_upper = (segment or "").upper().strip()
            canonical_targets = SEGMENT_ALIASES.get(seg_upper, [seg_upper])
            for target in canonical_targets:
                ui_ok = self._preferences.ui.is_segment_allowed(target)
                tg_ok = self._preferences.telegram.is_segment_allowed(target)
                desk_ok = self._preferences.desktop.is_segment_allowed(target)
                if ui_ok or tg_ok or desk_ok:
                    return False
            return True

    def get_telegram_chat_id(self, segment: str = "EQUITY") -> Optional[str]:
        """Returns the target Telegram chat ID for a given segment."""
        with self._lock:
            return self._preferences.get_telegram_chat_id(segment)


# Module-level singleton
alert_preferences = AlertPreferencesManager()


def get_alert_preferences_manager() -> AlertPreferencesManager:
    """Returns the global AlertPreferencesManager singleton."""
    return alert_preferences
