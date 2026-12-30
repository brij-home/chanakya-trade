"""scripts/strategy_lab_engine.py — Core real-tick multi-leg pricing & SEBI margin primitives.

Shared helper library for `scripts/evaluate_all_strategies.py`: symbol expiry parsing (NSE last
Tuesday / BSE last Thursday), DuckDB 1-minute executable BBO loader (with intraminute `min_bid` /
`max_ask`), multi-leg path simulator, Apr-2026 statutory charges across broker tariffs, and SEBI
2026 expiry-day +2% ELM / calendar revocation margin estimates. Strictly read-only.
"""

from __future__ import annotations

import json
import math
import re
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

from config.constants import IST  # noqa: E402
from engine.charges import calculate_transaction_charges  # noqa: E402
from engine.db_pool import managed_sqlite_connection  # noqa: E402

SYM_RE = re.compile(r"^(?:NSE|BSE):(NIFTY|BANKNIFTY|SENSEX)(\d{2})([A-Z0-9]{3})(\d+)(CE|PE)$")
MONTH_CODES = {
    "1": 1,
    "2": 2,
    "3": 3,
    "4": 4,
    "5": 5,
    "6": 6,
    "7": 7,
    "8": 8,
    "9": 9,
    "O": 10,
    "N": 11,
    "D": 12,
}
MONTH_NAMES = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}
SKIP_TYPES = {"DEFINED_RISK_NEUTRAL", "IRON_CONDOR", "IRON_CONDOR_PINNING", "STRADDLE", "STRANGLE"}
ROOTS = ("NIFTY", "BANKNIFTY", "SENSEX")


def _default_warehouse_dir() -> Path:
    local = ROOT / "data" / "warehouse"
    if local.exists():
        return local
    sibling = ROOT.parent / "chanakya-trade" / "data" / "warehouse"
    return sibling if sibling.exists() else local


def _parse_sym(raw_sym: str) -> Optional[tuple[str, date, int, str]]:
    m = SYM_RE.match(raw_sym.upper())
    if not m:
        return None
    root, yy_s, code, strike_s, opt_t = m.groups()
    yy = 2000 + int(yy_s)
    if code in MONTH_NAMES:
        # NSE monthly expiries = last Tuesday of month; BSE SENSEX monthly = last Thursday of month.
        mon = MONTH_NAMES[code]
        import calendar

        last_day = calendar.monthrange(yy, mon)[1]
        target_wd = 3 if root in ("SENSEX", "BANKEX") else 1  # Thu=3, Tue=1
        exp_d = date(yy, mon, last_day)
        while exp_d.weekday() != target_wd:
            exp_d = date.fromordinal(exp_d.toordinal() - 1)
    else:
        mon = MONTH_CODES.get(code[0])
        if mon is None:
            return None
        try:
            exp_d = date(yy, mon, int(code[1:]))
        except ValueError:
            return None
    return (root, exp_d, int(strike_s), opt_t)


def _quote_px(bid: float, ask: float, ltp: float, side: str) -> Optional[float]:
    """Executable fill price: BUY -> ask, SELL -> bid (fallback to ltp only if BBO missing/zero)."""
    if bid > 0 and ask > 0 and ask >= bid:
        mid = 0.5 * (bid + ask)
        if mid <= 0 or (ask - bid) / mid > 0.25:
            return None
        return ask if side == "BUY" else bid
    if ltp > 0:
        # Apply conservative 0.4% half-spread if BBO missing on a single tick
        return ltp * (1.004 if side == "BUY" else 0.996)
    return None


def _leg_charges(price: float, lot: int, exch: str, side: str, tariff: str, td: date) -> float:
    broker = "flattrade" if tariff == "FLATTRADE" else "fyers"
    plan = None if tariff == "FLATTRADE" else tariff
    res = calculate_transaction_charges(
        max(0.05, price),
        lot,
        segment="OPTIONS",
        side=side,
        exchange=exch,
        broker=broker,
        broker_plan=plan,
        trade_date=td,
    )
    return float(res.total_charges)


