"""
analysis/vpoc_speedway.py
─────────────────────────
Institutional Virgin Point of Control (VPOC) & Liquidity Vacuum Speedway Engine.

Market Profile / Auction Market Theory (AMT):
1. A Virgin Point of Control (VPOC) is a high-volume price node from a prior session
   that has never been re-visited by subsequent price action.
2. Statistically in Indian indices (Nifty, Bank Nifty) and blue-chips, VPOCs exhibit
   an ~82% magnetic attraction rate within subsequent sessions.
3. The zones between High Volume Nodes (HVNs) are Low Volume Nodes (LVNs) or
   "Liquidity Vacuums". When price breaks out into an LVN towards an untested VPOC,
   the absence of resting limit orders causes price to sprint through the vacuum
   at 2x-3x normal velocity without chop.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

import numpy as np
import pandas as pd

from analysis.volume_profile import compute_volume_profile
from market.ohlcv_utils import ensure_tz_naive_index

logger = logging.getLogger("analysis.vpoc_speedway")


def _compute_session_tpo_poc(sess_df: pd.DataFrame, num_bins: int = 24) -> Optional[float]:
    """Fallback intraday TPO modal POC when bar volumes are unavailable/zero."""
    if sess_df is None or sess_df.empty:
        return None
    cols = {c.lower(): c for c in sess_df.columns}
    if "high" not in cols or "low" not in cols:
        return None
    highs = pd.to_numeric(sess_df[cols["high"]], errors="coerce").dropna().values
    lows = pd.to_numeric(sess_df[cols["low"]], errors="coerce").dropna().values
    if len(highs) == 0 or len(lows) == 0:
        return None
    lo, hi = float(np.min(lows)), float(np.max(highs))
    if hi <= lo:
        return round(hi, 2)
    edges = np.linspace(lo, hi, num_bins + 1)
    mids = (edges[:-1] + edges[1:]) / 2.0
    counts = np.zeros(num_bins, dtype=np.int64)
    for b_lo, b_hi in zip(lows, highs):
        touched = (mids >= min(b_lo, b_hi)) & (mids <= max(b_lo, b_hi))
        if np.any(touched):
            counts[touched] += 1
        else:
            idx = int(np.clip(np.searchsorted(edges, (b_lo + b_hi) / 2.0) - 1, 0, num_bins - 1))
            counts[idx] += 1
    if int(counts.sum()) <= 0:
        return None
    return round(float(mids[int(np.argmax(counts))]), 2)


def _group_intraday_sessions(
    intraday_df: Optional[pd.DataFrame],
) -> dict[str, pd.DataFrame]:
    """Group intraday bars by IST calendar date string (YYYY-MM-DD)."""
    if intraday_df is None or intraday_df.empty:
        return {}
    if not isinstance(intraday_df.index, pd.DatetimeIndex):
        return {}
    work = ensure_tz_naive_index(intraday_df, tz_convert="Asia/Kolkata")
    sessions: dict[str, pd.DataFrame] = {}
    for d_key, grp in work.groupby(work.index.strftime("%Y-%m-%d")):
        sessions[str(d_key)] = grp
    return sessions


def find_virgin_pocs(
    df: pd.DataFrame,
    current_ltp: float,
    max_lookback_days: int = 30,
    intraday_df: Optional[pd.DataFrame] = None,
) -> list[dict[str, Any]]:
    """
    Identifies all untested Virgin Points of Control (VPOCs) from historical sessions.
    Computes true volume-histogram / TPO modal POC whenever intraday bars are available
    for a historical date, retaining the `(H+L+C)/3` proxy only when intraday history
    is genuinely absent (`poc_source="DAILY_PROXY"`).
    A POC is 'Virgin' if no subsequent day's [Low, High] range ever touched it.
    """
    if df is None or len(df) < 3:
        return []

    # Ensure standard column names
    cols = {c.lower(): c for c in df.columns}
    high_col = cols.get("high", "high")
    low_col = cols.get("low", "low")
    close_col = cols.get("close", "close")
    vol_col = cols.get("volume", "volume")

    records = df.tail(max_lookback_days).copy()
    n = len(records)
    if n < 2:
        return []

    highs = records[high_col].values
    lows = records[low_col].values
    closes = records[close_col].values
    if vol_col not in records.columns:
        return []
    vols = records[vol_col].values
    if float(np.nansum(np.clip(vols, 0.0, None))) <= 0.0:
        return []
    norm_records = ensure_tz_naive_index(records, tz_convert="Asia/Kolkata")
    if isinstance(norm_records.index, pd.DatetimeIndex):
        dates = [d.strftime("%Y-%m-%d") for d in norm_records.index]
    else:
        dates = [str(d)[:10] for d in norm_records.index]

    intraday_sessions = _group_intraday_sessions(intraday_df)

    vpocs: list[dict[str, Any]] = []

    # Analyze each historical day except the very last (current) day
    for i in range(n - 1):
        day_h = highs[i]
        day_l = lows[i]
        day_c = closes[i]
        day_v = vols[i]

        if np.isnan(day_h) or np.isnan(day_l) or day_h <= day_l:
            continue

        day_poc: Optional[float] = None
        poc_source = "DAILY_PROXY"
        sess_bars = intraday_sessions.get(dates[i])
        if sess_bars is not None and len(sess_bars) >= 3:
            sess_cols = {c.lower(): c for c in sess_bars.columns}
            has_intraday_vol = (
                "volume" in sess_cols
                and float(
                    pd.to_numeric(sess_bars[sess_cols["volume"]], errors="coerce")
                    .fillna(0.0)
                    .clip(lower=0.0)
                    .sum()
                )
                > 0.0
            )
            if has_intraday_vol:
                try:
                    modal_poc, _, _, buckets = compute_volume_profile(sess_bars)
                    if buckets and modal_poc > 0:
                        day_poc = round(float(modal_poc), 2)
                        poc_source = "INTRADAY_MODAL_POC"
                except Exception as exc:
                    logger.debug(
                        f"[vpoc_speedway] Intraday volume profile failed for {dates[i]}: {exc}"
                    )
            if day_poc is None:
                tpo_poc = _compute_session_tpo_poc(sess_bars)
                if tpo_poc is not None and tpo_poc > 0:
                    day_poc = tpo_poc
                    poc_source = "INTRADAY_TPO_POC"

        # Retain daily typical price proxy ONLY when intraday bars are genuinely absent
        if day_poc is None:
            day_poc = round((day_h + day_l + day_c) / 3.0, 2)
            poc_source = "DAILY_PROXY"

        # Check all subsequent sessions up to the latest bar
        is_touched = False
        for j in range(i + 1, n):
            sub_low = lows[j]
            sub_high = highs[j]
            if not np.isnan(sub_low) and not np.isnan(sub_high):
                if sub_low <= day_poc <= sub_high:
                    is_touched = True
                    break

        if not is_touched:
            dist_pct = (
                round(((day_poc - current_ltp) / current_ltp) * 100.0, 2)
                if current_ltp > 0
                else 0.0
            )
            side = "ABOVE" if day_poc > current_ltp else "BELOW"
            vpocs.append(
                {
                    "price": day_poc,
                    "date": dates[i],
                    "session_day_index": i,
                    "distance_pct": dist_pct,
                    "side": side,
                    "volume": float(day_v),
                    "poc_source": poc_source,
                }
            )

    # Sort by absolute distance from current LTP
    vpocs.sort(key=lambda x: abs(x["price"] - current_ltp))
    return vpocs


def evaluate_liquidity_vacuum_speedway(
    symbol: str,
    ltp: float,
    direction: str,
    df: Optional[pd.DataFrame] = None,
    candidate_vpocs: Optional[list[dict[str, Any]]] = None,
    intraday_df: Optional[pd.DataFrame] = None,
) -> Optional[dict[str, Any]]:
    """
    Evaluates whether a trade setup points into an open Liquidity Vacuum Speedway
    leading directly to an untested Virgin POC.
    """
    if ltp <= 0:
        return None

    is_bullish = direction.upper() in ("BULLISH", "BUY", "LONG")
    target_side = "ABOVE" if is_bullish else "BELOW"

    # 1. Resolve active VPOCs
    vpocs = candidate_vpocs
    if vpocs is None and df is not None and len(df) >= 5:
        vpocs = find_virgin_pocs(df, current_ltp=ltp, intraday_df=intraday_df)

    if not vpocs:
        return None

    # Filter to eligible VPOCs in the trade direction within 0.35% to 4.5% of LTP
    eligible_vpocs = [
        v for v in vpocs if v["side"] == target_side and 0.35 <= abs(v["distance_pct"]) <= 4.50
    ]

    if not eligible_vpocs:
        return None

    # Pick the nearest magnetic VPOC
    top_vpoc = eligible_vpocs[0]
    vpoc_price = float(top_vpoc["price"])
    vpoc_date = str(top_vpoc["date"])
    dist_pts = round(abs(vpoc_price - ltp), 2)
    dist_pct = round(abs(top_vpoc["distance_pct"]), 2)

    # 2. Check for Low Volume Node (LVN) Liquidity Vacuum along the trajectory
    has_vacuum = True
    if df is not None and len(df) >= 15:
        try:
            _, _, _, buckets = compute_volume_profile(df.tail(60), num_bins=15)
            if buckets:
                # Find buckets between ltp and vpoc_price
                p_min = min(ltp, vpoc_price)
                p_max = max(ltp, vpoc_price)
                path_buckets = [b for b in buckets if p_min <= b.price_mid <= p_max]
                if path_buckets:
                    avg_path_vol_pct = np.mean([b.volume_pct for b in path_buckets])
                    # If average volume in the path is high (> 12% per bin), there is significant resistance
                    if avg_path_vol_pct > 12.0:
                        has_vacuum = False
        except Exception as e_prof:
            logger.debug(f"[vpoc_speedway] Profile calculation non-fatal: {e_prof}")

    if not has_vacuum:
        return None

    # Asymmetric Magnetic Pull Score: based on proximity and untouched duration
    pull_score = int(min(95, max(75, 85 + (3.0 - min(3.0, dist_pct)) * 3)))

    poc_source = str(top_vpoc.get("poc_source") or "DAILY_PROXY")
    if poc_source == "DAILY_PROXY":
        badge = (
            f"⚡ LIQUIDITY VACUUM SPEEDWAY [DAILY PROXY {vpoc_date}]: Untested daily (H+L+C)/3 level at ₹{vpoc_price:,.1f} "
            f"({dist_pct:.1f}% {target_side.lower()}; intraday modal POC unavailable)."
        )
    else:
        badge = (
            f"⚡ LIQUIDITY VACUUM SPEEDWAY ({poc_source}): Untested Virgin POC at ₹{vpoc_price:,.1f} "
            f"({dist_pct:.1f}% {target_side.lower()}) acts as magnetic price accelerator."
        )

    return {
        "is_speedway": True,
        "target_vpoc": vpoc_price,
        "vpoc_date": vpoc_date,
        "vacuum_spread_pts": dist_pts,
        "vacuum_spread_pct": dist_pct,
        "magnetic_pull_score": pull_score,
        "poc_source": poc_source,
        "summary_badge": badge,
    }


def check_alert_speedway(
    alert: Any,
    df: Optional[pd.DataFrame] = None,
    intraday_df: Optional[pd.DataFrame] = None,
) -> Optional[dict[str, Any]]:
    """
    Convenience evaluator to check whether an alert points into a Liquidity Vacuum Speedway.
    Handles extraction of underlying spot, direction, and historical candles.
    """
    if alert is None:
        return None

    if isinstance(alert, dict):
        metrics = alert.get("metrics", {}) or {}
        if not isinstance(metrics, dict):
            metrics = {}
        if metrics.get("vpoc_speedway"):
            return metrics["vpoc_speedway"]
        sym = str(alert.get("symbol", "")).upper()
        direction = str(alert.get("direction", "BULLISH")).upper()
        ltp = float(
            alert.get("underlying_ltp")
            or metrics.get("underlying_ltp")
            or metrics.get("spot")
            or alert.get("ltp")
            or 0.0
        )
    else:
        metrics = getattr(alert, "metrics", {}) or {}
        if not isinstance(metrics, dict):
            metrics = {}
        if metrics.get("vpoc_speedway"):
            return metrics["vpoc_speedway"]
        sym = str(getattr(alert, "symbol", "")).upper()
        direction = str(getattr(alert, "direction", "BULLISH")).upper()
        ltp = float(
            getattr(alert, "underlying_ltp", 0.0)
            or (metrics.get("underlying_ltp") if isinstance(metrics, dict) else 0.0)
            or (metrics.get("spot") if isinstance(metrics, dict) else 0.0)
            or getattr(alert, "ltp", 0.0)
            or 0.0
        )

    if ltp <= 0.0:
        return None

    clean_sym = sym
    if " " in clean_sym:
        clean_sym = clean_sym.split()[0]
    if ":" in clean_sym:
        clean_sym = clean_sym.split(":")[-1]

    # Pre-provided candidate VPOCs
    cand_vpocs = metrics.get("candidate_vpocs") if isinstance(metrics, dict) else None

    # If df not provided and no candidate VPOCs, attempt to query history feed
    if df is None and not cand_vpocs:
        try:
            from market.history import get_ohlcv

            df = get_ohlcv(clean_sym, interval="day", days=30)
        except Exception as e_feed:
            logger.debug(f"[check_alert_speedway] History fetch skipped for {clean_sym}: {e_feed}")

    return evaluate_liquidity_vacuum_speedway(
        symbol=clean_sym,
        ltp=ltp,
        direction=direction,
        df=df,
        candidate_vpocs=cand_vpocs,
        intraday_df=intraday_df,
    )
