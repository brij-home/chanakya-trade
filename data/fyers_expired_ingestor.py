"""
data/fyers_expired_ingestor.py
──────────────────────────────
High-throughput Fyers Prime expired F&O + historical Greeks ingestor.

Implements the strict 3-step Fyers Prime API workflow:
  1. ``get_expired_expiries`` (``/history/fno/expired/expiry-dates``)
  2. ``get_expired_fno_contracts`` (ATM ±10 strike band selection)
  3. ``get_expired_fno_history`` (``1`` or ``5`` min / ``day``, <= 100 days/req,
     ``include_oi=1``, ``include_greeks=1`` STRICTLY for CE/PE — NEVER Futures)

Design & safety invariants:
  * Thread-safe client pacing capped strictly at <= 8.0 req/sec.
  * Dynamic ``columns`` parsing from provider JSON; missing/null Greeks stay SQL NULL (NaN).
  * ``s == "no_data"`` with empty candles is recorded cleanly as empty (not an error).
  * Atomic JSON checkpoint/resume manifest under ``<DATA_ROOT>/warehouse/lake/_manifests``.
  * Persists directly into ``DuckDBMarketLake.upsert_expired_fno_history(...)`` preserving
    distinct ``official_close`` vs ``expiry_settlement_price`` columns.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import numpy as np
import pandas as pd

from config.constants import IST_ZONE as _IST_ZONE
from config.paths import app_data_path
from storage.market_lake import (
    DuckDBMarketLake,
    compute_expiry_settlement_vwap,
    get_market_lake,
)

logger = logging.getLogger("data.fyers_expired_ingestor")

DEFAULT_EXPIRED_UNDERLYINGS: tuple[str, ...] = (
    "NIFTY",
    "BANKNIFTY",
    "FINNIFTY",
    "SENSEX",
    "BANKEX",
)
MAX_PRIME_EXPIRED_DAYS_PER_REQ = 100
DEFAULT_CHUNK_DAYS = 90
MAX_REQUESTS_PER_SEC = 8.0
DEFAULT_ATM_STRIKE_BAND = 10

_STRIKE_SUFFIX_RE = re.compile(r"(\d+(?:\.\d+)?)(CE|PE)$", re.IGNORECASE)


def _default_manifest_path() -> Path:
    return app_data_path("warehouse", "lake", "_manifests", "fyers_expired_manifest.json")


def _ist_now_iso() -> str:
    return datetime.now(_IST_ZONE).isoformat()


def _normalize_date_str(val: str | date | datetime) -> str:
    if isinstance(val, datetime):
        return val.date().isoformat()
    if isinstance(val, date):
        return val.isoformat()
    return str(val).strip()[:10]


def _normalize_exchange_for_underlying(underlying: str, symbol: str = "") -> str:
    sym_u = str(symbol or "").upper()
    und_u = str(underlying or "").upper()
    if sym_u.startswith(("BFO:", "BSE:")) or any(k in und_u for k in ("SENSEX", "BANKEX")):
        return "BFO"
    return "NFO"


@dataclass(frozen=True)
class ExpiredContractSpec:
    """Normalized metadata for a single expired F&O contract."""

    symbol: str
    underlying: str
    exchange: str
    expiry_date: str
    strike: float
    option_type: str  # "CE", "PE", or "FUT"

    @property
    def is_option(self) -> bool:
        return self.option_type in ("CE", "PE")


class SlidingWindowRateLimiter:
    """Thread-safe sliding window limiter guaranteeing <= max_rps calls per second."""

    def __init__(
        self,
        max_rps: float = MAX_REQUESTS_PER_SEC,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.max_rps = max(0.5, min(float(max_rps), MAX_REQUESTS_PER_SEC))
        self.max_per_window = max(1, int(self.max_rps))
        self.window_sec = self.max_per_window / self.max_rps
        self._clock = clock
        self._sleeper = sleeper
        self._lock = threading.Lock()
        self._timestamps: deque[float] = deque()

    def acquire(self) -> None:
        while True:
            wait_sec = 0.0
            with self._lock:
                now = self._clock()
                cutoff = now - self.window_sec
                while self._timestamps and self._timestamps[0] <= cutoff:
                    self._timestamps.popleft()
                if len(self._timestamps) < self.max_per_window:
                    self._timestamps.append(now)
                    return
                oldest = self._timestamps[0]
                wait_sec = max(0.001, (oldest + self.window_sec) - now)
            self._sleeper(wait_sec)


class IngestionCheckpointManifest:
    """Atomic JSON manifest enabling resume-safe multi-expiry backfills."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path else _default_manifest_path()
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {"version": 1, "entries": {}}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("entries"), dict):
                self._state = raw
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("[ExpiredIngestor] Failed reading manifest %s: %s", self.path, exc)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(self._state, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp_path, self.path)

    @staticmethod
    def make_key(underlying: str, expiry_date: str, symbol: str, interval: str) -> str:
        return "|".join(
            [
                str(underlying).upper().strip(),
                _normalize_date_str(expiry_date),
                str(symbol).upper().strip(),
                str(interval).lower().strip(),
            ]
        )

    def is_done(
        self,
        key: str,
        *,
        skip_empty: bool = True,
    ) -> bool:
        with self._lock:
            entry = self._state["entries"].get(key)
            if not isinstance(entry, dict):
                return False
            status = str(entry.get("status", "")).upper()
            if status == "COMPLETED":
                return True
            if skip_empty and status == "EMPTY":
                return True
            return False

    def mark(
        self,
        key: str,
        *,
        status: str,
        rows: int = 0,
        error: Optional[str] = None,
    ) -> None:
        with self._lock:
            payload: dict[str, Any] = {
                "status": str(status).upper(),
                "rows": int(rows),
                "updated_at": _ist_now_iso(),
            }
            if error:
                payload["error"] = str(error)[:300]
            self._state["entries"][key] = payload
            self._save()

    def get_summary(self) -> dict[str, int]:
        with self._lock:
            counts: dict[str, int] = {"COMPLETED": 0, "EMPTY": 0, "FAILED": 0, "TOTAL": 0}
            for entry in self._state["entries"].values():
                if not isinstance(entry, dict):
                    continue
                st = str(entry.get("status", "UNKNOWN")).upper()
                counts[st] = counts.get(st, 0) + 1
                counts["TOTAL"] += 1
            return counts


