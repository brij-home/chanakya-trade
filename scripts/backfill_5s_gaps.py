"""CLI wrapper for off-market Fyers Prime 5S seconds-candle gap-filler.

Usage:
  .venv\\Scripts\\python.exe -u scripts/backfill_5s_gaps.py --date 2026-12-24 --start 09:15 --end 13:08
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.constants import IST  # noqa: E402
from config.encoding import fix_windows_console  # noqa: E402
from engine.fyers_5s_gap_filler import backfill_5s_gap_window, rollup_5s_to_intraday  # noqa: E402


def main() -> int:
    fix_windows_console()
    parser = argparse.ArgumentParser(
        description="Backfill missed intraday windows with Fyers Prime 5S candles."
    )
    parser.add_argument("--date", required=True, help="Trading date YYYY-MM-DD (IST)")
    parser.add_argument("--start", default="09:15", help="Gap start HH:MM (IST)")
    parser.add_argument("--end", default="13:08", help="Gap end HH:MM (IST)")
    parser.add_argument("--symbols", default="", help="Optional comma-separated symbols override")
    parser.add_argument(
        "--include-atm-options",
        action="store_true",
        help="Also backfill master-listed ATM CE/PE for NIFTY, BANKNIFTY, SENSEX anchored to real 5S spot close",
    )
    parser.add_argument("--strikes-per-side", type=int, default=1)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--no-rollup", action="store_true", help="Skip 5s -> 1m/5m rollup after backfill"
    )
    parser.add_argument("--force-market-hours", action="store_true")
    args = parser.parse_args()

    start_ist = datetime.strptime(f"{args.date} {args.start}", "%Y-%m-%d %H:%M").replace(tzinfo=IST)
    end_ist = datetime.strptime(f"{args.date} {args.end}", "%Y-%m-%d %H:%M").replace(tzinfo=IST)
    syms = [s.strip() for s in args.symbols.split(",") if s.strip()] or None
    atm_roots = ("NIFTY", "BANKNIFTY", "SENSEX") if args.include_atm_options else None

    summary = backfill_5s_gap_window(
        start_ist,
        end_ist,
        symbols=syms,
        include_atm_options_for=atm_roots,
        atm_strikes_per_side=args.strikes_per_side,
        dry_run=args.dry_run,
        force_market_hours=args.force_market_hours,
    )
    if not args.dry_run and not args.no_rollup and summary.get("status") == "OK":
        rolled_syms = [
            k for k, v in (summary.get("results") or {}).items() if (v or {}).get("saved", 0) > 0
        ]
        if rolled_syms:
            summary["rollup"] = rollup_5s_to_intraday(
                rolled_syms, timeframes=("1m", "5m"), start_ist=start_ist, end_ist=end_ist
            )
    print(json.dumps(summary, indent=2))
    return 0 if summary.get("status") in ("OK", "DRY_RUN", "EMPTY") else 1


if __name__ == "__main__":
    raise SystemExit(main())
