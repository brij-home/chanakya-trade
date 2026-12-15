"""
engine/detectors/index_directional_spec.py
──────────────────────────────────────────
Polarity descriptor (`DirectionSpec`) and shared mutable evaluation state
(`DirectionalEvalState`) powering the unified index directional detector.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Optional

Direction = Literal["BULLISH", "BEARISH"]


@dataclass(frozen=True, slots=True)
class DirectionSpec:
    """Encapsulates all BULLISH (CE) vs BEARISH (PE) polarity constants & mappings."""

    direction: Direction
    sign: int  # +1 for BULLISH (CE), -1 for BEARISH (PE)
    option_type: str  # "CE" or "PE"
    opp_option_type: str  # "PE" or "CE"
    alert_type: str  # "INDEX_CALL_SETUP" or "INDEX_PUT_SETUP"
    variant_prefix: str  # "ce" or "pe"
    log_tag: str  # "[IndexCallSetup]" or "[IndexPutSetup]"
    caller_tag: str  # "engine.detectors.index_call_setup" or "engine.detectors.index_put_setup"
    opt_action: str  # "BUY CE" or "BUY PE"
    spread_strategy_name: str  # "BULL_CALL_SPREAD" or "BEAR_PUT_SPREAD"
    spread_title: str  # "Bull Call Spread" or "Bear Put Spread"
    entry_type_momentum: str  # "MOMENTUM_BREAKOUT" or "MOMENTUM_BREAKDOWN"
    breadth_veto_verdict: str  # "BROAD_DECLINE" or "BROAD_RALLY"
    breadth_veto_label: str  # "Liquidation" or "Rally"
    breadth_tide_note: str  # "negative tide" or "bullish tide"
    smt_trap_type: str  # "BULLISH_DIVERGENCE_BEAR_TRAP" or "BEARISH_DIVERGENCE_BULL_TRAP"
    opposing_exhaustion_verb: str  # "liquidation" or "short covering"
    cascade_verb: str  # "explosive upside convexity" or "explosive downside cascade"
    setup_icons: dict[str, str]
    signal_bonuses: dict[str, int]
    coiling_signals: frozenset[str]
    choch_signals: frozenset[str]

    @property
    def is_bullish(self) -> bool:
        return self.direction == "BULLISH"


BULL_SPEC = DirectionSpec(
    direction="BULLISH",
    sign=1,
    option_type="CE",
    opp_option_type="PE",
    alert_type="INDEX_CALL_SETUP",
    variant_prefix="ce",
    log_tag="[IndexCallSetup]",
    caller_tag="engine.detectors.index_call_setup",
    opt_action="BUY CE",
    spread_strategy_name="BULL_CALL_SPREAD",
    spread_title="Bull Call Spread",
    entry_type_momentum="MOMENTUM_BREAKOUT",
    breadth_veto_verdict="BROAD_DECLINE",
    breadth_veto_label="Liquidation",
    breadth_tide_note="negative tide",
    smt_trap_type="BULLISH_DIVERGENCE_BEAR_TRAP",
    opposing_exhaustion_verb="liquidation",
    cascade_verb="explosive upside convexity",
    setup_icons={
        "PDL_DEMAND_REJECTION": "🟢",
        "DAY_LOW_DEMAND_BOUNCE": "🟢",
        "FAILED_DAY_LOW_BREAKDOWN": "⚡",
        "VWAP_RECLAIM": "🟢",
        "VWAP_BREAKOUT": "🚀",
        "CPR_DEMAND_BOUNCE": "🟢",
        "CAMARILLA_H5_EXPANSION": "🚀",
        "CAMARILLA_H4_BREAKOUT": "🚀",
        "CAMARILLA_H4_PROXIMITY": "⚡",
        "DAY_HIGH_PROXIMITY": "⚡",
        "DEMAND_ZONE_SWEEP": "⚡",
        "BEARISH_EXHAUSTION_CE": "🎯",
        "DOUBLE_BOTTOM_BREAKOUT": "🟢",
        "VCP_COILING": "🔴",
        "DAY_HIGH_BREAKOUT": "🚀",
        "INTRADAY_CAPITULATION_REVERSAL": "🔥",
        "VALUE_BASE_ACCUMULATION": "💎",
        "ACCUMULATION_BOTTOM": "💎",
        "PUT_WRITING_FLOOR": "🛡️",
    },
    signal_bonuses={
        "PDL_DEMAND_REJECTION": 14,
        "DAY_LOW_DEMAND_BOUNCE": 14,
        "FAILED_DAY_LOW_BREAKDOWN": 15,
        "INTRADAY_CAPITULATION_REVERSAL": 15,
        "VWAP_RECLAIM": 10,
        "VWAP_BREAKOUT": 14,
        "DEMAND_ZONE_SWEEP": 8,
        "BEARISH_EXHAUSTION_CE": 10,
        "DOUBLE_BOTTOM_BREAKOUT": 8,
        "VCP_COILING": 7,
        "DAY_HIGH_BREAKOUT": 12,
        "DAY_HIGH_PROXIMITY": 16,
        "CAMARILLA_H5_EXPANSION": 18,
        "CAMARILLA_H4_BREAKOUT": 16,
        "CAMARILLA_H4_PROXIMITY": 18,
        "INSTITUTIONAL_EXPANSION_THRUST": 16,
        "SHORT_SQUEEZE_UNWIND": 16,
        "PUT_WRITING_FLOOR": 8,
        "ACCUMULATION_BOTTOM": 16,
    },
    coiling_signals=frozenset(
        {
            "VCP_COILING",
            "DOUBLE_BOTTOM_BREAKOUT",
            "VWAP_RECLAIM",
            "INTRADAY_CAPITULATION_REVERSAL",
            "FAILED_DAY_LOW_BREAKDOWN",
            "INTRADAY_CAPITULATION_BOTTOM",
            "ACCUMULATION_BOTTOM",
        }
    ),
    choch_signals=frozenset(
        {
            "PDL_DEMAND_REJECTION",
            "FAILED_DAY_LOW_BREAKDOWN",
            "DEMAND_ZONE_SWEEP",
            "INTRADAY_CAPITULATION_REVERSAL",
            "VWAP_RECLAIM",
        }
    ),
)

BEAR_SPEC = DirectionSpec(
    direction="BEARISH",
    sign=-1,
    option_type="PE",
    opp_option_type="CE",
    alert_type="INDEX_PUT_SETUP",
    variant_prefix="pe",
    log_tag="[IndexPutSetup]",
    caller_tag="engine.detectors.index_put_setup",
    opt_action="BUY PE",
    spread_strategy_name="BEAR_PUT_SPREAD",
    spread_title="Bear Put Spread",
    entry_type_momentum="MOMENTUM_BREAKDOWN",
    breadth_veto_verdict="BROAD_RALLY",
    breadth_veto_label="Rally",
    breadth_tide_note="bullish tide",
    smt_trap_type="BEARISH_DIVERGENCE_BULL_TRAP",
    opposing_exhaustion_verb="short covering",
    cascade_verb="explosive downside cascade",
    setup_icons={
        "PDH_SUPPLY_REJECTION": "🔴",
        "PWH_SUPPLY_REJECTION": "🔴",
        "DAY_HIGH_SUPPLY_REJECTION": "🔴",
        "FAILED_DAY_HIGH_BREAKOUT": "⚡",
        "VWAP_REJECTION": "🔴",
        "VWAP_BREAKDOWN": "📉",
        "CPR_SUPPLY_REJECTION": "🔴",
        "CAMARILLA_L5_EXPANSION": "📉",
        "CAMARILLA_L4_BREAKDOWN": "📉",
        "CAMARILLA_L4_PROXIMITY": "⚡",
        "DAY_LOW_PROXIMITY": "⚡",
        "SUPPLY_ZONE_SWEEP": "⚡",
        "BEARISH_OB_CONFLUENCE": "🎯",
        "DOUBLE_TOP_BREAKDOWN": "🔴",
        "VCP_COILING": "⚡",
        "DAY_LOW_BREAKDOWN": "📉",
        "INSTITUTIONAL_EXPANSION_BREAKDOWN": "💥",
        "INTRADAY_CAPITULATION_TOP": "🔥",
        "DISTRIBUTION_TOP": "💣",
        "TREND_PULLBACK_REJECTION": "🎯",
        "CALL_WRITING_CEILING": "🧱",
        "LONG_UNWINDING_FLUSH": "🌊",
    },
    signal_bonuses={
        "PDH_SUPPLY_REJECTION": 14,
        "PWH_SUPPLY_REJECTION": 14,
        "DAY_HIGH_SUPPLY_REJECTION": 14,
        "FAILED_DAY_HIGH_BREAKOUT": 15,
        "INTRADAY_CAPITULATION_TOP": 15,
        "DISTRIBUTION_TOP": 16,
        "VWAP_REJECTION": 10,
        "VWAP_BREAKDOWN": 14,
        "SUPPLY_ZONE_SWEEP": 8,
        "BEARISH_OB_CONFLUENCE": 10,
        "DOUBLE_TOP_BREAKDOWN": 8,
        "TREND_PULLBACK_REJECTION": 10,
        "DAY_LOW_BREAKDOWN": 12,
        "DAY_LOW_PROXIMITY": 16,
        "CAMARILLA_L5_EXPANSION": 18,
        "CAMARILLA_L4_BREAKDOWN": 16,
        "CAMARILLA_L4_PROXIMITY": 18,
        "INSTITUTIONAL_EXPANSION_BREAKDOWN": 16,
        "LONG_UNWINDING_FLUSH": 16,
        "CALL_WRITING_CEILING": 8,
    },
    coiling_signals=frozenset(
        {
            "VCP_COILING",
            "DOUBLE_TOP_BREAKDOWN",
            "VWAP_REJECTION",
            "INTRADAY_CAPITULATION_TOP",
            "FAILED_DAY_HIGH_BREAKOUT",
            "DISTRIBUTION_TOP",
            "PDH_SUPPLY_REJECTION",
            "DAY_HIGH_SUPPLY_REJECTION",
        }
    ),
    choch_signals=frozenset(
        {
            "PDH_SUPPLY_REJECTION",
            "FAILED_DAY_HIGH_BREAKOUT",
            "SUPPLY_ZONE_SWEEP",
            "INTRADAY_EXHAUSTION_REVERSAL",
            "VWAP_BREAKDOWN",
        }
    ),
)


def get_direction_spec(direction: Direction | DirectionSpec) -> DirectionSpec:
    if isinstance(direction, DirectionSpec):
        return direction
    return BULL_SPEC if str(direction).upper() in ("BULLISH", "CE", "BUY", "LONG") else BEAR_SPEC


@dataclass
class DirectionalEvalState:
    """Shared mutable pipeline state across modular index directional stages."""

    underlying: str
    clean_sym: str
    spot: float
    chain: list[Any]
    vwap: Optional[float] = None
    day_high: Optional[float] = None
    day_low: Optional[float] = None
    prev_day_high: Optional[float] = None
    prev_day_low: Optional[float] = None
    prev_week_level: Optional[float] = None  # prev_week_low (CE) or prev_week_high (PE)
    ohlcv_5m: Optional[Any] = None
    ref_time: Optional[datetime] = None
    ignore_time_gate: bool = False
    prev_close: Optional[float] = None
    mandate_vwap_confirmation: bool = False
    quotes_map: Optional[dict[str, Any]] = None

    # Context & timing
    now_dt: Any = None
    now_iso: str = ""
    curr_time: Any = None
    is_test_runner: bool = False
    is_bse: bool = False
    opt_exchange: str = "NFO"
    effective_vwap: float = 0.0

    # Pre-gate escape / breadth / ROC / OBI / Chain state
    day_open_price: Optional[float] = None
    spot_open_escape: bool = False
    excursion_pct: float = 0.0
    is_reversal_escape: bool = False
    has_smt_reversal: bool = False
    is_cam_extreme_expansion: bool = False
    is_opening_displacement: bool = False
    lead_info: dict[str, Any] = field(default_factory=dict)
    active_ohlcv: Any = None
    roc_metric: Any = None
    obi_50_val: Optional[float] = None
    lot_sz: int = 1
    min_oi: int = 0
    min_vol: int = 0
    nearest_exp: Any = None
    contracts: list[Any] = field(default_factory=list)
    step_val: float = 50.0
    is_0dte_today: bool = False
    vix_val: Optional[float] = None
    vix_regime_info: Any = None
    cand_pchange: float = 0.0
    cand_vol: int = 0
    cand_oi: int = 0
    cand_vol_oi: float = 0.0
    cand_oi_change: int = 0
    cand_oi_roc: float = 0.0
    is_trend_day: bool = False
    is_breakout_momentum: bool = False
    is_explosive_momentum: bool = False

    # Dynamic context: PCR, Strike Wall, Camarilla, HBCM, Barriers, MTF, CPR
    pcr_val: Optional[float] = None
    max_call_oi_strike: Optional[float] = None
    max_put_oi_strike: Optional[float] = None
    atr_5m: Optional[float] = None
    cpr_bottom: float = 0.0
    cpr_top: float = 0.0
    cpr_pivot: float = 0.0
    is_narrow_cpr: bool = False
    is_wide_cpr: bool = False
    cam_levels: dict[str, float] = field(default_factory=dict)
    signals: list[str] = field(default_factory=list)
    signal_tags: dict[str, Any] = field(default_factory=dict)
    conf_notes: list[str] = field(default_factory=list)
    is_institutional_thrust: bool = False
    gex_data: Optional[dict[str, Any]] = None
    hbcm_bonus: int = 0
    hbcm_notes: list[str] = field(default_factory=list)
    cvd_divergence_status: str = ""
    adaptive_regime: Any = None
    stage: str = "IGNITED"
    is_authentic: bool = True
    alert_env: str = "LIVE"
    mkt_status: dict[str, Any] = field(default_factory=dict)

    # Extra carried locals populated across stages
    extra: dict[str, Any] = field(default_factory=dict)
    result_alerts: list[Any] = field(default_factory=list)

    # Single-pass intra-cycle memoized snapshots (P1-3: zero duplicate stage recomputation)
    cached_smt_results: dict[tuple[str, float], Any] = field(default_factory=dict)
    cached_cvd_div: Optional[dict[str, Any]] = None
    cached_cvd_ohlcv_id: int = -1
    cached_ema9: Optional[float] = None
    cached_ema20: Optional[float] = None
    cached_ema_ohlcv_id: int = -1
    cached_wall_res: dict[str, dict[str, Any]] = field(default_factory=dict)

    def get_or_eval_smt(self, direction: str, primary_vwap: Optional[float]) -> Any:
        """Memoize `evaluate_smt_divergence` per `(direction, primary_vwap)` within one cycle."""
        if not self.quotes_map:
            return None
        key = (str(direction).upper(), round(float(primary_vwap or 0.0), 4))
        if key in self.cached_smt_results:
            return self.cached_smt_results[key]
        from engine.smt_divergence import evaluate_smt_divergence

        res = evaluate_smt_divergence(
            primary_symbol=self.clean_sym,
            direction=direction,
            primary_spot=self.spot,
            primary_day_high=self.day_high,
            primary_day_low=self.day_low,
            primary_vwap=primary_vwap,
            quotes_map=self.quotes_map,
        )
        self.cached_smt_results[key] = res
        return res

    def get_or_eval_cvd(self, ohlcv: Any) -> dict[str, Any]:
        """Memoize `compute_order_flow_cvd_divergence` per OHLCV object within one cycle."""
        if ohlcv is None:
            return {}
        oid = id(ohlcv)
        if self.cached_cvd_div is not None and self.cached_cvd_ohlcv_id == oid:
            return self.cached_cvd_div
        from engine.detectors.order_flow import compute_order_flow_cvd_divergence

        res = compute_order_flow_cvd_divergence(ohlcv, self.spot, symbol=self.clean_sym)
        self.cached_cvd_div = res
        self.cached_cvd_ohlcv_id = oid
        return res

    def get_or_eval_emas(self, ohlcv: Any) -> tuple[float, float]:
        """Memoize 5m EMA(9) and EMA(20) on `ohlcv` within one cycle."""
        oid = id(ohlcv)
        if (
            self.cached_ema9 is not None
            and self.cached_ema20 is not None
            and self.cached_ema_ohlcv_id == oid
        ):
            return self.cached_ema9, self.cached_ema20
        import numpy as np
        from engine.feature_store import ema_last

        col_c = "close" if "close" in ohlcv.columns else "Close"
        c_arr = ohlcv[col_c].to_numpy(dtype=float)
        ema9 = float(ema_last(c_arr, span=9))
        ema20 = float(ema_last(c_arr, span=20)) if len(c_arr) >= 20 else float(np.mean(c_arr))
        self.cached_ema9 = ema9
        self.cached_ema20 = ema20
        self.cached_ema_ohlcv_id = oid
        return ema9, ema20

    def get_or_eval_wall(
        self,
        *,
        direction: str,
        max_ce_oi_change: int = 0,
        max_pe_oi_change: int = 0,
        gex_regime: str = "NEUTRAL",
        curr_time: Any = None,
    ) -> dict[str, Any]:
        """Memoize `detect_wall_collision_and_squeeze` per `(direction, gex_regime)` within one cycle."""
        gex_k = str(gex_regime or "NEUTRAL").upper()
        key = f"{str(direction).upper()}:{gex_k}:{int(max_ce_oi_change)}:{int(max_pe_oi_change)}"
        if key in self.cached_wall_res:
            return self.cached_wall_res[key]
        from engine.detectors.index_option_common import detect_wall_collision_and_squeeze

        kw: dict[str, Any] = {
            "direction": direction,
            "spot": self.spot,
            "max_call_oi_strike": self.max_call_oi_strike,
            "max_put_oi_strike": self.max_put_oi_strike,
            "gex_regime": gex_k,
            "curr_time": curr_time,
        }
        if str(direction).upper() == "BULLISH":
            kw["max_ce_oi_change"] = max_ce_oi_change
        else:
            kw["max_pe_oi_change"] = max_pe_oi_change
        res = detect_wall_collision_and_squeeze(**kw)
        self.cached_wall_res[key] = res
        return res
