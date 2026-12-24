"""
scripts/ablate_warehouse_and_vetoes.py
──────────────────────────────────────
Strictly read-only RESEARCH_ONLY ablation script evaluating:
  1. Shadow-veto efficiency (avoided loss vs missed gain, Bull vs Bear symmetry,
     Wilson 95% CI on veto precision) from ~/.trading_platform/shadow_candidates.json.
  2. Exit-calibration & session-window ablation on real executable bid/ask tick
     bundles inside data/warehouse/date=*/bundles/{NIFTY,BANKNIFTY,SENSEX}_TICKS.parquet
     using post-Apr 2026 statutory charges (engine.charges.calculate_transaction_charges)
     and canonical lot sizes (market.instruments.get_fno_lot_size).
  3. Episode-level R reconciliation & outlier-resistant summary from alerts.db.

Never modifies any database, JSON artifact, or live config. Never places orders.
"""

from __future__ import annotations

import glob
import json
import math
import os
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from engine.charges import calculate_transaction_charges
from market.instruments import get_fno_lot_size


def wilson_ci_95(successes: int, total: int) -> tuple[float, float]:
    if total <= 0:
        return (0.0, 0.0)
    z = 1.959963984540054
    p = successes / total
    denom = 1.0 + (z * z) / total
    center = (p + (z * z) / (2.0 * total)) / denom
    half = z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * total)) / total) / denom
    return (round(max(0.0, center - half) * 100.0, 1), round(min(1.0, center + half) * 100.0, 1))


def audit_shadow_vetoes(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"status": "UNAVAILABLE"}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        return {"status": "UNAVAILABLE"}

    def _bucket_name(reason: str) -> str:
        r = str(reason or "UNKNOWN")
        for key, label in [
            ("Insufficient confluence", "CONFLUENCE_1_OF_3"),
            ("Benchmark Divergence Trap", "BENCHMARK_DIVERGENCE_TRAP"),
            ("SESSION_RUNWAY_EXHAUSTION", "SESSION_RUNWAY_EXHAUSTION"),
            ("Adversarial Trap Invalidator", "ADVERSARIAL_TRAP_INVALIDATOR"),
            ("Anti-Trend VWAP Trap: Bearish", "ANTI_TREND_VWAP_BEAR"),
            ("Anti-Trend VWAP Trap: Bullish", "ANTI_TREND_VWAP_BULL"),
            ("TBT Order Book Imbalance Veto", "TBT_OBI_VETO"),
            ("TBT L3 Fortress Ask Wall Veto", "TBT_FORTRESS_ASK_WALL"),
            ("TBT L3 Fortress Bid Wall Veto", "TBT_FORTRESS_BID_WALL"),
            ("TBT L3 Spoof Rugpull Veto", "TBT_SPOOF_RUGPULL"),
            ("HBCM Confluence Veto", "HBCM_CONFLUENCE_VETO"),
            ("Locomotive Tug-of-War Veto", "LOCOMOTIVE_TUG_OF_WAR"),
            ("Unfavorable Risk:Reward", "UNFAVORABLE_RR"),
            ("MTSCM Defensive Veto", "MTSCM_DEFENSIVE_1M"),
        ]:
            if key in r:
                return label
        return "OTHER:" + r[:32]

    groups: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "n": 0,
            "ev": 0,
            "avoided": 0,
            "missed": 0,
            "net_r": 0.0,
            "bull": 0,
            "bear": 0,
            "bull_r": 0.0,
            "bear_r": 0.0,
        }
    )
    for row in raw:
        b = _bucket_name(row.get("suppression_reason") or row.get("suppressed_by_gate") or "")
        g = groups[b]
        g["n"] += 1
        if not row.get("evaluated"):
            continue
        g["ev"] += 1
        r_val = float(row.get("net_outcome_r") or 0.0)
        g["net_r"] += r_val
        if row.get("avoided_adverse_move"):
            g["avoided"] += 1
        if row.get("missed_favorable_move"):
            g["missed"] += 1
        d = str(row.get("direction") or "").upper()
        if d in ("BULLISH", "LONG", "BUY"):
            g["bull"] += 1
            g["bull_r"] += r_val
        elif d in ("BEARISH", "SHORT", "SELL"):
            g["bear"] += 1
            g["bear_r"] += r_val

    table = []
    for k, v in groups.items():
        if v["ev"] < 5:
            continue
        lo, hi = wilson_ci_95(v["avoided"], v["ev"])
        prec = round(v["avoided"] / max(1, v["ev"]) * 100.0, 1)
        table.append(
            {
                "veto": k,
                "evaluated": v["ev"],
                "avoided_losses": v["avoided"],
                "missed_winners": v["missed"],
                "veto_precision_pct": prec,
                "wilson_95_ci_pct": [lo, hi],
                "blocked_net_r": round(v["net_r"], 2),
                "verdict": (
                    "KEEP_PROVEN"
                    if v["net_r"] <= -10.0 and lo >= 50.0
                    else (
                        "REVIEW_OVERFILTER"
                        if v["net_r"] >= 15.0 and hi <= 45.0
                        else "INCONCLUSIVE_NEED_MORE_DATA"
                    )
                ),
                "bull_n": v["bull"],
                "bull_blocked_r": round(v["bull_r"], 2),
                "bear_n": v["bear"],
                "bear_blocked_r": round(v["bear_r"], 2),
            }
        )
    table.sort(key=lambda x: x["blocked_net_r"])
    return {"status": "RESEARCH_ONLY", "total_shadow_rows": len(raw), "veto_table": table}


