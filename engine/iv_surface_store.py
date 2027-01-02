"""
engine/iv_surface_store.py
──────────────────────────
Persistence, DuckDB/Parquet lake archival, SABR smile fitting, and strategy envelope helpers
for Constant-Tenor Implied Volatility Surfaces (`engine/iv_surface.py`).
"""

from __future__ import annotations

import logging
import math
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import pandas as pd

from config.constants import IST
from config.paths import app_data_path
from engine.iv_surface_core import (
    IVSurfaceSnapshot,
    build_iv_surface_snapshot,
    compute_iv_rank_and_percentile,
    compute_symbol_realized_vol_20d,
    extract_surface_inputs_from_chain,
    sanitize_skew_and_slope,
)
from market.single_flight_cache import SingleFlightCache

logger = logging.getLogger(__name__)


def _iv_facade_attr(name: str, fallback: Any) -> Any:
    mod = sys.modules.get("engine.iv_surface")
    return getattr(mod, name, fallback) if mod is not None else fallback


def _get_iv_db_path() -> Path:
    return app_data_path("iv_history.db")


def _get_iv_parquet_path(symbol: str) -> Path:
    safe_sym = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in symbol.upper())
    return app_data_path("warehouse", "lake", "iv_surface", f"symbol={safe_sym}", "history.parquet")


def _sync_iv_row_to_parquet(row_dict: dict[str, Any]) -> None:
    """Append/upsert a daily IV surface observation to partitioned Parquet lake (best-effort)."""
    try:
        sym = str(row_dict.get("symbol") or "").upper().strip()
        s_date = str(row_dict.get("session_date") or "").strip()
        if not sym or not s_date:
            return
        pq_path = _get_iv_parquet_path(sym)
        pq_path.parent.mkdir(parents=True, exist_ok=True)
        new_df = pd.DataFrame([row_dict])
        if pq_path.exists():
            try:
                old_df = pd.read_parquet(pq_path)
                merged = pd.concat([old_df, new_df], ignore_index=True)
                merged = merged.drop_duplicates(subset=["symbol", "session_date"], keep="last")
                merged = merged.sort_values("session_date").reset_index(drop=True)
            except Exception:
                merged = new_df
        else:
            merged = new_df
        tmp_path = pq_path.with_suffix(".parquet.tmp")
        merged.to_parquet(tmp_path, index=False, compression="snappy")
        tmp_path.replace(pq_path)
    except Exception as exc:
        logger.debug("[iv_surface] Parquet lake sync skipped: %s", exc)


