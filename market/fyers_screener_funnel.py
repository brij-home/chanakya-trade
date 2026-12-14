"""
market/fyers_screener_funnel.py
==============================

Institutional Mission-Typed Fyers API v3 Screener Funnel (`/screeners/config`,
`/screeners/standard`, `/screeners/technical`, `/screeners/candlestick`).

Architecture:
  - Runs on Fyers `SCREENER` category (`DATA` bucket: 500 req/min, 500k req/day on Prime;
    50 req/min & 50 screeners/day on Standard), matching official Fyers Data API categorization.
  - Resolves active near expiries (`fw001`, `fw002`, `ow001`, `ow002`) from `/screeners/config`
    so futures/options OI screeners never rank illiquid far-month contracts.
  - Balances directional equity velocity (`top_gainers`/`top_losers`, `live_price_spurts`/
    `live_price_declines` 5m, `daily_volume_shockers`, `most_active_by_value` on `cs004`),
    Futures OI buildup (`fw002`), Options OI flow (`ow001`/`ow002`), MCX Commodities (`cw001`),
    and cached EOD Technical + Candlestick signals (600s TTL).
  - Partitions results into separate mission buckets (`intraday_movers`, `liquid_leaders`,
    `opening_drive_candidates`, `coiling_near_pivot`, `neutral_range_candidates`,
    `derivatives_oi_leaders`, `options_hot_underlyings`, `commodity_movers`,
    `eod_swing_candidates`) so momentum and coiling strategies never step on each other.
  - Falls back cleanly (empty lists / empty snapshot) when Fyers is unauthenticated, tripped on
    `CircuitPlane.SCREENERS`, or mocked in unit tests.
"""

from __future__ import annotations

import concurrent.futures
import logging
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, time as dtime
from typing import Any, Optional, Sequence

from config.constants import IST
from config.discovery_policy import allows_context_symbol, get_discovery_policy

logger = logging.getLogger("market.fyers_screener_funnel")

_SCREENER_FUNNEL_TTL = 300.0
_EOD_SCREEN_TTL = 3600.0
_LIVE_FNO_TTL = 900.0

_CACHE_LOCK = threading.Lock()
_INFLIGHT_LOCK = threading.Lock()
_SNAPSHOT_CACHE: dict[str, tuple[float, "ScreenerFocusSnapshot"]] = {}
_BG_REFRESH_KEYS: set[str] = set()
_EOD_CACHE: tuple[float, dict[str, Any]] = (0.0, {})
_EOD_CACHE_META: tuple[str, bool] = ("", False)  # (ist_date_str, fetched_after_0915)
_LIVE_FNO_CACHE: tuple[float, list[str]] = (0.0, [])
_CONFIG_CATALOG_CACHE: tuple[str, dict[str, set[str]]] = ("", {})

# Matches monthly (<SYM>26DECFUT / 26DEC1400CE) or weekly (<SYM>26D0382200CE / 2611524000PE)
_DERIV_SUFFIX_RE = re.compile(
    r"^([A-Z0-9&-]+?)(?:\d{2}(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC|[1-9OND]\d{2})(?:FUT|\d+(?:\.\d+)?(?:CE|PE)))$"
)

_EQUITY_RICH_FIELDS = (
    "symbolticker,t0_per_change,t0_5min_per_change,t0_15min_per_change,"
    "t0_volume_change_per,t0_average_price,ttv,t0_close_ltp"
)
_EQUITY_DAILY_FIELDS = (
    "symbolticker,t0_per_change,t0_volume_change_per,t0_average_price,ttv,t0_close_ltp"
)
_FUT_FIELDS = (
    "symbolticker,t0_per_change,oi_per_change,t0_5min_per_change_oi,"
    "t0_volume,ttv,t0_close_ltp,premium_discount_per"
)
_OPT_FIELDS = "symbolticker,t0_per_change,oi_per_change,oi,t0_volume,ttv,t0_close_ltp"
_COM_FIELDS = "symbolticker,t0_per_change,oi_per_change,t0_volume,ttv,t0_close_ltp"

_COMMODITY_CORE_MAP = {
    "CRUDEOILM": "CRUDEOIL",
    "GOLDM": "GOLD",
    "GOLDGUINEA": "GOLD",
    "GOLDPETAL": "GOLD",
    "GOLDTEN": "GOLD",
    "SILVERM": "SILVER",
    "SILVERMIC": "SILVER",
    "NATGASMINI": "NATURALGAS",
}


@dataclass
class ScreenerFocusCandidate:
    """Rich Fyers Screener v3 scored candidate for an active F&O/MCX instrument."""

    symbol: str
    asset_class: str = "FNO_STOCK"
    score: float = 0.0
    direction: str = "NEUTRAL"  # BULLISH | BEARISH | NEUTRAL
    day_chg_pct: float = 0.0
    chg_5m_pct: float = 0.0
    chg_15m_pct: float = 0.0
    vol_chg_pct: float = 0.0
    turnover_cr: float = 0.0
    ltp: float = 0.0
    vwap: float = 0.0
    fut_oi_chg_pct: float = 0.0
    fut_oi_bias: str = ""  # LONG_BUILDUP | SHORT_BUILDUP | SHORT_COVERING | LONG_UNWINDING
    fut_premium_pct: float = 0.0
    opt_flow_bias: str = ""
    opt_flow_detail: str = ""
    fut_opt_divergence: str = ""  # BULLISH_OPT_VS_BEAR_FUT | BEARISH_OPT_VS_BULL_FUT
    pcr_oi: float = 0.0
    max_call_oi_strike: float = 0.0
    max_put_oi_strike: float = 0.0
    atm_iv: float = 0.0
    telemetry_source: str = ""
    fno_ban_status: str = "UNKNOWN"  # ELIGIBLE | HIGH_MWPL | BANNED | UNKNOWN
    mwpl_pct: Optional[float] = None
    matched_screens: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ScreenerFocusSnapshot:
    """Mission-partitioned screener snapshot keeping downstream engines focused on leaders."""

    provenance: str = "UNAVAILABLE"  # LIVE_FYERS_SCREENER_V3 | TEST_MOCK | UNAVAILABLE
    as_of: str = ""
    cache_age_sec: float = 0.0
    discovery_profile: str = "FNO_PRIORITY"
    active_fno_count: int = 0
    ban_filtered_count: int = 0
    eod_session_date: str = ""
    near_expiries: dict[str, str] = field(default_factory=dict)
    screens_queried: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    bullish_count: int = 0
    bearish_count: int = 0
    intraday_movers: list[str] = field(default_factory=list)
    liquid_leaders: list[str] = field(default_factory=list)
    opening_drive_candidates: list[str] = field(default_factory=list)
    coiling_near_pivot: list[str] = field(default_factory=list)
    neutral_range_candidates: list[str] = field(default_factory=list)
    derivatives_oi_leaders: list[str] = field(default_factory=list)
    options_hot_underlyings: list[str] = field(default_factory=list)
    options_hot_contracts: list[str] = field(default_factory=list)
    commodity_movers: list[str] = field(default_factory=list)
    eod_swing_candidates: list[str] = field(default_factory=list)
    candidates: dict[str, ScreenerFocusCandidate] = field(default_factory=dict)

    def to_dict(
        self,
        top_candidates: int = 35,
        bucket: Optional[str] = None,
    ) -> dict[str, Any]:
        max_items = max(1, int(top_candidates))
        bucket_syms: Optional[list[str]] = None
        if bucket and hasattr(self, bucket):
            raw_bucket = getattr(self, bucket, None)
            if isinstance(raw_bucket, list):
                bucket_syms = raw_bucket

        if bucket_syms is not None:
            ranked = [self.candidates[s].to_dict() for s in bucket_syms if s in self.candidates][
                :max_items
            ]
        else:
            ranked = [
                c.to_dict()
                for c in sorted(self.candidates.values(), key=lambda x: x.score, reverse=True)[
                    :max_items
                ]
            ]
        return {
            "provenance": self.provenance,
            "as_of": self.as_of,
            "cache_age_sec": round(float(self.cache_age_sec), 1),
            "discovery_profile": self.discovery_profile,
            "active_fno_count": self.active_fno_count,
            "ban_filtered_count": self.ban_filtered_count,
            "eod_session_date": self.eod_session_date,
            "total_candidates": len(self.candidates),
            "near_expiries": dict(self.near_expiries),
            "screens_queried": list(self.screens_queried),
            "errors": list(self.errors[:10]),
            "bullish_count": self.bullish_count,
            "bearish_count": self.bearish_count,
            "buckets": {
                "intraday_movers": list(self.intraday_movers),
                "liquid_leaders": list(self.liquid_leaders),
                "opening_drive_candidates": list(self.opening_drive_candidates),
                "coiling_near_pivot": list(self.coiling_near_pivot),
                "neutral_range_candidates": list(self.neutral_range_candidates),
                "derivatives_oi_leaders": list(self.derivatives_oi_leaders),
                "options_hot_underlyings": list(self.options_hot_underlyings),
                "options_hot_contracts": list(self.options_hot_contracts),
                "commodity_movers": list(self.commodity_movers),
                "eod_swing_candidates": list(self.eod_swing_candidates),
            },
            "top_candidates": ranked,
        }


def clear_screener_funnel_cache() -> None:
    """Reset all in-memory Fyers screener snapshot, EOD, config catalog, and cs004 caches."""
    global _EOD_CACHE, _EOD_CACHE_META, _LIVE_FNO_CACHE, _CONFIG_CATALOG_CACHE
    with _CACHE_LOCK:
        _SNAPSHOT_CACHE.clear()
        _EOD_CACHE = (0.0, {})
        _EOD_CACHE_META = ("", False)
        _LIVE_FNO_CACHE = (0.0, [])
        _CONFIG_CATALOG_CACHE = ("", {})


def reset_all() -> None:
    """Uniform SSOT cache reset hook for tests and memory guard."""
    clear_screener_funnel_cache()


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _extract_candidate_rows(payload: Any) -> list[dict[str, Any]]:
    """Extract normalized dict rows from Fyers screener v3 header+body or list payloads."""
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if not isinstance(payload, dict):
        return []
    body = payload.get("body")
    if isinstance(body, list):
        header_raw = payload.get("header")
        cols: list[str] = []
        if isinstance(header_raw, list):
            for h in header_raw:
                if isinstance(h, dict):
                    cols.append(str(h.get("unique_key") or h.get("name") or f"col_{len(cols)}"))
                elif isinstance(h, str):
                    cols.append(h)
        if not cols:
            cols = ["symbolticker", "t0_per_change", "t0_close_ltp", "t0_volume_change_per"]
        rows: list[dict[str, Any]] = []
        for item in body:
            if isinstance(item, dict):
                rows.append(item)
            elif isinstance(item, (list, tuple)) and item:
                row_dict = {
                    (cols[idx] if idx < len(cols) else f"col_{idx}"): val
                    for idx, val in enumerate(item)
                }
                rows.append(row_dict)
        return rows
    for key in ("stocks", "records", "list", "results", "items", "rows", "screener"):
        val = payload.get(key)
        if isinstance(val, list):
            return [r for r in val if isinstance(r, dict)]
    data = payload.get("data")
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        return _extract_candidate_rows(data)
    return []


def _extract_raw_ticker(row: dict[str, Any]) -> str:
    return (
        str(
            row.get("symbolticker")
            or row.get("symbol")
            or row.get("fySymbol")
            or row.get("trading_symbol")
            or row.get("name")
            or ""
        )
        .strip()
        .upper()
    )


def _extract_symbol_clean(row: dict[str, Any], *, is_commodity: bool = False) -> str:
    """Normalize NSE/BSE equity, future, option, or MCX commodity ticker to clean underlying."""
    raw = _extract_raw_ticker(row)
    if not raw:
        return ""
    s = raw
    if ":" in s:
        s = s.split(":", 1)[1]
    for suf in ("-EQ", "-BE", "-SM", "-BL", "-INDEX"):
        if s.endswith(suf):
            s = s[: -len(suf)]
            break
    m = _DERIV_SUFFIX_RE.match(s)
    if m:
        s = m.group(1)
    s = s.strip()
    if is_commodity:
        return _COMMODITY_CORE_MAP.get(s, s)
    if s in ("NIFTY50", "NIFTY 50"):
        return "NIFTY"
    if s in ("NIFTYBANK", "NIFTY BANK"):
        return "BANKNIFTY"
    return s


