"""
engine/replay/options_event_replay.py
─────────────────────────────────────
Option chain snapshot payoff evaluation and MarketEventBus historical tape replay.
"""

from __future__ import annotations

import logging
from datetime import datetime, time as dtime
from pathlib import Path
from typing import Any, Optional, Sequence

import numpy as np
import pandas as pd

from engine.charges import calculate_transaction_charges
from market.ohlcv_utils import (
    ensure_tz_naive_index,
    ensure_tz_naive_series,
    ensure_tz_naive_ts,
)

logger = logging.getLogger("engine.options_replay")


def load_warehouse_option_chain_snapshots_batch(
    underlyings: Sequence[str],
    *,
    warehouse_roots: Optional[Sequence[Path]] = None,
    min_timestamps: int = 8,
) -> dict[str, pd.DataFrame]:
    """Load archived multi-strike option_chains parquets across TickWarehouse & HistoricalWarehouse roots."""
    targets = [str(u or "").upper().strip() for u in underlyings if str(u or "").strip()]
    results: dict[str, pd.DataFrame] = {}
    if not targets:
        return results

    roots: list[Path] = []
    if warehouse_roots is not None:
        roots.extend(Path(r) for r in warehouse_roots)
    else:
        from config.paths import app_data_path

        for cand_root in (Path("data/warehouse"), app_data_path("warehouse")):
            if cand_root not in roots:
                roots.append(cand_root)

    for sym_u in targets:
        frames: list[pd.DataFrame] = []
        seen_files: set[str] = set()
        for root in roots:
            if not root.exists():
                continue
            for p_dir in sorted(root.iterdir()):
                if not p_dir.is_dir() or not p_dir.name.startswith("date="):
                    continue
                sym_dir = p_dir / "option_chains" / sym_u
                if not sym_dir.is_dir():
                    continue
                for pf in sorted(sym_dir.glob("*.parquet")):
                    key = str(pf.resolve())
                    if key in seen_files:
                        continue
                    seen_files.add(key)
                    try:
                        df_p = pd.read_parquet(pf)
                        if df_p is not None and not df_p.empty:
                            frames.append(df_p)
                    except Exception as exc_pq:
                        logger.debug(
                            "[OptionsReplay] Option chain parquet skipped %s: %s", pf, exc_pq
                        )

        if not frames:
            continue
        chain = pd.concat(frames, ignore_index=True)
        if "timestamp" not in chain.columns:
            continue
        dt_s = pd.to_datetime(chain["timestamp"], unit="ms", errors="coerce", utc=True)
        chain = chain.loc[dt_s.notna()].copy()
        if chain.empty:
            continue
        dt_ist = ensure_tz_naive_series(dt_s.loc[chain.index], tz_convert="Asia/Kolkata")
        mins = dt_ist.dt.hour * 60 + dt_ist.dt.minute
        chain = chain.loc[(mins >= 9 * 60 + 20) & (mins <= 15 * 60 + 25)].copy()
        if chain.empty or chain["timestamp"].nunique() < min_timestamps:
            continue
        chain["dt_ist"] = dt_ist.loc[chain.index]

        # Backfill missing historical snapshot spot strictly via vectorized Put-Call Parity
        has_missing_spot = "spot" not in chain.columns or int(chain["spot"].notna().sum()) == 0
        if has_missing_spot:
            bid_v = (
                chain["bid"].fillna(0.0).to_numpy(dtype=float)
                if "bid" in chain.columns
                else np.zeros(len(chain))
            )
            ask_v = (
                chain["ask"].fillna(0.0).to_numpy(dtype=float)
                if "ask" in chain.columns
                else np.zeros(len(chain))
            )
            ltp_v = (
                chain["ltp"].fillna(0.0).to_numpy(dtype=float)
                if "ltp" in chain.columns
                else np.zeros(len(chain))
            )
            mid_v = np.where((bid_v > 0) & (ask_v > 0), 0.5 * (bid_v + ask_v), ltp_v)
            tmp_m = pd.DataFrame(
                {
                    "timestamp": chain["timestamp"].to_numpy(),
                    "strike": chain["strike"].to_numpy(dtype=float),
                    "option_type": chain["option_type"].astype(str).to_numpy(),
                    "mid": mid_v,
                }
            )
            ce_m = tmp_m[tmp_m["option_type"] == "CE"].drop_duplicates(["timestamp", "strike"])
            pe_m = tmp_m[tmp_m["option_type"] == "PE"].drop_duplicates(["timestamp", "strike"])
            merged_cp = ce_m.merge(pe_m, on=["timestamp", "strike"], suffixes=("_ce", "_pe"))
            if not merged_cp.empty:
                merged_cp["abs_diff"] = (merged_cp["mid_ce"] - merged_cp["mid_pe"]).abs()
                merged_cp["parity_spot"] = (
                    merged_cp["strike"] + merged_cp["mid_ce"] - merged_cp["mid_pe"]
                )
                cnts = merged_cp.groupby("timestamp")["strike"].transform("count")
                merged_cp = merged_cp[cnts >= 3]
                if not merged_cp.empty:
                    best_idx = merged_cp.groupby("timestamp")["abs_diff"].idxmin()
                    spot_map = (
                        merged_cp.loc[best_idx].set_index("timestamp")["parity_spot"].to_dict()
                    )
                    chain["spot"] = chain["timestamp"].map(spot_map)
                else:
                    chain["spot"] = np.nan
            else:
                chain["spot"] = np.nan
            chain.attrs["spot_source"] = "PARITY_INFERRED"
        else:
            chain.attrs["spot_source"] = "RECORDED_SPOT"

        chain = (
            chain.dropna(subset=["spot"])
            .sort_values(["timestamp", "strike", "option_type"])
            .reset_index(drop=True)
        )
        if chain["timestamp"].nunique() >= min_timestamps:
            chain.attrs["provenance"] = "WAREHOUSE_OPTION_CHAIN_TAPE"
            chain.attrs["underlying"] = sym_u
            results[sym_u] = chain
    return results


