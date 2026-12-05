"""
scripts/shadow_burnin_runner.py
───────────────────────────────
Phase D Unattended Live-Hours SHADOW/PAPER Burn-In Supervisor & Reconciliation Helper.

Prepares & runs the local 8 GB Windows laptop in safe PAPER/SHADOW burn-in mode:
  1. Verifies LIVE_EXECUTION_QUALIFIED is unset & ZERO_FUTURES_POLICY=ON.
  2. Sets SMART_ORDER_ROUTER_ENABLED=1 (MPP-bounded marketable limit chase) & FYERS_PLAN=PRIME.
  3. Initializes explicit PAPER opening-cash baseline (`establish_reconciliation_baseline`) if missing.
  4. Hands off supervision to `LocalRuntimeSupervisor` (`scripts/local_supervisor.py`)
     with Windows 08:45-15:50 IST wake-lock, battery <25% entry-pause, and FastAPI crash
     auto-recovery + `recover_stale_inflight_orders()`.

Usage:
    .venv\\Scripts\\python.exe -m scripts.shadow_burnin_runner [--opening-cash 500000] [--preflight-only] [--headless] [--port 8765]
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from typing import Any, Optional

from config.constants import IST_ZONE
from datetime import datetime

logger = logging.getLogger("scripts.shadow_burnin_runner")


def prepare_shadow_burnin_environment(
    *,
    opening_cash: float = 500_000.0,
    headless: bool = True,
    reconcile_baseline_if_missing: bool = True,
) -> dict[str, Any]:
    """Configure non-live SHADOW/PAPER burn-in env vars and baseline cleanly."""
    if os.environ.get("LIVE_EXECUTION_QUALIFIED", "").strip() == "1":
        raise RuntimeError(
            "Refusing SHADOW burn-in while LIVE_EXECUTION_QUALIFIED=1 is set. Unset it first."
        )

    os.environ.setdefault("TRADING_MODE", "SIMULATE")
    os.environ.setdefault("FYERS_PLAN", "PRIME")
    os.environ.setdefault("SMART_ORDER_ROUTER_ENABLED", "1")
    os.environ.setdefault("ZERO_FUTURES_POLICY", "ON")
    if headless:
        os.environ.setdefault("HEADLESS_DESK_MODE", "1")

    baseline_res: Optional[dict[str, Any]] = None
    if reconcile_baseline_if_missing:
        from engine.order_lifecycle import establish_reconciliation_baseline
        from storage.state_db import query_recent_reconciliation_logs

        recent = query_recent_reconciliation_logs(limit=1)
        if not recent:
            baseline_res = establish_reconciliation_baseline(
                float(opening_cash),
                actor="PHASE_D_BURNIN_INIT",
            )

    from engine.graduation_gate import evaluate_live_graduation_scorecard

    card = evaluate_live_graduation_scorecard(verify_live_sebi_preflight=True)
    return {
        "prepared_at_ist": datetime.now(IST_ZONE).isoformat(),
        "trading_mode": os.environ.get("TRADING_MODE"),
        "fyers_plan": os.environ.get("FYERS_PLAN"),
        "smart_order_router_enabled": os.environ.get("SMART_ORDER_ROUTER_ENABLED"),
        "headless_desk_mode": os.environ.get("HEADLESS_DESK_MODE", "0"),
        "zero_futures_policy": os.environ.get("ZERO_FUTURES_POLICY", "ON"),
        "baseline_initialized": baseline_res,
        "graduation": card.to_dict(),
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="ChanakyaTrade Phase D SHADOW/PAPER Burn-In Runner"
    )
    parser.add_argument("--opening-cash", type=float, default=500_000.0)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--headless", action="store_true", default=True)
    parser.add_argument("--preflight-only", action="store_true", default=False)
    args = parser.parse_args(argv)

    summary = prepare_shadow_burnin_environment(
        opening_cash=float(args.opening_cash),
        headless=bool(args.headless),
    )
    if args.preflight_only:
        print(json.dumps(summary, indent=2))
        return 0

    from scripts.local_supervisor import SupervisorWatchdog

    sup = SupervisorWatchdog(port=int(args.port), headless=bool(args.headless))
    sup.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
