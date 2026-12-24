"""scripts/evaluate_all_strategies.py — Read-only multi-leg strategy evaluation lab (₹10L virtual).

Runs Track A (paired directional alert shootout: naked, debit/credit spreads, ratio backspread)
and Track B (systematic Iron Condors, Iron Flies, Calendar Spreads) strictly from real warehouse
bid/ask ticks via `scripts/strategy_lab_engine.py`. Zero DB mutations, zero fabricated prices.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any, Optional

import duckdb

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.paths import app_data_path  # noqa: E402
from market.instruments import get_fno_lot_size  # noqa: E402
from scripts.strategy_lab_engine import (  # noqa: E402
    ROOTS,
    TradeResult,
    _build_expiry_maps,
    _default_warehouse_dir,
    _find_atm_strike,
    _find_delta_strike,
    _get_bar_ffill,
    _load_alerts,
    _load_minute_bars_for_day,
    _quote_px,
    _sim_multi_leg_path,
    _strike_step,
    _summarize,
)


def run_evaluation(
    warehouse_dir: Path,
    min_date: str = "20261210",
    max_date: str = "20261223",
    entry_time: str = "09:30",
) -> dict[str, Any]:
    db_path = app_data_path("alerts.db")
    alerts = _load_alerts(db_path, min_date, max_date)
    alerts_by_dr: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for a in alerts:
        alerts_by_dr[(a["session_date"], a["root"])].append(a)

    days = sorted(
        d.name.split("=")[1]
        for d in warehouse_dir.glob("date=2026*")
        if min_date <= d.name.split("=")[1] <= max_date
        and d.name.split("=")[1] not in ("20261219", "20261220")
    )
    con = duckdb.connect(":memory:")
    track_a: dict[str, list[TradeResult]] = defaultdict(list)
    track_b: dict[str, list[TradeResult]] = defaultdict(list)
    eh, em = (int(x) for x in entry_time.split(":"))
    entry_m_sys = max(0, (eh * 60 + em) - (9 * 60 + 15))
    cutoff_m = (15 * 60 + 20) - (9 * 60 + 15)  # 365

    for ds in days:
        sess_d = date.fromisoformat(f"{ds[:4]}-{ds[4:6]}-{ds[6:8]}")
        for root in ROOTS:
            chain = _load_minute_bars_for_day(con, warehouse_dir, ds, root)
            if not chain:
                continue
            exp_maps = _build_expiry_maps(chain, root, sess_d)
            if not exp_maps:
                continue
            exch = "BFO" if root == "SENSEX" else "NFO"
            exp_list = list(exp_maps.keys())
            near_exp = exp_list[0]
            near_map = exp_maps[near_exp]
            near_lot = int(get_fno_lot_size(root, expiry_date=near_exp))
            dte_near = (near_exp - sess_d).days
            strikes_c = sorted(near_map["CE"])
            step = _strike_step(strikes_c)

            # Approximate spot from ATM CE strike at entry_m_sys (or earliest available)
            atm_k = _find_atm_strike(near_map, chain, entry_m_sys)
            spot_est = (
                float(atm_k)
                if atm_k
                else (25500.0 if root == "NIFTY" else (55000.0 if root == "BANKNIFTY" else 85000.0))
            )

            # ── TRACK A: Paired alert-triggered directional comparison ──
            for al in alerts_by_dr.get((ds, root), []):
                m_idx = (al["dt"].hour * 60 + al["dt"].minute) - (9 * 60 + 15)
                if m_idx < 0 or m_idx >= cutoff_m - 5:
                    continue
                target_exp = date.fromisoformat(al["exp_iso"])
                emap = exp_maps.get(target_exp)
                if emap is None:
                    continue
                ot = al["ot"]
                opp_ot = "PE" if ot == "CE" else "CE"
                k = al["strike"]
                prim_sym = emap[ot].get(k)
                if not prim_sym:
                    continue
                lot_a = int(get_fno_lot_size(root, expiry_date=target_exp))
                dte_a = (target_exp - sess_d).days
                is_exp_a = dte_a == 0
                risk_pts = max(3.0, al["entry_prem"] - al["sl_prem"])
                risk_inr = risk_pts * lot_a
                sl_pct = risk_pts / max(1.0, al["entry_prem"])
                sl_b = "SL<10%" if sl_pct < 0.10 else ("10-18%" if sl_pct < 0.18 else ">=18%")
                sign_k = 1 if ot == "CE" else -1
                st_a = _strike_step(sorted(emap[ot]))

                def _rec_a(
                    tag: str,
                    legs: list[tuple[str, str, int]],
                    sl_inr: Optional[float],
                    tp_inr: Optional[float],
                    ml_est: float,
                    **kw: Any,
                ) -> None:
                    res = _sim_multi_leg_path(
                        legs,
                        chain,
                        m_idx,
                        cutoff_m,
                        lot_a,
                        exch,
                        sess_d,
                        sl_pnl_inr=sl_inr,
                        tp_pnl_inr=tp_inr,
                        strategy_tag=tag,
                        spot_est=float(k),
                        max_loss_est=ml_est,
                        is_expiry=is_exp_a,
                        **kw,
                    )
                    if res is None:
                        return
                    gr, nbt, cstd, marg, xtag = res
                    track_a[tag].append(
                        TradeResult(
                            ds,
                            root,
                            tag,
                            dte_a,
                            is_exp_a,
                            sl_b,
                            al["dt"].hour,
                            gr,
                            nbt,
                            max(1.0, ml_est if "CREDIT" in tag else risk_inr),
                            marg,
                            cstd,
                            xtag,
                            al["alert_type"],
                        )
                    )

                _rec_a(
                    "NAKED_FIXED_2R", [(prim_sym, "BUY", 1)], -risk_inr, 2.0 * risk_inr, risk_inr
                )
                _rec_a(
                    "NAKED_TRAIL_125_075",
                    [(prim_sym, "BUY", 1)],
                    -risk_inr,
                    4.0 * risk_inr,
                    risk_inr,
                    trail_activate_inr=1.25 * risk_inr,
                    trail_giveback_inr=0.75 * risk_inr,
                    trail_floor_inr=0.25 * risk_inr,
                )
                for nstep in (1, 2, 4):
                    w_sym = emap[ot].get(k + sign_k * nstep * st_a)
                    if w_sym:
                        # Scale debit spread stop/target to width & risk
                        w_inr = nstep * st_a * lot_a
                        _rec_a(
                            f"DEBIT_SPREAD_{nstep}S",
                            [(prim_sym, "BUY", 1), (w_sym, "SELL", 1)],
                            -0.65 * risk_inr,
                            min(1.5 * risk_inr, 0.70 * w_inr),
                            min(risk_inr, w_inr),
                        )
                # Directional credit spread (opposite option side at ATM/near-OTM, buy 2-step wing)
                atm_a = _find_atm_strike(emap, chain, m_idx)
                if atm_a is not None:
                    opp_short_k = atm_a
                    opp_wing_k = atm_a - sign_k * 2 * st_a
                    s_sym = emap[opp_ot].get(opp_short_k)
                    b_sym = emap[opp_ot].get(opp_wing_k)
                    if s_sym and b_sym:
                        sb = _get_bar_ffill(chain[s_sym], m_idx)
                        bb = _get_bar_ffill(chain[b_sym], m_idx)
                        if sb and bb:
                            spx = _quote_px(sb[0], sb[1], sb[2], "SELL")
                            bpx = _quote_px(bb[0], bb[1], bb[2], "BUY")
                            if spx and bpx and spx > bpx + 2.0:
                                cred_inr = (spx - bpx) * lot_a
                                max_l = max(cred_inr, (2 * st_a - (spx - bpx)) * lot_a)
                                _rec_a(
                                    "CREDIT_SPREAD_2S",
                                    [(s_sym, "SELL", 1), (b_sym, "BUY", 1)],
                                    -1.0 * cred_inr,
                                    0.55 * cred_inr,
                                    max_l,
                                )
                # 1x2 Ratio Backspread (sell 1 primary/ATM, buy 2 OTM 2 steps out)
                w2_sym = emap[ot].get(k + sign_k * 2 * st_a)
                if w2_sym:
                    _rec_a(
                        "RATIO_BACKSPREAD_1x2",
                        [(prim_sym, "SELL", 1), (w2_sym, "BUY", 2)],
                        -risk_inr,
                        2.5 * risk_inr,
                        2 * st_a * lot_a,
                    )

            # ── TRACK B: Systematic non-directional & calendar benchmarks ──
            if atm_k is None:
                continue

            def _rec_b(
                tag: str,
                legs: list[tuple[str, str, int]],
                sl_frac_credit: Optional[float],
                ml_override: Optional[float] = None,
                per_leg_sl: Optional[float] = None,
                exp_d: date = near_exp,
                dte_v: int = dte_near,
                lot_v: int = near_lot,
            ) -> None:
                # Compute entry net credit for credit-fraction SL
                cred = 0.0
                for sym, side, mult in legs:
                    bm = chain.get(sym)
                    bar = _get_bar_ffill(bm, entry_m_sys, max_stale=2) if bm else None
                    if bar is None:
                        return
                    px = _quote_px(bar[0], bar[1], bar[2], side)
                    if px is None:
                        return
                    cred += (1.0 if side == "SELL" else -1.0) * px * lot_v * mult
                sl_inr = (
                    (-sl_frac_credit * cred) if (sl_frac_credit is not None and cred > 0) else None
                )
                risk_v = (
                    abs(sl_inr) if sl_inr else (ml_override if ml_override else max(1.0, abs(cred)))
                )
                res = _sim_multi_leg_path(
                    legs,
                    chain,
                    entry_m_sys,
                    cutoff_m,
                    lot_v,
                    exch,
                    sess_d,
                    sl_pnl_inr=sl_inr,
                    per_leg_sl_pct=per_leg_sl,
                    strategy_tag=tag,
                    spot_est=spot_est,
                    max_loss_est=ml_override or max(1.0, abs(cred)),
                    is_expiry=(dte_v == 0),
                )
                if res is None:
                    return
                gr, nbt, cstd, marg, xtag = res
                track_b[tag].append(
                    TradeResult(
                        ds,
                        root,
                        tag,
                        dte_v,
                        dte_v == 0,
                        "SYS",
                        eh,
                        gr,
                        nbt,
                        risk_v,
                        marg,
                        cstd,
                        xtag,
                    )
                )

            # Iron Condors (~0.22 delta short, 2-step or 4-step wings)
            sc = _find_delta_strike(near_map["CE"], chain, entry_m_sys, 0.22, atm_k, step, True, 3)
            sp = _find_delta_strike(near_map["PE"], chain, entry_m_sys, 0.22, atm_k, step, False, 3)
            if sc is not None and sp is not None:
                for wn in (2, 4):
                    lc = sc + wn * step
                    lp = sp - wn * step
                    if all(
                        x in near_map[ot]
                        for ot, x in (("CE", sc), ("CE", lc), ("PE", sp), ("PE", lp))
                    ):
                        ic_legs = [
                            (near_map["CE"][sc], "SELL", 1),
                            (near_map["CE"][lc], "BUY", 1),
                            (near_map["PE"][sp], "SELL", 1),
                            (near_map["PE"][lp], "BUY", 1),
                        ]
                        w_ml = wn * step * near_lot * 0.75
                        _rec_b(f"IRON_CONDOR_W{wn}_NOSL", ic_legs, None, ml_override=w_ml)
                        _rec_b(f"IRON_CONDOR_W{wn}_SL35", ic_legs, 0.35, ml_override=w_ml)
                        _rec_b(
                            f"IRON_CONDOR_W{wn}_LEG25",
                            ic_legs,
                            None,
                            ml_override=w_ml,
                            per_leg_sl=0.25,
                        )

            # Iron Flies (sell ATM CE+PE, buy wings 2/4/6 steps out)
            for wn in (2, 4, 6):
                lc = atm_k + wn * step
                lp = atm_k - wn * step
                if all(
                    x in near_map[ot]
                    for ot, x in (("CE", atm_k), ("CE", lc), ("PE", atm_k), ("PE", lp))
                ):
                    fl_legs = [
                        (near_map["CE"][atm_k], "SELL", 1),
                        (near_map["CE"][lc], "BUY", 1),
                        (near_map["PE"][atm_k], "SELL", 1),
                        (near_map["PE"][lp], "BUY", 1),
                    ]
                    w_ml = wn * step * near_lot * 0.65
                    _rec_b(f"IRON_FLY_W{wn}_NOSL", fl_legs, None, ml_override=w_ml)
                    _rec_b(f"IRON_FLY_W{wn}_SL30", fl_legs, 0.30, ml_override=w_ml)
                    _rec_b(
                        f"IRON_FLY_W{wn}_LEG25", fl_legs, None, ml_override=w_ml, per_leg_sl=0.25
                    )

            # Calendar Spreads (real near-expiry SHORT vs next-expiry LONG!)
            if len(exp_list) >= 2:
                far_exp = exp_list[1]
                far_map = exp_maps[far_exp]
                if atm_k in near_map["CE"] and atm_k in far_map["CE"]:
                    _rec_b(
                        "CALENDAR_ATM_CE",
                        [(near_map["CE"][atm_k], "SELL", 1), (far_map["CE"][atm_k], "BUY", 1)],
                        None,
                        ml_override=spot_est * 0.015 * near_lot,
                    )
                if atm_k in near_map["PE"] and atm_k in far_map["PE"]:
                    _rec_b(
                        "CALENDAR_ATM_PE",
                        [(near_map["PE"][atm_k], "SELL", 1), (far_map["PE"][atm_k], "BUY", 1)],
                        None,
                        ml_override=spot_est * 0.015 * near_lot,
                    )
                c2, p2 = atm_k + 2 * step, atm_k - 2 * step
                if (
                    c2 in near_map["CE"]
                    and c2 in far_map["CE"]
                    and p2 in near_map["PE"]
                    and p2 in far_map["PE"]
                ):
                    _rec_b(
                        "DOUBLE_CALENDAR_2S",
                        [
                            (near_map["CE"][c2], "SELL", 1),
                            (far_map["CE"][c2], "BUY", 1),
                            (near_map["PE"][p2], "SELL", 1),
                            (far_map["PE"][p2], "BUY", 1),
                        ],
                        None,
                        ml_override=spot_est * 0.02 * near_lot,
                    )

    con.close()

    # Daily P&L correlation & portfolio combos
    daily_pnl: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for t in track_a.get("NAKED_FIXED_2R", []):
        if t.sl_bucket == "10-18%":
            daily_pnl["A_NAKED_10_18"][t.session_date] += t.net_by_tariff["STANDARD"]
    for tag, tlist in track_a.items():
        for t in tlist:
            daily_pnl[f"A_{tag}"][t.session_date] += t.net_by_tariff["STANDARD"]
    for tag, tlist in track_b.items():
        for t in tlist:
            daily_pnl[f"B_{tag}"][t.session_date] += t.net_by_tariff["STANDARD"]

    return {
        "days": days,
        "entry_time": entry_time,
        "track_a_all": {k: _summarize(v) for k, v in sorted(track_a.items())},
        "track_a_sl10_18": {
            k: _summarize([t for t in v if t.sl_bucket == "10-18%"])
            for k, v in sorted(track_a.items())
        },
        "track_a_sl_ge18": {
            k: _summarize([t for t in v if t.sl_bucket == ">=18%"])
            for k, v in sorted(track_a.items())
        },
        "track_a_by_root": {
            rt: {k: _summarize([t for t in v if t.root == rt]) for k, v in sorted(track_a.items())}
            for rt in ROOTS
        },
        "track_b_all": {k: _summarize(v) for k, v in sorted(track_b.items())},
        "track_b_non_expiry": {
            k: _summarize([t for t in v if not t.is_expiry]) for k, v in sorted(track_b.items())
        },
        "track_b_expiry_only": {
            k: _summarize([t for t in v if t.is_expiry]) for k, v in sorted(track_b.items())
        },
        "track_b_by_root": {
            rt: {k: _summarize([t for t in v if t.root == rt]) for k, v in sorted(track_b.items())}
            for rt in ROOTS
        },
        "daily_pnl": {k: dict(sorted(v.items())) for k, v in sorted(daily_pnl.items())},
    }


def _print_table(title: str, rows: dict[str, dict[str, Any]]) -> None:
    print(f"\n=== {title} ===")
    hdr = f"{'STRATEGY':24s} {'n':>3s} {'WR%':>5s} {'GROSS':>8s} {'CHG':>7s} {'NET_STD':>9s} {'NET_PRM':>8s} {'NET_FLT':>8s} {'PF':>5s} {'t':>5s} {'MDD':>8s} {'PK_MRG':>8s} {'ROI%':>6s}"
    print(hdr)
    for k, s in rows.items():
        if not s or s.get("n", 0) == 0:
            continue
        print(
            f"{k:24s} {s['n']:3d} {s['wr_pct']:5.1f} {s['gross_tot']:+8.0f} {s['chg_tot']:7.0f} "
            f"{s['net_tot']:+9.0f} {s['net_prime']:+8.0f} {s['net_flattrade']:+8.0f} "
            f"{s['pf']:5.2f} {s['t_stat']:+5.2f} {s['mdd']:8.0f} {s['peak_margin']:8.0f} {s['roi_on_avg_margin_pct']:+6.2f}"
        )


def _corr(a: list[float], b: list[float]) -> float:
    n = len(a)
    if n < 3:
        return 0.0
    ma, mb = sum(a) / n, sum(b) / n
    num = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    da = math.sqrt(sum((x - ma) ** 2 for x in a))
    db = math.sqrt(sum((y - mb) ** 2 for y in b))
    return round(num / (da * db), 2) if da > 1e-6 and db > 1e-6 else 0.0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--warehouse-dir", type=Path, default=_default_warehouse_dir())
    ap.add_argument("--min-date", default="20261210")
    ap.add_argument("--max-date", default="20261223")
    ap.add_argument("--entry-time", default="09:30")
    ap.add_argument("--json-out", type=Path, default=None)
    args = ap.parse_args()
    rep = run_evaluation(args.warehouse_dir, args.min_date, args.max_date, args.entry_time)
    print(
        f"REAL MULTI-LEG STRATEGY LAB | days={len(rep['days'])} ({rep['days'][0]}..{rep['days'][-1]}) | sys_entry={rep['entry_time']} IST | virtual_cap=INR 10,00,000"
    )
    _print_table("TRACK A — PAIRED ALERT SIGNALS (ALL SL)", rep["track_a_all"])
    _print_table("TRACK A — SL 10-18% SWEET SPOT", rep["track_a_sl10_18"])
    _print_table("TRACK A — SL >= 18% (WIDE STOP)", rep["track_a_sl_ge18"])
    _print_table("TRACK B — SYSTEMATIC HEDGED / CARRY / CALENDAR (ALL DAYS)", rep["track_b_all"])
    _print_table("TRACK B — NON-EXPIRY DAYS ONLY", rep["track_b_non_expiry"])
    _print_table(
        "TRACK B — EXPIRY DAYS ONLY (INCL +2% ELM & CAL REVOCATION)", rep["track_b_expiry_only"]
    )

    # Simple daily correlation matrix among top representatives
    days = rep["days"]
    dp = rep["daily_pnl"]
    pick = [
        k
        for k in (
            "A_NAKED_10_18",
            "A_NAKED_FIXED_2R",
            "A_DEBIT_SPREAD_2S",
            "A_CREDIT_SPREAD_2S",
            "B_IRON_CONDOR_W4_SL35",
            "B_IRON_FLY_W4_SL30",
            "B_IRON_FLY_W6_NOSL",
            "B_CALENDAR_ATM_CE",
            "B_DOUBLE_CALENDAR_2S",
        )
        if k in dp
    ]
    if pick:
        print("\n=== DAILY CORRELATION MATRIX (STANDARD ₹20, 10 FULL DAYS) ===")
        for i, k1 in enumerate(pick):
            v1 = [dp[k1].get(d, 0.0) for d in days]
            row = [f"{_corr(v1, [dp[k2].get(d, 0.0) for d in days]):+.2f}" for k2 in pick]
            print(f"  {k1:24s}: " + " ".join(row))
    if args.json_out:
        args.json_out.write_text(json.dumps(rep, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
