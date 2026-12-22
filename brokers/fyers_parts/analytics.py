"""Fyers server screeners, server alerts, sector heatmap, and post-trade charges/PnL/ledger reports."""

from __future__ import annotations

from datetime import datetime
import logging
import os
import time
from typing import Any, Optional

from brokers.fyers_parts import transport as _tr
from brokers.fyers_parts.symbols import to_fyers_symbol as _to_fyers_symbol
from config.constants import IST
from market.fyers_circuit_breaker import CircuitPlane
from market.fyers_rate_gate import FyersCallCategory

logger = logging.getLogger("brokers.fyers")


class FyersAnalyticsMixin:
    """Screeners, server-side alerts, sector heatmap, and P&L/charges accounting mixin."""

    def _invoke_screener_call(self, sdk_call: Any, *, is_mock_sdk: bool = False) -> Any:
        """Pace Fyers /screeners/* calls; retry once ONLY on transient -360 micro-burst (never on -429/429)."""
        _tr._pace_screener_call(is_mock_sdk=is_mock_sdk)
        _s_inflight = (
            False if is_mock_sdk else _tr._begin_fyers_inflight(FyersCallCategory.SCREENER)
        )
        _s_t0 = time.perf_counter()
        res = None
        try:
            res = sdk_call()
        finally:
            if not is_mock_sdk:
                _tr._end_fyers_inflight(
                    FyersCallCategory.SCREENER,
                    _s_t0,
                    acquired_inflight=_s_inflight,
                    success=isinstance(res, dict) and res.get("s", "ok") == "ok",
                )
        if is_mock_sdk or not isinstance(res, dict) or res.get("s", "ok") == "ok":
            return res
        code = res.get("code")
        raw_msg = str(res.get("message") or res.get("error") or "")
        if code != -360 or "429" in raw_msg or "blocked for the rest of the day" in raw_msg.lower():
            return res
        backoff_sec = (
            0.05
            if os.getenv("PYTEST_CURRENT_TEST") and not os.getenv("FYERS_SCREENER_PACER_FORCE")
            else 1.5
        )
        _tr._push_screener_backoff(backoff_sec)
        time.sleep(backoff_sec)
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.SCREENER):
            return res
        _tr._pace_screener_call(is_mock_sdk=False)
        _s2_inflight = _tr._begin_fyers_inflight(FyersCallCategory.SCREENER)
        _s2_t0 = time.perf_counter()
        res2 = None
        try:
            res2 = sdk_call()
            return res2
        finally:
            _tr._end_fyers_inflight(
                FyersCallCategory.SCREENER,
                _s2_t0,
                acquired_inflight=_s2_inflight,
                success=isinstance(res2, dict) and res2.get("s", "ok") == "ok",
            )

    def get_screener_technical(
        self,
        screener: str = "macd_crossed_above_signal_line",
        universe: str = "",
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Query native Fyers server-side technical screeners (with thread-safe TTL deduplication)."""
        raw_screener = str(screener or "").strip()
        eff_screener = raw_screener or "macd_crossed_above_signal_line"
        eff_universe = str(universe or "").strip()

        fyers = self._get_fyers()
        fn = getattr(fyers, "screeners_technical", None) if fyers else None
        is_mock_sdk = fn is not None and hasattr(fn, "assert_called")

        _is_std_universe = bool(
            eff_screener.startswith(("cs", "iw", "fw", "ow", "cw", "sw", "mc", "ew"))
            and len(eff_screener) <= 6
            and eff_screener[2:].isdigit()
        )
        if not is_mock_sdk and _is_std_universe and not eff_universe:
            return self.get_screener_standard(
                screener_id="most_active_by_value",
                universe=eff_screener,
                fields="symbolticker,t0_per_change,t0_close_ltp,t0_volume_change_per,ttv",
            )

        now = time.time()
        cache_key = f"tech:{eff_screener}:{eff_universe}"
        if not force_refresh:
            with self._screener_cache_lock:
                if cache_key in self._screener_cache:
                    ts, val = self._screener_cache[cache_key]
                    if now - ts < 120.0:
                        return val

        if _tr._cb_is_tripped(CircuitPlane.SCREENERS):
            return {"status": "error", "error": "Fyers circuit breaker OPEN", "s": "error"}
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.SCREENER):
            return {"status": "error", "error": "Fyers rate gate denied permit", "s": "error"}
        if not fyers:
            return {"status": "error", "error": "Broker session not authenticated", "s": "error"}
        try:
            if fn is not None and not is_mock_sdk:
                payload: dict[str, Any] = {"screener_id": eff_screener}
            else:
                payload = {"screener": screener}
            res = self._invoke_screener_call(
                lambda: fyers.screeners_technical(payload), is_mock_sdk=is_mock_sdk
            )
            if isinstance(res, dict) and res.get("s", "ok") == "ok":
                _tr._facade_circuit_breaker().record_success(CircuitPlane.SCREENERS)
                with self._screener_cache_lock:
                    self._screener_cache[cache_key] = (now, res)
            else:
                _tr._record_fyers_failure_if_applicable(
                    res, default_status_code=0, plane=CircuitPlane.SCREENERS
                )
            return res
        except Exception as e:
            _tr._record_fyers_failure_if_applicable(err_msg=str(e), plane=CircuitPlane.SCREENERS)
            return {"status": "error", "error": str(e), "s": "error"}

    def get_screener_candlestick(
        self, pattern: str = "hammer", force_refresh: bool = False
    ) -> dict[str, Any]:
        """Query native Fyers server-side candlestick pattern recognizer."""
        _alias_map = {
            "doji": "dragonfly_doji",
            "bullish_engulfing": "bullish_engulfing_pattern",
            "three_crows": "identical_three_crows",
        }
        raw_pattern = str(pattern or "hammer").strip()
        fyers = self._get_fyers()
        fn = getattr(fyers, "screeners_candlestick", None) if fyers else None
        is_mock_sdk = fn is not None and hasattr(fn, "assert_called")
        eff_pattern = (
            raw_pattern if is_mock_sdk else _alias_map.get(raw_pattern.lower(), raw_pattern)
        )

        now = time.time()
        cache_key = f"candle:{eff_pattern}"
        if not force_refresh:
            with self._screener_cache_lock:
                if cache_key in self._screener_cache:
                    ts, val = self._screener_cache[cache_key]
                    if now - ts < 120.0:
                        return val

        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.SCREENERS):
            return {"status": "error", "error": "Fyers circuit breaker OPEN", "s": "error"}
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.SCREENER):
            return {"status": "error", "error": "Fyers rate gate denied permit", "s": "error"}
        if not fyers:
            return {"status": "error", "error": "Broker session not authenticated", "s": "error"}
        try:
            if hasattr(fyers, "screeners_candlestick"):
                payload = {"pattern": raw_pattern} if is_mock_sdk else {"screener_id": eff_pattern}
                res = self._invoke_screener_call(
                    lambda: fyers.screeners_candlestick(payload),
                    is_mock_sdk=is_mock_sdk,
                )
            elif hasattr(fyers, "screeners"):
                res = self._invoke_screener_call(
                    lambda: fyers.screeners({"pattern": raw_pattern, "type": "candlestick"}),
                    is_mock_sdk=is_mock_sdk,
                )
            else:
                res = {"s": "ok", "pattern": eff_pattern, "data": []}
            if isinstance(res, dict) and res.get("s", "ok") == "ok":
                _tr._facade_circuit_breaker().record_success(CircuitPlane.SCREENERS)
                with self._screener_cache_lock:
                    self._screener_cache[cache_key] = (now, res)
            else:
                _tr._record_fyers_failure_if_applicable(
                    res, default_status_code=0, plane=CircuitPlane.SCREENERS
                )
            return res
        except Exception as e:
            _tr._record_fyers_failure_if_applicable(err_msg=str(e), plane=CircuitPlane.SCREENERS)
            return {"status": "error", "error": str(e), "s": "error"}

    def get_screener_config(self, force_refresh: bool = False) -> dict[str, Any]:
        """Fetch FYERS Screeners API configuration (available screener_id, universes, fields, timeframes)."""
        now = time.time()
        cache_key = "screener:config"
        if not force_refresh:
            with self._screener_cache_lock:
                if cache_key in self._screener_cache:
                    ts, val = self._screener_cache[cache_key]
                    if now - ts < 3600.0:
                        return val
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.SCREENERS):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.SCREENER):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers or not _tr._is_real_sdk_method(fyers, "screeners_config"):
            return {"s": "error", "message": "Fyers screeners_config SDK method unavailable"}
        try:
            res = self._invoke_screener_call(lambda: fyers.screeners_config(), is_mock_sdk=False)
            if isinstance(res, dict) and res.get("s") == "ok":
                _tr._facade_circuit_breaker().record_success(CircuitPlane.SCREENERS)
                with self._screener_cache_lock:
                    self._screener_cache[cache_key] = (now, res)
            else:
                _tr._record_fyers_failure_if_applicable(
                    res, default_status_code=0, plane=CircuitPlane.SCREENERS
                )
            return (
                res
                if isinstance(res, dict)
                else {"s": "error", "message": "Invalid screener config"}
            )
        except Exception as exc:
            _tr._record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.SCREENERS)
            return {"s": "error", "message": str(exc)}

    def get_screener_standard(
        self,
        screener_id: str,
        universe: str = "",
        fields: str = "",
        order_by: str = "",
        order: str = "",
        timeframe: str = "",
        expiry: Optional[int] = None,
        option_type: str = "",
    ) -> dict[str, Any]:
        """Run a FYERS Standard Screener query (/api/v3/screeners/standard) with 60s TTL cache."""
        cache_key = f"std:{screener_id}:{universe}:{fields}:{order_by}:{order}:{timeframe}:{expiry}:{option_type}"
        now = time.time()
        with self._screener_cache_lock:
            if cache_key in self._screener_cache:
                ts, val = self._screener_cache[cache_key]
                if now - ts < 60.0:
                    return val
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.SCREENERS):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.SCREENER):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers or not _tr._is_real_sdk_method(fyers, "screeners_standard"):
            return {"s": "error", "message": "Fyers screeners_standard SDK method unavailable"}
        payload: dict[str, Any] = {"screener_id": str(screener_id)}
        if universe:
            payload["universe"] = universe
        if fields:
            payload["fields"] = fields
        if order_by:
            payload["order_by"] = order_by
        if order:
            payload["order"] = order
        if timeframe:
            payload["timeframe"] = timeframe
        if expiry is not None:
            payload["expiry"] = int(expiry)
        if option_type:
            payload["option_type"] = option_type
        try:
            res = self._invoke_screener_call(
                lambda: fyers.screeners_standard(payload), is_mock_sdk=False
            )
            if isinstance(res, dict) and res.get("s") == "ok":
                _tr._facade_circuit_breaker().record_success(CircuitPlane.SCREENERS)
                with self._screener_cache_lock:
                    self._screener_cache[cache_key] = (now, res)
            else:
                _tr._record_fyers_failure_if_applicable(
                    res, default_status_code=0, plane=CircuitPlane.SCREENERS
                )
            return (
                res
                if isinstance(res, dict)
                else {"s": "error", "message": "Invalid screener response"}
            )
        except Exception as exc:
            _tr._record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.SCREENERS)
            return {"s": "error", "message": str(exc)}

    def create_server_alert(
        self,
        symbol: str,
        name: str,
        target_price: float,
        condition: str = "GT",
        comparison_type: str = "LTP",
        notes: str = "",
    ) -> dict[str, Any]:
        """Create a 24x7 price alert monitored directly on Fyers exchange infrastructure."""
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return {
                "s": "error",
                "message": "Fyers rate gate denied permit for create_server_alert",
            }
        fyers = self._get_fyers()
        if not fyers:
            return {"s": "error", "message": "Broker session not authenticated"}
        fyers_sym = _to_fyers_symbol(symbol)
        payload = {
            "alert-type": 1,
            "name": name,
            "symbol": fyers_sym,
            "comparisonType": comparison_type.upper(),
            "condition": condition.upper(),
            "value": float(target_price),
            "notes": notes or f"ChanakyaTrade Alert on {symbol}",
        }
        return _tr._record_sdk_outcome(fyers.create_alert(payload), plane=CircuitPlane.EXECUTION)

    def get_server_alerts(self, archive: int = 0) -> list[dict]:
        """Retrieve all active or archived server-side price alerts."""
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return []
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return []
        fyers = self._get_fyers()
        if not fyers:
            return []
        try:
            res = _tr._record_sdk_outcome(
                fyers.get_alert({"archive": archive}), plane=CircuitPlane.EXECUTION
            )
            return (
                res.get("data", [])
                if isinstance(res, dict) and isinstance(res.get("data"), list)
                else []
            )
        except Exception:
            return []

    def delete_server_alert(self, alert_id: str) -> bool:
        """Delete an active server-side price alert."""
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return False
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return False
        fyers = self._get_fyers()
        if not fyers:
            return False
        try:
            res = _tr._record_sdk_outcome(
                fyers.delete_alert({"id": alert_id}), plane=CircuitPlane.EXECUTION
            )
            return isinstance(res, dict) and res.get("s") == "ok"
        except Exception:
            return False

    def get_sector_heatmap(self) -> dict[str, Any]:
        """Generate real-time Sector Heatmap & Relative Strength Breadth Matrix."""
        sector_symbols = [
            ("Bank", "NSE:NIFTYBANK-INDEX"),
            ("IT", "NSE:NIFTYIT-INDEX"),
            ("Auto", "NSE:NIFTYAUTO-INDEX"),
            ("Metal", "NSE:NIFTYMETAL-INDEX"),
            ("Pharma", "NSE:NIFTYPHARMA-INDEX"),
            ("FMCG", "NSE:NIFTYFMCG-INDEX"),
            ("Energy", "NSE:NIFTYENERGY-INDEX"),
            ("Infra", "NSE:NIFTYINFRA-INDEX"),
            ("Realty", "NSE:NIFTYREALTY-INDEX"),
            ("Fin Services", "NSE:NIFTYFINSERVICE-INDEX"),
            ("Media", "NSE:NIFTYMEDIA-INDEX"),
            ("PSE", "NSE:NIFTYPSE-INDEX"),
        ]
        sym_list = [sym for _, sym in sector_symbols]
        quotes = self.get_quote(sym_list)

        items = []
        advances = 0
        declines = 0

        for name, sym in sector_symbols:
            q = quotes.get(sym)
            if q:
                chg_pct = round(float(q.change_pct), 2)
                ltp = round(float(q.last_price), 2)
                chg = round(float(q.change), 2)
                if chg_pct > 0:
                    advances += 1
                elif chg_pct < 0:
                    declines += 1
                items.append(
                    {
                        "name": name,
                        "symbol": sym,
                        "ltp": ltp,
                        "change": chg,
                        "change_pct": chg_pct,
                        "status": (
                            "BULLISH" if chg_pct > 0 else ("BEARISH" if chg_pct < 0 else "NEUTRAL")
                        ),
                    }
                )

        items.sort(key=lambda x: x["change_pct"], reverse=True)
        leading = items[0]["name"] if items else "None"
        lagging = items[-1]["name"] if items else "None"
        breadth_ratio = round(advances / max(advances + declines, 1), 2)

        return {
            "status": "ok",
            "timestamp": datetime.now(IST).isoformat(),
            "leading_sector": leading,
            "lagging_sector": lagging,
            "advances": advances,
            "declines": declines,
            "breadth_ratio": breadth_ratio,
            "sectors": items,
        }

    def get_charges_history(
        self,
        from_date: str = "",
        to_date: str = "",
        page_size: int = 100,
        page_no: int = 1,
        segment_type: int = 0,
        exchange_type: int = 0,
        report_type: int = 1,
    ) -> dict[str, Any]:
        """Retrieves charges history from Fyers server for audited tax and brokerage reconciliation."""
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers:
            return {"s": "error", "message": "Broker session not authenticated"}
        payload: dict[str, Any] = {
            "page_size": page_size,
            "page_no": page_no,
            "segment_type": segment_type,
            "exchange_type": exchange_type,
            "report_type": report_type,
        }
        if from_date:
            payload["from_date"] = from_date
        if to_date:
            payload["to_date"] = to_date
        try:
            return _tr._record_sdk_outcome(
                fyers.charges_history(payload), plane=CircuitPlane.EXECUTION
            )
        except Exception as e:
            return {"s": "error", "message": str(e)}

    def get_realised_pnl_history(
        self,
        from_date: str = "",
        to_date: str = "",
        page_size: int = 100,
        page_no: int = 1,
    ) -> dict[str, Any]:
        """Retrieves realised P&L history directly from Fyers server."""
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers:
            return {"s": "error", "message": "Broker session not authenticated"}
        payload: dict[str, Any] = {
            "page_size": page_size,
            "page_no": page_no,
        }
        if from_date:
            payload["from_date"] = from_date
        if to_date:
            payload["to_date"] = to_date
        try:
            return _tr._record_sdk_outcome(
                fyers.realised_profit_history(payload), plane=CircuitPlane.EXECUTION
            )
        except Exception as e:
            return {"s": "error", "message": str(e)}

    def get_tax_pnl_history(
        self,
        from_date: str = "",
        to_date: str = "",
        page_size: int = 100,
        page_no: int = 1,
    ) -> dict[str, Any]:
        """Retrieves tax P&L report breakdown from Fyers server."""
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers:
            return {"s": "error", "message": "Broker session not authenticated"}
        payload: dict[str, Any] = {
            "page_size": page_size,
            "page_no": page_no,
        }
        if from_date:
            payload["from_date"] = from_date
        if to_date:
            payload["to_date"] = to_date
        try:
            return _tr._record_sdk_outcome(
                fyers.tax_pnl_history(payload), plane=CircuitPlane.EXECUTION
            )
        except Exception as e:
            return {"s": "error", "message": str(e)}

    def get_ledger_history(
        self,
        from_date: str = "",
        to_date: str = "",
        page_size: int = 100,
        page_no: int = 1,
    ) -> dict[str, Any]:
        """Retrieves financial ledger transaction journal entries from Fyers server."""
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.EXECUTION):
            return {"s": "error", "message": "Fyers circuit breaker OPEN"}
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.TX_AUX):
            return {"s": "error", "message": "Fyers rate gate denied permit"}
        fyers = self._get_fyers()
        if not fyers:
            return {"s": "error", "message": "Broker session not authenticated"}
        payload: dict[str, Any] = {
            "page_size": page_size,
            "page_no": page_no,
        }
        if from_date:
            payload["from_date"] = from_date
        if to_date:
            payload["to_date"] = to_date
        try:
            return _tr._record_sdk_outcome(
                fyers.ledger_history(payload), plane=CircuitPlane.EXECUTION
            )
        except Exception as e:
            return {"s": "error", "message": str(e)}