@dataclass
class BackfillReport:
    """Structured summary of an expired F&O backfill run."""

    underlyings: list[str]
    expiries_discovered: int = 0
    contracts_selected: int = 0
    contracts_fetched: int = 0
    contracts_skipped_resume: int = 0
    contracts_empty: int = 0
    contracts_failed: int = 0
    rows_upserted: int = 0
    errors: list[str] = field(default_factory=list)


_MONTH_1CHAR = {
    1: "1",
    2: "2",
    3: "3",
    4: "4",
    5: "5",
    6: "6",
    7: "7",
    8: "8",
    9: "9",
    10: "O",
    11: "N",
    12: "D",
}
_MONTH_3CHAR = {
    1: "JAN",
    2: "FEB",
    3: "MAR",
    4: "APR",
    5: "MAY",
    6: "JUN",
    7: "JUL",
    8: "AUG",
    9: "SEP",
    10: "OCT",
    11: "NOV",
    12: "DEC",
}


def _extract_strike_from_symbol(upper_sym: str, underlying: str, expiry_date: str) -> float:
    """Extract numeric option strike cleanly across Fyers weekly (`YY[1-9OND]DD`) & monthly (`YYMMM`) formats."""
    core = upper_sym.split(":", 1)[-1]
    if core.endswith(("CE", "PE")):
        core = core[:-2]
    und_clean = re.sub(r"[^A-Z0-9]", "", str(underlying).upper())
    if und_clean and core.startswith(und_clean):
        core = core[len(und_clean) :]

    # Strip known date tag from expiry_date so weekly day digits never glue into strike
    try:
        exp_d = date.fromisoformat(_normalize_date_str(expiry_date))
        yy = f"{exp_d.year % 100:02d}"
        m1 = _MONTH_1CHAR[exp_d.month]
        mmm = _MONTH_3CHAR[exp_d.month]
        mm = f"{exp_d.month:02d}"
        dd = f"{exp_d.day:02d}"
        date_prefixes = (
            f"{yy}{mmm}{dd}",
            f"{yy}{m1}{dd}",
            f"{yy}{mm}{dd}",
            f"{yy}{mmm}",
            f"{dd}{mmm}{yy}",
        )
        for pfx in date_prefixes:
            if core.startswith(pfx):
                core = core[len(pfx) :]
                break
    except ValueError as exc_exp:
        logger.debug("[fyers_expired_ingestor] Date prefix parse skipped for %s: %s", core, exc_exp)

    m = re.search(r"(\d+(?:\.\d+)?)$", core)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            return 0.0
    m2 = _STRIKE_SUFFIX_RE.search(upper_sym)
    if m2:
        try:
            return float(m2.group(1))
        except ValueError:
            return 0.0
    return 0.0


