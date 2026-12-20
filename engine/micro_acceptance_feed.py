"""engine/micro_acceptance_feed.py — Event-Driven 15S + MLOFI + BOCPD PRIMED->IGNITED Promoter.

Runs in non-blocking RAM against `PRIMED` F&O alerts inside the fast-tier guardian
to promote clean breakouts from `PRIMED` to `IGNITED` within seconds while blocking
toxic VPIN (>= 0.70) or anti-FOMO chase violations.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from typing import Any, Optional

from config.quant_policy import VPIN_TOXIC_VETO

logger = logging.getLogger("engine.micro_acceptance_feed")


@dataclass(frozen=True)
class MicroAcceptanceResult:
    status: str  # PROMOTED | PENDING | BLOCKED | UNAVAILABLE
    promoted: bool
    seconds_accepted: Optional[bool]
    mlofi_composite: Optional[float]
    mlofi_aligned: Optional[bool]
    bocpd_break: Optional[bool]
    vpin: Optional[float]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def evaluate_primed_micro_acceptance(
    alert: Any,
    *,
    spot: Optional[float] = None,
    depth_book: Any = None,
    allow_rest_fallback: bool = False,
) -> MicroAcceptanceResult:
    """Evaluate 15S bar acceptance, MLOFI, BOCPD, and causal VPIN for a PRIMED setup."""
    sym = str(getattr(alert, "symbol", "") or "").upper().strip()
    dir_u = str(getattr(alert, "direction", "BULLISH") or "BULLISH").upper().strip()
    is_bull = dir_u in ("BULLISH", "LONG", "BUY")
    metrics = getattr(alert, "metrics", None)
    if not isinstance(metrics, dict):
        metrics = {}

    # 1. Fail-closed VPIN toxicity guard
    raw_vpin = metrics.get("vpin")
    vpin_val: Optional[float] = float(raw_vpin) if raw_vpin is not None else None
    if vpin_val is not None and vpin_val >= VPIN_TOXIC_VETO:
        return MicroAcceptanceResult(
            status="BLOCKED",
            promoted=False,
            seconds_accepted=None,
            mlofi_composite=None,
            mlofi_aligned=None,
            bocpd_break=None,
            vpin=round(vpin_val, 4),
            reason=f"Toxic causal VPIN ({vpin_val:.2f} >= {VPIN_TOXIC_VETO:.2f}) blocks ignition.",
        )

    # 2. No-chase boundary check when current spot supplied (payoff direction: option buy always upward)
    no_chase = getattr(alert, "no_chase_boundary", None)
    trigger_lvl = getattr(alert, "trigger_level", None)
    is_option_payoff = bool(
        getattr(alert, "option_type", None) in ("CE", "PE")
        or getattr(alert, "contract_symbol", None)
        or str(getattr(alert, "derivative_type", "") or "").upper() == "OPT"
    )
    payoff_up = True if is_option_payoff else is_bull
    if spot is not None and spot > 0 and no_chase is not None and float(no_chase) > 0:
        nc = float(no_chase)
        if (payoff_up and spot > nc) or (not payoff_up and spot < nc):
            return MicroAcceptanceResult(
                status="PENDING",
                promoted=False,
                seconds_accepted=None,
                mlofi_composite=None,
                mlofi_aligned=None,
                bocpd_break=None,
                vpin=vpin_val,
                reason=f"Spot {spot:.2f} exceeded no_chase_boundary {nc:.2f}; deferring to standard no-chase guard.",
            )

    # 3. 15S seconds-bar acceptance from RAM TickWarehouse (or explicit Prime REST if allowed)
    sec_acc: Optional[bool] = None
    try:
        from engine.streaming_screener import verify_finalist_seconds_acceptance

        sec_res = verify_finalist_seconds_acceptance(
            sym,
            "BULLISH" if is_bull else "BEARISH",
            resolution="15S",
            allow_rest_fallback=allow_rest_fallback,
        )
        if isinstance(sec_res, dict) and sec_res.get("status") == "AVAILABLE":
            sec_acc = sec_res.get("accepted")
    except Exception as exc_sec:
        logger.debug("[MicroAcceptance] 15S check skipped for %s: %s", sym, exc_sec)

    # 4. 5-band MLOFI alignment from RAM BisectDepthBook
    mlofi_val: Optional[float] = None
    mlofi_aligned: Optional[bool] = None
    bk = depth_book
    if bk is None and sym:
        try:
            from market.order_book import get_depth_book

            contract_sym = str(getattr(alert, "contract_symbol", "") or "").upper().strip()
            for cand in [contract_sym, sym] if contract_sym else [sym]:
                b_obj = get_depth_book(cand)
                if (
                    b_obj is not None
                    and getattr(b_obj, "bids", None)
                    and getattr(b_obj, "asks", None)
                ):
                    bk = b_obj
                    break
        except Exception as exc_bk:
            logger.debug("[MicroAcceptance] Depth book skipped for %s: %s", sym, exc_bk)

    if bk is not None and hasattr(bk, "compute_mlofi_bands"):
        try:
            ml = bk.compute_mlofi_bands()
            if isinstance(ml, dict) and ml.get("mlofi_composite") is not None:
                mlofi_val = float(ml["mlofi_composite"])
                mlofi_aligned = (mlofi_val >= 0.08) if is_bull else (mlofi_val <= -0.08)
        except Exception as exc_ml:
            logger.debug("[MicroAcceptance] MLOFI check skipped for %s: %s", sym, exc_ml)

    # 5. BOCPD changepoint regime break check on cached bars (optional confidence helper)
    bocpd_brk: Optional[bool] = None
    qsv2 = metrics.get("quant_shadow_v2")
    if isinstance(qsv2, dict) and isinstance(qsv2.get("bocpd"), dict):
        bocpd_brk = bool(qsv2["bocpd"].get("regime_break_detected"))

    # Require positive 15S acceptance, AND ensure order flow isn't strongly opposing
    if sec_acc is True and mlofi_aligned is not False:
        return MicroAcceptanceResult(
            status="PROMOTED",
            promoted=True,
            seconds_accepted=True,
            mlofi_composite=mlofi_val,
            mlofi_aligned=mlofi_aligned,
            bocpd_break=bocpd_brk,
            vpin=vpin_val,
            reason="15S bar close acceptance confirmed"
            + (" with aligned MLOFI" if mlofi_aligned else "")
            + (" + BOCPD shift" if bocpd_brk else ""),
        )

    if sec_acc is None and mlofi_val is None:
        return MicroAcceptanceResult(
            status="UNAVAILABLE",
            promoted=False,
            seconds_accepted=None,
            mlofi_composite=None,
            mlofi_aligned=None,
            bocpd_break=bocpd_brk,
            vpin=vpin_val,
            reason="15S bars and depth book unavailable in RAM.",
        )

    return MicroAcceptanceResult(
        status="PENDING",
        promoted=False,
        seconds_accepted=sec_acc,
        mlofi_composite=mlofi_val,
        mlofi_aligned=mlofi_aligned,
        bocpd_break=bocpd_brk,
        vpin=vpin_val,
        reason=(
            f"Waiting 15S/MLOFI confirmation (15S={sec_acc}, mlofi_aligned={mlofi_aligned}, "
            f"trigger={trigger_lvl})"
        ),
    )
