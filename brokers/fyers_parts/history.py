"""Fyers historical OHLCV candles, expired F&O history, and expired contracts discovery mixin."""

from __future__ import annotations

import datetime as dt
from datetime import datetime, timedelta, timezone
import logging
import math
import time
from typing import Any, Optional

from brokers.fyers_parts import transport as _tr
from brokers.fyers_parts.symbols import to_fyers_symbol as _to_fyers_symbol
from config.constants import IST
from market.fyers_circuit_breaker import CircuitPlane
from market.fyers_rate_gate import FyersCallCategory

logger = logging.getLogger("brokers.fyers")


class FyersHistoryMixin:
    """Historical equity, index, seconds, and expired F&O data methods for FyersAPI."""

    def get_historical_data(
        self,
        symbol: str,
        exchange: str = "NSE",
        interval: str = "day",
        from_date: Optional[datetime] = None,
        to_date: Optional[datetime] = None,
    ) -> list[dict]:
        """Fetch institutional OHLCV candles using Fyers official history API."""
        from config.market_universes import CRYPTO_BASE_ASSETS, CRYPTO_SYMBOLS

        clean_sym_check = str(symbol).upper().split(":")[-1].strip()
        if (
            clean_sym_check in CRYPTO_SYMBOLS
            or clean_sym_check in CRYPTO_BASE_ASSETS
            or clean_sym_check.endswith(("USDT", "USDC"))
            or (exchange and str(exchange).upper() in ("CRYPTO", "BINANCE"))
            or str(symbol).upper().startswith(("CRYPTO:", "BINANCE:", "BYBIT:", "COINBASE:"))
        ):
            logger.debug(
                f"[FyersAPI] Proactively bypassed historical data for non-broker crypto asset '{symbol}'"
            )
            return []

        fyers = self._get_fyers()
        if not fyers:
            raise RuntimeError("Fyers broker not initialized or logged in")
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.DATA_HISTORICAL):
            _tr._warn_circuit_breaker_open("historical data", symbol)
            return []

        fyers_sym = _to_fyers_symbol(symbol)
        if exchange and not fyers_sym.startswith(f"{exchange}:") and ":" not in fyers_sym:
            fyers_sym = f"{exchange.upper()}:{fyers_sym}"

        res_map = {
            "day": "D",
            "1d": "D",
            "d": "D",
            "60minute": "60",
            "60m": "60",
            "1h": "60",
            "30minute": "30",
            "30m": "30",
            "20minute": "20",
            "20m": "20",
            "15minute": "15",
            "15m": "15",
            "10minute": "10",
            "10m": "10",
            "5minute": "5",
            "5m": "5",
            "3minute": "3",
            "3m": "3",
            "2minute": "2",
            "2m": "2",
            "minute": "1",
            "1m": "1",
            "1minute": "1",
            "5s": "5S",
            "5second": "5S",
            "5seconds": "5S",
            "10s": "10S",
            "10second": "10S",
            "10seconds": "10S",
            "15s": "15S",
            "15second": "15S",
            "15seconds": "15S",
            "30s": "30S",
            "30second": "30S",
            "30seconds": "30S",
            "45s": "45S",
            "45second": "45S",
            "45seconds": "45S",
        }
        res_str = res_map.get(str(interval).lower(), "D")

        _fyers_rate_limiter = _tr._facade_rate_limiter()
        now = datetime.now(IST)
        if res_str.endswith("S") and getattr(_fyers_rate_limiter, "plan", "PRIME") == "STANDARD":
            logger.info(
                "[FyersAPI] Seconds historical data (%s) unavailable on FYERS Standard plan (Prime required).",
                res_str,
            )
            return []

        eff_to = to_date or now
        if eff_to.tzinfo is None:
            eff_to = eff_to.replace(tzinfo=IST)
        if not from_date:
            if res_str.endswith("S"):
                eff_from = eff_to - timedelta(days=2)
            elif res_str in ("1", "2", "3", "5"):
                eff_from = eff_to - timedelta(days=5)
            elif res_str in ("10", "15", "20", "30", "60"):
                eff_from = eff_to - timedelta(days=45)
            else:
                eff_from = eff_to - timedelta(days=365)
        else:
            eff_from = from_date if from_date.tzinfo is not None else from_date.replace(tzinfo=IST)

        if eff_from > eff_to:
            eff_from, eff_to = eff_to, eff_from
        if res_str.endswith("S"):
            sec_floor = now - timedelta(days=30)
            if eff_from < sec_floor:
                eff_from = sec_floor
            if eff_to < eff_from:
                return []

        if res_str in ("1", "2", "3", "5", "10", "15", "20", "30", "60"):
            max_chunk_days = 95
        elif res_str.endswith("S"):
            max_chunk_days = 25
        else:
            max_chunk_days = 360

        total_days = max(1, (eff_to - eff_from).days)
        chunks: list[tuple[datetime, datetime]] = []
        if total_days <= max_chunk_days:
            chunks.append((eff_from, eff_to))
        else:
            curr_start = eff_from
            while curr_start < eff_to:
                curr_end = min(curr_start + timedelta(days=max_chunk_days), eff_to)
                chunks.append((curr_start, curr_end))
                curr_start = curr_end + timedelta(days=1)

        is_futures = fyers_sym.endswith("FUT") or "-FUT" in fyers_sym or "FUT" in fyers_sym
        cont_flag = "0"

        all_candles: list[list] = []
        partial_chunks = False
        self._last_history_partial = False
        if getattr(self, "_history_partial_tls", None) is not None:
            self._history_partial_tls.value = False
        for c_from, c_to in chunks:
            if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.DATA_HISTORICAL):
                _tr._warn_circuit_breaker_open("historical data", fyers_sym)
                partial_chunks = True
                break
            _fyers_rate_limiter = _tr._facade_rate_limiter()
            if not _fyers_rate_limiter.acquire(category=FyersCallCategory.HISTORICAL):
                _tr._log_rate_gate_denied(
                    f"HISTORICAL chunk ({fyers_sym}, {c_from} to {c_to})",
                    default_level=logging.INFO,
                )
                partial_chunks = True
                break
            payload = {
                "symbol": fyers_sym,
                "resolution": res_str,
                "date_format": "1",
                "range_from": c_from.strftime("%Y-%m-%d"),
                "range_to": c_to.strftime("%Y-%m-%d"),
                "cont_flag": cont_flag,
            }
            try:
                _h_inflight = _tr._begin_fyers_inflight(FyersCallCategory.HISTORICAL)
                _h_t0 = time.perf_counter()
                req_token_ts = getattr(self, "_token_ts", 0.0)
                data = None
                try:
                    data = fyers.history(payload)
                finally:
                    _tr._end_fyers_inflight(
                        FyersCallCategory.HISTORICAL,
                        _h_t0,
                        acquired_inflight=_h_inflight,
                        success=isinstance(data, dict) and data.get("s") == "ok",
                    )
                if _tr._is_fyers_auth_error(data):
                    logger.warning(
                        f"[FyersAPI] History API auth rejection ({data.get('message')}). Retrying after auto-reauth..."
                    )
                    if self._handle_auth_failure(failed_ts=req_token_ts):
                        fyers = self._get_fyers()
                        _fyers_rate_limiter = _tr._facade_rate_limiter()
                        if fyers and _fyers_rate_limiter.acquire(
                            category=FyersCallCategory.HISTORICAL
                        ):
                            data = fyers.history(payload)
                if isinstance(data, dict) and data.get("s") == "ok":
                    all_candles.extend(data.get("candles", []))
                    _tr._facade_circuit_breaker().record_success(CircuitPlane.DATA_HISTORICAL)
                elif isinstance(data, dict):
                    err_msg = str(data.get("message", "History error"))
                    if _tr._is_fyers_auth_error(data):
                        _tr._record_fyers_failure_if_applicable(
                            data,
                            err_msg=err_msg,
                            default_status_code=-16,
                            plane=CircuitPlane.DATA_HISTORICAL,
                        )
                        partial_chunks = True
                        break
                    if data.get("code") == -300 or "valid symbol" in err_msg.lower():
                        if is_futures and payload.get("cont_flag", "0") == "0":
                            payload["cont_flag"] = "1"
                            try:
                                if _fyers_rate_limiter.acquire(
                                    category=FyersCallCategory.HISTORICAL
                                ):
                                    retry_data = fyers.history(payload)
                                    if isinstance(retry_data, dict) and retry_data.get("s") == "ok":
                                        all_candles.extend(retry_data.get("candles", []))
                                        _tr._facade_circuit_breaker().record_success(
                                            CircuitPlane.DATA_HISTORICAL
                                        )
                                        continue
                            except Exception as e_suppressed:
                                logger.debug(
                                    f"[brokers.fyers] Non-fatal exception suppressed: {e_suppressed}"
                                )

                        logger.warning(
                            f"[FyersAPI] Historical data not available for symbol '{fyers_sym}' (code -300). Contract may be expired or delisted: {err_msg}"
                        )
                        partial_chunks = True
                        break
                    if _tr._record_fyers_failure_if_applicable(
                        data,
                        err_msg=err_msg,
                        default_status_code=429,
                        plane=CircuitPlane.DATA_HISTORICAL,
                    ):
                        partial_chunks = True
                        break
            except Exception as exc:
                logger.warning(
                    f"[FyersAPI] Historical data fetch failed for {fyers_sym} ({res_str}, {c_from} to {c_to}): {exc}",
                    exc_info=True,
                )
                partial_chunks = True
                continue

        self._last_history_partial = partial_chunks
        if getattr(self, "_history_partial_tls", None) is not None:
            self._history_partial_tls.value = partial_chunks
        if partial_chunks and all_candles:
            logger.warning(
                f"[FyersAPI] PARTIAL_DATA: {fyers_sym} historical series truncated mid-chunk ({len(all_candles)} candles returned)."
            )

        seen_epochs = set()
        unique_candles = []
        for c in all_candles:
            if len(c) >= 6 and c[0] not in seen_epochs:
                seen_epochs.add(c[0])
                unique_candles.append(c)
        unique_candles.sort(key=lambda c: c[0])

        rows = []
        for c in unique_candles:
            epoch = c[0]
            dt_val = datetime.fromtimestamp(epoch, tz=timezone.utc)
            rows.append(
                {
                    "date": dt_val,
                    "open": float(c[1]),
                    "high": float(c[2]),
                    "low": float(c[3]),
                    "close": float(c[4]),
                    "volume": float(c[5]),
                }
            )
        return rows

    def get_expired_fno_history(
        self,
        symbol: str,
        exchange: str = "NFO",
        interval: str = "day",
        from_date: Optional[datetime] = None,
        to_date: Optional[datetime] = None,
        *,
        include_oi: bool = True,
        include_greeks: bool = True,
    ) -> list[dict]:
        """Fetch expired derivative candles through FYERS' dedicated Prime endpoint."""
        try:
            if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.DATA_HISTORICAL):
                logger.warning(
                    "[FyersAPI] DATA_HISTORICAL circuit open; skipping expired F&O fetch for %s",
                    symbol,
                )
                return []
            fyers = self._get_fyers()
            if not fyers or not hasattr(fyers, "fno_historical_data"):
                logger.warning("[FyersAPI] Expired F&O endpoint unavailable for %s", symbol)
                return []

            exchange_prefix = {"NFO": "NSE", "BFO": "BSE", "NSE": "NSE", "BSE": "BSE"}.get(
                exchange.upper(), exchange.upper()
            )
            qualified_symbol = symbol if ":" in symbol else f"{exchange_prefix}:{symbol}"
            fyers_symbol = _to_fyers_symbol(qualified_symbol)
            normalized_interval = str(interval).strip().lower()
            resolution_map = {
                "day": "1D",
                "1d": "1D",
                "d": "1D",
                "week": "1W",
                "1w": "1W",
                "month": "1M",
                "1mth": "1M",
                "minute": "1",
                "1minute": "1",
                "1m": "1",
                "2minute": "2",
                "2m": "2",
                "3minute": "3",
                "3m": "3",
                "5minute": "5",
                "5m": "5",
                "10minute": "10",
                "10m": "10",
                "15minute": "15",
                "15m": "15",
                "20minute": "20",
                "20m": "20",
                "30minute": "30",
                "30m": "30",
                "45minute": "45",
                "45m": "45",
                "60minute": "60",
                "60m": "60",
                "1hour": "60",
                "5s": "5S",
                "5seconds": "5S",
            }
            resolution = resolution_map.get(normalized_interval)
            if resolution is None:
                raise ValueError(f"Unsupported expired F&O resolution: {interval}")

            is_option = fyers_symbol.endswith(("CE", "PE"))
            request_greeks = bool(include_greeks and is_option)
            if include_greeks and not is_option:
                logger.info(
                    "[FyersAPI] Historical Greeks omitted for non-option contract %s",
                    fyers_symbol,
                )

            now = datetime.now(IST)
            range_to = to_date or now
            if range_to.tzinfo is None:
                range_to = range_to.replace(tzinfo=IST)
            range_from = from_date or (range_to - dt.timedelta(days=365))
            if range_from.tzinfo is None:
                range_from = range_from.replace(tzinfo=IST)
            if range_from > range_to:
                range_from, range_to = range_to, range_from

            if resolution.endswith("S"):
                max_chunk_days = 25
            elif resolution in ("1", "2", "3", "5", "10", "15") and (include_oi or request_greeks):
                max_chunk_days = 30
            else:
                max_chunk_days = 90
            chunks: list[tuple[datetime, datetime]] = []
            cursor = range_from
            while cursor <= range_to:
                chunk_end = min(cursor + dt.timedelta(days=max_chunk_days - 1), range_to)
                chunks.append((cursor, chunk_end))
                cursor = chunk_end + dt.timedelta(days=1)

            _fyers_rate_limiter = _tr._facade_rate_limiter()
            rows_by_epoch: dict[int, dict[str, Any]] = {}
            for chunk_start, chunk_end in chunks:
                if not _fyers_rate_limiter.acquire(category=FyersCallCategory.HISTORICAL):
                    logger.warning(
                        "[FyersAPI] Historical rate gate denied expired F&O request for %s",
                        fyers_symbol,
                    )
                    break
                payload: dict[str, Any] = {
                    "symbol": fyers_symbol,
                    "resolution": resolution,
                    "date_format": 1,
                    "range_from": chunk_start.strftime("%Y-%m-%d"),
                    "range_to": chunk_end.strftime("%Y-%m-%d"),
                    "include_oi": int(include_oi),
                    "include_greeks": int(request_greeks),
                }
                response = _tr._call_sdk_read_with_transient_retry(
                    lambda: fyers.fno_historical_data(payload),
                    delay_sec=0.5,
                )
                if not isinstance(response, dict):
                    logger.warning(
                        "[FyersAPI] Invalid expired F&O response for %s (%s)",
                        fyers_symbol,
                        type(response).__name__,
                    )
                    continue
                if response.get("s") == "no_data":
                    continue
                if response.get("s") != "ok":
                    error_message = str(
                        response.get("message", response.get("code", "unknown provider error"))
                    )
                    error_code = response.get("code", -1)
                    logger.warning(
                        "[FyersAPI] Expired F&O history unavailable for %s: %s",
                        fyers_symbol,
                        error_message,
                    )
                    _tr._record_fyers_failure_if_applicable(
                        response,
                        err_msg=error_message,
                        default_status_code=error_code if isinstance(error_code, int) else -1,
                        plane=CircuitPlane.DATA_HISTORICAL,
                    )
                    break

                _tr._facade_circuit_breaker().record_success(CircuitPlane.DATA_HISTORICAL)

                columns = response.get("columns")
                column_positions = (
                    {
                        str(name).strip().lower(): index
                        for index, name in enumerate(columns)
                        if isinstance(name, str)
                    }
                    if isinstance(columns, list)
                    else {}
                )
                iv_index = column_positions.get("implied_volatility", column_positions.get("iv"))
                optional_positions = {
                    "open_interest": column_positions.get("open_interest"),
                    "implied_volatility": iv_index,
                    "delta": column_positions.get("delta"),
                    "gamma": column_positions.get("gamma"),
                    "theta": column_positions.get("theta"),
                    "vega": column_positions.get("vega"),
                }
                expected_greek_fields = (
                    "implied_volatility",
                    "delta",
                    "gamma",
                    "theta",
                    "vega",
                )
                greek_columns_present = request_greeks and all(
                    optional_positions[field] is not None for field in expected_greek_fields
                )
                oi_column_present = bool(
                    include_oi and optional_positions["open_interest"] is not None
                )

                for candle in response.get("candles", []):
                    if not isinstance(candle, (list, tuple)) or len(candle) < 6:
                        continue
                    try:
                        epoch = int(candle[0])
                        candle_date = datetime.fromtimestamp(epoch, tz=timezone.utc)
                        base: dict[str, Any] = {
                            "date": candle_date,
                            "open": float(candle[1]),
                            "high": float(candle[2]),
                            "low": float(candle[3]),
                            "close": float(candle[4]),
                            "volume": float(candle[5]),
                            "data_provenance": "FYERS_EXPIRED_FNO_HISTORICAL",
                            "greeks_at": response.get("greeks_at", "candle_close"),
                        }
                        if include_oi:
                            base["open_interest"] = None
                        if request_greeks:
                            for field in expected_greek_fields:
                                base[field] = None
                            base["implied_volatility_unit"] = "PERCENT"
                        for field, index in optional_positions.items():
                            if index is None or index >= len(candle):
                                continue
                            value = candle[index]
                            if value is None:
                                base[field] = None
                                continue
                            parsed = float(value)
                            base[field] = parsed if math.isfinite(parsed) else None
                        base["open_interest_status"] = (
                            (
                                "AVAILABLE"
                                if oi_column_present and base.get("open_interest") is not None
                                else "UNAVAILABLE"
                            )
                            if include_oi
                            else "NOT_REQUESTED"
                        )
                        if not request_greeks or not greek_columns_present:
                            base["historical_greeks_status"] = (
                                "NOT_REQUESTED" if not request_greeks else "UNAVAILABLE"
                            )
                        else:
                            present_greeks = sum(
                                base.get(field) is not None for field in expected_greek_fields
                            )
                            base["historical_greeks_status"] = (
                                "AVAILABLE"
                                if present_greeks == len(expected_greek_fields)
                                else "PARTIAL"
                                if present_greeks > 0
                                else "UNAVAILABLE"
                            )
                        rows_by_epoch[epoch] = base
                    except (TypeError, ValueError, OverflowError, OSError) as exc:
                        logger.warning(
                            "[FyersAPI] Ignoring malformed expired F&O candle for %s: %s",
                            fyers_symbol,
                            exc,
                        )
            return [rows_by_epoch[key] for key in sorted(rows_by_epoch)]
        except Exception as e:
            logger.warning("[FyersAPI] get_expired_fno_history failed for %s: %s", symbol, e)
            return []

    def get_expired_fno_contracts(self, symbol: str, expiry_date: str) -> dict[str, Any]:
        """Discover expired F&O contract symbols for an underlying & expiry_date (YYYY-MM-DD)."""
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.DATA_HISTORICAL):
            return {"s": "error", "message": "Fyers circuit breaker OPEN", "contracts": []}
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.HISTORICAL):
            return {"s": "error", "message": "Fyers rate gate denied permit", "contracts": []}
        fyers = self._get_fyers()
        if not fyers or not _tr._is_real_sdk_method(fyers, "history_underlying_symbols"):
            return {
                "s": "error",
                "message": "Fyers history_underlying_symbols SDK method unavailable",
                "contracts": [],
            }
        fyers_sym = _to_fyers_symbol(symbol)
        try:
            res = _tr._call_sdk_read_with_transient_retry(
                lambda: fyers.history_underlying_symbols(
                    {"symbol": fyers_sym, "expiry_date": str(expiry_date)}
                )
            )
            if isinstance(res, dict) and res.get("s") == "ok":
                _tr._facade_circuit_breaker().record_success(CircuitPlane.DATA_HISTORICAL)
                return res
            _tr._record_fyers_failure_if_applicable(
                res, default_status_code=0, plane=CircuitPlane.DATA_HISTORICAL
            )
            return (
                res
                if isinstance(res, dict)
                else {"s": "error", "message": "Invalid response", "contracts": []}
            )
        except Exception as exc:
            return {"s": "error", "message": str(exc), "contracts": []}
