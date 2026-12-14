"""Fyers options chain, expiry resolution, futures chain, and expired-expiry discovery mixin."""

from __future__ import annotations

import datetime as dt
from datetime import datetime, timezone
import logging
import os
import time
from typing import Any, Optional

from brokers.base import OptionsContract, Quote
from brokers.fyers_parts import transport as _tr
from brokers.fyers_parts.symbols import (
    _get_fyers_contract_lot_size,
    _parse_expiry_from_fyers_symbol,
    to_fyers_symbol as _to_fyers_symbol,
)
from config.constants import IST
from market.fyers_circuit_breaker import CircuitPlane
from market.fyers_rate_gate import FyersCallCategory

logger = logging.getLogger("brokers.fyers")


class FyersOptionsChainMixin:
    """Options chain, snapshot, expiry lookup, and futures chain for FyersAPI."""

    _expiry_ts_cache: dict[str, tuple[float, str]] = {}
    _expiries_dates_cache: dict[str, tuple[float, list[str]]] = {}

    def get_options_chain(
        self,
        underlying: str,
        expiry: Optional[str] = None,
        *,
        strikecount: int = 20,
        rate_gate_acquired: bool = False,
    ) -> list[OptionsContract]:
        """Fyers options chain with live Greeks, delta-OI, and institutional PCR via SDK."""
        fyers = self._get_fyers()
        if not fyers:
            return []
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.DATA_CHAIN):
            _tr._warn_circuit_breaker_open("options chain", underlying)
            return []
        try:
            fyers_sym = _to_fyers_symbol(underlying)
            if (
                "-INDEX" not in fyers_sym
                and "-EQ" not in fyers_sym
                and not fyers_sym.startswith("MCX:")
            ):
                fyers_sym = f"NSE:{fyers_sym.split(':')[-1]}-EQ"

            eff_strikecount = max(2, min(int(strikecount or 20), 50))
            params: dict[str, Any] = {
                "symbol": fyers_sym,
                "strikecount": eff_strikecount,
                "greeks": "1",
            }

            if expiry:
                if str(expiry).isdigit():
                    params["timestamp"] = str(expiry)
                else:
                    exp_ts = self._resolve_expiry_timestamp(fyers_sym, expiry)
                    if exp_ts:
                        params["timestamp"] = str(exp_ts)

            _fyers_rate_limiter = _tr._facade_rate_limiter()
            if not rate_gate_acquired:
                if not _fyers_rate_limiter.acquire(category=FyersCallCategory.DEPTH_CHAIN):
                    _tr._log_rate_gate_denied(
                        f"DEPTH_CHAIN optionchain ({underlying})",
                        default_level=logging.INFO,
                    )
                    if not isinstance(getattr(self, "_last_oc_failure_by_sym", None), dict):
                        self._last_oc_failure_by_sym = {}
                    self._last_oc_failure_by_sym[fyers_sym] = time.monotonic()
                    return []
            _oc_inflight = _tr._begin_fyers_inflight(FyersCallCategory.DEPTH_CHAIN)
            _oc_t0 = time.perf_counter()
            req_token_ts = getattr(self, "_token_ts", 0.0)
            data = None
            try:
                data = _tr._call_sdk_read_with_transient_retry(lambda: fyers.optionchain(params))
            finally:
                _tr._end_fyers_inflight(
                    FyersCallCategory.DEPTH_CHAIN,
                    _oc_t0,
                    acquired_inflight=_oc_inflight,
                    success=isinstance(data, dict) and data.get("s") == "ok",
                )
            if _tr._is_fyers_auth_error(data):
                logger.warning(
                    f"[FyersAPI] Optionchain auth rejection ({data.get('message')}). Retrying after auto-reauth..."
                )
                if self._handle_auth_failure(failed_ts=req_token_ts):
                    fyers = self._get_fyers()
                    _fyers_rate_limiter = _tr._facade_rate_limiter()
                    if fyers and _fyers_rate_limiter.acquire(
                        category=FyersCallCategory.DEPTH_CHAIN,
                        timeout=2.5,
                    ):
                        data = fyers.optionchain(params)

            if not isinstance(data, dict) or data.get("s") != "ok":
                err_msg = (
                    str(data.get("message", "Fyers options chain error"))
                    if isinstance(data, dict)
                    else "Invalid options chain response"
                )
                _tr._record_fyers_failure_if_applicable(
                    data, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.DATA_CHAIN
                )
                if not isinstance(getattr(self, "_last_oc_failure_by_sym", None), dict):
                    self._last_oc_failure_by_sym = {}
                self._last_oc_failure_by_sym[fyers_sym] = time.monotonic()
                return []
            _tr._facade_circuit_breaker().record_success(CircuitPlane.DATA_CHAIN)
            payload = data.get("data", {})
            chain: list[OptionsContract] = []

            spot_ltp = 0.0
            spot_prev_close = 0.0
            spot_ch = 0.0
            spot_chp = 0.0
            spot_row_sym = ""
            for raw_row in payload.get("optionsChain", []) or []:
                if raw_row.get("strike_price") == -1:
                    spot_ltp = float(raw_row.get("ltp", 0.0) or 0.0)
                    spot_prev_close = float(
                        raw_row.get("prev_close_price", raw_row.get("prev_close", 0.0)) or 0.0
                    )
                    spot_ch = float(raw_row.get("ch", 0.0) or 0.0)
                    spot_chp = float(raw_row.get("chp", 0.0) or 0.0)
                    spot_row_sym = str(raw_row.get("symbol", "") or "")
                    break

            vix_raw = payload.get("indiavixData")
            vix_ltp = float(vix_raw.get("ltp", 0.0) or 0.0) if isinstance(vix_raw, dict) else 0.0

            try:
                from market.quotes import inject_cached_quote

                if spot_ltp > 0:
                    spot_q = Quote(
                        symbol=fyers_sym,
                        last_price=spot_ltp,
                        close=spot_prev_close,
                        change=spot_ch,
                        change_pct=spot_chp,
                        source="BROKER_OPTIONCHAIN",
                        provider="fyers",
                        data_state="LIVE",
                    )
                    inject_cached_quote(fyers_sym, spot_q)
                    inject_cached_quote(underlying, spot_q)
                    if spot_row_sym and spot_row_sym != fyers_sym:
                        inject_cached_quote(spot_row_sym, spot_q)
                if isinstance(vix_raw, dict) and vix_ltp > 0:
                    vix_q = Quote(
                        symbol="NSE:INDIAVIX-INDEX",
                        last_price=vix_ltp,
                        close=float(
                            vix_raw.get("prev_close_price", vix_raw.get("prev_close", 0.0)) or 0.0
                        ),
                        change=float(vix_raw.get("ch", 0.0) or 0.0),
                        change_pct=float(vix_raw.get("chp", 0.0) or 0.0),
                        source="BROKER_OPTIONCHAIN",
                        provider="fyers",
                        data_state="LIVE",
                    )
                    inject_cached_quote("NSE:INDIAVIX-INDEX", vix_q)
                    inject_cached_quote("INDIAVIX", vix_q)
            except Exception as exc:
                logger.debug("[FyersAPI] Optionchain quote cache injection skipped: %s", exc)

            oc_meta = {
                "underlying": underlying,
                "spot_ltp": spot_ltp if spot_ltp > 0 else None,
                "call_oi": payload.get("callOi", 0),
                "put_oi": payload.get("putOi", 0),
                "pcr": round(
                    float(payload.get("putOi", 0) or 0)
                    / max(float(payload.get("callOi", 1) or 1), 1),
                    4,
                ),
                "expiry_data": payload.get("expiryData", []),
                "indiavix": vix_ltp if vix_ltp > 0 else None,
            }
            meta_lock = getattr(self, "_oc_meta_lock", None)
            if meta_lock is not None:
                with meta_lock:
                    if not hasattr(self, "_oc_meta_by_sym"):
                        self._oc_meta_by_sym = {}
                    self._oc_meta_by_sym[str(underlying or "").upper().strip()] = oc_meta
                    self._last_oc_metadata = oc_meta
            else:
                self._last_oc_metadata = oc_meta

            now_ts = time.time()
            all_dates = []
            for item in payload.get("expiryData", []):
                d_str = item.get("date", "")
                exp_val = item.get("expiry")
                if "-" in d_str and exp_val:
                    d_parts = d_str.split("-")
                    if len(d_parts) == 3:
                        iso = f"{d_parts[2]}-{d_parts[1]}-{d_parts[0]}"
                        self._expiry_ts_cache[f"{fyers_sym}:{iso}"] = (now_ts, str(exp_val))
                        all_dates.append(iso)
            if all_dates:
                self._expiries_dates_cache[fyers_sym] = (now_ts, sorted(set(all_dates)))

            def _parse_greek_val(val: Any) -> Optional[float]:
                if val is None or val == "":
                    return None
                try:
                    return float(val)
                except (ValueError, TypeError):
                    return None

            raw_oc_items = payload.get("optionsChain", []) or []
            _missing_lot_syms = [
                str(it.get("symbol") or "").strip()
                for it in raw_oc_items
                if it.get("strike_price") not in (None, -1)
                and str(it.get("option_type", "")).upper() in ("CE", "PE")
                and int(it.get("lotSize", 0) or 0) <= 1
                and it.get("symbol")
            ]
            _batch_lot_map: dict[str, int] = {}
            if _missing_lot_syms:
                try:
                    from market.symbol_master import get_lot_sizes_batch

                    _batch_lot_map = get_lot_sizes_batch(_missing_lot_syms)
                except Exception as exc_lot_batch:
                    logger.debug(f"[fyers] Batch option lot lookup skipped: {exc_lot_batch}")
                    _batch_lot_map = {}
            _und_fallback_lot = 0

            for item in raw_oc_items:
                stk = item.get("strike_price")
                if stk is None or stk == -1:
                    continue

                opt_type = str(item.get("option_type", "")).upper()
                if opt_type not in ("CE", "PE"):
                    continue

                greeks = item.get("greeks") or {}
                raw_expiry = item.get("expiry", expiry or "")
                if not raw_expiry:
                    sym_str = item.get("symbol", "")
                    raw_expiry = _parse_expiry_from_fyers_symbol(sym_str, opt_type) or ""

                contract_sym = item.get("symbol", "")
                contract_ltp = float(item.get("ltp", 0.0) or 0.0)
                contract_oi = int(item.get("oi", 0) or 0)
                contract_vol = int(item.get("volume", 0) or 0)
                contract_bid = float(item.get("bid", 0.0) or 0.0) or None
                contract_ask = float(item.get("ask", 0.0) or 0.0) or None

                contract_obj = OptionsContract(
                    symbol=contract_sym,
                    underlying=underlying,
                    expiry=raw_expiry,
                    strike=float(stk),
                    option_type=opt_type,
                    last_price=contract_ltp,
                    oi=contract_oi,
                    oi_change=int(item.get("doi", item.get("oich", item.get("oiChange", 0))) or 0),
                    pchange_oi=float(item.get("pdoi", item.get("oichp", 0.0)) or 0.0) or None,
                    volume=contract_vol,
                    iv=_parse_greek_val(greeks.get("iv")),
                    delta=_parse_greek_val(greeks.get("delta")),
                    gamma=_parse_greek_val(greeks.get("gamma")),
                    theta=_parse_greek_val(greeks.get("theta")),
                    vega=_parse_greek_val(greeks.get("vega")),
                    bid=contract_bid,
                    ask=contract_ask,
                    lot_size=(
                        int(item.get("lotSize", 0) or 0)
                        if int(item.get("lotSize", 0) or 0) > 1
                        else (
                            _batch_lot_map[contract_sym]
                            if _batch_lot_map.get(contract_sym, 0) > 1
                            else (
                                _und_fallback_lot
                                or (
                                    _und_fallback_lot := _get_fyers_contract_lot_size(
                                        contract_sym, underlying
                                    )
                                )
                            )
                        )
                    ),
                    exchange=(
                        "MCX"
                        if (contract_sym.startswith("MCX:") or fyers_sym.startswith("MCX:"))
                        else (
                            "BFO"
                            if (
                                contract_sym.startswith("BSE:")
                                or fyers_sym.startswith("BSE:")
                                or str(underlying or "").upper() in ("SENSEX", "BANKEX", "SENSEX50")
                            )
                            else "NFO"
                        )
                    ),
                )
                chain.append(contract_obj)
                if contract_sym and contract_ltp > 0:
                    try:
                        from market.quotes import inject_cached_quote

                        inject_cached_quote(
                            contract_sym,
                            Quote(
                                symbol=contract_sym,
                                last_price=contract_ltp,
                                volume=contract_vol,
                                oi=contract_oi,
                                bid=contract_bid,
                                ask=contract_ask,
                                source="BROKER_OPTIONCHAIN",
                                provider="fyers",
                                data_state="LIVE",
                            ),
                        )
                    except Exception as exc_inj:
                        logger.debug(
                            "[FyersAPI] Option contract cache injection skipped for %s: %s",
                            contract_sym,
                            exc_inj,
                        )
            return chain
        except Exception:
            return []

    @staticmethod
    def _resolve_expiries_from_symbol_master(
        underlying: str,
    ) -> tuple[list[str], dict[str, str]]:
        """Tier-0 zero-REST expiry lookup from official NSE_FO / BSE_FO symbol master CSVs."""
        try:
            from market.instrument_master import get_master_expiries_and_epochs
            from market.instruments import resolve_corporate_alias
            from market.symbol_master import (
                _IN_MEMORY_CACHE as _SM_MEM_CACHE,
                _cache_path as _sm_cache_path,
                _get_underlying_rows_index,
                _is_fresh as _sm_is_fresh,
                get_active_expiries,
                load_master,
            )

            s = str(underlying or "").strip().upper()
            exch = None
            if ":" in s:
                exch, s = s.split(":", 1)
                exch = exch.strip().upper()
            clean = s.replace("-INDEX", "").replace("-EQ", "").replace("-BE", "").strip()
            alias_map = {
                "NIFTY50": "NIFTY",
                "NIFTY_50": "NIFTY",
                "NIFTYBANK": "BANKNIFTY",
                "NIFTYFINSERVICE": "FINNIFTY",
                "FIN_NIFTY": "FINNIFTY",
                "NIFTYMIDCAP100": "MIDCPNIFTY",
                "NIFTYMIDSELECT": "MIDCPNIFTY",
                "MIDCAP": "MIDCPNIFTY",
            }
            clean = resolve_corporate_alias(alias_map.get(clean, clean))
            target_exch = exch or ("BSE" if clean in ("SENSEX", "BANKEX") else "NSE")
            master_name = "BSE_FO" if target_exch == "BSE" else "NSE_FO"
            now_ts = int(time.time())
            is_test_runner = bool(
                os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
            )
            if (
                not is_test_runner
                and master_name not in _SM_MEM_CACHE
                and _sm_is_fresh(_sm_cache_path(master_name))
            ):
                today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                sql_dates, sql_epochs = get_master_expiries_and_epochs(
                    master_name,
                    clean,
                    min_expiry_epoch=now_ts - 86400,
                    fresh_date_prefix=today_utc,
                )
                if sql_dates and sql_epochs:
                    return sql_dates, sql_epochs
            active_dates = get_active_expiries(underlying, exch=target_exch)
            if not active_dates:
                return [], {}
            date_strs = [d.isoformat() for d in active_dates]
            epoch_map: dict[str, str] = {}
            master_data = load_master(master_name, offline_fallback=True)
            rows_iter = _get_underlying_rows_index(master_name, master_data).get(clean, ())
            for row in rows_iter:
                ep = row.get("expiryDate")
                if ep and int(ep) >= now_ts - 86400:
                    iso = datetime.fromtimestamp(int(ep), timezone.utc).date().isoformat()
                    if iso not in epoch_map:
                        epoch_map[iso] = str(int(ep))
            return sorted(set(date_strs)), epoch_map
        except Exception:
            return [], {}

    def get_expiries(self, underlying: str) -> list[str]:
        """Extract all official available expiry dates (Tier-0 SymbolMaster -> 12h cache -> optionchain)."""
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.DATA_CHAIN):
            return []
        fyers_sym = _to_fyers_symbol(underlying)
        now_ts = time.time()
        cached = self._expiries_dates_cache.get(fyers_sym)
        if cached and (now_ts - cached[0] < 43200.0):
            return list(cached[1])

        fyers = self._get_fyers()
        is_mock_or_fake_sdk = fyers is not None and not getattr(
            type(fyers), "__module__", ""
        ).startswith("fyers_apiv3")
        if not is_mock_or_fake_sdk:
            tier0_dates, tier0_epochs = self._resolve_expiries_from_symbol_master(underlying)
            if tier0_dates:
                for iso, ep in tier0_epochs.items():
                    self._expiry_ts_cache[f"{fyers_sym}:{iso}"] = (now_ts, ep)
                self._expiries_dates_cache[fyers_sym] = (now_ts, tier0_dates)
                return list(tier0_dates)

        if not fyers:
            return []

        try:
            _fyers_rate_limiter = _tr._facade_rate_limiter()
            if not _fyers_rate_limiter.acquire(category=FyersCallCategory.DEPTH_CHAIN, timeout=3.5):
                _tr._log_rate_gate_denied(f"expiries ({fyers_sym})", default_level=logging.INFO)
                return []
            data = _tr._record_sdk_outcome(
                fyers.optionchain({"symbol": fyers_sym, "strikecount": 1}),
                plane=CircuitPlane.DATA_CHAIN,
            )
            if not isinstance(data, dict) or data.get("s") != "ok":
                return []
            expiry_data = data.get("data", {}).get("expiryData", [])
            dates = []
            for item in expiry_data:
                d_str = item.get("date", "")
                exp_val = item.get("expiry")
                if "-" in d_str:
                    parts = d_str.split("-")
                    if len(parts) == 3:
                        iso_date = f"{parts[2]}-{parts[1]}-{parts[0]}"
                        dates.append(iso_date)
                        if exp_val:
                            self._expiry_ts_cache[f"{fyers_sym}:{iso_date}"] = (
                                now_ts,
                                str(exp_val),
                            )
            res = sorted(set(dates))
            self._expiries_dates_cache[fyers_sym] = (now_ts, res)
            return res
        except Exception as exc:
            _tr._record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.DATA_CHAIN)
            logger.warning(
                f"[FyersAPI] Failed to get expiries for {fyers_sym}: {exc}", exc_info=True
            )
            return []

    def _resolve_expiry_timestamp(self, fyers_symbol: str, target_expiry_iso: str) -> Optional[str]:
        """Convert YYYY-MM-DD to Fyers epoch timestamp with 12h TTL cache."""
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.DATA_CHAIN):
            return None
        cache_key = f"{fyers_symbol}:{target_expiry_iso}"
        now_ts = time.time()
        cached = self._expiry_ts_cache.get(cache_key)
        if cached and (now_ts - cached[0] < 43200.0):
            return cached[1]

        fyers = self._get_fyers()
        is_mock_or_fake_sdk = fyers is not None and not getattr(
            type(fyers), "__module__", ""
        ).startswith("fyers_apiv3")
        if not is_mock_or_fake_sdk:
            tier0_dates, tier0_epochs = self._resolve_expiries_from_symbol_master(fyers_symbol)
            if tier0_dates:
                for iso, ep in tier0_epochs.items():
                    self._expiry_ts_cache[f"{fyers_symbol}:{iso}"] = (now_ts, ep)
                self._expiries_dates_cache[fyers_symbol] = (now_ts, tier0_dates)
                if target_expiry_iso in tier0_epochs:
                    return tier0_epochs[target_expiry_iso]

        if not fyers:
            return None
        try:
            _fyers_rate_limiter = _tr._facade_rate_limiter()
            if not _fyers_rate_limiter.acquire(category=FyersCallCategory.DEPTH_CHAIN, timeout=3.5):
                return None
            data = _tr._record_sdk_outcome(
                fyers.optionchain({"symbol": fyers_symbol, "strikecount": 1}),
                plane=CircuitPlane.DATA_CHAIN,
            )
            if not isinstance(data, dict) or data.get("s") != "ok":
                return None
            expiry_data = data.get("data", {}).get("expiryData", [])
            parts = target_expiry_iso.split("-")
            fyers_date_format = (
                f"{parts[2]}-{parts[1]}-{parts[0]}" if len(parts) == 3 else target_expiry_iso
            )
            matched_expiry = None
            all_dates = []
            for item in expiry_data:
                d_str = item.get("date", "")
                exp_val = item.get("expiry")
                if "-" in d_str and exp_val:
                    d_parts = d_str.split("-")
                    if len(d_parts) == 3:
                        iso = f"{d_parts[2]}-{d_parts[1]}-{d_parts[0]}"
                        self._expiry_ts_cache[f"{fyers_symbol}:{iso}"] = (now_ts, str(exp_val))
                        all_dates.append(iso)
                if item.get("date") == fyers_date_format and exp_val:
                    matched_expiry = str(exp_val)

            if all_dates:
                self._expiries_dates_cache[fyers_symbol] = (now_ts, sorted(set(all_dates)))

            if matched_expiry:
                self._expiry_ts_cache[cache_key] = (now_ts, matched_expiry)
                return matched_expiry
        except Exception as exc:
            _tr._record_fyers_failure_if_applicable(err_msg=str(exc), plane=CircuitPlane.DATA_CHAIN)
            logger.warning(
                f"[FyersAPI] Failed to resolve expiry timestamp for {fyers_symbol} ({target_expiry_iso}): {exc}",
                exc_info=True,
            )
        return None

    def get_options_snapshot(
        self,
        underlying: str,
        expiry: Optional[str] = None,
    ) -> tuple[list[OptionsContract], Optional[float], list[str], dict[str, Any]]:
        """Unified options snapshot returning (contracts, live_spot_price, available_expiries, source_info)."""
        chain = self.get_options_chain(underlying, expiry)
        meta_lock = getattr(self, "_oc_meta_lock", None)
        u_key = str(underlying or "").upper().strip()
        if meta_lock is not None:
            with meta_lock:
                meta = dict(
                    getattr(self, "_oc_meta_by_sym", {}).get(u_key)
                    or getattr(self, "_last_oc_metadata", {})
                    or {}
                )
        else:
            meta = getattr(self, "_last_oc_metadata", {})
        cached_spot = meta.get("spot_ltp") if isinstance(meta, dict) else None
        spot = (
            float(cached_spot)
            if cached_spot and float(cached_spot) > 0
            else self.get_ltp(underlying)
        )
        expiries = sorted({c.expiry for c in chain if c.expiry}) if chain else []
        if not expiries:
            expiries = self.get_expiries(underlying)

        source_info = {
            "provider": "fyers",
            "source": "BROKER_REST",
            "data_state": "LIVE",
            "is_realtime": True,
            "pcr": meta.get("pcr"),
            "call_oi": meta.get("call_oi"),
            "put_oi": meta.get("put_oi"),
            "indiavix": meta.get("indiavix"),
            "as_of": datetime.now(timezone.utc).isoformat(),
        }
        return chain, spot, expiries, source_info

    def get_futures_chain(self, underlying: str, *, ttl_seconds: float = 20.0) -> dict[str, Any]:
        """Fetch active futures chain (near/next/far contracts, LTP, OI) via Fyers futures_chain API."""
        fyers_sym = _to_fyers_symbol(underlying)
        fc_cache = getattr(self, "_futures_chain_cache", None)
        if not isinstance(fc_cache, dict):
            fc_cache = {}
            self._futures_chain_cache = fc_cache
        now_fc = time.time()
        if ttl_seconds > 0 and fyers_sym in fc_cache:
            ts_fc, cached_fc = fc_cache[fyers_sym]
            if (now_fc - ts_fc) < ttl_seconds:
                return dict(cached_fc)
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.DATA_CHAIN):
            return {"status": "UNAVAILABLE", "message": "Circuit breaker OPEN", "contracts": []}
        fyers = self._get_fyers()
        if not fyers or not _tr._is_real_sdk_method(fyers, "futures_chain"):
            return {
                "status": "UNAVAILABLE",
                "message": "Fyers futures_chain endpoint unavailable",
                "contracts": [],
            }
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.DEPTH_CHAIN):
            return {"status": "UNAVAILABLE", "message": "Rate gate denied permit", "contracts": []}
        try:
            res = fyers.futures_chain({"symbol": fyers_sym})
            if not isinstance(res, dict) or res.get("s") != "ok":
                err_msg = (
                    str(res.get("message", "futures_chain error"))
                    if isinstance(res, dict)
                    else "Invalid response"
                )
                _tr._record_fyers_failure_if_applicable(
                    res, err_msg=err_msg, default_status_code=0, plane=CircuitPlane.DATA_CHAIN
                )
                return {"status": "UNAVAILABLE", "message": err_msg, "contracts": []}
            _tr._facade_circuit_breaker().record_success(CircuitPlane.DATA_CHAIN)
            payload = res.get("data", {})
            if isinstance(payload, list):
                raw_list = payload
            elif isinstance(payload, dict):
                raw_list = payload.get("futuresChain") or payload.get("futures_chain") or []
            else:
                raw_list = []
            contracts: list[dict[str, Any]] = []
            spot_price: Optional[float] = None
            for item in raw_list:
                if not isinstance(item, dict):
                    continue
                sym_str = str(item.get("symbol", "") or "")
                exp_raw = str(item.get("expiry", item.get("expiryDate", "")) or "")
                item_ltp = float(item.get("ltp", item.get("lp", 0.0)) or 0.0)
                if not exp_raw and sym_str and not sym_str.upper().endswith("FUT"):
                    if item_ltp > 0:
                        spot_price = item_ltp
                    continue
                contracts.append(
                    {
                        "symbol": sym_str,
                        "expiry": exp_raw,
                        "ltp": item_ltp,
                        "oi": int(item.get("oi", 0) or 0),
                        "oi_change": int(item.get("oich", item.get("doi", 0)) or 0),
                        "volume": int(item.get("volume", 0) or 0),
                        "change_pct": float(item.get("chp", item.get("change_pct", 0.0)) or 0.0),
                        "bid": float(item.get("bid", item.get("bid_price", 0.0)) or 0.0) or None,
                        "ask": float(item.get("ask", item.get("ask_price", 0.0)) or 0.0) or None,
                    }
                )
            res_fc = {
                "status": "ok",
                "provider": "fyers",
                "underlying": underlying,
                "fyers_symbol": fyers_sym,
                "spot_price": spot_price,
                "contracts": contracts,
            }
            fc_cache[fyers_sym] = (time.time(), res_fc)
            return res_fc
        except Exception as exc:
            return {"status": "UNAVAILABLE", "message": str(exc), "contracts": []}

    def get_expired_expiries(
        self,
        underlying: str,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
    ) -> list[str]:
        """Fetch historical expired F&O expiry dates via /history/fno/expired/expiry-dates (range_to < today)."""
        if _tr._facade_circuit_breaker().is_tripped(CircuitPlane.DATA_HISTORICAL):
            return []
        fyers = self._get_fyers()
        if not fyers or not _tr._is_real_sdk_method(fyers, "expiry_dates"):
            return []
        fyers_sym = _to_fyers_symbol(underlying)
        yesterday_d = datetime.now(IST).date() - dt.timedelta(days=1)
        range_to_d = yesterday_d
        if to_date:
            try:
                parsed_to = dt.date.fromisoformat(to_date.strip()[:10])
                range_to_d = min(parsed_to, yesterday_d)
            except ValueError as e_to_dt:
                logger.debug(f"[FyersAPI] Invalid to_date={to_date!r}: {e_to_dt}")
        range_from_d = range_to_d - dt.timedelta(days=180)
        if from_date:
            try:
                parsed_from = dt.date.fromisoformat(from_date.strip()[:10])
                if parsed_from <= range_to_d:
                    range_from_d = parsed_from
            except ValueError as e_from_dt:
                logger.debug(f"[FyersAPI] Invalid from_date={from_date!r}: {e_from_dt}")
        _fyers_rate_limiter = _tr._facade_rate_limiter()
        if not _fyers_rate_limiter.acquire(category=FyersCallCategory.HISTORICAL):
            return []
        try:
            exp_res = _tr._call_sdk_read_with_transient_retry(
                lambda: fyers.expiry_dates(
                    {
                        "symbol": fyers_sym,
                        "date_format": 1,
                        "range_from": range_from_d.strftime("%Y-%m-%d"),
                        "range_to": range_to_d.strftime("%Y-%m-%d"),
                    }
                )
            )
            if not isinstance(exp_res, dict) or exp_res.get("s") != "ok":
                _tr._record_fyers_failure_if_applicable(
                    exp_res, default_status_code=0, plane=CircuitPlane.DATA_HISTORICAL
                )
                return []
            _tr._facade_circuit_breaker().record_success(CircuitPlane.DATA_HISTORICAL)
            data_blk = exp_res.get("data") or {}
            if isinstance(data_blk, dict):
                nested_exps = data_blk.get("expiry_dates") or {}
                raw_exp = (
                    (nested_exps.get("options") if isinstance(nested_exps, dict) else None)
                    or (nested_exps.get("futures") if isinstance(nested_exps, dict) else None)
                    or data_blk.get("expiry")
                    or []
                )
            else:
                raw_exp = []
            out: list[str] = []
            for item in raw_exp:
                d_str = str(item.get("date", "") if isinstance(item, dict) else item).strip()
                if len(d_str) == 10 and d_str[4] == "-":
                    out.append(d_str)
                elif "-" in d_str:
                    parts = d_str.split("-")
                    if len(parts) == 3 and len(parts[2]) == 4:
                        out.append(f"{parts[2]}-{parts[1]}-{parts[0]}")
            return sorted(set(out))
        except Exception as exc:
            logger.debug(f"[FyersAPI] get_expired_expiries failed for {fyers_sym}: {exc}")
            return []
