"""scripts/profitability_pulse.py — Read-only post-close profitability & exit-leak diagnostic.

Usage:
  python scripts/profitability_pulse.py [--days 30] [--cost-pts 3.5]

Reads consolidated `alerts.db` strictly read-only (`?mode=ro`), plus e-process & CUSUM snapshots.
Zero mutations, zero LLM calls, zero broker calls.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.constants import FNO_INDEX_ROOTS  # noqa: E402
from config.paths import app_data_dir, app_data_path  # noqa: E402


def _is_index_symbol(sym: str) -> bool:
    s = str(sym or "").upper()
    return any(root in s for root in FNO_INDEX_ROOTS)


def _summarize(label: str, rows: list[dict[str, Any]], cost_pts: float = 0.0) -> dict[str, Any]:
    vals: list[float] = []
    for r in rows:
        e = float(r.get("entry_price") or 0.0)
        sl = float(r.get("stop_loss") or 0.0)
        risk = abs(e - sl)
        r_raw = float(r["r_multiple"])
        if cost_pts > 0.0 and risk > 0.01:
            vals.append(r_raw - (cost_pts / risk))
        else:
            vals.append(r_raw)
    if not vals:
        return {"label": label, "n": 0}
    wins = [v for v in vals if v > 0.15]
    losses = [v for v in vals if v < -0.15]
    avg_w = sum(wins) / len(wins) if wins else 0.0
    avg_l = sum(losses) / len(losses) if losses else 0.0
    pr = abs(avg_w / avg_l) if avg_l != 0.0 else 0.0
    wr = (100.0 * len(wins) / (len(wins) + len(losses))) if (wins or losses) else 0.0
    return {
        "label": label,
        "n": len(vals),
        "avg_r": round(sum(vals) / len(vals), 4),
        "tot_r": round(sum(vals), 2),
        "win_rate_pct": round(wr, 1),
        "avg_win_r": round(avg_w, 2),
        "avg_loss_r": round(avg_l, 2),
        "payoff_ratio": round(pr, 2),
    }


def run_pulse(*, cost_pts: float = 3.5, since_date: str | None = None) -> dict[str, Any]:
    db_path = app_data_path("alerts.db")
    if not db_path.exists():
        return {"status": "UNAVAILABLE", "reason": f"Missing {db_path}"}

    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        where = "WHERE r_multiple IS NOT NULL AND COALESCE(provenance,'') NOT LIKE '%CORRUPT%'"
        params: tuple[Any, ...] = ()
        if since_date:
            where += " AND session_date >= ?"
            params = (since_date,)
        rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT session_date, symbol, entry_price, stop_loss, r_multiple, mfe_r, exit_reason "
                f"FROM trade_episodes {where}",
                params,
            ).fetchall()
        ]
    finally:
        conn.close()

    idx_rows = [r for r in rows if _is_index_symbol(r["symbol"])]
    stk_rows = [r for r in rows if not _is_index_symbol(r["symbol"])]
    prem_lt25 = [r for r in rows if float(r.get("entry_price") or 0.0) < 25.0]
    prem_60_150 = [r for r in rows if 60.0 <= float(r.get("entry_price") or 0.0) < 150.0]
    choked = [
        r
        for r in rows
        if float(r.get("mfe_r") or 0.0) >= 1.50 and float(r.get("r_multiple") or 0.0) <= 0.70
    ]
    be_exits = [r for r in rows if str(r.get("exit_reason") or "").upper() == "BREAKEVEN_EXIT"]

    ep_path = app_data_dir() / "calibration" / "e_process_monitor.json"
    ep_brief: dict[str, Any] = {"available": ep_path.exists()}
    if ep_path.exists():
        ep_raw = json.loads(ep_path.read_text(encoding="utf-8"))
        dets = ep_raw.get("detectors") or {}
        ep_brief["detectors_tracked"] = len(dets)
        ep_brief["decay_alerts"] = sorted(
            k for k, v in dets.items() if isinstance(v, dict) and v.get("state") == "DECAY_ALERT"
        )
        ep_brief["candidate_edge"] = sorted(
            k for k, v in dets.items() if isinstance(v, dict) and v.get("state") == "CANDIDATE_EDGE"
        )

    return {
        "status": "OK",
        "since_date": since_date,
        "cost_pts_rt": cost_pts,
        "raw": {
            "all": _summarize("ALL_RAW", rows, 0.0),
            "index": _summarize("INDEX_RAW", idx_rows, 0.0),
            "stock": _summarize("STOCK_RAW", stk_rows, 0.0),
            "prem_lt25": _summarize("PREM_LT_25", prem_lt25, 0.0),
            "prem_60_150": _summarize("PREM_60_150", prem_60_150, 0.0),
        },
        "net_cost_adjusted": {
            "index_ge25": _summarize(
                "INDEX_GE25_NET",
                [r for r in idx_rows if float(r.get("entry_price") or 0.0) >= 25.0],
                cost_pts,
            ),
            "index_sl_lt10pct": _summarize(
                "INDEX_SL_LT10_NET",
                [
                    r
                    for r in idx_rows
                    if float(r.get("entry_price") or 0.0) >= 25.0
                    and (
                        abs(float(r["entry_price"]) - float(r["stop_loss"]))
                        / max(1e-6, float(r["entry_price"]))
                    )
                    < 0.10
                ],
                cost_pts,
            ),
        },
        "exit_leaks": {
            "choked_winners_count": len(choked),
            "choked_left_r_total": round(
                sum(float(r["mfe_r"]) - float(r["r_multiple"]) for r in choked), 2
            ),
            "breakeven_exit_count": len(be_exits),
        },
        "e_process": ep_brief,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only profitability & exit-leak pulse")
    parser.add_argument("--since", type=str, default=None, help="ISO date filter YYYY-MM-DD")
    parser.add_argument("--cost-pts", type=float, default=3.5, help="Roundtrip option cost pts")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args()
    rep = run_pulse(cost_pts=args.cost_pts, since_date=args.since)
    if args.json:
        print(json.dumps(rep, indent=2))
        return
    print(
        f"PROFITABILITY PULSE | since={rep.get('since_date') or 'ALL'} | cost={rep.get('cost_pts_rt')}pts"
    )
    for grp in ("raw", "net_cost_adjusted"):
        print(f"[{grp.upper()}]")
        for row in (rep.get(grp) or {}).values():
            if row.get("n", 0) == 0:
                print(f"  {row['label']:20s}: n=0")
            else:
                print(
                    f"  {row['label']:20s}: n={row['n']:3d} | avgR={row['avg_r']:+.4f} "
                    f"| totR={row['tot_r']:+.1f} | WR={row['win_rate_pct']:5.1f}% | PR={row['payoff_ratio']:.2f}"
                )
    leaks = rep.get("exit_leaks") or {}
    print(
        f"[EXIT_LEAKS] choked_winners={leaks.get('choked_winners_count')} "
        f"(left {leaks.get('choked_left_r_total')}R) | breakeven_exits={leaks.get('breakeven_exit_count')}"
    )


if __name__ == "__main__":
    main()
