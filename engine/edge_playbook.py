"""
engine/edge_playbook.py
───────────────────────
Empirical Trader Edge Playbook & Profitability Governance Cockpit.

Computes a strictly data-grounded, zero-fabrication operational playbook directly
from live/persisted workspace sources:
  1. Purged walk-forward tournament report (`calibration/tournament_report.json`).
  2. Live calibrated detector ledger (`detector_performance.json`).
  3. Resolved outcome & episode history (`alerts.db`: `pattern_outcomes`, `trade_episodes`).
  4. Real simulated/live execution cost telemetry (`oms.db`: `execution_tco_logs`).

Surfaces:
  - Tier 1 (`CORE_EDGE`): positive walk-forward or calibrated live expectancy (1.0x half-Kelly).
  - Tier 2 (`PROBATION`): marginal/noisy expectancy (0.50x size, prime windows, spread preferred).
  - Tier 3 (`SHADOW_QUARANTINE`): proven negative-EV detectors (0x capital, research only).
  - Anti-Reverse-Payoff flags (high win rate >= 55% paired with avg win < 0.7x avg loss or PF < 1.2).
  - Intraday session window expectancy map (highlighting the 11:30–13:15 IST MIDDAY_CHOP_SHIELD).
  - Penny-option slippage tax audit (< ₹25 directional option fills inflating bps drag).
  - Concrete PAPER -> LIVE readiness blockers.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import zlib
from collections import defaultdict
from datetime import datetime
from typing import Any, Optional

from config.constants import IST
from config.paths import app_data_path
from config.quant_policy import MIDDAY_LULL_END_HHMM, MIDDAY_LULL_START_HHMM
from market.single_flight_cache import BoundedTTLCache

logger = logging.getLogger("engine.edge_playbook")

MIN_DIRECTIONAL_OPTION_PREMIUM: float = 25.0
REVERSE_PAYOFF_WR_PCT: float = 55.0
REVERSE_PAYOFF_RATIO_MIN: float = 0.70
SHADOW_TCO_PARITY_TARGET: int = 30

_PLAYBOOK_CACHE = BoundedTTLCache(max_size=4, ttl_seconds=30.0)
_BADGE_CACHE = BoundedTTLCache(max_size=4, ttl_seconds=30.0)


def invalidate_edge_playbook_cache() -> None:
    """Clear cached playbook and detector badge lookups."""
    _PLAYBOOK_CACHE.clear()
    _BADGE_CACHE.clear()


def reset_all() -> None:
    """Reset module-level caches (test/shutdown isolation per AGENTS.md)."""
    invalidate_edge_playbook_cache()


def _compute_stats(vals: list[float]) -> dict[str, Any]:
    """Compute exact win/loss/PF/expectancy stats from finite R-multiples."""
    clean = [float(v) for v in vals if v is not None and abs(float(v)) <= 10.0]
    if not clean:
        return {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate_pct": None,
            "avg_win_r": None,
            "avg_loss_r": None,
            "payoff_ratio": None,
            "profit_factor": None,
            "net_r": 0.0,
            "expectancy_r": None,
        }
    wins = [x for x in clean if x > 0.05]
    losses = [x for x in clean if x < -0.05]
    gw = sum(wins)
    gl = abs(sum(losses))
    avg_w = (gw / len(wins)) if wins else 0.0
    avg_l = (gl / len(losses)) if losses else 0.0
    denom_wl = len(wins) + len(losses)
    wr = round(100.0 * len(wins) / denom_wl, 1) if denom_wl > 0 else 0.0
    pf = round(gw / gl, 2) if gl > 0 else (None if gw <= 0 else 99.9)
    payoff = round(avg_w / avg_l, 2) if avg_l > 0 else None
    return {
        "trades": len(clean),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": wr,
        "avg_win_r": round(avg_w, 2),
        "avg_loss_r": round(-avg_l, 2),
        "payoff_ratio": payoff,
        "profit_factor": pf,
        "net_r": round(sum(clean), 2),
        "expectancy_r": round(sum(clean) / len(clean), 3),
    }


def _load_tournament_tiers() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    path = app_data_path("calibration/tournament_report.json")
    if not path.exists():
        return [], {"status": "UNAVAILABLE", "path": str(path)}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        dets = raw.get("detectors") or {}
        entries: list[dict[str, Any]] = []
        for name, v in sorted(
            dets.items(),
            key=lambda kv: float((kv[1] or {}).get("net_expectancy_r") or -99.0),
            reverse=True,
        ):
            if not isinstance(v, dict):
                continue
            gov = str(v.get("governance") or "UNCALIBRATED").upper()
            exp_r = v.get("net_expectancy_r")
            dsr_prob = v.get("dsr_probability")
            dsr_z = v.get("deflated_sharpe_z")
            n_trades = int(v.get("trades") or 0)
            has_pos_dsr = (
                (isinstance(dsr_prob, (int, float)) and float(dsr_prob) >= 0.95)
                if dsr_prob is not None
                else (isinstance(dsr_z, (int, float)) and float(dsr_z) >= 0.0)
            )
            has_severe_neg_dsr = (
                isinstance(dsr_prob, (int, float)) and float(dsr_prob) < 0.05
            ) or (isinstance(dsr_z, (int, float)) and float(dsr_z) <= -2.5)
            has_severe_neg_ev = (
                n_trades >= 100 and isinstance(exp_r, (int, float)) and float(exp_r) <= -0.07
            )
            if gov == "SHADOW_QUARANTINE" or has_severe_neg_ev or has_severe_neg_dsr:
                tier = "SHADOW_QUARANTINE"
                gov_eff = "SHADOW_QUARANTINE"
            elif gov == "ACTIVE" or (
                isinstance(exp_r, (int, float)) and float(exp_r) > 0.0 and has_pos_dsr
            ):
                tier = "CORE_EDGE"
                gov_eff = gov
            else:
                tier = "PROBATION"
                gov_eff = gov
            size_mult = (
                1.0
                if tier == "CORE_EDGE"
                else (
                    0.0
                    if tier == "SHADOW_QUARANTINE"
                    else round(float(v.get("bandit_weight") or 0.4), 2)
                )
            )
            entries.append(
                {
                    "detector": name,
                    "tier": tier,
                    "governance": gov_eff,
                    "size_multiplier": size_mult,
                    "oos_trades": n_trades,
                    "oos_win_rate_pct": v.get("win_rate_pct"),
                    "oos_expectancy_r": exp_r,
                    "dsr_probability": dsr_prob,
                    "deflated_sharpe_z": dsr_z,
                    "recommended_structure": v.get("best_profile") or "OPTIONS_ATM_EQUIVALENT",
                }
            )
        meta = {
            "status": "AVAILABLE",
            "provenance": raw.get("provenance"),
            "generated_at": raw.get("generated_at"),
            "delay_bars": raw.get("delay_bars"),
            "slippage_bps": raw.get("slippage_bps"),
            "symbols_count": len(raw.get("symbols_evaluated") or []),
            "hansen_spa": raw.get("hansen_spa"),
        }
        return entries, meta
    except Exception as exc:
        logger.warning("[EdgePlaybook] Failed to load tournament report: %s", exc)
        return [], {"status": "ERROR", "error": str(exc)}


def _load_live_detector_audit() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    path = app_data_path("detector_performance.json")
    if not path.exists():
        return [], []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        rows: list[dict[str, Any]] = []
        reverse_payoff_flags: list[dict[str, Any]] = []
        for det, items in sorted(raw.items()):
            if det.startswith("__") or not isinstance(items, list):
                continue
            vals = [
                float(x.get("realized_r"))
                for x in items
                if isinstance(x, dict)
                and x.get("realized_r") is not None
                and x.get("provenance") not in ("LEGACY_UNVERIFIED", None)
            ]
            st = _compute_stats(vals)
            row = {"detector": det, **st}
            rows.append(row)
            wr = st["win_rate_pct"]
            pr = st["payoff_ratio"]
            pf = st["profit_factor"]
            if (
                st["trades"] >= 3
                and wr is not None
                and wr >= REVERSE_PAYOFF_WR_PCT
                and (
                    (pr is not None and pr < REVERSE_PAYOFF_RATIO_MIN)
                    or (pf is not None and pf < 1.2)
                )
            ):
                reverse_payoff_flags.append(
                    {
                        "detector": det,
                        "win_rate_pct": wr,
                        "avg_win_r": st["avg_win_r"],
                        "avg_loss_r": st["avg_loss_r"],
                        "payoff_ratio": pr,
                        "profit_factor": pf,
                        "diagnosis": (
                            f"High win rate ({wr:.1f}%) eroded by tiny wins "
                            f"({st['avg_win_r']:+.2f}R) vs larger losses ({st['avg_loss_r']:+.2f}R). "
                            "Enforce wider T1/floor locking and stop taking sub-0.5R scratches."
                        ),
                    }
                )
        rows.sort(key=lambda r: float(r.get("net_r") or 0.0), reverse=True)
        return rows, reverse_payoff_flags
    except Exception as exc:
        logger.warning("[EdgePlaybook] Failed to load detector_performance.json: %s", exc)
        return [], []


def _load_db_window_and_episode_audit() -> dict[str, Any]:
    db_path = app_data_path("alerts.db")
    if not db_path.exists():
        return {"status": "UNAVAILABLE"}
    try:
        from engine.db_pool import open_sqlite_connection

        conn = open_sqlite_connection(db_path, timeout_sec=3.0)
        conn.row_factory = sqlite3.Row
        try:
            # 1. Clean (non-legacy) pattern_outcomes stats
            po_rows = conn.execute(
                """
                SELECT alert_id, archetype, outcome, realized_rr
                FROM pattern_outcomes
                WHERE provenance != 'LEGACY_UNVERIFIED' AND realized_rr IS NOT NULL
                """
            ).fetchall()
            prio = {
                "WIN_TARGET": 5,
                "WIN_T1": 4,
                "PROFIT_TARGET": 4,
                "WIN_TRAILING_STOP": 4,
                "STOPPED_OUT": 3,
                "INVALIDATED": 2,
                "SESSION_CLOSE": 1,
                "UNFULFILLED_EOD": 0,
            }
            best_po: dict[str, tuple[int, str, float]] = {}
            for r in po_rows:
                rr = float(r["realized_rr"])
                if abs(rr) > 10.0:
                    continue
                aid = str(r["alert_id"])
                p = prio.get(str(r["outcome"]), 0)
                if aid not in best_po or p > best_po[aid][0]:
                    best_po[aid] = (p, str(r["archetype"] or "UNKNOWN"), rr)

            # 2. Time-of-day expectancy from live alerts table joined to resolved outcomes
            alert_ts: dict[str, str] = {}
            for ar in conn.execute("SELECT alert_id, payload_json, payload_z FROM alerts"):
                try:
                    d = (
                        json.loads(zlib.decompress(ar["payload_z"]).decode("utf-8"))
                        if ar["payload_z"]
                        else json.loads(ar["payload_json"])
                    )
                    ts = str(d.get("triggered_at") or d.get("created_at") or "")
                    if ts:
                        alert_ts[str(ar["alert_id"])] = ts
                except Exception:
                    continue

            tod_buckets: dict[str, list[float]] = defaultdict(list)
            for aid, (_, _, rr) in best_po.items():
                ts = alert_ts.get(aid, "")
                if len(ts) >= 16 and ts[11:13].isdigit():
                    hhmm = ts[11:16]
                    if hhmm < "09:45":
                        b = "09:15-09:45"
                    elif hhmm < "10:30":
                        b = "09:45-10:30"
                    elif hhmm < "11:30":
                        b = "10:30-11:30"
                    elif hhmm < "12:30":
                        b = "11:30-12:30"
                    elif hhmm < "13:15":
                        b = "12:30-13:15"
                    elif hhmm < "14:30":
                        b = "13:15-14:30"
                    else:
                        b = "14:30-15:45"
                    tod_buckets[b].append(rr)

            # 3. Clean directional episode stats & slot breakdown
            eps = conn.execute(
                """
                SELECT episode_id, symbol, direction, r_multiple, mfe_r, exit_reason, session_date
                FROM trade_episodes
                WHERE provenance != 'CORRUPTED_TRAILED_SL'
                  AND direction != 'NEUTRAL'
                  AND abs(r_multiple) <= 10.0
                """
            ).fetchall()
            slot_buckets: dict[str, list[float]] = defaultdict(list)
            monthly: dict[str, list[float]] = defaultdict(list)
            stopped_mfe_zero = 0
            stopped_total = 0
            for e in eps:
                rr = float(e["r_multiple"] or 0.0)
                monthly[str(e["session_date"])[:7]].append(rr)
                aid = str(e["episode_id"])
                for sl in ("-0915-", "-1130-", "-1315-"):
                    if sl in aid:
                        slot_buckets[sl.strip("-")].append(rr)
                        break
                if str(e["exit_reason"]) == "STOPPED_OUT":
                    stopped_total += 1
                    if float(e["mfe_r"] or 0.0) <= 0.01:
                        stopped_mfe_zero += 1

            # 4. Worst live-history bleeding archetypes (non-legacy)
            by_arch: dict[str, list[float]] = defaultdict(list)
            for _, (_, arch, rr) in best_po.items():
                by_arch[arch].append(rr)
            bleeders = []
            for arch, vals in by_arch.items():
                st = _compute_stats(vals)
                if (
                    st["trades"] >= 15
                    and st["expectancy_r"] is not None
                    and st["expectancy_r"] < -0.15
                ):
                    bleeders.append({"archetype": arch, **st})
            bleeders.sort(key=lambda x: float(x["net_r"]))

            return {
                "status": "AVAILABLE",
                "clean_outcomes_overall": _compute_stats([x[2] for x in best_po.values()]),
                "directional_episodes_overall": _compute_stats(
                    [float(e["r_multiple"] or 0.0) for e in eps]
                ),
                "monthly_episodes": {k: _compute_stats(v) for k, v in sorted(monthly.items())},
                "slot_expectancy": {k: _compute_stats(v) for k, v in sorted(slot_buckets.items())},
                "recent_tod_windows": {
                    k: _compute_stats(v) for k, v in sorted(tod_buckets.items())
                },
                "midday_shield_window": f"{MIDDAY_LULL_START_HHMM // 100:02d}:{MIDDAY_LULL_START_HHMM % 100:02d}-{MIDDAY_LULL_END_HHMM // 100:02d}:{MIDDAY_LULL_END_HHMM % 100:02d} IST",
                "bleeding_archetypes": bleeders[:6],
                "mfe_blindspot_pct": round(100.0 * stopped_mfe_zero / max(1, stopped_total), 1),
            }
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("[EdgePlaybook] DB audit failed: %s", exc)
        return {"status": "ERROR", "error": str(exc)}


def _load_tco_slippage_audit() -> dict[str, Any]:
    oms_path = app_data_path("oms.db")
    if not oms_path.exists():
        return {"status": "UNAVAILABLE"}
    try:
        # Reuse the exact graduation_gate SSOT for the live GG4 cohort count
        cohort_gg4 = 0
        cohort_avg_slip = None
        cohort_avg_tco = None
        tco_breakdown: dict[str, Any] = {}
        try:
            from storage.state_db import get_execution_tco_breakdown, summarize_execution_tco

            tco_sum = summarize_execution_tco(
                sleeve_groups=("GG4_INDEX",),
                limit=max(100, SHADOW_TCO_PARITY_TARGET),
            )
            cohort_gg4 = int(tco_sum.get("trade_count", 0))
            cohort_avg_slip = tco_sum.get("avg_slippage_bps")
            cohort_avg_tco = tco_sum.get("avg_total_tco_bps")
            tco_breakdown = get_execution_tco_breakdown() or {}
        except Exception as exc_ssot:
            logger.debug("[EdgePlaybook] Cohort TCO SSOT fallback: %s", exc_ssot)

        from engine.db_pool import open_sqlite_connection

        conn = open_sqlite_connection(oms_path, timeout_sec=3.0)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """
                SELECT symbol, segment, side, fill_price, slippage_bps, total_tco_bps, mode, recorded_at
                FROM execution_tco_logs
                WHERE sleeve_group = 'GG4_INDEX' OR segment = 'OPTIONS'
                ORDER BY rowid DESC
                LIMIT 200
                """
            ).fetchall()
            if not rows:
                return {
                    "status": "EMPTY",
                    "cohort_shadow_trades_gg4": cohort_gg4,
                    "historical_tco_rows_gg4": 0,
                    "shadow_trades_gg4": cohort_gg4,
                    "shadow_parity_target": SHADOW_TCO_PARITY_TARGET,
                }
            slips = [float(r["slippage_bps"] or 0.0) for r in rows]
            tcos = [float(r["total_tco_bps"] or 0.0) for r in rows]
            penny = [
                r
                for r in rows
                if str(r["segment"] or "").upper() == "OPTIONS"
                and 0.0 < float(r["fill_price"] or 0.0) < MIN_DIRECTIONAL_OPTION_PREMIUM
            ]
            penny_slips = [float(r["slippage_bps"] or 0.0) for r in penny]
            liquid_slips = [
                float(r["slippage_bps"] or 0.0)
                for r in rows
                if float(r["fill_price"] or 0.0) >= MIN_DIRECTIONAL_OPTION_PREMIUM
            ]
            gg4_hist_cnt = int(
                conn.execute(
                    "SELECT count(*) FROM execution_tco_logs WHERE sleeve_group = 'GG4_INDEX'"
                ).fetchone()[0]
            )
            return {
                "status": "AVAILABLE",
                "cohort_shadow_trades_gg4": cohort_gg4,
                "cohort_avg_slippage_bps": cohort_avg_slip,
                "cohort_avg_total_tco_bps": cohort_avg_tco,
                "historical_tco_rows_gg4": gg4_hist_cnt,
                "shadow_trades_gg4": cohort_gg4,
                "shadow_parity_target": SHADOW_TCO_PARITY_TARGET,
                "gg4_replay_count": int(tco_breakdown.get("gg4_replay", 0)),
                "avg_slippage_bps": round(sum(slips) / len(slips), 2),
                "avg_total_tco_bps": round(sum(tcos) / len(tcos), 2),
                "penny_option_fills_count": len(penny),
                "penny_option_min_premium": MIN_DIRECTIONAL_OPTION_PREMIUM,
                "penny_option_avg_slippage_bps": (
                    round(sum(penny_slips) / len(penny_slips), 2) if penny_slips else 0.0
                ),
                "liquid_option_avg_slippage_bps": (
                    round(sum(liquid_slips) / len(liquid_slips), 2) if liquid_slips else None
                ),
            }
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("[EdgePlaybook] TCO audit failed: %s", exc)
        return {"status": "ERROR", "error": str(exc)}


def _build_badge_map() -> dict[str, dict[str, Any]]:
    cached = _BADGE_CACHE.get("badges")
    if isinstance(cached, dict):
        return cached
    entries, _ = _load_tournament_tiers()
    mapping = {
        str(e["detector"]).upper(): {
            "tier": e["tier"],
            "size_multiplier": e["size_multiplier"],
            "oos_expectancy_r": e["oos_expectancy_r"],
            "oos_trades": e["oos_trades"],
        }
        for e in entries
    }
    _BADGE_CACHE.set("badges", mapping)
    return mapping


def get_detector_playbook_badge(alert_type: str) -> dict[str, Any]:
    """Fast cached lookup returning the playbook tier & size multiplier via SSOT family aliases."""
    clean = str(alert_type or "").upper().strip()
    if not clean:
        return {"tier": "UNRATED", "size_multiplier": 1.0, "oos_expectancy_r": None}
    bmap = _build_badge_map()
    if clean in bmap:
        return dict(bmap[clean])
    try:
        from engine.detector_tournament import resolve_tournament_detector_family

        fam = str(resolve_tournament_detector_family(clean) or "").upper().strip()
        if fam and fam in bmap:
            return dict(bmap[fam])
    except Exception as exc_fam:
        logger.debug("[EdgePlaybook] Tournament family alias lookup skipped: %s", exc_fam)
    return {"tier": "UNRATED", "size_multiplier": 1.0, "oos_expectancy_r": None}


def build_edge_playbook(
    now: Optional[datetime] = None,
    *,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Build the complete empirical profitability playbook from live workspace stores."""
    if not force_refresh and now is None:
        cached = _PLAYBOOK_CACHE.get("playbook")
        if isinstance(cached, dict):
            return cached

    ts = now or datetime.now(IST)
    now_hhmm = ts.hour * 100 + ts.minute
    midday_active = MIDDAY_LULL_START_HHMM <= now_hhmm < MIDDAY_LULL_END_HHMM

    tiers, t_meta = _load_tournament_tiers()
    live_dets, rev_flags = _load_live_detector_audit()
    db_audit = _load_db_window_and_episode_audit()
    tco_audit = _load_tco_slippage_audit()

    core_edge = [x for x in tiers if x["tier"] == "CORE_EDGE"]
    probation = [x for x in tiers if x["tier"] == "PROBATION"]
    quarantined = [x for x in tiers if x["tier"] == "SHADOW_QUARANTINE"]

    blockers: list[str] = []
    gg4_n = int(tco_audit.get("cohort_shadow_trades_gg4") or 0)
    if gg4_n < SHADOW_TCO_PARITY_TARGET:
        blockers.append(
            f"Shadow TCO parity incomplete ({gg4_n}/{SHADOW_TCO_PARITY_TARGET} GG4_INDEX cohort trades)."
        )
    if int(tco_audit.get("penny_option_fills_count") or 0) > 0:
        blockers.append(
            f"Slippage polluted by {tco_audit['penny_option_fills_count']} option fills below "
            f"₹{MIN_DIRECTIONAL_OPTION_PREMIUM:.0f} (avg {tco_audit['penny_option_avg_slippage_bps']:.1f} bps)."
        )
    if rev_flags:
        names = ", ".join(f["detector"] for f in rev_flags)
        blockers.append(f"Reverse-payoff risk flagged on high-WR detector(s): {names}.")
    if (db_audit.get("directional_episodes_overall") or {}).get("profit_factor") is not None:
        pf = float(db_audit["directional_episodes_overall"]["profit_factor"])
        if pf < 1.15:
            blockers.append(
                f"Historical directional episode Profit Factor is {pf:.2f} (target >= 1.15 net of costs before LIVE sizing)."
            )
    blockers.append(
        "Live order execution requires owner-controlled LIVE_EXECUTION_QUALIFIED=1 and SEBI static IP."
    )

    rules = [
        "Focus live/paper risk on CORE_EDGE reversal and armed-level setups; treat SHADOW_QUARANTINE breakout chasers as research-only.",
        "Respect the 11:30–13:15 IST MIDDAY_CHOP_SHIELD: only take structural reversals or confirmed trend expansion (0.50x cap).",
        "Avoid single-leg directional long options priced under ₹25 to eliminate 20–150 bps tick-spread drag.",
        "Never accept sub-0.5R premature scratches when stops risk 1.0R; hold to T1 or locked ratchet floors (+0.45R/+0.85R/+1.4R).",
        "Require positive Profit Factor >= 1.15 net of statutory STT/slippage across >= 30 GG4 shadow trades before graduating to LIVE.",
    ]

    reconciled_fills_count = 0
    try:
        oms_path = app_data_path("oms.db")
        if oms_path.exists():
            from engine.db_pool import open_sqlite_connection

            with open_sqlite_connection(oms_path, timeout_sec=2.0) as _oc:
                row_fc = _oc.execute("SELECT COUNT(*) FROM execution_fills").fetchone()
                reconciled_fills_count = int(row_fc[0] or 0) if row_fc else 0
    except Exception as exc_oms:
        logger.debug("[EdgePlaybook] Reconciled fill count skipped: %s", exc_oms)

    ledger_reconciliation = {
        "reconciled_broker_fills": reconciled_fills_count,
        "paper_shadow_detector_trades": sum(int(x.get("trades") or 0) for x in live_dets),
        "paper_shadow_episode_trades": int(
            (db_audit.get("directional_episodes_overall") or {}).get("trades") or 0
        ),
        "paper_shadow_pattern_outcomes": int(
            (db_audit.get("clean_outcomes_overall") or {}).get("trades") or 0
        ),
        "kelly_edge_authorized": bool(reconciled_fills_count >= 30),
        "authoritative_source_rule": (
            "Only RECONCILED_BROKER_FILL rows from oms.db -> execution_fills authorize "
            "HEALTHY status or positive Kelly sizing; all other ledgers are PAPER_SHADOW_PATH."
        ),
    }

    result = {
        "as_of": ts.strftime("%Y-%m-%d %H:%M:%S IST"),
        "provenance": "EMPIRICAL_WORKSPACE_AUDIT",
        "midday_shield_active": midday_active,
        "midday_shield_window": (
            f"{MIDDAY_LULL_START_HHMM // 100:02d}:{MIDDAY_LULL_START_HHMM % 100:02d}-"
            f"{MIDDAY_LULL_END_HHMM // 100:02d}:{MIDDAY_LULL_END_HHMM % 100:02d} IST"
        ),
        "disclaimer": (
            "Descriptive analytics from observed paper/walk-forward data; "
            "not a guarantee of future live profitability."
        ),
        "tournament_meta": t_meta,
        "ledger_reconciliation": ledger_reconciliation,
        "tiers": {
            "CORE_EDGE": core_edge,
            "PROBATION": probation,
            "SHADOW_QUARANTINE": quarantined,
        },
        "live_detector_ledger": live_dets,
        "reverse_payoff_flags": rev_flags,
        "window_and_episode_audit": db_audit,
        "execution_tco_audit": tco_audit,
        "live_readiness_blockers": blockers,
        "operating_rules": rules,
    }
    if now is None:
        _PLAYBOOK_CACHE.set("playbook", result)
    return result