def _roundtrip_multi_leg_charges(
    legs: list[tuple[str, float, float, int]], exch: str, tariff: str, td: date
) -> float:
    """`legs`: list of (entry_side 'BUY'|'SELL', entry_px, exit_px, qty_shares)."""
    tot = 0.0
    for side, e_px, x_px, qty in legs:
        exit_side = "SELL" if side == "BUY" else "BUY"
        tot += _leg_charges(e_px, qty, exch, side, tariff, td)
        tot += _leg_charges(x_px, qty, exch, exit_side, tariff, td)
    return tot


def _est_margin(
    strategy_tag: str,
    root: str,
    lot: int,
    spot_est: float,
    max_loss_inr: float,
    net_debit_inr: float,
    is_expiry: bool,
    short_legs: int,
) -> float:
    """Conservative SEBI 2026 margin estimate (same-expiry hedged vs calendar vs naked)."""
    notional = max(1.0, spot_est * lot)
    extra_elm = 0.02 * notional * short_legs if is_expiry else 0.0
    if strategy_tag.startswith("NAKED_") or strategy_tag.startswith("DEBIT_"):
        return max(1.0, net_debit_inr)
    if strategy_tag.startswith("CREDIT_") or strategy_tag.startswith("IRON_"):
        # Same-expiry defined-risk spread: approx max loss + SPAN buffer (₹20k–₹35k floor per side) + 2% expiry ELM
        span_buf = 0.012 * notional if short_legs == 1 else 0.018 * notional
        return max(max_loss_inr + 10_000.0, max_loss_inr + span_buf) + extra_elm
    if strategy_tag.startswith("RATIO_"):
        # 1x2 backspread carries short leg offset by long leg; keep 1-side naked-style buffer
        return max(max_loss_inr, 0.045 * notional) + extra_elm
    if strategy_tag.startswith("CALENDAR_"):
        if is_expiry:
            # SEBI revokes calendar margin benefit on expiry day for expiring short leg
            return (0.12 + 0.02) * notional * max(1, short_legs)
        # Non-expiry calendar offset ~3%–4% notional
        return 0.038 * notional * max(1, short_legs)
    return max(max_loss_inr, 0.05 * notional) + extra_elm


@dataclass
class TradeResult:
    session_date: str
    root: str
    strategy: str
    dte: int
    is_expiry: bool
    sl_bucket: str
    hour_ist: int
    gross_inr: float
    net_by_tariff: dict[str, float]
    risk_inr: float
    margin_inr: float
    charges_std: float
    exit_tag: str
    detector: str = ""


