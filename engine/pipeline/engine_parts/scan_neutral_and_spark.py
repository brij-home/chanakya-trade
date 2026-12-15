"""
engine/pipeline/engine_parts/scan_neutral_and_spark.py — Defined-risk neutral, alpha sleeves, pairs, precursor & intraday spark.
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
    from datetime import datetime
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineScanNeutralSparkMixin:
    def scan_defined_risk_neutral(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        chains_map: Optional[dict[str, Any]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
        targets: Optional[list[str]] = None,
    ) -> list[AutoAlert]:
        """

        Scans benchmark indices and low-beta equities for range-bound Iron Condor

        defined-risk income setups during low VIX / low ADX consolidation regimes.

        """

        from engine.detection_context import build_detection_context

        from engine.detectors.defined_risk_neutral import detect_defined_risk_neutral

        from market.indices import get_vix

        live_vix = None
        try:
            live_vix = get_vix()
        except Exception:
            live_vix = None

        if targets is not None:
            scan_targets = list(targets)
            idx_scan_targets = [
                s
                for s in scan_targets
                if self._clean_sym(s)
                in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
            ]
            eq_scan_targets = [s for s in scan_targets if s not in idx_scan_targets]
        else:
            from engine.pipeline.universe_scheduler import resolve_active_scan_indices

            idx_scan_targets = resolve_active_scan_indices(getattr(self, "_watched_indices", None))
            eq_scan_targets = []

            if (
                aae_facade().get_discovery_policy().allows("FNO_STOCK")
                and hasattr(self, "watched_equities")
                and self.watched_equities
            ):
                eq_candidates = self._get_focused_equity_universe(
                    quotes_map, bucket="neutral_range_candidates", cap=35
                )
                if quotes_map:

                    def _v_neutral_score(sym: str) -> float:
                        q = (
                            quotes_map.get(f"NSE:{sym}")
                            or quotes_map.get(f"BSE:{sym}")
                            or quotes_map.get(sym)
                        )
                        if not q:
                            return 999.0
                        chg = abs(float(getattr(q, "change_pct", 0.0) or 0.0))
                        vol = float(getattr(q, "volume", 0.0) or 0.0)
                        ltp_q = float(
                            getattr(q, "last_price", 0.0) or getattr(q, "ltp", 0.0) or 0.0
                        )
                        turnover_cr = (ltp_q * vol) / 1e7 if (ltp_q > 0 and vol > 0) else 0.0
                        liq_bonus = 0.4 if (vol >= 200000 or turnover_cr >= 25.0) else 1.0
                        return chg * liq_bonus

                    eq_candidates.sort(key=_v_neutral_score, reverse=False)
                for eq_s in eq_candidates[:15]:
                    if eq_s not in idx_scan_targets and eq_s not in eq_scan_targets:
                        eq_scan_targets.append(eq_s)

        with self._lock:
            _active_dir_syms = {
                self._clean_sym(a.symbol)
                for a in self._alerts
                if a.is_active
                and not a.is_invalidated
                and not a.is_archived
                and str(getattr(a, "direction", "") or "").upper() in ("BULLISH", "BEARISH")
                and str(getattr(a, "stage", "") or "").upper()
                not in (
                    "EARLY_WARNING",
                    "STALK",
                    "INVALIDATED",
                    "COMPLETED",
                    "EXPIRED",
                    "CANCELLED",
                    "RUNNER_EXIT",
                    "TIME_STOP_EXIT",
                    "TIME_STOP_SCRATCH",
                )
            }

        def _eval_neutral(sym: str) -> list[AutoAlert]:
            try:
                exch = self.resolve_symbol_exchange(sym)
                clean = self._clean_sym(sym)
                is_idx = clean in (
                    "NIFTY",
                    "BANKNIFTY",
                    "FINNIFTY",
                    "MIDCPNIFTY",
                    "SENSEX",
                    "BANKEX",
                )
                now_ist_t = aae_facade().datetime.now(IST).time()
                in_0dte_trinity_win = (
                    is_idx
                    and aae_facade().datetime.strptime("10:15", "%H:%M").time()
                    <= now_ist_t
                    <= aae_facade().datetime.strptime("10:35", "%H:%M").time()
                )
                is_active_dir = clean in _active_dir_syms
                if is_active_dir and not in_0dte_trinity_win:
                    return []
                if not is_idx:
                    from engine.position_sizer import get_lot_size

                    if (get_lot_size(clean) or 1) <= 1:
                        return []
                from engine.detection_context import resolve_detector_daily_and_chain

                df_5m = self._pick_df(ohlcv_map, f"{sym}:5m", f"{clean}:5m")
                if (df_5m is None or len(df_5m) < 12) and ohlcv_map is None and is_idx:
                    try:
                        df_5m = self._get_shared_intraday_df(
                            clean, exch, interval="5m", days=3, min_bars=12, is_test_env=False
                        )
                    except Exception:
                        df_5m = None

                df_15m = self._pick_df(ohlcv_map, f"{sym}:15m", f"{clean}:15m", clean)
                if (df_15m is None or len(df_15m) < 10) and is_idx and df_5m is not None:
                    from market.ohlcv_utils import resample_5m_to_15m

                    df_15m = resample_5m_to_15m(df_5m, min_bars=10) or df_15m
                if (df_15m is None or len(df_15m) < 10) and ohlcv_map is None:
                    if not self._pool_has_budget(2.0):
                        return []
                    df_15m = self._get_shared_intraday_df(
                        clean, exch, interval="15m", days=5, min_bars=10, is_test_env=False
                    )
                if (df_15m is None or len(df_15m) < 10) and ohlcv_map is not None and not is_idx:
                    return []
                if (
                    is_idx
                    and (df_15m is None or len(df_15m) < 10)
                    and (df_5m is None or len(df_5m) < 12)
                ):
                    return []
                df_daily, chain = resolve_detector_daily_and_chain(
                    sym, clean, exch, is_idx=is_idx, ohlcv_map=ohlcv_map, chains_map=chains_map
                )
                fallback_close = (
                    float(df_15m["close"].iloc[-1])
                    if df_15m is not None and len(df_15m) > 0
                    else 0.0
                )
                ltp = self.resolve_quote_ltp(
                    sym, quotes_map=quotes_map, fallback_close=fallback_close
                )
                if ltp <= 0:
                    return []
                prev_close = None
                if quotes_map:
                    q = quotes_map.get(f"{exch}:{sym}") or quotes_map.get(sym)
                    if q:
                        prev_close = getattr(q, "prev_close", None)
                ctx = build_detection_context(
                    symbol=f"{exch}:{sym}",
                    exchange=exch,
                    segment="FNO_INDEX" if is_idx else "FNO_STOCK",
                    ltp=ltp,
                    prev_close=prev_close,
                    candles_5m=df_5m,
                    candles_15m=df_15m,
                    candles_daily=df_daily,
                    option_chain=chain,
                    vix=live_vix,
                )

                alert = detect_defined_risk_neutral(ctx, trinity_only=is_active_dir)
                return [alert] if alert else []
            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Defined risk neutral error on {sym}: {e}")
                return []

        neutral_alerts: list[AutoAlert] = []
        if idx_scan_targets:
            neutral_alerts.extend(
                self._run_nonblocking_symbol_pool(
                    idx_scan_targets,
                    _eval_neutral,
                    timeout_sec=15.0,
                    label="Defined risk neutral index",
                    max_workers=min(4, max(1, len(idx_scan_targets))),
                )
            )
        if eq_scan_targets and self._pool_has_budget(2.5):
            neutral_alerts.extend(
                self._run_nonblocking_symbol_pool(
                    eq_scan_targets,
                    _eval_neutral,
                    timeout_sec=12.0,
                    label="Defined risk neutral",
                    max_workers=6,
                )
            )
        return neutral_alerts

    def _get_alpha_bus_consumer(self) -> Any:
        from alpha.live_bridge import AlphaEventBusConsumer

        if self._alpha_bus_consumer is None:
            consumer = AlphaEventBusConsumer()
            consumer.attach()
            self._alpha_bus_consumer = consumer
        return self._alpha_bus_consumer

    def scan_alpha_sleeves(
        self,
        *,
        artifact: Optional[Any] = None,
        as_of: Optional[datetime] = None,
    ) -> list[AutoAlert]:
        """
        Evaluate Phase-C-promoted quantitative alpha sleeves consuming from `MarketEventBus`.

        Strictly governed by per-sleeve feature flags (`ALPHA_SLEEVE_<NAME>_ENABLED=false`
        by default) and Phase C OOS Profit Factor >= 1.35 promotion status (SHADOW-only).
        """
        from alpha.live_bridge import KNOWN_ALPHA_SLEEVES, is_alpha_sleeve_flag_enabled

        if not any(is_alpha_sleeve_flag_enabled(s) for s in KNOWN_ALPHA_SLEEVES):
            return []

        consumer = self._get_alpha_bus_consumer()
        candidates = consumer.evaluate_enabled_sleeves(artifact=artifact, as_of=as_of)
        found: list[AutoAlert] = []
        now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        for cand in candidates:
            ltp_val = float(cand.get("ltp") or 0.0)
            if ltp_val <= 0:
                continue
            alert = aae_facade().AutoAlert(
                alert_id=str(cand["alert_id"]),
                alert_type=f"ALPHA_{cand['sleeve']}",
                stage="EARLY_WARNING",
                symbol=str(cand["symbol"]),
                exchange=str(cand.get("exchange", "NFO")),
                direction="NEUTRAL",
                headline=f"ALPHA [{cand['sleeve']}] {cand['symbol']} {cand['structure']} (SHADOW)",
                summary=str(cand.get("rationale", "")),
                ltp=ltp_val,
                trigger_level=ltp_val,
                target_level=ltp_val,
                stop_loss=ltp_val,
                confidence=int(round(float(cand.get("edge_score", 0.5)) * 100)),
                created_at=now_iso,
                is_live=True,
                environment="SHADOW",
                market_status="LIVE",
                time_horizon="EXPIRY_SWING",
                metrics={
                    "sleeve": cand["sleeve"],
                    "structure": cand["structure"],
                    "vehicle": cand["vehicle"],
                    "edge_score": cand["edge_score"],
                    "execution_mode_scope": cand.get("execution_mode_scope", "SHADOW_ONLY"),
                },
            )
            if self.record_alert(alert):
                found.append(alert)
        return found

    @discovery_desk("CASH")
    def scan_pairs_arbitrage(self, quotes_map: Optional[dict[str, Any]] = None) -> list[AutoAlert]:
        """

        Scans institutional cointegrated equity pairs for statistical mispricing

        and mean-reverting spread divergence (|Z| >= 2.0).

        """

        from engine.detection_context import build_detection_context

        from engine.detectors.pairs_arbitrage import detect_pairs_arbitrage

        from engine.pairs import KNOWN_PAIRS, analyze_pair

        found: list[AutoAlert] = []

        for stock_a, stock_b in KNOWN_PAIRS:
            try:
                analysis = analyze_pair(stock_a, stock_b)

                if (
                    not analysis
                    or analysis.signal == "NO_SIGNAL"
                    or abs(analysis.spread_zscore) < 2.0
                ):
                    continue

                # The primary execution vehicle is the long leg of the mean-reverting spread

                target_stock = stock_a if analysis.signal == "LONG_A_SHORT_B" else stock_b

                target_sym = f"NSE:{target_stock}"

                fallback_close = getattr(
                    analysis,
                    "last_close_a" if target_stock == stock_a else "last_close_b",
                    0.0,
                )

                ltp = self.resolve_quote_ltp(
                    target_sym, quotes_map=quotes_map, fallback_close=fallback_close
                )

                if ltp <= 0:
                    logger.warning(
                        f"[AutoAlertEngine] Pairs arbitrage skipped for {stock_a}/{stock_b}: "
                        f"Cannot resolve authentic LTP for {target_stock}. Zero dummy price fallback strictly enforced."
                    )

                    continue

                ctx = build_detection_context(
                    symbol=target_sym,
                    exchange="NSE",
                    segment="FNO_STOCK",
                    ltp=ltp,
                )

                alert = detect_pairs_arbitrage(ctx, pair_override=analysis)

                if alert and self.record_alert(alert):
                    found.append(alert)

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Pairs arbitrage error on {stock_a}/{stock_b}: {e}")

        return found

    def scan_precursor_radars(
        self,
        segment: str = "ALL",
        top_n: int = 8,
        universe: Optional[list[str]] = None,
        quotes_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """Scans liquid universe across F&O, Cash Equities, and Indices for high-conviction pre-ignition candidates."""

        from engine.precursor_radar import precursor_radar

        found: list[AutoAlert] = []

        try:
            candidates = precursor_radar.scan_precursors(
                universe=universe, segment=segment, top_n=top_n, quotes_map=quotes_map
            )

            for c in candidates:
                if c.conviction_score >= 80:
                    now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

                    alert_id = aae_facade().generate_alert_id(c.symbol, "PRECURSOR_RADAR")

                    seg_tag = f"[{c.segment}]"

                    headline = f"⚡ PRECURSOR RADAR {seg_tag}: {c.symbol} Coiling at ₹{c.ltp:,.1f} ({c.conviction_score}/100)"

                    summary = f"{seg_tag} Pre-ignition coiling: {'; '.join(c.matched_factors[:2])}. Entry: {c.entry_range}."

                    # Provenance & Session gate: mark as TEST if LTP is zero/mock; EOD_SCAN if session closed

                    from market.calendar import is_market_open

                    is_mkt_open = is_market_open(c.exchange or "NSE")

                    is_authentic_pr = bool(
                        c.ltp and c.ltp > 0 and not getattr(c, "_is_mock", False)
                    )

                    pr_env = (
                        "LIVE"
                        if (is_authentic_pr and is_mkt_open)
                        else ("EOD_SCAN" if not is_mkt_open else "TEST")
                    )

                    pr_live = is_authentic_pr

                    blueprint = aae_facade().ActionableBlueprint(
                        action="BUY",
                        entry_range=c.entry_range,
                        trigger_level=c.coiling_pivot_high or c.ltp,
                        invalidation_stop=c.stop_loss,
                        target_1=c.target_1,
                        target_2=c.target_2,
                        risk_reward=c.risk_reward,
                        no_chase_boundary=round((c.coiling_pivot_high or c.ltp) * 1.018, 2),
                        execution_style="LIMIT_ON_PULLBACK",
                        lot_size=1,
                        when_to_buy=c.when_to_buy,
                        when_to_wait=c.when_to_wait,
                        profit_rule=c.profit_rule,
                        segment=c.segment,
                    )

                    alert = aae_facade().AutoAlert(
                        alert_id=alert_id,
                        alert_type="PRECURSOR_RADAR",
                        stage="EARLY_WARNING",
                        symbol=c.symbol,
                        exchange=c.exchange,
                        direction=c.direction,
                        headline=headline,
                        summary=summary,
                        ltp=c.ltp,
                        trigger_level=c.coiling_pivot_high or c.ltp,
                        target_level=c.target_1,
                        stop_loss=c.stop_loss,
                        confidence=c.conviction_score,
                        created_at=now_iso,
                        is_live=pr_live,
                        environment=pr_env,
                        market_status="LIVE" if is_mkt_open else "SESSION_CLOSED",
                        time_horizon="SWING_SHORT",
                        metrics={
                            "conviction_score": c.conviction_score,
                            "segment": c.segment,
                            "prior_vol_ratio": c.prior_vol_ratio,
                            "squeeze_bars": c.squeeze_bars,
                            "sector_name": c.sector_name,
                            "rrg_quadrant": c.rrg_quadrant,
                            "matched_factors": c.matched_factors,
                            "closest_archetype": c.closest_archetype,
                        },
                        actionable_plan=blueprint.to_dict(),
                    )

                    if self.record_alert(alert):
                        found.append(alert)

        except Exception as e:
            logger.debug(f"[AutoAlertEngine] Precursor scan error: {e}")

        return found

    def scan_intraday_mover_sparks(
        self,
        quotes_map: Optional[dict[str, Any]] = None,
        targets: Optional[list[str]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
    ) -> list[AutoAlert]:
        """

        Scans liquid universe (Indices, F&O, Cash) for explosive intraday sparks (T-0 session moves).

        Detects BOTH:

          1. Bullish breakout sparks (surge >= +2.2%, holds above VWAP, RVOL >= 1.8x).

          2. Bearish breakdown sparks (drop <= -2.0%, breaks below VWAP, RVOL >= 1.8x).

        """

        from engine.detectors.intraday_spark import detect_intraday_mover_sparks

        if targets is not None:
            scan_universe = list(targets)
        else:
            scan_universe = self._get_focused_equity_universe(
                quotes_map, bucket="intraday_movers", cap=35
            )

        alerts = detect_intraday_mover_sparks(
            universe=scan_universe, quotes_map=quotes_map, ohlcv_map=ohlcv_map
        )

        found: list[AutoAlert] = []
        if alerts:
            alerts.sort(key=lambda a: float(getattr(a, "confidence", 0) or 0), reverse=True)
            pool_tls = getattr(self, "_pool_tls", None)
            outer_deadline = getattr(pool_tls, "deadline", None) if pool_tls is not None else None
            deadline = aae_facade().time.monotonic() + 8.0
            if outer_deadline is not None:
                deadline = min(deadline, outer_deadline - 1.0)
            for idx_a, a in enumerate(alerts):
                if idx_a > 0 and aae_facade().time.monotonic() >= deadline:
                    logger.debug(
                        f"[AutoAlertEngine] Intraday sparks recording budget reached after {idx_a}/{len(alerts)} alerts"
                    )
                    break
                if self.record_alert(a):
                    found.append(a)

        return found