def _ensure_iv_surface_columns(conn: Any) -> None:
    """Idempotently add extended IV surface columns to existing SQLite archives."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(iv_daily_surface)").fetchall()}
    migrations = [
        ("atm_iv_7d", "REAL"),
        ("term_structure_slope", "REAL"),
        ("realized_vol_20d", "REAL"),
        ("vrp", "REAL"),
        ("near_expiry", "TEXT"),
        ("next_expiry", "TEXT"),
        ("source_provenance", "TEXT"),
    ]
    for col_name, col_type in migrations:
        if col_name not in existing:
            conn.execute(f"ALTER TABLE iv_daily_surface ADD COLUMN {col_name} {col_type}")


def record_iv_observation(
    snapshot: IVSurfaceSnapshot,
    session_date: Optional[str] = None,
    *,
    overwrite_existing: bool = True,
    surface_cache: Optional[SingleFlightCache[Any]] = None,
) -> bool:
    """Persist one daily constant-tenor IV/skew/VRP observation (idempotent per symbol+date)."""
    iv30, iv7 = snapshot.atm_iv_30d, snapshot.atm_iv_7d
    sym = str(snapshot.symbol or "").upper().strip()
    prov = str(getattr(snapshot, "source_provenance", "") or "").strip()
    if (
        snapshot.status != "AVAILABLE"
        or not sym
        or not prov
        or iv30 is None
        or not math.isfinite(iv30)
        or not (0.0 < iv30 <= 200.0)
        or (iv7 is not None and (not math.isfinite(iv7) or not (0.0 < iv7 <= 200.0)))
        or (snapshot.near_dte is not None and snapshot.near_dte < 0)
        or (
            snapshot.near_dte is not None
            and snapshot.next_dte is not None
            and snapshot.next_dte < snapshot.near_dte
        )
    ):
        logger.warning(
            "[iv_surface] Rejected invalid IV observation sym=%s iv30=%r iv7=%r dte=(%r,%r) prov=%r",
            sym,
            iv30,
            iv7,
            snapshot.near_dte,
            snapshot.next_dte,
            prov,
        )
        return False

    skew_out, slope_out = sanitize_skew_and_slope(snapshot.skew_25d, snapshot.term_structure_slope)
    if (snapshot.skew_25d is not None and skew_out is None) or (
        snapshot.term_structure_slope is not None and slope_out is None
    ):
        logger.warning(
            "[iv_surface] Nulled extreme skew=%r/slope=%r for sym=%s date=%s",
            snapshot.skew_25d,
            snapshot.term_structure_slope,
            sym,
            session_date or str(snapshot.as_of or "")[:10],
        )

    s_date = session_date or str(snapshot.as_of or "")[:10] or datetime.now(IST).date().isoformat()
    db_path = _iv_facade_attr("_get_iv_db_path", _get_iv_db_path)()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conflict_clause = (
        """
                ON CONFLICT(symbol, session_date) DO UPDATE SET
                    atm_iv_30d = excluded.atm_iv_30d,
                    skew_25d = excluded.skew_25d,
                    near_dte = excluded.near_dte,
                    next_dte = excluded.next_dte,
                    atm_iv_7d = excluded.atm_iv_7d,
                    term_structure_slope = excluded.term_structure_slope,
                    realized_vol_20d = excluded.realized_vol_20d,
                    vrp = excluded.vrp,
                    near_expiry = excluded.near_expiry,
                    next_expiry = excluded.next_expiry,
                    source_provenance = excluded.source_provenance,
                    updated_at = excluded.updated_at
                WHERE excluded.next_dte IS NOT NULL OR iv_daily_surface.next_dte IS NULL
        """
        if overwrite_existing
        else "ON CONFLICT(symbol, session_date) DO NOTHING"
    )
    from engine.db_pool import managed_sqlite_connection

    with managed_sqlite_connection(db_path, timeout_sec=15.0) as conn:
        with conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS iv_daily_surface (
                    symbol TEXT NOT NULL,
                    session_date TEXT NOT NULL,
                    atm_iv_30d REAL NOT NULL CHECK (atm_iv_30d > 0.0 AND atm_iv_30d <= 200.0),
                    skew_25d REAL,
                    near_dte INTEGER CHECK (near_dte IS NULL OR near_dte >= 0),
                    next_dte INTEGER CHECK (next_dte IS NULL OR next_dte >= 0),
                    atm_iv_7d REAL CHECK (atm_iv_7d IS NULL OR (atm_iv_7d > 0.0 AND atm_iv_7d <= 200.0)),
                    term_structure_slope REAL,
                    realized_vol_20d REAL CHECK (realized_vol_20d IS NULL OR realized_vol_20d >= 0.0),
                    vrp REAL,
                    near_expiry TEXT,
                    next_expiry TEXT,
                    source_provenance TEXT NOT NULL CHECK (length(trim(source_provenance)) > 0),
                    updated_at TEXT NOT NULL,
                    CHECK (next_dte IS NULL OR near_dte IS NULL OR next_dte >= near_dte),
                    PRIMARY KEY (symbol, session_date)
                )
                """
            )
            _ensure_iv_surface_columns(conn)
            cur = conn.execute(
                f"""
                INSERT INTO iv_daily_surface
                    (symbol, session_date, atm_iv_30d, skew_25d, near_dte, next_dte,
                     atm_iv_7d, term_structure_slope, realized_vol_20d, vrp,
                     near_expiry, next_expiry, source_provenance, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                {conflict_clause}
                """,
                (
                    sym,
                    s_date,
                    float(snapshot.atm_iv_30d),
                    skew_out,
                    snapshot.near_dte,
                    snapshot.next_dte,
                    float(snapshot.atm_iv_7d) if snapshot.atm_iv_7d is not None else None,
                    slope_out,
                    (
                        float(snapshot.realized_vol_20d)
                        if snapshot.realized_vol_20d is not None
                        else None
                    ),
                    float(snapshot.vrp) if snapshot.vrp is not None else None,
                    snapshot.near_expiry,
                    snapshot.next_expiry,
                    prov,
                    snapshot.as_of,
                ),
            )
            saved = bool(cur.rowcount and cur.rowcount > 0)
    if saved:
        _sync_iv_row_to_parquet(
            {
                "symbol": sym,
                "session_date": s_date,
                "atm_iv_30d": float(snapshot.atm_iv_30d),
                "skew_25d": skew_out,
                "near_dte": snapshot.near_dte,
                "next_dte": snapshot.next_dte,
                "atm_iv_7d": snapshot.atm_iv_7d,
                "term_structure_slope": slope_out,
                "realized_vol_20d": snapshot.realized_vol_20d,
                "vrp": snapshot.vrp,
                "near_expiry": snapshot.near_expiry,
                "next_expiry": snapshot.next_expiry,
                "source_provenance": prov,
                "updated_at": snapshot.as_of,
            }
        )
        if surface_cache is not None:
            surface_cache.put(sym, snapshot)
    return saved


