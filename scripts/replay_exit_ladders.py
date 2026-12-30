"""scripts/replay_exit_ladders.py — Causal tick-by-tick exit-ladder replay on real warehouse ticks.

Evaluates exit-management policies on real triggered index-option alerts using real executable
bid/ask ticks from `data/warehouse/`, human reaction delay (`--delay-sec`), and Apr-2026 statutory
charges via `engine.charges`. Strictly read-only (zero mutations to DBs, alerts, or services).

Usage:
  python scripts/replay_exit_ladders.py [--delay-sec 5] [--tariff STANDARD] [--min-date 20261210]
"""

from __future__ import annotations

import argparse
import json
import sys
import zlib
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

import duckdb

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.constants import FNO_INDEX_ROOTS, IST  # noqa: E402
from config.paths import app_data_path  # noqa: E402
from engine.charges import calculate_transaction_charges  # noqa: E402
from engine.db_pool import managed_sqlite_connection  # noqa: E402
from market.instruments import get_fno_lot_size  # noqa: E402


def _normalize_sym_key(
    sym: str, expiry_date: Optional[str], strike: Optional[float], opt_type: Optional[str]
) -> Optional[tuple[str, str, int, str]]:
    s = str(sym or "").upper().strip()
    if s not in FNO_INDEX_ROOTS or not expiry_date or strike is None or not opt_type:
        return None
    ot = str(opt_type).upper().strip()
    if ot not in ("CE", "PE"):
        return None
    exp_iso = str(expiry_date)[:10]
    try:
        date.fromisoformat(exp_iso)
    except ValueError:
        return None
    return (s, exp_iso, int(round(float(strike))), ot)


def _resolve_tick_source(
    con: duckdb.DuckDBPyConnection,
    warehouse_dir: Path,
    session_date: str,
    root: str,
    expiry_iso: str,
    strike_int: int,
    opt_type: str,
) -> Optional[tuple[str, Optional[str]]]:
    """Return `(parquet_glob_or_file, symbol_filter_or_None)` from `bundles/` or `parts/`."""
    exp_d = date.fromisoformat(expiry_iso)
    yy = exp_d.strftime("%y")
    mon3 = exp_d.strftime("%b").upper()
    dd = exp_d.strftime("%d")
    m_code = {10: "O", 11: "N", 12: "D"}.get(exp_d.month, str(exp_d.month))
    cands = (
        f"{root}{yy}{mon3}{strike_int}{opt_type}",
        f"{root}{yy}{m_code}{dd}{strike_int}{opt_type}",
        f"{root}{yy}{exp_d.month:02d}{dd}{strike_int}{opt_type}",
    )
    pq_file = warehouse_dir / f"date={session_date}" / "bundles" / f"{root}_TICKS.parquet"
    if pq_file.exists():
        rows = con.execute(
            f"SELECT DISTINCT symbol FROM read_parquet('{pq_file.as_posix()}') ORDER BY symbol ASC"
        ).fetchall()
        for (raw_sym,) in rows:
            tail = str(raw_sym).split(":")[-1].upper()
            if any(tail == c for c in cands):
                return (pq_file.as_posix(), str(raw_sym))
    parts_dir = warehouse_dir / f"date={session_date}" / "parts"
    if parts_dir.exists():
        exch_pfx = "BSE" if root in ("SENSEX", "BANKEX") else "NSE"
        for cand in cands:
            sub = parts_dir / f"{exch_pfx}_{cand}"
            if sub.is_dir() and any(sub.glob("*.parquet")):
                return ((sub / "*.parquet").as_posix(), None)
    return None