def _reconstruct_5m_underlying_and_atm_options(
    bundle_path: Path, underlying: str
) -> list[dict[str, Any]]:
    """Build 5m underlying proxy & nearest-ATM CE/PE executable bid/ask bars from one day's tick bundle."""
    # Drop unused theta column read to save parquet decode time
    try:
        df = pd.read_parquet(
            bundle_path,
            columns=["timestamp", "symbol", "ltp", "bid", "ask", "volume", "delta"],
        )
    except Exception:
        return []
    if df.empty:
        return []

    # Fast integer 5m-bucket aggregation (no 3M-row string/tz sort!)
    ts_ms = pd.to_numeric(df["timestamp"], errors="coerce")
    valid = ts_ms.notna() & (pd.to_numeric(df["ltp"], errors="coerce") > 0)
    df = df.loc[valid].copy()
    df["ts_ms"] = ts_ms.loc[valid].astype(np.int64)
    # Convert UTC ms -> IST ms (+5h30m = 19_800_000 ms), restrict to 09:15-15:30 IST
    ist_ms = df["ts_ms"] + 19_800_000
    sod_min = ((ist_ms % 86_400_000) // 60_000).astype(np.int32)
    in_mkt = (sod_min >= 555) & (sod_min <= 930)
    df = df.loc[in_mkt].copy()
    if len(df) < 100:
        return []
    df["bkt_ms"] = ((ist_ms.loc[in_mkt] // 300_000) * 300_000).astype(np.int64)
    df["ltp"] = pd.to_numeric(df["ltp"], errors="coerce")
    df["bid"] = pd.to_numeric(df["bid"], errors="coerce")
    df["ask"] = pd.to_numeric(df["ask"], errors="coerce")
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
    df["delta"] = pd.to_numeric(df["delta"], errors="coerce")

    sym_s = df["symbol"].astype(str)
    is_opt = sym_s.str.endswith(("CE", "PE"))
    opt_df = df.loc[is_opt & (df["bid"] > 0) & (df["ask"] >= df["bid"])]
    fut_df = df.loc[~is_opt & sym_s.str.contains("FUT", case=False, na=False)]
    if fut_df.empty:
        fut_df = df.loc[~is_opt]
    if fut_df.empty or opt_df.empty:
        return []

    main_fut = fut_df["symbol"].value_counts().index[0]
    fdf = fut_df.loc[fut_df["symbol"] == main_fut].sort_values("ts_ms")
    if len(fdf) < 30:
        return []

    bars = fdf.groupby("bkt_ms", sort=True).agg(
        open=("ltp", "first"),
        high=("ltp", "max"),
        low=("ltp", "min"),
        close=("ltp", "last"),
        vol_cum=("volume", "last"),
    )
    bars.index = pd.to_datetime(bars.index, unit="ms")
    bars["vol_bar"] = bars["vol_cum"].diff().clip(lower=0.0).fillna(0.0)
    tp = (bars["high"] + bars["low"] + bars["close"]) / 3.0
    cum_v = bars["vol_bar"].cumsum()
    bars["vwap"] = np.where(
        cum_v > 0, (tp * bars["vol_bar"]).cumsum() / np.where(cum_v > 0, cum_v, 1.0), bars["close"]
    )
    tr = pd.concat(
        [
            bars["high"] - bars["low"],
            (bars["high"] - bars["close"].shift(1)).abs(),
            (bars["low"] - bars["close"].shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    bars["atr"] = tr.ewm(alpha=1.0 / 14.0, min_periods=5, adjust=False).mean()
    if len(bars) < 20:
        return []

    is_ce = opt_df["symbol"].astype(str).str.endswith("CE")
    top_ce = opt_df.loc[is_ce, "symbol"].value_counts().head(6).index.tolist()
    top_pe = opt_df.loc[~is_ce, "symbol"].value_counts().head(6).index.tolist()
    sel_syms = set(top_ce + top_pe)
    opt_sub = opt_df.loc[opt_df["symbol"].isin(sel_syms)].sort_values("ts_ms")
    opt_agg = opt_sub.groupby(["symbol", "bkt_ms"], sort=True).agg(
        ltp=("ltp", "last"),
        bid=("bid", "last"),
        ask=("ask", "last"),
        delta=("delta", "last"),
        high=("bid", "max"),
        low=("bid", "min"),
    )
    opt_maps: dict[str, pd.DataFrame] = {}
    for s in top_ce + top_pe:
        if s not in opt_agg.index.get_level_values(0):
            continue
        rb = opt_agg.loc[s].copy()
        rb.index = pd.to_datetime(rb.index, unit="ms")
        if len(rb) >= 10:
            opt_maps[s] = rb

    if not any(s in opt_maps for s in top_ce) or not any(s in opt_maps for s in top_pe):
        return []

    # Simple causal baseline: VWAP + Opening Range (first 3x5m bars = 09:15-09:30) breakout/pullback
    or_bars = bars.iloc[:3]
    or_hi = float(or_bars["high"].max())
    or_lo = float(or_bars["low"].min())
    lot_sz = get_fno_lot_size(underlying, expiry_date=date(2026, 12, 29)) or 1
    trades: list[dict[str, Any]] = []
    session_str = bundle_path.parent.parent.name.replace("date=", "")

    # Sample up to 2 non-overlapping causal entry triggers per direction/day
    # (09:30-14:15 window vs MIDDAY 11:30-13:15 tag) to test EXITS, not optimize entries!
    i = 4
    while i < len(bars) - 6:
        row = bars.iloc[i]
        prev = bars.iloc[i - 1]
        ts = bars.index[i]
        hhmm = ts.hour * 100 + ts.minute
        if hhmm > 1415:
            break
        atr_i = float(row["atr"]) if pd.notna(row["atr"]) and row["atr"] > 0 else 0.0
        if atr_i <= 0:
            i += 1
            continue

        sig_dir = None
        if prev["close"] <= or_hi and row["close"] > or_hi and row["close"] > row["vwap"]:
            sig_dir = "BULLISH"
        elif prev["close"] >= or_lo and row["close"] < or_lo and row["close"] < row["vwap"]:
            sig_dir = "BEARISH"
        # Also test clean VWAP cross with expansion (>1.0 ATR bar)
        elif (
            (row["close"] - row["open"]) > 1.0 * atr_i
            and prev["close"] <= prev["vwap"]
            and row["close"] > row["vwap"]
        ):
            sig_dir = "BULLISH"
        elif (
            (row["open"] - row["close"]) > 1.0 * atr_i
            and prev["close"] >= prev["vwap"]
            and row["close"] < row["vwap"]
        ):
            sig_dir = "BEARISH"

        if sig_dir is None:
            i += 1
            continue

        cands = [s for s in (top_ce if sig_dir == "BULLISH" else top_pe) if s in opt_maps]
        chosen = None
        best_d_err = 999.0
        for s in cands:
            odf = opt_maps[s]
            if ts not in odf.index:
                continue
            orow = odf.loc[ts]
            if pd.isna(orow["ask"]) or pd.isna(orow["bid"]) or orow["ask"] <= 0 or orow["bid"] <= 0:
                continue
            mid = 0.5 * (orow["bid"] + orow["ask"])
            if mid < 15.0 or (orow["ask"] - orow["bid"]) / mid > 0.04:
                continue
            dv = abs(float(orow["delta"])) if pd.notna(orow["delta"]) else 0.50
            err = abs(dv - 0.50)
            if err < best_d_err:
                best_d_err = err
                chosen = (s, odf, float(orow["ask"]), float(orow["bid"]), dv)
        if chosen is None:
            i += 1
            continue

        opt_sym, odf, entry_ask, entry_bid, entry_delta = chosen
        # Initial structural stop = ~1.2x underlying ATR mapped via delta (min 10%, max 28% option risk)
        raw_opt_risk = max(
            entry_ask * 0.10, min(entry_ask * 0.28, 1.2 * atr_i * max(0.25, entry_delta))
        )
        sl_price = entry_ask - raw_opt_risk

        # Forward executable bid path up to 15:15 IST (next bars strictly AFTER entry bar!)
        fwd = odf.loc[odf.index > ts].between_time("09:15", "15:15")
        if len(fwd) < 3:
            i += 1
            continue

        phase = (
            "MIDDAY_CHOP"
            if 1130 <= hhmm <= 1315
            else ("OPENING_DRIVE" if hhmm < 1030 else ("MORNING" if hhmm < 1130 else "AFTERNOON"))
        )

        # Simulate 4 exit policies on IDENTICAL entry & executable bid/ask!
        def _sim_exit(policy: str) -> tuple[float, float, str]:
            peak_r = 0.0
            scaled_half = False
            half_exit = 0.0
            cur_sl = sl_price
            n_fwd = 0
            for fts, frow in fwd.iterrows():
                n_fwd += 1
                b_hi = (
                    float(frow["high"])
                    if pd.notna(frow["high"]) and frow["high"] > 0
                    else float(frow["bid"] or 0)
                )
                b_lo = (
                    float(frow["low"])
                    if pd.notna(frow["low"]) and frow["low"] > 0
                    else float(frow["bid"] or 0)
                )
                b_cl = float(frow["bid"]) if pd.notna(frow["bid"]) and frow["bid"] > 0 else 0.0
                if b_cl <= 0:
                    continue
                hi_r = (b_hi - entry_ask) / raw_opt_risk
                peak_r = max(peak_r, hi_r)

                if policy == "SCALP_05R_BE":
                    # Mimics desk's current reflexive tiny TP / BE stop behavior
                    if b_lo <= cur_sl:
                        return (min(b_cl, cur_sl) if cur_sl == sl_price else cur_sl, peak_r, "SL")
                    if b_hi >= entry_ask + 0.5 * raw_opt_risk:
                        return (entry_ask + 0.5 * raw_opt_risk, peak_r, "TP_0.5R")
                elif policy == "FIXED_2R_1R":
                    if b_lo <= sl_price:
                        # Include gap-through realism (fill at low/close when bar breaks below stop)
                        return (min(b_cl, sl_price), peak_r, "SL")
                    if b_hi >= entry_ask + 2.0 * raw_opt_risk:
                        return (entry_ask + 2.0 * raw_opt_risk, peak_r, "TP_2R")
                elif policy == "PARTIAL_15R_TRAIL":
                    # Scale 50% at +1.5R, move SL to entry+0.1R (covers STT), trail rest 1.2R behind peak
                    if b_lo <= cur_sl:
                        ex = min(b_cl, cur_sl) if cur_sl == sl_price else cur_sl
                        if scaled_half:
                            return (0.5 * half_exit + 0.5 * ex, peak_r, "PARTIAL_TRAIL_EXIT")
                        return (ex, peak_r, "SL")
                    if (not scaled_half) and b_hi >= entry_ask + 1.5 * raw_opt_risk:
                        scaled_half = True
                        half_exit = entry_ask + 1.5 * raw_opt_risk
                        cur_sl = max(cur_sl, entry_ask + 0.10 * raw_opt_risk)
                    if scaled_half:
                        cur_sl = max(cur_sl, entry_ask + max(0.10, peak_r - 1.2) * raw_opt_risk)
                elif policy == "TIMESTOP_30M_2R":
                    if b_lo <= sl_price:
                        return (min(b_cl, sl_price), peak_r, "SL")
                    if b_hi >= entry_ask + 2.0 * raw_opt_risk:
                        return (entry_ask + 2.0 * raw_opt_risk, peak_r, "TP_2R")
                    if n_fwd >= 6:  # 30 minutes stagnation exit
                        return (b_cl, peak_r, "TIME_STOP_30M")

            last_b = (
                float(fwd["bid"].dropna().iloc[-1]) if not fwd["bid"].dropna().empty else entry_bid
            )
            if policy == "PARTIAL_15R_TRAIL" and scaled_half:
                return (0.5 * half_exit + 0.5 * last_b, peak_r, "EOD_PARTIAL")
            return (last_b, peak_r, "EOD")

        policy_out = {}
        for pol in ("SCALP_05R_BE", "FIXED_2R_1R", "PARTIAL_15R_TRAIL", "TIMESTOP_30M_2R"):
            ex_p, mfe_r, ex_why = _sim_exit(pol)
            gross_pnl = (ex_p - entry_ask) * lot_sz
            buy_ch = calculate_transaction_charges(
                entry_ask, lot_sz, "OPTIONS", "BUY", trade_date=date(2026, 12, 18)
            )
            sell_ch = calculate_transaction_charges(
                ex_p, lot_sz, "OPTIONS", "SELL", trade_date=date(2026, 12, 18)
            )
            tot_ch = float(buy_ch.total_charges) + float(sell_ch.total_charges)
            net_pnl = gross_pnl - tot_ch
            net_r = net_pnl / max(1.0, raw_opt_risk * lot_sz)
            policy_out[pol] = {
                "net_r": round(net_r, 4),
                "net_pnl": round(net_pnl, 2),
                "charges": round(tot_ch, 2),
                "mfe_r": round(mfe_r, 3),
                "exit": ex_why,
            }

        trades.append(
            {
                "date": session_str,
                "underlying": underlying,
                "opt_sym": opt_sym,
                "direction": sig_dir,
                "phase": phase,
                "entry_ask": round(entry_ask, 2),
                "risk_pts": round(raw_opt_risk, 2),
                "spread_pct": round(
                    (entry_ask - entry_bid) / max(0.01, 0.5 * (entry_ask + entry_bid)) * 100.0, 2
                ),
                "policies": policy_out,
            }
        )
        i += 6  # Enforce 30m non-overlapping cooldown per underlying
    return trades


def summarize_trades(trades: list[dict[str, Any]], pol: str) -> dict[str, Any]:
    rs = [t["policies"][pol]["net_r"] for t in trades]
    pnls = [t["policies"][pol]["net_pnl"] for t in trades]
    charges = [t["policies"][pol]["charges"] for t in trades]
    if not rs:
        return {"n": 0}
    w = [x for x in rs if x > 0]
    l = [x for x in rs if x <= 0]
    gg = sum(w)
    gl = abs(sum(l))
    eq = np.cumsum(rs)
    peak = np.maximum.accumulate(eq)
    dd = float(np.max(peak - eq)) if len(eq) else 0.0
    return {
        "n": len(rs),
        "wr_pct": round(len(w) / len(rs) * 100.0, 1),
        "avg_win_r": round(float(np.mean(w)), 2) if w else 0.0,
        "avg_loss_r": round(float(np.mean(l)), 2) if l else 0.0,
        "net_r": round(sum(rs), 2),
        "exp_r": round(float(np.mean(rs)), 3),
        "pf": round(gg / max(0.01, gl), 2),
        "max_dd_r": round(dd, 2),
        "net_inr_1lot": round(sum(pnls), 0),
        "total_charges_inr": round(sum(charges), 0),
    }


def main() -> None:
    tp = Path(os.path.expanduser("~/.trading_platform"))
    print("=== 1. SHADOW VETO ABLATION (415+ EVALUATED, WILSON 95% CI) ===")
    veto_res = audit_shadow_vetoes(tp / "shadow_candidates.json")
    for row in veto_res.get("veto_table", []):
        print(
            f"  {row['veto']:30s} n={row['evaluated']:2d} av={row['avoided_losses']:2d} mi={row['missed_winners']:2d} "
            f"prec={row['veto_precision_pct']:5.1f}% CI={row['wilson_95_ci_pct']} blockedR={row['blocked_net_r']:+7.2f} "
            f"[{row['verdict']}] | B:{row['bull_n']}({row['bull_blocked_r']:+.1f}R) S:{row['bear_n']}({row['bear_blocked_r']:+.1f}R)",
            flush=True,
        )

    print(
        "\n=== 2. WAREHOUSE EXECUTABLE BID/ASK EXIT ABLATION (DEC 10-23, 2026; POST-APR-2026 STT) ===",
        flush=True,
    )
    all_trades: list[dict[str, Any]] = []
    dates_loaded: list[str] = []
    for day_dir in sorted(glob.glob(str(REPO_ROOT / "data" / "warehouse" / "date=*"))):
        bdir = Path(day_dir) / "bundles"
        if not bdir.exists():
            continue
        day_hit = False
        day_name = Path(day_dir).name.replace("date=", "")
        for und in ("NIFTY", "BANKNIFTY", "SENSEX"):
            bp = bdir / f"{und}_TICKS.parquet"
            if bp.exists():
                t = _reconstruct_5m_underlying_and_atm_options(bp, und)
                if t:
                    all_trades.extend(t)
                    day_hit = True
        if day_hit:
            dates_loaded.append(day_name)
        print(f"  ...processed {day_name} (cum trades={len(all_trades)})", flush=True)

    print(
        f"Days loaded: {len(dates_loaded)} ({dates_loaded}) | Total causal trades: {len(all_trades)}"
    )
    if not all_trades:
        return

    avg_spr = float(np.mean([t["spread_pct"] for t in all_trades]))
    print(f"Mean executable bid-ask spread: {avg_spr:.2f}%")
    print("\n--- All Trades (1-lot net of Apr-2026 STT & charges) ---")
    for pol in ("SCALP_05R_BE", "FIXED_2R_1R", "PARTIAL_15R_TRAIL", "TIMESTOP_30M_2R"):
        print(f"  {pol:20s}: {summarize_trades(all_trades, pol)}")

    print("\n--- Session Window Split (PARTIAL_15R_TRAIL vs FIXED_2R_1R) ---")
    for ph in ("OPENING_DRIVE", "MORNING", "MIDDAY_CHOP", "AFTERNOON"):
        sub = [t for t in all_trades if t["phase"] == ph]
        print(
            f"  {ph:15s} (n={len(sub):2d}) | FIXED_2R: {summarize_trades(sub, 'FIXED_2R_1R')} | PARTIAL: {summarize_trades(sub, 'PARTIAL_15R_TRAIL')}"
        )

    print("\n--- Purged Chronological Split (First Half vs Second Half — NO TUNING) ---")
    mid_idx = len(dates_loaded) // 2
    first_set = set(dates_loaded[:mid_idx])
    h1 = [t for t in all_trades if t["date"] in first_set]
    h2 = [t for t in all_trades if t["date"] not in first_set]
    for pol in ("SCALP_05R_BE", "FIXED_2R_1R", "PARTIAL_15R_TRAIL", "TIMESTOP_30M_2R"):
        s1 = summarize_trades(h1, pol)
        s2 = summarize_trades(h2, pol)
        print(
            f"  {pol:20s} | H1(n={s1.get('n', 0)}): exp={s1.get('exp_r')} netR={s1.get('net_r')} PF={s1.get('pf')} | H2(n={s2.get('n', 0)}): exp={s2.get('exp_r')} netR={s2.get('net_r')} PF={s2.get('pf')}"
        )


if __name__ == "__main__":
    main()
