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
from typing import Any

import pandas as pd

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from config.encoding import fix_windows_console  # noqa: E402
from engine.historical_warehouse import historical_warehouse  # noqa: E402

logger = logging.getLogger("chanakya.scripts.backfill_expired_option_tape")

UNDERLYING_FYERS_MAP: dict[str, tuple[str, str]] = {
    "NIFTY": ("NSE:NIFTY50-INDEX", "NFO"),
    "BANKNIFTY": ("NSE:NIFTYBANK-INDEX", "NFO"),
    "SENSEX": ("BSE:SENSEX-INDEX", "BFO"),
    "MIDCPNIFTY": ("NSE:MIDCPNIFTY-INDEX", "NFO"),
    "FINNIFTY": ("NSE:FINNIFTY-INDEX", "NFO"),
}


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
) -> dict[str, Any]:
    """Fetch & persist authentic expired 5m ATM CE/PE option bars per underlying."""
    from brokers.session import get_data_broker

    brk = broker or get_data_broker()
    wh = warehouse or historical_warehouse
    targets = [str(s).upper().strip() for s in (symbols or ["NIFTY", "BANKNIFTY", "SENSEX"])]
    summary: dict[str, Any] = {
        "status": "OK",
        "broker": type(brk).__name__ if brk is not None else "NONE",
        "symbols": {},
        "total_contracts_saved": 0,
        "total_bars_saved": 0,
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
            "contracts": [],
        }
        fyers_und, exch = UNDERLYING_FYERS_MAP.get(und, (f"NSE:{und}", "NFO"))
        spot_df = wh.load_bars(und, interval="5m")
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
            if (
                spot_df is not None
                and not spot_df.empty
                and isinstance(spot_df.index, pd.DatetimeIndex)
            ):
                sub_s = spot_df.loc[spot_df.index.date <= exp_dt.date()]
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
                    df_opt = pd.DataFrame(rows)
                    clean_contract_key = c_sym.split(":", 1)[-1].upper()
                    n_saved = wh.save_bars(
                        clean_contract_key,
                        interval="5m",
                        df=df_opt,
                        provider="fyers_expired",
                    )
                    if n_saved > 0:
                        sym_rep["contracts_fetched"] += 1
                        sym_rep["bars_saved"] += int(n_saved)
                        sym_rep["contracts"].append(clean_contract_key)
                        summary["total_contracts_saved"] += 1
                        summary["total_bars_saved"] += int(n_saved)

        sym_rep["status"] = "AVAILABLE" if sym_rep["bars_saved"] > 0 else "NO_BARS"
        summary["symbols"][und] = sym_rep

    return summary


def main() -> int:
    fix_windows_console()
    parser = argparse.ArgumentParser(
        description="Backfill expired 5m option bars from Fyers Prime."
    )
    parser.add_argument("--symbols", nargs="+", default=["NIFTY", "BANKNIFTY", "SENSEX"])
    parser.add_argument("--max-expiries", type=int, default=3)
    parser.add_argument("--strikes", type=int, default=2)
    args = parser.parse_args()

    res = backfill_expired_option_tape(
        symbols=args.symbols,
        max_expiries=args.max_expiries,
        strikes_per_expiry=args.strikes,
    )
    print(res)
    return 0 if res.get("status") == "OK" else 1


if __name__ == "__main__":
    raise SystemExit(main())
