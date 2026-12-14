"""
scripts/phase_e_cutover_check.py
────────────────────────────────
Phase E Owner Cutover Readiness Verifier & Stage-1 Live Prerequisite Checker.

Strictly READ-ONLY and advisory:
  * NEVER mutates `LIVE_EXECUTION_QUALIFIED`, `ALLOW_LIVE_TRADING`, or `ZERO_FUTURES_POLICY`.
  * Checks actual outbound public IPv4 egress through the exact configured order transport
    (`FYERS_ORDER_PROXY_URL` split-tunnel proxy or direct transport) against `FYERS_STATIC_IP`
    and optional `FYERS_BACKUP_STATIC_IP`.
  * Checks SEBI-registered Fyers `*-200` Algo App ID (`FYERS_APP_ID`).
  * Evaluates `engine/graduation_gate.py::evaluate_live_graduation_scorecard(...)`.
  * Reports Stage-1 minimum-lot (`1` lot) rollout status & persisted Phase C alpha promotion status.

Usage:
    .venv\\Scripts\\python.exe -m scripts.phase_e_cutover_check
    .venv\\Scripts\\python.exe -m scripts.phase_e_cutover_check --strict-exit
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from typing import Any, Callable, Optional

from alpha.meta_model import load_persisted_meta_artifact
from config.encoding import fix_windows_console
from engine.graduation_gate import evaluate_live_graduation_scorecard
from engine.stage1_live_guard import get_stage1_rollout_status
from market.compliance import validate_algo_app_id, verify_egress_static_ip


def run_cutover_readiness_check(
    *,
    account_id: Optional[str] = None,
    min_shadow_trades: int = 30,
    min_clean_reconciliations: int = 1,
    ip_fetcher: Optional[Callable[[], str]] = None,
    static_ip_timeout: float = 3.0,
) -> dict[str, Any]:
    """
    Evaluate all Phase E Static-IP & Stage-1 minimum-lot live cutover prerequisites.

    Never mutates runtime flags (`LIVE_EXECUTION_QUALIFIED`, `ALLOW_LIVE_TRADING`,
    or `ZERO_FUTURES_POLICY`).
    """
    app_chk = validate_algo_app_id(None, trading_mode="EXECUTE")
    ip_chk = verify_egress_static_ip(
        fetcher=ip_fetcher,
        timeout=static_ip_timeout,
        trading_mode="EXECUTE",
    )

    scorecard = evaluate_live_graduation_scorecard(
        account_id=account_id,
        min_shadow_trades=min_shadow_trades,
        min_clean_reconciliations=min_clean_reconciliations,
        verify_live_sebi_preflight=True,
    )
    stage1_status = get_stage1_rollout_status(account_id=account_id)

    art = load_persisted_meta_artifact()
    alpha_summary: dict[str, Any]
    if art is None:
        alpha_summary = {
            "persisted": False,
            "promoted_sleeves": [],
            "parked_sleeves": [],
            "oos_brier_lgbm": None,
            "oos_brier_baseline": None,
        }
    else:
        alpha_summary = {
            "persisted": True,
            "promoted_sleeves": list(getattr(art, "promoted_sleeves", ()) or ()),
            "parked_sleeves": list(getattr(art, "parked_sleeves", ()) or ()),
            "oos_brier_lgbm": getattr(art, "oos_brier_lgbm", None),
            "oos_brier_baseline": getattr(art, "oos_brier_baseline", None),
        }

    blockers: list[str] = []
    if not app_chk.passed:
        blockers.append(f"SEBI_APP_ID: {app_chk.message}")
    if not ip_chk.passed:
        blockers.append(f"STATIC_IP_EGRESS: {ip_chk.message}")
    for b in scorecard.blockers:
        if b not in blockers:
            blockers.append(b)

    cutover_ready = bool(app_chk.passed and ip_chk.passed and scorecard.can_unlock_live_options)
    verdict = "CUTOVER_READY" if cutover_ready else "BLOCKED_PREREQUISITES"

    return {
        "verdict": verdict,
        "cutover_ready": cutover_ready,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "sebi_compliance": {
            "app_id_check": asdict(app_chk),
            "static_ip_check": asdict(ip_chk),
        },
        "graduation_scorecard": scorecard.to_dict(),
        "stage1_rollout": stage1_status,
        "alpha_calibration": alpha_summary,
        "owner_env_flags": {
            "LIVE_EXECUTION_QUALIFIED": os.environ.get("LIVE_EXECUTION_QUALIFIED") == "1",
            "ALLOW_LIVE_TRADING": os.environ.get("ALLOW_LIVE_TRADING") == "1",
            "FYERS_ORDER_PROXY_URL_configured": bool(
                os.environ.get("FYERS_ORDER_PROXY_URL", "").strip()
            ),
            "ZERO_FUTURES_POLICY": os.environ.get("ZERO_FUTURES_POLICY", "ON").strip().upper(),
        },
        "blockers": blockers,
    }


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Phase E read-only Static-IP & Stage-1 minimum-lot cutover readiness checker."
    )
    parser.add_argument(
        "--account-id",
        default=None,
        help="Optional Fyers client/account ID filter for ledger & reconciliation queries.",
    )
    parser.add_argument(
        "--min-shadow-trades",
        type=int,
        default=30,
        help="Minimum live-hours non-REPLAY shadow TCO trades required (default: 30).",
    )
    parser.add_argument(
        "--min-clean-recons",
        type=int,
        default=1,
        help="Minimum clean broker reconciliation runs required (default: 1).",
    )
    parser.add_argument(
        "--strict-exit",
        action="store_true",
        help="Exit with code 2 when verdict is BLOCKED_PREREQUISITES.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    fix_windows_console()
    args = _parse_args(argv)
    report = run_cutover_readiness_check(
        account_id=args.account_id,
        min_shadow_trades=args.min_shadow_trades,
        min_clean_reconciliations=args.min_clean_recons,
    )
    print(json.dumps(report, indent=2, default=str))
    if args.strict_exit and not report["cutover_ready"]:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