def load_historical_30d_ivs(symbol: str, limit: int = 252) -> list[float]:
    """Load persisted chronological daily constant-30D ATM IV observations (SQLite + DuckDB lake fallback)."""
    sym = str(symbol or "").upper().strip()
    if not sym:
        return []
    db_path = _iv_facade_attr("_get_iv_db_path", _get_iv_db_path)()
    if db_path.exists():
        from engine.db_pool import managed_sqlite_connection

        with managed_sqlite_connection(db_path, timeout_sec=15.0) as conn:
            rows = conn.execute(
                """
                SELECT atm_iv_30d FROM (
                    SELECT session_date, atm_iv_30d
                    FROM iv_daily_surface
                    WHERE symbol = ?
                    ORDER BY session_date DESC
                    LIMIT ?
                ) ORDER BY session_date ASC
                """,
                (sym, max(1, int(limit))),
            ).fetchall()
        vals = [float(r[0]) for r in rows if r and r[0] is not None and float(r[0]) > 0]
        if vals:
            return vals

    pq_path = _get_iv_parquet_path(sym)
    if pq_path.exists():
        try:
            import duckdb

            con = duckdb.connect(":memory:")
            try:
                res = con.execute(
                    f"SELECT atm_iv_30d FROM read_parquet('{pq_path.as_posix()}') "
                    "WHERE atm_iv_30d > 0 ORDER BY session_date ASC LIMIT ?",
                    [max(1, int(limit))],
                ).fetchall()
                return [float(r[0]) for r in res if r and r[0] is not None]
            finally:
                con.close()
        except Exception as exc:
            logger.debug("[iv_surface] DuckDB parquet fallback read failed for %s: %s", sym, exc)
    return []