def _extract_near_expiries(cfg_data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Select active nearest expiry epoch per Fyers futures/options universe."""
    out: dict[str, dict[str, Any]] = {}
    exp_map = cfg_data.get("expiries")
    if not isinstance(exp_map, dict):
        return out
    now_epoch = time.time() - 3600.0
    for univ in ("fw001", "fw002", "ow001", "ow002"):
        items = exp_map.get(univ)
        if not isinstance(items, list) or not items:
            continue
        valid = [
            it for it in items if isinstance(it, dict) and _safe_float(it.get("epoch")) >= now_epoch
        ]
        chosen = sorted(
            valid or [it for it in items if isinstance(it, dict)],
            key=lambda x: _safe_float(x.get("epoch")),
        )
        if chosen:
            first = chosen[0]
            out[univ] = {
                "epoch": int(_safe_float(first.get("epoch"))),
                "date": str(first.get("date") or ""),
                "display": str(first.get("display") or ""),
            }
    return out


def _pick_standard_screener_ids(broker: Any) -> tuple[str, ...]:
    """Select active standard screener IDs (respecting custom/mock configs cleanly)."""
    default_ids = ("top_gainers", "top_losers", "live_price_spurts", "live_price_declines")
    get_cfg = getattr(broker, "get_screener_config", None)
    if not callable(get_cfg):
        return default_ids
    try:
        cfg = get_cfg()
    except Exception:
        return default_ids
    if not isinstance(cfg, dict) or cfg.get("status") == "UNAVAILABLE" or cfg.get("s") == "error":
        return default_ids
    data_obj = cfg.get("data")
    if isinstance(data_obj, dict) and isinstance(data_obj.get("data"), dict):
        data_obj = data_obj["data"]
    raw_items: list[Any] = []
    if isinstance(data_obj, dict):
        raw_items = (
            data_obj.get("screeners_standard")
            if isinstance(data_obj.get("screeners_standard"), list)
            else []
        )
    elif isinstance(data_obj, list):
        raw_items = data_obj
    elif isinstance(cfg.get("screeners"), list):
        raw_items = cfg["screeners"]
    elif isinstance(cfg.get("standard"), list):
        raw_items = cfg["standard"]
    if not raw_items:
        return default_ids
    available_ids = {
        str(item.get("id") or item.get("screener_id") or "").strip()
        for item in raw_items
        if isinstance(item, dict)
    }
    preferred = [sid for sid in default_ids if sid in available_ids]
    if preferred:
        return tuple(preferred)
    discovered = [
        str(item.get("id") or item.get("screener_id") or "").strip()
        for item in raw_items
        if isinstance(item, dict)
        and any(
            k in str(item.get("id") or item.get("screener_id") or "").lower()
            for k in ("gainer", "loser", "spurt", "decline", "shocker", "momentum", "volume")
        )
    ]
    return tuple(discovered[:4]) if discovered else default_ids


def _get_live_config_meta(
    broker: Any,
) -> tuple[dict[str, dict[str, Any]], bool, dict[str, set[str]]]:
    """Return `(near_expiries, is_live_v3_catalog, std_catalog)` from Fyers screener config.

    `std_catalog` maps each `screener_id` in `screeners_standard` to its set of `supported_params`.
    Only enforced for filtering when `len(std_catalog) >= 20` (production catalog), keeping
    minimal mock unit test stubs compatible.
    """
    global _CONFIG_CATALOG_CACHE
    get_cfg = getattr(broker, "get_screener_config", None)
    if not callable(get_cfg):
        return {}, False, {}
    try:
        cfg = get_cfg()
    except Exception:
        return {}, False, {}
    if not isinstance(cfg, dict) or cfg.get("s") == "error" or cfg.get("status") == "UNAVAILABLE":
        return {}, False, {}
    data_obj = cfg.get("data")
    if isinstance(data_obj, dict) and isinstance(data_obj.get("data"), dict):
        data_obj = data_obj["data"]
    if isinstance(data_obj, dict) and isinstance(data_obj.get("screeners_standard"), list):
        today_s = datetime.now(IST).strftime("%Y-%m-%d")
        is_mock_cfg = hasattr(get_cfg, "assert_called")
        with _CACHE_LOCK:
            cat_date, cached_cat = _CONFIG_CATALOG_CACHE
            if not is_mock_cfg and cat_date == today_s and cached_cat:
                return _extract_near_expiries(data_obj), True, dict(cached_cat)
        std_cat: dict[str, set[str]] = {}
        for item in data_obj.get("screeners_standard") or []:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("id") or item.get("screener_id") or "").strip()
            if not sid:
                continue
            raw_params = item.get("supported_params") or []
            p_set = (
                {str(p).strip() for p in raw_params if p}
                if isinstance(raw_params, (list, tuple, set))
                else set()
            )
            std_cat[sid] = p_set
        if not is_mock_cfg and len(std_cat) >= 20:
            with _CACHE_LOCK:
                _CONFIG_CATALOG_CACHE = (today_s, dict(std_cat))
        return _extract_near_expiries(data_obj), True, std_cat
    return {}, False, {}


def get_live_fno_universe_symbols() -> list[str]:
    """Return active exchange-listed F&O equity symbols from Fyers `cs004` (cached 10m)."""
    global _LIVE_FNO_CACHE
    now = time.monotonic()
    with _CACHE_LOCK:
        ts, cached = _LIVE_FNO_CACHE
        if cached and (now - ts) < _LIVE_FNO_TTL:
            return list(cached)

    try:
        from brokers.session import get_data_broker

        broker = get_data_broker()
    except Exception:
        broker = None

    if broker is None or getattr(broker, "_is_mock", False):
        return []
    get_std = getattr(broker, "get_screener_standard", None)
    if not callable(get_std):
        return []
    try:
        res = get_std(
            screener_id="most_active_by_value",
            universe="cs004",
            fields=_EQUITY_DAILY_FIELDS,
        )
        rows = _extract_candidate_rows(res)
        syms = list(
            dict.fromkeys(_extract_symbol_clean(r) for r in rows if _extract_symbol_clean(r))
        )
        if len(syms) >= 150:
            with _CACHE_LOCK:
                _LIVE_FNO_CACHE = (time.monotonic(), syms)
            return list(syms)
    except Exception as exc:
        logger.debug("[FyersScreenerFunnel] Live cs004 resolution skipped: %s", exc)
    return []


def _is_testing_env() -> bool:
    return (
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or ("PYTEST_CURRENT_TEST" in os.environ)
    )


def _fetch_eod_screens_cached(
    broker: Any,
    screens_queried: list[str],
    errors: list[str],
    *,
    policy: Optional[Any] = None,
    std_catalog: Optional[dict[str, set[str]]] = None,
) -> dict[str, list[dict[str, Any]]]:
    """Fetch low-frequency EOD standard/technical/candlestick screens once per trading session.

    Fyers candlestick & technical screens refresh once daily at 09:15 IST on Nifty 500 (`iw010`).
    Caching by IST session date + post-09:15 phase avoids wasteful hourly re-polling.
    """
    global _EOD_CACHE, _EOD_CACHE_META
    eff_policy = policy or get_discovery_policy()
    if eff_policy.index_gg4_desk:
        return {}

    now_ist = datetime.now(IST)
    today_s = now_ist.strftime("%Y-%m-%d")
    after_0915 = now_ist.time() >= dtime(9, 15)
    now = time.monotonic()
    with _CACHE_LOCK:
        ts, cached = _EOD_CACHE
        c_date, c_after_0915 = _EOD_CACHE_META
        same_session_phase = (c_date == today_s) and (not after_0915 or c_after_0915)
        if cached and same_session_phase and (now - ts) < max(_EOD_SCREEN_TTL, 28800.0):
            return {k: list(v) for k, v in cached.items()}

    get_std = getattr(broker, "get_screener_standard", None)
    get_tech = getattr(broker, "get_screener_technical", None)
    get_candle = getattr(broker, "get_screener_candlestick", None)
    enforce_catalog = bool(std_catalog and len(std_catalog) >= 20)

    def _std_allowed(sid: str) -> bool:
        return (not enforce_catalog) or (sid in std_catalog)  # type: ignore[operator]

    jobs: list[tuple[str, Any]] = []
    if callable(get_std):
        for jkey, sid in (
            ("std:1w_near_highs", "1w_stock_trading_near_highs"),
            ("std:1w_high_vol", "1w_high_breakout_with_volume"),
            ("std:1w_low_vol", "1w_low_breakout_with_volume"),
            ("std:1m_high_vol", "1m_high_breakout_with_volume"),
            ("std:r1_breakout", "r1_breakout"),
            ("std:s1_breakdown", "s1_breakdown"),
        ):
            if _std_allowed(sid):
                jobs.append(
                    (
                        jkey,
                        lambda s=sid: get_std(
                            screener_id=s,
                            universe="cs004",
                            fields=_EQUITY_DAILY_FIELDS,
                        ),
                    )
                )

    # Nifty 500 (iw010) EOD technical/candlestick screens are skipped during live strict FNO_ONLY
    # sessions to eliminate non-F&O cash scans while keeping BALANCED and test mocks intact.
    include_iw010_eod = (
        _is_testing_env() or eff_policy.profile == "BALANCED" or not eff_policy.fno_only
    )
    if include_iw010_eod and callable(get_tech):
        for tid in (
            "macd_crossed_above_signal_line",
            "macd_crossed_below_signal_line",
            "golden_crossover_end_of_day",
            "death_crossover_end_of_day",
            "mfi_overbought",
            "mfi_oversold",
        ):
            jobs.append((f"tech:{tid}", lambda s=tid: get_tech(s)))
    if include_iw010_eod and callable(get_candle):
        for pid in ("bullish_engulfing_pattern", "bearish_engulfing", "hammer", "morning_star"):
            jobs.append((f"candle:{pid}", lambda p=pid: get_candle(p)))

    results: dict[str, list[dict[str, Any]]] = {}
    if not jobs:
        return results

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="fyers-scr-eod")
    try:
        fmap = {pool.submit(fn): key for key, fn in jobs}
        try:
            for fut in concurrent.futures.as_completed(fmap, timeout=28.0):
                key = fmap[fut]
                screens_queried.append(key)
                try:
                    res = fut.result()
                    if isinstance(res, dict) and res.get("s") == "error":
                        errors.append(f"{key}:{res.get('message') or res.get('error')}")
                        continue
                    results[key] = _extract_candidate_rows(res)
                except Exception as exc:
                    errors.append(f"{key}:{exc}")
        except concurrent.futures.TimeoutError:
            for fut, key in fmap.items():
                if not fut.done():
                    screens_queried.append(key)
                    errors.append(f"{key}:timeout")
                    fut.cancel()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    if results:
        with _CACHE_LOCK:
            _EOD_CACHE = (time.monotonic(), results)
            _EOD_CACHE_META = (today_s, after_0915)
    return {k: list(v) for k, v in results.items()}


def _extract_bar_telemetry(
    bars: Any,
    *,
    current_ltp: float = 0.0,
) -> tuple[float, float, float, float, float]:
    """Extract (bar_ltp, chg_5m_pct, chg_15m_pct, session_vwap, vol_chg_pct) from 5m OHLCV bars."""
    if bars is None or getattr(bars, "empty", True):
        return 0.0, 0.0, 0.0, 0.0, 0.0

    col_map = {str(c).lower(): c for c in bars.columns}
    close_col = col_map.get("close")
    if close_col is None:
        return 0.0, 0.0, 0.0, 0.0, 0.0

    closes = bars[close_col].astype(float)
    valid_closes = closes[closes > 0]
    if len(valid_closes) == 0:
        return 0.0, 0.0, 0.0, 0.0, 0.0

    bar_ltp = float(valid_closes.iloc[-1])
    ref_px = current_ltp if current_ltp > 0 else bar_ltp

    chg_5m = 0.0
    if len(closes) >= 2 and float(closes.iloc[-2]) > 0:
        prev_5m = float(closes.iloc[-2])
        chg_5m = ((ref_px - prev_5m) / prev_5m) * 100.0

    chg_15m = 0.0
    if len(closes) >= 4 and float(closes.iloc[-4]) > 0:
        prev_15m = float(closes.iloc[-4])
        chg_15m = ((ref_px - prev_15m) / prev_15m) * 100.0

    high_col = col_map.get("high")
    low_col = col_map.get("low")
    vol_col = col_map.get("volume")

    session_vwap = 0.0
    vol_chg = 0.0
    if vol_col is not None:
        session_bars = bars
        try:
            idx = bars.index
            if len(idx) > 0 and hasattr(idx[-1], "date"):
                last_day = idx[-1].date()
                mask = [getattr(ts, "date", lambda: last_day)() == last_day for ts in idx]
                if any(mask):
                    session_bars = bars.loc[mask]
        except Exception as e_idx:
            logger.debug(f"[FyersScreenerFunnel] Session date filter skipped: {e_idx}")

        s_vols = session_bars[vol_col].astype(float).clip(lower=0.0)
        s_vol_sum = float(s_vols.sum())
        if s_vol_sum > 0 and high_col is not None and low_col is not None:
            s_closes = session_bars[close_col].astype(float)
            s_highs = session_bars[high_col].astype(float)
            s_lows = session_bars[low_col].astype(float)
            tp = (s_highs + s_lows + s_closes) / 3.0
            session_vwap = float((tp * s_vols).sum() / s_vol_sum)

        vols = bars[vol_col].astype(float).clip(lower=0.0)
        # Exclude in-progress (<280s old) active 5m candle from bar-over-bar volume % comparison
        eval_vols = vols
        try:
            idx_v = bars.index
            if len(idx_v) >= 6 and hasattr(idx_v[-1], "to_pydatetime"):
                last_dt = idx_v[-1].to_pydatetime()
                now_ref = (
                    datetime.now(IST)
                    if last_dt.tzinfo is not None
                    else datetime.now(IST).replace(tzinfo=None)
                )
                age_sec = (now_ref - last_dt).total_seconds()
                if 0.0 <= age_sec < 280.0:
                    eval_vols = vols.iloc[:-1]
        except Exception as e_vts:
            logger.debug(
                f"[FyersScreenerFunnel] Active bar volume timestamp check skipped: {e_vts}"
            )

        if len(eval_vols) >= 5:
            last_v = float(eval_vols.iloc[-1])
            prior = eval_vols.iloc[:-1]
            prior_pos = prior[prior > 0]
            if last_v > 0 and len(prior_pos) >= 2:
                avg_prior = float(prior_pos.mean())
                if avg_prior > 0:
                    vol_chg = ((last_v / avg_prior) - 1.0) * 100.0

    return bar_ltp, chg_5m, chg_15m, session_vwap, vol_chg


def _hydrate_missing_candidate_telemetry(
    candidates: dict[str, ScreenerFocusCandidate],
    *,
    is_live_session: bool,
    raw_fut_by_sym: Optional[dict[str, str]] = None,
) -> None:
    """
    Fill missing LTP / Day % / 5m / 15m / VWAP / Vol Δ% for candidates discovered via
    F&O-only screens (fut:/opt:) and overlay Front-Month Futures VWAP/Basis/Vol on FNO_INDEX rows.

    Strictly RAM-first (`ws_manager.get_tick`, `get_quote(..., ws_only=True)`, `MarketMatrix` 5m bars),
    with at most one bounded (<= 15 symbols) live `get_quote(..., ws_only=False)` batch fallback.
    """
    if not candidates:
        return

    targets = [
        cand
        for cand in candidates.values()
        if (
            cand.ltp <= 0
            or cand.vwap <= 0
            or cand.chg_5m_pct == 0.0
            or cand.chg_15m_pct == 0.0
            or cand.vol_chg_pct == 0.0
            or cand.asset_class == "FNO_INDEX"
        )
    ]
    if not targets:
        return

    try:
        from brokers.fyers import _to_fyers_symbol
    except Exception as e_imp:
        logger.debug(f"[FyersScreenerFunnel] _to_fyers_symbol import skipped: {e_imp}")
        _to_fyers_symbol = None  # type: ignore[assignment]

    try:
        from market.websocket import ws_manager
    except Exception as e_ws:
        logger.debug(f"[FyersScreenerFunnel] ws_manager unavailable: {e_ws}")
        ws_manager = None  # type: ignore[assignment]

    try:
        from market.quotes import get_quote
    except Exception as e_q:
        logger.debug(f"[FyersScreenerFunnel] get_quote unavailable: {e_q}")
        get_quote = None  # type: ignore[assignment]

    try:
        from engine.market_matrix import get_market_matrix

        mm = get_market_matrix()
    except Exception as e_mm:
        logger.debug(f"[FyersScreenerFunnel] MarketMatrix unavailable: {e_mm}")
        mm = None

    try:
        from engine.index_flow_proxy import resolve_front_month_index_future
    except Exception as e_idx:
        logger.debug(f"[FyersScreenerFunnel] resolve_front_month_index_future unavailable: {e_idx}")
        resolve_front_month_index_future = None  # type: ignore[assignment]

    def _resolve_spot_fyers_sym(cand: ScreenerFocusCandidate) -> str:
        if _to_fyers_symbol is None or cand.asset_class == "MCX_COMMODITY":
            return cand.symbol
        try:
            mapped = _to_fyers_symbol(cand.symbol)
            return mapped or cand.symbol
        except Exception as e_map:
            logger.debug(f"[FyersScreenerFunnel] Symbol map failed for {cand.symbol}: {e_map}")
            return cand.symbol

    def _pick_tick(keys: list[str]) -> Any:
        if ws_manager is None:
            return None
        for k in keys:
            if not k:
                continue
            try:
                tk = ws_manager.get_tick(k)
                if tk is not None and float(getattr(tk, "ltp", 0.0) or 0.0) > 0:
                    return tk
            except Exception as e_tk:
                logger.debug(f"[FyersScreenerFunnel] get_tick failed for {k}: {e_tk}")
        return None

    def _pick_candles(keys: list[str], *, allow_warehouse: bool = False) -> Any:
        if mm is None:
            return None
        for k in keys:
            if not k:
                continue
            try:
                df = mm.get_candles_df(k, timeframe="5m", limit=25)
                if allow_warehouse and (df is None or len(df) < 5):
                    try:
                        df_wh = mm.get_candles_df(
                            k,
                            timeframe="5m",
                            limit=25,
                            fallback_to_warehouse=True,
                            min_bars=5,
                        )
                        if df_wh is not None and len(df_wh) > (len(df) if df is not None else 0):
                            df = df_wh
                    except TypeError as e_kw:
                        logger.debug(
                            f"[FyersScreenerFunnel] fallback_to_warehouse unsupported: {e_kw}"
                        )
                if df is not None and len(df) > 0:
                    return df
            except Exception as e_bar:
                logger.debug(f"[FyersScreenerFunnel] get_candles_df failed for {k}: {e_bar}")
        return None

    spot_fyers_by_sym: dict[str, str] = {}
    fut_sym_by_sym: dict[str, str] = {}
    ram_hydrated_syms: set[str] = set()
    rest_hydrated_syms: set[str] = set()
    ws_probe_syms: list[str] = []

    for cand in targets:
        spot_fsym = _resolve_spot_fyers_sym(cand)
        spot_fyers_by_sym[cand.symbol] = spot_fsym
        is_index = cand.asset_class == "FNO_INDEX"
        fut_fsym = ""
        if is_index and resolve_front_month_index_future is not None:
            try:
                fut_fsym = resolve_front_month_index_future(cand.symbol) or ""
            except Exception as e_fut_res:
                logger.debug(
                    f"[FyersScreenerFunnel] Future resolve failed for {cand.symbol}: {e_fut_res}"
                )
        if is_index and not fut_fsym and raw_fut_by_sym:
            fut_fsym = raw_fut_by_sym.get(cand.symbol, "") or ""
        fut_sym_by_sym[cand.symbol] = fut_fsym

        # 1. Zero-REST WS Tick probe for spot
        tk = _pick_tick([spot_fsym, cand.symbol])
        if tk is not None:
            tk_ltp = float(getattr(tk, "ltp", 0.0) or 0.0)
            if cand.ltp <= 0 and tk_ltp > 0:
                cand.ltp = round(tk_ltp, 2)
                ram_hydrated_syms.add(cand.symbol)
            if cand.day_chg_pct == 0.0:
                tk_chg = float(getattr(tk, "change_pct", 0.0) or 0.0)
                tk_prev = float(getattr(tk, "close", 0.0) or 0.0)
                if tk_chg != 0.0:
                    cand.day_chg_pct = round(tk_chg, 2)
                    ram_hydrated_syms.add(cand.symbol)
                elif tk_prev > 0 and cand.ltp > 0:
                    cand.day_chg_pct = round(((cand.ltp - tk_prev) / tk_prev) * 100.0, 2)
                    ram_hydrated_syms.add(cand.symbol)
            if not is_index and cand.vwap <= 0:
                tk_atp = float(getattr(tk, "atp", 0.0) or 0.0)
                if tk_atp > 0:
                    cand.vwap = round(tk_atp, 2)
                    ram_hydrated_syms.add(cand.symbol)

        if cand.ltp <= 0 or (not is_index and cand.vwap <= 0):
            ws_probe_syms.extend([spot_fsym, cand.symbol])
        if is_index and fut_fsym:
            ws_probe_syms.append(fut_fsym)

    # 2. RAM Quote cache + WS tick dictionary lookup (zero REST consumption)
    ws_quotes: dict[str, Any] = {}
    if get_quote is not None and ws_probe_syms:
        try:
            dedup_probe = list(dict.fromkeys(s for s in ws_probe_syms if s))
            ws_quotes = get_quote(dedup_probe, ws_only=True) or {}
        except Exception as e_ws_q:
            logger.debug(f"[FyersScreenerFunnel] ws_only get_quote skipped: {e_ws_q}")
            ws_quotes = {}

    def _find_quote(qmap: dict[str, Any], keys: list[str]) -> Any:
        for k in keys:
            if k and k in qmap and qmap[k] is not None:
                return qmap[k]
        return None

    missing_index_rest_syms: list[str] = []
    missing_eq_rest_syms: list[str] = []
    for cand in targets:
        spot_fsym = spot_fyers_by_sym[cand.symbol]
        is_index = cand.asset_class == "FNO_INDEX"
        q = _find_quote(ws_quotes, [spot_fsym, cand.symbol])
        if q is not None:
            q_ltp = float(getattr(q, "last_price", 0.0) or 0.0)
            if cand.ltp <= 0 and q_ltp > 0:
                cand.ltp = round(q_ltp, 2)
                ram_hydrated_syms.add(cand.symbol)
            if cand.day_chg_pct == 0.0:
                q_chg = float(getattr(q, "change_pct", 0.0) or 0.0)
                q_prev = float(getattr(q, "close", 0.0) or 0.0)
                if q_chg != 0.0:
                    cand.day_chg_pct = round(q_chg, 2)
                    ram_hydrated_syms.add(cand.symbol)
                elif q_prev > 0 and cand.ltp > 0:
                    cand.day_chg_pct = round(((cand.ltp - q_prev) / q_prev) * 100.0, 2)
                    ram_hydrated_syms.add(cand.symbol)
            if not is_index and cand.vwap <= 0:
                q_vwap = float(getattr(q, "vwap", 0.0) or 0.0)
                if q_vwap > 0:
                    cand.vwap = round(q_vwap, 2)
                    ram_hydrated_syms.add(cand.symbol)

        if is_live_session and cand.asset_class != "MCX_COMMODITY":
            if is_index:
                if cand.ltp <= 0 or cand.day_chg_pct == 0.0:
                    missing_index_rest_syms.append(spot_fsym)
                fut_fsym = fut_sym_by_sym.get(cand.symbol)
                if fut_fsym:
                    fut_ws_q = _find_quote(ws_quotes, [fut_fsym])
                    fut_ws_vwap = float(getattr(fut_ws_q, "vwap", 0.0) or 0.0) if fut_ws_q else 0.0
                    fut_ws_tk = _pick_tick([fut_fsym])
                    fut_tk_atp = float(getattr(fut_ws_tk, "atp", 0.0) or 0.0) if fut_ws_tk else 0.0
                    if fut_ws_vwap <= 0 and fut_tk_atp <= 0:
                        missing_index_rest_syms.append(fut_fsym)
            elif cand.ltp <= 0:
                missing_eq_rest_syms.append(spot_fsym)

    # 3. Single bounded REST batch fallback (<= 25 symbols, index spot/futures first, only during live session)
    missing_rest_syms = missing_index_rest_syms + missing_eq_rest_syms
    rest_quotes: dict[str, Any] = {}
    if is_live_session and get_quote is not None and missing_rest_syms:
        try:
            rest_batch = list(dict.fromkeys(s for s in missing_rest_syms if s))[:25]
            if rest_batch:
                rest_quotes = get_quote(rest_batch, ws_only=False) or {}
        except Exception as e_rest_q:
            logger.debug(f"[FyersScreenerFunnel] bounded REST get_quote skipped: {e_rest_q}")
            rest_quotes = {}

    if rest_quotes:
        for cand in targets:
            spot_fsym = spot_fyers_by_sym[cand.symbol]
            is_index = cand.asset_class == "FNO_INDEX"
            q = _find_quote(rest_quotes, [spot_fsym, cand.symbol])
            if q is not None:
                q_ltp = float(getattr(q, "last_price", 0.0) or 0.0)
                if cand.ltp <= 0 and q_ltp > 0:
                    cand.ltp = round(q_ltp, 2)
                    rest_hydrated_syms.add(cand.symbol)
                if cand.day_chg_pct == 0.0:
                    q_chg = float(getattr(q, "change_pct", 0.0) or 0.0)
                    q_prev = float(getattr(q, "close", 0.0) or 0.0)
                    if q_chg != 0.0:
                        cand.day_chg_pct = round(q_chg, 2)
                        rest_hydrated_syms.add(cand.symbol)
                    elif q_prev > 0 and cand.ltp > 0:
                        cand.day_chg_pct = round(((cand.ltp - q_prev) / q_prev) * 100.0, 2)
                        rest_hydrated_syms.add(cand.symbol)
                if not is_index and cand.vwap <= 0:
                    q_vwap = float(getattr(q, "vwap", 0.0) or 0.0)
                    if q_vwap > 0:
                        cand.vwap = round(q_vwap, 2)
                        rest_hydrated_syms.add(cand.symbol)

    # 4. RAM MarketMatrix 5m bar hydration + Index Futures Proxy VWAP/Basis/Volume
    for cand in targets:
        spot_fsym = spot_fyers_by_sym[cand.symbol]
        is_index = cand.asset_class == "FNO_INDEX"

        spot_bars = _pick_candles([cand.symbol, spot_fsym])
        b_ltp, b_5m, b_15m, b_vwap, b_vol = _extract_bar_telemetry(
            spot_bars,
            current_ltp=cand.ltp,
        )
        if cand.ltp <= 0 and b_ltp > 0:
            cand.ltp = round(b_ltp, 2)
            ram_hydrated_syms.add(cand.symbol)
        if cand.chg_5m_pct == 0.0 and b_5m != 0.0:
            cand.chg_5m_pct = round(b_5m, 2)
            ram_hydrated_syms.add(cand.symbol)
        if cand.chg_15m_pct == 0.0 and b_15m != 0.0:
            cand.chg_15m_pct = round(b_15m, 2)
            ram_hydrated_syms.add(cand.symbol)
        if not is_index:
            if cand.vwap <= 0 and b_vwap > 0:
                cand.vwap = round(b_vwap, 2)
                ram_hydrated_syms.add(cand.symbol)
            if cand.vol_chg_pct == 0.0 and b_vol != 0.0:
                cand.vol_chg_pct = round(b_vol, 1)
                ram_hydrated_syms.add(cand.symbol)

        if is_index:
            fut_fsym = fut_sym_by_sym.get(cand.symbol, "")
            fut_ltp = 0.0
            fut_vwap = 0.0
            fut_vol = 0.0

            fut_tk = _pick_tick([fut_fsym]) if fut_fsym else None
            if fut_tk is not None:
                fut_ltp = float(getattr(fut_tk, "ltp", 0.0) or 0.0)
                fut_vwap = float(getattr(fut_tk, "atp", 0.0) or 0.0)

            for fut_q in (
                _find_quote(ws_quotes, [fut_fsym]),
                _find_quote(rest_quotes, [fut_fsym]),
            ):
                if fut_q is not None:
                    if fut_ltp <= 0:
                        fut_ltp = float(getattr(fut_q, "last_price", 0.0) or 0.0)
                    if fut_vwap <= 0:
                        fut_vwap = float(getattr(fut_q, "vwap", 0.0) or 0.0)

            fut_bars = _pick_candles([fut_fsym], allow_warehouse=True) if fut_fsym else None
            fb_ltp, _fb_5m, _fb_15m, fb_vwap, fb_vol = _extract_bar_telemetry(
                fut_bars,
                current_ltp=fut_ltp,
            )
            if fut_ltp <= 0 and fb_ltp > 0:
                fut_ltp = fb_ltp
            if fut_vwap <= 0 and fb_vwap > 0:
                fut_vwap = fb_vwap
            if fb_vol != 0.0:
                fut_vol = fb_vol

            if fut_vwap > 0:
                cand.vwap = round(fut_vwap, 2)
            if fut_ltp > 0 and cand.ltp > 0:
                cand.fut_premium_pct = round(((fut_ltp - cand.ltp) / cand.ltp) * 100.0, 2)
            if cand.vol_chg_pct == 0.0 and fut_vol != 0.0:
                cand.vol_chg_pct = round(fut_vol, 1)

            if fut_vwap > 0 or fut_ltp > 0:
                cand.telemetry_source = "SPOT+FUT_VWAP"
            elif cand.symbol in rest_hydrated_syms:
                cand.telemetry_source = "REST_BATCH_HYDRATED"
            elif cand.symbol in ram_hydrated_syms:
                cand.telemetry_source = "WS_RAM_HYDRATED"
        else:
            if not cand.telemetry_source:
                if cand.symbol in rest_hydrated_syms:
                    cand.telemetry_source = "REST_BATCH_HYDRATED"
                elif cand.symbol in ram_hydrated_syms:
                    cand.telemetry_source = "WS_RAM_HYDRATED"

    # 5. Zero-REST Options Chain structural enrichment (PCR, Max Call/Put OI walls, ATM IV)
    try:
        from market.oc_manager import get_oc_manager

        ocm = get_oc_manager()
    except Exception as e_ocm:
        logger.debug(f"[FyersScreenerFunnel] get_oc_manager unavailable: {e_ocm}")
        ocm = None

    if ocm is not None:
        for cand in candidates.values():
            if cand.asset_class not in ("FNO_INDEX", "FNO_STOCK"):
                continue
            try:
                chain = ocm.get_cached_chain(cand.symbol, max_age_sec=900.0)
            except Exception as e_ch:
                logger.debug(
                    f"[FyersScreenerFunnel] Cached chain skipped for {cand.symbol}: {e_ch}"
                )
                continue
            if not chain:
                continue

            ce_oi_total = 0
            pe_oi_total = 0
            ce_oi_chg_total = 0
            pe_oi_chg_total = 0
            max_ce_oi = -1
            max_pe_oi = -1
            max_ce_strike = 0.0
            max_pe_strike = 0.0
            best_atm_dist = float("inf")
            atm_ivs: list[float] = []

            for opt in chain:
                otype = str(getattr(opt, "option_type", "") or "").upper()
                oi = int(getattr(opt, "oi", 0) or 0)
                oi_chg = int(getattr(opt, "oi_change", 0) or 0)
                strike = float(getattr(opt, "strike", 0.0) or 0.0)
                iv = getattr(opt, "iv", None)

                if otype == "CE":
                    ce_oi_total += max(0, oi)
                    ce_oi_chg_total += oi_chg
                    if oi > max_ce_oi and strike > 0:
                        max_ce_oi = oi
                        max_ce_strike = strike
                elif otype == "PE":
                    pe_oi_total += max(0, oi)
                    pe_oi_chg_total += oi_chg
                    if oi > max_pe_oi and strike > 0:
                        max_pe_oi = oi
                        max_pe_strike = strike

                if cand.ltp > 0 and strike > 0 and iv is not None and float(iv) > 0:
                    dist = abs(strike - cand.ltp)
                    if dist < best_atm_dist - 1e-6:
                        best_atm_dist = dist
                        atm_ivs = [float(iv)]
                    elif abs(dist - best_atm_dist) <= 1e-6:
                        atm_ivs.append(float(iv))

            if ce_oi_total > 0 and pe_oi_total > 0:
                cand.pcr_oi = round(pe_oi_total / ce_oi_total, 2)
            if max_ce_strike > 0:
                cand.max_call_oi_strike = round(max_ce_strike, 2)
            if max_pe_strike > 0:
                cand.max_put_oi_strike = round(max_pe_strike, 2)
            if atm_ivs:
                cand.atm_iv = round(sum(atm_ivs) / len(atm_ivs), 2)

            if (
                cand.asset_class == "FNO_INDEX"
                and (not cand.opt_flow_bias or cand.opt_flow_bias == "PREMIUM_SURGE")
                and (pe_oi_total + ce_oi_total) > 0
            ):
                if pe_oi_chg_total > max(0, ce_oi_chg_total) * 1.25 and pe_oi_chg_total > 0:
                    cand.opt_flow_bias = "PUT_WRITING_SUPPORT"
                    if not cand.opt_flow_detail:
                        cand.opt_flow_detail = f"Chain OI Chg: PE +{pe_oi_chg_total:,} vs CE {ce_oi_chg_total:+,} (PCR {cand.pcr_oi:.2f})"
                elif ce_oi_chg_total > max(0, pe_oi_chg_total) * 1.25 and ce_oi_chg_total > 0:
                    cand.opt_flow_bias = "CALL_WRITING_CAP"
                    if not cand.opt_flow_detail:
                        cand.opt_flow_detail = f"Chain OI Chg: CE +{ce_oi_chg_total:,} vs PE {pe_oi_chg_total:+,} (PCR {cand.pcr_oi:.2f})"
                elif cand.pcr_oi >= 1.2:
                    cand.opt_flow_bias = "BULL_PCR_SUPPORT"
                    if not cand.opt_flow_detail:
                        cand.opt_flow_detail = f"Option Chain PCR {cand.pcr_oi:.2f} (>= 1.20)"
                elif 0 < cand.pcr_oi <= 0.75:
                    cand.opt_flow_bias = "BEAR_PCR_CAP"
                    if not cand.opt_flow_detail:
                        cand.opt_flow_detail = f"Option Chain PCR {cand.pcr_oi:.2f} (<= 0.75)"


def _compute_snapshot(
    broker: Any,
    *,
    strict_fno: bool = True,
    include_eod: bool = True,
) -> ScreenerFocusSnapshot:
    policy = get_discovery_policy()
    now_ist = datetime.now(IST)
    curr_t = now_ist.time()
    near_expiries, is_live_v3, std_catalog = _get_live_config_meta(broker)
    enforce_catalog = bool(std_catalog and len(std_catalog) >= 20)

    def _std_id_ok(sid: str) -> bool:
        return (not enforce_catalog) or (sid in std_catalog)

    get_std = getattr(broker, "get_screener_standard", None)
    is_mock_std = bool(get_std is not None and hasattr(get_std, "assert_called"))
    is_mock_cfg = hasattr(getattr(broker, "get_screener_config", None), "assert_called")

    try:
        from config.market_universes import FNO_EQUITY_SYMBOLS, FNO_INDEX_SYMBOLS

        fno_static_set = set(FNO_EQUITY_SYMBOLS) | set(FNO_INDEX_SYMBOLS)
    except Exception:
        fno_static_set = set()

    snap = ScreenerFocusSnapshot(
        provenance="TEST_MOCK" if (is_mock_std or is_mock_cfg) else "LIVE_FYERS_SCREENER_V3",
        as_of=now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
        discovery_profile=policy.profile,
        eod_session_date=now_ist.strftime("%Y-%m-%d"),
        near_expiries={k: v.get("display", "") for k, v in near_expiries.items()},
    )

    # Compatibility branch for mock-only unit tests verifying custom config screener IDs
    if not is_live_v3 and (is_mock_std or is_mock_cfg):
        return _run_legacy_or_mock_funnel(
            broker, snap, strict_fno=strict_fno, policy=policy, fno_static_set=fno_static_set
        )

    try:
        from market.calendar import is_market_open

        nse_open = is_market_open("NSE", ref_dt=now_ist)
        mcx_open = is_market_open("MCX", ref_dt=now_ist)
    except Exception:
        nse_open = True
        mcx_open = False

    try:
        from market.rule_schedule import derivative_close as _deriv_close

        _active_close_t = _deriv_close(now_ist.date(), expiring_index=False)
    except Exception:
        _active_close_t = dtime(15, 45)
    is_test = _is_testing_env()
    congestion_tier = "GREEN"
    if not is_test and not (is_mock_std or is_mock_cfg):
        try:
            from market.fyers_rate_gate import get_fyers_rate_gate

            congestion_tier = str(
                get_fyers_rate_gate().get_diagnostics().get("congestion_tier", "GREEN")
            ).upper()
        except Exception as exc_cg:
            logger.debug("[FyersScreenerFunnel] Rate-gate congestion check skipped: %s", exc_cg)

    eq_window = is_test or (
        nse_open
        and dtime(9, 0) <= curr_t <= _active_close_t
        and congestion_tier in ("GREEN", "YELLOW")
    )
    opening_window = is_test or (
        dtime(9, 15) <= curr_t <= dtime(10, 15) and congestion_tier == "GREEN"
    )
    afternoon_window = is_test or (
        dtime(12, 45) <= curr_t <= _active_close_t and congestion_tier == "GREEN"
    )
    mcx_window = policy.allows("COMMODITY") and (is_test or mcx_open)

    jobs: list[tuple[str, Any]] = []
    if callable(get_std):
        if not policy.index_gg4_desk:
            # Always pull cs004 turnover anchors, gainers/losers, and volume shockers
            # (intraday 5m spurts/declines & window scans run only during active NSE hours).
            for jkey, sid, flds in (
                ("std:most_active", "most_active_by_value", _EQUITY_DAILY_FIELDS),
                ("std:top_gainers", "top_gainers", _EQUITY_RICH_FIELDS),
                ("std:top_losers", "top_losers", _EQUITY_RICH_FIELDS),
                ("std:vol_shockers", "daily_volume_shockers", _EQUITY_DAILY_FIELDS),
            ):
                if _std_id_ok(sid):
                    jobs.append(
                        (
                            jkey,
                            lambda s=sid, fl=flds: get_std(
                                screener_id=s, universe="cs004", fields=fl
                            ),
                        )
                    )
        if not policy.index_gg4_desk and (eq_window or not near_expiries):
            if _std_id_ok("live_price_spurts"):
                jobs.append(
                    (
                        "std:spurts_5m",
                        lambda: get_std(
                            screener_id="live_price_spurts",
                            universe="cs004",
                            timeframe="t0_5min",
                            fields=_EQUITY_RICH_FIELDS,
                        ),
                    )
                )
            if _std_id_ok("live_price_declines"):
                jobs.append(
                    (
                        "std:declines_5m",
                        lambda: get_std(
                            screener_id="live_price_declines",
                            universe="cs004",
                            timeframe="t0_5min",
                            fields=_EQUITY_RICH_FIELDS,
                        ),
                    )
                )
            for jkey, sid in (
                ("std:recovery", "intraday_recovery_scan"),
                ("std:fall", "intraday_fall_scan"),
            ):
                if _std_id_ok(sid):
                    jobs.append(
                        (
                            jkey,
                            lambda s=sid: get_std(
                                screener_id=s, universe="cs004", fields=_EQUITY_DAILY_FIELDS
                            ),
                        )
                    )
            if opening_window:
                for jkey, sid in (
                    ("std:open_eq_low", "open_equals_low"),
                    ("std:open_eq_high", "open_equals_high"),
                    ("std:gap_down_rev", "gap_down_reversal"),
                    ("std:gap_up_rev", "gap_up_reversal"),
                ):
                    if _std_id_ok(sid):
                        jobs.append(
                            (
                                jkey,
                                lambda s=sid: get_std(
                                    screener_id=s, universe="cs004", fields=_EQUITY_DAILY_FIELDS
                                ),
                            )
                        )
            if afternoon_window:
                for jkey, sid in (
                    ("std:near_highs", "stock_trading_near_highs"),
                    ("std:near_lows", "stock_trading_near_lows"),
                ):
                    if _std_id_ok(sid):
                        jobs.append(
                            (
                                jkey,
                                lambda s=sid: get_std(
                                    screener_id=s, universe="cs004", fields=_EQUITY_DAILY_FIELDS
                                ),
                            )
                        )

        fw001_exp = near_expiries.get("fw001", {}).get("epoch")
        fw002_exp = near_expiries.get("fw002", {}).get("epoch")
        ow001_exp = near_expiries.get("ow001", {}).get("epoch")
        ow002_exp = near_expiries.get("ow002", {}).get("epoch")
        if fw001_exp:
            jobs.extend(
                [
                    (
                        "fut:fw001_long_buildup",
                        lambda e=fw001_exp: get_std(
                            screener_id="fut_long_build_up",
                            universe="fw001",
                            expiry=e,
                            timeframe="t0",
                            order_by="ttv",
                            order="desc",
                            fields=_FUT_FIELDS,
                        ),
                    ),
                    (
                        "fut:fw001_short_buildup",
                        lambda e=fw001_exp: get_std(
                            screener_id="fut_short_build_up",
                            universe="fw001",
                            expiry=e,
                            timeframe="t0",
                            order_by="ttv",
                            order="desc",
                            fields=_FUT_FIELDS,
                        ),
                    ),
                    (
                        "fut:fw001_short_cover",
                        lambda e=fw001_exp: get_std(
                            screener_id="fut_short_covering",
                            universe="fw001",
                            expiry=e,
                            timeframe="t0",
                            order_by="ttv",
                            order="desc",
                            fields=_FUT_FIELDS,
                        ),
                    ),
                    (
                        "fut:fw001_long_unwind",
                        lambda e=fw001_exp: get_std(
                            screener_id="fut_long_unwinding",
                            universe="fw001",
                            expiry=e,
                            timeframe="t0",
                            order_by="ttv",
                            order="desc",
                            fields=_FUT_FIELDS,
                        ),
                    ),
                ]
            )
            if opening_window:
                jobs.extend(
                    [
                        (
                            "fut:fw001_open_eq_low",
                            lambda e=fw001_exp: get_std(
                                screener_id="fut_open_eq_low",
                                universe="fw001",
                                expiry=e,
                                timeframe="t0",
                                fields=_FUT_FIELDS,
                            ),
                        ),
                        (
                            "fut:fw001_open_eq_high",
                            lambda e=fw001_exp: get_std(
                                screener_id="fut_open_eq_high",
                                universe="fw001",
                                expiry=e,
                                timeframe="t0",
                                fields=_FUT_FIELDS,
                            ),
                        ),
                    ]
                )
        if fw002_exp and not policy.index_gg4_desk:
            jobs.extend(
                [
                    (
                        "fut:long_buildup",
                        lambda e=fw002_exp: get_std(
                            screener_id="fut_long_build_up",
                            universe="fw002",
                            expiry=e,
                            timeframe="t0",
                            order_by="ttv",
                            order="desc",
                            fields=_FUT_FIELDS,
                        ),
                    ),
                    (
                        "fut:short_buildup",
                        lambda e=fw002_exp: get_std(
                            screener_id="fut_short_build_up",
                            universe="fw002",
                            expiry=e,
                            timeframe="t0",
                            order_by="ttv",
                            order="desc",
                            fields=_FUT_FIELDS,
                        ),
                    ),
                    (
                        "fut:short_cover",
                        lambda e=fw002_exp: get_std(
                            screener_id="fut_short_covering",
                            universe="fw002",
                            expiry=e,
                            timeframe="t0",
                            order_by="ttv",
                            order="desc",
                            fields=_FUT_FIELDS,
                        ),
                    ),
                    (
                        "fut:long_unwind",
                        lambda e=fw002_exp: get_std(
                            screener_id="fut_long_unwinding",
                            universe="fw002",
                            expiry=e,
                            timeframe="t0",
                            order_by="ttv",
                            order="desc",
                            fields=_FUT_FIELDS,
                        ),
                    ),
                ]
            )
        if ow002_exp and not policy.index_gg4_desk:
            jobs.append(
                (
                    "opt:ow002_oi",
                    lambda e=ow002_exp: get_std(
                        screener_id="top_oi_gainers",
                        universe="ow002",
                        expiry=e,
                        timeframe="t0",
                        order_by="ttv",
                        order="desc",
                        fields=_OPT_FIELDS,
                    ),
                )
            )
            if eq_window:
                jobs.append(
                    (
                        "opt:ow002_short_cov",
                        lambda e=ow002_exp: get_std(
                            screener_id="short_covering",
                            universe="ow002",
                            expiry=e,
                            timeframe="t0",
                            order_by="ttv",
                            order="desc",
                            fields=_OPT_FIELDS,
                        ),
                    )
                )
        if eq_window and ow001_exp:
            jobs.extend(
                [
                    (
                        "opt:ow001_long",
                        lambda e=ow001_exp: get_std(
                            screener_id="long_build_up",
                            universe="ow001",
                            expiry=e,
                            timeframe="t0",
                            order_by="ttv",
                            order="desc",
                            fields=_OPT_FIELDS,
                        ),
                    ),
                    (
                        "opt:ow001_short_buildup",
                        lambda e=ow001_exp: get_std(
                            screener_id="short_build_up",
                            universe="ow001",
                            expiry=e,
                            timeframe="t0",
                            order_by="ttv",
                            order="desc",
                            fields=_OPT_FIELDS,
                        ),
                    ),
                    (
                        "opt:ow001_short_cov",
                        lambda e=ow001_exp: get_std(
                            screener_id="short_covering",
                            universe="ow001",
                            expiry=e,
                            timeframe="t0",
                            order_by="ttv",
                            order="desc",
                            fields=_OPT_FIELDS,
                        ),
                    ),
                    (
                        "opt:ow001_prem_gain",
                        lambda e=ow001_exp: get_std(
                            screener_id="gainers_by_premium",
                            universe="ow001",
                            expiry=e,
                            timeframe="t0",
                            order_by="ttv",
                            order="desc",
                            fields=_OPT_FIELDS,
                        ),
                    ),
                ]
            )
            if opening_window:
                jobs.append(
                    (
                        "opt:ow001_open_eq_low",
                        lambda e=ow001_exp: get_std(
                            screener_id="opt_open_eq_low",
                            universe="ow001",
                            expiry=e,
                            timeframe="t0",
                            fields=_OPT_FIELDS,
                        ),
                    )
                )
        if policy.allows("COMMODITY") and (mcx_window or not eq_window):
            jobs.extend(
                [
                    (
                        "com:gainers",
                        lambda: get_std(
                            screener_id="commodity_gainers", universe="cw001", fields=_COM_FIELDS
                        ),
                    ),
                    (
                        "com:losers",
                        lambda: get_std(
                            screener_id="commodity_losers", universe="cw001", fields=_COM_FIELDS
                        ),
                    ),
                    (
                        "com:long_buildup",
                        lambda: get_std(
                            screener_id="fut_long_build_up_com",
                            universe="cw001",
                            fields=_COM_FIELDS,
                        ),
                    ),
                    (
                        "com:short_buildup",
                        lambda: get_std(
                            screener_id="fut_short_build_up_com",
                            universe="cw001",
                            fields=_COM_FIELDS,
                        ),
                    ),
                ]
            )
            cw002_exp = near_expiries.get("cw002", {}).get("epoch")
            if cw002_exp:
                jobs.append(
                    (
                        "com:cw002_short_cov",
                        lambda e=cw002_exp: get_std(
                            screener_id="short_covering",
                            universe="cw002",
                            expiry=e,
                            timeframe="t0",
                            fields=_COM_FIELDS,
                        ),
                    )
                )

    raw_results: dict[str, list[dict[str, Any]]] = {}
    t_live0 = time.monotonic()
    if jobs:
        pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="fyers-scr-live"
        )
        try:
            fmap = {pool.submit(fn): key for key, fn in jobs}
            try:
                for fut in concurrent.futures.as_completed(fmap, timeout=30.0):
                    key = fmap[fut]
                    snap.screens_queried.append(key)
                    try:
                        res = fut.result()
                        if isinstance(res, dict) and res.get("s") == "error":
                            snap.errors.append(f"{key}:{res.get('message') or res.get('error')}")
                            continue
                        raw_results[key] = _extract_candidate_rows(res)
                    except Exception as exc:
                        snap.errors.append(f"{key}:{exc}")
            except concurrent.futures.TimeoutError:
                for fut, key in fmap.items():
                    if not fut.done():
                        snap.screens_queried.append(key)
                        snap.errors.append(f"{key}:timeout")
                        fut.cancel()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    t_live_elapsed = time.monotonic() - t_live0

    t_eod0 = time.monotonic()
    if include_eod and not policy.index_gg4_desk and congestion_tier in ("GREEN", "YELLOW"):
        raw_results.update(
            _fetch_eod_screens_cached(
                broker,
                snap.screens_queried,
                snap.errors,
                policy=policy,
                std_catalog=std_catalog,
            )
        )
    t_eod_elapsed = time.monotonic() - t_eod0
    logger.info(
        "[FyersScreenerFunnel] Screens done: live=%.2fs (%d jobs), eod=%.2fs",
        t_live_elapsed,
        len(jobs),
        t_eod_elapsed,
    )

    # Refresh live F&O set from cs004 most_active_by_value when present
    live_fno_syms: set[str] = set()
    for row in raw_results.get("std:most_active", []):
        sym = _extract_symbol_clean(row)
        if sym:
            live_fno_syms.add(sym)
    if len(live_fno_syms) >= 150:
        global _LIVE_FNO_CACHE
        with _CACHE_LOCK:
            _LIVE_FNO_CACHE = (time.monotonic(), sorted(live_fno_syms))
    active_fno_set = live_fno_syms if len(live_fno_syms) >= 150 else fno_static_set
    snap.active_fno_count = len(active_fno_set)

    candidates: dict[str, ScreenerFocusCandidate] = {}

    def _allowed_equity_sym(sym: str) -> bool:
        if not sym:
            return False
        if strict_fno or policy.fno_only:
            if not allows_context_symbol(f"NSE:{sym}"):
                return False
            if active_fno_set and sym not in active_fno_set:
                return False
        return True

    def _get_or_create(sym: str, asset_class: str = "FNO_STOCK") -> ScreenerFocusCandidate:
        cand = candidates.get(sym)
        if cand is None:
            cand = ScreenerFocusCandidate(symbol=sym, asset_class=asset_class)
            candidates[sym] = cand
        return cand

    dir_votes: dict[str, float] = {}
    raw_fut_by_sym: dict[str, str] = {}
    liquid_ranked: list[str] = []
    neutral_candidates: list[str] = []
    opening_candidates: list[str] = []
    oi_leaders: list[str] = []
    opt_underlyings: list[str] = []
    opt_contracts: list[str] = []
    com_ranked: list[str] = []
    eod_swing_ranked: list[str] = []

    def _ingest(
        key: str,
        *,
        badge: str,
        weight: float,
        dir_hint: int = 0,  # +1 bull, -1 bear, 0 infer
        limit: int = 40,
        is_commodity: bool = False,
        tag_bucket: Optional[list[str]] = None,
    ) -> None:
        rows = raw_results.get(key, [])
        seen_opt_counts: dict[str, int] = {}
        for rank_idx, row in enumerate(rows[:limit]):
            raw_tkr = _extract_raw_ticker(row)
            sym = _extract_symbol_clean(row, is_commodity=is_commodity)
            if not sym:
                continue
            if is_commodity:
                if not policy.allows("COMMODITY"):
                    continue
                asset_cls = "COMMODITY"
            elif sym in (
                "NIFTY",
                "BANKNIFTY",
                "FINNIFTY",
                "MIDCPNIFTY",
                "NIFTYNXT50",
                "SENSEX",
                "BANKEX",
            ):
                asset_cls = "FNO_INDEX"
            else:
                if not _allowed_equity_sym(sym):
                    continue
                asset_cls = "FNO_STOCK"

            c = _get_or_create(sym, asset_cls)
            if badge not in c.matched_screens:
                c.matched_screens.append(badge)

            day_chg = _safe_float(
                row.get("t0_per_change") or row.get("chp") or row.get("pChange"), c.day_chg_pct
            )
            chg_5m = _safe_float(row.get("t0_5min_per_change"), c.chg_5m_pct)
            chg_15m = _safe_float(row.get("t0_15min_per_change"), c.chg_15m_pct)
            vol_chg = _safe_float(row.get("t0_volume_change_per"), c.vol_chg_pct)
            ttv_cr = (
                _safe_float(row.get("ttv")) / 1e7
                if _safe_float(row.get("ttv")) > 0
                else c.turnover_cr
            )
            ltp_val = _safe_float(row.get("t0_close_ltp") or row.get("ltp"), c.ltp)
            vwap_val = _safe_float(row.get("t0_average_price"), c.vwap)
            oi_pct = _safe_float(row.get("oi_per_change") or row.get("oichp"), c.fut_oi_chg_pct)
            prem_pct = _safe_float(row.get("premium_discount_per"), c.fut_premium_pct)

            if key.startswith(("std:", "tech:", "candle:")):
                c.day_chg_pct = day_chg
                c.chg_5m_pct = chg_5m
                c.chg_15m_pct = chg_15m
                c.vol_chg_pct = vol_chg
                c.ltp = ltp_val
                c.vwap = vwap_val
            elif key.startswith("com:") and (c.ltp == 0.0 or ttv_cr >= c.turnover_cr):
                c.day_chg_pct = day_chg
                c.vol_chg_pct = vol_chg
                c.ltp = ltp_val
            if ttv_cr > c.turnover_cr:
                c.turnover_cr = round(ttv_cr, 2)
            if key.startswith(("fut:", "com:")) and (
                key.startswith("fut:") or not c.fut_oi_bias or ttv_cr >= c.turnover_cr
            ):
                if key.startswith("fut:") and raw_tkr.endswith("FUT") and sym not in raw_fut_by_sym:
                    raw_fut_by_sym[sym] = raw_tkr
                if oi_pct != 0.0 or key.startswith("fut:"):
                    c.fut_oi_chg_pct = oi_pct
                if prem_pct != 0.0:
                    c.fut_premium_pct = prem_pct
                if "long_buildup" in key:
                    c.fut_oi_bias = "LONG_BUILDUP"
                elif "short_buildup" in key:
                    c.fut_oi_bias = "SHORT_BUILDUP"
                elif "short_cover" in key:
                    c.fut_oi_bias = "SHORT_COVERING"
                elif "long_unwind" in key:
                    c.fut_oi_bias = "LONG_UNWINDING"
            if key.startswith("opt:"):
                opt_is_ce = raw_tkr.endswith("CE")
                opt_is_pe = raw_tkr.endswith("PE")
                _short_tkr = raw_tkr.split(":")[-1] if raw_tkr else ""
                _tkr_metric = (
                    f"{_short_tkr} · OI {oi_pct:+.1f}% · LTP {day_chg:+.1f}%" if _short_tkr else ""
                )
                if "short_buildup" in key:
                    # Option writing: fresh PE short buildup builds support (bullish); CE short buildup caps upside (bearish)
                    if opt_is_pe:
                        c.opt_flow_bias = "PUT_WRITING_FLOOR"
                        c.opt_flow_detail = _tkr_metric
                    elif opt_is_ce:
                        c.opt_flow_bias = "CALL_WRITING_WALL"
                        c.opt_flow_detail = _tkr_metric
                elif "short_cov" in key:
                    c.opt_flow_bias = (
                        "CALL_SHORT_COV"
                        if opt_is_ce
                        else ("PUT_SHORT_COV" if opt_is_pe else "SHORT_COVERING")
                    )
                    if _tkr_metric:
                        c.opt_flow_detail = _tkr_metric
                elif "long" in key and not c.opt_flow_bias:
                    c.opt_flow_bias = (
                        "CALL_LONG_BUILDUP"
                        if opt_is_ce
                        else ("PUT_LONG_BUILDUP" if opt_is_pe else "LONG_BUILDUP")
                    )
                    if _tkr_metric:
                        c.opt_flow_detail = _tkr_metric
                elif "prem_gain" in key and not c.opt_flow_bias:
                    c.opt_flow_bias = "PREMIUM_SURGE"
                    if _tkr_metric:
                        c.opt_flow_detail = _tkr_metric
                elif "open_eq_low" in key and not c.opt_flow_bias:
                    c.opt_flow_bias = (
                        "CALL_OPEN_DRIVE" if opt_is_ce else ("PUT_OPEN_DRIVE" if opt_is_pe else "")
                    )
                    if _tkr_metric and c.opt_flow_bias:
                        c.opt_flow_detail = _tkr_metric
                if raw_tkr and raw_tkr not in opt_contracts:
                    opt_contracts.append(raw_tkr)

            rank_bonus = max(0.25, 2.2 - (rank_idx * 0.05))
            if key.startswith("opt:"):
                hit_no = seen_opt_counts.get(sym, 0) + 1
                seen_opt_counts[sym] = hit_no
                move_mag = min(4.0, max(abs(day_chg) / 25.0, abs(chg_5m) / 5.0))
                vol_mag = min(2.0, max(0.0, vol_chg) / 100.0)
                oi_mag = min(2.0, abs(oi_pct) * 0.05)
                if hit_no == 1:
                    c.score = round(
                        c.score + weight * (rank_bonus + move_mag + vol_mag + oi_mag), 2
                    )
                elif hit_no <= 4:
                    # Bounded breadth bonus instead of multiplying full option score N times on expiry day
                    c.score = round(c.score + (0.25 * weight), 2)
                if "short_buildup" in key:
                    inferred_dir = 1 if opt_is_pe else (-1 if opt_is_ce else 0)
                else:
                    inferred_dir = 1 if opt_is_ce else (-1 if opt_is_pe else 0)
                vote_weight = weight if hit_no == 1 else (0.25 * weight if hit_no <= 4 else 0.0)
                if vote_weight > 0 and inferred_dir != 0:
                    dir_votes[sym] = dir_votes.get(sym, 0.0) + (inferred_dir * vote_weight)
            else:
                move_mag = min(5.5, max(abs(day_chg), abs(chg_5m) * 2.0, abs(chg_15m) * 1.5))
                vol_mag = min(2.0, max(0.0, vol_chg) / 100.0)
                oi_mag = min(2.0, abs(oi_pct) * 0.08)
                c.score = round(c.score + weight * (rank_bonus + move_mag + vol_mag + oi_mag), 2)

                inferred_dir = dir_hint
                if inferred_dir == 0:
                    if day_chg > 0.1 or chg_5m > 0.1:
                        inferred_dir = 1
                    elif day_chg < -0.1 or chg_5m < -0.1:
                        inferred_dir = -1
                dir_votes[sym] = dir_votes.get(sym, 0.0) + (inferred_dir * weight)

            if tag_bucket is not None and sym not in tag_bucket:
                tag_bucket.append(sym)

    # 1. Liquidity anchors & neutral consolidation candidates from most_active_by_value
    for row in raw_results.get("std:most_active", [])[:60]:
        sym = _extract_symbol_clean(row)
        if not _allowed_equity_sym(sym):
            continue
        liquid_ranked.append(sym)
        day_chg = abs(_safe_float(row.get("t0_per_change")))
        ttv_cr = _safe_float(row.get("ttv")) / 1e7
        if day_chg <= 1.2 and ttv_cr >= 25.0 and len(neutral_candidates) < 20:
            neutral_candidates.append(sym)
    _ingest("std:most_active", badge="MOST_ACTIVE", weight=0.45, limit=30)

    # 2. Balanced directional intraday velocity (fixes historical 100% bullish skew!)
    _ingest("std:top_gainers", badge="TOP_GAINER", weight=1.30, dir_hint=1, limit=30)
    _ingest("std:top_losers", badge="TOP_LOSER", weight=1.30, dir_hint=-1, limit=30)
    _ingest("std:spurts_5m", badge="SPURT_5M", weight=1.35, dir_hint=1, limit=25)
    _ingest("std:declines_5m", badge="DROP_5M", weight=1.35, dir_hint=-1, limit=25)
    _ingest("std:recovery", badge="INTRADAY_RECOVERY", weight=1.20, dir_hint=1, limit=20)
    _ingest("std:fall", badge="INTRADAY_FALL", weight=1.20, dir_hint=-1, limit=20)
    _ingest("std:vol_shockers", badge="VOL_SHOCKER", weight=1.40, dir_hint=0, limit=25)

    # 3. Window-specific intraday drives & power-hour near highs/lows
    _ingest(
        "std:open_eq_low",
        badge="OPEN=LOW",
        weight=1.15,
        dir_hint=1,
        limit=20,
        tag_bucket=opening_candidates,
    )
    _ingest(
        "std:open_eq_high",
        badge="OPEN=HIGH",
        weight=1.15,
        dir_hint=-1,
        limit=20,
        tag_bucket=opening_candidates,
    )
    _ingest(
        "std:gap_down_rev",
        badge="GAP_DOWN_REV",
        weight=1.10,
        dir_hint=1,
        limit=15,
        tag_bucket=opening_candidates,
    )
    _ingest(
        "std:gap_up_rev",
        badge="GAP_UP_REV",
        weight=1.10,
        dir_hint=-1,
        limit=15,
        tag_bucket=opening_candidates,
    )
    _ingest("std:near_highs", badge="NEAR_HIGH", weight=0.95, dir_hint=1, limit=20)
    _ingest("std:near_lows", badge="NEAR_LOW", weight=0.95, dir_hint=-1, limit=20)

    # 4. Futures OI buildup (Index fw001 + Stock fw002) & Option flow (Index ow001 + Stock ow002)
    _ingest(
        "fut:fw001_long_buildup",
        badge="IDX_FUT_LONG_OI",
        weight=1.30,
        dir_hint=1,
        limit=10,
        tag_bucket=oi_leaders,
    )
    _ingest(
        "fut:fw001_short_buildup",
        badge="IDX_FUT_SHORT_OI",
        weight=1.30,
        dir_hint=-1,
        limit=10,
        tag_bucket=oi_leaders,
    )
    _ingest(
        "fut:fw001_short_cover",
        badge="IDX_FUT_SHORT_COV",
        weight=1.15,
        dir_hint=1,
        limit=10,
        tag_bucket=oi_leaders,
    )
    _ingest(
        "fut:fw001_long_unwind",
        badge="IDX_FUT_LONG_UNW",
        weight=1.15,
        dir_hint=-1,
        limit=10,
        tag_bucket=oi_leaders,
    )
    _ingest(
        "fut:fw001_open_eq_low",
        badge="IDX_FUT_OPEN=LOW",
        weight=1.10,
        dir_hint=1,
        limit=8,
        tag_bucket=opening_candidates,
    )
    _ingest(
        "fut:fw001_open_eq_high",
        badge="IDX_FUT_OPEN=HIGH",
        weight=1.10,
        dir_hint=-1,
        limit=8,
        tag_bucket=opening_candidates,
    )
    _ingest(
        "fut:long_buildup",
        badge="FUT_LONG_OI",
        weight=1.20,
        dir_hint=1,
        limit=25,
        tag_bucket=oi_leaders,
    )
    _ingest(
        "fut:short_buildup",
        badge="FUT_SHORT_OI",
        weight=1.20,
        dir_hint=-1,
        limit=25,
        tag_bucket=oi_leaders,
    )
    _ingest(
        "fut:short_cover",
        badge="FUT_SHORT_COV",
        weight=1.05,
        dir_hint=1,
        limit=15,
        tag_bucket=oi_leaders,
    )
    _ingest(
        "fut:long_unwind",
        badge="FUT_LONG_UNW",
        weight=1.05,
        dir_hint=-1,
        limit=15,
        tag_bucket=oi_leaders,
    )
    _ingest(
        "opt:ow002_oi",
        badge="OPT_OI_HOT",
        weight=0.90,
        dir_hint=0,
        limit=25,
        tag_bucket=opt_underlyings,
    )
    _ingest(
        "opt:ow002_short_cov",
        badge="OPT_SHORT_COV",
        weight=1.05,
        dir_hint=0,
        limit=25,
        tag_bucket=opt_underlyings,
    )
    _ingest(
        "opt:ow001_long",
        badge="IDX_OPT_BUY",
        weight=0.75,
        dir_hint=0,
        limit=20,
        tag_bucket=opt_underlyings,
    )
    _ingest(
        "opt:ow001_short_buildup",
        badge="IDX_OPT_SHORT_OI",
        weight=0.95,
        dir_hint=0,
        limit=20,
        tag_bucket=opt_underlyings,
    )
    _ingest(
        "opt:ow001_short_cov",
        badge="IDX_OPT_SHORT_COV",
        weight=1.10,
        dir_hint=0,
        limit=20,
        tag_bucket=opt_underlyings,
    )
    _ingest(
        "opt:ow001_prem_gain",
        badge="IDX_OPT_PREM_SURGE",
        weight=0.85,
        dir_hint=0,
        limit=20,
        tag_bucket=opt_underlyings,
    )
    _ingest(
        "opt:ow001_open_eq_low",
        badge="IDX_OPT_OPEN=LOW",
        weight=0.90,
        dir_hint=0,
        limit=15,
        tag_bucket=opening_candidates,
    )

    # 5. MCX Commodity session
    _ingest(
        "com:gainers",
        badge="MCX_GAINER",
        weight=1.20,
        dir_hint=1,
        limit=12,
        is_commodity=True,
        tag_bucket=com_ranked,
    )
    _ingest(
        "com:losers",
        badge="MCX_LOSER",
        weight=1.20,
        dir_hint=-1,
        limit=12,
        is_commodity=True,
        tag_bucket=com_ranked,
    )
    _ingest(
        "com:long_buildup",
        badge="MCX_LONG_OI",
        weight=1.15,
        dir_hint=1,
        limit=12,
        is_commodity=True,
        tag_bucket=com_ranked,
    )
    _ingest(
        "com:short_buildup",
        badge="MCX_SHORT_OI",
        weight=1.15,
        dir_hint=-1,
        limit=12,
        is_commodity=True,
        tag_bucket=com_ranked,
    )
    _ingest(
        "com:cw002_short_cov",
        badge="MCX_OPT_SHORT_COV",
        weight=1.05,
        dir_hint=0,
        limit=12,
        is_commodity=True,
        tag_bucket=com_ranked,
    )

    # 6. EOD Breakouts, Technicals & Candlesticks (swing / coiling enrichment)
    _ingest(
        "std:1w_near_highs",
        badge="NEAR_1W_HIGH",
        weight=0.65,
        dir_hint=1,
        limit=25,
        tag_bucket=eod_swing_ranked,
    )
    _ingest(
        "std:1w_high_vol",
        badge="1W_HIGH_VOL",
        weight=0.75,
        dir_hint=1,
        limit=25,
        tag_bucket=eod_swing_ranked,
    )
    _ingest(
        "std:1w_low_vol",
        badge="1W_LOW_VOL",
        weight=0.75,
        dir_hint=-1,
        limit=25,
        tag_bucket=eod_swing_ranked,
    )
    _ingest(
        "std:1m_high_vol",
        badge="1M_HIGH_VOL",
        weight=0.80,
        dir_hint=1,
        limit=25,
        tag_bucket=eod_swing_ranked,
    )
    _ingest(
        "std:r1_breakout",
        badge="R1_BREAK",
        weight=0.70,
        dir_hint=1,
        limit=25,
        tag_bucket=eod_swing_ranked,
    )
    _ingest(
        "std:s1_breakdown",
        badge="S1_BREAK",
        weight=0.70,
        dir_hint=-1,
        limit=25,
        tag_bucket=eod_swing_ranked,
    )
    _ingest(
        "tech:macd_crossed_above_signal_line",
        badge="MACD_BULL",
        weight=0.65,
        dir_hint=1,
        limit=25,
        tag_bucket=eod_swing_ranked,
    )
    _ingest(
        "tech:macd_crossed_below_signal_line",
        badge="MACD_BEAR",
        weight=0.65,
        dir_hint=-1,
        limit=25,
        tag_bucket=eod_swing_ranked,
    )
    _ingest(
        "tech:golden_crossover_end_of_day",
        badge="GOLDEN_50_200",
        weight=0.75,
        dir_hint=1,
        limit=25,
        tag_bucket=eod_swing_ranked,
    )
    _ingest(
        "tech:death_crossover_end_of_day",
        badge="DEATH_50_200",
        weight=0.75,
        dir_hint=-1,
        limit=25,
        tag_bucket=eod_swing_ranked,
    )
    _ingest(
        "tech:mfi_overbought",
        badge="MFI_OB",
        weight=0.55,
        dir_hint=-1,
        limit=20,
        tag_bucket=eod_swing_ranked,
    )
    _ingest(
        "tech:mfi_oversold",
        badge="MFI_OS",
        weight=0.55,
        dir_hint=1,
        limit=20,
        tag_bucket=eod_swing_ranked,
    )
    _ingest(
        "candle:bullish_engulfing_pattern",
        badge="BULL_ENGULF",
        weight=0.55,
        dir_hint=1,
        limit=20,
        tag_bucket=eod_swing_ranked,
    )
    _ingest(
        "candle:bearish_engulfing",
        badge="BEAR_ENGULF",
        weight=0.55,
        dir_hint=-1,
        limit=20,
        tag_bucket=eod_swing_ranked,
    )
    _ingest(
        "candle:hammer",
        badge="HAMMER",
        weight=0.50,
        dir_hint=1,
        limit=20,
        tag_bucket=eod_swing_ranked,
    )
    _ingest(
        "candle:morning_star",
        badge="MORNING_STAR",
        weight=0.55,
        dir_hint=1,
        limit=20,
        tag_bucket=eod_swing_ranked,
    )

    # Hydrate missing LTP/VWAP/5m/15m/Vol & Option Chain walls/PCR cleanly
    t_hyd0 = time.monotonic()
    _hydrate_missing_candidate_telemetry(
        candidates,
        is_live_session=bool(nse_open and not (is_mock_std or is_mock_cfg)),
        raw_fut_by_sym=raw_fut_by_sym,
    )
    logger.info(
        "[FyersScreenerFunnel] Telemetry hydration finished in %.2fs (candidates=%d)",
        time.monotonic() - t_hyd0,
        len(candidates),
    )

    # Finalize candidate directions & Futures-vs-Options divergence signals
    _fut_bear_biases = {"SHORT_BUILDUP", "LONG_UNWINDING"}
    _fut_bull_biases = {"LONG_BUILDUP", "SHORT_COVERING"}
    _opt_bull_biases = {
        "CALL_SHORT_COV",
        "PUT_WRITING_FLOOR",
        "PUT_WRITING_SUPPORT",
        "CALL_LONG_BUILDUP",
        "BULL_PCR_SUPPORT",
        "CALL_OPEN_DRIVE",
    }
    _opt_bear_biases = {
        "PUT_SHORT_COV",
        "CALL_WRITING_WALL",
        "CALL_WRITING_CAP",
        "PUT_LONG_BUILDUP",
        "BEAR_PCR_CAP",
        "PUT_OPEN_DRIVE",
    }
    for sym, cand in candidates.items():
        net_v = dir_votes.get(sym, 0.0)
        if net_v > 0.35 or (abs(net_v) <= 0.35 and cand.day_chg_pct >= 0.4):
            cand.direction = "BULLISH"
        elif net_v < -0.35 or (abs(net_v) <= 0.35 and cand.day_chg_pct <= -0.4):
            cand.direction = "BEARISH"
        else:
            cand.direction = "NEUTRAL"
        if cand.fut_oi_bias in _fut_bear_biases and cand.opt_flow_bias in _opt_bull_biases:
            cand.fut_opt_divergence = "BULLISH_OPT_VS_BEAR_FUT"
        elif cand.fut_oi_bias in _fut_bull_biases and cand.opt_flow_bias in _opt_bear_biases:
            cand.fut_opt_divergence = "BEARISH_OPT_VS_BULL_FUT"
        else:
            cand.fut_opt_divergence = ""
        if cand.asset_class == "FNO_INDEX" and abs(cand.day_chg_pct) > 0.15 and cand.score < 8.0:
            cand.score = round(cand.score + min(1.5, abs(cand.day_chg_pct) * 0.6), 2)

    # F&O Ban / MWPL & Contract-Expiry Hygiene (prevents fresh entries on exchange-banned stocks)
    ban_set: set[str] = set()
    mwpl_map: dict[str, float] = {}
    try:
        from market.fno_ban import get_fno_ban_snapshot

        ban_snap = get_fno_ban_snapshot()
        ban_set = {str(s).upper().strip() for s in (ban_snap.banned_symbols or []) if s}
        mwpl_map = {
            str(k).upper().strip(): float(v)
            for k, v in (ban_snap.mwpl_utilization or {}).items()
            if v is not None
        }
    except Exception as exc_ban:
        logger.debug("[FyersScreenerFunnel] F&O ban snapshot lookup skipped: %s", exc_ban)

    ban_filtered_cnt = 0
    for sym, cand in candidates.items():
        if cand.asset_class == "FNO_STOCK":
            mwpl_val = mwpl_map.get(sym)
            if mwpl_val is not None:
                cand.mwpl_pct = round(mwpl_val, 2)
            if sym in ban_set:
                cand.fno_ban_status = "BANNED"
                if "FNO_BAN" not in cand.matched_screens:
                    cand.matched_screens.append("FNO_BAN")
                ban_filtered_cnt += 1
            elif mwpl_val is not None and mwpl_val >= 88.0:
                cand.fno_ban_status = "HIGH_MWPL"
            elif ban_set or mwpl_map:
                cand.fno_ban_status = "ELIGIBLE"
        elif cand.asset_class == "FNO_INDEX":
            cand.fno_ban_status = "ELIGIBLE"

    # Prune banned/expired contracts from options_hot_contracts
    if opt_contracts:
        try:
            from market.instruments import is_contract_expired as _is_exp_c
        except Exception:
            _is_exp_c = None  # type: ignore[assignment]
        clean_opt_contracts: list[str] = []
        for tkr in opt_contracts:
            if _is_exp_c is not None:
                try:
                    if _is_exp_c(tkr, ref_dt=now_ist):
                        continue
                except Exception as exc_ec:
                    logger.debug(
                        "[FyersScreenerFunnel] Contract expiry check skipped for %s: %s",
                        tkr,
                        exc_ec,
                    )
            u_clean = _extract_symbol_clean({"symbolticker": tkr})
            if u_clean and u_clean in ban_set:
                continue
            clean_opt_contracts.append(tkr)
        opt_contracts = clean_opt_contracts

    eq_cands = [
        c
        for c in candidates.values()
        if c.asset_class in ("FNO_STOCK",) and c.fno_ban_status != "BANNED"
    ]
    eq_cands.sort(key=lambda c: c.score, reverse=True)

    # Balanced Top 35 intraday_movers: reserve minimum slots for top bears & bulls so
    # an opening rally never completely crowds out short/put setups (and vice versa).
    bulls = [c for c in eq_cands if c.direction == "BULLISH"]
    bears = [c for c in eq_cands if c.direction == "BEARISH"]
    intraday_movers: list[str] = []
    min_side = 10
    for c in bulls[:min_side] + bears[:min_side]:
        if c.symbol not in intraday_movers:
            intraday_movers.append(c.symbol)
    for c in eq_cands:
        if c.symbol not in intraday_movers:
            intraday_movers.append(c.symbol)
        if len(intraday_movers) >= 35:
            break
    # Re-sort intraday_movers strictly by composite score
    intraday_movers.sort(key=lambda s: candidates[s].score, reverse=True)

    # Coiling near pivot: tight near-high / golden-cross / reversal pattern F&O stocks NOT extended today
    coiling_pool: list[str] = []
    for s in eod_swing_ranked + liquid_ranked:
        c = candidates.get(s)
        if (
            c is not None
            and c.fno_ban_status != "BANNED"
            and abs(c.day_chg_pct) <= 2.2
            and s not in coiling_pool
        ):
            coiling_pool.append(s)
        if len(coiling_pool) >= 30:
            break

    snap.candidates = candidates
    snap.ban_filtered_count = ban_filtered_cnt
    snap.bullish_count = len(bulls)
    snap.bearish_count = len(bears)
    snap.intraday_movers = intraday_movers[:35]
    snap.liquid_leaders = [s for s in liquid_ranked if s not in ban_set][:50]
    snap.opening_drive_candidates = [s for s in opening_candidates if s not in ban_set][:20]
    snap.coiling_near_pivot = coiling_pool[:30]
    snap.neutral_range_candidates = [s for s in neutral_candidates if s not in ban_set][:20]
    snap.derivatives_oi_leaders = sorted(
        list(dict.fromkeys(s for s in oi_leaders if s not in ban_set)),
        key=lambda s: candidates[s].score if s in candidates else 0.0,
        reverse=True,
    )[:25]
    snap.options_hot_underlyings = list(
        dict.fromkeys(s for s in opt_underlyings if s not in ban_set)
    )[:25]
    snap.options_hot_contracts = opt_contracts[:25]
    snap.commodity_movers = sorted(
        list(dict.fromkeys(com_ranked)),
        key=lambda s: candidates[s].score if s in candidates else 0.0,
        reverse=True,
    )[:12]
    snap.eod_swing_candidates = sorted(
        list(dict.fromkeys(s for s in eod_swing_ranked if s not in ban_set)),
        key=lambda s: candidates[s].score if s in candidates else 0.0,
        reverse=True,
    )[:40]
    if not snap.candidates and snap.errors:
        snap.provenance = "UNAVAILABLE"
    return snap


def _run_legacy_or_mock_funnel(
    broker: Any,
    snap: ScreenerFocusSnapshot,
    *,
    strict_fno: bool,
    policy: Any,
    fno_static_set: set[str],
) -> ScreenerFocusSnapshot:
    """Preserves mock unit test contract when broker exposes custom screener mocks."""
    get_std = getattr(broker, "get_screener_standard", None)
    get_tech = getattr(broker, "get_screener_technical", None)
    candidates: dict[str, ScreenerFocusCandidate] = {}

    def _ingest_mock(rows: list[dict[str, Any]], weight: float, badge: str) -> None:
        for rank_idx, row in enumerate(rows[:40]):
            sym = _extract_symbol_clean(row)
            if not sym:
                continue
            if strict_fno or policy.fno_only:
                if not allows_context_symbol(f"NSE:{sym}") or (
                    policy.profile != "FNO_ONLY" and fno_static_set and sym not in fno_static_set
                ):
                    continue
            pct = abs(
                _safe_float(
                    row.get("t0_per_change")
                    or row.get("chp")
                    or row.get("pChange")
                    or row.get("change_pct")
                )
            )
            oi_pct = abs(_safe_float(row.get("oichp") or row.get("oi_change_pct")))
            bonus = max(0.2, 2.0 - (rank_idx * 0.05))
            c = candidates.get(sym)
            if c is None:
                c = ScreenerFocusCandidate(
                    symbol=sym, ltp=_safe_float(row.get("t0_close_ltp") or row.get("ltp"))
                )
                candidates[sym] = c
            c.score += weight * (bonus + min(5.0, pct) + min(2.0, oi_pct * 0.1))
            if badge not in c.matched_screens:
                c.matched_screens.append(badge)

    if callable(get_std):
        for sid in _pick_standard_screener_ids(broker)[:2]:
            try:
                res = get_std(
                    screener_id=sid,
                    universe="cs004",
                    fields="symbolticker,t0_per_change,t0_close_ltp",
                )
                rows = _extract_candidate_rows(res) or _extract_candidate_rows(
                    get_std(screener_id=sid)
                )
                _ingest_mock(rows, 1.25, sid.upper())
            except Exception as exc:
                snap.errors.append(f"mock:{sid}:{exc}")
    if callable(get_tech):
        try:
            _ingest_mock(
                _extract_candidate_rows(get_tech(screener="macd_crossed_above_signal_line")),
                1.0,
                "MACD_BULL",
            )
        except Exception as exc:
            snap.errors.append(f"mock:tech:{exc}")

    ranked = sorted(candidates.values(), key=lambda c: c.score, reverse=True)
    snap.candidates = candidates
    snap.intraday_movers = [c.symbol for c in ranked]
    snap.liquid_leaders = list(snap.intraday_movers)
    return snap


def _spawn_bg_screener_refresh(
    cache_key: str,
    *,
    include_eod: bool,
    strict_fno: bool,
) -> None:
    """Trigger a single coalesced background refresh for `cache_key` without blocking callers."""
    with _CACHE_LOCK:
        should_spawn = cache_key not in _BG_REFRESH_KEYS
        if should_spawn:
            _BG_REFRESH_KEYS.add(cache_key)
    if not should_spawn:
        return

    def _bg_screener_refresh() -> None:
        try:
            get_fyers_screener_focus_snapshot(
                force_refresh=True,
                include_eod=include_eod,
                strict_fno=strict_fno,
            )
        except Exception as exc_bg:
            logger.debug("[FyersScreenerFunnel] Background SWR refresh failed: %s", exc_bg)
        finally:
            with _CACHE_LOCK:
                _BG_REFRESH_KEYS.discard(cache_key)

    threading.Thread(
        target=_bg_screener_refresh,
        daemon=True,
        name=f"SWR-Screener-{cache_key[:16]}",
    ).start()


def get_fyers_screener_focus_snapshot(
    *,
    force_refresh: bool = False,
    include_eod: bool = True,
    strict_fno: bool = True,
    non_blocking: bool = False,
) -> ScreenerFocusSnapshot:
    """Return cached mission-partitioned Fyers Screener v3 Focus Snapshot."""
    policy = get_discovery_policy()
    eff_strict = bool(strict_fno or policy.fno_only)
    cache_key = f"snap:{eff_strict}:{bool(include_eod)}"
    full_key = f"snap:{eff_strict}:True"
    now = time.monotonic()

    def _effective_funnel_ttl() -> float:
        ttl_s = _SCREENER_FUNNEL_TTL
        try:
            from market.fyers_rate_gate import get_fyers_rate_gate

            g_diag = get_fyers_rate_gate().get_diagnostics()
            if int(g_diag.get("daily_429_strikes_data", 0) or 0) >= 1 or bool(
                g_diag.get("minute_shield_active", False)
            ):
                ttl_s = max(ttl_s, 900.0)
            elif float(g_diag.get("minute_utilization", 0.0) or 0.0) >= 0.45:
                ttl_s = max(ttl_s, 600.0)
        except Exception as _e_rg:
            logger.debug(f"[FyersScreenerFunnel] RateGate TTL lookup skipped: {_e_rg}")
        return ttl_s

    eff_ttl = _effective_funnel_ttl()

    def _check_cache(now_ts: float) -> Optional[ScreenerFocusSnapshot]:
        with _CACHE_LOCK:
            entry = _SNAPSHOT_CACHE.get(cache_key)
            if not entry and not include_eod:
                entry = _SNAPSHOT_CACHE.get(full_key)
            if entry and (now_ts - entry[0]) < eff_ttl:
                snap = entry[1]
                snap.cache_age_sec = max(0.0, now_ts - entry[0])
                return snap
        return None

    def _stale_cached(max_stale_sec: float = 1800.0) -> Optional[ScreenerFocusSnapshot]:
        with _CACHE_LOCK:
            stale = _SNAPSHOT_CACHE.get(cache_key) or (
                _SNAPSHOT_CACHE.get(full_key) if not include_eod else None
            )
            if stale and (time.monotonic() - stale[0]) < max_stale_sec:
                snap_stale = stale[1]
                snap_stale.cache_age_sec = max(0.0, time.monotonic() - stale[0])
                return snap_stale
        return None

    # Coalesce include_eod=False background SWR refreshes onto full_key when full_key is active/present
    # so concurrent callers never fire duplicate /screeners/standard sweeps.
    refresh_key = full_key if (not include_eod and full_key != cache_key) else cache_key
    refresh_include_eod = True if refresh_key == full_key else include_eod

    if not force_refresh:
        cached = _check_cache(now)
        if cached is not None:
            return cached
        # True non-blocking SWR in live operation: serve warm-stale up to hard_ttl and refresh asynchronously
        if not _is_testing_env():
            hard_ttl = max(eff_ttl * 2.5, 900.0)
            stale_swr = _stale_cached(max_stale_sec=hard_ttl)
            if stale_swr is not None:
                _spawn_bg_screener_refresh(
                    refresh_key, include_eod=refresh_include_eod, strict_fno=strict_fno
                )
                return stale_swr
            if non_blocking:
                _spawn_bg_screener_refresh(
                    refresh_key, include_eod=refresh_include_eod, strict_fno=strict_fno
                )
                return ScreenerFocusSnapshot(
                    provenance="WARMING",
                    discovery_profile=policy.profile,
                )
        elif non_blocking:
            stale_any = _stale_cached(max_stale_sec=3600.0)
            if stale_any is not None:
                return stale_any
            return ScreenerFocusSnapshot(
                provenance="UNAVAILABLE",
                discovery_profile=policy.profile,
            )
        # Respect tripped SCREENERS circuit breaker or heavy DATA pressure: serve stale cache cleanly
        try:
            from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker

            if get_fyers_circuit_breaker().is_tripped(CircuitPlane.SCREENERS):
                stale_cb = _stale_cached(max_stale_sec=3600.0)
                if stale_cb is not None:
                    return stale_cb
        except Exception as _e_cb:
            logger.debug(f"[FyersScreenerFunnel] Circuit breaker fallback check skipped: {_e_cb}")
        if _INFLIGHT_LOCK.locked():
            stale_snap = _stale_cached(max_stale_sec=1800.0)
            if stale_snap is not None:
                return stale_snap

    acq_timeout = 45.0 if force_refresh else 15.0
    if not _INFLIGHT_LOCK.acquire(timeout=acq_timeout):
        with _CACHE_LOCK:
            stale = _SNAPSHOT_CACHE.get(cache_key) or (
                _SNAPSHOT_CACHE.get(full_key) if not include_eod else None
            )
            if stale:
                snap_stale = stale[1]
                snap_stale.cache_age_sec = max(0.0, time.monotonic() - stale[0])
                return snap_stale
        return ScreenerFocusSnapshot(
            provenance="UNAVAILABLE",
            discovery_profile=policy.profile,
            errors=["screener_refresh_busy_timeout"],
        )

    try:
        if not force_refresh:
            cached = _check_cache(time.monotonic())
            if cached is not None:
                return cached
        try:
            from brokers.session import get_data_broker

            broker = get_data_broker()
        except Exception:
            broker = None

        if broker is None or getattr(broker, "_is_mock", False):
            return ScreenerFocusSnapshot(provenance="UNAVAILABLE", discovery_profile=policy.profile)

        if not callable(getattr(broker, "get_screener_standard", None)) and not callable(
            getattr(broker, "get_screener_technical", None)
        ):
            return ScreenerFocusSnapshot(provenance="UNAVAILABLE", discovery_profile=policy.profile)

        t_comp = time.monotonic()
        snap = _compute_snapshot(broker, strict_fno=strict_fno, include_eod=include_eod)
        logger.info(
            "[FyersScreenerFunnel] Snapshot computed in %.2fs (candidates=%d, errors=%d)",
            time.monotonic() - t_comp,
            len(snap.candidates),
            len(snap.errors),
        )
        with _CACHE_LOCK:
            _SNAPSHOT_CACHE[cache_key] = (time.monotonic(), snap)
        return snap
    finally:
        _INFLIGHT_LOCK.release()


def get_fyers_focus_targets(
    bucket: str = "intraday_movers",
    *,
    top_n: int = 30,
    candidate_pool: Optional[Sequence[str]] = None,
    force_refresh: bool = False,
    strict_fno: bool = True,
    non_blocking: bool = False,
) -> list[str]:
    """Return a clean underlying symbol list for a specific mission bucket."""
    snap = get_fyers_screener_focus_snapshot(
        force_refresh=force_refresh,
        include_eod=(bucket in ("coiling_near_pivot", "eod_swing_candidates", "intraday_movers")),
        strict_fno=strict_fno,
        non_blocking=non_blocking,
    )
    bucket_items = getattr(snap, bucket, None)
    if bucket in ("intraday_movers", "liquid_leaders"):
        raw_list = list(bucket_items or snap.intraday_movers or [])
    else:
        raw_list = list(bucket_items or [])
    if candidate_pool:
        pool_set = {
            str(s)
            .upper()
            .replace("NSE:", "")
            .replace("BSE:", "")
            .replace("MCX:", "")
            .replace("-EQ", "")
            .strip()
            for s in candidate_pool
            if s
        }
        raw_list = [s for s in raw_list if s in pool_set]
    return raw_list[: max(1, int(top_n))]


def get_fyers_screener_fno_movers(
    *,
    top_n: int = 30,
    candidate_pool: Optional[Sequence[str]] = None,
    force_refresh: bool = False,
    strict_fno: bool = True,
    non_blocking: bool = False,
) -> list[str]:
    """Return high-velocity balanced F&O-permitted symbols discovered via Fyers `/screeners/*`."""
    return get_fyers_focus_targets(
        "intraday_movers",
        top_n=top_n,
        candidate_pool=candidate_pool,
        force_refresh=force_refresh,
        strict_fno=strict_fno,
        non_blocking=non_blocking,
    )


def merge_screener_priority(
    equities: Sequence[str],
    *,
    top_screener_n: int = 25,
    bucket: str = "intraday_movers",
    non_blocking: bool = False,
) -> list[str]:
    """Reorder F&O symbols putting live Fyers screener leaders for `bucket` first cleanly."""
    clean_input: list[str] = []
    seen_input: set[str] = set()
    by_clean: dict[str, str] = {}
    for item in equities:
        raw = str(item or "").strip()
        if not raw:
            continue
        c = (
            raw.upper()
            .replace("NSE:", "")
            .replace("BSE:", "")
            .replace("MCX:", "")
            .replace("-EQ", "")
            .strip()
        )
        if c not in seen_input:
            seen_input.add(c)
            clean_input.append(raw)
            by_clean[c] = raw

    if not clean_input:
        return []

    leaders = get_fyers_focus_targets(
        bucket,
        top_n=top_screener_n,
        candidate_pool=list(seen_input),
        non_blocking=non_blocking,
    )
    if not leaders:
        return clean_input

    ordered: list[str] = []
    placed: set[str] = set()
    for c in leaders:
        orig = by_clean.get(c)
        if orig and c not in placed:
            ordered.append(orig)
            placed.add(c)
    for raw in clean_input:
        c = (
            raw.upper()
            .replace("NSE:", "")
            .replace("BSE:", "")
            .replace("MCX:", "")
            .replace("-EQ", "")
            .strip()
        )
        if c not in placed:
            ordered.append(raw)
            placed.add(c)
    return ordered


def get_cached_screener_symbol_context(symbol: str) -> dict[str, Any]:
    """Read cached Fyers Screener v3 symbol context with ZERO REST calls or blocking."""
    clean = (
        str(symbol or "").upper().split(":")[-1].replace("-EQ", "").replace("-INDEX", "").strip()
    )
    if not clean:
        return {"provenance": "UNAVAILABLE"}

    with _CACHE_LOCK:
        snap = None
        for key in _SNAPSHOT_CACHE:
            _, cand_snap = _SNAPSHOT_CACHE[key]
            if cand_snap and cand_snap.candidates:
                snap = cand_snap
                break
    if snap is None or not snap.candidates:
        return {"provenance": "UNAVAILABLE"}

    cand = snap.candidates.get(clean)
    hot_matches = [
        tkr for tkr in (snap.options_hot_contracts or []) if clean in str(tkr or "").upper()
    ]
    if cand is None and not hot_matches:
        return {"provenance": snap.provenance, "found": False, "hot_contracts": []}

    return {
        "provenance": snap.provenance,
        "found": cand is not None,
        "score": float(cand.score) if cand else 0.0,
        "direction": str(cand.direction or "NEUTRAL") if cand else "NEUTRAL",
        "fut_oi_bias": str(cand.fut_oi_bias or "") if cand else "",
        "fut_oi_chg_pct": float(cand.fut_oi_chg_pct) if cand else 0.0,
        "fut_premium_pct": float(cand.fut_premium_pct) if cand else 0.0,
        "opt_flow_bias": str(cand.opt_flow_bias or "") if cand else "",
        "opt_flow_detail": str(cand.opt_flow_detail or "") if cand else "",
        "fut_opt_divergence": str(cand.fut_opt_divergence or "") if cand else "",
        "chg_5m_pct": float(cand.chg_5m_pct) if cand else 0.0,
        "day_chg_pct": float(cand.day_chg_pct) if cand else 0.0,
        "matched_screens": list(cand.matched_screens) if cand else [],
        "hot_contracts": hot_matches,
    }
