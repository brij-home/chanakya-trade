"""Fyers quotes (v2 & GET chunked fallback), Level-2 market depth bridge, and exchange status mixin."""

from __future__ import annotations

import datetime as dt
from datetime import datetime
import logging
import os
import time
from typing import Any, Optional

from brokers.base import Quote
from brokers.fyers_parts import transport as _tr
from brokers.fyers_parts.symbols import to_fyers_symbol as _to_fyers_symbol
from market.fyers_circuit_breaker import CircuitPlane
from market.fyers_rate_gate import FyersCallCategory

logger = logging.getLogger("brokers.fyers")


class FyersMarketDataMixin:
    """Quotes, LTP, Level-2 market depth, and market status methods for FyersAPI."""

    def is_quotes_v2_active(self) -> bool:
        """Return True if POST quotes_v2 (1,000-symbol batching) is supported and not cooled down."""
        fyers = getattr(self, "_fyers", None) or self._get_fyers()
        if not fyers or not _tr._is_real_sdk_method(fyers, "quotes_v2"):
            return False
        if os.environ.get("FYERS_FORCE_QUOTES_V2") == "1":
            return True
        if bool(getattr(self, "_quotes_v2_blocked", False)):
            if time.monotonic() >= float(getattr(self, "_quotes_v2_blocked_until", 0.0) or 0.0):
                self._quotes_v2_blocked = False
            else:
                return False
        if (
            _tr._is_real_fyers_model(fyers)
            and time.monotonic() < _tr._GLOBAL_QUOTES_V2_BLOCKED_UNTIL
        ):
            return False
        return True

    def get_quote(
        self,
        instruments: list[str] | str,
        category: FyersCallCategory = FyersCallCategory.SCANNER_QUOTE,
        rate_gate_acquired: bool = False,
        **kwargs: Any,
    ) -> dict[str, Quote]:
        """Get quotes supporting up to 1,000 symbols/request via POST quotes_v2 or <=300 via GET quotes."""
        if isinstance(instruments, str):
            instruments = [instruments]

        fyers = self._get_fyers()
        if not fyers:
            return {}

        fyers_symbols = []
        key_map: dict[str, list[str]] = {}
        for inst in instruments:
            clean_inst = str(inst).upper().strip()
            if clean_inst.startswith(
                ("BINANCE:", "CRYPTO:", "COINBASE:", "BYBIT:")
            ) or clean_inst.endswith(("USDT", "USDC")):
                continue
            fyers_sym = _to_fyers_symbol(inst)
            fyers_symbols.append(fyers_sym)
            key_map.setdefault(fyers_sym, []).append(inst)

        unique_fyers_symbols = list(dict.fromkeys(fyers_symbols))
        result: dict[str, Quote] = {}

        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.DATA_QUOTES):
            _tr._warn_circuit_breaker_open("get_quote")
            return {}

        from market.quote_dispatcher import (
            SAFE_HTTP_MAX_CHUNK_SIZE,
            SAFE_URL_MAX_CHARS,
            chunk_symbols_for_quotes,
        )

        _fyers_rate_limiter = _tr._facade_rate_limiter()
        use_quotes_v2 = _tr._is_real_sdk_method(fyers, "quotes_v2")
        plan_chunk = int(getattr(_fyers_rate_limiter, "quotes_chunk_size", 1000) or 1000)

        def _is_v2_blocked_for(client_obj: Any) -> bool:
            if os.environ.get("FYERS_FORCE_QUOTES_V2") == "1":
                return False
            if bool(getattr(self, "_quotes_v2_blocked", False)):
                if time.monotonic() >= float(getattr(self, "_quotes_v2_blocked_until", 0.0) or 0.0):
                    self._quotes_v2_blocked = False
                else:
                    return True
            if (
                _tr._is_real_fyers_model(client_obj)
                and time.monotonic() < _tr._GLOBAL_QUOTES_V2_BLOCKED_UNTIL
            ):
                self._quotes_v2_blocked = True
                self._quotes_v2_blocked_until = _tr._GLOBAL_QUOTES_V2_BLOCKED_UNTIL
                return True
            return False

        v2_active = use_quotes_v2 and not _is_v2_blocked_for(fyers)
        if v2_active:
            max_symbols = min(plan_chunk, 1000)
            chunks = chunk_symbols_for_quotes(
                unique_fyers_symbols, max_symbols=max_symbols, max_chars=1_000_000
            )
        else:
            max_symbols = min(plan_chunk, SAFE_HTTP_MAX_CHUNK_SIZE)
            chunks = chunk_symbols_for_quotes(
                unique_fyers_symbols, max_symbols=max_symbols, max_chars=SAFE_URL_MAX_CHARS
            )

        def _mark_v2_blocked(
            client_obj: Any, resp_code: Any, resp_msg: str, cooldown_sec: float = 180.0
        ) -> None:
            blocked_until = time.monotonic() + cooldown_sec
            self._quotes_v2_blocked = True
            self._quotes_v2_blocked_until = blocked_until
            if _tr._is_real_fyers_model(client_obj):
                _tr._GLOBAL_QUOTES_V2_BLOCKED_UNTIL = max(
                    _tr._GLOBAL_QUOTES_V2_BLOCKED_UNTIL, blocked_until
                )
            logger.info(
                "[FyersAPI] quotes_v2 temporarily degraded (%s: %s) for %.0fs; falling back cleanly to GET quotes().",
                resp_code,
                resp_msg or "error",
                cooldown_sec,
            )

        def _dispatch_quotes_chunk(client_obj: Any, sym_chunk: list[str]) -> Any:
            facade = _tr.get_fyers_facade()
            v2_lock = getattr(facade, "_GLOBAL_QUOTES_V2_LOCK", None)
            if use_quotes_v2 and len(sym_chunk) > 0 and not _is_v2_blocked_for(client_obj):
                is_real = _tr._is_real_fyers_model(client_obj)
                probe_lock = (
                    v2_lock
                    if is_real and v2_lock is not None
                    else getattr(self, "_quotes_v2_lock", None)
                )
                try:
                    need_lock = probe_lock is not None and not getattr(
                        self, "_quotes_v2_confirmed_ok", False
                    )
                    if need_lock:
                        probe_lock.acquire()
                    try:
                        if _is_v2_blocked_for(client_obj):
                            resp = None
                        else:
                            prev_suppress = getattr(
                                _tr._FYERS_SDK_TLS, "suppress_v2_probe_error", False
                            )
                            _tr._FYERS_SDK_TLS.suppress_v2_probe_error = True
                            try:
                                resp = client_obj.quotes_v2({"symbols": sym_chunk})
                            finally:
                                _tr._FYERS_SDK_TLS.suppress_v2_probe_error = prev_suppress
                            if isinstance(resp, dict) and resp.get("s") == "ok":
                                self._quotes_v2_confirmed_ok = True
                                return resp
                    finally:
                        if need_lock:
                            probe_lock.release()
                    if isinstance(resp, dict):
                        resp_code = resp.get("code")
                        resp_msg = str(resp.get("message", "")).strip().lower()
                        if resp_code in (403, 404, 405):
                            _mark_v2_blocked(client_obj, resp_code, resp_msg, cooldown_sec=3600.0)
                        elif resp_code == 500 or "non-json response" in resp_msg:
                            _mark_v2_blocked(client_obj, resp_code, resp_msg, cooldown_sec=180.0)
                        elif resp_msg == "bad request":
                            if len(sym_chunk) == 1:
                                _mark_v2_blocked(
                                    client_obj, resp_code, resp_msg, cooldown_sec=300.0
                                )
                        else:
                            return resp
                except Exception as exc_v2:
                    logger.debug(
                        f"[FyersAPI] quotes_v2 fallback to GET quotes() for {len(sym_chunk)} symbols: {exc_v2}"
                    )
            if len(sym_chunk) > SAFE_HTTP_MAX_CHUNK_SIZE:
                merged_d: list[Any] = []
                last_resp: dict[str, Any] = {"s": "ok", "d": merged_d}
                for idx_sub, sub_chunk in enumerate(
                    chunk_symbols_for_quotes(
                        sym_chunk,
                        max_symbols=SAFE_HTTP_MAX_CHUNK_SIZE,
                        max_chars=SAFE_URL_MAX_CHARS,
                    )
                ):
                    if idx_sub > 0:
                        if not _tr._facade_rate_limiter().acquire(category=FyersCallCategory.QUOTE):
                            last_resp = {
                                "s": "error",
                                "message": "Rate gate denied sub-chunk fallback permit",
                            }
                            break
                    sub_resp = client_obj.quotes({"symbols": ",".join(sub_chunk)})
                    if isinstance(sub_resp, dict) and sub_resp.get("s") == "ok":
                        merged_d.extend(sub_resp.get("d", []))
                    else:
                        last_resp = sub_resp if isinstance(sub_resp, dict) else {"s": "error"}
                return last_resp if merged_d else last_resp
            return client_obj.quotes({"symbols": ",".join(sym_chunk)})

        for chunk in chunks:
            if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.DATA_QUOTES):
                _tr._warn_circuit_breaker_open("get_quote")
                break
            try:
                _fyers_rate_limiter = _tr._facade_rate_limiter()
                if not rate_gate_acquired:
                    if not _fyers_rate_limiter.acquire(category=category):
                        _tr._log_rate_gate_denied(
                            f"{category.name} chunk ({len(chunk)} symbols)",
                            default_level=logging.INFO,
                        )
                        continue
                else:
                    rate_gate_acquired = False
                _q_inflight = _tr._begin_fyers_inflight(category)
                _q_t0 = time.perf_counter()
                req_token_ts = getattr(self, "_token_ts", 0.0)
                data = None
                try:
                    data = _dispatch_quotes_chunk(fyers, chunk)
                finally:
                    _tr._end_fyers_inflight(
                        category,
                        _q_t0,
                        acquired_inflight=_q_inflight,
                        success=isinstance(data, dict) and data.get("s") == "ok",
                    )
                if _tr._is_fyers_auth_error(data):
                    logger.warning(
                        f"[FyersAPI] Quotes API auth rejection ({data.get('message')}). Retrying after auto-reauth..."
                    )
                    if self._handle_auth_failure(failed_ts=req_token_ts):
                        fyers = self._get_fyers()
                        _fyers_rate_limiter = _tr._facade_rate_limiter()
                        if fyers and _fyers_rate_limiter.acquire(category=category):
                            data = _dispatch_quotes_chunk(fyers, chunk)

                if not isinstance(data, dict) or data.get("s") != "ok":
                    err_msg = (
                        str(data.get("message", "Fyers quotes error"))
                        if isinstance(data, dict)
                        else "Invalid quotes response"
                    )
                    if _tr._record_fyers_failure_if_applicable(
                        data,
                        err_msg=err_msg,
                        default_status_code=0,
                        plane=CircuitPlane.DATA_QUOTES,
                    ):
                        break
                else:
                    _tr._facade_circuit_breaker().record_success(CircuitPlane.DATA_QUOTES)
                for item in data.get("d", []):
                    raw = item.get("n", "")
                    if item.get("s") == "error":
                        logger.warning(
                            f"[FyersAPI] Quotes error for {raw or item.get('n')}: {item.get('errmsg', 'Unknown')}"
                        )
                        continue
                    v = item.get("v", {})
                    if not v or v.get("s") == "error":
                        continue
                    last_price = float(v.get("lp", 0.0) or 0.0)
                    if last_price <= 0.0:
                        continue
                    open_price = float(v.get("open_price", 0.0) or 0.0)
                    high_price = float(v.get("high_price", 0.0) or 0.0)
                    low_price = float(v.get("low_price", 0.0) or 0.0)
                    prev_close = float(v.get("prev_close_price", 0.0) or 0.0)
                    raw_ch = v.get("ch")
                    raw_chp = v.get("chp")
                    if raw_ch is None and prev_close > 0:
                        ch = round(last_price - prev_close, 2)
                        chp = round((ch / prev_close) * 100.0, 2)
                    else:
                        ch = float(raw_ch or 0.0)
                        chp = float(raw_chp or 0.0)
                        if raw_chp is None and prev_close > 0:
                            chp = round((ch / prev_close) * 100.0, 2)

                    def _opt_float(val: Any) -> Optional[float]:
                        if val is None or val == "":
                            return None
                        try:
                            return float(val)
                        except (TypeError, ValueError):
                            return None

                    exch_ts: Optional[str] = None
                    raw_tt = v.get("tt")
                    if raw_tt not in (None, "", 0, "0"):
                        try:
                            tt_sec = float(raw_tt)
                            if tt_sec > 0:
                                exch_ts = datetime.fromtimestamp(
                                    tt_sec, tz=dt.timezone.utc
                                ).isoformat()
                        except (TypeError, ValueError, OSError):
                            exch_ts = None

                    def _make_quote(sym_str: str) -> Quote:
                        return Quote(
                            symbol=sym_str,
                            last_price=last_price,
                            open=open_price,
                            high=high_price,
                            low=low_price,
                            close=prev_close,
                            volume=int(v.get("volume", 0) or 0),
                            bid=float(v.get("bid", 0.0) or 0.0) or None,
                            ask=float(v.get("ask", 0.0) or 0.0) or None,
                            change=ch,
                            change_pct=chp,
                            vwap=float(v.get("atp", 0.0) or 0.0) or None,
                            upper_circuit=float(v.get("upper_ckt", 0.0) or 0.0) or None,
                            lower_circuit=float(v.get("lower_ckt", 0.0) or 0.0) or None,
                            reference_price=_opt_float(v.get("reference_price")),
                            indicative_price=_opt_float(v.get("indicative_price")),
                            imbalance=_opt_float(v.get("imbalance")),
                            mkt_imbalance=_opt_float(v.get("mkt_imbalance")),
                            provider="fyers",
                            source="REST",
                            data_state="LIVE",
                            provider_symbol=str(v.get("symbol") or raw or sym_str),
                            exchange_timestamp=exch_ts,
                        )

                    orig_keys = key_map.get(raw, [raw])
                    for k in orig_keys:
                        k_sym = k.split(":")[-1] if ":" in k else k
                        result[k] = _make_quote(k_sym)
                    if raw not in result:
                        raw_sym = raw.split(":")[-1] if ":" in raw else raw
                        result[raw] = _make_quote(raw_sym)
            except Exception as exc:
                err_str = str(exc)
                _tr._facade_circuit_breaker().record_failure(
                    status_code=429 if "429" in err_str else 0,
                    error_message=err_str,
                    plane=CircuitPlane.DATA_QUOTES,
                )
                logger.warning(
                    f"[FyersAPI] Quotes fetch error for chunk ({len(chunk)} symbols): {exc}",
                    exc_info=True,
                )
                continue

        return result

    def get_ltp(self, instrument: str) -> float:
        quotes = self.get_quote([instrument])
        q = quotes.get(instrument)
        return q.last_price if q else 0.0

    def get_market_depth(self, symbol: str) -> dict[str, Any]:
        """Level 2 Market Depth (5-level Order Book) + Circuit Limits + Official Exchange ATP (VWAP)."""
        now_mono = time.monotonic()
        with self._depth_cache_lock:
            if symbol in self._depth_cache:
                ts, cached_res = self._depth_cache[symbol]
                effective_ttl = self._depth_cache_ttl
                try:
                    from market.calendar import is_market_open

                    exch = symbol.split(":")[0] if ":" in symbol else "NSE"
                    if not is_market_open(exch):
                        effective_ttl = 300.0
                except Exception as e_suppressed:
                    logger.debug(f"[brokers.fyers] Non-fatal exception suppressed: {e_suppressed}")
                if (now_mono - ts) < effective_ttl:
                    return cached_res

        clean_upper = symbol.upper().strip()
        if clean_upper.startswith(
            ("BINANCE:", "CRYPTO:", "COINBASE:", "BYBIT:")
        ) or clean_upper.endswith(("USDT", "USDC")):
            unavail_res = {
                "status": "UNAVAILABLE",
                "message": f"Instrument {symbol} is not supported on Fyers DOM",
            }
            with self._depth_cache_lock:
                self._depth_cache[symbol] = (now_mono, unavail_res)
            return unavail_res

        fyers_sym = _to_fyers_symbol(symbol)
        if "-INDEX" in fyers_sym:
            unavail_res = {
                "status": "UNAVAILABLE",
                "message": "Spot index instruments do not have market depth",
            }
            with self._depth_cache_lock:
                self._depth_cache[symbol] = (now_mono, unavail_res)
            return unavail_res

        try:
            from market.fyers_tbt_manager import FyersTbtManager, is_fresh_tbt_depth

            tbt = FyersTbtManager()
            with tbt._depth_lock:
                tbt_obj = (
                    tbt._depth_cache.get(symbol)
                    or tbt._depth_cache.get(fyers_sym)
                    or tbt._depth_cache.get(symbol.split(":")[-1])
                )
            if (
                tbt_obj
                and is_fresh_tbt_depth(tbt_obj)
                and (tbt_obj.get("bids") or tbt_obj.get("asks"))
            ):
                bids = [
                    {"price": b["price"], "volume": b["qty"], "orders": b["orders"]}
                    for b in tbt_obj.get("bids", [])[:5]
                ]
                asks = [
                    {"price": a["price"], "volume": a["qty"], "orders": a["orders"]}
                    for a in tbt_obj.get("asks", [])[:5]
                ]
                tbq = int(tbt_obj.get("tbq", 0))
                tsq = int(tbt_obj.get("tsq", 0))
                ratio = round(tbq / tsq, 3) if tsq > 0 else None
                ltp_val = float(tbt_obj.get("ltp", 0.0))
                return {
                    "status": "ok",
                    "market_data_state": "LIVE",
                    "symbol": symbol,
                    "fyers_symbol": fyers_sym,
                    "bids": bids,
                    "asks": asks,
                    "total_buy_qty": tbq,
                    "total_sell_qty": tsq,
                    "bid_ask_ratio": ratio,
                    "order_book_imbalance_ratio": ratio,
                    "atp": None,
                    "rolling_tick_vwap": tbt_obj.get("rolling_tick_vwap"),
                    "upper_circuit": None,
                    "lower_circuit": None,
                    "ltp": ltp_val,
                    "open": None,
                    "high": None,
                    "low": None,
                    "close": None,
                    "volume": None,
                    "oi": None,
                    "pdoi": None,
                    "oi_pct_change": None,
                    "ohlcv_status": "UNAVAILABLE",
                    "oi_status": "UNAVAILABLE",
                    "session_vwap_status": "UNAVAILABLE",
                    "received_at": tbt_obj["received_at"],
                    "provider": "FYERS_TBT_50",
                }
        except Exception as e_tbt:
            logger.debug(f"[FyersAPI] TBT depth cache check error: {e_tbt}")

        try:
            from market.websocket import ws_manager

            if getattr(ws_manager, "connected", False) and hasattr(ws_manager, "get_l2_depth"):
                l2_ws = ws_manager.get_l2_depth(fyers_sym) or ws_manager.get_l2_depth(symbol)
                if l2_ws and l2_ws.get("status") == "ok":
                    return l2_ws
        except Exception as e_l2ws:
            logger.debug(f"[FyersAPI] L2 WS DepthUpdate check error: {e_l2ws}")

        if _tr._cb_is_tripped(CircuitPlane.DATA_QUOTES):
            return {"status": "UNAVAILABLE", "message": "Circuit breaker OPEN"}

        try:
            fyers = self._get_fyers()
        except RuntimeError as e_sdk:
            return {"status": "UNAVAILABLE", "message": str(e_sdk)}

        if not fyers:
            return {"status": "UNAVAILABLE", "message": "Fyers broker session not authenticated"}

        try:
            _fyers_rate_limiter = _tr._facade_rate_limiter()
            if not _fyers_rate_limiter.acquire(category=FyersCallCategory.DEPTH_CHAIN):
                return {"status": "UNAVAILABLE", "message": "Fyers rate gate denied permit"}
            req_token_ts = getattr(self, "_token_ts", 0.0)
            data = fyers.depth({"symbol": fyers_sym, "ohlcv_flag": 1})
            if _tr._is_fyers_auth_error(data):
                logger.warning(
                    f"[FyersAPI] Market depth auth rejection ({data.get('message')}). Retrying after auto-reauth..."
                )
                if self._handle_auth_failure(failed_ts=req_token_ts):
                    fyers = self._get_fyers()
                    _fyers_rate_limiter = _tr._facade_rate_limiter()
                    if fyers and _fyers_rate_limiter.acquire(
                        category=FyersCallCategory.DEPTH_CHAIN
                    ):
                        data = fyers.depth({"symbol": fyers_sym, "ohlcv_flag": 1})

            if not isinstance(data, dict) or data.get("s") != "ok":
                err_msg = (
                    str(data.get("message", "Error fetching market depth"))
                    if isinstance(data, dict)
                    else "Invalid depth response"
                )
                _tr._record_fyers_failure_if_applicable(
                    data, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.DATA_QUOTES
                )
                unavail_res = {
                    "status": "UNAVAILABLE",
                    "message": err_msg,
                }
                with self._depth_cache_lock:
                    self._depth_cache[symbol] = (now_mono, unavail_res)
                return unavail_res
            _tr._facade_circuit_breaker().record_success(CircuitPlane.DATA_QUOTES)
            d = data.get("d", {}).get(fyers_sym, {})
            bids = d.get("bids", d.get("bid", []))
            asks = d.get("asks", d.get("ask", []))
            total_buy = int(d.get("totalbuyqty", 0) or 0)
            total_sell = int(d.get("totalsellqty", 0) or 0)
            ratio = round(total_buy / max(total_sell, 1), 3) if total_sell > 0 else 1.0
            depth_res = {
                "status": "ok",
                "market_data_state": "LIVE",
                "symbol": symbol,
                "fyers_symbol": fyers_sym,
                "bids": bids,
                "asks": asks,
                "total_buy_qty": total_buy,
                "total_sell_qty": total_sell,
                "bid_ask_ratio": ratio,
                "order_book_imbalance_ratio": ratio,
                "atp": float(d.get("atp", 0.0) or 0.0),
                "upper_circuit": float(d.get("upper_ckt", 0.0) or 0.0),
                "lower_circuit": float(d.get("lower_ckt", 0.0) or 0.0),
                "ltp": float(d.get("ltp", 0.0) or 0.0),
                "open": float(d.get("o", 0.0) or 0.0),
                "high": float(d.get("h", 0.0) or 0.0),
                "low": float(d.get("l", 0.0) or 0.0),
                "close": float(d.get("c", 0.0) or 0.0),
                "volume": int(d.get("v", 0) or 0),
                "oi": int(d.get("oi", 0) or 0),
                "pdoi": int(d.get("pdoi", 0) or 0),
                "oi_pct_change": float(d.get("oipercent", 0.0) or 0.0),
            }
            with self._depth_cache_lock:
                self._depth_cache[symbol] = (now_mono, depth_res)
            return depth_res
        except Exception as e:
            return {"status": "UNAVAILABLE", "error": str(e)}

    def get_market_status(self) -> dict[str, Any]:
        """Real-time market status for Indian exchanges (NSE, BSE, MCX, CDS)."""
        now_ts = time.time()
        if hasattr(self, "_market_status_cache"):
            cached_ts, cached_res = self._market_status_cache
            if (now_ts - cached_ts) < 30.0 and cached_res:
                return cached_res

        fyers = self._get_fyers()
        if not fyers:
            return {"status": "UNAVAILABLE", "message": "Fyers broker session not authenticated"}
        try:
            _fyers_rate_limiter = _tr._facade_rate_limiter()
            if not _fyers_rate_limiter.acquire(category=FyersCallCategory.DATA_AUX):
                return {"status": "UNAVAILABLE", "message": "Fyers rate gate denied permit"}
            res = fyers.market_status()
            if isinstance(res, dict) and res.get("s") == "ok":
                _tr._facade_circuit_breaker().record_success(CircuitPlane.DATA_QUOTES)
                status_res = {
                    "status": "ok",
                    "marketStatus": res.get("marketStatus", []),
                }
                self._market_status_cache = (now_ts, status_res)
                return status_res
            _tr._record_fyers_failure_if_applicable(
                res, default_status_code=0, plane=CircuitPlane.DATA_QUOTES
            )
            return {"status": "error", "raw": res}
        except Exception as e:
            return {"status": "error", "message": str(e)}