def _parse_ist_epoch_ms(ts_str: Optional[str]) -> Optional[int]:
    if not ts_str:
        return None
    clean = str(ts_str).replace(" IST", "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            dt = datetime.strptime(clean[:26], fmt).replace(tzinfo=IST)
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    return None


@dataclass
class AlertTrade:
    alert_id: str
    session_date: str
    root: str
    expiry_iso: str
    strike_int: int
    opt_type: str
    entry_epoch_ms: int
    planned_entry: float
    planned_sl: float
    alert_type: str
    lot_size: int
    exchange: str


def _load_triggered_alerts(db_path: Path, min_date: str) -> list[AlertTrade]:
    with managed_sqlite_connection(db_path, read_only=True, timeout_sec=5.0) as conn:
        rows = conn.execute(
            "SELECT session_date, payload_z FROM alerts WHERE session_date >= ? ORDER BY session_date ASC",
            (min_date,),
        ).fetchall()

    trades: list[AlertTrade] = []
    seen: set[str] = set()
    for r in rows:
        if not r["payload_z"]:
            continue
        p = json.loads(zlib.decompress(r["payload_z"]).decode("utf-8"))
        aid = str(p.get("alert_id") or "")
        if not aid or aid in seen:
            continue
        key = _normalize_sym_key(
            p.get("symbol"), p.get("expiry_date"), p.get("strike"), p.get("option_type")
        )
        if key is None:
            continue
        root, exp_iso, strike_int, opt_type = key
        # Option-buyer setups only (valid positive entry & SL below entry)
        entry_p = float(p.get("initial_entry_premium") or p.get("trigger_level") or 0.0)
        sl_p = float(p.get("initial_stop_loss") or 0.0)
        if entry_p <= 0 or sl_p <= 0 or sl_p >= entry_p:
            continue
        trig_ms = _parse_ist_epoch_ms(p.get("triggered_at") or p.get("created_at"))
        if trig_ms is None:
            continue
        # Skip pre-open/post-close malformed timestamps
        seen.add(aid)
        exch = "BFO" if root in ("SENSEX", "BANKEX") else "NFO"
        lot = int(get_fno_lot_size(root, expiry_date=date.fromisoformat(exp_iso)))
        trades.append(
            AlertTrade(
                alert_id=aid,
                session_date=str(r["session_date"]),
                root=root,
                expiry_iso=exp_iso,
                strike_int=strike_int,
                opt_type=opt_type,
                entry_epoch_ms=trig_ms,
                planned_entry=entry_p,
                planned_sl=sl_p,
                alert_type=str(p.get("alert_type") or "UNKNOWN"),
                lot_size=lot,
                exchange=exch,
            )
        )
    return trades


def _roundtrip_cost_pts(
    entry_px: float,
    exit_px: float,
    lot_size: int,
    exchange: str,
    tariff: str,
    trade_date: date,
    legs: int = 1,
) -> float:
    broker = "flattrade" if tariff == "FLATTRADE" else "fyers"
    plan = None if tariff == "FLATTRADE" else tariff
    b = calculate_transaction_charges(
        entry_px,
        lot_size,
        segment="OPTIONS",
        side="BUY",
        exchange=exchange,
        broker=broker,
        broker_plan=plan,
        trade_date=trade_date,
    )
    s = calculate_transaction_charges(
        exit_px,
        lot_size,
        segment="OPTIONS",
        side="SELL",
        exchange=exchange,
        broker=broker,
        broker_plan=plan,
        trade_date=trade_date,
    )
    return (float(b.total_charges + s.total_charges) * legs) / max(1, lot_size)


def _sim_exit_variant(
    variant: str,
    entry_fill: float,
    risk_pts: float,
    ts_arr: list[int],
    bid_arr: list[float],
    ltp_arr: list[float],
    cutoff_ms: int,
) -> tuple[float, str, float]:
    """Causal tick-by-tick exit simulation returning (gross_r, exit_tag, weighted_exit_px)."""
    rem = 1.0
    realized_r = 0.0
    weighted_px = 0.0
    stop_px = entry_fill - risk_pts
    peak_px = entry_fill
    scaled_t05 = False
    scaled_t1 = False
    scaled_t2 = False
    locked_125 = False
    locked_150 = False
    exit_tag = "EOD"

    def _close(frac: float, px: float, tag: str) -> None:
        nonlocal rem, realized_r, weighted_px, exit_tag
        f = min(rem, frac)
        if f <= 0:
            return
        realized_r += f * ((px - entry_fill) / risk_pts)
        weighted_px += f * px
        rem -= f
        exit_tag = tag

    for ts, bid, ltp in zip(ts_arr, bid_arr, ltp_arr):
        px = bid if (bid is not None and bid > 0) else ltp
        if px is None or px <= 0:
            continue
        if px > peak_px:
            peak_px = px
        r_now = (px - entry_fill) / risk_pts

        if ts >= cutoff_ms:
            _close(rem, px, "EOD")
            break
        if px <= stop_px:
            _close(rem, px, "STOP_OR_TRAIL")
            break

        if variant == "A_BASELINE_T05_BE":
            if not scaled_t05 and r_now >= 1.15:
                _close(0.35, px, "T05_SCALE")
                stop_px = max(stop_px, entry_fill + 0.05 * risk_pts)
                scaled_t05 = True
            if not scaled_t1 and r_now >= 2.0:
                _close(0.15, px, "T1_SCALE")
                stop_px = max(stop_px, entry_fill + 0.75 * risk_pts)
                scaled_t1 = True
            if not scaled_t2 and r_now >= 4.0:
                _close(0.25, px, "T2_SCALE")
                stop_px = max(stop_px, entry_fill + 2.0 * risk_pts)
                scaled_t2 = True
        elif variant == "B_HOLD_15R_LOCK05":
            if not locked_150 and r_now >= 1.50:
                stop_px = max(stop_px, entry_fill + 0.50 * risk_pts)
                locked_150 = True
            if not scaled_t1 and r_now >= 2.0:
                _close(0.50, px, "T1_HALF")
                stop_px = max(stop_px, entry_fill + 1.0 * risk_pts)
                scaled_t1 = True
            if r_now >= 3.5:
                _close(rem, px, "T2_35R")
                break
        elif variant == "C_FIXED_2R_NO_SCALE":
            if r_now >= 2.0:
                _close(rem, px, "TARGET_2R")
                break
        elif variant == "D_LOCK05_AT_125R_T25R":
            if not locked_125 and r_now >= 1.25:
                stop_px = max(stop_px, entry_fill + 0.50 * risk_pts)
                locked_125 = True
            if r_now >= 2.5:
                _close(rem, px, "TARGET_25R")
                break
        elif variant == "E_TRAIL_125R_075R":
            if r_now >= 1.25:
                locked_125 = True
                dyn_sl = max(entry_fill + 0.25 * risk_pts, peak_px - 0.75 * risk_pts)
                if dyn_sl > stop_px:
                    stop_px = dyn_sl
            if r_now >= 4.0:
                _close(rem, px, "TARGET_4R")
                break
        elif variant == "F_NO_BE_T15_50_T30":
            if not scaled_t1 and r_now >= 1.5:
                _close(0.50, px, "T1_15R")
                stop_px = max(stop_px, entry_fill + 0.15 * risk_pts)
                scaled_t1 = True
            if r_now >= 3.0:
                _close(rem, px, "TARGET_3R")
                break

    if rem > 1e-6:
        last_px = bid_arr[-1] if bid_arr[-1] and bid_arr[-1] > 0 else ltp_arr[-1]
        _close(rem, float(last_px), "EOD_LAST")
    return realized_r, exit_tag, weighted_px


def run_replay(
    *, warehouse_dir: Path, delay_sec: int = 5, tariff: str = "STANDARD", min_date: str = "20261210"
) -> dict[str, Any]:
    db_path = app_data_path("alerts.db")
    alerts = _load_triggered_alerts(db_path, min_date)
    con = duckdb.connect(":memory:")
    variants = (
        "A_BASELINE_T05_BE",
        "B_HOLD_15R_LOCK05",
        "C_FIXED_2R_NO_SCALE",
        "D_LOCK05_AT_125R_T25R",
        "E_TRAIL_125R_075R",
        "F_NO_BE_T15_50_T30",
    )
    results: dict[str, list[float]] = {v: [] for v in variants}
    gross_results: dict[str, list[float]] = {v: [] for v in variants}
    matched = 0
    skipped_penny = 0
    skipped_no_ticks = 0
    skipped_non_buyer = 0
    by_date: dict[str, int] = {}
    by_root: dict[str, int] = {}
    by_type: dict[str, int] = {}
    by_day_variants: dict[str, dict[str, list[float]]] = {}
    winner_by_type: dict[str, list[float]] = {}
    winner_by_sl: dict[str, list[float]] = {}
    winner_by_hour: dict[str, list[float]] = {}
    per_trade_baseline: list[float] = []
    symbol_cache: dict[tuple[str, str], Optional[tuple[str, Optional[str]]]] = {}
    skip_types = {
        "DEFINED_RISK_NEUTRAL",
        "IRON_CONDOR",
        "IRON_CONDOR_PINNING",
        "STRADDLE",
        "STRANGLE",
    }

    for tr in alerts:
        if tr.alert_type.upper() in skip_types or tr.opt_type not in ("CE", "PE"):
            skipped_non_buyer += 1
            continue
        if tr.planned_entry < 25.0:
            skipped_penny += 1
            continue
        cache_k = (tr.session_date, f"{tr.root}:{tr.expiry_iso}:{tr.strike_int}:{tr.opt_type}")
        if cache_k not in symbol_cache:
            symbol_cache[cache_k] = _resolve_tick_source(
                con,
                warehouse_dir,
                tr.session_date,
                tr.root,
                tr.expiry_iso,
                tr.strike_int,
                tr.opt_type,
            )
        src = symbol_cache[cache_k]
        if src is None:
            skipped_no_ticks += 1
            continue
        src_path, sym_filter = src
        entry_after_ms = tr.entry_epoch_ms + delay_sec * 1000
        sess_d = date.fromisoformat(
            f"{tr.session_date[:4]}-{tr.session_date[4:6]}-{tr.session_date[6:8]}"
        )
        cutoff_ms = int(
            datetime(sess_d.year, sess_d.month, sess_d.day, 15, 25, 0, tzinfo=IST).timestamp()
            * 1000
        )
        where_sym = (
            f"symbol = '{sym_filter.replace(chr(39), chr(39) * 2)}' AND " if sym_filter else ""
        )
        qrows = con.execute(
            f"""
            SELECT timestamp, bid, ask, ltp
            FROM read_parquet('{src_path}')
            WHERE {where_sym}timestamp >= {entry_after_ms} AND ltp > 0
            ORDER BY timestamp ASC
            """
        ).fetchall()
        if len(qrows) < 10:
            skipped_no_ticks += 1
            continue
        e_ts, e_bid, e_ask, e_ltp = qrows[0]
        entry_fill = float(e_ask) if (e_ask is not None and e_ask > 0) else float(e_ltp)
        # Preserve original planned risk width (immutable stop distance) relative to executable fill
        risk_pts = max(3.0, tr.planned_entry - tr.planned_sl)
        if entry_fill <= 0 or risk_pts <= 0:
            skipped_no_ticks += 1
            continue
        # Reject absurd stale match where fill deviates >35% from alert entry
        if abs(entry_fill - tr.planned_entry) / max(1.0, tr.planned_entry) > 0.35:
            skipped_no_ticks += 1
            continue

        ts_arr = [int(r[0]) for r in qrows[1:]]
        bid_arr = [float(r[1]) if r[1] is not None else 0.0 for r in qrows[1:]]
        ltp_arr = [float(r[3]) if r[3] is not None else 0.0 for r in qrows[1:]]
        matched += 1
        by_date[tr.session_date] = by_date.get(tr.session_date, 0) + 1
        by_root[tr.root] = by_root.get(tr.root, 0) + 1
        by_type[tr.alert_type] = by_type.get(tr.alert_type, 0) + 1

        for v in variants:
            gr, _tag, w_exit = _sim_exit_variant(
                v, entry_fill, risk_pts, ts_arr, bid_arr, ltp_arr, cutoff_ms
            )
            cost_pts = _roundtrip_cost_pts(
                entry_fill, max(0.05, w_exit), tr.lot_size, tr.exchange, tariff, sess_d
            )
            net_r = gr - (cost_pts / risk_pts)
            gross_results[v].append(gr)
            results[v].append(net_r)
            by_day_variants.setdefault(tr.session_date, {}).setdefault(v, []).append(net_r)
            if v == "A_BASELINE_T05_BE":
                per_trade_baseline.append(net_r)
            elif v == "C_FIXED_2R_NO_SCALE":
                winner_by_type.setdefault(tr.alert_type, []).append(net_r)
                sl_pct = risk_pts / max(1e-6, entry_fill)
                sl_b = "SL<10%" if sl_pct < 0.10 else ("10-18%" if sl_pct < 0.18 else ">=18%")
                winner_by_sl.setdefault(sl_b, []).append(net_r)
                hr = datetime.fromtimestamp(tr.entry_epoch_ms / 1000, tz=IST).hour
                hr_b = "09-10" if hr < 11 else ("11-12" if hr < 13 else "13-15")
                winner_by_hour.setdefault(hr_b, []).append(net_r)

    con.close()

    def _bucket_stats(mp: dict[str, list[float]]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for k, vs in sorted(mp.items()):
            w = [x for x in vs if x > 0.15]
            l = [x for x in vs if x < -0.15]
            out[k] = {
                "n": len(vs),
                "net_avg_r": round(sum(vs) / len(vs), 4),
                "tot_r": round(sum(vs), 2),
                "wr_pct": round(100.0 * len(w) / max(1, len(w) + len(l)), 1),
            }
        return out

    summary: dict[str, Any] = {
        "matched_trades": matched,
        "total_alerts_loaded": len(alerts),
        "skipped_penny": skipped_penny,
        "skipped_no_ticks": skipped_no_ticks,
        "skipped_non_buyer": skipped_non_buyer,
        "by_date": dict(sorted(by_date.items())),
        "by_root": dict(sorted(by_root.items())),
        "by_type": dict(sorted(by_type.items())),
        "by_day_variants": {
            d: {v: round(sum(vs) / len(vs), 4) for v, vs in sorted(vm.items()) if vs}
            for d, vm in sorted(by_day_variants.items())
        },
        "c_breakdown": {
            "detector": _bucket_stats(winner_by_type),
            "sl_pct": _bucket_stats(winner_by_sl),
            "hour_ist": _bucket_stats(winner_by_hour),
        },
        "delay_sec": delay_sec,
        "tariff": tariff,
        "variants": {},
    }
    for v in variants:
        rs = results[v]
        grs = gross_results[v]
        if not rs:
            continue
        wins = [x for x in rs if x > 0.15]
        losses = [x for x in rs if x < -0.15]
        aw = sum(wins) / len(wins) if wins else 0.0
        al = sum(losses) / len(losses) if losses else 0.0
        pr = abs(aw / al) if al else 0.0
        eq = 0.0
        peak = 0.0
        mdd = 0.0
        for x in rs:
            eq += x
            peak = max(peak, eq)
            mdd = max(mdd, peak - eq)
        delta_vs_a = (sum(rs) - sum(per_trade_baseline)) / len(rs)
        diffs = [rs[i] - per_trade_baseline[i] for i in range(len(rs))]
        if len(diffs) >= 2:
            d_mean = sum(diffs) / len(diffs)
            d_var = sum((x - d_mean) ** 2 for x in diffs) / (len(diffs) - 1)
            d_se = (d_var / len(diffs)) ** 0.5
            t_vs_a = d_mean / d_se if d_se > 1e-9 else 0.0
        else:
            t_vs_a = 0.0
        summary["variants"][v] = {
            "n": len(rs),
            "gross_avg_r": round(sum(grs) / len(grs), 4),
            "net_avg_r": round(sum(rs) / len(rs), 4),
            "net_tot_r": round(sum(rs), 2),
            "delta_vs_A_r": round(delta_vs_a, 4),
            "t_stat_vs_A": round(t_vs_a, 2),
            "win_rate_pct": round(100.0 * len(wins) / max(1, len(wins) + len(losses)), 1),
            "avg_win_r": round(aw, 2),
            "avg_loss_r": round(al, 2),
            "payoff_ratio": round(pr, 2),
            "max_dd_r": round(mdd, 2),
        }
    return summary


def _default_warehouse_dir() -> Path:
    local = ROOT / "data" / "warehouse"
    if local.exists():
        return local
    sibling = ROOT.parent / "chanakya-trade" / "data" / "warehouse"
    if sibling.exists():
        return sibling
    return local


def main() -> None:
    parser = argparse.ArgumentParser(description="Causal tick-level exit-ladder replay")
    parser.add_argument(
        "--warehouse-dir",
        type=Path,
        default=_default_warehouse_dir(),
    )
    parser.add_argument("--delay-sec", type=int, default=5)
    parser.add_argument("--tariff", type=str, default="STANDARD")
    parser.add_argument("--min-date", type=str, default="20261210")
    parser.add_argument("--breakdown", action="store_true")
    parser.add_argument("--by-day", action="store_true")
    args = parser.parse_args()
    rep = run_replay(
        warehouse_dir=args.warehouse_dir,
        delay_sec=args.delay_sec,
        tariff=args.tariff,
        min_date=args.min_date,
    )
    print(
        f"TICK EXIT REPLAY | matched={rep['matched_trades']}/{rep['total_alerts_loaded']} "
        f"| skip_penny={rep['skipped_penny']} skip_no_ticks={rep['skipped_no_ticks']} "
        f"| delay={rep['delay_sec']}s | tariff={rep['tariff']}"
    )
    print(f"  dates={rep['by_date']} | roots={rep['by_root']} | types={rep['by_type']}")
    for v, s in rep["variants"].items():
        print(
            f"  {v:24s} | n={s['n']:2d} | gross={s['gross_avg_r']:+.4f}R | net={s['net_avg_r']:+.4f}R "
            f"| tot={s['net_tot_r']:+.2f}R | dA={s['delta_vs_A_r']:+.4f}R (t={s['t_stat_vs_A']:+.2f}) "
            f"| WR={s['win_rate_pct']:5.1f}% | avgW={s['avg_win_r']:+.2f} avgL={s['avg_loss_r']:+.2f} "
            f"PR={s['payoff_ratio']:.2f} DD={s['max_dd_r']:.2f}R"
        )
    if args.by_day:
        print("  [DAILY VARIANT AVG NET R: A / B / C / E]")
        for d, vm in rep["by_day_variants"].items():
            n_d = rep["by_date"].get(d, 0)
            print(
                f"    {d} (n={n_d:2d}) | A={vm.get('A_BASELINE_T05_BE', 0.0):+.3f}R "
                f"| B={vm.get('B_HOLD_15R_LOCK05', 0.0):+.3f}R "
                f"| C={vm.get('C_FIXED_2R_NO_SCALE', 0.0):+.3f}R "
                f"| E={vm.get('E_TRAIL_125R_075R', 0.0):+.3f}R"
            )
    if args.breakdown:
        for grp, mp in rep["c_breakdown"].items():
            print(f"  [C BREAKDOWN: {grp}]")
            for k, st in mp.items():
                print(
                    f"    {k:20s}: n={st['n']:2d} | net={st['net_avg_r']:+.4f}R "
                    f"| tot={st['tot_r']:+.2f}R | WR={st['wr_pct']:5.1f}%"
                )


if __name__ == "__main__":
    main()
