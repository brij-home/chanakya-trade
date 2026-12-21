"""
scripts/backfill_expired_option_tape.py
─────────────────────────────────────────
Offline Fyers Prime Expired Option Tape Backfiller.

Fetches real expired 5m CE/PE option bars (with OI + candle Greeks where available)
across recent expired expiries for NIFTY, BANKNIFTY, SENSEX, and MIDCPNIFTY and persists
them in the append-only HistoricalWarehouse (`interval='5m'`).

Reuses canonical rate limits (`FyersRateGate`), circuit breaker checks, and spot
archives — never fabricates synthetic bars or overrides unavailable feeds.

Usage:
  python scripts/backfill_expired_option_tape.py
  python scripts/backfill_expired_option_tape.py --symbols NIFTY SENSEX --max-expiries 4
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timedelta
import logging
from pathlib import Path
import re
import sys
import time
from typing import Any

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from config.encoding import fix_windows_console  # noqa: E402
from engine.historical_warehouse import historical_warehouse  # noqa: E402

fix_windows_console()

logger = logging.getLogger("chanakya.scripts.backfill_expired_option_tape")

UNDERLYING_FYERS_MAP: dict[str, tuple[str, str]] = {
    "NIFTY": ("NSE:NIFTY50-INDEX", "NFO"),
    "BANKNIFTY": ("NSE:NIFTYBANK-INDEX", "NFO"),
    "SENSEX": ("BSE:SENSEX-INDEX", "BFO"),
    "MIDCPNIFTY": ("NSE:MIDCPNIFTY-INDEX", "NFO"),
    "FINNIFTY": ("NSE:FINNIFTY-INDEX", "NFO"),
}

# Top 20 liquid NSE Stock F&O option underlyings verified from udiff_fo turnover/volume.
TOP_STOCK_FNO_UNDERLYINGS: tuple[str, ...] = (
    "HDFCBANK",
    "RELIANCE",
    "TCS",
    "INFY",
    "SBIN",
    "ICICIBANK",
    "BSE",
    "BHARTIARTL",
    "LT",
    "AXISBANK",
    "INDIGO",
    "TRENT",
    "MCX",
    "HAL",
    "M&M",
    "MARUTI",
    "DIXON",
    "HCLTECH",
    "ITC",
    "BAJAJ-AUTO",
)


def _resolve_fyers_underlying(und: str) -> tuple[str, str]:
    clean = str(und).upper().strip()
    if clean in UNDERLYING_FYERS_MAP:
        return UNDERLYING_FYERS_MAP[clean]
    if ":" in clean:
        exch = "BFO" if clean.startswith("BSE:") else "NFO"
        return clean, exch
    eq_sym = clean if clean.endswith("-EQ") else f"{clean}-EQ"
    return f"NSE:{eq_sym}", "NFO"


def _normalize_expired_opt_df(rows: list[dict[str, Any]]) -> pd.DataFrame:
    """Normalize Fyers expired F&O history rows to canonical lake/warehouse columns (null-honest)."""
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    rename_map = {
        "date": "ts",
        "open_interest": "oi",
        "implied_volatility": "iv",
    }
    for src, dst in rename_map.items():
        if src in df.columns and dst not in df.columns:
            df = df.rename(columns={src: dst})
    if "ts" in df.columns:
        df["ts"] = pd.to_datetime(df["ts"], utc=True, errors="coerce")
        df = df.dropna(subset=["ts"]).set_index("ts")
    return df


def _extract_option_contracts(raw_res: Any) -> list[str]:
    if isinstance(raw_res, list):
        return [str(x) for x in raw_res if x]
    if not isinstance(raw_res, dict):
        return []
    blk = raw_res.get("contracts")
    if blk is None and isinstance(raw_res.get("data"), dict):
        blk = raw_res["data"].get("contracts")
    if isinstance(blk, dict):
        opts = blk.get("options") or []
    elif isinstance(blk, list):
        opts = blk
    else:
        opts = []
    out: list[str] = []
    for item in opts:
        s = item.get("symbol") or item.get("fySymbol") if isinstance(item, dict) else item
        if s:
            out.append(str(s))
    return out


def _parse_strike_side(contract_sym: str) -> tuple[float, str] | None:
    m = re.search(r"(\d+(?:\.\d+)?)\s*(CE|PE)$", contract_sym.strip().upper())
    if not m:
        return None
    try:
        return float(m.group(1)), m.group(2)
    except ValueError:
        return None


def backfill_expired_option_tape(
    symbols: list[str] | None = None,
    *,
    max_expiries: int = 3,
    strikes_per_expiry: int = 2,
    lookback_days_per_expiry: int = 10,
    broker: Any = None,
    warehouse: Any = None,
    lake: Any = None,
    write_to_lake: bool = False,
    pacing_ms: int = 0,
    skip_existing: bool = False,
) -> dict[str, Any]:
    """Fetch & persist authentic expired 5m ATM CE/PE option bars per underlying."""
    from brokers.session import get_data_broker

    brk = broker or get_data_broker()
    wh = warehouse or historical_warehouse
    active_lake = lake
    if write_to_lake and active_lake is None:
        from storage.market_lake import get_market_lake

        active_lake = get_market_lake()
    sleep_sec = max(0.0, float(pacing_ms) / 1000.0)
    targets = [str(s).upper().strip() for s in (symbols or ["NIFTY", "BANKNIFTY", "SENSEX"])]
    existing_keys: set[tuple[str, str, str]] = set()
    if skip_existing and write_to_lake and active_lake is not None:
        try:
            con = active_lake._open_duckdb()
            try:
                gp = (
                    (
                        active_lake.base_dir
                        / "fno_history"
                        / "exchange=*"
                        / "instrument=OPT"
                        / "year=*"
                        / "month=*"
                        / "*.parquet"
                    )
                    .as_posix()
                    .replace("'", "''")
                )
                rows_ex = con.execute(
                    f"SELECT DISTINCT upper(underlying), substr(expiry_date, 1, 10), upper(symbol) "
                    f"FROM read_parquet('{gp}', union_by_name=true) "
                    f"WHERE symbol IS NOT NULL AND expiry_date IS NOT NULL"
                ).fetchall()
                existing_keys = {(str(r[0]), str(r[1]), str(r[2])) for r in rows_ex}
            finally:
                con.close()
        except Exception as exc_ex:
            logger.debug("[backfill] Existing lake contract check skipped: %s", exc_ex)
    summary: dict[str, Any] = {
        "status": "OK",
        "broker": type(brk).__name__ if brk is not None else "NONE",
        "symbols": {},
        "total_contracts_saved": 0,
        "total_contracts_skipped": 0,
        "total_bars_saved": 0,
        "lake_rows_saved": 0,
    }
    if brk is None or not callable(getattr(brk, "get_expired_fno_history", None)):
        summary["status"] = "UNAVAILABLE"
        summary["reason"] = "Expired F&O adapter unavailable on active data broker"
        return summary
    if callable(getattr(brk, "is_authenticated", None)) and not brk.is_authenticated():
        summary["status"] = "UNAVAILABLE"
        summary["reason"] = "Broker session not authenticated"
        return summary

    for und in targets:
        sym_rep: dict[str, Any] = {
            "expiries_checked": 0,
            "contracts_fetched": 0,
            "bars_saved": 0,
            "lake_rows_saved": 0,
            "contracts": [],
        }
        fyers_und, exch = _resolve_fyers_underlying(und)
        spot_df = wh.load_bars(und, interval="5m")
        if (spot_df is None or spot_df.empty) and active_lake is not None:
            try:
                spot_exch = "BSE" if exch == "BFO" else "NSE"
                spot_inst = "INDEX" if und in UNDERLYING_FYERS_MAP else "EQ"
                spot_df = active_lake.query_bars(
                    symbol=und, exchange=spot_exch, instrument=spot_inst, interval="day"
                )
            except Exception as exc_sp:
                logger.debug("[backfill] Spot lake lookup skipped for %s: %s", und, exc_sp)
                spot_df = None
        expiries = (
            brk.get_expired_expiries(fyers_und)
            if callable(getattr(brk, "get_expired_expiries", None))
            else []
        )
        if not expiries:
            summary["symbols"][und] = {**sym_rep, "status": "NO_EXPIRIES"}
            continue

        picked_exps = sorted(expiries)[-max_expiries:]
        for exp_str in picked_exps:
            sym_rep["expiries_checked"] += 1
            try:
                exp_dt = datetime.strptime(exp_str[:10], "%Y-%m-%d")
            except ValueError:
                continue

            # Resolve spot around this expiry to select true near-ATM strikes
            ref_spot = 0.0
            if spot_df is not None and not spot_df.empty:
                spot_norm = spot_df
                if not isinstance(spot_norm.index, pd.DatetimeIndex) and "ts" in spot_norm.columns:
                    spot_norm = spot_norm.copy()
                    spot_norm["ts"] = pd.to_datetime(spot_norm["ts"], errors="coerce")
                    spot_norm = spot_norm.dropna(subset=["ts"]).set_index("ts")
                if isinstance(spot_norm.index, pd.DatetimeIndex):
                    sub_s = spot_norm.loc[spot_norm.index.date <= exp_dt.date()]
                    if not sub_s.empty:
                        ref_spot = float(sub_s["close"].iloc[-1])

            raw_contracts = brk.get_expired_fno_contracts(fyers_und, exp_str[:10])
            opt_contracts = _extract_option_contracts(raw_contracts)
            by_strike: dict[float, dict[str, str]] = defaultdict(dict)
            for c_sym in opt_contracts:
                parsed = _parse_strike_side(c_sym)
                if parsed:
                    k_val, side = parsed
                    by_strike[k_val][side] = c_sym

            paired_strikes = [k for k, pair in by_strike.items() if "CE" in pair and "PE" in pair]
            if not paired_strikes:
                continue
            if ref_spot > 0:
                chosen_k = sorted(paired_strikes, key=lambda k: abs(k - ref_spot))[
                    :strikes_per_expiry
                ]
            else:
                mid = len(paired_strikes) // 2
                chosen_k = sorted(paired_strikes)[max(0, mid - 1) : mid + 1]

            from_dt = exp_dt - timedelta(days=lookback_days_per_expiry)
            to_dt = min(datetime.now(), exp_dt + timedelta(hours=16))
            for k in chosen_k:
                for side in ("CE", "PE"):
                    c_sym = by_strike[k][side]
                    clean_contract_key = c_sym.split(":", 1)[-1].upper()
                    if (und, exp_str[:10], clean_contract_key) in existing_keys:
                        sym_rep["contracts_skipped"] = sym_rep.get("contracts_skipped", 0) + 1
                        summary["total_contracts_skipped"] += 1
                        continue
                    if sleep_sec > 0:
                        time.sleep(sleep_sec)
                    rows = brk.get_expired_fno_history(
                        c_sym,
                        exchange=exch,
                        interval="5minute",
                        from_date=from_dt,
                        to_date=to_dt,
                        include_oi=True,
                        include_greeks=True,
                    )
                    if not rows:
                        continue
                    n_saved = 0
                    if write_to_lake and active_lake is not None:
                        df_lake = _normalize_expired_opt_df(rows)
                        if not df_lake.empty:
                            n_lake = int(
                                active_lake.upsert_expired_fno_history(
                                    df_lake,
                                    symbol=clean_contract_key,
                                    underlying=und,
                                    expiry_date=exp_str[:10],
                                    strike=float(k),
                                    option_type=side,
                                    exchange=exch,
                                    instrument="OPT",
                                    interval="5m",
                                    provider="fyers_expired",
                                )
                            )
                            sym_rep["lake_rows_saved"] += n_lake
                            summary["lake_rows_saved"] += n_lake
                            n_saved = n_lake
                    else:
                        df_opt = pd.DataFrame(rows)
                        n_saved = int(
                            wh.save_bars(
                                clean_contract_key,
                                interval="5m",
                                df=df_opt,
                                provider="fyers_expired",
                            )
                        )
                    if n_saved > 0:
                        sym_rep["contracts_fetched"] += 1
                        sym_rep["bars_saved"] += int(n_saved)
                        sym_rep["contracts"].append(clean_contract_key)
                        summary["total_contracts_saved"] += 1
                        summary["total_bars_saved"] += int(n_saved)

        sym_rep["status"] = (
            "AVAILABLE"
            if (sym_rep["bars_saved"] > 0 or sym_rep.get("contracts_skipped", 0) > 0)
            else "NO_BARS"
        )
        summary["symbols"][und] = sym_rep
        logger.info(
            "[backfill] %s: fetched=%d skipped=%d bars=%d",
            und,
            sym_rep["contracts_fetched"],
            sym_rep.get("contracts_skipped", 0),
            sym_rep["bars_saved"],
        )

    return summary


def main() -> int:
    fix_windows_console()
    parser = argparse.ArgumentParser(
        description="Backfill expired 5m option bars from Fyers Prime."
    )
    parser.add_argument("--symbols", nargs="+", default=None)
    parser.add_argument(
        "--preset",
        choices=("indices", "top-stock-fno"),
        default=None,
        help="Optional symbol preset (overrides default indices when --symbols omitted).",
    )
    parser.add_argument("--max-expiries", type=int, default=3)
    parser.add_argument("--strikes", type=int, default=2)
    parser.add_argument("--lookback-days", type=int, default=10)
    parser.add_argument(
        "--write-lake",
        action="store_true",
        default=False,
        help="Persist directly to canonical DuckDBMarketLake fno_history Parquet.",
    )
    parser.add_argument(
        "--pacing-ms",
        type=int,
        default=150,
        help="Polite delay between historical requests to preserve live Fyers Prime headroom.",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        default=False,
        help="Skip (underlying, expiry, contract) tuples already present in lake fno_history.",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )

    if args.symbols:
        picked = list(args.symbols)
    elif args.preset == "top-stock-fno":
        picked = list(TOP_STOCK_FNO_UNDERLYINGS)
    else:
        picked = ["NIFTY", "BANKNIFTY", "SENSEX"]

    res = backfill_expired_option_tape(
        symbols=picked,
        max_expiries=args.max_expiries,
        strikes_per_expiry=args.strikes,
        lookback_days_per_expiry=args.lookback_days,
        write_to_lake=bool(args.write_lake),
        pacing_ms=args.pacing_ms,
        skip_existing=bool(args.skip_existing),
    )
    print(res)
    return 0 if res.get("status") == "OK" else 1


if __name__ == "__main__":
    raise SystemExit(main())
