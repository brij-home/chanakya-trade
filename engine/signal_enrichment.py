"""
engine/signal_enrichment.py
───────────────────────────
Lightweight enrichment helpers integrating SharedFeatureBus, constituent lead-lag,
and rate-gated Fyers Multi-Order SPAN margin preflight onto F&O setups without
bloating AutoAlertEngine.
"""

from __future__ import annotations

from datetime import date, datetime
import logging
from typing import Any, Optional

logger = logging.getLogger("engine.signal_enrichment")


def _extract_expiry_date(alert: Any) -> Optional[date]:
    raw_exp = getattr(alert, "expiry", None) or getattr(alert, "expiry_date", None)
    if not raw_exp and isinstance(getattr(alert, "details", None), dict):
        raw_exp = alert.details.get("expiry") or alert.details.get("expiry_date")
    if isinstance(raw_exp, date) and not isinstance(raw_exp, datetime):
        return raw_exp
    if isinstance(raw_exp, datetime):
        return raw_exp.date()
    if isinstance(raw_exp, str) and raw_exp.strip():
        try:
            return date.fromisoformat(raw_exp.strip()[:10])
        except ValueError:
            return None
    return None


def enrich_alert_with_feature_bus(
    alert: Any,
    *,
    df_5m: Any = None,
    quotes_map: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Attach single-pass SharedFeatureBus metrics and read-only index constituent lead-lag."""
    if not isinstance(getattr(alert, "details", None), dict):
        alert.details = {}

    enriched: dict[str, Any] = {}
    sym = str(getattr(alert, "symbol", "") or "")
    if not sym:
        return enriched

    metrics = getattr(alert, "metrics", None)
    if not isinstance(metrics, dict):
        metrics = {}
        alert.metrics = metrics

    from engine.alert_identity import canonical_alert_symbol

    clean_fb_sym = canonical_alert_symbol(sym).upper()
    resolved_live_source = False

    if df_5m is None and clean_fb_sym:
        try:
            from engine.market_matrix import get_market_matrix

            ram_5m = get_market_matrix().get_candles_df(
                clean_fb_sym, timeframe="5m", limit=80, fallback_to_warehouse=False
            )
            if ram_5m is not None and len(ram_5m) >= 3:
                df_5m = ram_5m
                resolved_live_source = True
        except Exception:
            df_5m = None

    if df_5m is not None:
        try:
            from engine.feature_bus import compute_shared_features

            feats = compute_shared_features(sym, df_5m, timeframe="5m")
            if isinstance(feats, dict) and feats.get("status") == "AVAILABLE":
                alert.details["feature_bus"] = feats
                enriched["feature_bus"] = feats
                if feats.get("atr_5m") is not None:
                    metrics["atr_5m"] = feats["atr_5m"]
                if str(metrics.get("atr_timeframe") or "").lower() not in ("day", "daily"):
                    metrics.setdefault("atr_timeframe", feats.get("atr_timeframe", "5m"))
                    if feats.get("atr_14") is not None:
                        metrics.setdefault("atr_14", feats["atr_14"])
                for m_key in (
                    "move_3b_atr",
                    "move_3b_signed_atr",
                    "vwap_slope_atr",
                    "ema20_slope_atr",
                    "normalized_roc",
                    "roc_acceleration",
                    "bb_width_slope_pct",
                    "roc_3bar",
                    "session_bar_count",
                    "tod_rvol",
                    "amt_poc_migration",
                    "adx_14",
                    "chop_14",
                    "er_12",
                    "htf_ema_diff_atr",
                    "rv_20",
                ):
                    if m_key in feats and feats[m_key] is not None:
                        metrics.setdefault(m_key, feats[m_key])
                if feats.get("ofi_bar") is not None:
                    metrics.setdefault("ofi_bar", feats["ofi_bar"])
                if feats.get("vpin_bar") is not None:
                    metrics.setdefault("vpin_bar", feats["vpin_bar"])
                    metrics.setdefault("vpin_bar_source", "BAR_CLV_PROXY")
                vw_val = float(feats.get("vwap") or 0.0)
                if vw_val > 0:
                    if float(metrics.get("vwap") or 0.0) <= 0:
                        metrics["vwap"] = round(vw_val, 2)
                    if float(getattr(alert, "vwap", 0.0) or 0.0) <= 0 and hasattr(alert, "vwap"):
                        try:
                            alert.vwap = round(vw_val, 2)
                        except (AttributeError, TypeError) as exc_vw:
                            logger.debug("[SignalEnrichment] vwap assignment skipped: %s", exc_vw)
                rvol_fb = feats.get("tod_rvol") or feats.get("vol_ratio")
                if rvol_fb is not None and float(rvol_fb) > 0:
                    rvol_rounded = round(float(rvol_fb), 2)
                    if metrics.get("rvol") is None or float(metrics.get("rvol") or 0.0) <= 0:
                        metrics["rvol"] = rvol_rounded
                    if getattr(alert, "effective_rvol", None) is None and hasattr(
                        alert, "effective_rvol"
                    ):
                        try:
                            alert.effective_rvol = rvol_rounded
                        except (AttributeError, TypeError) as exc_rv:
                            logger.debug(
                                "[SignalEnrichment] effective_rvol assignment skipped: %s", exc_rv
                            )
                poc_mig_fb = feats.get("amt_poc_migration")
                if poc_mig_fb and str(poc_mig_fb).upper() != "NONE":
                    if (
                        not metrics.get("poc_migration")
                        or str(metrics.get("poc_migration")).upper() == "NONE"
                    ):
                        metrics["poc_migration"] = str(poc_mig_fb).upper()
                # Index spots carry zero cash volume; route tod_rvol/rvol to front-month future in RAM.
                if float(metrics.get("tod_rvol") or 0.0) <= 0.0 and clean_fb_sym:
                    try:
                        from engine.index_flow_proxy import resolve_front_month_index_future
                        from engine.market_matrix import get_market_matrix
                        from engine.option_resolver import is_index_symbol

                        if is_index_symbol(clean_fb_sym):
                            fut_sym = resolve_front_month_index_future(clean_fb_sym)
                            if fut_sym:
                                df_fut_5m = get_market_matrix().get_candles_df(
                                    fut_sym, timeframe="5m", limit=80, fallback_to_warehouse=False
                                )
                                if df_fut_5m is not None and len(df_fut_5m) >= 5:
                                    fut_feats = compute_shared_features(
                                        fut_sym, df_fut_5m, timeframe="5m"
                                    )
                                    fut_tod = float((fut_feats or {}).get("tod_rvol") or 0.0)
                                    if fut_tod > 0.0:
                                        metrics["tod_rvol"] = round(fut_tod, 2)
                                        metrics["rvol_source"] = "FRONT_MONTH_FUTURE"
                                        if float(metrics.get("rvol") or 0.0) <= 0.0:
                                            metrics["rvol"] = round(fut_tod, 2)
                    except Exception as exc_fr:
                        logger.debug(
                            "[SignalEnrichment] Front-month future RVOL fallback skipped: %s",
                            exc_fr,
                        )
        except Exception as exc_fb:
            logger.debug("[SignalEnrichment] SharedFeatureBus enrichment skipped: %s", exc_fb)

    # Zero-REST in-RAM TBT / L2 Order Book Imbalance & Spread backfill
    try:
        obi_cur = (
            metrics.get("obi") if metrics.get("obi") is not None else metrics.get("obi_at_ignition")
        )
        if (
            obi_cur is None
            or metrics.get("tbt_verified") is None
            or metrics.get("spread_pct") is None
        ):
            from market.order_book import get_depth_book

            book_cand = None
            tbt_hit = False
            for cand_s in (
                getattr(alert, "contract_symbol", None),
                sym,
                clean_fb_sym,
            ):
                if not cand_s:
                    continue
                b_obj = get_depth_book(str(cand_s))
                if (
                    b_obj
                    and (getattr(b_obj, "total_bid_qty", 0) + getattr(b_obj, "total_ask_qty", 0))
                    > 0
                ):
                    book_cand = b_obj
                    prov_b = str(getattr(b_obj, "provenance", "") or "").upper()
                    if "TBT" in prov_b or "50" in prov_b:
                        tbt_hit = True
                    break
            if book_cand is None and clean_fb_sym:
                try:
                    from engine.index_flow_proxy import resolve_front_month_index_future

                    fut_s = resolve_front_month_index_future(clean_fb_sym)
                    if fut_s:
                        b_fut = get_depth_book(fut_s)
                        if (
                            b_fut
                            and (
                                getattr(b_fut, "total_bid_qty", 0)
                                + getattr(b_fut, "total_ask_qty", 0)
                            )
                            > 0
                        ):
                            book_cand = b_fut
                            prov_bf = str(getattr(b_fut, "provenance", "") or "").upper()
                            if "TBT" in prov_bf or "50" in prov_bf:
                                tbt_hit = True
                except Exception as exc_fut:
                    logger.debug("[SignalEnrichment] Fut depth fallback skipped: %s", exc_fut)
            if book_cand is not None:
                resolved_live_source = True
                obi_val = round(float(book_cand.obi(n=5)), 4)
                metrics.setdefault("obi_at_ignition", obi_val)
                metrics.setdefault("obi_5", obi_val)
                if metrics.get("obi") is None:
                    metrics["obi"] = obi_val
                if hasattr(book_cand, "compute_ofi_metrics"):
                    ofi_meta = book_cand.compute_ofi_metrics()
                    if int(ofi_meta.get("sample_count") or 0) >= 3:
                        metrics["ofi_imbalance"] = float(ofi_meta["ofi_normalized"])
                        metrics["ofi_source"] = "LIVE_L2_OFI"
                        metrics["hawkes_imbalance"] = float(ofi_meta["hawkes_imbalance"])
                        for h_key in (
                            "hawkes_lambda_buy",
                            "hawkes_lambda_sell",
                            "hawkes_surge_ratio",
                            "hawkes_branching_ratio",
                            "hawkes_ignition",
                            "hawkes_exhaustion_divergence",
                        ):
                            if h_key in ofi_meta:
                                metrics[h_key] = ofi_meta[h_key]
                if metrics.get("ofi_imbalance") is None:
                    metrics["ofi_imbalance"] = (
                        metrics["ofi_bar"] if metrics.get("ofi_bar") is not None else obi_val
                    )
                    metrics.setdefault("ofi_source", "OBI_5_FALLBACK")
                    if getattr(book_cand, "best_bid", 0.0) > 0 and getattr(
                        book_cand, "best_ask", 0.0
                    ) >= getattr(book_cand, "best_bid", 0.0):
                        mid_b = (float(book_cand.best_bid) + float(book_cand.best_ask)) / 2.0
                        if mid_b > 0:
                            sp_pct = round(
                                ((float(book_cand.best_ask) - float(book_cand.best_bid)) / mid_b)
                                * 100.0,
                                3,
                            )
                            metrics.setdefault("live_spread_pct", sp_pct)
                            if metrics.get("spread_pct") is None:
                                metrics["spread_pct"] = sp_pct
                            # Explicit domain-namespaced spread keys (contract vs underlying)
                            _b_sym_u = str(getattr(book_cand, "symbol", "") or "").upper()
                            if _b_sym_u.endswith(("CE", "PE")):
                                metrics.setdefault("contract_spread_pct", sp_pct)
                            else:
                                metrics.setdefault("underlying_spread_pct", sp_pct)
                # Monotonic upgrade: never freeze tbt_verified=False if live TBT depth arrived later
                _tbt_audit_now = metrics.get("tbt_depth_audit")
                _audit_live = (
                    isinstance(_tbt_audit_now, dict)
                    and str(_tbt_audit_now.get("tbt_status") or "").upper() == "LIVE"
                )
                if tbt_hit or _audit_live:
                    metrics["tbt_verified"] = True
                elif metrics.get("tbt_verified") is None:
                    metrics["tbt_verified"] = False
        if metrics.get("obi") is not None:
            obi_rounded = round(float(metrics["obi"]), 4)
            if metrics.get("ofi_imbalance") is None:
                metrics["ofi_imbalance"] = obi_rounded
                metrics.setdefault("ofi_source", "EXPLICIT_OBI_PROXY")
            if metrics.get("obi_5") is None:
                metrics["obi_5"] = obi_rounded
        elif metrics.get("ofi_imbalance") is None and metrics.get("ofi_bar") is not None:
            metrics["ofi_imbalance"] = metrics["ofi_bar"]
            metrics.setdefault("ofi_source", "BAR_CLV_PROXY")
        # Also upgrade tbt_verified even when the book_cand block was skipped if tbt_depth_audit is LIVE
        _tbt_audit_post = metrics.get("tbt_depth_audit")
        if (
            isinstance(_tbt_audit_post, dict)
            and str(_tbt_audit_post.get("tbt_status") or "").upper() == "LIVE"
        ):
            metrics["tbt_verified"] = True
    except Exception as exc_obi:
        logger.debug("[SignalEnrichment] In-RAM OBI/TBT enrichment skipped: %s", exc_obi)

    # Prefer true live volume-clock VPIN from SymbolCVDTracker when >= 20 ticks exist
    try:
        from engine.cvd_engine import get_cvd_tracker

        for cvd_cand in (getattr(alert, "contract_symbol", None), sym, clean_fb_sym):
            if not cvd_cand:
                continue
            c_met = get_cvd_tracker(str(cvd_cand)).get_metrics()
            if c_met.vpin is not None and c_met.sample_count >= 20:
                metrics["vpin_toxicity"] = float(c_met.vpin)
                metrics["vpin"] = float(c_met.vpin)
                metrics["vpin_source"] = "LIVE_VOLUME_CLOCK_VPIN"
                break
    except Exception as exc_vpin:
        logger.debug("[SignalEnrichment] Live volume-clock VPIN lookup skipped: %s", exc_vpin)

    # Note: Do not pre-fill charm_decay_pressure with 1/dte here;
    # real theta/delta-based charm runs below, with 1/dte fallback only if Greeks are absent.

    cur_prov = str(metrics.get("data_provenance") or "").upper().strip()
    if not cur_prov or cur_prov == "UNKNOWN_PROVENANCE":
        if metrics.get("tbt_verified"):
            metrics["data_provenance"] = "REAL_LIVE_TBT"
        elif resolved_live_source or isinstance(quotes_map, dict) and quotes_map:
            metrics["data_provenance"] = "REAL_LIVE_WS"

    try:
        from engine.alert_identity import canonical_alert_symbol
        from engine.feature_bus import INDEX_CONSTITUENT_WEIGHTS, compute_constituent_lead_lag

        clean = canonical_alert_symbol(sym).upper()
        if clean in INDEX_CONSTITUENT_WEIGHTS:
            lead = compute_constituent_lead_lag(clean, quotes_map=quotes_map)
            if isinstance(lead, dict) and lead.get("status") in ("AVAILABLE", "CAS_FROZEN"):
                alert.details["constituent_lead_lag"] = lead
                enriched["constituent_lead_lag"] = lead
    except Exception as exc_lead:
        logger.debug("[SignalEnrichment] Constituent lead-lag skipped: %s", exc_lead)

    # Ensure prev_close telemetry is populated from quotes_map or df_5m when absent

    if not metrics.get("prev_close"):
        resolved_pc = 0.0
        if isinstance(quotes_map, dict):
            from engine.alert_identity import canonical_alert_symbol

            c_sym = canonical_alert_symbol(sym).upper()
            q_candidates = (
                quotes_map.get(sym),
                quotes_map.get(c_sym),
                quotes_map.get(f"NSE:{c_sym}"),
                quotes_map.get(f"BSE:{c_sym}"),
                quotes_map.get(f"NSE:{c_sym}-INDEX"),
                quotes_map.get(f"BSE:{c_sym}-INDEX"),
            )
            for q_obj in q_candidates:
                if q_obj is None:
                    continue
                pc_raw = (
                    q_obj.get("prev_close") or q_obj.get("previous_close")
                    if isinstance(q_obj, dict)
                    else getattr(q_obj, "prev_close", None)
                )
                if pc_raw and float(pc_raw) > 0:
                    resolved_pc = float(pc_raw)
                    break
        if resolved_pc <= 0 and df_5m is not None and len(df_5m) >= 2:
            close_col_pc = (
                "Close"
                if "Close" in df_5m.columns
                else ("close" if "close" in df_5m.columns else None)
            )
            if close_col_pc is not None:
                try:
                    dates = df_5m.index.normalize() if hasattr(df_5m.index, "normalize") else None
                    if dates is not None and len(dates.unique()) >= 2:
                        prev_day = dates.unique()[-2]
                        prev_closes = df_5m.loc[dates == prev_day, close_col_pc].dropna()
                        if len(prev_closes) > 0 and float(prev_closes.iloc[-1]) > 0:
                            resolved_pc = float(prev_closes.iloc[-1])
                except Exception as e_pc:
                    logger.debug(
                        f"[engine.signal_enrichment] Prev close fallback lookup failed: {e_pc}"
                    )
        if resolved_pc > 0:
            metrics["prev_close"] = round(resolved_pc, 2)
            enriched["prev_close"] = metrics["prev_close"]

    # Zero-REST 6-Factor Confluence Score enrichment from already-resolved alert metrics
    try:
        direction = str(getattr(alert, "direction", "") or "").upper()
        if direction in ("BULLISH", "BEARISH", "BUY", "SELL", "LONG", "SHORT"):
            from engine.confluence_engine import evaluate_confluence

            is_opt_enr = bool(
                getattr(alert, "contract_symbol", None)
                or getattr(alert, "strike", None)
                or getattr(alert, "option_type", None)
            )
            spot_cand = (
                getattr(alert, "underlying_spot", None)
                or metrics.get("underlying_spot")
                or metrics.get("spot")
                or (None if is_opt_enr else getattr(alert, "ltp", None))
            )
            spot_val = float(spot_cand or 0.0)
            if spot_val > 0:
                fb_dict = enriched.get("feature_bus") or {}
                vwap_val = (
                    getattr(alert, "vwap", None)
                    or metrics.get("vwap")
                    or metrics.get("underlying_vwap")
                    or (fb_dict.get("vwap") if isinstance(fb_dict, dict) else None)
                )
                rvol_val = (
                    getattr(alert, "effective_rvol", None)
                    or metrics.get("rvol")
                    or metrics.get("spot_rvol")
                    or metrics.get("rvol_ratio")
                    or metrics.get("volume_surge")
                    or (fb_dict.get("tod_rvol") if isinstance(fb_dict, dict) else None)
                    or (fb_dict.get("vol_ratio") if isinstance(fb_dict, dict) else None)
                )
                prev_close = metrics.get("prev_close")
                chg_pct = metrics.get("spot_change_pct") or metrics.get("change_pct")
                if chg_pct is None and prev_close and float(prev_close) > 0:
                    chg_pct = (spot_val - float(prev_close)) / float(prev_close) * 100.0
                    metrics["spot_change_pct"] = round(chg_pct, 2)

                # Backfill structural_spot_sl on option setups if missing at enrichment time
                if (
                    is_opt_enr
                    and getattr(alert, "structural_spot_sl", None) is None
                    and str(getattr(alert, "alert_type", "") or "").upper()
                    != "DEFINED_RISK_NEUTRAL"
                ):
                    atr_fb = float(
                        metrics.get("atr_5m") or metrics.get("atr_15m") or metrics.get("atr") or 0.0
                    )
                    fb_features = enriched.get("feature_bus") or {}
                    if atr_fb <= 0 and isinstance(fb_features, dict):
                        atr_fb = float(
                            fb_features.get("atr_5m")
                            or fb_features.get("atr_15m")
                            or (
                                fb_features.get("atr_14")
                                if str(fb_features.get("atr_timeframe") or "").lower()
                                not in ("day", "daily")
                                else 0.0
                            )
                            or 0.0
                        )
                    spot_dist = (
                        max(spot_val * 0.0035, min(spot_val * 0.012, atr_fb * 1.5))
                        if 0 < atr_fb < spot_val * 0.03
                        else spot_val * 0.0055
                    )
                    op_e = str(getattr(alert, "option_type", "") or "").upper()
                    is_bear_s = (op_e == "PE") or (
                        op_e != "CE" and direction in ("BEARISH", "SHORT", "SELL")
                    )
                    s_sl = (
                        round(spot_val + spot_dist, 2)
                        if is_bear_s
                        else round(spot_val - spot_dist, 2)
                    )
                    alert.structural_spot_sl = s_sl
                    if getattr(alert, "underlying_sl", None) is None:
                        alert.underlying_sl = s_sl
                    enriched["structural_spot_sl"] = s_sl
                oi_sig = getattr(alert, "order_flow_signals", None)
                oi_sig = oi_sig if isinstance(oi_sig, dict) else {}
                pre_open_gap = (
                    metrics.get("pre_open_gap_pct")
                    or alert.details.get("pre_open_gap_pct")
                    or getattr(alert, "gap_pct", None)
                )
                call_oi_chg = (
                    metrics.get("call_oi_change_pct")
                    or alert.details.get("call_oi_change_pct")
                    or oi_sig.get("call_oi_change_pct")
                )
                put_oi_chg = (
                    metrics.get("put_oi_change_pct")
                    or alert.details.get("put_oi_change_pct")
                    or oi_sig.get("put_oi_change_pct")
                )
                ms_sig = (
                    metrics.get("market_structure_signal")
                    or alert.details.get("market_structure_signal")
                    or getattr(alert, "setup_archetype", None)
                )
                if not ms_sig:
                    _atype_u = str(getattr(alert, "alert_type", "") or "").upper()
                    _archetype_ms = {
                        "LIQUIDITY_INVERSION": "LIQUIDITY_INVERSION",
                        "SMT_SWEEP": "LIQUIDITY_INVERSION",
                        "TURTLE_SOUP": "LIQUIDITY_INVERSION",
                        "SMC_ORDERBLOCK_RETEST": "ORDER_BLOCK_RETEST",
                        "BREAKOUT_RETEST": "BOS",
                        "OPTIONS_MOMENTUM": "BOS",
                        "GAMMA_BLAST": "BOS",
                        "INTRADAY_BREAKOUT_SPARK": "BOS",
                        "INTRADAY_BREAKDOWN_SPARK": "BOS",
                        "STRAT_2_1_2_BULLISH": "BOS",
                        "STRAT_2_1_2_BEARISH": "BOS",
                        "INDEX_MICRO_SCALP": "BOS",
                        "FNO_STOCK_MICRO_SCALP": "BOS",
                    }
                    ms_sig = _archetype_ms.get(_atype_u)

                sec_quad = metrics.get("rrg_quadrant") or metrics.get("sector_quadrant")
                if not sec_quad:
                    try:
                        from engine.option_resolver import is_index_symbol

                        if not is_index_symbol(clean_fb_sym):
                            from analysis.sector_rotation import get_stock_tailwind

                            tw_sec = get_stock_tailwind(sym, non_blocking=True)
                            sec_quad = getattr(tw_sec, "quadrant", None) if tw_sec else None
                    except Exception:
                        sec_quad = None

                c_rep = evaluate_confluence(
                    symbol=sym,
                    direction=direction,
                    ltp=spot_val,
                    vwap=float(vwap_val) if vwap_val else None,
                    rvol=float(rvol_val) if rvol_val else None,
                    change_pct=float(chg_pct) if chg_pct is not None else None,
                    pre_open_gap_pct=float(pre_open_gap) if pre_open_gap is not None else None,
                    sector_quadrant=sec_quad,
                    call_oi_change_pct=float(call_oi_chg) if call_oi_chg is not None else None,
                    put_oi_change_pct=float(put_oi_chg) if put_oi_chg is not None else None,
                    market_structure_signal=str(ms_sig) if ms_sig else None,
                    day_high=float(metrics["day_high"]) if metrics.get("day_high") else None,
                    day_low=float(metrics["day_low"]) if metrics.get("day_low") else None,
                    atr_5m=float(metrics["atr_5m"]) if metrics.get("atr_5m") else None,
                )
                metrics["confluence_score"] = round(c_rep.total_score, 1)
                metrics["confluence_qualified"] = c_rep.is_qualified
                alert.details["confluence_report"] = {
                    "score": round(c_rep.total_score, 1),
                    "qualified": c_rep.is_qualified,
                    "factors": [
                        {"name": f.name, "score": f.score, "status": f.status}
                        for f in c_rep.factors
                    ],
                }
                if not getattr(alert, "confluence_alignment", None):
                    alert.confluence_alignment = (
                        "HIGH_CONFLUENCE" if c_rep.is_qualified else "PARTIAL_CONFLUENCE"
                    )
                enriched["confluence_score"] = round(c_rep.total_score, 1)
    except Exception as exc_conf:
        logger.debug("[SignalEnrichment] Confluence enrichment skipped: %s", exc_conf)

    # Hydrate causal OHLCV regime/structure + IV-surface features for MetaLabeler & DecisionSnapshot
    try:
        if df_5m is not None and len(df_5m) >= 20:
            _cols_l = {str(col).lower(): col for col in df_5m.columns}
            if {"high", "low", "close"}.issubset(_cols_l.keys()):
                import numpy as np
                import pandas as pd
                from analysis.technical import choppiness_index

                _c = df_5m[_cols_l["close"]].astype(float)
                _h = df_5m[_cols_l["high"]].astype(float)
                _l = df_5m[_cols_l["low"]].astype(float)
                _tr = np.maximum(
                    _h - _l, np.maximum((_h - _c.shift(1)).abs(), (_l - _c.shift(1)).abs())
                )
                _atr = _tr.rolling(14, min_periods=5).mean().replace(0, np.nan)
                _chop = choppiness_index(
                    df_5m.rename(columns={v: k for k, v in _cols_l.items()}), period=14
                )
                if not _chop.empty and pd.notna(_chop.iloc[-1]):
                    metrics.setdefault("chop_14", round(float(_chop.iloc[-1]), 2))
                if len(_c) >= 13:
                    _net_mv = abs(float(_c.iloc[-1] - _c.iloc[-13]))
                    _path_mv = float(_c.diff().abs().iloc[-12:].sum())
                    metrics.setdefault("er_12", round(min(1.0, _net_mv / max(_path_mv, 1e-6)), 4))
                if len(_c) >= 15 and _atr.iloc[-1] and float(_atr.iloc[-1]) > 0:
                    _up = _h.diff()
                    _dn = -_l.diff()
                    _pdm = (
                        pd.Series(np.where((_up > _dn) & (_up > 0), _up, 0.0), index=_c.index)
                        .ewm(alpha=1 / 14, adjust=False)
                        .mean()
                    )
                    _mdm = (
                        pd.Series(np.where((_dn > _up) & (_dn > 0), _dn, 0.0), index=_c.index)
                        .ewm(alpha=1 / 14, adjust=False)
                        .mean()
                    )
                    _dx = (100.0 * (_pdm - _mdm).abs() / (_pdm + _mdm).replace(0, np.nan)).fillna(
                        0.0
                    )
                    _adx = _dx.ewm(alpha=1 / 14, adjust=False).mean()
                    if pd.notna(_adx.iloc[-1]):
                        metrics.setdefault("adx_14", round(float(_adx.iloc[-1]), 2))
                _ema20 = _c.ewm(span=20, adjust=False).mean()
                _ema50 = _c.ewm(span=50, adjust=False).mean()
                if pd.notna(_atr.iloc[-1]) and float(_atr.iloc[-1]) > 0:
                    metrics.setdefault(
                        "htf_ema_diff_atr",
                        round(float((_ema20.iloc[-1] - _ema50.iloc[-1]) / float(_atr.iloc[-1])), 4),
                    )

        if metrics.get("vrp") is None or metrics.get("iv_atm") is None:
            from engine.iv_surface import get_cached_iv_surface

            _surf = get_cached_iv_surface(sym, non_blocking=True, persist=False)
            if _surf is not None and getattr(_surf, "status", "") == "AVAILABLE":
                if getattr(_surf, "atm_iv_30d", None) is not None:
                    metrics.setdefault("iv_atm", float(_surf.atm_iv_30d))
                if getattr(_surf, "vrp", None) is not None:
                    metrics.setdefault("vrp", float(_surf.vrp))
                if getattr(_surf, "skew_25d", None) is not None:
                    metrics.setdefault("iv_skew_25d", float(_surf.skew_25d))
    except Exception as exc_hyd:
        logger.debug("[SignalEnrichment] Causal microstructure/IV hydration skipped: %s", exc_hyd)

    # Standardize typed 4-pillar, horizon, and effective-dated CAS metadata
    try:
        schema_info = normalize_alert_metrics_schema(alert, df_5m=df_5m)
        enriched["typed_schema"] = schema_info
    except Exception as exc_schema:
        logger.debug("[SignalEnrichment] Typed schema normalization skipped: %s", exc_schema)

    return enriched


def normalize_alert_metrics_schema(
    alert: Any,
    *,
    df_5m: Optional[Any] = None,
    horizon: Optional[str] = None,
) -> dict[str, Any]:
    """Attach canonical horizon, 4-pillar typed telemetry, and effective-dated CAS status."""
    from config.constants import IST
    from engine.horizon_policy import resolve_horizon_spec

    metrics = getattr(alert, "metrics", None)
    if not isinstance(metrics, dict):
        metrics = {}
        try:
            alert.metrics = metrics
        except (AttributeError, TypeError) as exc_set_m:
            logger.debug(f"[signal_enrichment] Alert metrics assignment skipped: {exc_set_m}")

    sym = str(getattr(alert, "symbol", "") or "").upper()
    tf = str(metrics.get("timeframe") or getattr(alert, "timeframe", "") or "")
    h_raw = horizon or metrics.get("horizon")
    if not h_raw:
        raw_th = getattr(alert, "time_horizon", None)
        if tf and (not raw_th or str(raw_th).upper() == "INTRADAY"):
            h_raw = None
        else:
            h_raw = raw_th
    h_spec = resolve_horizon_spec(
        horizon=str(h_raw) if h_raw else None,
        timeframe=tf or None,
        alert_type=str(getattr(alert, "alert_type", "") or ""),
    )

    metrics.setdefault("horizon", h_spec.horizon)
    metrics.setdefault("is_intraday", h_spec.is_intraday)
    metrics.setdefault("target_cap_mode", h_spec.target_cap_mode)
    metrics.setdefault("horizon_min_dte", h_spec.min_dte)

    # Multi-bar / MTF context & location enrichment if bars provided and not yet evaluated
    if df_5m is not None and len(df_5m) >= 12 and "htf_bias" not in metrics:
        try:
            from engine.mtf_context_engine import evaluate_mtf_hierarchy

            eod_df = None
            try:
                from engine.eod_store import get_eod_df

                eod_df = get_eod_df(sym, days=60)
            except Exception:
                eod_df = None
            df_1m_ram = None
            try:
                from engine.market_matrix import get_market_matrix

                cand_1m = get_market_matrix().get_candles_df(
                    sym.split(":")[-1].strip().upper(),
                    timeframe="1m",
                    limit=60,
                    fallback_to_warehouse=False,
                )
                if cand_1m is not None and len(cand_1m) >= 5:
                    df_1m_ram = cand_1m
            except Exception as exc_1m:
                logger.debug(f"[signal_enrichment] 1m RAM lookup skipped: {exc_1m}")
            hier = evaluate_mtf_hierarchy(
                htf_df=eod_df,
                mtf_df=df_5m,
                ltf_df=df_1m_ram,
                symbol=sym,
                direction=str(getattr(alert, "direction", "AUTO") or "AUTO"),
                ltp=float(
                    getattr(alert, "underlying_spot", 0.0) or getattr(alert, "ltp", 0.0) or 0.0
                ),
            )
            metrics.setdefault("htf_bias", hier.htf_bias)
            metrics.setdefault("dealing_zone", hier.dealing_zone)
            metrics.setdefault("context_aligned", hier.context_aligned)
            if hier.mtf_location_tags and not metrics.get("structural_location"):
                metrics["structural_location"] = list(hier.mtf_location_tags)
            metrics.setdefault("follow_through_verified", hier.follow_through_verified)
            metrics.setdefault(
                "same_frame_mtf_fallback", bool(getattr(hier, "same_frame_fallback", False))
            )
            if hier.pillars and not metrics.get("confluence_pillars"):
                metrics["confluence_pillars"] = list(hier.pillars)
        except (ImportError, ValueError, TypeError, AttributeError) as exc_hier:
            logger.debug(f"[signal_enrichment] Hierarchical schema normalization note: {exc_hier}")

    # Effective-dated CAS / Expiry VWAP window guard (strictly inactive before Dec 7, 2026)
    try:
        from engine.cas_dispersion import assess_expiry_vwap_tracking

        exp_dt = _extract_expiry_date(alert)
        now_dt = datetime.now(IST)
        is_exp = bool(exp_dt is not None and exp_dt == now_dt.date())
        spot_val = float(
            metrics.get("underlying_spot")
            or getattr(alert, "underlying_spot", 0.0)
            or getattr(alert, "ltp", 0.0)
            or 0.0
        )
        if is_exp and spot_val > 0:
            cas_rep = assess_expiry_vwap_tracking(
                sym,
                spot=spot_val,
                bars_intraday=df_5m,
                as_of=now_dt,
                is_expiry=True,
                gex_pin_strike=metrics.get("gex_call_wall") or metrics.get("gex_put_wall"),
            )
            metrics["cas_expiry_vwap"] = cas_rep
    except (ImportError, ValueError, TypeError, AttributeError) as exc_cas:
        logger.debug(f"[signal_enrichment] CAS expiry VWAP attachment skipped: {exc_cas}")

    # Orthogonal Alpha Producers (causal, zero-REST, null-honest when unavailable):
    # vpin_toxicity, charm_decay_pressure, and iv_skew_25d for PurgedMetaModel v2
    if df_5m is not None and len(df_5m) >= 20 and metrics.get("vpin_toxicity") is None:
        try:
            vol_col = (
                "Volume"
                if "Volume" in df_5m.columns
                else ("volume" if "volume" in df_5m.columns else None)
            )
            if vol_col and float(df_5m[vol_col].sum()) > 0:
                from analysis.order_flow import compute_vpin

                vpin_res = compute_vpin(sym, df_5m)
                if vpin_res and vpin_res.vpin is not None:
                    metrics.setdefault("vpin_toxicity", round(float(vpin_res.vpin), 4))
                    metrics.setdefault("vpin", round(float(vpin_res.vpin), 4))
                    metrics.setdefault("vpin_source", "OHLCV_VPIN")
        except Exception as exc_vpin:
            logger.debug("[SignalEnrichment] VPIN extraction skipped: %s", exc_vpin)
    if metrics.get("vpin_toxicity") is None and metrics.get("vpin_bar") is not None:
        metrics["vpin_toxicity"] = metrics["vpin_bar"]
        metrics.setdefault("vpin", metrics["vpin_bar"])
        metrics.setdefault("vpin_source", "BAR_CLV_PROXY")

    if metrics.get("charm_decay_pressure") is None and bool(
        getattr(alert, "contract_symbol", None)
        or getattr(alert, "strike", None)
        or getattr(alert, "option_type", None)
    ):
        try:
            exp_d = _extract_expiry_date(alert)
            dte_val = metrics.get("dte")
            if dte_val is None and exp_d is not None:
                dte_val = max(0, (exp_d - datetime.now(IST).date()).days)
            theta_v = abs(float(metrics.get("theta") or 0.0))
            delta_v = abs(float(metrics.get("delta") or metrics.get("opt_delta") or 0.0))
            prem_v = float(
                getattr(alert, "option_premium", None)
                or getattr(alert, "trigger_level", None)
                or getattr(alert, "ltp", 0.0)
                or 0.0
            )
            if theta_v > 0 and prem_v > 0:
                d_eff = max(0.25, float(dte_val if dte_val is not None else 1.0))
                metrics["charm_decay_pressure"] = round(min(1.0, (theta_v / prem_v) / d_eff), 4)
            elif delta_v > 0 and dte_val is not None:
                d_eff = max(0.25, float(dte_val) * 4.0)
                metrics["charm_decay_pressure"] = round(
                    min(1.0, (delta_v * max(0.1, 1.0 - delta_v)) / d_eff), 4
                )
            elif dte_val is not None:
                metrics["charm_decay_pressure"] = round(1.0 / max(1.0, float(dte_val)), 4)
        except Exception as exc_chm:
            logger.debug("[SignalEnrichment] Charm decay pressure skipped: %s", exc_chm)

    if metrics.get("iv_skew_25d") is None:
        try:
            det_d = getattr(alert, "details", {}) or {}
            cand_skew = (
                metrics.get("skew_25d")
                or metrics.get("iv_skew")
                or (det_d.get("skew_25d") if isinstance(det_d, dict) else None)
            )
            if cand_skew is None:
                p25 = metrics.get("iv_25d_put") or metrics.get("put_iv_25d")
                c25 = metrics.get("iv_25d_call") or metrics.get("call_iv_25d")
                atm_iv = metrics.get("atm_iv") or metrics.get("iv")
                if not atm_iv and metrics.get("atm_call_iv") and metrics.get("atm_put_iv"):
                    atm_iv = (float(metrics["atm_call_iv"]) + float(metrics["atm_put_iv"])) / 2.0
                if p25 and c25 and atm_iv and float(atm_iv) > 0:
                    from engine.iv_surface import calculate_25delta_skew

                    cand_skew = calculate_25delta_skew(float(p25), float(c25), float(atm_iv))
            if cand_skew is None:
                spot_sk = float(
                    getattr(alert, "underlying_spot", 0.0)
                    or metrics.get("underlying_spot")
                    or metrics.get("spot")
                    or 0.0
                )
                if spot_sk > 0:
                    from market.oc_manager import get_oc_manager
                    from market.options import compute_options_iv_skew

                    cached_chain = get_oc_manager().get_cached_chain(sym)
                    if cached_chain:
                        sk_info = compute_options_iv_skew(cached_chain, spot_sk, underlying=sym)
                        if isinstance(sk_info, dict) and sk_info.get("skew_25d") is not None:
                            cand_skew = sk_info.get("skew_25d")
            if cand_skew is None:
                try:
                    from engine.iv_surface import (
                        build_iv_surface_from_warehouse,
                        get_cached_iv_surface,
                    )

                    iv_snap = get_cached_iv_surface(sym, non_blocking=True, persist=False)
                    if getattr(iv_snap, "status", "") != "AVAILABLE" and bool(
                        getattr(alert, "replay_mode", False)
                    ):
                        iv_snap = build_iv_surface_from_warehouse(sym, persist=False)
                    if getattr(iv_snap, "status", "") == "AVAILABLE":
                        if getattr(iv_snap, "skew_25d", None) is not None:
                            cand_skew = iv_snap.skew_25d
                        if (
                            getattr(iv_snap, "term_structure_slope", None) is not None
                            and metrics.get("iv_term_structure_slope") is None
                        ):
                            metrics["iv_term_structure_slope"] = round(
                                float(iv_snap.term_structure_slope), 4
                            )
                        if getattr(iv_snap, "vrp", None) is not None and metrics.get("vrp") is None:
                            metrics["vrp"] = round(float(iv_snap.vrp), 4)
                except Exception as exc_ivs:
                    logger.debug("[SignalEnrichment] Warehouse IV surface skipped: %s", exc_ivs)
            if cand_skew is not None:
                metrics["iv_skew_25d"] = round(float(cand_skew), 4)
        except Exception as exc_skw:
            logger.debug("[SignalEnrichment] IV skew extraction skipped: %s", exc_skw)

    # Causal exchange ban / MWPL / physical-settlement / RBI event-window risk telemetry (offline cache only)
    if metrics.get("event_shield_level") is None:
        try:
            from engine.event_risk_shield import evaluate_symbol_event_shield

            sh_res = evaluate_symbol_event_shield(sym, include_network_calendar=False)
            if isinstance(sh_res, dict) and sh_res.get("shield_level"):
                sh_level = str(sh_res["shield_level"])
                metrics["event_shield_level"] = sh_level
                metrics.setdefault(
                    "event_risk_elevated",
                    sh_level in ("ELEVATED_EVENT_RISK", "BLOCK_FRESH_ENTRY"),
                )
                metrics.setdefault(
                    "physical_delivery_quarantine",
                    bool(sh_res.get("physical_delivery_quarantine", False)),
                )
                if sh_res.get("lot_scale") is not None:
                    metrics.setdefault("event_lot_scale", float(sh_res["lot_scale"]))
                fno_ban_d = sh_res.get("fno_ban")
                if isinstance(fno_ban_d, dict):
                    if fno_ban_d.get("status"):
                        metrics.setdefault("fno_ban_status", str(fno_ban_d["status"]))
                    if fno_ban_d.get("mwpl_utilization_pct") is not None:
                        metrics.setdefault(
                            "mwpl_utilization_pct",
                            float(fno_ban_d["mwpl_utilization_pct"]),
                        )
                if not isinstance(getattr(alert, "details", None), dict):
                    alert.details = {}
                alert.details.setdefault("event_shield", sh_res)
        except Exception as exc_sh:
            logger.debug("[SignalEnrichment] Event risk shield hydration skipped: %s", exc_sh)

    metrics.setdefault("data_provenance", str(metrics.get("provenance") or "UNKNOWN_PROVENANCE"))
    return {
        "horizon": metrics.get("horizon"),
        "is_intraday": metrics.get("is_intraday"),
        "htf_bias": metrics.get("htf_bias"),
        "structural_location": metrics.get("structural_location"),
        "data_provenance": metrics.get("data_provenance"),
    }


def preflight_fno_setup_margin(alert: Any, *, broker: Any = None) -> dict[str, Any]:
    """Run live rate-gated multi-order margin preflight when F&O contract + auth session exist.

    Never fabricates margin estimates offline: reports UNAVAILABLE if unauthenticated.
    """
    if not isinstance(getattr(alert, "details", None), dict):
        alert.details = {}

    stage = str(getattr(alert, "stage", "") or "").upper()
    contract = str(getattr(alert, "contract_symbol", "") or "").strip()
    if stage not in ("PRIMED", "IGNITED") or not contract:
        return {"status": "SKIPPED", "reason": "NOT_STAGED_FNO_CONTRACT"}

    entry_px = float(getattr(alert, "trigger_level", 0.0) or getattr(alert, "ltp", 0.0) or 0.0)
    if entry_px <= 0:
        return {"status": "SKIPPED", "reason": "MISSING_PRICE"}

    brk = broker
    if brk is None:
        try:
            from brokers.session import get_execution_broker

            brk = get_execution_broker()
        except Exception as exc_brk:
            logger.debug("[SignalEnrichment] Execution broker lookup error: %s", exc_brk)
            brk = None

    if (
        brk is None
        or not hasattr(brk, "check_order_margin")
        or not getattr(brk, "_access_token", None)
    ):
        res = {"status": "UNAVAILABLE", "reason": "NO_AUTHENTICATED_MARGIN_BROKER"}
        alert.details["margin_preflight"] = res
        return res

    from market.instruments import get_fno_lot_size

    exp_date = _extract_expiry_date(alert)
    lot = max(
        1, int(get_fno_lot_size(str(getattr(alert, "symbol", "")), expiry_date=exp_date) or 1)
    )
    side = "SELL" if "SELL" in str(getattr(alert, "action", "") or "").upper() else "BUY"

    orders_payload: list[dict[str, Any]] = []
    plan = getattr(alert, "actionable_plan", None)
    spread_legs = plan.get("spread_legs") if isinstance(plan, dict) else None
    if isinstance(spread_legs, list) and spread_legs:
        for leg in spread_legs:
            if not isinstance(leg, dict) or not leg.get("contract_symbol"):
                continue
            orders_payload.append(
                {
                    "symbol": str(leg["contract_symbol"]),
                    "qty": int(leg.get("qty") or lot),
                    "side": str(leg.get("side") or "BUY").upper(),
                    "product_type": str(leg.get("product_type") or "MARGIN"),
                    "price": float(leg.get("price") or 0.0),
                }
            )

    if not orders_payload:
        orders_payload = [
            {
                "symbol": contract,
                "qty": lot,
                "side": side,
                "product_type": "INTRADAY",
                "price": entry_px,
            }
        ]

    try:
        res = brk.check_order_margin(orders_payload)
        if not isinstance(res, dict):
            res = {"status": "UNAVAILABLE", "reason": "INVALID_MARGIN_RESPONSE"}
    except Exception as exc_m:
        logger.debug("[SignalEnrichment] Multi-order margin check error: %s", exc_m)
        res = {"status": "DEGRADED", "reason": str(exc_m)}

    alert.details["margin_preflight"] = res
    return res
