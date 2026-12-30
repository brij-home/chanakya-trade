"""
engine/graduation_gate.py
────────────────────────
Phase 6 Institutional Shadow-to-Live Graduation Scorecard & Readiness Evaluator.

Aggregates hard deterministic proof across Phases 1–5 before an owner may manually
arm `LIVE_EXECUTION_QUALIFIED=1` or relax `ZERO_FUTURES_POLICY`:
  1. OMS & SQLite WAL Integrity (`ORDER_SCHEMA_VERSION >= 3`, 0 hanging UNKNOWN_FREEZE/SUBMITTING)
  2. Independent Broker Reconciliation (`reconciliation_logs` clean runs with 0 mismatches)
  3. Shadow / Paper TCO & Slippage Parity (`execution_tco_logs` IS & net TCO within bounds)
  4. Causal Alpha Out-of-Sample Meta-Model Validation (Brier beats baseline, calibrated >= 30 trades)
  5. SEBI Retail Algo Compliance (`-200` App ID, Static IPv4, 2FA freshness) & RED Telemetry

Strictly READ-ONLY and advisory: this module NEVER mutates `LIVE_EXECUTION_QUALIFIED`,
`ALLOW_LIVE_TRADING`, or `ZERO_FUTURES_POLICY`.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import logging
import math
import os
import sys
from types import SimpleNamespace
from typing import Any, Optional

logger = logging.getLogger("engine.graduation_gate")


@dataclass
class GraduationCheckItem:
    """Single deterministic check criterion on the Paper-to-Live scorecard."""

    check_id: str
    passed: bool
    required_for_live_options: bool
    required_for_futures: bool
    summary: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class GraduationScorecard:
    """Institutional Phase 6 Paper-to-Live Readiness Scorecard."""

    evaluated_at: str
    owner_live_flag_set: bool
    owner_allow_live_env: bool
    zero_futures_policy_active: bool
    can_unlock_live_options: bool
    can_unlock_futures: bool
    overall_qualified: bool
    blockers: list[str] = field(default_factory=list)
    checks: list[GraduationCheckItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "evaluated_at": self.evaluated_at,
            "owner_live_flag_set": self.owner_live_flag_set,
            "owner_allow_live_env": self.owner_allow_live_env,
            "zero_futures_policy_active": self.zero_futures_policy_active,
            "can_unlock_live_options": self.can_unlock_live_options,
            "can_unlock_futures": self.can_unlock_futures,
            "overall_qualified": self.overall_qualified,
            "blockers": list(self.blockers),
            "checks": [asdict(c) for c in self.checks],
        }


def evaluate_live_graduation_scorecard(
    *,
    account_id: Optional[str] = None,
    min_shadow_trades: int = 30,
    max_avg_slippage_bps: float = 25.0,
    max_avg_tco_bps: float = 45.0,
    min_clean_reconciliations: int = 1,
    meta_artifact: Optional[Any] = None,
    require_meta_calibration: bool = False,
    verify_live_sebi_preflight: bool = True,
) -> GraduationScorecard:
    """
    Evaluate all deterministic prerequisites for LIVE options and futures graduation.

    Returns a read-only `GraduationScorecard` without mutating any runtime mode flags.
    """
    checks: list[GraduationCheckItem] = []
    blockers: list[str] = []

    # 1. OMS Schema & Clean In-Flight Order Book
    oms_ok = False
    oms_details: dict[str, Any] = {}
    try:
        from engine.order_lifecycle import (
            ORDER_SCHEMA_VERSION,
            _get_db_path,
            _get_orders_db,
            _init_orders_db,
        )

        _init_orders_db()
        db_file = _get_db_path()
        is_consolidated = db_file.name == "oms.db"
        with _get_orders_db() as conn:
            if is_consolidated:
                from storage.consolidated_topology import get_component_schema_version

                ver = get_component_schema_version(
                    conn,
                    component="orders",
                    fallback_user_version=False,
                )
                schema_source = "component_migrations"
            else:
                ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
                schema_source = "user_version"
            if account_id:
                hang = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM orders_ledger WHERE account_id = ? AND status IN ('SUBMITTING', 'UNKNOWN_FREEZE', 'CARRIED_TO_CAS')",
                        (str(account_id).strip(),),
                    ).fetchone()[0]
                    or 0
                )
            else:
                hang = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM orders_ledger WHERE status IN ('SUBMITTING', 'UNKNOWN_FREEZE', 'CARRIED_TO_CAS')"
                    ).fetchone()[0]
                    or 0
                )
        oms_ok = ver >= 3 and ORDER_SCHEMA_VERSION >= 3 and hang == 0
        oms_details = {
            "db_schema_version": ver,
            "code_schema_version": ORDER_SCHEMA_VERSION,
            "schema_source": schema_source,
            "db_file": db_file.name,
            "hanging_inflight_orders": hang,
        }
        try:
            from config.paths import app_data_path as _adp

            if db_file.name != "oms.db" and _adp("oms.db").exists():
                oms_details["split_brain_warning"] = (
                    "Consolidated oms.db exists in DATA_ROOT while CHANAKYA_USE_CONSOLIDATED_DBS!=1; "
                    "reading legacy orders.db may hide real reconciliation/TCO counts."
                )
        except Exception as _exc_sb:
            logger.debug("[graduation_gate] Split-brain check skipped: %s", _exc_sb)
        if not oms_ok:
            blockers.append(f"OMS not clean: schema_v={ver}, hanging_inflight={hang}")
    except Exception as exc:
        oms_details = {"error": str(exc)}
        blockers.append(f"OMS verification failed: {exc}")

    checks.append(
        GraduationCheckItem(
            check_id="oms_schema_and_clean_inflight",
            passed=oms_ok,
            required_for_live_options=True,
            required_for_futures=True,
            summary="Orders SQLite WAL v3+ schema and zero unresolved inflight/frozen intents",
            details=oms_details,
        )
    )

    # 2. Independent Broker Reconciliation History
    recon_ok = False
    recon_details: dict[str, Any] = {}
    try:
        from storage.state_db import query_recent_reconciliation_logs

        logs = query_recent_reconciliation_logs(limit=20)
        if account_id:
            logs = [
                r
                for r in logs
                if str(r.get("broker_account_id") or "").strip() == str(account_id).strip()
            ]
        clean_runs = [
            r
            for r in logs
            if bool(r.get("is_reconciled")) and int(r.get("mismatches_count") or 0) == 0
        ]
        recon_ok = len(clean_runs) >= max(1, int(min_clean_reconciliations))
        recon_details = {
            "total_logs_inspected": len(logs),
            "clean_reconciliations": len(clean_runs),
            "required": max(1, int(min_clean_reconciliations)),
        }
        if not recon_ok:
            blockers.append(
                f"Need >= {max(1, int(min_clean_reconciliations))} clean broker reconciliation(s); found {len(clean_runs)}"
            )
    except Exception as exc:
        recon_details = {"error": str(exc)}
        blockers.append(f"Reconciliation history unavailable: {exc}")

    checks.append(
        GraduationCheckItem(
            check_id="independent_reconciliation_history",
            passed=recon_ok,
            required_for_live_options=True,
            required_for_futures=True,
            summary="Zero-mismatch independent broker vs local ledger reconciliation log",
            details=recon_details,
        )
    )

    # 3. Execution TCO & Slippage Parity
    tco_ok = False
    tco_details: dict[str, Any] = {}
    try:
        from config.discovery_policy import get_discovery_policy
        from config.runtime_profile import get_process_role
        from engine.compute_telemetry import read_fresh_compute_telemetry
        from engine.gg4_trace import get_gg4_trace_summary
        from engine.paper_shadow_executor import paper_shadow_executor
        from storage.state_db import get_execution_tco_breakdown, summarize_execution_tco

        acct_filter = account_id.strip() if account_id else None
        tco = summarize_execution_tco(
            account_id=acct_filter,
            sleeve_groups=("GG4_INDEX",),
            limit=max(100, int(min_shadow_trades)),
        )
        tco_breakdown = get_execution_tco_breakdown(account_id=acct_filter)
        shadow_stat = paper_shadow_executor.get_status_summary()
        focus_prof = get_discovery_policy().profile
        gg4_trace_summary = get_gg4_trace_summary()
        compute_shadow_telemetry_available = False
        compute_env_mismatch = False

        if get_process_role() == "control":
            comp_tel = read_fresh_compute_telemetry(max_age_sec=60.0)
            if isinstance(comp_tel, dict):
                comp_ps = comp_tel.get("paper_shadow")
                comp_prof = comp_tel.get("discovery_profile")
                comp_gg4 = comp_tel.get("gg4_trace_summary")
                if isinstance(comp_ps, dict):
                    compute_shadow_telemetry_available = True
                    compute_enabled = bool(comp_ps.get("enabled", False))
                    if compute_enabled != bool(shadow_stat.get("enabled", False)):
                        compute_env_mismatch = True
                    shadow_stat = dict(comp_ps)
                if isinstance(comp_prof, str) and comp_prof.strip():
                    if comp_prof.strip() != focus_prof:
                        compute_env_mismatch = True
                    focus_prof = comp_prof.strip()
                if isinstance(comp_gg4, dict):
                    gg4_trace_summary = dict(comp_gg4)

        n_trades = int(tco.get("trade_count", 0))
        avg_slip = float(tco.get("avg_slippage_bps", 0.0))
        avg_tco = float(tco.get("avg_total_tco_bps", 0.0))
        tco_ok = (
            n_trades >= int(min_shadow_trades)
            and avg_slip <= float(max_avg_slippage_bps)
            and avg_tco <= float(max_avg_tco_bps)
        )
        tco_details = {
            "trade_count": n_trades,
            "required_trades": int(min_shadow_trades),
            "avg_slippage_bps": avg_slip,
            "max_avg_slippage_bps": float(max_avg_slippage_bps),
            "avg_total_tco_bps": avg_tco,
            "max_avg_tco_bps": float(max_avg_tco_bps),
            "sleeve_scope": "GG4_INDEX",
            "auto_paper_shadow_enabled": bool(shadow_stat.get("enabled", False)),
            "allow_non_gg4_shadow": bool(shadow_stat.get("allow_non_gg4", False)),
            "open_shadow_positions": int(shadow_stat.get("open_positions_count", 0)),
            "focus_profile": focus_prof,
            "compute_shadow_telemetry_available": compute_shadow_telemetry_available,
            "compute_env_mismatch": compute_env_mismatch,
            "gg4_trace_summary": gg4_trace_summary,
            "replay_gg4_trade_count": int(tco_breakdown.get("gg4_replay", 0)),
            "legacy_non_gg4_trade_count": int(tco_breakdown.get("legacy_non_gg4", 0)),
            "non_gg4_paper_trade_count": int(tco_breakdown.get("non_gg4_live_paper", 0)),
            "gg4_replay_verified": int(tco_breakdown.get("gg4_replay", 0)) > 0,
            "cadence_note": (
                "GG4_INDEX live shadow counts S1/S3/S4 on 0DTE days (Tue NIFTY / Thu SENSEX) "
                "and S2 on DTE in {0,2,3,4} with VRP > 0; non-0DTE negative-VRP sessions stand down cleanly."
            ),
        }
        if compute_env_mismatch:
            blockers.append(
                "Control/Compute env mismatch detected (check compute worker AUTO_PAPER_SHADOW_EXECUTE / SESSION_FOCUS_MODE)"
            )
        if not tco_ok:
            blockers.append(
                f"Shadow TCO parity unmet: trades={n_trades}/{min_shadow_trades}, "
                f"slip={avg_slip:.1f}bps, tco={avg_tco:.1f}bps"
            )
    except Exception as exc:
        tco_details = {"error": str(exc)}
        blockers.append(f"Execution TCO verification failed: {exc}")

    checks.append(
        GraduationCheckItem(
            check_id="execution_tco_slippage_parity",
            passed=tco_ok,
            required_for_live_options=True,
            required_for_futures=True,
            summary="Verified shadow/paper Implementation Shortfall & Fyers Prime TCO bounds",
            details=tco_details,
        )
    )

    # 4. Out-of-Sample Meta-Model Gate (Required to unlock Index Futures; fail-closed when unevaluated)
    eff_meta = meta_artifact
    if eff_meta is None:
        try:
            alpha_mm = sys.modules.get("alpha.meta_model")
            if alpha_mm is not None:
                eff_meta = alpha_mm.load_persisted_meta_artifact()
            else:
                from config.paths import app_data_path

                calib_path = app_data_path("calibration", "alpha_oos_calibration.json")
                if calib_path.exists():
                    raw = json.loads(calib_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        eff_meta = SimpleNamespace(
                            status=str(raw.get("status", "UNCALIBRATED")).upper(),
                            beats_baseline=bool(raw.get("beats_baseline", False)),
                            oos_folds_evaluated=int(
                                raw.get("oos_folds_evaluated", raw.get("fold_count", 0))
                            ),
                            sample_count=int(raw.get("sample_count", 0)),
                            oos_brier_lgbm=raw.get("oos_brier_lgbm", raw.get("brier_score", 1.0)),
                            oos_brier_baseline=raw.get(
                                "oos_brier_baseline", raw.get("baseline_brier", 1.0)
                            ),
                            brier_skill_score_causal=raw.get("brier_skill_score_causal"),
                            expected_calibration_error=raw.get("expected_calibration_error"),
                            profit_factor_after_tco=raw.get("profit_factor_after_tco"),
                            max_drawdown_pct=raw.get("max_drawdown_pct"),
                            sharpe=raw.get("sharpe"),
                            promoted_sleeves=tuple(
                                str(s).upper() for s in (raw.get("promoted_sleeves") or [])
                            ),
                        )
        except Exception as exc_meta:
            logger.debug("[graduation_gate] Persisted meta artifact lookup skipped: %s", exc_meta)

    meta_ok = False
    meta_details: dict[str, Any] = {"evaluated": False, "reason": "NO_META_ARTIFACT_SUPPLIED"}
    if eff_meta is not None:
        st = str(getattr(eff_meta, "status", "UNCALIBRATED")).upper()
        beats = bool(getattr(eff_meta, "beats_baseline", False))
        folds = int(getattr(eff_meta, "oos_folds_evaluated", 0))
        samples = int(getattr(eff_meta, "sample_count", 0))
        brier = getattr(eff_meta, "oos_brier_lgbm", None)
        base_brier = getattr(eff_meta, "oos_brier_baseline", None)
        pf_tco = getattr(eff_meta, "profit_factor_after_tco", None)
        mdd_pct = getattr(eff_meta, "max_drawdown_pct", None)
        sharpe_val = getattr(eff_meta, "sharpe", None)
        bss_causal = getattr(eff_meta, "brier_skill_score_causal", None)
        ece_val = getattr(eff_meta, "expected_calibration_error", None)
        brier_val = float(brier) if isinstance(brier, (int, float)) else None
        base_brier_val = float(base_brier) if isinstance(base_brier, (int, float)) else None
        pf_val = float(pf_tco) if isinstance(pf_tco, (int, float)) else None
        bss_causal_val = float(bss_causal) if isinstance(bss_causal, (int, float)) else None
        ece_float = float(ece_val) if isinstance(ece_val, (int, float)) else None
        brier_ok = (
            brier_val is not None
            and base_brier_val is not None
            and math.isfinite(brier_val)
            and math.isfinite(base_brier_val)
            and brier_val <= base_brier_val
        )
        bss_ok = (
            bss_causal_val is not None and math.isfinite(bss_causal_val) and bss_causal_val >= 0.0
        )
        ece_ok = ece_float is not None and math.isfinite(ece_float) and 0.0 <= ece_float <= 0.05
        pf_ok = pf_val is not None and math.isfinite(pf_val) and pf_val >= 1.35
        meta_ok = (
            st == "CALIBRATED"
            and beats
            and samples >= 250
            and folds >= 4
            and brier_ok
            and bss_ok
            and ece_ok
            and pf_ok
        )
        meta_details = {
            "evaluated": True,
            "status": st,
            "beats_baseline": beats,
            "oos_folds_evaluated": folds,
            "fold_count": folds,
            "sample_count": samples,
            "brier_score": brier,
            "baseline_brier": base_brier,
            "brier_skill_score_causal": bss_causal_val,
            "required_bss_causal_min": 0.0,
            "expected_calibration_error": ece_float,
            "max_expected_calibration_error": 0.05,
            "profit_factor_after_tco": pf_tco,
            "required_profit_factor": 1.35,
            "max_drawdown_pct": mdd_pct,
            "sharpe": sharpe_val,
            "promoted_sleeves": list(getattr(eff_meta, "promoted_sleeves", ()) or ()),
        }
        if not meta_ok:
            blockers.append(
                f"Alpha meta-model not futures-qualified (status={st}, samples={samples}/250, "
                f"folds={folds}/4, brier={brier_val}, base_brier={base_brier_val}, "
                f"bss_causal={bss_causal_val}, ece={ece_float}, pf_tco={pf_val})"
            )
    elif require_meta_calibration:
        blockers.append("Alpha meta-model artifact missing while calibration required")

    checks.append(
        GraduationCheckItem(
            check_id="alpha_purged_oos_validation",
            passed=meta_ok,
            required_for_live_options=bool(require_meta_calibration),
            required_for_futures=True,
            summary=(
                "Purged OOS LightGBM meta-model: >=250 samples, >=4 folds, "
                "BSS_causal>=0.0 & <=baseline, ECE<=0.05, PF after TCO>=1.35"
            ),
            details=meta_details,
        )
    )

    # 5. SEBI Retail Algo Preflight & Observability Readiness
    sebi_ok = True
    sebi_details: dict[str, Any] = {}
    if verify_live_sebi_preflight:
        try:
            from brokers import session as _broker_session
            from market.compliance import run_sebi_live_preflight

            active_broker = None
            loaded_brokers = getattr(_broker_session, "_brokers", None) or {}
            cand = loaded_brokers.get("fyers")
            if cand is not None and getattr(cand, "_access_token", None):
                active_broker = cand
            res_list = run_sebi_live_preflight(trading_mode="EXECUTE", broker=active_broker)
            sebi_ok = all(bool(r.passed) for r in res_list)
            sebi_details = {
                "checks": [r.to_dict() for r in res_list],
            }
            if not sebi_ok:
                failed_names = [r.name for r in res_list if not r.passed]
                blockers.append(f"SEBI LIVE preflight failed: {', '.join(failed_names)}")
        except Exception as exc:
            sebi_ok = False
            sebi_details = {"error": str(exc)}
            blockers.append(f"SEBI preflight error: {exc}")

    checks.append(
        GraduationCheckItem(
            check_id="sebi_algo_static_ip_2fa_preflight",
            passed=sebi_ok,
            required_for_live_options=True,
            required_for_futures=True,
            summary="SEBI -200 Algo App ID, whitelisted Static IPv4 egress, and 06:30 IST 2FA session readiness",
            details=sebi_details,
        )
    )

    # 6. RED & Queue-Age Observability (fail-closed on NO_SAMPLES)
    obs_ok = False
    obs_details: dict[str, Any] = {"status": "UNAVAILABLE"}
    try:
        from engine.observability import get_registry

        obs = get_registry()
        red = obs.get_red_metrics_report(window_seconds=900.0)
        queues = dict(red.get("queues") or {})
        q_alerts = list(red.get("queue_age_alerts") or [])
        if not queues:
            obs_ok = False
            obs_details = {
                "status": "NO_SAMPLES",
                "queues_observed": 0,
                "queue_age_alerts": [],
                "red_status": red.get("overall_status"),
            }
            blockers.append("No observability queue-age samples recorded (status=NO_SAMPLES)")
        else:
            obs_ok = len(q_alerts) == 0
            obs_details = {
                "status": "OK" if obs_ok else "ALERT",
                "queues_observed": len(queues),
                "queue_names": sorted(queues.keys()),
                "queue_age_alerts": q_alerts,
                "red_status": red.get("overall_status"),
            }
            if not obs_ok:
                blockers.append(f"Observability queue-age alert active ({len(q_alerts)} queue(s))")
    except Exception as exc:
        obs_ok = False
        obs_details = {"status": "ERROR", "error": str(exc)}
        blockers.append(f"Observability check failed: {exc}")

    checks.append(
        GraduationCheckItem(
            check_id="observability_queue_age_clean",
            passed=obs_ok,
            required_for_live_options=True,
            required_for_futures=True,
            summary="Zero active RED queue-age saturation alerts",
            details=obs_details,
        )
    )

    # 7. Option-Chain Replay Archive Depth (informational honesty check; non-blocking until populated)
    oc_target_days = 60
    oc_ok = False
    oc_details: dict[str, Any] = {"status": "UNAVAILABLE", "target_days": oc_target_days}
    try:
        from pathlib import Path as _Path

        tw_dir = _Path(__file__).resolve().parent.parent / "data" / "warehouse"
        if not tw_dir.exists():
            oc_details = {
                "status": "EMPTY",
                "archived_days": 0,
                "target_days": oc_target_days,
                "latest_date": None,
                "reason": "data/warehouse directory missing",
            }
        else:
            oc_dates: list[str] = []
            latest_syms = 0
            for d_dir in sorted(tw_dir.glob("date=*")):
                d_str = d_dir.name.replace("date=", "").strip()
                oc_dir = d_dir / "option_chains"
                if len(d_str) == 8 and d_str.isdigit() and oc_dir.exists():
                    sym_dirs = [
                        p for p in oc_dir.iterdir() if p.is_dir() and any(p.glob("*.parquet"))
                    ]
                    if sym_dirs:
                        oc_dates.append(f"{d_str[:4]}-{d_str[4:6]}-{d_str[6:8]}")
                        latest_syms = len(sym_dirs)
            n_days = len(oc_dates)
            oc_ok = n_days >= oc_target_days
            oc_details = {
                "status": "SUFFICIENT" if oc_ok else ("ACCUMULATING" if n_days > 0 else "EMPTY"),
                "archived_days": n_days,
                "target_days": oc_target_days,
                "latest_date": oc_dates[-1] if oc_dates else None,
                "latest_symbols_archived": latest_syms,
                "note": (
                    "Historical bid/ask option-chain depth required before claiming "
                    "constant-tenor IV rank or executable options replay edge."
                ),
            }
    except Exception as exc:
        oc_details = {"status": "ERROR", "target_days": oc_target_days, "error": str(exc)}

    checks.append(
        GraduationCheckItem(
            check_id="option_chain_archive_depth",
            passed=oc_ok,
            required_for_live_options=False,
            required_for_futures=False,
            summary=f"Archived live option-chain replay depth ({oc_details.get('archived_days', 0)}/{oc_target_days} days; advisory)",
            details=oc_details,
        )
    )

    owner_live = os.environ.get("LIVE_EXECUTION_QUALIFIED", "").strip() == "1"
    allow_live = os.environ.get("ALLOW_LIVE_TRADING", "").strip() == "1"
    zero_fut = True
    try:
        from market.deployment_qualification import get_broker_venue_qualification_matrix

        mat = get_broker_venue_qualification_matrix()
        z_entry = mat.get("global_safety_gates", {}).get("zero_futures_domestic", {})
        zero_fut = not bool(z_entry.get("qualified", False))
    except Exception as exc:
        logger.debug("[graduation_gate] Zero-futures matrix lookup skipped: %s", exc)

    can_live_opts = all(c.passed for c in checks if c.required_for_live_options)
    can_fut = all(c.passed for c in checks if c.required_for_futures) and (
        eff_meta is not None and meta_ok
    )

    return GraduationScorecard(
        evaluated_at=datetime.now(timezone.utc).isoformat(),
        owner_live_flag_set=owner_live,
        owner_allow_live_env=allow_live,
        zero_futures_policy_active=zero_fut,
        can_unlock_live_options=can_live_opts,
        can_unlock_futures=can_fut,
        overall_qualified=(can_live_opts and owner_live and allow_live),
        blockers=blockers,
        checks=checks,
    )
