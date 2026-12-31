# -*- coding: utf-8 -*-
"""
engine/episodic_memory.py
─────────────────────────
Episodic Trade Memory & Reflective Experience Replay (Reflective RAG).

Indexes completed trades and postmortems into a persistent SQLite store
(`data/memory/trade_episodes.db`), capturing full market regime fingerprints
(VIX regime, Dalton day archetype, VPIN toxicity, initial balance status, MFE/MAE).

Before trade execution, queries the most analogous historical market setups
to surface empirical probabilities, expected drawdowns, and actionable trade lessons.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from storage.consolidated_topology import resolve_store_path
import numpy as np

logger = logging.getLogger("chanakya.engine.episodic_memory")
from config.constants import IST_ZONE as IST


@dataclass
class TradeEpisode:
    """Immutable record of an executed trade lifecycle episode."""

    episode_id: str
    session_date: str
    symbol: str
    direction: str  # "LONG" | "SHORT" | "BULLISH" | "BEARISH"
    entry_price: float
    exit_price: float
    stop_loss: float
    target_1: float
    pnl_pts: float
    pnl_pct: float
    r_multiple: float
    mfe_r: float
    mae_r: float
    execution_efficiency: float
    vix_regime: str  # "ULTRA_LOW_IV" | "NORMAL_IV" | "INFLATED_IV" | "TAIL_RISK"
    day_archetype: str  # "TREND_DAY" | "NORMAL_DAY" | "NORMAL_VARIATION_DAY"
    vpin_regime: str  # "LOW_TOXICITY" | "MODERATE_TOXICITY" | "HIGH_TOXICITY" | "EXTREME_TOXICITY"
    holding_duration_mins: float
    exit_reason: str  # "T1_HIT" | "T2_HIT" | "RUNNER_TRAILED" | "STOPPED_OUT" | "BREAKEVEN_EXIT"
    win_loss: str  # "WIN" | "LOSS" | "BREAKEVEN"
    narrative: str = ""
    provenance: str = "ALERT_FORWARD_PATH"
    order_id: Optional[str] = None
    reconciled_digest: Optional[str] = None
    created_at: str = field(
        default_factory=lambda: datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AnalogyQueryResult:
    """Statistical summary of top analogous historical setups."""

    symbol: str
    direction: str
    sample_size: int
    win_rate_pct: float
    avg_mfe_r: float
    avg_mae_r: float
    avg_eer: float
    analogous_episodes: list[dict[str, Any]]
    confidence_calibration: str  # "HIGH_CONFIDENCE_SETUP" | "HIGH_MAE_DRAWDOWN_PRONE" | "CHOPPY_REGIME_CAUTION" | "INSUFFICIENT_HISTORY"
    heuristic_recommendation: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_vix_regime_label(raw: Any) -> str:
    """Canonical SSOT normalizer unifying historical VIX regime aliases to quant_policy names."""
    tok = str(raw or "").upper().strip()
    if not tok or tok in ("UNAVAILABLE", "UNKNOWN", "NONE", "N/A"):
        return "UNAVAILABLE"
    if tok in ("ULTRA_LOW_IV", "LOW_IV", "LOW_VIX", "LOW_VOL_COMPRESSED", "COMPRESSED"):
        return "LOW_VOL_COMPRESSED"
    if tok in ("NORMAL_IV", "NORMAL_VIX", "NORMAL", "NORMAL_VOLATILITY", "NORMAL_MOMENTUM"):
        return "NORMAL"
    if tok in ("INFLATED_IV", "ELEVATED_IV", "ELEVATED_VIX", "ELEVATED", "HIGH_VOL"):
        return "ELEVATED"
    if tok in ("TAIL_RISK", "HIGH_IV", "CRISIS_VIX", "EXTREME_TAIL", "EXTREME"):
        return "EXTREME_TAIL"
    return tok


class EpisodicTradeMemoryStore:
    """Thread-safe persistent store for trade episodes and regime analogy queries."""

    def __init__(self, db_path: Optional[Path] = None):
        if db_path:
            self._db_path = Path(db_path)
        else:
            self._db_path = resolve_store_path("alerts", "memory/trade_episodes.db")
            self._db_path.parent.mkdir(parents=True, exist_ok=True)

        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        from engine.db_pool import open_sqlite_connection

        return open_sqlite_connection(self._db_path, timeout_sec=10.0)

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS trade_episodes (
                        episode_id TEXT PRIMARY KEY,
                        session_date TEXT NOT NULL,
                        symbol TEXT NOT NULL CHECK (length(trim(symbol)) > 0),
                        direction TEXT NOT NULL CHECK (length(trim(direction)) > 0),
                        entry_price REAL NOT NULL CHECK (entry_price > 0.0),
                        exit_price REAL NOT NULL CHECK (exit_price > 0.0),
                        stop_loss REAL NOT NULL CHECK (stop_loss > 0.0),
                        target_1 REAL NOT NULL CHECK (target_1 >= 0.0),
                        pnl_pts REAL NOT NULL,
                        pnl_pct REAL NOT NULL,
                        r_multiple REAL NOT NULL CHECK (ABS(r_multiple) <= 10.0),
                        mfe_r REAL NOT NULL CHECK (mfe_r >= 0.0),
                        mae_r REAL NOT NULL CHECK (mae_r >= 0.0),
                        execution_efficiency REAL NOT NULL,
                        vix_regime TEXT NOT NULL CHECK (length(trim(vix_regime)) > 0),
                        day_archetype TEXT NOT NULL CHECK (length(trim(day_archetype)) > 0),
                        vpin_regime TEXT NOT NULL CHECK (length(trim(vpin_regime)) > 0),
                        holding_duration_mins REAL NOT NULL CHECK (holding_duration_mins >= 0.0),
                        exit_reason TEXT NOT NULL,
                        win_loss TEXT NOT NULL CHECK (win_loss IN ('WIN', 'LOSS', 'BREAKEVEN')),
                        narrative TEXT,
                        provenance TEXT NOT NULL DEFAULT 'ALERT_FORWARD_PATH' CHECK (length(trim(provenance)) > 0),
                        order_id TEXT,
                        reconciled_digest TEXT,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                existing_cols = {
                    row[1] for row in conn.execute("PRAGMA table_info(trade_episodes)").fetchall()
                }
                if "provenance" not in existing_cols:
                    conn.execute(
                        "ALTER TABLE trade_episodes ADD COLUMN provenance TEXT NOT NULL DEFAULT 'ALERT_FORWARD_PATH'"
                    )
                if "order_id" not in existing_cols:
                    conn.execute("ALTER TABLE trade_episodes ADD COLUMN order_id TEXT")
                if "reconciled_digest" not in existing_cols:
                    conn.execute("ALTER TABLE trade_episodes ADD COLUMN reconciled_digest TEXT")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_episodes_sym ON trade_episodes(symbol)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_episodes_regime ON trade_episodes(vix_regime, day_archetype)"
                )
                conn.commit()
        except Exception as e:
            logger.error(f"[EpisodicMemory] DB init error: {e}", exc_info=True)
        finally:
            conn.close()

    def record_episode(self, ep: TradeEpisode) -> bool:
        """Stores a validated trade episode into the memory bank (fails closed on corrupt inputs)."""
        sym = str(ep.symbol or "").upper().strip()
        prov = str(ep.provenance or "").strip()
        if not str(ep.episode_id or "").strip() or not sym or not prov:
            logger.error(
                "[EpisodicMemory] Rejected episode with missing id/symbol/provenance: %r",
                ep.episode_id,
            )
            return False
        if prov == "CORRUPTED_TRAILED_SL":
            logger.error(
                "[EpisodicMemory] Rejected CORRUPTED_TRAILED_SL episode %s from live store",
                ep.episode_id,
            )
            return False
        numeric_fields = (
            ep.entry_price,
            ep.exit_price,
            ep.stop_loss,
            ep.target_1,
            ep.pnl_pts,
            ep.pnl_pct,
            ep.r_multiple,
            ep.mfe_r,
            ep.mae_r,
            ep.execution_efficiency,
            ep.holding_duration_mins,
        )
        if not all(np.isfinite(float(v)) for v in numeric_fields):
            logger.error("[EpisodicMemory] Rejected non-finite numeric fields on %s", ep.episode_id)
            return False
        if float(ep.entry_price) <= 0 or float(ep.exit_price) <= 0 or float(ep.stop_loss) <= 0:
            logger.error(
                "[EpisodicMemory] Rejected non-positive price/stop on %s (entry=%s exit=%s sl=%s)",
                ep.episode_id,
                ep.entry_price,
                ep.exit_price,
                ep.stop_loss,
            )
            return False
        if abs(float(ep.entry_price) - float(ep.stop_loss)) <= 1e-9:
            logger.error(
                "[EpisodicMemory] Rejected zero-risk episode %s (entry == stop_loss)",
                ep.episode_id,
            )
            return False
        if abs(float(ep.r_multiple)) > 10.0:
            logger.error(
                "[EpisodicMemory] Rejected out-of-bounds r_multiple=%s on %s",
                ep.r_multiple,
                ep.episode_id,
            )
            return False
        if float(ep.mfe_r) < 0 or float(ep.mae_r) < 0 or float(ep.holding_duration_mins) < 0:
            logger.error(
                "[EpisodicMemory] Rejected negative excursion/duration on %s", ep.episode_id
            )
            return False
        vix_reg = normalize_vix_regime_label(ep.vix_regime)
        day_arch = str(ep.day_archetype or "").upper().strip()
        vpin_reg = str(ep.vpin_regime or "").upper().strip()
        # Capture genuine same-day live VIX & cached unified regime only (never apply today's regime to a past session!)
        is_today_session = str(ep.session_date or "")[:10] == datetime.now(IST).strftime("%Y-%m-%d")
        if is_today_session and vix_reg == "UNAVAILABLE":
            try:
                from analysis.regime_governor import _fresh_live_vix
                from config.quant_policy import classify_vix_regime

                vix_val = _fresh_live_vix()
                if vix_val is not None and float(vix_val) > 0:
                    vix_reg = classify_vix_regime(float(vix_val))
            except Exception as exc_vx:
                logger.debug("[EpisodicMemory] Fresh live VIX regime unavailable: %s", exc_vx)
        if is_today_session and (not day_arch or day_arch == "UNAVAILABLE"):
            try:
                from engine.unified_regime_state import get_cached_unified_regime

                snap = get_cached_unified_regime(sym)
                if snap is not None and str(getattr(snap, "state", "") or "").upper() not in (
                    "",
                    "UNAVAILABLE",
                ):
                    day_arch = str(snap.state).upper().strip()
            except Exception as exc_ur:
                logger.debug(
                    "[EpisodicMemory] Cached unified regime unavailable for %s: %s", sym, exc_ur
                )
        vix_reg = vix_reg or "UNAVAILABLE"
        day_arch = day_arch or "UNAVAILABLE"
        vpin_reg = vpin_reg or "UNAVAILABLE"
        win_loss = str(ep.win_loss or "").upper().strip()
        if win_loss not in ("WIN", "LOSS", "BREAKEVEN"):
            logger.error(
                "[EpisodicMemory] Rejected invalid win_loss=%r on %s", win_loss, ep.episode_id
            )
            return False

        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO trade_episodes (
                        episode_id, session_date, symbol, direction, entry_price, exit_price,
                        stop_loss, target_1, pnl_pts, pnl_pct, r_multiple, mfe_r, mae_r,
                        execution_efficiency, vix_regime, day_archetype, vpin_regime,
                        holding_duration_mins, exit_reason, win_loss, narrative,
                        provenance, order_id, reconciled_digest, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(episode_id) DO UPDATE SET
                        session_date = excluded.session_date,
                        symbol = excluded.symbol,
                        direction = excluded.direction,
                        entry_price = excluded.entry_price,
                        exit_price = excluded.exit_price,
                        stop_loss = excluded.stop_loss,
                        target_1 = excluded.target_1,
                        pnl_pts = excluded.pnl_pts,
                        pnl_pct = excluded.pnl_pct,
                        r_multiple = excluded.r_multiple,
                        mfe_r = excluded.mfe_r,
                        mae_r = excluded.mae_r,
                        execution_efficiency = excluded.execution_efficiency,
                        vix_regime = excluded.vix_regime,
                        day_archetype = excluded.day_archetype,
                        vpin_regime = excluded.vpin_regime,
                        holding_duration_mins = excluded.holding_duration_mins,
                        exit_reason = excluded.exit_reason,
                        win_loss = excluded.win_loss,
                        narrative = excluded.narrative,
                        provenance = excluded.provenance,
                        order_id = excluded.order_id,
                        reconciled_digest = excluded.reconciled_digest,
                        created_at = excluded.created_at
                    """,
                    (
                        ep.episode_id,
                        ep.session_date,
                        sym,
                        ep.direction.upper(),
                        ep.entry_price,
                        ep.exit_price,
                        ep.stop_loss,
                        ep.target_1,
                        ep.pnl_pts,
                        ep.pnl_pct,
                        ep.r_multiple,
                        ep.mfe_r,
                        ep.mae_r,
                        ep.execution_efficiency,
                        vix_reg,
                        day_arch,
                        vpin_reg,
                        ep.holding_duration_mins,
                        ep.exit_reason,
                        win_loss,
                        ep.narrative,
                        prov,
                        ep.order_id,
                        ep.reconciled_digest,
                        ep.created_at,
                    ),
                )
                conn.commit()
            return True
        except Exception as e:
            logger.error(
                f"[EpisodicMemory] Failed recording episode {ep.episode_id}: {e}", exc_info=True
            )
            return False
        finally:
            conn.close()

    def query_analogous_episodes(
        self,
        symbol: str,
        direction: str,
        vix_regime: str = "UNAVAILABLE",
        day_archetype: str = "UNAVAILABLE",
        vpin_regime: str = "UNAVAILABLE",
        top_k: int = 5,
        *,
        verified_only: bool = True,
        min_similarity_score: float = 35.0,
    ) -> AnalogyQueryResult:
        """
        Retrieves top K most analogous historical setups and computes statistical expectations.
        """
        clean_sym = symbol.upper().replace("NSE:", "").replace(".NS", "").strip()
        norm_dir = "LONG" if direction.upper() in ("LONG", "BULLISH", "BUY", "CE") else "SHORT"
        _index_group = frozenset(
            {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"}
        )

        conn = self._connect()
        try:
            if verified_only:
                rows = conn.execute(
                    "SELECT * FROM trade_episodes WHERE provenance = 'VERIFIED_BROKER_FILL' "
                    "AND order_id IS NOT NULL ORDER BY rowid DESC LIMIT 2000"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM trade_episodes "
                    "WHERE provenance != 'CORRUPTED_TRAILED_SL' "
                    "ORDER BY rowid DESC LIMIT 2000"
                ).fetchall()
        except Exception as e:
            logger.warning(f"[EpisodicMemory] Query failed: {e}")
            rows = []
        finally:
            conn.close()

        if not rows:
            return AnalogyQueryResult(
                symbol=clean_sym,
                direction=norm_dir,
                sample_size=0,
                win_rate_pct=0.0,
                avg_mfe_r=0.0,
                avg_mae_r=0.0,
                avg_eer=0.0,
                analogous_episodes=[],
                confidence_calibration="INSUFFICIENT_HISTORY",
                heuristic_recommendation="No prior trade episodes recorded under this regime.",
            )

        scored: list[tuple[float, dict[str, Any]]] = []
        for r in rows:
            d = dict(r)
            score = 0.0

            # 1. Exact symbol match (35 pts) or canonical index peer group (25 pts)
            if d.get("symbol") == clean_sym:
                score += 35.0
            elif clean_sym in _index_group and d.get("symbol") in _index_group:
                score += 25.0

            # 2. Direction match (20 pts)
            ep_dir = (
                "LONG"
                if str(d.get("direction", "")).upper() in ("LONG", "BULLISH", "BUY", "CE")
                else "SHORT"
            )
            if ep_dir == norm_dir:
                score += 20.0

            # 3. Day archetype match (20 pts; unknown UNAVAILABLE never counts as a match)
            if day_archetype not in ("", "UNAVAILABLE") and d.get("day_archetype") == day_archetype:
                score += 20.0

            # 4. VIX regime match (15 pts; canonical alias normalization across historical rows)
            q_vix_norm = normalize_vix_regime_label(vix_regime)
            if (
                q_vix_norm != "UNAVAILABLE"
                and normalize_vix_regime_label(d.get("vix_regime")) == q_vix_norm
            ):
                score += 15.0

            # 5. VPIN toxicity match (10 pts; unknown UNAVAILABLE never counts as a match)
            if vpin_regime not in ("", "UNAVAILABLE") and d.get("vpin_regime") == vpin_regime:
                score += 10.0

            if score >= min_similarity_score:
                scored.append((score, d))

        scored.sort(key=lambda x: x[0], reverse=True)
        top_matches = [ep for _, ep in scored[:top_k]]

        wins = sum(1 for ep in top_matches if ep.get("win_loss") == "WIN")
        win_rate = (wins / len(top_matches)) * 100.0 if top_matches else 0.0
        avg_mfe = (
            float(np.mean([ep.get("mfe_r", 0.0) for ep in top_matches])) if top_matches else 0.0
        )
        avg_mae = (
            float(np.mean([ep.get("mae_r", 0.0) for ep in top_matches])) if top_matches else 0.0
        )
        avg_eer = (
            float(np.mean([ep.get("execution_efficiency", 0.0) for ep in top_matches]))
            if top_matches
            else 0.0
        )

        if avg_mae >= 0.70:
            calibration = "HIGH_MAE_DRAWDOWN_PRONE"
            heuristic = (
                f"Historical Analogy Warning: In analogous setups under {day_archetype} / {vix_regime}, "
                f"trades suffered high adverse excursion (avg MAE {avg_mae:.1f}R). Strongly favor limit pullback entry over market chase."
            )
        elif len(top_matches) >= 5 and win_rate >= 75.0 and avg_mfe >= 2.0:
            calibration = "HIGH_CONFIDENCE_SETUP"
            heuristic = (
                f"High-Conviction Historical Analogy: {win_rate:.0f}% win rate across {len(top_matches)} similar episodes "
                f"(avg peak MFE +{avg_mfe:.1f}R). Follow runner scaling plan."
            )
        else:
            calibration = "CHOPPY_REGIME_CAUTION"
            heuristic = (
                f"Balanced Analogy: Win rate {win_rate:.0f}%, avg MFE +{avg_mfe:.1f}R, avg MAE {avg_mae:.1f}R. "
                f"Strict adherence to 1.8R breakeven lock is mandatory."
            )

        return AnalogyQueryResult(
            symbol=clean_sym,
            direction=norm_dir,
            sample_size=len(top_matches),
            win_rate_pct=round(win_rate, 1),
            avg_mfe_r=round(avg_mfe, 2),
            avg_mae_r=round(avg_mae, 2),
            avg_eer=round(avg_eer, 3),
            analogous_episodes=top_matches,
            confidence_calibration=calibration,
            heuristic_recommendation=heuristic,
        )


_global_memory_store: Optional[EpisodicTradeMemoryStore] = None


def get_episodic_memory_store() -> EpisodicTradeMemoryStore:
    """Returns singleton instance of EpisodicTradeMemoryStore."""
    global _global_memory_store
    if _global_memory_store is None:
        _global_memory_store = EpisodicTradeMemoryStore()
    return _global_memory_store