def _chain_leg_quote(tbl: Any, strike: float) -> tuple[float, float, float]:
    """Return executable (bid, ask, abs_delta) from a dict cache or single side option-chain slice."""
    if isinstance(tbl, dict):
        return tbl.get(strike, (0.0, 0.0, 0.0))
    if tbl.empty or strike not in tbl.index:
        return (0.0, 0.0, 0.0)
    r = tbl.loc[strike]
    if isinstance(r, pd.DataFrame):
        r = r.iloc[0]
    bid = (
        float(r["bid"])
        if pd.notna(r.get("bid")) and float(r["bid"]) > 0
        else float(r.get("ltp") or 0.0)
    )
    ask = (
        float(r["ask"])
        if pd.notna(r.get("ask")) and float(r["ask"]) > 0
        else float(r.get("ltp") or 0.0)
    )
    delta = abs(float(r["delta"])) if pd.notna(r.get("delta")) else 0.0
    return (bid, ask, delta)


def _side_quote_map(tbl: pd.DataFrame) -> dict[float, tuple[float, float, float]]:
    """Pre-extract O(1) float quote tuples keyed by strike for fast replay walks."""
    qmap: dict[float, tuple[float, float, float]] = {}
    if tbl.empty:
        return qmap
    strikes = tbl.index.to_numpy(dtype=float)
    bids = tbl["bid"].to_numpy(dtype=float) if "bid" in tbl.columns else np.zeros(len(tbl))
    asks = tbl["ask"].to_numpy(dtype=float) if "ask" in tbl.columns else np.zeros(len(tbl))
    ltps = tbl["ltp"].to_numpy(dtype=float) if "ltp" in tbl.columns else np.zeros(len(tbl))
    deltas = tbl["delta"].to_numpy(dtype=float) if "delta" in tbl.columns else np.zeros(len(tbl))
    for k, b, a, l, d in zip(strikes, bids, asks, ltps, deltas):
        l_f = float(l) if np.isfinite(l) and l > 0 else 0.0
        b_f = float(b) if np.isfinite(b) and b > 0 else l_f
        a_f = float(a) if np.isfinite(a) and a > 0 else l_f
        d_f = abs(float(d)) if np.isfinite(d) else 0.0
        qmap[float(k)] = (b_f, a_f, d_f)
    return qmap


