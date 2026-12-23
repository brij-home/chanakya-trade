"""
engine/pipeline/engine_parts/stream_domestic.py — Domestic quote WebSocket subscription and live tick scanning.
"""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING, Any

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineStreamDomesticMixin:
    def _auto_subscribe_stream(self, symbols: list[str]) -> None:
        """

        Dynamically subscribes active trade setups, candidate option strikes, and indices

        to Fyers real-time tick stream and Fyers 50-Level Depth of Market (TBT DOM).

        Guarantees:

          - Only TBT-eligible symbols (Index options, futures, MCX/CDS) are routed to 15-slot TBT.

          - Pure cash equities are routed exclusively to standard WebSocket tick stream.

          - In-memory deduplication eliminates redundant background subscription threads.

        """

        if not symbols:
            return

        cleaned = [s.strip() for s in symbols if s and isinstance(s, str) and s.strip()]

        if not cleaned:
            return

        with getattr(self, "_stream_subscribed_lock", threading.Lock()):
            if not hasattr(self, "_stream_subscribed_symbols"):
                self._stream_subscribed_symbols = set()

            new_syms = [s for s in cleaned if s not in self._stream_subscribed_symbols]

            if not new_syms:
                return

            self._stream_subscribed_symbols.update(new_syms)

        def _worker():

            try:
                from market.websocket import ws_manager

                ws_manager.subscribe(cleaned)

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] General WS subscribe error: {e}")

            # Filter TBT eligibility: only options, futures, index symbols, or commodities reach 15-slot TBT

            tbt_eligible: list[str] = []

            from market.fyers_tbt_manager import resolve_stock_future

            for s in cleaned:
                su = s.upper()

                if su.endswith("-EQ") or su.endswith(":EQ"):
                    # Elevate F&O Stocks: If this cash equity is an F&O stock, subscribe its active Stock Future for TBT DOM

                    stock_fut = resolve_stock_future(s)

                    if stock_fut:
                        tbt_eligible.append(stock_fut)

                    continue

                is_derivative = su.endswith("CE") or su.endswith("PE") or su.endswith("FUT")

                is_index = any(idx in su for idx in ("NIFTY", "BANKNIFTY", "MIDCPNIFTY", "SENSEX"))

                is_commodity = su.startswith("MCX:") or any(
                    c in su for c in ("CRUDEOIL", "NATURALGAS", "GOLD", "SILVER")
                )

                is_currency = su.startswith("CDS:") or "USDINR" in su

                if is_derivative or is_index or is_commodity or is_currency:
                    tbt_eligible.append(s)

            if tbt_eligible:
                try:
                    from market.fyers_tbt_manager import FyersTbtManager

                    tbt = FyersTbtManager()

                    if tbt.is_connected:
                        tbt.subscribe(tbt_eligible)

                except Exception as e:
                    logger.debug(f"[AutoAlertEngine] TBT 50-depth subscribe error: {e}")

        t = threading.Thread(target=_worker, daemon=True, name="stream-sub")

        t.start()

    def _init_domestic_stream_listener(self) -> None:
        """Hooks AutoAlertEngine into Fyers domestic WebSocket tick stream for sub-second trade management."""

        if getattr(self, "_domestic_listener_initialized", False):
            return

        try:
            from market.websocket import ws_manager

            ws_manager.on_tick(self._on_domestic_tick)

            self._domestic_listener_initialized = True

            logger.info(
                "[AutoAlertEngine] ⚡ Successfully connected to domestic WebSocket tick stream."
            )

        except Exception as e:
            logger.debug(f"[AutoAlertEngine] Failed to register domestic tick listener: {e}")

    def _on_domestic_tick(self, tick: Any) -> None:
        """

        Sub-second event-driven handler for domestic (NSE/BSE/NFO) ticks.

        Evaluates active in-flight positions (invalidations, trailing ratchets, target milestones)

        the millisecond a price update arrives without waiting for the next polling interval.

        Seamlessly handles Tick dataclass instances (Fyers/mStock), streaming events, and dict payloads.

        """

        if not tick:
            return

        if isinstance(tick, dict):
            raw_sym = str(tick.get("symbol") or tick.get("provider_symbol") or "")

            ltp = float(tick.get("ltp") or tick.get("last_price") or 0.0)

            now_ts = float(tick.get("timestamp") or aae_facade().time.time())

        else:
            raw_sym = str(getattr(tick, "symbol", "") or getattr(tick, "provider_symbol", "") or "")

            ltp = float(getattr(tick, "ltp", 0.0) or getattr(tick, "last_price", 0.0) or 0.0)

            now_ts = float(getattr(tick, "timestamp", 0.0) or aae_facade().time.time())

        clean_sym = self._clean_sym(raw_sym)

        if not clean_sym or ltp <= 0:
            return

        # Inspect active alerts matching symbol or contract_symbol without blocking WsTickDispatcher

        if not self._lock.acquire(timeout=0.005):
            return
        try:
            active_alerts = [
                a
                for a in self._alerts
                if not a.is_invalidated
                and not a.is_archived
                and a.stage not in ("INVALIDATED", "COMPLETED", "TARGET_ACHIEVED", "RUNNER_EXIT")
                and (
                    self._clean_sym(a.symbol) == clean_sym
                    or self._clean_sym(getattr(a, "contract_symbol", "") or "") == clean_sym
                )
            ]
        finally:
            self._lock.release()

        # Sub-second ignition evaluation on incoming tick

        if any(a.stage in ("EARLY_WARNING", "STALK", "PRIMED") for a in active_alerts):
            try:
                self.check_and_ignite_early_warnings(
                    quotes_map={clean_sym: ltp, raw_sym: ltp},
                    target_symbol=clean_sym,
                )

            except Exception as e_ign:
                logger.debug(f"[AutoAlertEngine] Sub-second tick ignition error: {e_ign}")

        for alert in active_alerts:
            is_opt = False

            try:
                from engine.alert_expiry import is_alert_option_premium_level

                is_opt = is_alert_option_premium_level(alert)

            except Exception as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

            is_contract_match = (
                self._clean_sym(getattr(alert, "contract_symbol", "") or "") == clean_sym
            )

            is_underlying_match = self._clean_sym(alert.symbol) == clean_sym

            # Case 1: Option alert, but tick is for the UNDERLYING SPOT (e.g. NIFTY 50 Index tick for a NIFTY PE option)

            if is_opt and is_underlying_match and not is_contract_match:
                # Plausibility Guard: Reject corrupt spot ticks deviating > 22% from last known spot
                known_spot = getattr(alert, "underlying_spot", 0.0) or 0.0
                if known_spot > 0:
                    dev_pct = abs(ltp - known_spot) / known_spot
                    if dev_pct > 0.22:
                        logger.warning(
                            f"[AutoAlertEngine] 🛑 Discarded corrupt spot tick for {alert.symbol}: "
                            f"ltp={ltp} deviates {dev_pct * 100:.1f}% from known spot {known_spot}"
                        )
                        continue

                # Update underlying spot price on the alert
                alert.underlying_spot = ltp

                # Check if underlying spot violated structural spot SL

                try:
                    from engine.synthetic_sl import evaluate_synthetic_spot_sl

                    opt_ref = alert.option_premium or alert.trigger_level or 0.0

                    synth_eval = evaluate_synthetic_spot_sl(
                        alert, current_option_ltp=opt_ref, current_spot_override=ltp
                    )

                    if synth_eval.is_invalidated and synth_eval.rejection_reason:
                        now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

                        self._handle_alert_exit(
                            alert,
                            synth_eval.rejection_reason,
                            current_ltp=opt_ref,
                            now_iso=now_iso,
                            loop_context="Sub-Second Spot SL Breach",
                        )

                except Exception as e_syn:
                    logger.debug(
                        f"[AutoAlertEngine] Sub-second synthetic spot SL check failed: {e_syn}"
                    )

                # Sub-second Black-Scholes Synthetic Option Evaluation:

                # If option contract tick stream is quiet or illiquid, compute theoretical option price

                # from the live underlying Spot tick so target milestones and trailing stops trigger sub-second!

                try:
                    from engine.greeks_manager import black_scholes_price_and_greeks

                    from market.instruments import parse_derivative_contract

                    from config.constants import now_ist

                    c_sym = getattr(alert, "contract_symbol", "") or ""

                    parsed = parse_derivative_contract(c_sym) if c_sym else None

                    if parsed and parsed.is_option and getattr(parsed, "strike", 0.0) > 0:
                        exp_d = getattr(parsed, "expiry_date", None)

                        today_d = now_ist().date()

                        days_left = max(0.001, (exp_d - today_d).days) if exp_d else 7.0

                        t_years = max(1e-4, days_left / 365.0)

                        bs_iv = 0.15
                        try:
                            m_vix = float(
                                (getattr(alert, "metrics", {}) or {}).get("india_vix") or 0.0
                            )
                            if m_vix <= 0:
                                from market.quotes import get_quote as _gq_iv

                                q_vix_m = _gq_iv("NSE:INDIAVIX", ws_only=True) or {}
                                q_vix = q_vix_m.get("NSE:INDIAVIX")
                                m_vix = float(getattr(q_vix, "last_price", 0.0) or 0.0)
                            if m_vix > 0:
                                bs_iv = max(0.08, min(0.60, m_vix / 100.0))
                        except Exception as e_iv_ss:
                            logger.debug(
                                f"[AutoAlertEngine] Sub-second VIX lookup skipped: {e_iv_ss}"
                            )

                        from config.constants import RISK_FREE_RATE

                        bs_res = black_scholes_price_and_greeks(
                            spot=ltp,
                            strike=parsed.strike,
                            time_to_expiry_years=t_years,
                            risk_free_rate=RISK_FREE_RATE,
                            volatility=bs_iv,
                            option_type=parsed.contract_type or "CE",
                        )

                        synth_opt_ltp = bs_res.get("price", 0.0)

                        entry_ref = float(
                            getattr(alert, "initial_entry_premium", 0.0)
                            or getattr(alert, "trigger_level", 0.0)
                            or getattr(alert, "option_premium", 0.0)
                            or 0.0
                        )

                        scale_ok = entry_ref <= 0 or (0.30 <= (synth_opt_ltp / entry_ref) <= 3.5)

                        if synth_opt_ltp > 0 and scale_ok:
                            eval_res = aae_facade().evaluate_alert_targets_and_trailing(
                                alert, current_ltp=synth_opt_ltp
                            )

                            if eval_res and eval_res.new_milestone:
                                if self._apply_milestone_evaluation(
                                    alert, eval_res, cur_quote_ltp=synth_opt_ltp, now_ts=now_ts
                                ):
                                    alert.option_premium = synth_opt_ltp

                                    alert.ltp = synth_opt_ltp

                                    logger.info(
                                        f"[AutoAlertEngine] ⚡ Sub-Second Spot-Driven Synthetic Option Target/Trail Hit for {alert.symbol} ({c_sym}): "
                                        f"{eval_res.trailing_decision} (Synth ₹{synth_opt_ltp:.2f} from Spot ₹{ltp:,.1f})"
                                    )

                except Exception as e_spot_synth:
                    logger.debug(
                        f"[AutoAlertEngine] Sub-second spot-driven synthetic option eval error: {e_spot_synth}"
                    )

                # Prevent spot price leak: never evaluate option targets or option premium SL using spot price!

                continue

            # Case 1b: Underlying alert denominated in SPOT terms, but tick is for the OPTION contract

            # (e.g. alert has symbol=LT, entry=3687.7, but contract_symbol=NSE:LT26OCT3650CE, tick ltp=44.7)

            if not is_opt and is_contract_match and not is_underlying_match:
                alert.option_premium = ltp

                # Prevent option premium leak: never evaluate spot targets or spot SL using option contract price!

                continue

            # Case 2: Option contract tick OR Cash/Spot Equity alert tick

            # Here ltp belongs strictly to the instrument being evaluated

            # 1. Instant Invalidation or Terminal Exit

            reason = aae_facade().evaluate_alert_invalidation(alert, current_ltp=ltp)

            if reason:
                now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

                self._handle_alert_exit(
                    alert,
                    reason,
                    current_ltp=ltp,
                    now_iso=now_iso,
                    loop_context="Sub-Second Domestic Live Tick",
                )

                continue

            # 2. Instant Target 1 / Target 2 / Ratchet Milestone

            eval_res = aae_facade().evaluate_alert_targets_and_trailing(alert, current_ltp=ltp)

            if eval_res and eval_res.new_milestone:
                if self._apply_milestone_evaluation(
                    alert, eval_res, cur_quote_ltp=ltp, now_ts=now_ts
                ):
                    logger.info(
                        f"[AutoAlertEngine] ⚡ Sub-Second Domestic Target/Trail Hit for {alert.symbol}: {eval_res.trailing_decision}"
                    )

        # 2. Domestic Impulse Velocity / Sudden Volatility Spike Detection
        # Never fire impulse fast scans on uncrossed pre-open equilibrium auction ticks (09:00-09:15 IST).
        try:
            from market.calendar import is_market_open as _is_mkt_open_impulse

            _raw_u = raw_sym.upper()
            if _raw_u.startswith("MCX:"):
                _tick_exch = "MCX"
            elif _raw_u.startswith(("CDS:", "BCD:")):
                _tick_exch = "CDS"
            elif _raw_u.startswith(("BSE:", "BFO:")):
                _tick_exch = "BSE"
            elif _raw_u.startswith(("CRYPTO:", "BINANCE:", "DERIBIT:")):
                _tick_exch = "CRYPTO"
            else:
                _tick_exch = "NSE"
            if not _is_mkt_open_impulse(_tick_exch):
                return
        except Exception as _e_mkt_imp:
            logger.debug(f"[AutoAlertEngine] Impulse session gate check skipped: {_e_mkt_imp}")

        history = self._domestic_tick_history[clean_sym]

        history.append((now_ts, ltp))
        while len(history) > 1 and (now_ts - float(history[0][0] or 0.0)) > 90.0:
            history.popleft()

        if len(history) >= 2:
            oldest_ts, oldest_price = history[0]

            elapsed = now_ts - oldest_ts

            if 3.0 <= elapsed <= 90.0 and oldest_price > 0:
                price_delta_pct = abs(ltp - oldest_price) / oldest_price * 100.0

                from engine.position_sizer import extract_underlying_symbol

                target_underlying = extract_underlying_symbol(clean_sym) or clean_sym

                # Volatility indices (INDIAVIX / VIX) are non-tradable and never need impulse option/equity scans.
                if target_underlying in ("INDIAVIX", "INDIA VIX", "VIX"):
                    return

                is_derivative_contract = target_underlying != clean_sym

                is_index = target_underlying in getattr(
                    self, "_watched_indices", ()
                ) or target_underlying in (
                    "NIFTY",
                    "BANKNIFTY",
                    "FINNIFTY",
                    "MIDCPNIFTY",
                    "SENSEX",
                    "BANKEX",
                )

                if is_derivative_contract:
                    threshold_pct = 4.0

                    cooldown_sec = 60.0

                else:
                    threshold_pct = 0.15 if is_index else 0.45

                    cooldown_sec = 75.0 if is_index else 90.0

                if price_delta_pct >= threshold_pct:
                    inflight_lock = getattr(self, "_fast_scan_inflight_lock", None)
                    if inflight_lock is None:
                        inflight_lock = threading.Lock()
                        self._fast_scan_inflight_lock = inflight_lock
                    inflight_set = getattr(self, "_fast_scan_inflight", None)
                    if inflight_set is None:
                        inflight_set = set()
                        self._fast_scan_inflight = inflight_set

                    with inflight_lock:
                        last_surge = self._domestic_last_surge_eval.get(clean_sym, 0.0)
                        if (now_ts - last_surge) < cooldown_sec:
                            return
                        # Coalesce rapid index-option impulse spikes: _run_index_scanner_loop already
                        # runs every 10s, so avoid launching duplicate full-index scans back-to-back.
                        if is_index:
                            last_idx_fast = float(
                                getattr(self, "_last_index_impulse_ts", 0.0) or 0.0
                            )
                            if (now_ts - last_idx_fast) < 10.0:
                                self._domestic_last_surge_eval[clean_sym] = now_ts
                                return
                        if target_underlying in inflight_set:
                            self._domestic_last_surge_eval[clean_sym] = now_ts
                            return
                        if is_index:
                            self._last_index_impulse_ts = now_ts
                        self._domestic_last_surge_eval[clean_sym] = now_ts
                        inflight_set.add(target_underlying)

                    logger.info(
                        f"[AutoAlertEngine] ⚡ Live Domestic Impulse Spike on {clean_sym} -> Underlying {target_underlying} "
                        f"({price_delta_pct:.2f}% in {elapsed:.1f}s, is_index={is_index})! Fast scan triggered."
                    )

                    executor = getattr(self, "_impulse_scan_executor", None)
                    if executor is None:
                        import concurrent.futures

                        executor = concurrent.futures.ThreadPoolExecutor(
                            max_workers=3, thread_name_prefix="impulse-fast-scan"
                        )
                        self._impulse_scan_executor = executor

                    def _run_fast_scan(sym_arg: str = target_underlying, idx_arg: bool = is_index):
                        try:
                            return self._scan_single_domestic_symbol(sym_arg, idx_arg)
                        finally:
                            with inflight_lock:
                                inflight_set.discard(sym_arg)

                    executor.submit(_run_fast_scan)

    def _scan_single_domestic_symbol(self, sym: str, is_index: bool = False) -> list[AutoAlert]:
        """

        Event-driven fast-path scan triggered on domestic impulse spikes.

        Bypasses the regular 15-45s polling interval to capture instant breakouts or rejections

        the millisecond institutional momentum strikes.

        """

        found: list[AutoAlert] = []

        try:
            if is_index:
                # Pre-warm RAM quotes/chains/5m OHLCV for ONLY the triggered index (sub-20ms evaluation)
                warm_quotes = self._get_cycle_quotes([sym])
                warm_chains: dict[str, Any] = {}
                warm_ohlcv: dict[str, Any] = {}
                try:
                    from market.oc_manager import get_oc_manager

                    ch = get_oc_manager().get_cached_chain(sym)
                    if ch:
                        warm_chains[sym] = ch
                except Exception as e_suppressed:
                    logger.debug(
                        f"[auto_alert_engine] Non-fatal exception suppressed: {e_suppressed}"
                    )
                try:
                    from market.ohlcv_utils import get_fresh_ram_candles

                    _ex_fast = self._resolve_index_exchange(sym)
                    mm_5m = get_fresh_ram_candles(
                        sym,
                        timeframe="5m",
                        limit=80,
                        exchange=_ex_fast,
                        max_age_sec=720.0,
                        min_bars=5,
                    )
                    if mm_5m is None:
                        mm_5m = self._get_cached_index_ohlcv(
                            sym, interval="5minute", exchange=_ex_fast
                        )
                    if mm_5m is not None and not mm_5m.empty:
                        warm_ohlcv[f"{sym}:5m"] = mm_5m
                        warm_ohlcv[sym] = mm_5m
                except Exception as e_suppressed:
                    logger.debug(
                        f"[auto_alert_engine] Non-fatal exception suppressed: {e_suppressed}"
                    )

                # 1. Fast Index Option Setups (Call / Put scoped solely to triggered index)
                call_alerts = self.scan_index_call_setups(
                    quotes_map=warm_quotes,
                    chains_map=warm_chains or None,
                    ohlcv_map=warm_ohlcv or None,
                    target_symbols=[sym],
                )
                found.extend(
                    a for a in call_alerts if self._clean_sym(a.symbol) == sym or a.symbol == sym
                )

                put_alerts = self.scan_index_put_setups(
                    quotes_map=warm_quotes,
                    chains_map=warm_chains or None,
                    ohlcv_map=warm_ohlcv or None,
                    target_symbols=[sym],
                )
                found.extend(
                    a for a in put_alerts if self._clean_sym(a.symbol) == sym or a.symbol == sym
                )

                # 2. Fast Micro Scalp on Index
                scalp_alerts = self.scan_index_micro_scalp(
                    quotes_map=warm_quotes,
                    chains_map=warm_chains or None,
                    ohlcv_map=warm_ohlcv or None,
                    target_symbols=[sym],
                )
                found.extend(
                    a for a in scalp_alerts if self._clean_sym(a.symbol) == sym or a.symbol == sym
                )

            else:
                # Stock impulse: scan options momentum breakout for this single target

                from engine.detectors.options_momentum import detect_options_momentum_breakouts

                now_dt = aae_facade().datetime.now(IST)
                with self._lock:
                    recent_alerts_copy = list(self._alerts)

                stock_alerts = detect_options_momentum_breakouts(
                    targets=[sym],
                    watched_indices=getattr(self, "_watched_indices", []),
                    recent_alerts=recent_alerts_copy,
                    now_dt=now_dt,
                )

                for a in stock_alerts:
                    if self.record_alert(a):
                        found.append(a)

        except Exception as e:
            logger.warning(
                f"[AutoAlertEngine] Error in fast-path scan for {sym}: {e}", exc_info=True
            )

        return found