def build_iv_surface_from_warehouse(
    symbol: str,
    *,
    ohlcv_daily: Optional[pd.DataFrame] = None,
    date_str: Optional[str] = None,
    now_dt: Optional[datetime] = None,
    persist: bool = True,
) -> IVSurfaceSnapshot:
    """Build an IVSurfaceSnapshot from archived TickWarehouse option-chain snapshots."""
    from engine.alert_identity import canonical_alert_symbol
    from engine.tick_warehouse import get_tick_warehouse

    clean = canonical_alert_symbol(symbol).upper()
    ref_now = now_dt or datetime.now(IST)
    wh = get_tick_warehouse()
    df = wh.query_option_chain_snapshots(clean, date_str=date_str)
    if (df is None or df.empty) and not date_str:
        for days_back in range(1, 31):
            prev_d = (ref_now - timedelta(days=days_back)).strftime("%Y-%m-%d")
            cand_df = wh.query_option_chain_snapshots(clean, date_str=prev_d)
            if cand_df is not None and not cand_df.empty:
                df = cand_df
                break
    if df is None or df.empty:
        return IVSurfaceSnapshot(
            symbol=clean,
            as_of=ref_now.isoformat(),
            status="UNAVAILABLE",
            unavailability_reason=f"No archived option chain snapshots for {clean}.",
        )

    latest_ts = int(df["timestamp"].max())
    latest_df = df[df["timestamp"] == latest_ts]
    snap_dt = datetime.fromtimestamp(latest_ts / 1000.0, tz=IST)

    spots = pd.to_numeric(latest_df.get("spot"), errors="coerce").dropna()
    spot_val = float(spots.iloc[0]) if not spots.empty and float(spots.iloc[0]) > 0 else 0.0
    if spot_val <= 0 and ohlcv_daily is not None and not ohlcv_daily.empty:
        try:
            idx_dates = pd.to_datetime(ohlcv_daily.index).date
            sub_daily = ohlcv_daily[idx_dates <= snap_dt.date()]
            if not sub_daily.empty:
                c_val = float(sub_daily["close"].iloc[-1] or 0.0)
                if c_val > 0:
                    spot_val = c_val
        except Exception as e_daily_iv:
            logger.debug(f"[iv_surface] Daily close lookup skipped for {clean}: {e_daily_iv}")
    if spot_val <= 0:
        try:
            from engine.historical_warehouse import historical_warehouse

            snap_naive = snap_dt.replace(tzinfo=None)
            for iv_name in ("5m", "day"):
                w_df = historical_warehouse.load_bars(clean, interval=iv_name)
                if w_df is not None and not w_df.empty:
                    sub_w = w_df[w_df.index <= snap_naive]
                    if sub_w.empty:
                        sub_w = w_df[w_df.index.date <= snap_dt.date()]
                    if not sub_w.empty:
                        c_val = float(sub_w["close"].iloc[-1] or 0.0)
                        if c_val > 0:
                            spot_val = c_val
                            break
        except Exception as e_wh_iv:
            logger.debug(f"[iv_surface] Warehouse spot lookup skipped for {clean}: {e_wh_iv}")
    if spot_val <= 0 and snap_dt.date() == ref_now.date():
        try:
            from market.quotes import get_quote

            q = get_quote(clean)
            lp = float(
                getattr(q, "ltp", 0.0) or (q.get("ltp", 0.0) if isinstance(q, dict) else 0.0) or 0.0
            )
            if lp > 0:
                spot_val = lp
        except Exception as e_qt_iv:
            logger.debug(f"[iv_surface] Live quote spot lookup skipped for {clean}: {e_qt_iv}")
    if spot_val <= 0:
        return IVSurfaceSnapshot(
            symbol=clean,
            as_of=snap_dt.isoformat(),
            status="UNAVAILABLE",
            unavailability_reason=f"Archived chain snapshot for {clean} lacks underlying spot.",
        )

    chain_rows = latest_df.to_dict(orient="records")
    inputs = extract_surface_inputs_from_chain(
        chain_rows, spot_val, as_of_date=snap_dt, underlying=clean
    )
    if not inputs or not inputs.get("near_atm_iv"):
        return IVSurfaceSnapshot(
            symbol=clean,
            as_of=snap_dt.isoformat(),
            status="UNAVAILABLE",
            unavailability_reason=f"Archived chain snapshot for {clean} lacks valid IV/DTE strikes.",
        )

    rv_20 = compute_symbol_realized_vol_20d(clean, ohlcv_daily=ohlcv_daily)
    hist_30d = load_historical_30d_ivs(clean)
    snap = build_iv_surface_snapshot(
        symbol=clean,
        near_atm_iv=inputs.get("near_atm_iv"),
        near_dte=inputs.get("near_dte"),
        next_atm_iv=inputs.get("next_atm_iv"),
        next_dte=inputs.get("next_dte"),
        iv_25d_put=inputs.get("iv_25d_put"),
        iv_25d_call=inputs.get("iv_25d_call"),
        historical_30d_ivs=hist_30d,
        now_dt=snap_dt,
        near_expiry=inputs.get("near_expiry"),
        next_expiry=inputs.get("next_expiry"),
        realized_vol_20d=rv_20,
    )
    if persist and snap.status == "AVAILABLE":
        record_iv_observation(snap, session_date=snap_dt.date().isoformat())
    return snap


