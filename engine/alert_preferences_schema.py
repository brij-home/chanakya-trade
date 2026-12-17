"""
engine/alert_preferences_schema.py
──────────────────────────────────
Typed routing preference dataclasses (`ChannelPreferences`, `AlertPreferences`)
separated from `AlertPreferencesManager` persistence/runtime logic to keep modules < 800 lines.
"""

from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from config.taxonomy import (
    CANONICAL_SEGMENTS,
    CANONICAL_VEHICLES,
    DEFAULT_TELEGRAM_CHAT_IDS,
    SEGMENT_ALIASES,
    VEHICLE_ALIASES,
    is_fno_index_channel_allowed,
    normalize_segment_list,
    normalize_vehicle_list,
)


@dataclass
class ChannelPreferences:
    """Channel-specific alert delivery preferences."""

    enabled: bool = True
    allowed_segments: list[str] = field(default_factory=lambda: list(CANONICAL_SEGMENTS))
    allowed_vehicles: list[str] = field(default_factory=lambda: list(CANONICAL_VEHICLES))
    min_confidence: int = 80
    allow_early_warnings: bool = False
    allow_milestones: bool = True
    allow_intermediate_trails: bool = False

    def is_vehicle_allowed(self, vehicle: str) -> bool:
        if not self.enabled:
            return False
        v_upper = (vehicle or "").upper().strip()
        if not v_upper:
            return True
        allowed_upper = [v.upper() for v in self.allowed_vehicles]
        if not allowed_upper or "ALL" in allowed_upper:
            return True
        if v_upper in allowed_upper:
            return True
        expanded = VEHICLE_ALIASES.get(v_upper, [v_upper])
        return any(ev in allowed_upper for ev in expanded)

    def is_segment_allowed(self, segment: str) -> bool:
        if not self.enabled:
            return False
        seg_upper = (segment or "").upper().strip()
        allowed_upper = [s.upper() for s in self.allowed_segments]
        if "ALL" in allowed_upper:
            return True

        if seg_upper in allowed_upper:
            return True

        # Check aliases expansion (e.g. MCX -> COMMODITY, CDS -> CURRENCY)
        target_segs = SEGMENT_ALIASES.get(seg_upper, [seg_upper])
        for ts in target_segs:
            if ts in allowed_upper:
                return True

        if seg_upper == "FNO_INDEX":
            return "FNO_INDEX" in allowed_upper or "FNO" in allowed_upper
        elif seg_upper == "FNO_STOCK":
            return "FNO_STOCK" in allowed_upper or "FNO" in allowed_upper
        elif seg_upper == "FNO":
            return any(s in allowed_upper for s in ("FNO", "FNO_INDEX", "FNO_STOCK"))
        return False