def parse_contract_spec(
    item: Any,
    *,
    underlying: str,
    expiry_date: str,
    exchange: Optional[str] = None,
) -> Optional[ExpiredContractSpec]:
    """Normalize a contract dict or ticker string from Fyers expired-contracts API."""
    if isinstance(item, ExpiredContractSpec):
        return item

    strike = 0.0
    option_type = ""
    raw_symbol = ""
    if isinstance(item, dict):
        raw_symbol = str(
            item.get("symbol")
            or item.get("ticker")
            or item.get("fyTokenSymbol")
            or item.get("ex_symbol")
            or ""
        ).strip()
        raw_opt = str(item.get("option_type") or item.get("opt_type") or "").upper().strip()
        if raw_opt in ("CE", "PE", "FUT"):
            option_type = raw_opt
        elif raw_opt in ("XX", "FUTIDX", "FUTSTK"):
            option_type = "FUT"
        raw_strike = item.get("strike", item.get("strike_price"))
        if raw_strike not in (None, "", "-"):
            try:
                strike = float(raw_strike)
            except (TypeError, ValueError):
                strike = 0.0
    else:
        raw_symbol = str(item or "").strip()

    if not raw_symbol:
        return None

    upper_sym = raw_symbol.upper()
    if not option_type:
        if upper_sym.endswith("CE"):
            option_type = "CE"
        elif upper_sym.endswith("PE"):
            option_type = "PE"
        elif upper_sym.endswith("FUT"):
            option_type = "FUT"

    if option_type not in ("CE", "PE", "FUT"):
        return None

    if option_type in ("CE", "PE") and strike <= 0.0:
        strike = _extract_strike_from_symbol(upper_sym, underlying, expiry_date)

    exch = (
        exchange.upper().strip()
        if exchange
        else _normalize_exchange_for_underlying(underlying, upper_sym)
    )
    return ExpiredContractSpec(
        symbol=raw_symbol,
        underlying=str(underlying).upper().strip(),
        exchange=exch,
        expiry_date=_normalize_date_str(expiry_date),
        strike=float(strike),
        option_type=option_type,
    )


