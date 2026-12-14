"""
scripts/init_paper_reconciliation_baseline.py
─────────────────────────────────────────────
Initialize or update the explicit opening-cash reconciliation baseline for a
broker account in PAPER/SIMULATE mode (never inferring from live broker funds).

Usage:
  .venv/Scripts/python.exe scripts/init_paper_reconciliation_baseline.py --account-id FAK96230 --opening-cash 0
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def initialize_paper_baseline(
    *,
    account_id: str,
    opening_cash: float,
    actor: str = "USER_CLI",
) -> dict:
    """Persist an explicit opening-cash baseline in PAPER/SIMULATE mode."""
    from engine.modes import get_trading_mode
    from engine.order_lifecycle import establish_reconciliation_baseline

    mode = get_trading_mode()
    if mode.is_execute:
        raise RuntimeError(
            "Refusing automated PAPER baseline initialization while TRADING_MODE=EXECUTE/LIVE."
        )
    return establish_reconciliation_baseline(
        float(opening_cash),
        account_id=str(account_id).strip(),
        actor=actor,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Initialize explicit PAPER-mode opening-cash baseline for reconciliation."
    )
    parser.add_argument(
        "--account-id", default="FAK96230", help="Broker account ID (default: FAK96230)"
    )
    parser.add_argument(
        "--opening-cash",
        type=float,
        default=0.0,
        help="Explicit opening cash balance in INR (default: 0.0)",
    )
    parser.add_argument("--actor", default="USER_CLI", help="Audit actor label")
    args = parser.parse_args()

    res = initialize_paper_baseline(
        account_id=args.account_id,
        opening_cash=args.opening_cash,
        actor=args.actor,
    )
    print(f"Baseline initialized: {res}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
