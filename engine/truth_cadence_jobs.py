"""engine/truth_cadence_jobs.py — Automated EOW Weekly Truth Digest & EOM Monthly Edge Audit.

Zero broker REST calls, zero LLM tokens, strictly local deterministic evidence:
  - EOW (``run_weekly_truth_digest``): summarizes option-chain archive depth, anytime-valid
    e-process monitor decay/edge alerts, PIT F&O archive coverage, LODR governance red flags,
    upcoming F&O transitions, and live-graduation blockers; persists JSON report and sends
    one plain-text Telegram digest (strictly skipped under pytest).
  - EOM (``run_monthly_edge_audit``): rebuilds the PIT F&O membership manifest from local
    ``udiff_fo`` Parquet archives and snapshots ``research.proven_edge_lab`` benchmarks
    (TSMOM + In-Play ORB ablation with PIT bias audit) into ``reports/monthly_edge_audit_<YYYY-MM>.json``.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional

from config.constants import IST
from config.env_flags import is_testing_env
from config.paths import app_data_path

logger = logging.getLogger("engine.truth_cadence_jobs")


def _reports_dir():
    d = app_data_path("reports")
    d.mkdir(parents=True, exist_ok=True)
    return d


def run_weekly_truth_digest(
    *,
    now_dt: Optional[datetime] = None,
    dispatch_telegram: bool = True,
) -> dict[str, Any]:
    """Generate EOW institutional truth digest (pure local state; zero broker REST/LLM)."""
    from engine.storage.atomic_json import atomic_write_json

    ref = now_dt or datetime.now(IST)
    ref = ref.replace(tzinfo=IST) if ref.tzinfo is None else ref.astimezone(IST)
    iso = ref.isocalendar()
    week_key = f"{iso.year}-W{iso.week:02d}"

    report: dict[str, Any] = {
        "report_type": "WEEKLY_TRUTH_DIGEST",
        "week": week_key,
        "generated_at_ist": ref.isoformat(),
    }

    # 1. Graduation Gate & Option-Chain Archive Depth (skip live SEBI egress check)
    try:
        from engine.graduation_gate import evaluate_live_graduation_scorecard

        card = evaluate_live_graduation_scorecard(verify_live_sebi_preflight=False)
        by_id = {c.check_id: c for c in card.checks}
        oc = by_id.get("option_chain_archive_depth")
        report["graduation"] = {
            "owner_live_flag_set": card.owner_live_flag_set,
            "can_unlock_live_options": card.can_unlock_live_options,
            "blocker_count": len(card.blockers),
            "option_chain_archive": oc.details if oc else {"status": "UNAVAILABLE"},
        }
    except Exception as exc:
        report["graduation"] = {"status": "ERROR", "error": str(exc)[:140]}

    # 2. Anytime-Valid E-Process Alpha-Decay Monitor
    try:
        from engine.e_process_monitor import get_e_process_monitor

        mon = get_e_process_monitor()
        snap = mon.get_summary() if hasattr(mon, "get_summary") else {"status": "AVAILABLE"}
        report["e_process_monitor"] = snap
    except Exception as exc:
        report["e_process_monitor"] = {"status": "UNAVAILABLE", "error": str(exc)[:120]}

    # 3. Point-in-Time F&O Archive & Scheduled Transitions
    try:
        from market.pit_universe import load_pit_membership_manifest
        from market.rule_schedule import get_scheduled_fno_universe_events

        man = load_pit_membership_manifest()
        report["pit_fno_archive"] = {
            "status": "OK" if man else "UNAVAILABLE",
            "range": f"{man.get('min_date')}..{man.get('max_date')}" if man else None,
            "symbols_count": man.get("symbols_count") if man else 0,
            "upcoming_events": get_scheduled_fno_universe_events(ref.date()),
        }
    except Exception as exc:
        report["pit_fno_archive"] = {"status": "ERROR", "error": str(exc)[:120]}

    # 4. Cached LODR Corporate-Governance Flags
    try:
        from engine.governance_rss_poller import get_governance_feed_summary

        report["lodr_governance"] = get_governance_feed_summary()
    except Exception as exc:
        report["lodr_governance"] = {"status": "UNAVAILABLE", "error": str(exc)[:120]}

    # 5. Reconciled Contract-Note / Broker-Fill Truth (kept strictly separate from forward-path alerts)
    try:
        report["reconciled_execution_truth"] = summarize_reconciled_execution_truth()
    except Exception as exc:
        report["reconciled_execution_truth"] = {"status": "UNAVAILABLE", "error": str(exc)[:120]}

    # 6. Forward-Path Episode Ablation Summary (strictly ALERT_FORWARD_PATH, zero broker-fill claims)
    try:
        from research.ablation_harness import load_observed_trade_episodes, run_causal_ablation

        eps = load_observed_trade_episodes()
        ab_rep = run_causal_ablation(
            eps,
            stage_order=("BASELINE", "VIX_VERIFIED", "VPIN_NON_TOXIC", "INDEX_ONLY"),
            min_obs=20,
        )
        report["forward_path_ablation"] = {
            "status": ab_rep.get("status"),
            "total_events": ab_rep.get("total_events", 0),
            "stages": [
                {
                    "stage": s.get("stage"),
                    "admitted_count": s.get("admitted_count"),
                    "avg_net_r": s.get("avg_net_r"),
                    "recommendation": s.get("recommendation"),
                }
                for s in (ab_rep.get("stages") or [])
            ],
            "provenance": "ALERT_FORWARD_PATH_ONLY",
        }
    except Exception as exc:
        report["forward_path_ablation"] = {"status": "UNAVAILABLE", "error": str(exc)[:120]}

    out_path = _reports_dir() / f"weekly_truth_digest_{week_key}.json"
    atomic_write_json(out_path, report, indent=2, fsync=False)

    tg_status = "SKIPPED"
    if dispatch_telegram and not is_testing_env():
        try:
            from bot.telegram_bot import dispatch_audited_system_push

            oc_d = (report.get("graduation") or {}).get("option_chain_archive") or {}
            gov = report.get("lodr_governance") or {}
            pit = report.get("pit_fno_archive") or {}
            msg = (
                f"ChanakyaTrade Weekly Truth Digest ({week_key})\n"
                f"- Option-Chain Replay Archive: {oc_d.get('archived_days', 0)}/{oc_d.get('target_days', 60)} days ({oc_d.get('status', 'N/A')})\n"
                f"- PIT F&O Archive: {pit.get('range') or 'NOT_BUILT'} ({pit.get('symbols_count', 0)} symbols)\n"
                f"- LODR Governance Flags: critical={gov.get('critical_count', 0)}, high={gov.get('high_count', 0)}\n"
                f"- Live Qualification Blockers: {(report.get('graduation') or {}).get('blocker_count', '?')} (flag_set={(report.get('graduation') or {}).get('owner_live_flag_set', False)})"
            )
            sent = dispatch_audited_system_push(msg, source="weekly_truth_digest", wait=True)
            tg_status = "SENT" if sent else "DEFERRED"
        except Exception as exc_tg:
            logger.debug("[TruthCadence] Weekly Telegram push skipped: %s", exc_tg)
            tg_status = "ERROR"

    report["report_path"] = str(out_path)
    report["telegram_status"] = tg_status
    report["status"] = "SUCCESS"
    return report


def run_monthly_edge_audit(*, now_dt: Optional[datetime] = None) -> dict[str, Any]:
    """Run EOM local-only PIT universe rebuild + causal strategy benchmark snapshot."""
    from engine.storage.atomic_json import atomic_write_json
    from market.pit_universe import (
        audit_backtest_universe_biases,
        build_pit_membership_from_udiff_fo,
    )
    from research.proven_edge_lab import (
        _load_5m_index_bars_from_lake,
        _load_daily_series_from_eod_db,
        run_orb_inplay_ablation,
        run_vol_targeted_tsmom,
    )

    ref = now_dt or datetime.now(IST)
    ref = ref.replace(tzinfo=IST) if ref.tzinfo is None else ref.astimezone(IST)
    month_key = ref.strftime("%Y-%m")

    pit_res = build_pit_membership_from_udiff_fo(persist=True)
    pit_summary = {
        "status": pit_res.get("status"),
        "min_date": pit_res.get("min_date"),
        "max_date": pit_res.get("max_date"),
        "symbols_count": pit_res.get("symbols_count"),
        "trading_dates_count": pit_res.get("trading_dates_count"),
    }

    universe = [
        "NIFTY 50",
        "NIFTY BANK",
        "RELIANCE",
        "HDFCBANK",
        "ICICIBANK",
        "INFY",
        "TCS",
        "SBIN",
        "AXISBANK",
        "LT",
        "BHARTIARTL",
        "BAJFINANCE",
        "KOTAKBANK",
        "ITC",
        "HINDUNILVR",
    ]
    daily = _load_daily_series_from_eod_db(universe, min_bars=300)
    stock_u = [s for s in universe if s not in ("NIFTY 50", "NIFTY BANK")]
    all_starts = [df.index.min().date() for df in daily.values() if len(df) > 0]
    all_ends = [df.index.max().date() for df in daily.values() if len(df) > 0]

    pit_audit = (
        audit_backtest_universe_biases(stock_u, start_date=min(all_starts), end_date=max(all_ends))
        if (all_starts and all_ends)
        else {"status": "NO_DATA"}
    )

    tsmom_63 = run_vol_targeted_tsmom(daily, lookback_days=63, apply_pit_mask=True)
    tsmom_126 = run_vol_targeted_tsmom(daily, lookback_days=126, apply_pit_mask=True)
    bars_5m = _load_5m_index_bars_from_lake()
    orb_naive = run_orb_inplay_ablation(bars_5m, inplay_only=False)
    orb_inplay = run_orb_inplay_ablation(bars_5m, inplay_only=True)

    payload: dict[str, Any] = {
        "report_type": "MONTHLY_EDGE_AUDIT",
        "month": month_key,
        "generated_at_ist": ref.isoformat(),
        "pit_membership_rebuild": pit_summary,
        "pit_universe_audit": pit_audit,
        "daily_symbols_loaded": len(daily),
        "tsmom_63d": tsmom_63,
        "tsmom_126d": tsmom_126,
        "orb_naive": orb_naive,
        "orb_inplay": orb_inplay,
    }
    out_path = _reports_dir() / f"monthly_edge_audit_{month_key}.json"
    atomic_write_json(out_path, payload, indent=2, fsync=False)
    payload["report_path"] = str(out_path)
    payload["status"] = "SUCCESS"
    return payload


def summarize_reconciled_execution_truth() -> dict[str, Any]:
    """Summarize persisted contract-note reconciliation artifacts (separate from alert paths)."""
    import json

    pm_dir = app_data_path("postmortem")
    files = sorted(pm_dir.glob("contract_note_recon_*.json")) if pm_dir.exists() else []
    stage1: dict[str, Any] = {}
    try:
        from engine.stage1_live_guard import get_stage1_rollout_status

        stage1 = get_stage1_rollout_status()
    except Exception as exc:
        stage1 = {"status": "UNAVAILABLE", "error": str(exc)[:100]}

    if not files:
        return {
            "status": "NO_CONTRACT_NOTES_YET",
            "sessions_reconciled": 0,
            "clean_sessions": 0,
            "latest": None,
            "stage1_rollout": stage1,
            "provenance": "RECONCILED_CONTRACT_NOTE_ONLY",
        }

    clean_n = 0
    latest_rec: dict[str, Any] | None = None
    for fp in files:
        try:
            rec = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if rec.get("is_clean"):
            clean_n += 1
        latest_rec = rec

    return {
        "status": "AVAILABLE",
        "sessions_reconciled": len(files),
        "clean_sessions": clean_n,
        "latest": latest_rec,
        "stage1_rollout": stage1,
        "provenance": "RECONCILED_CONTRACT_NOTE_ONLY",
    }


def reconcile_dropin_contract_notes(*, account_id: str = "") -> dict[str, Any]:
    """Auto-reconcile any real broker CSVs placed in ``DATA_ROOT/inbox/contract_notes/``."""
    import re
    import shutil

    inbox = app_data_path("inbox", "contract_notes")
    if not inbox.exists():
        return {"status": "NO_INBOX_FILES", "processed": 0}
    csv_files = sorted(inbox.glob("*.csv"))
    if not csv_files:
        return {"status": "NO_INBOX_FILES", "processed": 0}

    from engine.contract_note_reconciler import (
        parse_contract_note_csv,
        reconcile_contract_note_vs_tco,
    )

    processed_dir = inbox / "processed"
    processed_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    for fp in csv_files:
        m_dt = re.search(r"(\d{4}-\d{2}-\d{2}|\d{8})", fp.stem)
        if m_dt:
            raw_d = m_dt.group(1)
            sess_date = f"{raw_d[:4]}-{raw_d[4:6]}-{raw_d[6:8]}" if len(raw_d) == 8 else raw_d
        else:
            sess_date = datetime.now(IST).date().isoformat()
        try:
            trades = parse_contract_note_csv(fp)
            if not trades:
                results.append({"file": fp.name, "status": "EMPTY_CSV"})
                continue
            res = reconcile_contract_note_vs_tco(
                session_date=sess_date,
                contract_trades=trades,
                account_id=account_id,
                persist=True,
            )
            shutil.move(str(fp), str(processed_dir / fp.name))
            results.append(
                {
                    "file": fp.name,
                    "session_date": sess_date,
                    "verdict": res.get("verdict"),
                }
            )
        except Exception as exc:
            logger.warning("[TruthCadence] Contract-note CSV %s failed: %s", fp.name, exc)
            results.append({"file": fp.name, "status": "ERROR", "error": str(exc)[:120]})

    return {"status": "PROCESSED", "processed": len(results), "results": results}
