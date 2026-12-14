"""
engine/pipeline/engine_parts/stream_crypto_and_registry.py — Crypto stream listener, detector registry & scan_all entrypoints.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import TYPE_CHECKING, Any

from config.constants import (
    IST,
)
from config.discovery_policy import discovery_desk
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineStreamCryptoRegistryMixin:
    def _init_crypto_stream_listener(self) -> None:
        """Hooks AutoAlertEngine into the 24x7 live Binance tick stream for sub-second event triggers."""

        if getattr(self, "_crypto_listener_initialized", False):
            return

        try:
            from market.crypto_stream import crypto_stream

            crypto_stream.on_tick(self._on_crypto_tick)

            self._crypto_listener_initialized = True

            logger.info(
                "[AutoAlertEngine] ⚡ Successfully connected to 24x7 Binance live tick stream."
            )

        except Exception as e:
            logger.debug(f"[AutoAlertEngine] Failed to register crypto tick listener: {e}")

    def _on_crypto_tick(self, tick: dict[str, Any]) -> None:
        """

        Sub-second event-driven handler for live Binance crypto ticks.

        Executes instant invalidations, target milestone ratchets,

        and impulse surge fast-path detection without waiting for the 45s poller.

        """

        if not tick or not isinstance(tick, dict):
            return

        raw_sym = str(tick.get("symbol") or "")

        clean_sym = self._clean_sym(raw_sym)

        ltp = float(tick.get("ltp") or 0.0)

        if not clean_sym or ltp <= 0:
            return

        now_ts = float(tick.get("timestamp") or aae_facade().time.time())

        # 1. Instant Lifecycle Checks on Active Crypto Alerts

        with self._lock:
            active_crypto_alerts = [
                a
                for a in self._alerts
                if not a.is_invalidated
                and not a.is_archived  # Fix 3: exclude already-archived alerts
                and a.stage
                not in (
                    "INVALIDATED",
                    "COMPLETED",
                    "TARGET_ACHIEVED",
                    "RUNNER_EXIT",  # Fix 3: exclude already-terminated runner exits
                )
                and (a.exchange or "").upper() in ("CRYPTO", "BINANCE")
                and a.symbol.upper().replace("CRYPTO:", "").strip()
                in (clean_sym, f"{clean_sym}USDT", clean_sym.replace("USDT", ""))
            ]

        for alert in active_crypto_alerts:
            # 1a. Instant Invalidation or Terminal Exit — respects trailing-exit routing (Fix 1 & 2)

            reason = aae_facade().evaluate_alert_invalidation(alert, current_ltp=ltp)

            if reason:
                now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

                self._handle_alert_exit(
                    alert,
                    reason,
                    current_ltp=ltp,
                    now_iso=now_iso,
                    loop_context="Sub-Second Crypto Tick",
                )

                continue

            # 1b. Instant Target 1 / Target 2 / Trailing Milestone

            eval_res = aae_facade().evaluate_alert_targets_and_trailing(alert, current_ltp=ltp)

            if eval_res and eval_res.new_milestone:
                if self._apply_milestone_evaluation(
                    alert, eval_res, cur_quote_ltp=ltp, now_ts=now_ts
                ):
                    logger.info(
                        f"[AutoAlertEngine] ⚡ Sub-Second Target/Trail Hit for {alert.symbol}: {eval_res.trailing_decision}"
                    )

        # 2. Impulse Velocity / Sudden Volatility Spike Detection

        if aae_facade().get_discovery_policy().fno_only:
            return

        history = self._crypto_tick_history[clean_sym]

        history.append((now_ts, ltp))

        if history:
            oldest_ts, oldest_price = history[0]

            if (now_ts - oldest_ts) >= 10.0 and oldest_price > 0:
                price_delta_pct = abs(ltp - oldest_price) / oldest_price * 100.0

                last_surge = self._crypto_last_surge_eval.get(clean_sym, 0.0)

                if price_delta_pct >= 0.65 and (now_ts - last_surge) >= 120.0:
                    self._crypto_last_surge_eval[clean_sym] = now_ts

                    logger.info(
                        f"[AutoAlertEngine] ⚡ Live Crypto Impulse Spike on {clean_sym} "
                        f"({price_delta_pct:.2f}% in {int(now_ts - oldest_ts)}s)! Fast scan triggered."
                    )

                    threading.Thread(
                        target=self._scan_single_crypto_symbol, args=(clean_sym,), daemon=True
                    ).start()

    @discovery_desk("CRYPTO")
    def _scan_single_crypto_symbol(self, sym: str) -> list[AutoAlert]:
        """Scans a single crypto symbol for Squeeze, SMC Momentum, and Options Volatility."""

        from engine.detectors.crypto import detect_single_crypto_symbol

        alerts = detect_single_crypto_symbol(sym)

        found: list[AutoAlert] = []

        for a in alerts:
            if self.record_alert(a):
                found.append(a)

        return found

    @discovery_desk("CRYPTO")
    def scan_crypto_now(self) -> list[AutoAlert]:
        """

        24x7 Real-Time Autonomous Crypto Market Alert Scanner.

        Evaluates top liquid crypto benchmarks (BTC, ETH, SOL, BNB) across:

          1. Leading Leverage & Funding Squeeze (Binance Futures Open Interest + 8h Funding Rate)

          2. Smart Money Concepts (15m Market Structure, CHoCH, and Order Block bounces)

          3. Deribit Options Surface & Max Pain Magnet (BTC/ETH Options Volatility)

        """

        from engine.detectors.crypto import detect_crypto_signals

        alerts = detect_crypto_signals(universe=self.watched_crypto)

        found: list[AutoAlert] = []

        for a in alerts:
            if self.record_alert(a):
                found.append(a)

        return found

    def get_detector_registry(self):
        """Returns the centralized institutional DetectorRegistry singleton."""

        from engine.detection_context import detector_registry

        return detector_registry

    def evaluate_detection_context(self, ctx: Any) -> list[AutoAlert]:
        """

        Evaluates a strongly-typed DetectionContext using the centralized DetectorRegistry.

        Dispatches all eligible registered detectors in functional isolation and records

        valid alerts through the single-authority record_alert pipeline (Invariant 19).

        """

        from engine.detection_context import detector_registry

        raw_alerts = detector_registry.evaluate_all(ctx)

        recorded: list[AutoAlert] = []

        for a in raw_alerts:
            if self.record_alert(a):
                recorded.append(a)

        return recorded

    def scan_fresh_signals_now(self, segment: str = "AUTO") -> list[AutoAlert]:
        """

        Scans watched universe for fresh market signals across detectors.

        segment: 'AUTO' (matches active IST session) | 'EQUITY' | 'COMMODITY' | 'CURRENCY' | 'CRYPTO' | 'ALL'

        """

        results: list[AutoAlert] = []

        seg = (segment or "AUTO").upper()

        policy = aae_facade().get_discovery_policy()

        if policy.fno_only:
            session = aae_facade().get_current_ist_session()

            if not session.get("equity_nfo"):
                return []

            if seg in ("EQUITY", "NFO", "ALL", "AUTO"):
                return self.scan_equity_nfo_now()

            return []

        if seg == "ALL":
            results.extend(self.scan_equity_nfo_now())

            results.extend(self.scan_commodities_now())

            results.extend(self.scan_currency_now())

            results.extend(self.scan_crypto_now())

            return results

        if seg in ("EQUITY", "NFO"):
            return self.scan_equity_nfo_now()

        if seg in ("COMMODITY", "MCX"):
            return self.scan_commodities_now()

        if seg in ("CURRENCY", "CDS"):
            return self.scan_currency_now()

        if seg in ("CRYPTO", "BINANCE"):
            return self.scan_crypto_now()

        # Default AUTO: respect strict operational sessions

        session = aae_facade().get_current_ist_session()

        session_focus = policy.profile

        is_test_runner = (
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        # Operational Focus Gate: Under FNO_PRIORITY during active NSE equity/NFO hours (09:15 - 15:30 IST),

        # prioritize 100% of pipeline compute & broker API bandwidth on domestic Equity/NFO F&O.

        if (
            session_focus == "FNO_PRIORITY"
            and session["equity_nfo"]
            and not is_test_runner
            and seg == "AUTO"
        ):
            return self.scan_equity_nfo_now()

        if session["equity_nfo"]:
            results.extend(self.scan_equity_nfo_now())

        if session["currency"]:
            results.extend(self.scan_currency_now())

        if session["commodity"]:
            results.extend(self.scan_commodities_now())

        # 24x7 Continuous Global Desk: Crypto

        from engine.alert_preferences import alert_preferences

        if not alert_preferences.is_segment_globally_disabled("CRYPTO"):
            results.extend(self.scan_crypto_now())

        # If completely outside all market hours, run curated post-market swing digest

        if not (session["equity_nfo"] or session["currency"] or session["commodity"]):
            results.extend(self.scan_post_market_digest())

        return results

    def scan_all_now(self, segment: str = "AUTO") -> list[AutoAlert]:
        """Executes full diagnostic scan across all detectors and returns new alerts."""

        session = aae_facade().get_current_ist_session()

        active_exchanges: list[str] = []

        if session["equity_nfo"]:
            active_exchanges.extend(["NSE", "BSE", "NFO"])

        if session["currency"]:
            active_exchanges.append("CDS")

        if session["commodity"]:
            active_exchanges.append("MCX")

        # Crypto is 24x7 continuous global exchange

        active_exchanges.append("CRYPTO")

        is_test_runner = (
            (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        if not active_exchanges and not is_test_runner:
            logger.info(
                "[AutoAlertEngine] All market sessions currently closed (holiday/after-hours). Skipping live market scans."
            )

            return []

        eval_exchanges = active_exchanges if active_exchanges else None

        # 1. Check invalidations on existing alerts first

        self.check_and_alert_invalidations(exchanges=eval_exchanges)

        # 2. Check in-flight decay & danger zones on existing alerts

        self.check_and_alert_in_flight_decay(exchanges=eval_exchanges)

        # 3. Check target milestones & trailing stop updates on existing alerts

        self.check_and_alert_targets_and_trailing(exchanges=eval_exchanges)

        # 4. Check for fresh market signals

        return self.scan_fresh_signals_now(segment=segment)
