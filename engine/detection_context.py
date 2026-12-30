"""
engine/detection_context.py
────────────────────────────
Standardized Detection Context and Base Detector Protocol for ChanakyaTrade.

Institutional Intent:
1. Separation of Concerns: Decouples market data retrieval (REST/WebSocket/Cache)
   from detection mathematics and pattern recognition.
2. Functional Purity: Detectors receive an immutable DetectionContext and return
   AutoAlert instances without performing hidden network calls or side effects.
3. Deterministic Testing: Any detector can be verified in isolation with synthetic
   candles and quotes without monkeypatching external brokers.
4. Concurrency: Stateless detectors can be executed across thread pools safely.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Optional, Protocol, runtime_checkable

import pandas as pd

from config.constants import IST
from engine.alert_identity import canonical_alert_symbol
from engine.alert_model import AutoAlert

logger = logging.getLogger("chanakya.detectors.context")


@dataclass(frozen=True)
class DetectionContext:
    """
    Strongly-typed, immutable market snapshot provided to quantitative detectors.
    """

    symbol: str
    canonical_symbol: str
    exchange: str = "NSE"
    segment: str = "EQUITY"
    ltp: float = 0.0
    prev_close: Optional[float] = None
    vwap: Optional[float] = None
    day_high: Optional[float] = None
    day_low: Optional[float] = None
    candles_1m: Optional[pd.DataFrame] = None
    candles_3m: Optional[pd.DataFrame] = None
    candles_5m: Optional[pd.DataFrame] = None
    candles_15m: Optional[pd.DataFrame] = None
    candles_daily: Optional[pd.DataFrame] = None
    option_chain: Optional[list[dict[str, Any]]] = None
    rvol: Optional[float] = None
    vix: Optional[float] = None
    regime: Optional[Any] = None
    session_status: Optional[dict[str, bool]] = None
    timestamp: datetime = field(default_factory=lambda: datetime.now(IST))
    environment: str = "LIVE"
    extra_metrics: dict[str, Any] = field(default_factory=dict)
    prev_day_high: Optional[float] = None
    prev_day_low: Optional[float] = None

    @property
    def is_index(self) -> bool:
        """Determines if the canonical symbol represents a benchmark index."""
        from engine.option_resolver import is_index_symbol

        return is_index_symbol(self.canonical_symbol)

    @property
    def is_intraday_feed_fresh(self) -> bool:
        """
        Validates that intraday candles in this context are fresh (< 15 mins old during market hours).
        Prevents detectors from evaluating stale or lagging candle feeds.
        """
        df = self.candles_5m if self.candles_5m is not None else self.candles_15m
        if df is None or len(df) == 0:
            return True
        try:
            from market.calendar import is_market_open

            if not is_market_open(self.exchange):
                return True
            last_dt = df.index[-1]
            if hasattr(last_dt, "to_pydatetime"):
                last_dt = last_dt.to_pydatetime()
            if getattr(last_dt, "tzinfo", None) is not None:
                last_dt = last_dt.astimezone(IST).replace(tzinfo=None)
            now_dt = (
                self.timestamp.replace(tzinfo=None)
                if hasattr(self.timestamp, "replace")
                else datetime.now(IST).replace(tzinfo=None)
            )
            age_min = (now_dt - last_dt).total_seconds() / 60.0
            return age_min <= 15.0
        except Exception as e_fresh:
            logger.debug(f"[detection_context] Bar freshness check failed closed: {e_fresh}")
            return False

    @property
    def day_change_pct(self) -> float:
        """Percentage price change against previous session close."""
        if self.prev_close and self.prev_close > 0 and self.ltp > 0:
            return round(((self.ltp - self.prev_close) / self.prev_close) * 100.0, 2)
        return 0.0

    @property
    def bid_ask_spread_pct(self) -> Optional[float]:
        """Calculates bid-ask spread percentage if bid & ask are in extra_metrics."""
        bid = self.extra_metrics.get("bid")
        ask = self.extra_metrics.get("ask")
        if bid is not None and ask is not None and self.ltp > 0:
            try:
                b, a = float(bid), float(ask)
                if a >= b and b > 0:
                    return round(((a - b) / self.ltp) * 100.0, 2)
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[engine.detection_context] Non-fatal exception suppressed: {e_suppressed}"
                )
        return None

    @property
    def order_book_depth_imbalance(self) -> Optional[float]:
        """Calculates top-5 order book depth imbalance ratio (OBI_5)."""
        if "obi_5" in self.extra_metrics:
            try:
                return float(self.extra_metrics["obi_5"])
            except (ValueError, TypeError) as e:
                logger.debug(f"[DetectionContext] obi_5 cast suppressed: {e}")
        if "order_book_imbalance" in self.extra_metrics:
            try:
                return float(self.extra_metrics["order_book_imbalance"])
            except (ValueError, TypeError) as e:
                logger.debug(f"[DetectionContext] order_book_imbalance cast suppressed: {e}")

        depth_obj = (
            self.extra_metrics.get("depth_50")
            or self.extra_metrics.get("order_book")
            or self.extra_metrics.get("depth")
        )
        if depth_obj:
            try:
                from market.order_book import BisectDepthBook

                if isinstance(depth_obj, BisectDepthBook):
                    return depth_obj.obi(5)
                elif isinstance(depth_obj, dict):
                    bids = depth_obj.get("buy") or depth_obj.get("bids") or []
                    asks = depth_obj.get("sell") or depth_obj.get("asks") or []
                    b_vol = sum(int(b.get("quantity") or b.get("qty") or 0) for b in bids[:5])
                    a_vol = sum(int(a.get("quantity") or a.get("qty") or 0) for a in asks[:5])
                    tot = b_vol + a_vol
                    if tot > 0:
                        return round((b_vol - a_vol) / tot, 4)
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.detection_context] OBI calculation suppressed: {e_suppressed}"
                )

        # Check in-memory depth book
        try:
            from market.order_book import get_depth_book

            db = get_depth_book(self.canonical_symbol)
            if db.total_bid_qty > 0 or db.total_ask_qty > 0:
                return db.obi(5)
        except Exception as e:
            logger.debug(f"[DetectionContext] get_depth_book lookup suppressed: {e}")
        return None

    def estimated_slippage_bps(
        self, quantity: int = 1, direction: str = "BULLISH"
    ) -> Optional[float]:
        """Estimates execution slippage in basis points from L2 depth or bid-ask spread."""
        depth_obj = self.extra_metrics.get("depth_50") or self.extra_metrics.get("order_book")
        if depth_obj:
            try:
                from market.order_book import BisectDepthBook

                book = depth_obj if isinstance(depth_obj, BisectDepthBook) else None
                if not book and isinstance(depth_obj, dict):
                    book = BisectDepthBook(max_depth=50)
                    book.batch_update(depth_obj.get("buy", []), depth_obj.get("sell", []))
                if book:
                    side = "BUY" if str(direction).upper() in ("BULLISH", "BUY", "LONG") else "SELL"
                    sweep = book.simulate_sweep(side, quantity=quantity)
                    if sweep.get("slippage_bps") is not None:
                        return float(sweep["slippage_bps"])
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.detection_context] Sweep slippage suppressed: {e_suppressed}"
                )

        spread = self.bid_ask_spread_pct
        if spread is not None:
            return round(spread * 100.0, 1)
        return None

    @property
    def execution_friction_badge(self) -> Optional[str]:
        """Flags institutional execution friction based on L2 depth and spread."""
        spread = self.bid_ask_spread_pct
        liq_status = self.extra_metrics.get("liquidity_status")
        slippage = self.estimated_slippage_bps()

        if (
            (spread is not None and spread > 1.5)
            or liq_status in ("WIDE_SPREAD_CAUTION", "ILLIQUID")
            or (slippage is not None and slippage > 150.0)
        ):
            return "⚠️ WIDE SPREAD — USE STRICT LIMIT"
        elif spread is not None and spread <= 0.5:
            return "⚡ PRIME LIQUIDITY — TIGHT SPREAD"
        elif spread is not None:
            return "✓ LIQUID — NORMAL DEPTH"
        return None

    @property
    def liquidity_warning(self) -> Optional[str]:
        """Flags illiquid options or wide spreads to enforce limit orders."""
        spread = self.bid_ask_spread_pct
        if spread is not None and spread > 1.5:
            return f"⚠️ WIDE BID-ASK SPREAD ({spread:.1f}%) — High slippage risk! Use strict limit orders."
        return None

    def compute_atr(self, period: int = 14) -> Optional[float]:
        """Computes Average True Range (ATR) across available candles via SSOT."""
        from analysis.technical import compute_atr_value

        df = self.candles_5m if self.candles_5m is not None else self.candles_daily
        return compute_atr_value(
            df, period=period, smoothing="wilder", round_digits=2, default=None
        )

    def get_dynamic_stop_loss(self, direction: str = "BULLISH", multiplier: float = 1.5) -> float:
        """
        Dynamically scales stop-loss based on local ATR(14) and India VIX regime.
        Prevents static stops from being whipped out by volatility noise.
        """
        atr_val = self.compute_atr()
        if self.vix is not None and self.vix > 0:
            vix_mult = max(0.8, min(1.6, 1.0 + ((float(self.vix) - 13.0) / 30.0)))
        else:
            vix_mult = 1.0

        if atr_val and atr_val > 0:
            stop_dist = round(atr_val * multiplier * vix_mult, 2)
        else:
            # Fallback to standard 1.2% buffer
            stop_dist = round(max(0.5, self.ltp * 0.012), 2)

        if str(direction).upper() in ("BEARISH", "SHORT", "SELL", "PUT", "PE"):
            return round(self.ltp + stop_dist, 2)
        return round(max(0.05, self.ltp - stop_dist), 2)

    def build_execution_ticket(
        self,
        stop_loss: float,
        target_price: Optional[float] = None,
        direction: str = "BULLISH",
        alert_type: Optional[str] = None,
        capital: float = 100000.0,
        max_risk_pct: float = 1.0,
    ) -> dict[str, Any]:
        """
        Builds a capital-calibrated institutional execution ticket directly from this context.
        """
        from engine.position_sizer import generate_execution_ticket

        return generate_execution_ticket(
            symbol=self.symbol,
            entry_price=self.ltp,
            stop_loss=stop_loss,
            target_price=target_price,
            capital=capital,
            max_risk_pct=max_risk_pct,
            direction=direction,
            alert_type=alert_type,
            is_fno=self.segment in ("NFO", "BFO", "F&O"),
            execution_friction_badge=self.execution_friction_badge,
            segment=self.segment,
        )

    @property
    def shared_features(self) -> dict[str, Any]:
        """Single-pass cached technical & STALK/PRIMED/IGNITED features from FeatureBus."""
        try:
            from engine.feature_bus import compute_shared_features

            df = self.candles_5m if self.candles_5m is not None else self.candles_15m
            return compute_shared_features(self.canonical_symbol, df)
        except Exception as exc:
            logger.debug("[DetectionContext] shared_features unavailable: %s", exc)
            return {"symbol": self.canonical_symbol, "status": "UNAVAILABLE"}

    @property
    def constituent_lead_lag(self) -> dict[str, Any]:
        """Read-only index constituent weighted impulse & VWAP alignment (NIFTY/BANKNIFTY)."""
        try:
            from engine.feature_bus import compute_constituent_lead_lag

            return compute_constituent_lead_lag(self.canonical_symbol)
        except Exception as exc:
            logger.debug("[DetectionContext] constituent_lead_lag unavailable: %s", exc)
            return {"index": self.canonical_symbol, "status": "UNAVAILABLE", "lead_bias": "NEUTRAL"}


@runtime_checkable
class BaseDetector(Protocol):
    """
    Standard protocol implemented by all institutional detectors.
    """

    detector_slug: str
    detector_name: str
    supported_segments: tuple[str, ...]

    def detect(self, ctx: DetectionContext) -> list[AutoAlert]:
        """
        Pure detection method. Evaluates pattern against context and returns
        zero or more AutoAlert objects.
        """
        ...


class FunctionalDetectorAdapter:
    """
    Adapts legacy procedural detector functions into the BaseDetector protocol.
    """

    def __init__(
        self,
        slug: str,
        name: str,
        supported_segments: tuple[str, ...],
        func: Callable[..., Any],
    ) -> None:
        self.detector_slug = slug
        self.detector_name = name
        self.supported_segments = supported_segments
        self._func = func

    def detect(self, ctx: DetectionContext) -> list[AutoAlert]:
        try:
            res = self._func(ctx)
            if res is None:
                return []
            if isinstance(res, list):
                return [a for a in res if isinstance(a, AutoAlert)]
            if isinstance(res, AutoAlert):
                return [res]
            return []
        except Exception as e:
            logger.debug(f"[{self.detector_slug}] Execution error for {ctx.canonical_symbol}: {e}")
            return []


class DetectorRegistry:
    """
    Centralized registry of institutional detectors.
    """

    def __init__(self) -> None:
        self._detectors: dict[str, BaseDetector] = {}

    def register(self, detector: BaseDetector) -> None:
        """Registers a detector instance."""
        self._detectors[detector.detector_slug] = detector
        logger.debug(f"[DetectorRegistry] Registered detector: {detector.detector_slug}")

    def unregister(self, slug: str) -> None:
        """Removes a detector from the registry."""
        self._detectors.pop(slug, None)

    def get(self, slug: str) -> Optional[BaseDetector]:
        """Returns a registered detector by slug, or None if not found."""
        return self._detectors.get(slug)

    def list_registered_slugs(self) -> list[str]:
        """Returns sorted list of all registered detector slugs."""
        return sorted(self._detectors.keys())

    def list_slugs(self) -> list[str]:
        """Alias for list_registered_slugs."""
        return self.list_registered_slugs()

    def get_detectors(self, segment: Optional[str] = None) -> list[BaseDetector]:
        """Returns all detectors, optionally filtered by market segment."""
        if segment is None:
            return list(self._detectors.values())
        seg = segment.upper()
        return [
            d
            for d in self._detectors.values()
            if seg in d.supported_segments or "ALL" in d.supported_segments
        ]

    def evaluate_all(self, ctx: DetectionContext) -> list[AutoAlert]:
        """
        Executes all eligible registered detectors sequentially against the context.
        """
        from config.discovery_policy import get_discovery_policy, allows_context_symbol

        if get_discovery_policy().fno_only:
            symbol = ctx.symbol if ":" in ctx.symbol else f"{ctx.exchange}:{ctx.symbol}"
            if not allows_context_symbol(symbol):
                return []
        alerts: list[AutoAlert] = []
        for detector in self.get_detectors():
            try:
                found = detector.detect(ctx)
                if found:
                    alerts.extend(found)
            except Exception as e:
                logger.debug(f"[DetectorRegistry] Error running {detector.detector_slug}: {e}")
        return alerts


# Global singleton registry instance
detector_registry = DetectorRegistry()


def build_detection_context(
    symbol: str,
    *,
    exchange: str = "NSE",
    segment: str = "EQUITY",
    ltp: float = 0.0,
    prev_close: Optional[float] = None,
    vwap: Optional[float] = None,
    day_high: Optional[float] = None,
    day_low: Optional[float] = None,
    candles_1m: Optional[pd.DataFrame] = None,
    candles_3m: Optional[pd.DataFrame] = None,
    candles_5m: Optional[pd.DataFrame] = None,
    candles_15m: Optional[pd.DataFrame] = None,
    candles_daily: Optional[pd.DataFrame] = None,
    option_chain: Optional[list[dict[str, Any]]] = None,
    rvol: Optional[float] = None,
    vix: Optional[float] = None,
    regime: Optional[Any] = None,
    session_status: Optional[dict[str, bool]] = None,
    timestamp: Optional[datetime] = None,
    environment: str = "LIVE",
    extra_metrics: Optional[dict[str, Any]] = None,
) -> DetectionContext:
    """
    Factory helper to construct a normalized DetectionContext.
    """
    clean_sym = canonical_alert_symbol(symbol)
    ts = timestamp or datetime.now(IST)
    return DetectionContext(
        symbol=symbol,
        canonical_symbol=clean_sym,
        exchange=exchange.upper(),
        segment=segment.upper(),
        ltp=float(ltp),
        prev_close=float(prev_close) if prev_close is not None else None,
        vwap=float(vwap) if vwap is not None else None,
        day_high=float(day_high) if day_high is not None else None,
        day_low=float(day_low) if day_low is not None else None,
        candles_1m=candles_1m,
        candles_3m=candles_3m,
        candles_5m=candles_5m,
        candles_15m=candles_15m,
        candles_daily=candles_daily,
        option_chain=option_chain,
        rvol=float(rvol) if rvol is not None else None,
        vix=float(vix) if vix is not None else None,
        regime=regime,
        session_status=session_status,
        timestamp=ts,
        environment=environment,
        extra_metrics=extra_metrics or {},
    )


def register_default_detectors() -> None:
    """
    Wraps existing detectors into BaseDetector adapters and registers them
    with the global detector_registry singleton.
    """
    from engine.detectors.circuit import detect_circuit_proximity
    from engine.detectors.orb import detect_opening_range_breakout
    from engine.detectors.squeeze_breakout import detect_squeeze_breakout
    from engine.detectors.gamma_blast import detect_gamma_blast
    from engine.detectors.opening_drive import detect_opening_drive
    from engine.detectors.pre_inflection_dryup import detect_pre_inflection_dryup
    from engine.detectors.pattern_coiling import detect_learned_pattern_coiling
    from engine.detectors.index_call_setup import detect_index_call_setup
    from engine.detectors.index_put_setup import detect_index_put_setup
    from engine.detectors.commodity import detect_commodity_breakouts
    from engine.detectors.currency import detect_currency_breakouts
    from engine.detectors.crypto import detect_single_crypto_symbol
    from engine.detectors.smc_orderblock_retest import detect_smc_orderblock_retest
    from engine.detectors.turtle_soup import detect_turtle_soup_sweep
    from engine.detectors.liquidity_sweep import detect_predator_liquidity_sweep
    from engine.detectors.afternoon_thrust import detect_afternoon_thrust
    from engine.detectors.index_micro_scalp import detect_index_micro_scalp
    from engine.detectors.smt_sweep import detect_smt_sweep

    def _circuit_adapter(ctx: DetectionContext):
        if ctx.ltp > 0 and ctx.prev_close and ctx.prev_close > 0:
            return detect_circuit_proximity(
                symbol=ctx.symbol,
                ltp=ctx.ltp,
                prev_close=ctx.prev_close,
                high=ctx.day_high,
                exchange=ctx.exchange,
            )
        return None

    def _orb_adapter(ctx: DetectionContext):
        if ctx.candles_5m is not None and len(ctx.candles_5m) >= 3:
            return detect_opening_range_breakout(
                symbol=ctx.symbol,
                df=ctx.candles_5m,
                ltp=ctx.ltp,
                vwap=ctx.vwap,
                exchange=ctx.exchange,
                rvol=ctx.rvol,
                ref_time=ctx.timestamp,
            )
        return None

    def _squeeze_adapter(ctx: DetectionContext):
        if ctx.candles_5m is not None and len(ctx.candles_5m) >= 20:
            return detect_squeeze_breakout(
                symbol=ctx.symbol,
                df=ctx.candles_5m,
                ltp=ctx.ltp,
                exchange=ctx.exchange,
                vwap=ctx.vwap,
            )
        return None

    def _gamma_adapter(ctx: DetectionContext):
        if ctx.option_chain:
            return detect_gamma_blast(
                underlying=ctx.canonical_symbol,
                spot=ctx.ltp,
                chain=ctx.option_chain,
                vwap=ctx.vwap,
                day_high=ctx.day_high,
                day_low=ctx.day_low,
            )
        return None

    def _opening_drive_adapter(ctx: DetectionContext):
        if ctx.candles_5m is not None and len(ctx.candles_5m) >= 3:
            return detect_opening_drive(
                symbol=ctx.canonical_symbol,
                df_5m=ctx.candles_5m,
                ltp=ctx.ltp,
                exchange=ctx.exchange,
            )
        return None

    def _dryup_adapter(ctx: DetectionContext):
        df = ctx.candles_daily if ctx.candles_daily is not None else ctx.candles_5m
        if df is not None and len(df) >= 10:
            return detect_pre_inflection_dryup(
                symbol=ctx.canonical_symbol,
                df=df,
                ltp=ctx.ltp,
                exchange=ctx.exchange,
            )
        return None

    def _pattern_coiling_adapter(ctx: DetectionContext):
        if ctx.candles_5m is not None and len(ctx.candles_5m) >= 15:
            return detect_learned_pattern_coiling(
                symbol=ctx.canonical_symbol,
                df=ctx.candles_5m,
                ltp=ctx.ltp,
                exchange=ctx.exchange,
            )
        return None

    def _index_call_adapter(ctx: DetectionContext):
        if ctx.is_index and ctx.option_chain:
            return detect_index_call_setup(
                underlying=ctx.canonical_symbol,
                spot=ctx.ltp,
                chain=ctx.option_chain,
                ohlcv_5m=ctx.candles_5m,
                vwap=ctx.vwap,
            )
        return None

    def _index_put_adapter(ctx: DetectionContext):
        if ctx.is_index and ctx.option_chain:
            return detect_index_put_setup(
                underlying=ctx.canonical_symbol,
                spot=ctx.ltp,
                chain=ctx.option_chain,
                ohlcv_5m=ctx.candles_5m,
                vwap=ctx.vwap,
            )
        return None

    def _commodity_adapter(ctx: DetectionContext):
        if ctx.exchange == "MCX" and ctx.candles_5m is not None:
            return detect_commodity_breakouts(ctx.canonical_symbol, ctx.candles_5m, ctx.ltp)
        return None

    def _currency_adapter(ctx: DetectionContext):
        if ctx.exchange in ("CDS", "CURRENCY") and ctx.candles_5m is not None:
            return detect_currency_breakouts(ctx.canonical_symbol, ctx.candles_5m, ctx.ltp)
        return None

    def _crypto_adapter(ctx: DetectionContext):
        if ctx.exchange in ("CRYPTO", "BINANCE", "DERIBIT"):
            return detect_single_crypto_symbol(
                symbol=ctx.canonical_symbol,
                ltp=ctx.ltp,
                ohlcv_15m=(ctx.candles_15m if ctx.candles_15m is not None else ctx.candles_5m),
            )
        return None

    def _smc_ob_retest_adapter(ctx: DetectionContext):
        # Uses daily candles to detect unmitigated OB re-tests.
        # Runs on EQUITY and FNO_STOCK segments only (not indices — OBs are per-stock).
        if ctx.segment not in ("EQUITY", "FNO_STOCK"):
            return None
        df = ctx.candles_daily
        if df is None or len(df) < 30:
            return None
        alerts = detect_smc_orderblock_retest(
            symbol=ctx.canonical_symbol,
            df=df,
            ltp=ctx.ltp,
            exchange=ctx.exchange,
            rvol=ctx.rvol,
        )
        return alerts if alerts else None

    from engine.detectors.options_momentum import detect_options_momentum_breakouts
    from engine.detectors.intraday_spark import detect_intraday_mover_sparks
    from engine.detectors.multibagger import detect_multibagger_breakouts
    from engine.detectors.preopen_bias import detect_preopen_bias
    from engine.detectors.defined_risk_neutral import detect_defined_risk_neutral
    from engine.detectors.pairs_arbitrage import detect_pairs_arbitrage

    def _options_momentum_adapter(ctx: DetectionContext):
        if ctx.segment in ("FNO_INDEX", "FNO_STOCK", "EQUITY") and (
            ctx.is_index or ctx.option_chain
        ):
            return detect_options_momentum_breakouts(targets=[ctx.canonical_symbol])
        return None

    def _intraday_spark_adapter(ctx: DetectionContext):
        if ctx.segment in ("EQUITY", "FNO_STOCK"):
            return detect_intraday_mover_sparks(universe=[ctx.canonical_symbol])
        return None

    def _multibagger_adapter(ctx: DetectionContext):
        if ctx.segment in ("EQUITY", "FNO_STOCK") and not ctx.is_index:
            df = ctx.candles_daily
            df_cache = {ctx.canonical_symbol: df} if df is not None else None
            return detect_multibagger_breakouts(universe=[ctx.canonical_symbol], df_cache=df_cache)
        return None

    def _preopen_bias_adapter(ctx: DetectionContext):
        if ctx.is_index and ctx.option_chain and ctx.prev_close:
            gift_price = float(ctx.extra_metrics.get("gift_futures_price") or ctx.ltp or 0.0)
            return detect_preopen_bias(
                underlying=ctx.canonical_symbol,
                gift_futures_price=gift_price,
                prev_close=ctx.prev_close,
                chain=ctx.option_chain,
            )
        return None

    def _defined_risk_neutral_adapter(ctx: DetectionContext):
        if ctx.segment in ("FNO_INDEX", "FNO_STOCK", "EQUITY"):
            return detect_defined_risk_neutral(ctx)
        return None

    def _pairs_arbitrage_adapter(ctx: DetectionContext):
        if ctx.segment in ("EQUITY", "FNO_STOCK"):
            return detect_pairs_arbitrage(ctx)
        return None

    def _turtle_soup_adapter(ctx: DetectionContext):
        df = ctx.candles_5m if ctx.candles_5m is not None else ctx.candles_15m
        if df is None:
            df = ctx.candles_daily
        if df is not None and len(df) >= 15:
            return detect_turtle_soup_sweep(
                symbol=ctx.symbol,
                df=df,
                ltp=ctx.ltp,
                vwap=ctx.vwap,
                exchange=ctx.exchange,
                rvol=ctx.rvol,
                session_date=ctx.timestamp.date() if ctx.timestamp else None,
            )
        return None

    def _predator_sweep_adapter(ctx: DetectionContext):
        df = ctx.candles_5m if ctx.candles_5m is not None else ctx.candles_15m
        if df is None:
            df = ctx.candles_daily
        if df is not None and len(df) >= 10:
            return detect_predator_liquidity_sweep(
                symbol=ctx.symbol,
                df=df,
                ltp=ctx.ltp,
                vwap=ctx.vwap,
                exchange=ctx.exchange,
                rvol=ctx.rvol,
                session_date=ctx.timestamp.date() if ctx.timestamp else None,
            )
        return None

    def _afternoon_thrust_adapter(ctx: DetectionContext):
        if ctx.candles_5m is not None and len(ctx.candles_5m) >= 3 and ctx.ltp > 0:
            return detect_afternoon_thrust(
                symbol=ctx.symbol,
                df_5m=ctx.candles_5m,
                ltp=ctx.ltp,
                vwap=ctx.vwap,
                rvol=ctx.rvol,
                day_high=ctx.day_high,
                day_low=ctx.day_low,
                ref_time=ctx.timestamp,
                prev_close=ctx.prev_close,
            )
        return None

    def _index_micro_scalp_adapter(ctx: DetectionContext):
        if ctx.segment == "FNO_INDEX" and ctx.option_chain and ctx.ltp > 0:
            return detect_index_micro_scalp(
                underlying=ctx.canonical_symbol,
                spot=ctx.ltp,
                chain=ctx.option_chain,
                ohlcv_1m=ctx.candles_1m,
                ohlcv_3m=ctx.candles_3m,
                ohlcv_5m=ctx.candles_5m,
                vwap=ctx.vwap,
                day_high=ctx.day_high,
                day_low=ctx.day_low,
                ref_time=ctx.timestamp,
            )
        return None

    def _smt_sweep_adapter(ctx: DetectionContext):
        if ctx.segment == "FNO_INDEX" and ctx.option_chain and ctx.ltp > 0:
            return detect_smt_sweep(
                underlying=ctx.canonical_symbol,
                spot=ctx.ltp,
                chain=ctx.option_chain,
                vwap=ctx.vwap,
                day_high=ctx.day_high,
                day_low=ctx.day_low,
                prev_day_high=(
                    ctx.prev_day_high
                    if ctx.prev_day_high is not None
                    else ctx.extra_metrics.get("prev_day_high")
                ),
                prev_day_low=(
                    ctx.prev_day_low
                    if ctx.prev_day_low is not None
                    else ctx.extra_metrics.get("prev_day_low")
                ),
                ohlcv_5m=ctx.candles_5m,
                ref_time=ctx.timestamp,
            )
        return None

    from engine.detectors.breakout_retest import detect_breakout_retest_setups
    from engine.detectors.chart_pattern_detector import detect_chart_pattern_setups
    from engine.detectors.initial_balance import detect_initial_balance_setups
    from engine.detectors.institutional_reversal import detect_institutional_reversals
    from engine.detectors.tournament_winners import (
        detect_game_theory_trap_fade,
        detect_vwap_pullback,
    )
    from engine.detectors.liquidity_inversion import detect_liquidity_inversion
    from engine.detectors.strat_scalper import detect_strat_scalp_setups
    from engine.detectors.trend_day_continuation import detect_trend_day_pullback
    from engine.detectors.index_positional import detect_index_positional_setup
    from engine.detectors.swing_inflection import (
        detect_bearish_fno_swing_setups,
        detect_swing_inflection_setups,
    )
    from engine.detectors.index_micro_scalp import detect_fno_micro_scalp
    from engine.detectors.preopen_bias import detect_preopen_stock_catalyst

    def _breakout_retest_adapter(ctx: DetectionContext):
        df = ctx.candles_15m if ctx.candles_15m is not None else ctx.candles_daily
        tf = "15m" if ctx.candles_15m is not None else "day"
        min_bars = 15 if tf == "15m" else 25
        if df is not None and len(df) >= min_bars and ctx.ltp > 0:
            return detect_breakout_retest_setups(
                symbol=ctx.canonical_symbol,
                df=df,
                ltp=ctx.ltp,
                exchange=ctx.exchange,
                rvol=ctx.rvol,
                timeframe=tf,
            )
        return None

    def _chart_pattern_adapter(ctx: DetectionContext):
        df = ctx.candles_15m if ctx.candles_15m is not None else ctx.candles_daily
        tf = "15m" if ctx.candles_15m is not None else "day"
        min_bars = 15 if tf == "15m" else 20
        if df is not None and len(df) >= min_bars and ctx.ltp > 0:
            return detect_chart_pattern_setups(
                symbol=ctx.canonical_symbol,
                df=df,
                ltp=ctx.ltp,
                exchange=ctx.exchange,
                timeframe=tf,
            )
        return None

    def _initial_balance_adapter(ctx: DetectionContext):
        if ctx.candles_5m is not None and len(ctx.candles_5m) >= 6 and ctx.ltp > 0:
            return detect_initial_balance_setups(
                symbol=ctx.canonical_symbol,
                spot=ctx.ltp,
                df_5m=ctx.candles_5m,
                chain=ctx.option_chain,
                ref_time=ctx.timestamp,
            )
        return None

    def _institutional_reversal_adapter(ctx: DetectionContext):
        # Prefer 15m when >= 25 bars exist, else fall back to 5m intraday so sharp
        # afternoon V-reversals are detected promptly instead of waiting 6+ hours.
        if ctx.candles_15m is not None and len(ctx.candles_15m) >= 25:
            df, tf = ctx.candles_15m, "15m"
        elif ctx.candles_5m is not None and len(ctx.candles_5m) >= 25:
            df, tf = ctx.candles_5m, "5m"
        elif ctx.candles_daily is not None and len(ctx.candles_daily) >= 25:
            df, tf = ctx.candles_daily, "day"
        else:
            return None
        if ctx.ltp > 0:
            return detect_institutional_reversals(
                symbol=ctx.canonical_symbol,
                df=df,
                ltp=ctx.ltp,
                exchange=ctx.exchange,
                timeframe=tf,
            )
        return None

    def _vwap_pullback_adapter(ctx: DetectionContext):
        df = ctx.candles_5m if ctx.candles_5m is not None else ctx.candles_15m
        tf = "5m" if ctx.candles_5m is not None else "15m"
        if df is not None and len(df) >= 25 and ctx.ltp > 0:
            return detect_vwap_pullback(
                symbol=ctx.canonical_symbol,
                df=df,
                ltp=ctx.ltp,
                exchange=ctx.exchange,
                timeframe=tf,
                now_dt=ctx.timestamp,
            )
        return None

    def _game_theory_trap_fade_adapter(ctx: DetectionContext):
        df = ctx.candles_5m if ctx.candles_5m is not None else ctx.candles_15m
        tf = "5m" if ctx.candles_5m is not None else "15m"
        if df is not None and len(df) >= 16 and ctx.ltp > 0:
            return detect_game_theory_trap_fade(
                symbol=ctx.canonical_symbol,
                df=df,
                ltp=ctx.ltp,
                exchange=ctx.exchange,
                timeframe=tf,
                now_dt=ctx.timestamp,
            )
        return None

    def _liquidity_inversion_adapter(ctx: DetectionContext):
        df = ctx.candles_5m if ctx.candles_5m is not None else ctx.candles_15m
        if df is not None and len(df) >= 15 and ctx.ltp > 0:
            return detect_liquidity_inversion(
                symbol=ctx.symbol,
                df=df,
                ltp=ctx.ltp,
                vwap=ctx.vwap,
                change_pct=ctx.day_change_pct,
                rvol=ctx.rvol,
                now_dt=ctx.timestamp,
                day_high=ctx.day_high,
                day_low=ctx.day_low,
            )
        return None

    def _strat_scalp_adapter(ctx: DetectionContext):
        df = ctx.candles_5m if ctx.candles_5m is not None else ctx.candles_15m
        tf = "5m" if ctx.candles_5m is not None else "15m"
        if df is not None and len(df) >= 7 and ctx.ltp > 0:
            return detect_strat_scalp_setups(
                symbol=ctx.canonical_symbol,
                df=df,
                ltp=ctx.ltp,
                exchange=ctx.exchange,
                timeframe=tf,
            )
        return None

    def _trend_day_pullback_adapter(ctx: DetectionContext):
        if ctx.candles_5m is not None and len(ctx.candles_5m) >= 4 and ctx.ltp > 0:
            return detect_trend_day_pullback(
                symbol=ctx.symbol,
                df_5m=ctx.candles_5m,
                ltp=ctx.ltp,
                now_dt=ctx.timestamp,
                exchange=ctx.exchange,
                segment=ctx.segment,
                rvol_val=ctx.rvol or 1.0,
                prev_close=ctx.prev_close,
            )
        return None

    def _index_positional_adapter(ctx: DetectionContext):
        if ctx.is_index and ctx.candles_daily is not None and len(ctx.candles_daily) >= 25:
            return detect_index_positional_setup(
                symbol=ctx.canonical_symbol,
                df_daily=ctx.candles_daily,
                ltp=ctx.ltp,
                option_chain=ctx.option_chain,
                as_of_dt=ctx.timestamp,
            )
        return None

    def _swing_inflection_adapter(ctx: DetectionContext):
        univ = ctx.extra_metrics.get("universe") if isinstance(ctx.extra_metrics, dict) else None
        if not univ or ctx.is_index:
            return None
        bias = str(ctx.extra_metrics.get("bias", "")).upper()
        if bias == "BEARISH":
            return detect_bearish_fno_swing_setups(
                universe=str(univ),
                symbols_override=[ctx.canonical_symbol],
                ohlcv_map={ctx.canonical_symbol: ctx.candles_daily}
                if ctx.candles_daily is not None
                else None,
                exchange=ctx.exchange,
            )
        if bias == "BULLISH":
            return detect_swing_inflection_setups(
                universe=str(univ),
                session_dt=ctx.timestamp,
                exchange=ctx.exchange,
            )
        bull_res = detect_swing_inflection_setups(
            universe=str(univ),
            session_dt=ctx.timestamp,
            exchange=ctx.exchange,
        )
        bear_res = detect_bearish_fno_swing_setups(
            universe=str(univ),
            symbols_override=[ctx.canonical_symbol],
            ohlcv_map={ctx.canonical_symbol: ctx.candles_daily}
            if ctx.candles_daily is not None
            else None,
            exchange=ctx.exchange,
        )
        if isinstance(bull_res, list) and isinstance(bear_res, list):
            return bull_res + bear_res
        return bull_res or bear_res

    def _fno_micro_scalp_adapter(ctx: DetectionContext):
        if ctx.segment == "FNO_STOCK" and not ctx.is_index and ctx.option_chain and ctx.ltp > 0:
            return detect_fno_micro_scalp(
                underlying=ctx.canonical_symbol,
                spot=ctx.ltp,
                chain=ctx.option_chain,
                ohlcv_1m=ctx.candles_1m,
                ohlcv_3m=ctx.candles_3m,
                ohlcv_5m=ctx.candles_5m,
                vwap=ctx.vwap,
                day_high=ctx.day_high,
                day_low=ctx.day_low,
                spot_change_pct=ctx.day_change_pct,
                ref_time=ctx.timestamp,
            )
        return None

    def _preopen_stock_catalyst_adapter(ctx: DetectionContext):
        pre_p = (
            ctx.extra_metrics.get("preopen_price") if isinstance(ctx.extra_metrics, dict) else None
        )
        if pre_p and ctx.prev_close and ctx.prev_close > 0 and not ctx.is_index:
            return detect_preopen_stock_catalyst(
                symbol=ctx.canonical_symbol,
                preopen_price=float(pre_p),
                prev_close=ctx.prev_close,
                chain=ctx.option_chain,
            )
        return None

    adapters = [
        FunctionalDetectorAdapter(
            "breakout_retest",
            "Institutional Breakout & Retest",
            ("EQUITY", "FNO_STOCK", "FNO_INDEX"),
            _breakout_retest_adapter,
        ),
        FunctionalDetectorAdapter(
            "chart_pattern_detector",
            "Geometric Chart Pattern Setups",
            ("EQUITY", "FNO_STOCK", "FNO_INDEX"),
            _chart_pattern_adapter,
        ),
        FunctionalDetectorAdapter(
            "initial_balance",
            "Market Profile Initial Balance",
            ("FNO_INDEX", "FNO_STOCK", "EQUITY"),
            _initial_balance_adapter,
        ),
        FunctionalDetectorAdapter(
            "institutional_reversal",
            "3-Phase Institutional Reversal",
            ("EQUITY", "FNO_STOCK", "FNO_INDEX"),
            _institutional_reversal_adapter,
        ),
        FunctionalDetectorAdapter(
            "vwap_pullback",
            "Causal Session-VWAP Pullback Reclaim",
            ("FNO_INDEX", "FNO_STOCK"),
            _vwap_pullback_adapter,
        ),
        FunctionalDetectorAdapter(
            "game_theory_trap_fade",
            "Causal Game-Theory Trap Fade",
            ("FNO_INDEX", "FNO_STOCK"),
            _game_theory_trap_fade_adapter,
        ),
        FunctionalDetectorAdapter(
            "liquidity_inversion",
            "Trapped Liquidity Inversion",
            ("EQUITY", "FNO_STOCK", "FNO_INDEX"),
            _liquidity_inversion_adapter,
        ),
        FunctionalDetectorAdapter(
            "strat_scalper",
            "Strat 2-1-2 & NR7 Compression Scalper",
            ("EQUITY", "FNO_STOCK", "FNO_INDEX"),
            _strat_scalp_adapter,
        ),
        FunctionalDetectorAdapter(
            "trend_day_continuation",
            "Trend Day Shallow Pullback Continuation",
            ("EQUITY", "FNO_STOCK", "FNO_INDEX"),
            _trend_day_pullback_adapter,
        ),
        FunctionalDetectorAdapter(
            "index_positional",
            "Multi-Day Defined-Risk Index Positional",
            ("FNO_INDEX",),
            _index_positional_adapter,
        ),
        FunctionalDetectorAdapter(
            "swing_inflection",
            "Multi-Day Swing & F&O Inflection",
            ("EQUITY", "FNO_STOCK"),
            _swing_inflection_adapter,
        ),
        FunctionalDetectorAdapter(
            "fno_micro_scalp",
            "F&O Stock Micro Scalp",
            ("FNO_STOCK",),
            _fno_micro_scalp_adapter,
        ),
        FunctionalDetectorAdapter(
            "preopen_stock_catalyst",
            "Pre-Open Gap Catalyst",
            ("EQUITY", "FNO_STOCK"),
            _preopen_stock_catalyst_adapter,
        ),
        FunctionalDetectorAdapter(
            "afternoon_thrust",
            "Afternoon Thrust & Power Hour Breakout",
            ("EQUITY", "FNO_STOCK", "FNO_INDEX"),
            _afternoon_thrust_adapter,
        ),
        FunctionalDetectorAdapter(
            "index_micro_scalp",
            "Institutional Index Micro Scalp",
            ("FNO_INDEX",),
            _index_micro_scalp_adapter,
        ),
        FunctionalDetectorAdapter(
            "smt_sweep",
            "SMT Liquidity Sweep & Polarization Reversal",
            ("FNO_INDEX",),
            _smt_sweep_adapter,
        ),
        FunctionalDetectorAdapter(
            "predator_liquidity_sweep",
            "Predator Liquidity Sweep & Absorption",
            ("EQUITY", "FNO_STOCK", "FNO_INDEX", "COMMODITY"),
            _predator_sweep_adapter,
        ),
        FunctionalDetectorAdapter(
            "turtle_soup_sweep",
            "Turtle Soup Liquidity Sweep Reversal",
            ("EQUITY", "FNO_STOCK", "FNO_INDEX", "COMMODITY"),
            _turtle_soup_adapter,
        ),
        FunctionalDetectorAdapter(
            "circuit_proximity", "Upper Circuit Proximity", ("EQUITY",), _circuit_adapter
        ),
        FunctionalDetectorAdapter(
            "orb",
            "Opening Range Breakout (15m)",
            ("EQUITY", "FNO_STOCK", "FNO_INDEX"),
            _orb_adapter,
        ),
        FunctionalDetectorAdapter(
            "squeeze_breakout",
            "TTM Squeeze Breakout",
            ("EQUITY", "FNO_STOCK", "FNO_INDEX"),
            _squeeze_adapter,
        ),
        FunctionalDetectorAdapter(
            "gamma_blast", "Options Gamma Blast", ("FNO_INDEX", "FNO_STOCK"), _gamma_adapter
        ),
        FunctionalDetectorAdapter(
            "opening_drive",
            "Opening Drive Ignition",
            ("EQUITY", "FNO_STOCK", "FNO_INDEX"),
            _opening_drive_adapter,
        ),
        FunctionalDetectorAdapter(
            "pre_inflection_dryup", "Pre-Inflection Dryup", ("EQUITY", "FNO_STOCK"), _dryup_adapter
        ),
        FunctionalDetectorAdapter(
            "pattern_coiling", "Pattern Coiling", ("EQUITY", "FNO_STOCK"), _pattern_coiling_adapter
        ),
        FunctionalDetectorAdapter(
            "index_call_setup",
            "Institutional Index Call Setup",
            ("FNO_INDEX",),
            _index_call_adapter,
        ),
        FunctionalDetectorAdapter(
            "index_put_setup", "Institutional Index Put Setup", ("FNO_INDEX",), _index_put_adapter
        ),
        FunctionalDetectorAdapter(
            "commodity_breakout", "Commodity Momentum Breakout", ("COMMODITY",), _commodity_adapter
        ),
        FunctionalDetectorAdapter(
            "currency_breakout", "Currency Macro Breakout", ("CURRENCY",), _currency_adapter
        ),
        FunctionalDetectorAdapter(
            "crypto_signal", "24x7 Crypto Squeeze & Flow", ("CRYPTO",), _crypto_adapter
        ),
        FunctionalDetectorAdapter(
            "smc_ob_retest",
            "SMC Order Block Re-Test",
            ("EQUITY", "FNO_STOCK"),
            _smc_ob_retest_adapter,
        ),
        FunctionalDetectorAdapter(
            "options_momentum",
            "Options Momentum Breakout",
            ("FNO_INDEX", "FNO_STOCK", "EQUITY"),
            _options_momentum_adapter,
        ),
        FunctionalDetectorAdapter(
            "intraday_spark",
            "Intraday Mover Spark",
            ("EQUITY", "FNO_STOCK"),
            _intraday_spark_adapter,
        ),
        FunctionalDetectorAdapter(
            "multibagger",
            "Multibagger Compounder",
            ("EQUITY", "FNO_STOCK"),
            _multibagger_adapter,
        ),
        FunctionalDetectorAdapter(
            "preopen_bias",
            "Pre-Open Gap Bias",
            ("FNO_INDEX",),
            _preopen_bias_adapter,
        ),
        FunctionalDetectorAdapter(
            "defined_risk_neutral",
            "Defined-Risk Neutral / Iron Condor",
            ("FNO_INDEX", "FNO_STOCK", "EQUITY"),
            _defined_risk_neutral_adapter,
        ),
        FunctionalDetectorAdapter(
            "pairs_arbitrage",
            "Statistical Arbitrage Pairs Trading",
            ("EQUITY", "FNO_STOCK"),
            _pairs_arbitrage_adapter,
        ),
    ]

    for ad in adapters:
        detector_registry.register(ad)

    # Register class-based BaseDetector protocols
    from engine.detectors.order_flow import OrderFlowDivergenceDetector
    from engine.detectors.order_book_thrust import OrderBookThrustDetector
    from engine.detectors.gamma_unpin_squeezer import GammaUnpinSqueezerDetector
    from engine.detectors.darvas_box import DarvasBoxDetector
    from engine.detectors.mtf_ote_stoch_scalp import MTFOTEStochScalpDetector

    detector_registry.register(OrderFlowDivergenceDetector())
    detector_registry.register(OrderBookThrustDetector())
    detector_registry.register(GammaUnpinSqueezerDetector())
    detector_registry.register(DarvasBoxDetector())
    detector_registry.register(MTFOTEStochScalpDetector())


# Auto-populate default institutional detectors into registry
register_default_detectors()


def is_chain_non_empty(chain: Any) -> bool:
    """Return True if an option chain (list, dict, or DataFrame Proxy) has at least one row."""
    if chain is None:
        return False
    if isinstance(chain, pd.DataFrame):
        return not chain.empty
    try:
        return len(chain) > 0
    except TypeError:
        return bool(chain)


def pick_chain_from_map(chains_map: Optional[dict[str, Any]], *keys: str) -> Any:
    """Return the first non-empty option chain entry from `chains_map` without DataFrame.__bool__."""
    if not isinstance(chains_map, dict):
        return None
    for k in keys:
        val = chains_map.get(k)
        if is_chain_non_empty(val):
            return val
    return None


def coerce_chain_records(chain: Any) -> list[Any]:
    """Normalize list/tuple/DataFrame option chain inputs into a safe Python list."""
    if chain is None:
        return []
    if isinstance(chain, pd.DataFrame):
        return [] if chain.empty else chain.to_dict("records")
    if isinstance(chain, list):
        return chain
    if isinstance(chain, tuple):
        return list(chain)
    return list(chain) if is_chain_non_empty(chain) else []


def resolve_detector_daily_and_chain(
    sym: str,
    clean_sym: str,
    exch: str,
    *,
    is_idx: bool,
    ohlcv_map: Optional[dict[str, Any]] = None,
    chains_map: Optional[dict[str, Any]] = None,
    days: int = 60,
) -> tuple[Optional[pd.DataFrame], Any]:
    """Shared cycle helper resolving daily bars (for causal RV20/PD levels) and cached option chain."""
    from market.ohlcv_utils import pick_ohlcv_from_map

    df_daily = pick_ohlcv_from_map(ohlcv_map, f"{sym}:day", f"{clean_sym}:day")
    if df_daily is None and is_idx:
        try:
            from engine.eod_store import get_cached_ohlcv_batch

            cached_daily = get_cached_ohlcv_batch([clean_sym], days=days) or {}
            df_daily = cached_daily.get(clean_sym)
        except Exception:
            df_daily = None
    if df_daily is None and ohlcv_map is None and is_idx:
        try:
            from market.history import get_ohlcv

            df_daily = get_ohlcv(clean_sym, exchange=exch, interval="day", days=days)
        except Exception:
            df_daily = None
    chain = pick_chain_from_map(chains_map, sym, clean_sym)
    if not is_chain_non_empty(chain):
        try:
            from market.oc_manager import get_oc_manager

            ocm = get_oc_manager()
            chain = ocm.get_cached_chain(clean_sym)
            if not is_chain_non_empty(chain) and sym != clean_sym:
                chain = ocm.get_cached_chain(sym)
        except Exception as exc:
            logger.debug(
                f"[resolve_detector_daily_and_chain] OCM cache fallback for {clean_sym}: {exc}"
            )
            chain = None
    if not is_chain_non_empty(chain):
        chain = None
    return df_daily, chain


def _is_mock_or_patched_options_fn(fn: Any) -> bool:
    """Return True when `fn` is a unittest mock or monkeypatched test callable."""
    if fn is None:
        return False
    cls_mod = getattr(type(fn), "__module__", "") or ""
    if "unittest.mock" in cls_mod:
        return True
    fn_mod = getattr(fn, "__module__", "") or ""
    if fn_mod and fn_mod != "market.options":
        return True
    return hasattr(fn, "assert_called") or hasattr(fn, "side_effect")


def resolve_cycle_option_chain(
    sym: str,
    *,
    chains_map: Optional[dict[str, Any]] = None,
    get_options_chain_fn: Optional[Callable[[str], Any]] = None,
    is_idx: bool = False,
    allow_rest_on_miss: bool = True,
    is_test_runner: Optional[bool] = None,
    min_rest_budget_sec: float = 2.0,
) -> Any:
    """Resolve an option chain via snapshot -> OCM RAM cache -> bounded REST/OCM subscribe.

    Honors mocked/monkeypatched callables in tests, never triggers live REST when the
    caller's rate deadline has less than `min_rest_budget_sec` left, and subscribes
    missed non-index underlyings to OptionsChainManager when `allow_rest_on_miss=False`.
    """
    import os
    import time

    clean_sym = canonical_alert_symbol(sym).upper() or str(sym or "").upper()
    if not clean_sym:
        return []

    chain = pick_chain_from_map(chains_map, sym, clean_sym)
    if is_chain_non_empty(chain):
        return chain

    if is_test_runner is None:
        is_test_runner = (
            os.environ.get("CHANAKYA_TESTING") == "1"
            or os.environ.get("DEPLOY_MODE") == "test"
            or "PYTEST_CURRENT_TEST" in os.environ
        )

    if get_options_chain_fn is None:
        from market.options import get_options_chain as _default_get_options_chain

        get_options_chain_fn = _default_get_options_chain

    if _is_mock_or_patched_options_fn(get_options_chain_fn):
        res = get_options_chain_fn(sym)
        return res if res is not None else []

    oc_manager = None
    try:
        from market.oc_manager import get_oc_manager

        oc_manager = get_oc_manager()
        cached = oc_manager.get_cached_chain(clean_sym)
        if not is_chain_non_empty(cached) and sym != clean_sym:
            cached = oc_manager.get_cached_chain(sym)
        if is_chain_non_empty(cached):
            return cached
    except ImportError as exc:
        logger.error(f"[resolve_cycle_option_chain] Failed importing OCM: {exc}")
        raise
    except Exception as exc:
        logger.debug(f"[resolve_cycle_option_chain] OCM lookup failed for {clean_sym}: {exc}")

    try:
        from market.fyers_rate_gate import get_thread_rate_deadline

        dl = get_thread_rate_deadline()
        if dl is not None and dl > 0 and (dl - time.monotonic()) < float(min_rest_budget_sec):
            return []
    except ImportError as exc:
        logger.error(f"[resolve_cycle_option_chain] Failed importing rate gate: {exc}")
        raise
    except Exception as exc:
        logger.debug(f"[resolve_cycle_option_chain] Deadline check skipped for {clean_sym}: {exc}")

    if not allow_rest_on_miss and not is_idx and not is_test_runner:
        if oc_manager is not None:
            try:
                oc_manager.subscribe(clean_sym)
            except Exception as exc:
                logger.debug(
                    f"[resolve_cycle_option_chain] OCM background subscribe failed for {clean_sym}: {exc}"
                )
        return []

    res = get_options_chain_fn(sym)
    return res if res is not None else []