def classify_vrp_strategy_envelope(snap: Optional[IVSurfaceSnapshot]) -> dict[str, Any]:
    """Unified VRP + Term-Structure + Skew guidance from the canonical IV surface."""
    if snap is None or snap.status != "AVAILABLE" or snap.atm_iv_30d is None:
        return {
            "status": "UNAVAILABLE",
            "strategy_bias": "STANDARD_DEFINED_RISK",
            "prefer_spread": False,
            "vrp_regime": "UNAVAILABLE",
            "iv_rank_status": "UNAVAILABLE",
        }

    vrp = snap.vrp
    slope = snap.term_structure_slope
    skew = snap.skew_25d
    ivr_status = "CALIBRATED" if snap.iv_rank is not None else "UNAVAILABLE"

    if vrp is not None and vrp >= 4.0:
        vrp_reg = "HIGH_VRP_RICH"
    elif vrp is not None and vrp <= -2.0:
        vrp_reg = "CHEAP_GAMMA_EXPANSION"
    else:
        vrp_reg = "BALANCED"

    is_backw = slope is not None and slope < -1.5
    prefer_spread = bool(vrp_reg == "HIGH_VRP_RICH" or is_backw)
    if prefer_spread:
        strat = "VERTICAL_OR_CREDIT_SPREAD"
    elif vrp_reg == "CHEAP_GAMMA_EXPANSION":
        strat = "DIRECTIONAL_DEBIT_OR_CALENDAR"
    else:
        strat = "ATM_DIRECTIONAL_OR_DEBIT_SPREAD"

    return {
        "status": "AVAILABLE",
        "strategy_bias": strat,
        "prefer_spread": prefer_spread,
        "vrp_regime": vrp_reg,
        "vrp": vrp,
        "term_structure_state": "BACKWARDATION"
        if is_backw
        else ("CONTANGO" if (slope is not None and slope > 1.5) else "FLAT"),
        "skew_25d": skew,
        "iv_rank": snap.iv_rank,
        "iv_rank_status": ivr_status,
    }


def fit_sabr_smile_for_surface(
    chain: list[Any],
    spot: float,
    dte_days: float,
    *,
    underlying: str = "",
) -> Optional[dict[str, Any]]:
    """Calibrate an arbitrage-free Hagan SABR smile via ``analysis.vol_surface``."""
    try:
        from analysis.vol_surface import calibrate_sabr

        if spot <= 0 or not chain:
            return None
        eff_dte = max(0.05, float(dte_days))
        t_years = eff_dte / 365.0
        strike_data: dict[float, float] = {}
        for row in chain:
            raw_k = getattr(row, "strike", None)
            raw_iv = getattr(row, "iv", None)
            if raw_k is None or raw_iv is None:
                continue
            k = float(raw_k)
            iv = float(raw_iv)
            if k <= 0 or iv <= 0:
                continue
            opt_t = str(getattr(row, "option_type", "") or "").upper()
            if (
                (k <= spot and opt_t == "PE")
                or (k > spot and opt_t == "CE")
                or k not in strike_data
            ):
                strike_data[k] = iv
        if len(strike_data) < 3:
            return None
        strikes = sorted(strike_data.keys())
        market_ivs = [strike_data[k] for k in strikes]
        params = calibrate_sabr(
            forward_price=float(spot),
            strikes=strikes,
            market_ivs=market_ivs,
            t_years=t_years,
            beta=0.7,
        )
        atm_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
        return {
            "alpha": float(params.alpha),
            "beta": float(params.beta),
            "rho": float(params.rho),
            "nu": float(params.nu),
            "forward": float(spot),
            "atm_vol": float(market_ivs[atm_idx]),
            "rmse_vol_pts": float(params.rmse),
            "converged": bool(params.converged),
            "butterfly_arbitrage_free": None,
            "strikes_used": len(strikes),
            "provenance": "HAGAN_SABR_2002",
        }
    except Exception as exc:
        logger.warning(f"[iv_surface] SABR fit skipped for {underlying}: {exc}")
        return None