def build_option_chain_snapshots(chain_df: pd.DataFrame) -> list[dict[str, Any]]:
    """Build chronological ~5m option chain snapshots once for repeated multi-payoff replay."""
    if chain_df is None or chain_df.empty or "timestamp" not in chain_df.columns:
        return []
    uniq_ts = np.sort(chain_df["timestamp"].unique())
    kept_ts: list[int] = []
    for t_v in uniq_ts:
        ti = int(t_v)
        if not kept_ts or (ti - kept_ts[-1]) >= 270_000:
            kept_ts.append(ti)
    thinned = chain_df[chain_df["timestamp"].isin(kept_ts)]
    snapshots: list[dict[str, Any]] = []
    for ts_v, g in thinned.groupby("timestamp", sort=True):
        ce = g[g["option_type"] == "CE"].drop_duplicates("strike").set_index("strike")
        pe = g[g["option_type"] == "PE"].drop_duplicates("strike").set_index("strike")
        if len(ce) < 4 or len(pe) < 4:
            continue
        spot = float(g["spot"].iloc[0])
        exp_str = str(g["expiry"].iloc[0] or "") if "expiry" in g.columns else ""
        dt_val = (
            pd.Timestamp(g["dt_ist"].iloc[0])
            if "dt_ist" in g.columns
            else ensure_tz_naive_ts(
                pd.to_datetime(int(ts_v), unit="ms", utc=True), tz_convert="Asia/Kolkata"
            )
        )
        cg = (
            (ce["gamma"].fillna(0.0) * ce["oi"].fillna(0.0)).abs()
            if "gamma" in ce.columns and "oi" in ce.columns
            else pd.Series(dtype=float)
        )
        pg = (
            (pe["gamma"].fillna(0.0) * pe["oi"].fillna(0.0)).abs()
            if "gamma" in pe.columns and "oi" in pe.columns
            else pd.Series(dtype=float)
        )
        call_wall = (
            float(cg.idxmax()) if not cg.empty and cg.max() > 0 else float(ce.index[len(ce) // 2])
        )
        put_wall = (
            float(pg.idxmax()) if not pg.empty and pg.max() > 0 else float(pe.index[len(pe) // 2])
        )
        atm_k = (
            float(min(ce.index.intersection(pe.index), key=lambda k: abs(k - spot)))
            if len(ce.index.intersection(pe.index))
            else round(spot / 50.0) * 50.0
        )
        snapshots.append(
            {
                "ts": int(ts_v),
                "dt": dt_val,
                "date": dt_val.strftime("%Y-%m-%d"),
                "expiry_date": exp_str,
                "is_0dte": bool(exp_str and exp_str == dt_val.strftime("%Y-%m-%d")),
                "spot": spot,
                "atm": atm_k,
                "call_wall": call_wall,
                "put_wall": put_wall,
                "ce": ce,
                "pe": pe,
                "ce_map": _side_quote_map(ce),
                "pe_map": _side_quote_map(pe),
            }
        )
    return snapshots


def evaluate_option_chain_payoffs(
    chain_df: Optional[pd.DataFrame],
    entry_timestamps: Sequence[Any],
    *,
    direction: str = "BULLISH",
    structure: str = "CREDIT_VERTICAL",
    underlying: str = "NIFTY",
    lot_size: Optional[int] = None,
    horizon_bars: int = 12,
    broker: str = "fyers",
    broker_plan: str = "PRIME",
    prepared_snapshots: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Simulate real bid/ask + Apr-2026 costs across 4 defined option structures on archived chain tapes."""
    struct_u = str(structure or "CREDIT_VERTICAL").upper().strip()
    if not entry_timestamps or (
        prepared_snapshots is None and (chain_df is None or chain_df.empty)
    ):
        return {
            "status": "UNCALIBRATED",
            "structure": struct_u,
            "provenance": "UNAVAILABLE",
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate_pct": None,
            "net_expectancy_r": None,
            "profit_factor": None,
            "outcomes": [],
        }

    snapshots = (
        prepared_snapshots
        if prepared_snapshots is not None
        else build_option_chain_snapshots(chain_df)  # type: ignore[arg-type]
    )

    und_u = str(underlying or "NIFTY").upper().strip()
    explicit_lot_size = int(lot_size) if lot_size is not None else None
    default_lot_size = 65 if und_u == "NIFTY" else 30
    lot_cache: dict[str, int] = {}

    def _lot_for_snapshot(snap: Any, td: str) -> int:
        if explicit_lot_size is not None:
            return explicit_lot_size
        exp_raw = (
            snap.get("expiry_date") or snap.get("expiry")
            if isinstance(snap, dict)
            else getattr(snap, "expiry_date", None) or getattr(snap, "expiry", None)
        )
        exp_key = str(exp_raw or "").strip()[:10] or td
        if exp_key not in lot_cache:
            from market.instruments import get_fno_lot_size

            lot_cache[exp_key] = int(
                get_fno_lot_size(und_u, expiry_date=exp_key) or default_lot_size
            )
        return lot_cache[exp_key]

    exch = "BFO" if und_u in ("SENSEX", "BANKEX") else "NFO"
    wing_step = 500.0 if und_u in ("BANKNIFTY", "SENSEX", "BANKEX") else 200.0

    if len(snapshots) < 5:
        return {
            "status": "UNCALIBRATED",
            "structure": struct_u,
            "provenance": "WAREHOUSE_OPTION_CHAIN_TAPE",
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate_pct": None,
            "net_expectancy_r": None,
            "profit_factor": None,
            "outcomes": [],
        }

    snap_times = np.array([s["dt"].value for s in snapshots], dtype=np.int64)

    def _charges(px: float, side: str, td: str, qty: int) -> float:
        return float(
            calculate_transaction_charges(
                segment="OPTIONS",
                side=side,
                price=max(0.05, float(px)),
                quantity=int(qty),
                exchange=exch,
                broker=broker,
                broker_plan=broker_plan,
                order_channel="API",
                trade_date=td,
            ).total_charges
        )

    def _pick_delta_strike(tbl: Any, target_d: float, fallback: float) -> float:
        if isinstance(tbl, dict):
            cand = [(abs(d - target_d), k) for k, (b, _, d) in tbl.items() if b > 0.5 and d > 0]
            return float(min(cand)[1]) if cand else fallback
        if "delta" not in tbl.columns:
            return fallback
        sub = tbl[tbl["delta"].notna() & (tbl.get("bid", 0).fillna(0) > 0.5)]
        if sub.empty:
            return fallback
        return float((sub["delta"].abs() - target_d).abs().idxmin())

    bull = str(direction).upper().strip() in ("BULLISH", "BULL", "LONG", "BUY")
    outcomes: list[dict[str, Any]] = []
    last_exit_idx = -1

    for raw_t in entry_timestamps:
        t_val = ensure_tz_naive_ts(raw_t, tz_convert="Asia/Kolkata")
        t_ns = t_val.value if t_val is not None else 0
        idx0 = int(np.searchsorted(snap_times, t_ns, side="left"))
        if idx0 <= last_exit_idx or idx0 >= len(snapshots) - 2:
            continue
        s0 = snapshots[idx0]
        # Same-session bounded forward horizon
        fwd = [
            x
            for x in snapshots[idx0 + 1 : idx0 + 1 + max(2, horizon_bars)]
            if x["date"] == s0["date"]
        ]
        if len(fwd) < 2:
            continue

        # Mandatory 0-DTE afternoon short-gamma protection (prevents 11:15+ expiry gamma spikes)
        if (
            struct_u in ("CREDIT_VERTICAL", "IRON_CONDOR")
            and s0["is_0dte"]
            and s0["dt"].time() >= dtime(11, 15)
        ):
            continue

        td = s0["date"]
        snap_lot = _lot_for_snapshot(s0, td)
        r_val: Optional[float] = None
        exit_idx = idx0 + len(fwd)

        if struct_u == "NAKED_LONG":
            raw_side = "ce" if bull else "pe"
            side_key = "ce_map" if bull else "pe_map"
            _, ask0, _ = _chain_leg_quote(s0.get(side_key, s0[raw_side]), s0["atm"])
            if ask0 <= 5.0:
                continue
            risk = max(ask0 * 0.25, 5.0)
            sl_p = ask0 - risk
            pt_p = ask0 + 2.0 * risk
            be_trigger = ask0 + 1.50 * risk  # Phase 0 delayed BE threshold
            be_armed = False
            exit_p = _chain_leg_quote(fwd[-1].get(side_key, fwd[-1][raw_side]), s0["atm"])[0]
            for j, x in enumerate(fwd, start=1):
                bid_x, _, _ = _chain_leg_quote(x.get(side_key, x[raw_side]), s0["atm"])
                if bid_x <= 0:
                    continue
                if bid_x >= be_trigger:
                    be_armed = True
                active_sl = max(sl_p, ask0 * 1.002) if be_armed else sl_p
                if bid_x <= active_sl or bid_x >= pt_p:
                    exit_p = bid_x
                    exit_idx = idx0 + j
                    break
            if exit_p > 0:
                cost = _charges(ask0, "BUY", td, snap_lot) + _charges(exit_p, "SELL", td, snap_lot)
                net_inr = (exit_p - ask0) * snap_lot - cost
                r_val = net_inr / (risk * snap_lot)

        elif struct_u == "DEBIT_VERTICAL":
            raw_side = "ce" if bull else "pe"
            side_key = "ce_map" if bull else "pe_map"
            k_long = s0["atm"]
            k_short = k_long + wing_step if bull else k_long - wing_step
            s0_side = s0.get(side_key, s0[raw_side])
            _, ask_l0, _ = _chain_leg_quote(s0_side, k_long)
            bid_s0, _, _ = _chain_leg_quote(s0_side, k_short)
            debit0 = ask_l0 - bid_s0
            if ask_l0 <= 5.0 or bid_s0 <= 0.5 or debit0 <= 10.0:
                continue
            risk_ds = max(debit0 * 0.50, 5.0)
            tp_ds = debit0 + min(wing_step - debit0, debit0) * 0.55
            sl_ds = debit0 - risk_ds
            cost = _charges(ask_l0, "BUY", td, snap_lot) + _charges(bid_s0, "SELL", td, snap_lot)
            last_l, last_s = ask_l0, bid_s0
            exit_val: Optional[float] = None
            for j, x in enumerate(fwd, start=1):
                xm = x.get(side_key, x[raw_side])
                lb, _, _ = _chain_leg_quote(xm, k_long)
                _, sa, _ = _chain_leg_quote(xm, k_short)
                if lb > 0 and sa > 0:
                    last_l, last_s = lb, sa
                    cur_v = lb - sa
                    if cur_v >= tp_ds or cur_v <= sl_ds:
                        exit_val = cur_v
                        exit_idx = idx0 + j
                        break
            if exit_val is None:
                exit_val = last_l - last_s
            cost += _charges(last_l, "SELL", td, snap_lot) + _charges(last_s, "BUY", td, snap_lot)
            net_inr = (exit_val - debit0) * snap_lot - cost
            r_val = net_inr / (risk_ds * snap_lot)

        elif struct_u == "CREDIT_VERTICAL":
            # Bull Put Credit Spread when bullish; Bear Call Credit Spread when bearish
            raw_side = "pe" if bull else "ce"
            side_key = "pe_map" if bull else "ce_map"
            s0_side = s0.get(side_key, s0[raw_side])
            k_short = _pick_delta_strike(s0_side, 0.22, s0["put_wall"] if bull else s0["call_wall"])
            k_wing = (k_short - wing_step) if bull else (k_short + wing_step)
            bid_sh0, _, _ = _chain_leg_quote(s0_side, k_short)
            _, ask_wg0, _ = _chain_leg_quote(s0_side, k_wing)
            credit0 = bid_sh0 - ask_wg0
            if bid_sh0 <= 4.0 or ask_wg0 <= 0.2 or credit0 <= 4.0:
                continue
            # True defined max loss for vertical credit spread is wing_width - net_credit
            risk_cs = max(1.0, float(wing_step) - float(credit0))
            cost = _charges(bid_sh0, "SELL", td, snap_lot) + _charges(ask_wg0, "BUY", td, snap_lot)
            last_sa, last_lb = bid_sh0, ask_wg0
            close_cost: Optional[float] = None
            for j, x in enumerate(fwd, start=1):
                xm = x.get(side_key, x[raw_side])
                _, sa, _ = _chain_leg_quote(xm, k_short)
                lb, _, _ = _chain_leg_quote(xm, k_wing)
                spot_breach = (x["spot"] <= k_short) if bull else (x["spot"] >= k_short)
                if sa > 0 and lb > 0:
                    last_sa, last_lb = sa, lb
                    cur_c = sa - lb
                    if cur_c <= credit0 * 0.55 or cur_c >= credit0 * 1.85 or spot_breach:
                        close_cost = cur_c
                        exit_idx = idx0 + j
                        break
            if close_cost is None:
                close_cost = last_sa - last_lb
            cost += _charges(last_sa, "BUY", td, snap_lot) + _charges(last_lb, "SELL", td, snap_lot)
            net_inr = (credit0 - close_cost) * snap_lot - cost
            r_val = net_inr / (risk_cs * snap_lot)

        elif struct_u == "IRON_CONDOR":
            s0_ce = s0.get("ce_map", s0["ce"])
            s0_pe = s0.get("pe_map", s0["pe"])
            k_sc = _pick_delta_strike(s0_ce, 0.18, s0["call_wall"])
            k_sp = _pick_delta_strike(s0_pe, 0.18, s0["put_wall"])
            if k_sp >= k_sc:
                continue
            k_lc, k_lp = k_sc + wing_step, k_sp - wing_step
            sc_b, _, _ = _chain_leg_quote(s0_ce, k_sc)
            _, lc_a, _ = _chain_leg_quote(s0_ce, k_lc)
            sp_b, _, _ = _chain_leg_quote(s0_pe, k_sp)
            _, lp_a, _ = _chain_leg_quote(s0_pe, k_lp)
            ic_cr0 = (sc_b - lc_a) + (sp_b - lp_a)
            if min(sc_b, lc_a, sp_b, lp_a) <= 0.3 or ic_cr0 <= 6.0:
                continue
            risk_ic = max(ic_cr0 * 1.4, wing_step * 0.16)
            cost = sum(
                _charges(px, sd, td, snap_lot)
                for px, sd in ((sc_b, "SELL"), (lc_a, "BUY"), (sp_b, "SELL"), (lp_a, "BUY"))
            )
            last_legs = (sc_b, lc_a, sp_b, lp_a)
            close_ic: Optional[float] = None
            for j, x in enumerate(fwd, start=1):
                xce = x.get("ce_map", x["ce"])
                xpe = x.get("pe_map", x["pe"])
                _, ca, _ = _chain_leg_quote(xce, k_sc)
                cb, _, _ = _chain_leg_quote(xce, k_lc)
                _, pa, _ = _chain_leg_quote(xpe, k_sp)
                pb, _, _ = _chain_leg_quote(xpe, k_lp)
                spot_breach = x["spot"] <= k_sp or x["spot"] >= k_sc
                if min(ca, cb, pa, pb) > 0:
                    last_legs = (ca, cb, pa, pb)
                    cur_ic = (ca - cb) + (pa - pb)
                    if cur_ic <= ic_cr0 * 0.65 or cur_ic >= ic_cr0 * 1.85 or spot_breach:
                        close_ic = cur_ic
                        exit_idx = idx0 + j
                        break
            if close_ic is None:
                close_ic = (last_legs[0] - last_legs[1]) + (last_legs[2] - last_legs[3])
            cost += sum(
                _charges(px, sd, td, snap_lot)
                for px, sd in (
                    (last_legs[0], "BUY"),
                    (last_legs[1], "SELL"),
                    (last_legs[2], "BUY"),
                    (last_legs[3], "SELL"),
                )
            )
            net_inr = (ic_cr0 - close_ic) * snap_lot - cost
            r_val = net_inr / (risk_ic * snap_lot)

        if r_val is not None and np.isfinite(r_val):
            last_exit_idx = exit_idx
            outcomes.append(
                {
                    "entry_ts": str(s0["dt"]),
                    "exit_ts": str(snapshots[min(exit_idx, len(snapshots) - 1)]["dt"]),
                    "structure": struct_u,
                    "net_r": round(float(r_val), 4),
                }
            )

    r_vals = [o["net_r"] for o in outcomes]
    n_tr = len(r_vals)
    wins = sum(1 for r in r_vals if r > 0)
    losses = sum(1 for r in r_vals if r <= 0)
    gross_p = sum(r for r in r_vals if r > 0)
    gross_l = abs(sum(r for r in r_vals if r <= 0))
    pf = round(gross_p / gross_l, 3) if gross_l > 0 else (99.0 if gross_p > 0 else 0.0)
    cal = n_tr >= 30 and losses > 0 and wins > 0
    return {
        "status": "CALIBRATED" if cal else "UNCALIBRATED",
        "structure": struct_u,
        "provenance": "WAREHOUSE_OPTION_CHAIN_TAPE",
        "trades": n_tr,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round((wins / n_tr) * 100.0, 2) if n_tr > 0 else None,
        "net_expectancy_r": round(float(np.mean(r_vals)), 4) if n_tr > 0 else None,
        "profit_factor": pf if n_tr > 0 else None,
        "outcomes": outcomes,
    }


def replay_bars_through_bus(
    bars_df: pd.DataFrame,
    *,
    symbol: str,
    exchange: str = "NSE",
    interval: str = "5m",
    bus: Any = None,
    as_of_ts: Optional[datetime] = None,
) -> list[Any]:
    """
    Replay historical bars into `MarketEventBus` using identical `BarEvent` schema as live streams.
    Respects point-in-time cutoff `as_of_ts` so future bars are never replayed.
    """
    from market.event_bus import BarEvent, get_market_event_bus
    from storage.market_lake import session_regime_tag_for_date

    target_bus = bus or get_market_event_bus()
    if bars_df is None or bars_df.empty:
        return []
    df = bars_df.copy()
    if "ts" in df.columns and not isinstance(df.index, pd.DatetimeIndex):
        df = df.set_index(pd.to_datetime(df["ts"]))
    elif not isinstance(df.index, pd.DatetimeIndex):
        df.index = pd.to_datetime(df.index)
    df = ensure_tz_naive_index(df)
    if as_of_ts is not None:
        cutoff = ensure_tz_naive_ts(as_of_ts)
        if cutoff is not None:
            df = df.loc[df.index <= cutoff]

    events: list[BarEvent] = []
    for ts_val, row in df.sort_index().iterrows():
        dt_val = ts_val.to_pydatetime()
        ev = BarEvent(
            symbol=str(symbol).upper().strip(),
            exchange=str(exchange).upper().strip(),
            interval=str(interval).lower().strip(),
            ts=dt_val,
            open=float(row.get("open", row.get("close", 0.0))),
            high=float(row.get("high", row.get("close", 0.0))),
            low=float(row.get("low", row.get("close", 0.0))),
            close=float(row.get("close", 0.0)),
            volume=float(row.get("volume", 0.0) or 0.0),
            oi=float(row.get("oi", 0.0) or 0.0),
            official_close=(
                float(row["official_close"])
                if "official_close" in row and pd.notna(row["official_close"])
                else float(row.get("close", 0.0))
            ),
            expiry_settlement_price=(
                float(row["expiry_settlement_price"])
                if "expiry_settlement_price" in row and pd.notna(row["expiry_settlement_price"])
                else None
            ),
            session_regime_tag=str(
                row.get("session_regime_tag") or session_regime_tag_for_date(dt_val)
            ),
            provenance="REPLAY_BAR",
            seq=target_bus.next_seq(),
        )
        target_bus.publish_nowait(ev)
        events.append(ev)
    target_bus.drain_once(max_events=len(events) + 16)
    return events


def replay_option_chain_through_bus(
    snapshots: Sequence[dict[str, Any]],
    *,
    underlying: str,
    bus: Any = None,
) -> list[Any]:
    """Emit historical option-chain snapshots through `MarketEventBus` with live `OptionChainEvent` schema."""
    from config.constants import IST_ZONE as _IST_Z
    from market.event_bus import OptionChainEvent, get_market_event_bus

    target_bus = bus or get_market_event_bus()
    events: list[OptionChainEvent] = []
    for snap in snapshots:
        dt_raw = snap.get("dt") or snap.get("ts")
        dt_val = (
            pd.Timestamp(dt_raw).to_pydatetime()
            if dt_raw is not None
            else datetime.now(_IST_Z).replace(tzinfo=None)
        )

        def _rows_of(obj: Any) -> list[Any]:
            if obj is None:
                return []
            if isinstance(obj, pd.DataFrame):
                return obj.to_dict(orient="records")
            return list(obj)

        contracts = tuple(_rows_of(snap.get("ce")) + _rows_of(snap.get("pe")))
        ev = OptionChainEvent(
            underlying=str(underlying).upper().strip(),
            expiry_date=str(snap.get("expiry_date") or snap.get("expiry") or ""),
            spot_price=float(snap.get("spot", 0.0) or 0.0),
            ts=dt_val,
            contracts=contracts,
            provenance="REPLAY_OPTION_CHAIN",
            seq=target_bus.next_seq(),
        )
        target_bus.publish_nowait(ev)
        events.append(ev)
    target_bus.drain_once(max_events=len(events) + 16)
    return events