def _load_minute_bars_for_day(
    con: duckdb.DuckDBPyConnection, warehouse_dir: Path, session_date: str, root: str
) -> dict[str, dict[int, tuple[float, float, float, float]]]:
    """Load 1-min last quotes `{sym: {minute_idx_ist: (bid, ask, ltp, delta)}}` cleanly via DuckDB."""
    day_dir = warehouse_dir / f"date={session_date}"
    bf = day_dir / "bundles" / f"{root}_TICKS.parquet"
    sess_d = date.fromisoformat(f"{session_date[:4]}-{session_date[4:6]}-{session_date[6:8]}")
    day_start_ms = int(
        datetime(sess_d.year, sess_d.month, sess_d.day, 9, 15, 0, tzinfo=IST).timestamp() * 1000
    )
    day_end_ms = int(
        datetime(sess_d.year, sess_d.month, sess_d.day, 15, 35, 0, tzinfo=IST).timestamp() * 1000
    )

    if bf.exists():
        sql = f"""
            SELECT symbol,
                   CAST(FLOOR((timestamp - {day_start_ms}) / 60000) AS INT) AS m_idx,
                   arg_max(COALESCE(bid, 0.0), timestamp) AS bid,
                   arg_max(COALESCE(ask, 0.0), timestamp) AS ask,
                   arg_max(COALESCE(ltp, 0.0), timestamp) AS ltp,
                   arg_max(COALESCE(delta, 0.0), timestamp) AS delta,
                   MIN(CASE WHEN bid > 0 THEN bid ELSE NULL END) AS min_bid,
                   MAX(CASE WHEN ask > 0 THEN ask ELSE NULL END) AS max_ask
            FROM read_parquet('{bf.as_posix()}')
            WHERE timestamp >= {day_start_ms} AND timestamp <= {day_end_ms} AND ltp > 0
            GROUP BY symbol, m_idx
        """
        rows = con.execute(sql).fetchall()
    else:
        parts_dir = day_dir / "parts"
        if not parts_dir.exists():
            return {}
        exch = "BSE" if root == "SENSEX" else "NSE"
        sub_dirs = [p for p in parts_dir.glob(f"{exch}_{root}*") if any(p.glob("*.parquet"))]
        if not sub_dirs:
            return {}
        rows = []
        for p in sub_dirs:
            sym = p.name.replace(f"{exch}_", f"{exch}:", 1)
            pq_glob = (p / "*.parquet").as_posix()
            sub_rows = con.execute(
                f"""
                SELECT CAST(FLOOR((timestamp - {day_start_ms}) / 60000) AS INT) AS m_idx,
                       arg_max(COALESCE(bid, 0.0), timestamp) AS bid,
                       arg_max(COALESCE(ask, 0.0), timestamp) AS ask,
                       arg_max(COALESCE(ltp, 0.0), timestamp) AS ltp,
                       arg_max(COALESCE(delta, 0.0), timestamp) AS delta,
                       MIN(CASE WHEN bid > 0 THEN bid ELSE NULL END) AS min_bid,
                       MAX(CASE WHEN ask > 0 THEN ask ELSE NULL END) AS max_ask
                FROM read_parquet('{pq_glob}')
                WHERE timestamp >= {day_start_ms} AND timestamp <= {day_end_ms} AND ltp > 0
                GROUP BY m_idx
                """
            ).fetchall()
            for m_idx, bid, ask, ltp, delta, min_bid, max_ask in sub_rows:
                rows.append((sym, m_idx, bid, ask, ltp, delta, min_bid, max_ask))

    out: dict[str, dict[int, tuple[float, float, float, float, float, float]]] = {}
    for sym, m_idx, bid, ask, ltp, delta, min_bid, max_ask in rows:
        if 0 <= int(m_idx) <= 380:
            out.setdefault(str(sym), {})[int(m_idx)] = (
                float(bid),
                float(ask),
                float(ltp),
                float(delta),
                float(min_bid if min_bid is not None else bid),
                float(max_ask if max_ask is not None else ask),
            )
    return out


def _get_bar_ffill(
    bars: dict[int, tuple[float, float, float, float]], m_idx: int, max_stale: int = 3
) -> Optional[tuple[float, float, float, float]]:
    for back in range(max_stale + 1):
        v = bars.get(m_idx - back)
        if v is not None:
            return v
    return None