def fit_ssvi_surface_for_chain(
    chain: list[Any],
    spot: float,
    dte_days: Optional[float] = None,
    *,
    underlying: str = "",
    as_of_dt: Optional[datetime] = None,
) -> Optional[dict[str, Any]]:
    """Fit global arbitrage-free Gatheral-Jacquier SSVI surface via ``analysis.ssvi_surface``."""
    try:
        from analysis.ssvi_surface import (
            calibrate_ssvi,
            compute_25d_risk_reversal_and_butterfly,
            compute_parity_forward,
        )
        from config.quant_policy import get_risk_free_rate

        if spot <= 0 or not chain:
            return None

        ref_dt = as_of_dt or datetime.now(IST)
        rate = get_risk_free_rate(ref_dt.date())

        # Extract parity pairs & OTM/near-ATM IV quotes grouped by expiry
        by_exp_pairs: dict[str, dict[float, dict[str, float]]] = {}
        raw_quotes: list[tuple[str, float, float, float]] = []  # (exp_key, k_strike, t_y, iv_dec)
        near_dte_fallback = max(0.05, float(dte_days if dte_days is not None else 7.0))

        for row in chain:
            if isinstance(row, dict):
                raw_k = row.get("strike")
                raw_iv = row.get("iv")
                opt_t = str(row.get("option_type") or row.get("type") or "").upper()
                exp_k = str(row.get("expiry") or row.get("expiry_date") or "NEAR")
                raw_dte = row.get("dte") or row.get("dte_days")
                bid = row.get("bid")
                ask = row.get("ask")
                ltp = row.get("ltp")
            else:
                raw_k = getattr(row, "strike", None)
                raw_iv = getattr(row, "iv", None)
                opt_t = str(getattr(row, "option_type", "") or "").upper()
                exp_k = str(getattr(row, "expiry", "") or "NEAR")
                raw_dte = getattr(row, "dte", None)
                bid = getattr(row, "bid", None)
                ask = getattr(row, "ask", None)
                ltp = getattr(row, "ltp", None)

            if raw_k is None:
                continue
            k_strike = float(raw_k)
            if k_strike <= 0:
                continue

            mid_px: Optional[float] = None
            if bid is not None and ask is not None and float(bid) > 0 and float(ask) > 0:
                mid_px = 0.5 * (float(bid) + float(ask))
            elif ltp is not None and float(ltp) > 0:
                mid_px = float(ltp)
            if mid_px is not None and opt_t in ("CE", "PE"):
                by_exp_pairs.setdefault(exp_k, {}).setdefault(k_strike, {})[opt_t] = mid_px

            if raw_iv is None:
                continue
            iv_val = float(raw_iv)
            if iv_val <= 0:
                continue
            iv_dec = iv_val / 100.0 if iv_val > 2.5 else iv_val
            if raw_dte is not None:
                dte_i = max(0.05, float(raw_dte))
            else:
                # Derive per-expiry DTE from explicit expiry date string instead of collapsing term structure
                dte_i = near_dte_fallback
                if exp_k and exp_k != "NEAR":
                    try:
                        from datetime import date as _d_cls

                        exp_d = _d_cls.fromisoformat(str(exp_k).strip()[:10])
                        dte_i = max(0.05, float((exp_d - ref_dt.date()).days))
                    except ValueError:
                        dte_i = near_dte_fallback
            t_y = dte_i / 365.0
            if (
                (k_strike <= spot and opt_t == "PE")
                or (k_strike >= spot and opt_t == "CE")
                or opt_t not in ("CE", "PE")
            ):
                raw_quotes.append((exp_k, k_strike, t_y, iv_dec))

        if len(raw_quotes) < 4:
            return None

        # Derive per-expiry parity-implied forward (never reuse nearest expiry forward across term structure)
        exp_to_ty: dict[str, float] = {}
        for exp_k, _, t_y, _ in raw_quotes:
            exp_to_ty.setdefault(exp_k, t_y)
        fwd_by_exp: dict[str, float] = {}
        for exp_k, strikes_d in by_exp_pairs.items():
            pair_list = [
                (k_s, d["CE"], d["PE"]) for k_s, d in strikes_d.items() if "CE" in d and "PE" in d
            ]
            if pair_list:
                best_k, best_c, best_p = min(pair_list, key=lambda x: abs(x[0] - spot))
                t_e = exp_to_ty.get(exp_k, near_dte_fallback / 365.0)
                fwd_inferred = compute_parity_forward(
                    best_c, best_p, best_k, t_e, risk_free_rate=rate
                )
                if fwd_inferred is not None and fwd_inferred > 0:
                    fwd_by_exp[exp_k] = fwd_inferred
        fwd_price = next(iter(fwd_by_exp.values()), float(spot))

        # Compute per-expiry ATM total variance theta = atm_iv^2 * T and transform to (k, t, theta, w)
        atm_iv_by_exp: dict[str, float] = {}
        for exp_k in {q[0] for q in raw_quotes}:
            sub_q = [q for q in raw_quotes if q[0] == exp_k]
            f_e = fwd_by_exp.get(exp_k, fwd_price)
            atm_iv_by_exp[exp_k] = min(sub_q, key=lambda q: abs(q[1] - f_e))[3]

        ssvi_obs: list[tuple[float, float, float, float]] = []
        for exp_k, k_s, t_y, iv_dec in raw_quotes:
            f_e = fwd_by_exp.get(exp_k, fwd_price)
            log_m = math.log(k_s / f_e)
            atm_iv_e = atm_iv_by_exp.get(exp_k, iv_dec)
            theta_e = (atm_iv_e**2) * t_y
            w_obs = (iv_dec**2) * t_y
            ssvi_obs.append((log_m, t_y, theta_e, w_obs))

        params = calibrate_ssvi(ssvi_obs)
        if params is None:
            return None

        near_t = min(q[2] for q in raw_quotes)
        near_q = sorted((q for q in raw_quotes if abs(q[2] - near_t) < 1e-4), key=lambda x: x[1])
        atm_iv = min(near_q, key=lambda q: abs(q[1] - fwd_price))[3] if near_q else None
        put_wing = [q[3] for q in near_q if q[1] <= 0.98 * fwd_price]
        call_wing = [q[3] for q in near_q if q[1] >= 1.02 * fwd_price]
        skew_metrics = compute_25d_risk_reversal_and_butterfly(
            call_wing[0] if call_wing else None,
            put_wing[-1] if put_wing else None,
            atm_iv,
        )
        return {
            "status": "AVAILABLE",
            "rho": params.rho,
            "eta": params.eta,
            "gamma": params.gamma,
            "rmse_total_var": params.rmse_total_var,
            "butterfly_arbitrage_free": params.butterfly_arbitrage_free,
            "calendar_arbitrage_free": params.calendar_arbitrage_free,
            "converged": params.converged,
            "forward": round(fwd_price, 2),
            "atm_iv_near_pct": round(atm_iv * 100.0, 2) if atm_iv else None,
            **skew_metrics,
            "strikes_used": len(raw_quotes),
            "provenance": "SSVI_GATHERAL_JACQUIER_2014",
        }
    except Exception as exc:
        logger.warning(f"[iv_surface] SSVI fit skipped for {underlying}: {exc}")
        return None


