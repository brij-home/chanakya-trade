"""
bot/cards/auto_alert_state.py — Shared AutoAlertRenderState for modular card rendering.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Optional


logger = logging.getLogger("bot.alert_templates")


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
