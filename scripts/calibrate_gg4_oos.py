"""
scripts/calibrate_gg4_oos.py
────────────────────────────
Offline CLI runner for Golden Goose 4-Sleeve (S1, S2, S3, S4) 5m DuckDB historical
replay, Fyers Prime TCO evaluation, and purged walk-forward LightGBM calibration.

Usage:
    .venv\\Scripts\\python.exe -m scripts.calibrate_gg4_oos --save-artifact
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Optional

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from alpha.meta_model import save_calibration_artifact  # noqa: E402
from research.gg4_replay import GG4ReplayConfig, run_gg4_historical_replay  # noqa: E402


def main(argv: Optional[list[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    parser = argparse.ArgumentParser(description="ChanakyaTrade GG4 5m DuckDB OOS Calibration")
    parser.add_argument(
        "--max-months", type=int, default=0, help="Limit OPT month partitions (0=all)"
    )
    parser.add_argument("--save-artifact", action="store_true", default=False)
    parser.add_argument("--persist-tco", action="store_true", default=False)
    args = parser.parse_args(argv)

    cfg = GG4ReplayConfig(
        persist_tco_logs=bool(args.persist_tco),
        max_months=(int(args.max_months) if args.max_months > 0 else None),
    )
    res = run_gg4_historical_replay(config=cfg)

    ma = res.meta_artifact
    summary = {
        "evaluated_at": res.evaluated_at,
        "expiries_evaluated": res.expiries_evaluated,
        "sessions_evaluated": res.sessions_evaluated,
        "total_trades": res.total_trades,
        "portfolio": {
            "profit_factor_after_tco": res.portfolio_pf_after_tco,
            "sharpe": res.portfolio_sharpe,
            "max_drawdown_pct": res.portfolio_max_dd_pct,
            "net_pnl_inr": res.portfolio_net_pnl_inr,
        },
        "promoted_sleeves": res.promoted_sleeves,
        "parked_sleeves": res.parked_sleeves,
        "sleeves": {
            s: {
                "status": m.status,
                "trades": m.sample_count,
                "folds": f"{m.profitable_folds}/{m.fold_count}",
                "win_rate_pct": m.win_rate_pct,
                "pf_after_tco": m.profit_factor_after_tco,
                "sharpe": m.sharpe,
                "max_dd_pct": m.max_drawdown_pct,
                "net_pnl_inr": m.total_net_pnl_inr,
                "charges_inr": m.total_charges_inr,
                "slippage_inr": m.total_slippage_inr,
                "stress_1_5x_pf": m.stress_pf_by_mult.get("1.5x"),
                "reason": m.decision_reason,
            }
            for s, m in res.sleeve_metrics.items()
        },
        "meta_artifact": {
            "status": ma.status,
            "sample_count": ma.sample_count,
            "win_count": ma.win_count,
            "loss_count": ma.loss_count,
            "oos_folds_evaluated": ma.oos_folds_evaluated,
            "oos_brier_lgbm": ma.oos_brier_lgbm,
            "oos_brier_baseline": ma.oos_brier_baseline,
            "oos_brier_constant": ma.oos_brier_constant,
            "brier_skill_score_causal": ma.brier_skill_score_causal,
            "expected_calibration_error": ma.expected_calibration_error,
            "beats_baseline": ma.beats_baseline,
            "profit_factor_after_tco": ma.profit_factor_after_tco,
            "sleeve_calibration": ma.sleeve_calibration,
        },
    }
    if args.save_artifact:
        saved = save_calibration_artifact(ma)
        summary["saved_artifact_path"] = str(saved)

    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