def _sim_multi_leg_path(
    leg_specs: list[tuple[str, str, int]],  # (symbol, side 'BUY'|'SELL', mult)
    chain_bars: dict[str, dict[int, tuple[float, float, float, float]]],
    entry_m: int,
    cutoff_m: int,
    lot: int,
    exch: str,
    td: date,
    *,
    sl_pnl_inr: Optional[float] = None,  # negative stop e.g. -1800
    tp_pnl_inr: Optional[float] = None,  # positive target e.g. +3600
    trail_activate_inr: Optional[float] = None,
    trail_giveback_inr: Optional[float] = None,
    trail_floor_inr: Optional[float] = None,
    per_leg_sl_pct: Optional[
        float
    ] = None,  # short-leg stop e.g. 0.25 -> close that short leg when ask >= entry * 1.25
    strategy_tag: str = "",
    spot_est: float = 0.0,
    max_loss_est: float = 0.0,
    is_expiry: bool = False,
) -> Optional[tuple[float, dict[str, float], float, float, str]]:
    """Simulate a real multi-leg structure minute-by-minute using real bid/ask quotes."""
    entry_px: dict[str, float] = {}
    leg_open: dict[int, bool] = {}
    for i, (sym, side, _mult) in enumerate(leg_specs):
        bmap = chain_bars.get(sym)
        if not bmap:
            return None
        bar = _get_bar_ffill(bmap, entry_m, max_stale=2)
        if bar is None:
            return None
        px = _quote_px(bar[0], bar[1], bar[2], side)
        if px is None:
            return None
        entry_px[f"{i}:{sym}"] = px
        leg_open[i] = True

    leg_exit_px: dict[int, float] = {}
    realized_inr = 0.0
    peak_pnl = 0.0
    dyn_sl = sl_pnl_inr
    exit_tag = "EOD"

    def _mtm_and_exit_px(m_idx: int) -> Optional[tuple[float, dict[int, float]]]:
        total = realized_inr
        cur_exit: dict[int, float] = {}
        for i, (sym, side, mult) in enumerate(leg_specs):
            if not leg_open[i]:
                continue
            bar = _get_bar_ffill(chain_bars[sym], m_idx, max_stale=5)
            if bar is None:
                return None
            x_side = "SELL" if side == "BUY" else "BUY"
            px = _quote_px(bar[0], bar[1], bar[2], x_side)
            if px is None:
                return None
            cur_exit[i] = px
            sign = 1.0 if side == "BUY" else -1.0
            total += sign * (px - entry_px[f"{i}:{sym}"]) * lot * mult
        return total, cur_exit

    # Pessimistic single-leg intraminute stop check (prevents 1-min close from hiding wick stop-outs)
    is_single_long = len(leg_specs) == 1 and leg_specs[0][1] == "BUY" and leg_specs[0][2] == 1

    for m_idx in range(entry_m + 1, cutoff_m + 1):
        if is_single_long and dyn_sl is not None:
            b0 = chain_bars[leg_specs[0][0]].get(m_idx)
            if b0 is not None and len(b0) >= 5 and b0[4] > 0:
                ep0 = entry_px[f"0:{leg_specs[0][0]}"]
                worst_pnl = (b0[4] - ep0) * lot
                if worst_pnl <= dyn_sl:
                    stop_fill = min(b0[4], ep0 + dyn_sl / max(1, lot))
                    leg_exit_px[0] = max(0.05, stop_fill)
                    leg_open[0] = False
                    exit_tag = "INTRABAR_STOP"
                    break
        snap = _mtm_and_exit_px(m_idx)
        if snap is None:
            continue
        mtm, cur_exit = snap
        if per_leg_sl_pct is not None:
            for i, (sym, side, mult) in enumerate(leg_specs):
                if leg_open[i] and side == "SELL" and i in cur_exit:
                    ep = entry_px[f"{i}:{sym}"]
                    if cur_exit[i] >= ep * (1.0 + per_leg_sl_pct):
                        realized_inr += -1.0 * (cur_exit[i] - ep) * lot * mult
                        leg_exit_px[i] = cur_exit[i]
                        leg_open[i] = False
            if not any(leg_open.values()):
                exit_tag = "PER_LEG_SL"
                break
        if mtm > peak_pnl:
            peak_pnl = mtm
        if (
            trail_activate_inr is not None
            and trail_giveback_inr is not None
            and peak_pnl >= trail_activate_inr
        ):
            cand = max(trail_floor_inr or 0.0, peak_pnl - trail_giveback_inr)
            dyn_sl = cand if dyn_sl is None else max(dyn_sl, cand)
        if dyn_sl is not None and mtm <= dyn_sl:
            for i, px in cur_exit.items():
                leg_exit_px[i] = px
                leg_open[i] = False
            exit_tag = "STOP_OR_TRAIL"
            break
        if tp_pnl_inr is not None and mtm >= tp_pnl_inr:
            for i, px in cur_exit.items():
                leg_exit_px[i] = px
                leg_open[i] = False
            exit_tag = "TARGET"
            break

    # Close any remaining open legs at cutoff (or last known bar)
    for i, (sym, side, _mult) in enumerate(leg_specs):
        if leg_open[i]:
            bmap = chain_bars[sym]
            last_m = max((k for k in bmap if k <= cutoff_m), default=None)
            if last_m is None:
                return None
            bar = bmap[last_m]
            x_side = "SELL" if side == "BUY" else "BUY"
            px = _quote_px(bar[0], bar[1], bar[2], x_side)
            if px is None:
                px = bar[2]
            leg_exit_px[i] = px
            leg_open[i] = False

    gross = 0.0
    chg_legs: list[tuple[str, float, float, int]] = []
    net_debit = 0.0
    short_legs = 0
    for i, (sym, side, mult) in enumerate(leg_specs):
        ep = entry_px[f"{i}:{sym}"]
        xp = leg_exit_px[i]
        sign = 1.0 if side == "BUY" else -1.0
        gross += sign * (xp - ep) * lot * mult
        net_debit += sign * ep * lot * mult
        if side == "SELL":
            short_legs += mult
        chg_legs.append((side, ep, xp, lot * mult))

    net_by_tariff = {
        t: gross - _roundtrip_multi_leg_charges(chg_legs, exch, t, td)
        for t in ("STANDARD", "PRIME", "FLATTRADE")
    }
    chg_std = gross - net_by_tariff["STANDARD"]
    margin_inr = _est_margin(
        strategy_tag, exch, lot, spot_est, max_loss_est, net_debit, is_expiry, short_legs
    )
    return gross, net_by_tariff, chg_std, margin_inr, exit_tag