def _load_today_iv_surface_from_db(clean: str, session_date: str) -> Optional[IVSurfaceSnapshot]:
    """Read an already-persisted today IVSurfaceSnapshot from SQLite without scanning Parquet."""
    db_path = _iv_facade_attr("_get_iv_db_path", _get_iv_db_path)()
    if not clean or not db_path.exists():
        return None
    try:
        from engine.db_pool import managed_sqlite_connection

        with managed_sqlite_connection(db_path, timeout_sec=5.0) as conn:
            row = conn.execute(
                """
                SELECT atm_iv_30d, skew_25d, near_dte, next_dte, atm_iv_7d,
                       term_structure_slope, realized_vol_20d, vrp,
                       near_expiry, next_expiry, source_provenance, updated_at
                FROM iv_daily_surface
                WHERE symbol = ? AND session_date = ?
                LIMIT 1
                """,
                (clean, session_date),
            ).fetchone()
        if not row or row[0] is None:
            return None
        hist_30d = load_historical_30d_ivs(clean)
        ivr, ivp, count = compute_iv_rank_and_percentile(float(row[0]), hist_30d, min_samples=20)
        depth = (
            "CALIBRATED (>=60)"
            if count >= 60
            else ("WARMING (20-59)" if count >= 20 else "INSUFFICIENT (<20)")
        )
        return IVSurfaceSnapshot(
            symbol=clean,
            as_of=str(row[11] or datetime.now(IST).isoformat()),
            status="AVAILABLE",
            atm_iv_30d=float(row[0]),
            atm_iv_7d=float(row[4]) if row[4] is not None else None,
            skew_25d=float(row[1]) if row[1] is not None else None,
            term_structure_slope=float(row[5]) if row[5] is not None else None,
            realized_vol_20d=float(row[6]) if row[6] is not None else None,
            vrp=float(row[7]) if row[7] is not None else None,
            iv_rank=ivr,
            iv_percentile=ivp,
            iv_rank_depth_status=depth,
            sample_count=count,
            near_expiry=row[8],
            next_expiry=row[9],
            near_dte=int(row[2]) if row[2] is not None else None,
            next_dte=int(row[3]) if row[3] is not None else None,
            source_provenance=str(row[10] or "SQLITE_IV_ARCHIVE"),
        )
    except Exception as exc_db:
        logger.debug(f"[iv_surface] Today DB read skipped for {clean}: {exc_db}")
        return None


