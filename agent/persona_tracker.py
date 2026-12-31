"""
agent/persona_tracker.py
─────────────────────────
Self-Evolving Persona Track Record & Dynamic Conviction Weighting Engine.

Tracks empirical performance metrics (Win Rate, Brier Score, Realized R-Multiple,
Sector/Regime Affinity) for all 13 Specialist Personas. Dynamically calibrates
council ensemble consensus weights based on empirical accuracy.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Generator

from storage.consolidated_topology import resolve_store_path

MINIMUM_RESOLVED_CALLS_FOR_WEIGHTING = 30
MINIMUM_RESOLVED_CALLS_FOR_CONTEXT = 10


@dataclass
class PersonaTrackRecord:
    persona_id: str
    name: str
    win_rate: float | None
    total_calls: int
    winning_calls: int
    losing_calls: int
    brier_score: float | None
    avg_r_multiple: float | None
    compound_r: float | None
    dynamic_weight_multiplier: float = 1.0
    sector_affinity: dict[str, float] = field(default_factory=dict)
    regime_affinity: dict[str, float] = field(default_factory=dict)
    last_updated: str = ""
    data_status: str = "COLD_START"
    minimum_sample_size: int = MINIMUM_RESOLVED_CALLS_FOR_WEIGHTING


class PersonaTrackerEngine:
    """Manages persistent track records and calculates dynamic weighting multipliers."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        if db_path is None:
            self.db_path = resolve_store_path("alerts", "persona_track_records.db")
        else:
            self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _get_connection(self) -> Generator[sqlite3.Connection, None, None]:
        from engine.db_pool import managed_sqlite_connection

        with managed_sqlite_connection(self.db_path, timeout_sec=30.0) as conn:
            yield conn

    def _init_db(self) -> None:
        with self._get_connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS persona_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    persona_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    conviction_score REAL NOT NULL,
                    verdict TEXT NOT NULL,
                    entry_price REAL,
                    target_1 REAL,
                    stop_loss REAL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    exit_price REAL,
                    realized_r REAL,
                    sector TEXT,
                    regime TEXT,
                    provenance TEXT NOT NULL DEFAULT 'FORWARD_PATH_OBSERVATION',
                    decision_id TEXT,
                    horizon TEXT,
                    expiry_date TEXT,
                    model_id TEXT,
                    notes TEXT
                )
                """
            )
            cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(persona_calls)").fetchall()
            }
            for col_name, col_ddl in (
                (
                    "provenance",
                    "ALTER TABLE persona_calls ADD COLUMN provenance TEXT NOT NULL DEFAULT 'FORWARD_PATH_OBSERVATION'",
                ),
                ("decision_id", "ALTER TABLE persona_calls ADD COLUMN decision_id TEXT"),
                ("horizon", "ALTER TABLE persona_calls ADD COLUMN horizon TEXT"),
                ("expiry_date", "ALTER TABLE persona_calls ADD COLUMN expiry_date TEXT"),
                ("model_id", "ALTER TABLE persona_calls ADD COLUMN model_id TEXT"),
            ):
                if col_name not in cols:
                    conn.execute(col_ddl)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS persona_metrics (
                    persona_id TEXT PRIMARY KEY,
                    win_rate REAL NOT NULL,
                    total_calls INTEGER NOT NULL,
                    winning_calls INTEGER NOT NULL,
                    losing_calls INTEGER NOT NULL,
                    brier_score REAL NOT NULL,
                    avg_r_multiple REAL NOT NULL,
                    compound_r REAL NOT NULL,
                    sector_affinity TEXT,
                    regime_affinity TEXT,
                    last_updated TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def record_recommendation(
        self,
        persona_id: str,
        symbol: str,
        conviction_score: float,
        verdict: str,
        entry_price: float | None = None,
        target_1: float | None = None,
        stop_loss: float | None = None,
        sector: str | None = None,
        regime: str | None = None,
        provenance: str = "FORWARD_PATH_OBSERVATION",
        decision_id: str | None = None,
        horizon: str | None = None,
        expiry_date: str | None = None,
        model_id: str | None = None,
    ) -> int:
        """Store a live persona/seat recommendation (horizon- and decision-scoped)."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._get_connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO persona_calls (
                    persona_id, symbol, timestamp, conviction_score, verdict,
                    entry_price, target_1, stop_loss, sector, regime, provenance,
                    decision_id, horizon, expiry_date, model_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    persona_id.lower(),
                    symbol.upper(),
                    now_iso,
                    conviction_score,
                    verdict.upper(),
                    entry_price,
                    target_1,
                    stop_loss,
                    sector,
                    regime,
                    provenance,
                    decision_id,
                    horizon.upper() if horizon else None,
                    expiry_date,
                    model_id,
                ),
            )
            conn.commit()
            return cursor.lastrowid or 0

    def _refresh_metrics_snapshot(self, persona_id: str) -> None:
        """Persist materialized empirical summary row into persona_metrics."""
        rec = self.get_track_record(persona_id)
        if rec.total_calls <= 0:
            return
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO persona_metrics (
                    persona_id, win_rate, total_calls, winning_calls, losing_calls,
                    brier_score, avg_r_multiple, compound_r, sector_affinity,
                    regime_affinity, last_updated
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(persona_id) DO UPDATE SET
                    win_rate = excluded.win_rate,
                    total_calls = excluded.total_calls,
                    winning_calls = excluded.winning_calls,
                    losing_calls = excluded.losing_calls,
                    brier_score = excluded.brier_score,
                    avg_r_multiple = excluded.avg_r_multiple,
                    compound_r = excluded.compound_r,
                    sector_affinity = excluded.sector_affinity,
                    regime_affinity = excluded.regime_affinity,
                    last_updated = excluded.last_updated
                """,
                (
                    rec.persona_id,
                    float(rec.win_rate or 0.0),
                    rec.total_calls,
                    rec.winning_calls,
                    rec.losing_calls,
                    float(rec.brier_score or 0.0),
                    float(rec.avg_r_multiple or 0.0),
                    float(rec.compound_r or 0.0),
                    json.dumps(rec.sector_affinity),
                    json.dumps(rec.regime_affinity),
                    rec.last_updated,
                ),
            )
            conn.commit()

    def record_trade_outcome(
        self,
        call_id: int,
        status: str,  # 'TARGET_HIT', 'SL_HIT', 'CLOSED'
        exit_price: float,
        realized_r: float,
        notes: str = "",
        provenance: str = "FORWARD_PATH_OBSERVATION",
    ) -> None:
        """Update a recommendation outcome and refresh persisted persona_metrics."""
        pid = None
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT persona_id FROM persona_calls WHERE id = ?", (call_id,)
            ).fetchone()
            if row:
                pid = str(row["persona_id"])
            conn.execute(
                """
                UPDATE persona_calls
                SET status = ?, exit_price = ?, realized_r = ?, notes = ?, provenance = ?
                WHERE id = ?
                """,
                (status.upper(), exit_price, realized_r, notes, provenance, call_id),
            )
            conn.commit()
        if pid:
            self._refresh_metrics_snapshot(pid)

    def resolve_symbol_pending_calls(
        self,
        symbol: str,
        *,
        trade_direction: str,
        exit_price: float,
        realized_r: float,
        status: str,
        provenance: str = "FORWARD_PATH_OBSERVATION",
        notes: str = "",
        horizon: str | None = None,
        decision_id: str | None = None,
    ) -> int:
        """Resolve PENDING calls matching symbol + (optional) decision_id/horizon.

        Prevents short-horizon intraday alerts from corrupting long-horizon
        equity lenses (e.g. ``COMPOUNDER_MULTI_YEAR``).
        """
        sym_u = str(symbol or "").upper().strip()
        if not sym_u:
            return 0
        dir_u = str(trade_direction or "").upper().strip()
        trade_is_bull = dir_u in ("BULLISH", "LONG", "BUY", "STRONG_BUY")
        trade_is_bear = dir_u in ("BEARISH", "SHORT", "SELL", "STRONG_SELL")
        if not (trade_is_bull or trade_is_bear):
            return 0

        hz_u = str(horizon or "").upper().strip()
        intraday_mode = hz_u in ("INTRADAY", "SCALP", "INTRADAY_0DTE", "INTRADAY_SCALP_ONLY")
        long_horizons = {
            "COMPOUNDER_MULTI_YEAR",
            "POSITIONAL_MULTI_QUARTER",
            "SWING_2_6W",
            "SWING_3_8W",
            "SWING_1_4W",
            "AUDIT_CONTINUOUS",
        }

        resolved = 0
        touched_pids: set[str] = set()
        with self._get_connection() as conn:
            if decision_id:
                rows = conn.execute(
                    "SELECT id, persona_id, verdict, horizon FROM persona_calls "
                    "WHERE symbol = ? AND status = 'PENDING' AND decision_id = ?",
                    (sym_u, decision_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, persona_id, verdict, horizon FROM persona_calls "
                    "WHERE symbol = ? AND status = 'PENDING'",
                    (sym_u,),
                ).fetchall()
            for row in rows:
                row_hz = str(row["horizon"] or "").upper().strip()
                # Never resolve multi-week/multi-year lenses using an intraday alert
                if intraday_mode and row_hz in long_horizons:
                    continue
                if hz_u and row_hz and not intraday_mode and row_hz != hz_u:
                    continue
                v_u = str(row["verdict"] or "").upper().strip()
                if v_u in ("BUY", "STRONG_BUY"):
                    aligned = trade_is_bull
                elif v_u in ("SELL", "STRONG_SELL"):
                    aligned = trade_is_bear
                else:
                    continue
                signed_r = round(float(realized_r) if aligned else -float(realized_r), 3)
                out_status = (
                    "TARGET_HIT" if signed_r > 0 else ("SL_HIT" if signed_r < 0 else status.upper())
                )
                conn.execute(
                    """
                    UPDATE persona_calls
                    SET status = ?, exit_price = ?, realized_r = ?, notes = ?, provenance = ?
                    WHERE id = ?
                    """,
                    (out_status, exit_price, signed_r, notes, provenance, row["id"]),
                )
                touched_pids.add(str(row["persona_id"]))
                resolved += 1
            if resolved:
                conn.commit()
        for pid in touched_pids:
            self._refresh_metrics_snapshot(pid)
        return resolved

    def get_track_record(
        self,
        persona_id: str,
        sector: str | None = None,
        regime: str | None = None,
    ) -> PersonaTrackRecord:
        """Return metrics calculated solely from recorded, resolved recommendations.

        Until enough outcomes exist, the record deliberately remains in COLD_START
        with a neutral weight.  A named persona is not evidence of historical
        accuracy, and unverified priors must never influence a council vote.
        """
        pid = persona_id.lower()
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT conviction_score, realized_r, sector, regime, timestamp
                FROM persona_calls
                WHERE persona_id = ? AND status != 'PENDING' AND realized_r IS NOT NULL
                """,
                (pid,),
            ).fetchall()

        total_calls = len(rows)
        winning_calls = sum(1 for row in rows if float(row["realized_r"]) > 0)
        losing_calls = total_calls - winning_calls
        if not total_calls:
            return PersonaTrackRecord(
                persona_id=pid,
                name=pid.replace("_", " ").title(),
                win_rate=None,
                total_calls=0,
                winning_calls=0,
                losing_calls=0,
                brier_score=None,
                avg_r_multiple=None,
                compound_r=None,
                last_updated="No resolved outcomes recorded",
            )

        realized_rs = [float(row["realized_r"]) for row in rows]
        win_rate = 100.0 * winning_calls / total_calls
        avg_r = sum(realized_rs) / total_calls
        compound_r = sum(realized_rs)
        # Brier score compares the recorded conviction with the observed binary outcome.
        brier_score = (
            sum(
                (
                    (max(0.0, min(100.0, float(row["conviction_score"]))) / 100.0)
                    - (1.0 if float(row["realized_r"]) > 0 else 0.0)
                )
                ** 2
                for row in rows
            )
            / total_calls
        )

        sector_affinity = self._context_affinity(rows, "sector")
        regime_affinity = self._context_affinity(rows, "regime")
        data_status = (
            "ESTABLISHED"
            if total_calls >= MINIMUM_RESOLVED_CALLS_FOR_WEIGHTING
            else "INSUFFICIENT_SAMPLE"
        )
        final_multiplier = 1.0
        if data_status == "ESTABLISHED":
            # Payoff-aware calibration weight (does NOT penalize low-WR / high-R convexity):
            #   - Empirical-Bayes shrunk net expectancy in R (prior 0R, weight 10 calls)
            #   - Brier skill score vs neutral 0.25 coin-flip baseline
            #   - Severe tail-loss penalty when avg losing R exceeds -1.5R
            shrunk_exp_r = (total_calls * avg_r) / (total_calls + 10.0)
            exp_factor = 1.0 + max(-0.20, min(0.20, shrunk_exp_r * 0.25))
            brier_skill = 1.0 - (brier_score / 0.25)  # >0 better than coin flip
            skill_factor = 1.0 + max(-0.10, min(0.10, brier_skill * 0.15))
            losses = [r for r in realized_rs if r < 0]
            avg_loss_r = (sum(losses) / len(losses)) if losses else 0.0
            tail_factor = 0.90 if avg_loss_r < -1.5 else 1.0
            context_multiplier = 1.0
            if sector and sector in sector_affinity:
                context_multiplier *= 0.92 + (sector_affinity[sector] * 0.16)
            if regime and regime in regime_affinity:
                context_multiplier *= 0.92 + (regime_affinity[regime] * 0.16)
            final_multiplier = round(
                max(0.75, min(1.25, exp_factor * skill_factor * tail_factor * context_multiplier)),
                2,
            )

        return PersonaTrackRecord(
            persona_id=pid,
            name=pid.replace("_", " ").title(),
            win_rate=round(win_rate, 1),
            total_calls=total_calls,
            winning_calls=winning_calls,
            losing_calls=losing_calls,
            brier_score=round(brier_score, 3),
            avg_r_multiple=round(avg_r, 2),
            compound_r=round(compound_r, 2),
            dynamic_weight_multiplier=final_multiplier,
            sector_affinity=sector_affinity,
            regime_affinity=regime_affinity,
            last_updated=max(row["timestamp"] for row in rows),
            data_status=data_status,
        )

    @staticmethod
    def _context_affinity(rows: list[sqlite3.Row], field_name: str) -> dict[str, float]:
        """Return empirical win rates only for contexts with adequate outcomes."""
        grouped: dict[str, list[float]] = {}
        for row in rows:
            context = row[field_name]
            if context:
                grouped.setdefault(str(context), []).append(float(row["realized_r"]))
        return {
            context: round(sum(1 for result in outcomes if result > 0) / len(outcomes), 2)
            for context, outcomes in grouped.items()
            if len(outcomes) >= MINIMUM_RESOLVED_CALLS_FOR_CONTEXT
        }

    def get_all_track_records(
        self,
        sector: str | None = None,
        regime: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return track records for all 13 personas."""
        order = [
            "buffett",
            "jhunjhunwala",
            "lynch",
            "soros",
            "munger",
            "forensic",
            "minervini",
            "wyckoff",
            "oneil",
            "taleb",
            "kedia",
            "simons",
            "smc",
        ]
        results = []
        for pid in order:
            rec = self.get_track_record(pid, sector=sector, regime=regime)
            results.append(asdict(rec))
        return results

    def generate_post_mortem(
        self,
        persona_id: str,
        symbol: str,
        outcome_status: str,
        realized_r: float,
        entry_price: float,
        exit_price: float,
        sector: str = "Broad Market",
    ) -> dict[str, Any]:
        """Generate structured trade post-mortem retrospective analysis."""
        pid = persona_id.lower()
        is_win = outcome_status.upper() in ["TARGET_HIT", "WIN", "PROFIT"] or realized_r > 0

        if is_win:
            retrospective_thesis = (
                f"✅ Successful {pid.capitalize()} thesis on {symbol}. Setup captured {realized_r:.1f}R payoff. "
                f"Volume spread confluence and structural momentum in {sector} confirmed institutional sponsorship."
            )
            key_learning = (
                "Trail stop aggressively to breakeven + buffer once 2R milestone is printed."
            )
            rule_reinforcement = "Maintain disciplined position sizing and let winners expand into multi-session markups."
        else:
            retrospective_thesis = (
                f"⚠️ Setup on {symbol} reached invalidation threshold ({realized_r:.1f}R). "
                f"Market structure shifted against thesis or liquidity absorption failed in {sector}."
            )
            key_learning = "Exited cleanly at pre-defined stop loss without emotional hesitation."
            rule_reinforcement = (
                "Never widen invalidation stops or average into underwater positions."
            )

        pm_record = {
            "persona_id": pid,
            "symbol": symbol.upper(),
            "outcome_status": outcome_status.upper(),
            "realized_r": realized_r,
            "entry_price": entry_price,
            "exit_price": exit_price,
            "sector": sector,
            "retrospective_thesis": retrospective_thesis,
            "key_learning": key_learning,
            "rule_reinforcement": rule_reinforcement,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "persisted_to_memory": False,
        }
        # Persist structured verbal lesson (FinCon-style) into EpisodicTradeMemoryStore
        # strictly outside pytest unless explicitly configured.
        import os

        if not os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                from engine.episodic_memory import TradeEpisode, get_episodic_memory_store

                ep_id = f"pm-{pid}-{symbol.upper()}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
                is_long = exit_price >= entry_price if is_win else exit_price < entry_price
                pnl_pts = round(
                    exit_price - entry_price if is_long else entry_price - exit_price, 2
                )
                pnl_pct = round((pnl_pts / entry_price) * 100.0, 2) if entry_price > 0 else 0.0
                # Derive non-zero implied risk distance from realized_r when SL wasn't passed,
                # and store non-negative mae_r (abs adverse excursion) so episodic_memory accepts it.
                risk_dist = (
                    abs(float(exit_price) - float(entry_price)) / abs(float(realized_r))
                    if abs(float(realized_r)) > 1e-6
                    and abs(float(exit_price) - float(entry_price)) > 1e-6
                    else 0.0
                )
                if risk_dist <= 0.0:
                    pm_record["persisted_to_memory"] = False
                    return pm_record
                derived_sl = round(
                    float(entry_price) - risk_dist if is_long else float(entry_price) + risk_dist, 2
                )
                ep = TradeEpisode(
                    episode_id=ep_id,
                    session_date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                    symbol=symbol.upper(),
                    direction="LONG" if is_long else "SHORT",
                    entry_price=float(entry_price),
                    exit_price=float(exit_price),
                    stop_loss=derived_sl,
                    target_1=float(exit_price),
                    pnl_pts=pnl_pts,
                    pnl_pct=pnl_pct,
                    r_multiple=float(realized_r),
                    mfe_r=max(0.0, float(realized_r)),
                    mae_r=max(0.0, -float(realized_r)),
                    execution_efficiency=1.0 if is_win else 0.0,
                    vix_regime="UNAVAILABLE",
                    day_archetype="UNAVAILABLE",
                    vpin_regime="UNAVAILABLE",
                    holding_duration_mins=0.0,
                    exit_reason=outcome_status.upper(),
                    win_loss="WIN" if is_win else "LOSS",
                    narrative=f"[{pid}] {retrospective_thesis} | Lesson: {key_learning}",
                    provenance="ALERT_FORWARD_PATH",
                )
                pm_record["persisted_to_memory"] = bool(
                    get_episodic_memory_store().record_episode(ep)
                )
            except Exception:
                pm_record["persisted_to_memory"] = False
        return pm_record


# Global singleton instance
_tracker_instance: PersonaTrackerEngine | None = None


def get_persona_tracker() -> PersonaTrackerEngine:
    global _tracker_instance
    if _tracker_instance is None:
        _tracker_instance = PersonaTrackerEngine()
    return _tracker_instance


def reset_all() -> None:
    """Hermetic test reset hook clearing global PersonaTracker singleton."""
    global _tracker_instance
    _tracker_instance = None