@dataclass
class AlertPreferences:
    """Institutional alert routing and delivery matrix."""

    allowed_segments: list[str] = field(default_factory=lambda: list(CANONICAL_SEGMENTS))
    telegram: ChannelPreferences = field(default_factory=ChannelPreferences)
    ui: ChannelPreferences = field(default_factory=ChannelPreferences)
    desktop: ChannelPreferences = field(default_factory=ChannelPreferences)
    sound: ChannelPreferences = field(default_factory=lambda: ChannelPreferences(enabled=False))
    pause_disabled_scanners: bool = True

    fno_chat_id: Optional[str] = None
    fno_index_chat_id: Optional[str] = None
    mcx_chat_id: Optional[str] = None
    currency_chat_id: Optional[str] = None
    equity_chat_id: Optional[str] = None
    crypto_chat_id: Optional[str] = DEFAULT_TELEGRAM_CHAT_IDS["CRYPTO"]
    free_index_chat_id: Optional[str] = DEFAULT_TELEGRAM_CHAT_IDS["FREE_INDEX"]
    free_index_enabled: bool = True

    fno_index_allowed_symbols: list[str] = field(
        default_factory=lambda: ["NIFTY", "BANKNIFTY", "MIDCPNIFTY", "SENSEX"]
    )

    def is_fno_index_symbol_allowed(self, symbol: str) -> bool:
        """Returns True if the symbol is permitted on the F&O Index Telegram channel."""
        env_allowed = os.environ.get("TELEGRAM_FNO_INDEX_ALLOWED_SYMBOLS")
        if env_allowed:
            custom_allowed = [s.strip().upper() for s in env_allowed.split(",") if s.strip()]
            clean = re.sub(r"[^A-Za-z0-9]", "", str(symbol)).upper()
            return any(clean.startswith(c) or clean == c for c in custom_allowed)
        if self.fno_index_allowed_symbols:
            clean = re.sub(r"[^A-Za-z0-9]", "", str(symbol)).upper()
            return any(
                clean.startswith(re.sub(r"[^A-Za-z0-9]", "", str(c)).upper())
                or clean == re.sub(r"[^A-Za-z0-9]", "", str(c)).upper()
                for c in self.fno_index_allowed_symbols
            )
        return is_fno_index_channel_allowed(symbol)

    def get_telegram_chat_id(self, segment: str = "EQUITY") -> Optional[str]:
        """Returns the target Telegram chat/group ID for a given segment."""
        seg = (segment or "").upper()
        if seg in ("CRYPTO", "BITCOIN", "BINANCE"):
            return (
                self.crypto_chat_id
                or os.environ.get("TELEGRAM_CRYPTO_CHAT_ID", "").strip()
                or DEFAULT_TELEGRAM_CHAT_IDS["CRYPTO"]
            )
        if seg in ("FREE_INDEX", "FREE_INDEX_SIGNALS", "FREE_FNO_INDEX"):
            return (
                self.free_index_chat_id
                or os.environ.get("TELEGRAM_FREE_INDEX_CHAT_ID", "").strip()
                or DEFAULT_TELEGRAM_CHAT_IDS["FREE_INDEX"]
            )
        if seg in ("FNO_INDEX", "INDEX_FNO", "FNO_INDICES", "FNO_INDEXES"):
            return (
                self.fno_index_chat_id
                or os.environ.get("TELEGRAM_FNO_INDEX_CHAT_ID", "").strip()
                or DEFAULT_TELEGRAM_CHAT_IDS["FNO_INDEX"]
            )
        if seg in ("FNO", "FNO_STOCK", "STOCK_FNO", "FNO_STOCKS"):
            return (
                self.fno_chat_id
                or os.environ.get("TELEGRAM_FNO_CHAT_ID", "").strip()
                or os.environ.get("TELEGRAM_CHANNEL_ID", "").strip()
                or DEFAULT_TELEGRAM_CHAT_IDS["FNO_STOCK"]
            )
        if seg in ("CURRENCY", "CDS"):
            return (
                self.currency_chat_id
                or os.environ.get("TELEGRAM_CURRENCY_CHAT_ID", "").strip()
                or self.mcx_chat_id
                or os.environ.get("TELEGRAM_MCX_CHAT_ID", "").strip()
                or DEFAULT_TELEGRAM_CHAT_IDS["CURRENCY"]
            )
        if seg in ("MCX", "COMMODITY"):
            return (
                self.mcx_chat_id
                or os.environ.get("TELEGRAM_MCX_CHAT_ID", "").strip()
                or os.environ.get("TELEGRAM_COMMODITY_CHAT_ID", "").strip()
                or DEFAULT_TELEGRAM_CHAT_IDS["COMMODITY"]
            )
        return (
            self.equity_chat_id
            or os.environ.get("TELEGRAM_EQUITY_CHAT_ID", "").strip()
            or DEFAULT_TELEGRAM_CHAT_IDS["EQUITY"]
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed_segments": list(self.allowed_segments),
            "fno_index_allowed_symbols": list(self.fno_index_allowed_symbols),
            "telegram": asdict(self.telegram),
            "ui": asdict(self.ui),
            "desktop": asdict(self.desktop),
            "sound": asdict(self.sound),
            "pause_disabled_scanners": self.pause_disabled_scanners,
            "fno_chat_id": (
                self.fno_chat_id
                or os.environ.get("TELEGRAM_FNO_CHAT_ID", "").strip()
                or DEFAULT_TELEGRAM_CHAT_IDS["FNO_STOCK"]
            ),
            "fno_index_chat_id": (
                self.fno_index_chat_id
                or os.environ.get("TELEGRAM_FNO_INDEX_CHAT_ID", "").strip()
                or DEFAULT_TELEGRAM_CHAT_IDS["FNO_INDEX"]
            ),
            "free_index_chat_id": (
                self.free_index_chat_id
                or os.environ.get("TELEGRAM_FREE_INDEX_CHAT_ID", "").strip()
                or DEFAULT_TELEGRAM_CHAT_IDS["FREE_INDEX"]
            ),
            "free_index_enabled": self.free_index_enabled,
            "mcx_chat_id": (
                self.mcx_chat_id
                or os.environ.get("TELEGRAM_MCX_CHAT_ID", "").strip()
                or os.environ.get("TELEGRAM_COMMODITY_CHAT_ID", "").strip()
                or DEFAULT_TELEGRAM_CHAT_IDS["COMMODITY"]
            ),
            "currency_chat_id": (
                self.currency_chat_id
                or os.environ.get("TELEGRAM_CURRENCY_CHAT_ID", "").strip()
                or self.mcx_chat_id
                or os.environ.get("TELEGRAM_MCX_CHAT_ID", "").strip()
                or DEFAULT_TELEGRAM_CHAT_IDS["CURRENCY"]
            ),
            "equity_chat_id": (
                self.equity_chat_id
                or os.environ.get("TELEGRAM_EQUITY_CHAT_ID", "").strip()
                or DEFAULT_TELEGRAM_CHAT_IDS["EQUITY"]
            ),
            "crypto_chat_id": (
                self.crypto_chat_id
                or os.environ.get("TELEGRAM_CRYPTO_CHAT_ID", "").strip()
                or DEFAULT_TELEGRAM_CHAT_IDS["CRYPTO"]
            ),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AlertPreferences:
        allowed_raw = data.get("allowed_segments")
        if allowed_raw is None or not isinstance(allowed_raw, (list, str)):
            allowed = list(CANONICAL_SEGMENTS)
        else:
            allowed = normalize_segment_list(allowed_raw)

        def _make_channel(
            ch_data: Optional[dict[str, Any]],
            default_min_conf: int = 75,
            default_trails: bool = False,
            default_enabled: bool = True,
        ) -> ChannelPreferences:
            if not isinstance(ch_data, dict):
                return ChannelPreferences(
                    enabled=default_enabled,
                    allowed_segments=list(allowed),
                    min_confidence=default_min_conf,
                    allow_intermediate_trails=default_trails,
                )
            ch_raw = ch_data.get("allowed_segments")
            ch_segs = list(allowed) if ch_raw is None else normalize_segment_list(ch_raw)

            veh_raw = ch_data.get("allowed_vehicles")
            ch_vehs = (
                list(CANONICAL_VEHICLES) if veh_raw is None else normalize_vehicle_list(veh_raw)
            )

            return ChannelPreferences(
                enabled=bool(ch_data.get("enabled", default_enabled)),
                allowed_segments=ch_segs,
                allowed_vehicles=ch_vehs,
                min_confidence=int(ch_data.get("min_confidence", default_min_conf)),
                allow_early_warnings=bool(ch_data.get("allow_early_warnings", False)),
                allow_milestones=bool(ch_data.get("allow_milestones", True)),
                allow_intermediate_trails=bool(
                    ch_data.get("allow_intermediate_trails", default_trails)
                ),
            )

        return cls(
            allowed_segments=list(allowed),
            telegram=_make_channel(data.get("telegram"), default_min_conf=85, default_trails=False),
            ui=_make_channel(data.get("ui"), default_min_conf=75, default_trails=True),
            desktop=_make_channel(data.get("desktop"), default_min_conf=80, default_trails=False),
            sound=_make_channel(
                data.get("sound"),
                default_min_conf=80,
                default_trails=False,
                default_enabled=False,
            ),
            pause_disabled_scanners=bool(data.get("pause_disabled_scanners", True)),
            fno_index_allowed_symbols=list(
                data.get("fno_index_allowed_symbols")
                or ["NIFTY", "BANKNIFTY", "MIDCPNIFTY", "SENSEX"]
            ),
            fno_chat_id=data.get("fno_chat_id"),
            fno_index_chat_id=data.get("fno_index_chat_id"),
            free_index_chat_id=data.get(
                "free_index_chat_id", DEFAULT_TELEGRAM_CHAT_IDS["FREE_INDEX"]
            ),
            free_index_enabled=bool(data.get("free_index_enabled", True)),
            mcx_chat_id=data.get("mcx_chat_id"),
            currency_chat_id=data.get("currency_chat_id"),
            equity_chat_id=data.get("equity_chat_id"),
            crypto_chat_id=data.get("crypto_chat_id", DEFAULT_TELEGRAM_CHAT_IDS["CRYPTO"]),
        )