def _build_iv_surface_from_ocm_ram(clean: str) -> Optional[IVSurfaceSnapshot]:
    """Synthesize IVSurfaceSnapshot directly from in-memory OCManager option chain (0 disk scans)."""
    try:
        from market.oc_manager import get_oc_manager

        ocm = get_oc_manager()
        chain = ocm.get_cached_chain(clean, max_age_sec=900.0)
        if not chain:
            return None
        spot_val = float(ocm._last_spot_at_refresh.get(clean) or 0.0)
        if spot_val <= 0:
            try:
                from engine.market_matrix import get_market_matrix

                mm_spot = get_market_matrix().get_spot(clean)
                if mm_spot and float(mm_spot) > 0:
                    spot_val = float(mm_spot)
            except Exception as e_mm:
                logger.debug(f"[iv_surface] MarketMatrix spot skipped for {clean}: {e_mm}")
        if spot_val <= 0:
            try:
                from engine.market_data_bus import get_quote_cached_first

                q = get_quote_cached_first(clean, ws_only=True)
                if q and float(getattr(q, "last_price", 0.0) or 0.0) > 0:
                    spot_val = float(q.last_price)
            except Exception as e_q:
                logger.debug(f"[iv_surface] Cached quote spot skipped for {clean}: {e_q}")
        if spot_val <= 0:
            return None

        now_dt = datetime.now(IST)
        inputs = extract_surface_inputs_from_chain(
            chain, spot_val, as_of_date=now_dt, underlying=clean
        )
        if not inputs or not inputs.get("near_atm_iv"):
            return None
        rv_20 = _iv_facade_attr("compute_symbol_realized_vol_20d", compute_symbol_realized_vol_20d)(
            clean
        )
        hist_30d = _iv_facade_attr("load_historical_30d_ivs", load_historical_30d_ivs)(clean)
        snap = build_iv_surface_snapshot(
            symbol=clean,
            near_atm_iv=inputs.get("near_atm_iv"),
            near_dte=inputs.get("near_dte"),
            next_atm_iv=inputs.get("next_atm_iv"),
            next_dte=inputs.get("next_dte"),
            iv_25d_put=inputs.get("iv_25d_put"),
            iv_25d_call=inputs.get("iv_25d_call"),
            historical_30d_ivs=hist_30d,
            now_dt=now_dt,
            near_expiry=inputs.get("near_expiry"),
            next_expiry=inputs.get("next_expiry"),
            realized_vol_20d=rv_20,
            source_provenance="OC_MANAGER_RAM",
        )
        return snap if snap.status == "AVAILABLE" else None
    except Exception as exc_ocm:
        logger.debug(f"[iv_surface] OCM RAM surface build skipped for {clean}: {exc_ocm}")
        return None