def select_atm_band_contracts(
    contracts: Sequence[ExpiredContractSpec],
    *,
    spot_price: Optional[float] = None,
    atm_band: int = DEFAULT_ATM_STRIKE_BAND,
    include_futures: bool = True,
) -> list[ExpiredContractSpec]:
    """Filter option contracts strictly to ATM ± ``atm_band`` strikes (+ Futures if requested)."""
    options = [c for c in contracts if c.is_option and c.strike > 0]
    futures = [c for c in contracts if not c.is_option] if include_futures else []
    if not options:
        return futures

    unique_strikes = sorted({c.strike for c in options})
    if spot_price is not None and spot_price > 0:
        center_strike = min(unique_strikes, key=lambda s: abs(s - float(spot_price)))
    else:
        center_strike = unique_strikes[len(unique_strikes) // 2]

    center_idx = unique_strikes.index(center_strike)
    band = max(0, int(atm_band))
    lo = max(0, center_idx - band)
    hi = min(len(unique_strikes), center_idx + band + 1)
    allowed_strikes = set(unique_strikes[lo:hi])

    selected_opts = [c for c in options if c.strike in allowed_strikes]
    selected_opts.sort(key=lambda c: (c.strike, c.option_type, c.symbol))
    return futures + selected_opts


def parse_expired_fno_candles_response(
    response: Any,
    *,
    request_greeks: bool,
    include_oi: bool = True,
    expiry_date: Optional[str] = None,
) -> tuple[str, pd.DataFrame]:
    """
    Parse raw Fyers ``fno_historical_data`` JSON or normalized candle dicts.

    Returns ``(status, DataFrame)`` where status is ``"ok"``, ``"no_data"``, or ``"error"``.
    Reads optional columns dynamically by name and keeps SQL NULLs (``np.nan``) intact
    without zero-filling or forward-filling missing Greeks.
    """
    if isinstance(response, list):
        # Normalized row list (from broker.get_expired_fno_history)
        if not response:
            return "no_data", pd.DataFrame()
        df = pd.DataFrame(response)
        if "date" in df.columns and "ts" not in df.columns:
            df["ts"] = pd.to_datetime(df["date"])
        elif "ts" in df.columns:
            df["ts"] = pd.to_datetime(df["ts"])
        if df["ts"].dt.tz is not None:
            df["ts"] = df["ts"].dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
        if "open_interest" in df.columns and "oi" not in df.columns:
            df = df.rename(columns={"open_interest": "oi"})
        if "implied_volatility" in df.columns and "iv" not in df.columns:
            df = df.rename(columns={"implied_volatility": "iv"})
    else:
        if not isinstance(response, dict):
            return "error", pd.DataFrame()
        status = str(response.get("s", "")).lower().strip()
        candles = response.get("candles") or []
        if status == "no_data" or (status == "ok" and not candles):
            return "no_data", pd.DataFrame()
        if status != "ok":
            return "error", pd.DataFrame()

        columns = response.get("columns")
        col_pos = (
            {str(c).strip().lower(): i for i, c in enumerate(columns) if isinstance(c, str)}
            if isinstance(columns, list)
            else {}
        )
        oi_idx = col_pos.get("open_interest", col_pos.get("oi"))
        iv_idx = col_pos.get("implied_volatility", col_pos.get("iv"))
        greek_idxs = {
            "iv": iv_idx,
            "delta": col_pos.get("delta"),
            "gamma": col_pos.get("gamma"),
            "theta": col_pos.get("theta"),
            "vega": col_pos.get("vega"),
        }

        records: list[dict[str, Any]] = []
        for candle in candles:
            if not isinstance(candle, (list, tuple)) or len(candle) < 6:
                continue
            try:
                epoch = int(candle[0])
                ts_ist = datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone(_IST_ZONE)
                row: dict[str, Any] = {
                    "ts": ts_ist.replace(tzinfo=None),
                    "open": float(candle[1]),
                    "high": float(candle[2]),
                    "low": float(candle[3]),
                    "close": float(candle[4]),
                    "volume": float(candle[5]),
                }
                if include_oi and oi_idx is not None and oi_idx < len(candle):
                    val = candle[oi_idx]
                    row["oi"] = float(val) if val is not None else np.nan
                else:
                    row["oi"] = np.nan

                for gk, g_idx in greek_idxs.items():
                    if request_greeks and g_idx is not None and g_idx < len(candle):
                        g_val = candle[g_idx]
                        if g_val is None:
                            row[gk] = np.nan
                        else:
                            parsed = float(g_val)
                            row[gk] = parsed if np.isfinite(parsed) else np.nan
                    else:
                        row[gk] = np.nan
                records.append(row)
            except (TypeError, ValueError, OverflowError):
                continue

        if not records:
            return "no_data", pd.DataFrame()
        df = pd.DataFrame(records)

    for col in ("oi", "iv", "delta", "gamma", "theta", "vega"):
        if col not in df.columns:
            df[col] = np.nan
        df[col] = pd.to_numeric(df[col], errors="coerce").astype("float64")
    if not request_greeks:
        for gk in ("iv", "delta", "gamma", "theta", "vega"):
            df[gk] = np.nan

    df["official_close"] = pd.to_numeric(df["close"], errors="coerce").astype("float64")
    df["expiry_settlement_price"] = np.nan
    if expiry_date and not df.empty:
        exp_str = _normalize_date_str(expiry_date)
        exp_mask = df["ts"].dt.strftime("%Y-%m-%d") == exp_str
        if exp_mask.any():
            vwap_px = compute_expiry_settlement_vwap(df.loc[exp_mask].copy())
            if vwap_px is not None:
                df.loc[exp_mask, "expiry_settlement_price"] = float(vwap_px)

    df = df.sort_values("ts").drop_duplicates(subset=["ts"], keep="last").reset_index(drop=True)
    return "ok", df


class FyersExpiredIngestor:
    """Orchestrates 3-step Fyers Prime expired F&O backfill into DuckDBMarketLake."""

    def __init__(
        self,
        *,
        broker: Optional[Any] = None,
        lake: Optional[DuckDBMarketLake] = None,
        manifest_path: Optional[Path] = None,
        max_rps: float = MAX_REQUESTS_PER_SEC,
        chunk_days: int = DEFAULT_CHUNK_DAYS,
        rate_limiter: Optional[SlidingWindowRateLimiter] = None,
    ) -> None:
        self._broker = broker
        self._lake = lake
        self.manifest = IngestionCheckpointManifest(manifest_path)
        self.rate_limiter = rate_limiter or SlidingWindowRateLimiter(max_rps=max_rps)
        self.chunk_days = max(1, min(int(chunk_days), MAX_PRIME_EXPIRED_DAYS_PER_REQ))

    def _get_broker(self) -> Any:
        if self._broker is None:
            from brokers.fyers import FyersAPI

            self._broker = FyersAPI()
        return self._broker

    def _get_lake(self) -> DuckDBMarketLake:
        if self._lake is None:
            self._lake = get_market_lake()
        return self._lake

    def fetch_expiry_dates(
        self,
        underlying: str,
        *,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
    ) -> list[str]:
        broker = self._get_broker()
        if not hasattr(broker, "get_expired_expiries"):
            return []
        end_d = (
            date.fromisoformat(_normalize_date_str(to_date))
            if to_date
            else datetime.now(_IST_ZONE).date() - timedelta(days=1)
        )
        start_d = (
            date.fromisoformat(_normalize_date_str(from_date))
            if from_date
            else end_d - timedelta(days=150)
        )
        if start_d > end_d:
            start_d, end_d = end_d, start_d

        # Fyers /expiry-dates rejects wide multi-month windows; chunk <= 150 days cleanly.
        discovered: set[str] = set()
        cursor = start_d
        while cursor <= end_d:
            w_end = min(cursor + timedelta(days=149), end_d)
            self.rate_limiter.acquire()
            raw = broker.get_expired_expiries(
                underlying,
                from_date=cursor.isoformat(),
                to_date=w_end.isoformat(),
            )
            for x in raw or []:
                if str(x).strip():
                    discovered.add(_normalize_date_str(x))
            cursor = w_end + timedelta(days=1)
        return sorted(discovered)

    def fetch_contracts(
        self,
        underlying: str,
        expiry_date: str,
        *,
        spot_price: Optional[float] = None,
        atm_band: int = DEFAULT_ATM_STRIKE_BAND,
        include_futures: bool = True,
    ) -> list[ExpiredContractSpec]:
        broker = self._get_broker()
        self.rate_limiter.acquire()
        if not hasattr(broker, "get_expired_fno_contracts"):
            return []
        res = broker.get_expired_fno_contracts(underlying, _normalize_date_str(expiry_date))
        if not isinstance(res, dict) or str(res.get("s", "")).lower() != "ok":
            return []
        data_blk = res.get("data")
        raw_contracts_obj = (
            res.get("contracts")
            or (data_blk.get("contracts") if isinstance(data_blk, dict) else None)
            or (data_blk.get("symbols") if isinstance(data_blk, dict) else None)
            or (data_blk if isinstance(data_blk, list) else None)
            or []
        )
        if isinstance(raw_contracts_obj, dict):
            raw_contracts: list[Any] = []
            for key in ("futures", "options"):
                vals = raw_contracts_obj.get(key)
                if isinstance(vals, list):
                    raw_contracts.extend(vals)
            for key, vals in raw_contracts_obj.items():
                if key not in ("futures", "options") and isinstance(vals, list):
                    raw_contracts.extend(vals)
        elif isinstance(raw_contracts_obj, list):
            raw_contracts = raw_contracts_obj
        else:
            raw_contracts = []
        parsed = [
            spec
            for item in raw_contracts
            if (
                spec := parse_contract_spec(
                    item,
                    underlying=underlying,
                    expiry_date=expiry_date,
                )
            )
            is not None
        ]
        inferred_spot = spot_price
        if inferred_spot is None and isinstance(data_blk, dict):
            raw_spot = data_blk.get("spot_price") or data_blk.get("underlying_spot")
            if raw_spot is not None:
                try:
                    inferred_spot = float(raw_spot)
                except (TypeError, ValueError):
                    inferred_spot = None
        return select_atm_band_contracts(
            parsed,
            spot_price=inferred_spot,
            atm_band=atm_band,
            include_futures=include_futures,
        )

    def fetch_contract_candles(
        self,
        contract: ExpiredContractSpec,
        *,
        interval: str = "5m",
        from_date: datetime,
        to_date: datetime,
        include_oi: bool = True,
        include_greeks: bool = True,
    ) -> tuple[str, pd.DataFrame]:
        """
        Fetch expired historical OHLCV + OI + optional Greeks for one contract.

        HARD INVARIANT: ``include_greeks`` is ALWAYS forced False/0 for Futures (FUT).
        Chunks date windows strictly <= 100 calendar days and enforces <= 8 req/sec.
        """
        broker = self._get_broker()
        # NEVER send include_greeks=1 on Futures contracts
        effective_greeks = bool(include_greeks and contract.is_option)

        res_map = {"day": "1D", "1d": "1D", "1m": "1", "1": "1", "5m": "5", "5": "5", "15m": "15"}
        res_code = res_map.get(str(interval).lower().strip(), str(interval))

        start_d = from_date.date() if isinstance(from_date, datetime) else from_date
        end_d = to_date.date() if isinstance(to_date, datetime) else to_date
        if start_d > end_d:
            start_d, end_d = end_d, start_d

        chunks: list[tuple[date, date]] = []
        cursor = start_d
        while cursor <= end_d:
            chunk_end = min(cursor + timedelta(days=self.chunk_days - 1), end_d)
            chunks.append((cursor, chunk_end))
            cursor = chunk_end + timedelta(days=1)

        frames: list[pd.DataFrame] = []
        saw_no_data = False
        saw_error = False

        # Prefer raw SDK call if available for dynamic columns / s=='no_data' precision,
        # otherwise use broker.get_expired_fno_history cleanly.
        raw_sdk = broker._get_fyers() if hasattr(broker, "_get_fyers") else None
        use_raw_sdk = bool(raw_sdk and hasattr(raw_sdk, "fno_historical_data"))

        for c_start, c_end in chunks:
            self.rate_limiter.acquire()
            if use_raw_sdk:
                fyers_sym = contract.symbol
                if ":" not in fyers_sym:
                    pfx = "BSE" if contract.exchange == "BFO" else "NSE"
                    fyers_sym = f"{pfx}:{fyers_sym}"
                payload = {
                    "symbol": fyers_sym,
                    "resolution": res_code,
                    "date_format": 1,
                    "range_from": c_start.isoformat(),
                    "range_to": c_end.isoformat(),
                    "include_oi": int(bool(include_oi)),
                    "include_greeks": int(effective_greeks),
                }
                raw_resp = None
                for _attempt in range(2):
                    try:
                        raw_resp = raw_sdk.fno_historical_data(payload)
                        break
                    except Exception as exc_sdk:
                        if _attempt == 0:
                            logger.warning(
                                "[ExpiredIngestor] Transient error fetching %s (%s..%s): %s — retrying",
                                fyers_sym,
                                c_start.isoformat(),
                                c_end.isoformat(),
                                exc_sdk,
                            )
                            time.sleep(1.0)
                        else:
                            logger.warning(
                                "[ExpiredIngestor] Expired F&O fetch failed %s (%s..%s): %s",
                                fyers_sym,
                                c_start.isoformat(),
                                c_end.isoformat(),
                                exc_sdk,
                            )
                            raw_resp = {"s": "error", "message": str(exc_sdk)}
                st, chunk_df = parse_expired_fno_candles_response(
                    raw_resp,
                    request_greeks=effective_greeks,
                    include_oi=include_oi,
                    expiry_date=contract.expiry_date,
                )
            elif hasattr(broker, "get_expired_fno_history"):
                rows = broker.get_expired_fno_history(
                    contract.symbol,
                    exchange=contract.exchange,
                    interval=interval,
                    from_date=datetime.combine(c_start, datetime.min.time()),
                    to_date=datetime.combine(c_end, datetime.max.time()),
                    include_oi=bool(include_oi),
                    include_greeks=effective_greeks,
                )
                st, chunk_df = parse_expired_fno_candles_response(
                    rows,
                    request_greeks=effective_greeks,
                    include_oi=include_oi,
                    expiry_date=contract.expiry_date,
                )
            else:
                return "error", pd.DataFrame()

            if st == "no_data":
                saw_no_data = True
                continue
            if st == "error":
                saw_error = True
                continue
            if not chunk_df.empty:
                frames.append(chunk_df)

        if not frames:
            if saw_no_data and not saw_error:
                return "no_data", pd.DataFrame()
            return ("error" if saw_error else "no_data"), pd.DataFrame()

        merged = (
            pd.concat(frames, ignore_index=True)
            .sort_values("ts")
            .drop_duplicates(subset=["ts"], keep="last")
            .reset_index(drop=True)
        )
        return "ok", merged

    def ingest_expiry(
        self,
        underlying: str,
        expiry_date: str,
        *,
        interval: str = "5m",
        lookback_days: int = 30,
        atm_band: int = DEFAULT_ATM_STRIKE_BAND,
        spot_price: Optional[float] = None,
        include_futures: bool = True,
        resume: bool = True,
    ) -> BackfillReport:
        report = BackfillReport(underlyings=[underlying.upper()], expiries_discovered=1)
        exp_str = _normalize_date_str(expiry_date)
        exp_d = date.fromisoformat(exp_str)
        start_dt = datetime.combine(
            exp_d - timedelta(days=max(1, lookback_days)), datetime.min.time()
        )
        end_dt = datetime.combine(exp_d, datetime.max.time())

        lake = self._get_lake()
        lake.check_disk_headroom(raise_on_low=True)
        eff_spot = spot_price
        if eff_spot is None:
            try:
                spot_df = lake.query_bars(
                    symbol=underlying,
                    start_ts=exp_d - timedelta(days=10),
                    end_ts=exp_d,
                    dataset="ohlcv",
                )
                if spot_df is not None and not spot_df.empty:
                    eff_spot = float(spot_df.iloc[-1]["close"])
            except Exception as exc_spot:
                logger.debug(
                    "[ExpiredIngestor] Spot lookup skipped for %s: %s", underlying, exc_spot
                )

        contracts = self.fetch_contracts(
            underlying,
            exp_str,
            spot_price=eff_spot,
            atm_band=atm_band,
            include_futures=include_futures,
        )
        report.contracts_selected += len(contracts)

        for contract in contracts:
            m_key = self.manifest.make_key(contract.underlying, exp_str, contract.symbol, interval)
            if resume and self.manifest.is_done(m_key, skip_empty=True):
                report.contracts_skipped_resume += 1
                continue

            try:
                st, df = self.fetch_contract_candles(
                    contract,
                    interval=interval,
                    from_date=start_dt,
                    to_date=end_dt,
                    include_oi=True,
                    include_greeks=contract.is_option,
                )
                if st == "no_data" or (st == "ok" and df.empty):
                    self.manifest.mark(m_key, status="EMPTY", rows=0)
                    report.contracts_empty += 1
                    continue
                if st != "ok":
                    self.manifest.mark(m_key, status="FAILED", rows=0, error="provider_error")
                    report.contracts_failed += 1
                    report.errors.append(f"{contract.symbol}: provider_error")
                    continue

                written = lake.upsert_expired_fno_history(
                    df,
                    symbol=contract.symbol,
                    underlying=contract.underlying,
                    expiry_date=exp_str,
                    strike=contract.strike,
                    option_type=contract.option_type,
                    exchange=contract.exchange,
                    interval=interval,
                    provider="fyers_expired",
                )
                self.manifest.mark(m_key, status="COMPLETED", rows=written)
                report.contracts_fetched += 1
                report.rows_upserted += written
            except Exception as exc:
                logger.warning("[ExpiredIngestor] Contract %s failed: %s", contract.symbol, exc)
                self.manifest.mark(m_key, status="FAILED", rows=0, error=str(exc))
                report.contracts_failed += 1
                report.errors.append(f"{contract.symbol}: {exc}")

        return report

    def backfill_universe(
        self,
        underlyings: Sequence[str] = DEFAULT_EXPIRED_UNDERLYINGS,
        *,
        from_date: str,
        to_date: str,
        interval: str = "5m",
        lookback_days: int = 30,
        atm_band: int = DEFAULT_ATM_STRIKE_BAND,
        include_futures: bool = True,
        resume: bool = True,
    ) -> BackfillReport:
        total = BackfillReport(underlyings=[str(u).upper() for u in underlyings])
        for und in underlyings:
            expiries = self.fetch_expiry_dates(und, from_date=from_date, to_date=to_date)
            total.expiries_discovered += len(expiries)
            for exp in expiries:
                sub = self.ingest_expiry(
                    und,
                    exp,
                    interval=interval,
                    lookback_days=lookback_days,
                    atm_band=atm_band,
                    include_futures=include_futures,
                    resume=resume,
                )
                total.contracts_selected += sub.contracts_selected
                total.contracts_fetched += sub.contracts_fetched
                total.contracts_skipped_resume += sub.contracts_skipped_resume
                total.contracts_empty += sub.contracts_empty
                total.contracts_failed += sub.contracts_failed
                total.rows_upserted += sub.rows_upserted
                total.errors.extend(sub.errors)
        return total
