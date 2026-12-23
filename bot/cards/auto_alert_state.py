"""
bot/cards/auto_alert_state.py — Shared AutoAlertRenderState for modular card rendering.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Optional

from config.taxonomy import is_crypto_alert

logger = logging.getLogger("bot.alert_templates")


def resolve_alert_in_market(alert_or_dict: Any, in_market: Optional[bool] = None) -> bool:
    """Resolve live-market status automatically when callers leave `in_market=None`."""
    if in_market is not None:
        return bool(in_market)
    if is_crypto_alert(alert_or_dict):
        return True
    exch = (
        alert_or_dict.get("exchange", "NSE")
        if isinstance(alert_or_dict, dict)
        else getattr(alert_or_dict, "exchange", "NSE")
    ) or "NSE"
    try:
        from engine.alerts import _is_market_hours

        return bool(_is_market_hours(str(exch)))
    except Exception as e_mh:
        logger.debug(f"[bot.cards] _is_market_hours fallback for {exch}: {e_mh}")
        try:
            from market.calendar import is_market_open

            return bool(is_market_open(str(exch).upper()))
        except Exception as e_cal:
            logger.debug(f"[bot.cards] is_market_open fallback for {exch}: {e_cal}")
            return True


@dataclass
class AutoAlertRenderState:
    """Mutable state across render_auto_alert stage pipeline."""

    alert: Any
    in_market: Optional[bool] = None
    skip_dedup: bool = False
    _pre_action_meta: list[str] = field(default_factory=list)
    act: Any = None
    act_raw: Any = None
    actionable_plan: Any = None
    c_tier: Any = None
    cand_ltp: Any = None
    canonical_alert_symbol: Any = None
    clean_hl: Any = None
    clean_summary: Any = None
    clean_wait: Any = None
    comparator: Any = None
    depth_badge: str = ""
    entry: Any = None
    entry_p: Any = None
    entry_val: Any = None
    env_tag: Any = None
    ev_str: Any = None
    exp_date: Any = None
    exp_line: Any = None
    fr_str: str = ""
    free_roll_data: Any = None
    get_lot_size: Any = None
    has_hedge_box: Any = None
    has_letters: Any = None
    hedge_box: str = ""
    hl_line: Any = None
    horizon_line: Any = None
    inst: Any = None
    inst_contract: Any = None
    inst_u: Any = None
    intraday_squareoff_cutoff: Any = None
    is_crypto: Any = None
    is_crypto_alert: Any = None
    is_mcx_commodity_flow: Any = None
    is_option_plan: Any = None
    is_options_alert: Any = None
    is_primed: Any = None
    is_spread_only_exec: Any = None
    is_test: Any = None
    lot_beside_p: Any = None
    lot_rr_str: Any = None
    lot_str: Any = None
    lot_sz: Any = None
    ls: Any = None
    m_e: Any = None
    m_t: Any = None
    mandate_box: str = ""
    max_loss: Any = None
    metrics: Any = None
    no_chase_inline: Any = None
    no_chase_val: Any = None
    now_dt: Any = None
    now_ts_str: Any = None
    off_note: str = ""
    opt_cmp: Any = None
    opt_cmp_str: Any = None
    opt_tok: Any = None
    opt_type_val: Any = None
    plan_str: str = ""
    pref_veh: Any = None
    raw_contract: Any = None
    reason_line: str = ""
    resolved_hp: Any = None
    rr: Any = None
    sector_line_str: str = ""
    sig_ref: Any = None
    signals_line_str: str = ""
    sl: Any = None
    sl_val: Any = None
    spot_ref: Any = None
    spread_ref_inline: Any = None
    t1_disp: Any = None
    t1_num: Any = None
    t1_raw: Any = None
    t2_disp: Any = None
    t3_disp: Any = None
    tg_header: Any = None
    tgt: Any = None
    tgt2: Any = None
    tgt2_str: Any = None
    tgt3: Any = None
    tgt3_str: Any = None
    vt: Any = None
    wait_rule: Any = None
    wait_str: Any = None
    warn_str: Any = None
    envelope: Optional[Any] = None
    envelope_violations: tuple[Any, ...] = ()

    def __post_init__(self) -> None:
        self.in_market = resolve_alert_in_market(self.alert, self.in_market)
        try:
            from bot.cards.envelope_guard import build_card_envelope

            self.envelope, self.envelope_violations = build_card_envelope(self.alert)
        except Exception as exc:
            logger.debug(f"[bot.cards] Envelope init skipped: {exc}")
            self.envelope = None
            self.envelope_violations = ()
