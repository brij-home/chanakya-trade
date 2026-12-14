"""
web/routers/options_desk_api.py
───────────────────────────────
Modular Quant & Options Desk routes extracted from web/skills.py via Strangler pattern:
  - /skills/telegram_blast
  - /skills/gex_snapshot
  - /skills/conviction_score
  - /skills/trade_plan
  - /skills/options/defined_risk_spreads
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from typing import Any, Optional

from fastapi import APIRouter
from pydantic import BaseModel

from market.instruments import canonical_symbol
from web.routers.common import skill_err as _err, skill_ok as _ok
from web.schemas import DefinedRiskSpreadRequest

logger = logging.getLogger("chanakya.web.routers.options_desk")
router = APIRouter(tags=["OpenClaw Skills"])

_CONVICTION_BG_TASKS: dict[str, asyncio.Task] = {}


class BlastTelegramRequest(BaseModel):
    blast_data: dict[str, Any]
    underlying: Optional[str] = "NIFTY"
    spot: Optional[float] = 0.0


@router.post("/telegram_blast")
async def skill_telegram_blast(req: BlastTelegramRequest):
    """
    Record an institutional Gamma Blast setup through the single-authority AutoAlertEngine
    SSOT pipeline (no direct shadow push bypass) and return audit dispatch status.
    """
    try:
        from engine.alert_identity import canonical_alert_symbol, generate_alert_id
        from engine.alert_model import AutoAlert
        from engine.alert_view_model import resolve_canonical_fno_lot_and_step
        from engine.auto_alert_engine import auto_alert_engine

        bd = req.blast_data or {}
        clean_sym = canonical_alert_symbol(req.underlying or bd.get("underlying") or "NIFTY")
        contract_sym = str(bd.get("contract") or bd.get("contract_symbol") or "").strip()
        opt_type = str(
            bd.get("option_type") or ("PE" if "PE" in contract_sym.upper() else "CE")
        ).upper()

        def _f(v: Any, d: float = 0.0) -> float:
            try:
                return float(v) if v is not None else d
            except (TypeError, ValueError):
                return d

        prem = _f(
            bd.get("premium") or bd.get("ltp") or bd.get("entry") or bd.get("recommended_entry")
        )
        sl = _f(bd.get("stop_loss") or bd.get("sl"), round(prem * 0.82, 2) if prem > 0 else 0.0)
        risk = max(prem - sl, 1.0) if prem > sl else max(prem * 0.18, 1.0)
        t1 = _f(
            bd.get("target_1") or bd.get("target"), round(prem + risk * 2.0, 2) if prem > 0 else 0.0
        )
        t2 = _f(bd.get("target_2"), round(prem + risk * 3.5, 2) if prem > 0 else 0.0)
        spot_val = _f(req.spot or bd.get("spot"), 0.0)
        strike_val = _f(bd.get("strike"), 0.0) or None
        exch = "BFO" if clean_sym in ("SENSEX", "BANKEX") else "NFO"
        lot_sz, _ = resolve_canonical_fno_lot_and_step(clean_sym, spot=spot_val)
        direction = str(
            bd.get("direction") or ("BEARISH" if opt_type == "PE" else "BULLISH")
        ).upper()
        variant = (contract_sym or opt_type).lower().replace(" ", "-")[:24]
        aid = generate_alert_id(symbol=clean_sym, alert_type="GAMMA_BLAST", variant=variant)

        action_str = f"BUY {opt_type}" if opt_type in ("CE", "PE") else "BUY"
        actionable_plan = {
            "action": action_str,
            "contract": contract_sym or clean_sym,
            "option_type": opt_type,
            "strike": strike_val,
            "recommended_entry": f"₹{prem:.2f}",
            "entry_range": f"₹{prem:.2f}",
            "stop_loss": f"₹{sl:.2f}",
            "invalidation_stop": sl,
            "target": f"₹{t1:.2f}",
            "target_1": f"₹{t1:.2f}",
            "target_2": f"₹{t2:.2f}",
            "lot_size": lot_sz or 1,
            "segment": "FNO",
            "option_plan": {
                "entry_premium": prem,
                "sl_premium": sl,
                "t1_premium": t1,
                "t2_premium": t2,
                "spot": spot_val,
            },
        }
        conf_val = int(max(50, min(95, _f(bd.get("score") or bd.get("confidence"), 85.0))))
        alert = AutoAlert(
            alert_id=aid,
            alert_type="GAMMA_BLAST",
            stage="IGNITED",
            symbol=clean_sym,
            exchange=exch,
            direction=direction,
            headline=str(bd.get("headline") or f"{contract_sym or clean_sym} Gamma Blast Setup"),
            summary=str(bd.get("summary") or "Institutional Gamma Blast signal via options desk."),
            ltp=prem,
            trigger_level=prem,
            target_level=t1,
            stop_loss=sl,
            strike=strike_val,
            option_type=opt_type,
            contract_symbol=contract_sym or None,
            underlying_spot=spot_val or None,
            option_premium=prem or None,
            lot_size=lot_sz,
            segment="FNO",
            confidence=conf_val,
            metrics={
                "source": "skills_telegram_blast",
                "vol_oi_ratio": bd.get("vol_oi_ratio"),
                "imbalance_ratio": bd.get("imbalance_ratio"),
                "spot": spot_val,
            },
            actionable_plan=actionable_plan,
        )
        ok = await asyncio.to_thread(auto_alert_engine.record_alert, alert)
        return _ok(
            {
                "delivery_status": "sent" if ok else "suppressed",
                "recorded": bool(ok),
                "alert_id": aid,
                "contract": bd.get("contract"),
            }
        )
    except Exception as e:
        raise _err(f"Telegram alert error: {e}")


class GEXSnapshotRequest(BaseModel):
    underlying: Optional[str] = "NIFTY"
    symbol: Optional[str] = None
    expiry: Optional[str] = None


def _fetch_options_and_spot(clean_sym: str, norm_inst: str, req_exp: Optional[str]):
    from market.options import get_options_snapshot
    from market.quotes import get_quote

    if clean_sym in ("BTC", "ETH", "SOL"):
        from config.discovery_policy import get_discovery_policy

        policy = get_discovery_policy()
        if not policy.allows("CRYPTO"):
            return (
                None,
                [],
                0.0,
                [],
                {"status": "BLOCKED_BY_FOCUS_POLICY", "profile": policy.profile},
            )
        try:
            from market.crypto_options import get_crypto_options_snapshot

            contracts, chain_spot, expiries, source_info = get_crypto_options_snapshot(
                clean_sym, req_exp
            )
            return None, contracts, chain_spot, expiries, source_info
        except Exception as e:
            logger.warning(f"Crypto options snapshot fallback error for {clean_sym}: {e}")

    quote_map = get_quote([norm_inst, clean_sym])
    quote = quote_map.get(norm_inst) or quote_map.get(clean_sym)
    contracts, chain_spot, expiries, source_info = get_options_snapshot(clean_sym, req_exp)
    return quote, contracts, chain_spot, expiries, source_info


@router.get("/gex_snapshot")
@router.post("/gex_snapshot")
async def skill_gex_snapshot(
    req: Optional[GEXSnapshotRequest] = None,
    underlying: Optional[str] = None,
    symbol: Optional[str] = None,
    expiry: Optional[str] = None,
):
    """
    Snapshot for the Quant & Options Desk:
    Returns genuine Gamma Exposure Profile (GEX), Delta Hedging Recommendations,
    real-time IV Smile/Skew, authentic Options Chain with bid/ask depth,
    live PCR, and Blast Radar explosive opportunities.
    """
    try:
        from market.quotes import get_ltp, normalize_instrument

        raw_in = None
        if symbol or underlying:
            raw_in = symbol or underlying
        elif req:
            raw_in = req.symbol or req.underlying
        clean_raw = (raw_in if raw_in else "NIFTY").strip().upper()
        clean_sym = canonical_symbol(clean_raw)
        norm_inst = normalize_instrument(clean_sym)

        # Preserve monkeypatching hooks targeting web.skills._fetch_options_and_spot
        skills_mod = sys.modules.get("web.skills")
        fetch_fn = getattr(skills_mod, "_fetch_options_and_spot", _fetch_options_and_spot)

        # 1. Fetch authentic live spot quote & option contracts off the event loop
        req_exp = (expiry or (req.expiry if req else None) or "").strip() or None
        quote, contracts, chain_spot, expiries, source_info = await asyncio.to_thread(
            fetch_fn, clean_sym, norm_inst, req_exp
        )

        spot = 0.0
        if quote and quote.last_price and quote.last_price > 0:
            spot = float(quote.last_price)
        elif chain_spot and chain_spot > 0:
            spot = float(chain_spot)
        else:
            ltp = await asyncio.to_thread(get_ltp, norm_inst)
            if not ltp or ltp <= 0:
                ltp = await asyncio.to_thread(get_ltp, clean_sym)
            if ltp and ltp > 0:
                spot = float(ltp)

        from web.services.options_desk_service import compute_gex_snapshot_core

        payload, conv_ctx = await asyncio.to_thread(
            compute_gex_snapshot_core,
            clean_sym=clean_sym,
            spot=spot,
            quote=quote,
            contracts=contracts,
            expiries=expiries,
            source_info=source_info,
            req_exp=req_exp,
        )
        if conv_ctx is None:
            return _ok(payload)

        conviction_data = None
        try:
            from engine.conviction_score import (
                _CONVICTION_CACHE,
                _CONVICTION_LOCK,
                get_conviction_score,
            )

            with _CONVICTION_LOCK:
                cached_entry = _CONVICTION_CACHE.get(clean_sym)
            if cached_entry and (time.time() - cached_entry[0] < 120.0):
                conviction_data = cached_entry[1].as_dict()
            else:
                if cached_entry:
                    conviction_data = cached_entry[1].as_dict()
                bg_task = _CONVICTION_BG_TASKS.get(clean_sym)
                if bg_task is None or bg_task.done():

                    def _run_bg_conviction(ctx=conv_ctx):
                        try:
                            tb = ctx["tb"]
                            get_conviction_score(
                                underlying=ctx["sym"],
                                spot=ctx["sp"],
                                pcr=ctx["pcr"],
                                gex_posture=ctx["gex_post"],
                                vix=None,
                                blast_score=tb["score"] if tb else None,
                                vol_oi_ratio=tb.get("vol_oi_ratio") if tb else None,
                                imbalance_ratio=tb.get("imbalance_ratio") if tb else None,
                                blast_option_type=tb.get("option_type") if tb else None,
                                iv_skew=ctx["skew"],
                                max_pain=float(ctx["mp"]) if ctx["mp"] else None,
                                data_state=ctx["dstate"],
                            )
                        except Exception as e_suppressed:
                            logger.debug(f"[web.skills] bg conviction note: {e_suppressed}")

                    _bg_task = asyncio.create_task(asyncio.to_thread(_run_bg_conviction))
                    _CONVICTION_BG_TASKS[clean_sym] = _bg_task
                    _bg_task.add_done_callback(
                        lambda t, sym=clean_sym: (
                            _CONVICTION_BG_TASKS.pop(sym, None)
                            if _CONVICTION_BG_TASKS.get(sym) is t
                            else None
                        )
                    )
        except Exception:
            conviction_data = None
        payload["conviction_score"] = conviction_data
        return _ok(payload)
    except Exception as e:
        raise _err(str(e))


class ConvictionScoreRequest(BaseModel):
    underlying: str = "NIFTY"
    spot: float = 0.0
    pcr: Optional[float] = None
    gex_posture: Optional[str] = None
    vix: Optional[float] = None
    blast_score: Optional[int] = None
    vol_oi_ratio: Optional[float] = None
    imbalance_ratio: Optional[float] = None
    blast_option_type: Optional[str] = None
    iv_skew: Optional[list] = None
    max_pain: Optional[float] = None
    data_state: Optional[str] = None


@router.get("/conviction_score")
@router.post("/conviction_score")
async def skill_conviction_score(
    req: Optional[ConvictionScoreRequest] = None,
    underlying: Optional[str] = None,
    spot: Optional[float] = None,
    pcr: Optional[float] = None,
    gex_posture: Optional[str] = None,
    vix: Optional[float] = None,
    blast_score: Optional[float] = None,
    vol_oi_ratio: Optional[float] = None,
    imbalance_ratio: Optional[float] = None,
    blast_option_type: Optional[str] = None,
    iv_skew: Optional[float] = None,
    max_pain: Optional[float] = None,
    data_state: Optional[str] = None,
):
    """
    Compute the 12-Factor Orthogonal High-Conviction Trade Signal Score (0–100).
    """
    try:
        from engine.conviction_score import get_conviction_score

        eff_underlying = underlying or (req.underlying if req else "NIFTY")
        eff_spot = float(spot) if spot is not None else float(req.spot if req else 0.0)
        eff_pcr = pcr if pcr is not None else (req.pcr if req else None)
        eff_gex = gex_posture or (req.gex_posture if req else None)
        eff_vix = vix if vix is not None else (req.vix if req else None)
        eff_blast = blast_score if blast_score is not None else (req.blast_score if req else None)
        eff_vor = vol_oi_ratio if vol_oi_ratio is not None else (req.vol_oi_ratio if req else None)
        eff_imb = (
            imbalance_ratio
            if imbalance_ratio is not None
            else (req.imbalance_ratio if req else None)
        )
        eff_blast_opt = blast_option_type or (req.blast_option_type if req else None)
        eff_skew = iv_skew if iv_skew is not None else (req.iv_skew if req else None)
        eff_mp = max_pain if max_pain is not None else (req.max_pain if req else None)
        eff_ds = data_state or (req.data_state if req else None)

        if eff_spot <= 0.0:
            try:
                from market.quotes import get_ltp

                exch = "BSE" if str(eff_underlying).upper() in ("SENSEX", "BANKEX") else "NSE"
                ltp_val = await asyncio.to_thread(get_ltp, eff_underlying, exchange=exch)
                if ltp_val and float(ltp_val) > 0:
                    eff_spot = float(ltp_val)
            except Exception as e_suppressed:
                logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

        conviction = await asyncio.to_thread(
            get_conviction_score,
            underlying=eff_underlying,
            spot=eff_spot,
            pcr=eff_pcr,
            gex_posture=eff_gex,
            vix=eff_vix,
            blast_score=eff_blast,
            vol_oi_ratio=eff_vor,
            imbalance_ratio=eff_imb,
            blast_option_type=eff_blast_opt,
            iv_skew=eff_skew,
            max_pain=eff_mp,
            data_state=eff_ds,
        )
        return _ok(conviction.as_dict())
    except Exception as e:
        raise _err(str(e))


class TradePlanRequest(BaseModel):
    symbol: str = "NIFTY"
    direction: str = "BUY"
    spot: float = 0.0
    timeframe: str = "INTRADAY"
    has_active_blast: bool = False


@router.get("/trade_plan")
@router.post("/trade_plan")
async def skill_trade_plan(
    req: Optional[TradePlanRequest] = None,
    symbol: Optional[str] = None,
    direction: Optional[str] = None,
    spot: Optional[float] = None,
    timeframe: Optional[str] = None,
    has_active_blast: Optional[bool] = None,
):
    """
    Institutional Data-Driven Trade Plan Engine.
    """
    try:
        from engine.trade_plan import calculate_trade_plan

        eff_symbol = symbol or (req.symbol if req else "NIFTY")
        eff_direction = direction or (req.direction if req else "BUY")
        eff_spot = float(spot) if spot is not None else float(req.spot if req else 0.0)
        eff_tf = timeframe or (req.timeframe if req else "INTRADAY")
        eff_blast = (
            bool(has_active_blast)
            if has_active_blast is not None
            else (req.has_active_blast if req else False)
        )

        plan = await asyncio.to_thread(
            calculate_trade_plan,
            symbol=eff_symbol,
            direction=eff_direction,
            spot=eff_spot,
            timeframe=eff_tf,
            has_active_blast=eff_blast,
        )
        return _ok(plan.as_dict())
    except Exception as e:
        raise _err(str(e))


@router.post("/options/defined_risk_spreads")
async def skill_defined_risk_spreads(req: DefinedRiskSpreadRequest):
    """Build mathematically defined-risk options spreads (Bull Call Spread, Bear Put Spread, Iron Condor)."""
    try:
        from engine.defined_risk_spreads import build_defined_risk_spread

        spread = await asyncio.to_thread(
            build_defined_risk_spread,
            underlying=req.underlying,
            spot_price=req.spot_price,
            strategy=req.strategy,  # type: ignore
            iv=req.iv,
            dte=req.dte,
            num_lots=req.num_lots,
        )
        return _ok(spread.to_dict())
    except Exception as e:
        raise _err(str(e))