def _build_expiry_maps(
    chain_bars: dict[str, dict[int, tuple[float, float, float, float]]], root: str, sess_d: date
) -> dict[date, dict[str, dict[int, str]]]:
    """Return `{exp_date: {'CE': {strike: sym}, 'PE': {strike: sym}}}` sorted ascending by expiry."""
    out: dict[date, dict[str, dict[int, str]]] = {}
    for sym in chain_bars:
        parsed = _parse_sym(sym)
        if parsed is None or parsed[0] != root:
            continue
        _r, exp_d, strike, ot = parsed
        if exp_d < sess_d:
            continue
        out.setdefault(exp_d, {"CE": {}, "PE": {}})[ot][strike] = sym
    return dict(sorted(out.items()))


def _strike_step(strikes: list[int]) -> int:
    if len(strikes) < 2:
        return 50
    diffs = [b - a for a, b in zip(strikes, strikes[1:]) if b > a]
    return min(diffs) if diffs else 50


def _find_atm_strike(
    exp_map: dict[str, dict[int, str]],
    chain_bars: dict[str, dict[int, tuple[float, float, float, float]]],
    m_idx: int,
) -> Optional[int]:
    common = sorted(set(exp_map["CE"]) & set(exp_map["PE"]))
    best_k = None
    best_diff = 1e18
    for k in common:
        cb = _get_bar_ffill(chain_bars[exp_map["CE"][k]], m_idx, max_stale=3)
        pb = _get_bar_ffill(chain_bars[exp_map["PE"][k]], m_idx, max_stale=3)
        if cb is None or pb is None or cb[2] <= 0 or pb[2] <= 0:
            continue
        d = abs(cb[2] - pb[2])
        if d < best_diff:
            best_diff = d
            best_k = k
    return best_k


def _find_delta_strike(
    ot_map: dict[int, str],
    chain_bars: dict[str, dict[int, tuple[float, float, float, float]]],
    m_idx: int,
    target_abs_delta: float,
    atm_strike: int,
    step: int,
    is_call: bool,
    fallback_steps: int,
) -> Optional[int]:
    best_k = None
    best_err = 1e9
    for k, sym in sorted(ot_map.items()):
        if is_call and k <= atm_strike:
            continue
        if not is_call and k >= atm_strike:
            continue
        b = _get_bar_ffill(chain_bars[sym], m_idx, max_stale=3)
        if b is None or b[2] < 5.0:
            continue
        d = abs(b[3])
        if 0.05 <= d <= 0.45:
            err = abs(d - target_abs_delta)
            if err < best_err:
                best_err = err
                best_k = k
    if best_k is not None:
        return best_k
    cand = atm_strike + (fallback_steps * step if is_call else -fallback_steps * step)
    return cand if cand in ot_map else None


def _load_alerts(db_path: Path, min_date: str, max_date: str) -> list[dict[str, Any]]:
    with managed_sqlite_connection(
        db_path, read_only=True, timeout_sec=5.0, row_factory=None
    ) as conn:
        rows = conn.execute(
            "SELECT session_date, payload_z FROM alerts WHERE session_date >= ? AND session_date <= ? ORDER BY session_date ASC",
            (min_date, max_date),
        ).fetchall()
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for sd, pz in rows:
        if not pz:
            continue
        p = json.loads(zlib.decompress(pz).decode("utf-8"))
        aid = str(p.get("alert_id") or "")
        if not aid or aid in seen:
            continue
        root = str(p.get("symbol") or "").upper()
        if root not in ROOTS or str(p.get("alert_type") or "").upper() in SKIP_TYPES:
            continue
        ot = str(p.get("option_type") or "").upper()
        if ot not in ("CE", "PE") or not p.get("expiry_date") or not p.get("strike"):
            continue
        ep = float(p.get("initial_entry_premium") or p.get("trigger_level") or 0.0)
        sl = float(p.get("initial_stop_loss") or 0.0)
        if ep < 25.0 or sl <= 0 or sl >= ep:
            continue
        ts_raw = str(p.get("triggered_at") or p.get("created_at") or "").replace(" IST", "").strip()
        dt = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
            try:
                dt = datetime.strptime(ts_raw[:26], fmt).replace(tzinfo=IST)
                break
            except ValueError:
                continue
        if dt is None:
            continue
        seen.add(aid)
        out.append(
            {
                "session_date": str(sd),
                "root": root,
                "exp_iso": str(p["expiry_date"])[:10],
                "strike": int(round(float(p["strike"]))),
                "ot": ot,
                "entry_prem": ep,
                "sl_prem": sl,
                "dt": dt,
                "alert_type": str(p.get("alert_type") or "UNKNOWN"),
            }
        )
    return out


def _summarize(trades: list[TradeResult], tariff: str = "STANDARD") -> dict[str, Any]:
    if not trades:
        return {"n": 0}
    nets = [t.net_by_tariff[tariff] for t in trades]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x <= 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    pf = gross_win / gross_loss if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    tot = sum(nets)
    mean = tot / len(nets)
    std = (
        math.sqrt(sum((x - mean) ** 2 for x in nets) / max(1, len(nets) - 1))
        if len(nets) >= 2
        else 0.0
    )
    t_stat = mean / (std / math.sqrt(len(nets))) if std > 1e-6 else 0.0
    eq = peak = mdd = 0.0
    for x in nets:
        eq += x
        peak = max(peak, eq)
        mdd = max(mdd, peak - eq)
    peak_m = max(t.margin_inr for t in trades)
    avg_m = sum(t.margin_inr for t in trades) / len(trades)
    avg_r = sum(t.net_by_tariff[tariff] / max(1.0, t.risk_inr) for t in trades) / len(trades)
    tot_gross = sum(t.gross_inr for t in trades)
    tot_chg = sum(t.gross_inr - t.net_by_tariff[tariff] for t in trades)
    return {
        "n": len(trades),
        "wr_pct": round(100.0 * len(wins) / len(trades), 1),
        "gross_tot": round(tot_gross, 0),
        "chg_tot": round(tot_chg, 0),
        "net_tot": round(tot, 0),
        "net_avg": round(mean, 0),
        "avg_r": round(avg_r, 3),
        "pf": round(pf, 2),
        "t_stat": round(t_stat, 2),
        "mdd": round(mdd, 0),
        "avg_margin": round(avg_m, 0),
        "peak_margin": round(peak_m, 0),
        "roi_on_avg_margin_pct": round(100.0 * tot / max(1.0, avg_m), 2),
        "net_prime": round(sum(t.net_by_tariff["PRIME"] for t in trades), 0),
        "net_flattrade": round(sum(t.net_by_tariff["FLATTRADE"] for t in trades), 0),
    }
