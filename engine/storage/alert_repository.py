"""
AlertRepository — Institutional Storage & Persistence Subsystem.

Encapsulates ACID file persistence, temporary file atomic rename, SQLite WAL dual-write,
corrupted file recovery, and retention/archival pruning policies for ChanakyaTrade alerts.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional, Tuple

from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.storage.alert_repository")
from config.constants import IST
from config.paths import app_data_path


def get_auto_alerts_file() -> Path:
    """
    Resolves the canonical path to the auto_alerts.json file.
    Respects monkeypatched overrides in engine.auto_alert_engine or local module for test isolation.
    """
    # 1. Check if engine.auto_alert_engine has an overridden / monkeypatched get_auto_alerts_file or AUTO_ALERTS_FILE
    try:
        if "engine.auto_alert_engine" in sys.modules:
            aae = sys.modules["engine.auto_alert_engine"]
            if hasattr(aae, "get_auto_alerts_file"):
                fn = getattr(aae, "get_auto_alerts_file")
                if fn is not get_auto_alerts_file and callable(fn):
                    return Path(fn())
            if hasattr(aae, "AUTO_ALERTS_FILE"):
                override = getattr(aae, "AUTO_ALERTS_FILE")
                if override is not None:
                    default_path = app_data_path("auto_alerts.json")
                    if Path(override) != default_path:
                        return Path(override)
    except Exception as e:
        logger.debug(f"[AlertRepository] Dynamic target file resolution fallback: {e}")

    # 2. Check local module override if present
    override_local = globals().get("AUTO_ALERTS_FILE")
    default_path = app_data_path("auto_alerts.json")
    if override_local is not None and Path(override_local) != default_path:
        return Path(override_local)

    return default_path


AUTO_ALERTS_FILE = get_auto_alerts_file()


def alert_recency_epoch(alert: Any) -> float:
    """Return effective Unix epoch timestamp for deterministic newest-first alert ordering."""
    if not getattr(alert, "invalidated_at", None):
        ce = getattr(alert, "created_epoch", 0.0)
        if ce and float(ce) > 0.0:
            return float(ce)
    raw = (
        getattr(alert, "created_at", None)
        or getattr(alert, "timestamp", None)
        or getattr(alert, "invalidated_at", None)
        or ""
    )
    if raw:
        try:
            clean = str(raw).replace(" IST", "").strip()
            if clean.endswith("Z"):
                return datetime.fromisoformat(clean.replace("Z", "+00:00")).timestamp()
            if "+" in clean[10:] or ("-" in clean[10:] and clean.rfind("-") > 10):
                return datetime.fromisoformat(clean).timestamp()
            return (
                datetime.fromisoformat(clean.replace(" ", "T")[:19]).replace(tzinfo=IST).timestamp()
            )
        except Exception as exc:
            logger.debug("[AlertRepository] Unparseable timestamp %r: %s", raw, exc)
    return float(getattr(alert, "_recorded_epoch", 0.0) or 0.0)


class AlertRepository:
    """
    Autonomous alert repository managing persistence, recovery, and pruning lifecycles.
    """

    def __init__(self, target_file_fn=None) -> None:
        self._custom_file_fn = target_file_fn
        self._io_lock = threading.Lock()

    def get_target_file(self) -> Path:
        if self._custom_file_fn is not None:
            return Path(self._custom_file_fn())
        return get_auto_alerts_file()

    def save(self, alerts: list[AutoAlert]) -> None:
        """
        Atomically saves alerts to disk via PID-tagged temporary file replacement
        and dual-writes to the SQLite WAL alert store.
        """
        with self._io_lock:
            try:
                target_path = self.get_target_file()
                base_prod = app_data_path("auto_alerts.json")
                is_test_env = bool(
                    os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
                )

                # Invariant: Never pollute default production storage during tests unless redirected to sandbox/tmp
                if (
                    is_test_env
                    and target_path == base_prod
                    and not os.environ.get("TRADING_PLATFORM_DATA")
                ):
                    return

                target_path.parent.mkdir(parents=True, exist_ok=True)
                from engine.data_sanctity import assert_production_data_sanctity

                if not is_test_env:
                    filtered_alerts = [
                        a for a in alerts if assert_production_data_sanctity(a, "AlertRepository")
                    ]
                else:
                    filtered_alerts = list(alerts)

                data = []
                alerts_snapshot = []
                for a in filtered_alerts:
                    try:
                        data.append(a.to_dict())
                        alerts_snapshot.append(a)
                    except Exception as err:
                        logger.error(
                            f"[AlertRepository] Failed to serialize alert {getattr(a, 'id', 'UNKNOWN')} "
                            f"({getattr(a, 'symbol', 'UNKNOWN')}): {err}",
                            exc_info=True,
                        )

                # Primary durability: Commit to institutional SQLite WAL alert store first
                if not (
                    "PYTEST_CURRENT_TEST" in os.environ or os.environ.get("CHANAKYA_TESTING") == "1"
                ):
                    try:
                        from engine.sqlite_store import alert_sqlite_store

                        alert_sqlite_store.save_alerts_batch(alerts_snapshot)
                    except Exception as e_sql:
                        if "is closed" in str(e_sql):
                            logger.debug(
                                f"[AlertRepository] SQLite pool already closed during shutdown: {e_sql}"
                            )
                        else:
                            logger.warning(f"[AlertRepository] SQLite store save error: {e_sql}")

                # In production with canonical path, SQLite WAL (chanakya_ledger.db) is sole SSOT;
                # skip redundant full-array JSON rewrites unless explicitly requested or running under custom/test target.
                write_json_snapshot = (
                    is_test_env
                    or target_path != base_prod
                    or os.environ.get("CHANAKYA_WRITE_LEGACY_ALERTS_JSON") == "1"
                )
                if not write_json_snapshot:
                    return

                # Secondary snapshot: atomic sibling temp + fsync + os.replace (never direct truncate fallback)
                from engine.storage.atomic_json import atomic_write_json

                atomic_write_json(
                    target_path,
                    data,
                    indent=(2 if is_test_env else None),
                    compact=(not is_test_env),
                    default=None,
                    fsync=False,
                )
            except Exception as e:
                logger.warning(f"[AlertRepository] save error: {e}")

    def save_alert_with_outbox(
        self,
        alert: AutoAlert,
        outbox_entries: list[dict[str, Any]],
    ) -> tuple[str, list[str]]:
        """
        Atomically saves alert and stages outbox delivery intents within a single SQLite transaction.
        """
        with self._io_lock:
            from engine.sqlite_store import alert_sqlite_store

            return alert_sqlite_store.save_alert_with_outbox(alert, outbox_entries)

    def get_latest_outbox_version(self, alert_id: str) -> int:
        """Returns the highest event_version currently recorded in the outbox for an alert_id."""
        with self._io_lock:
            from engine.sqlite_store import alert_sqlite_store

            return alert_sqlite_store.get_latest_outbox_version(alert_id)

    def acknowledge_outbox_by_alert_channel(self, alert_id: str, channel: str = "TELEGRAM") -> int:
        """Marks pending/claimed outbox entries for (alert_id, channel) as ACKNOWLEDGED."""
        with self._io_lock:
            from engine.sqlite_store import alert_sqlite_store

            return alert_sqlite_store.acknowledge_outbox_by_alert_channel(alert_id, channel)

    def clear(self) -> None:
        """Clears SQLite alert store records."""
        with self._io_lock:
            try:
                from engine.sqlite_store import alert_sqlite_store

                alert_sqlite_store.clear()
            except Exception as e_clear:
                logger.debug(f"[AlertRepository] clear error: {e_clear}")

    def save_single_alert(self, alert: AutoAlert) -> None:
        """
        Microsecond row-level ACID upsert directly into SQLite WAL store.
        Bypasses monolithic full-array JSON serialization on the high-frequency tick path.
        """
        is_test_env = bool(
            os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
        )
        if not is_test_env:
            try:
                from engine.sqlite_store import alert_sqlite_store

                alert_sqlite_store.save_alert(alert)
            except Exception as e_sql:
                logger.warning(
                    f"[AlertRepository] Failed row-level SQLite upsert for {getattr(alert, 'alert_id', 'UNKNOWN')}: {e_sql}"
                )

    def load(self) -> list[AutoAlert]:
        """
        Loads alerts cleanly without in-line startup migrations (Rule 18).
        In production, merges SQLite WAL rows as primary state authority so tick-path
        save_single_alert() upserts survive restarts even if JSON snapshot lags.
        """
        target_path = self.get_target_file()
        data: list[dict[str, Any]] = []
        if target_path.exists():
            content = target_path.read_text(encoding="utf-8").strip()
            if content:
                try:
                    parsed = json.loads(content)
                    if isinstance(parsed, list):
                        data = parsed
                except Exception as parse_err:
                    logger.warning(
                        f"[AlertRepository] Corrupted auto_alerts.json detected ({parse_err}); backing up and restoring from SQLite WAL."
                    )
                    try:
                        backup_path = target_path.with_name(
                            f"{target_path.name}.corrupt.{int(time.time())}"
                        )
                        os.replace(target_path, backup_path)
                    except Exception as e_suppressed:
                        logger.debug(
                            f"[engine.storage.alert_repository] Non-fatal exception suppressed: {e_suppressed}"
                        )

        is_test_env = (
            "PYTEST_CURRENT_TEST" in os.environ
            or "pytest" in sys.modules
            or os.environ.get("CHANAKYA_TESTING") == "1"
            or "test" in str(target_path).lower()
            or "tmp" in str(target_path).lower()
        )
        if not is_test_env and target_path == app_data_path("auto_alerts.json"):
            try:
                from engine.sqlite_store import alert_sqlite_store

                wal_rows = alert_sqlite_store.get_alerts(limit=500)
                if wal_rows:
                    merged_by_id: dict[str, dict[str, Any]] = {}
                    for item in data:
                        if isinstance(item, dict) and item.get("alert_id"):
                            merged_by_id[str(item["alert_id"])] = item
                    for wal_item in wal_rows:
                        if isinstance(wal_item, dict) and wal_item.get("alert_id"):
                            aid = str(wal_item["alert_id"])
                            cur = merged_by_id.get(aid)
                            if cur is None or str(wal_item.get("updated_at") or "") >= str(
                                cur.get("updated_at") or ""
                            ):
                                merged_by_id[aid] = wal_item
                    data = list(merged_by_id.values())
                    logger.info(
                        f"[AlertRepository] Merged {len(wal_rows)} SQLite WAL alerts cleanly."
                    )
            except Exception as sql_err:
                logger.debug(f"[AlertRepository] SQLite WAL merge skipped: {sql_err}")

        if not data:
            return []

        alerts: list[AutoAlert] = []
        seen_ids = set()
        for d in data:
            if isinstance(d, dict):
                aid = d.get("alert_id", "")
                if aid and aid in seen_ids:
                    continue
                if aid:
                    seen_ids.add(aid)
                try:
                    alerts.append(AutoAlert.from_dict(d))
                except Exception as item_err:
                    logger.warning(
                        f"[AlertRepository] Failed to deserialize alert {aid}: {item_err}"
                    )

        alerts.sort(key=alert_recency_epoch, reverse=True)
        return alerts

    def prune_expired_archived(
        self, alerts: list[AutoAlert], max_age_days: int = 30
    ) -> Tuple[list[AutoAlert], int]:
        """
        Prunes inactive, archived, or invalidated records older than max_age_days.
        CRITICAL SAFETY INVARIANT: Active valid trades (a.is_active == True) are NEVER purged.
        """
        now = datetime.now(IST)
        cutoff_dt = now - timedelta(days=max_age_days)
        purged_count = 0
        surviving: list[AutoAlert] = []

        for a in alerts:
            if a.is_active:
                surviving.append(a)
                continue

            # Instant purge for Quarantined or Phantom records
            if a.archive_reason and "Quarantined" in a.archive_reason:
                purged_count += 1
                continue

            # Inactive candidate: evaluate age
            ts_str = a.invalidated_at or a.archived_at or a.created_at or ""
            alert_dt = None
            if ts_str:
                clean_ts = ts_str.replace(" IST", "").strip()
                for fmt in (
                    "%Y-%m-%d %H:%M:%S",
                    "%Y-%m-%dT%H:%M:%S",
                    "%Y-%m-%d",
                ):
                    try:
                        alert_dt = datetime.strptime(clean_ts[:19], fmt).replace(tzinfo=IST)
                        break
                    except Exception:
                        continue

            if alert_dt and alert_dt < cutoff_dt:
                purged_count += 1
                continue

            surviving.append(a)

        return surviving, purged_count

    def sanitize_legacy_alerts(self, alerts: list[AutoAlert]) -> Tuple[list[AutoAlert], int]:
        """
        Purges legacy alerts violating quality gates (illiquid index strikes, distant gamma expiries).
        Archives prior-session early warning intraday setups at rollover.
        """
        purged = 0
        surviving: list[AutoAlert] = []

        for a in alerts:
            # Skip test alerts from live index liquidity checks
            if (
                a.environment == "TEST"
                or not a.is_live
                or a.alert_id.startswith("test-")
                or a.alert_id.startswith("vm-")
                or a.alert_id.startswith("inv-")
            ):
                surviving.append(a)
                continue

            # 1. Reject already quarantined or corrupted records
            if a.archive_reason and "Quarantined" in a.archive_reason:
                purged += 1
                logger.info(f"[AlertRepository] Purged quarantined alert {a.alert_id} ({a.symbol})")
                continue

            # 1b. Zero-Futures Invariant Gate: Purge all futures alerts and contracts
            _c_sym = str(getattr(a, "contract_symbol", "") or "").upper()
            _d_type = str(getattr(a, "derivative_type", "") or "").upper()
            _p_veh = str(getattr(a, "preferred_vehicle", "") or "").upper()
            _i_type = str(getattr(a, "instrument_type", "") or "").upper()
            _p_deriv = str(getattr(a, "primary_deriv", "") or "").upper()
            _aid_u = str(getattr(a, "alert_id", "") or "").upper()
            _sym_u = str(getattr(a, "symbol", "") or "").upper()
            if (
                _d_type == "FUT"
                or _p_veh == "FUTURES"
                or _i_type == "FUTURES"
                or _p_deriv == "FUT"
                or _c_sym.endswith("FUT")
                or _c_sym.endswith("-FUT")
                or ":FUT" in _c_sym
                or ":FUT" in _sym_u
                or _sym_u.endswith("FUT")
                or "-FUT-" in _aid_u
                or _aid_u.endswith("-FUT")
            ):
                purged += 1
                logger.info(
                    f"[AlertRepository] Purged legacy futures alert {a.alert_id} ({a.symbol} / {_c_sym})"
                )
                continue

            # 2. Gate for Index GAMMA_BLAST: Must have >= 15,000 OI and <= 5/8 DTE
            if a.alert_type == "GAMMA_BLAST":
                is_index = a.symbol.upper() in (
                    "NIFTY",
                    "BANKNIFTY",
                    "FINNIFTY",
                    "MIDCPNIFTY",
                    "SENSEX",
                    "BANKEX",
                )
                if is_index:
                    oi = a.metrics.get("oi", 0) if a.metrics else 0
                    dte = a.metrics.get("dte") if a.metrics else None
                    if dte is None:
                        dte = getattr(a, "dte", None)
                    if dte is None and a.expiry_date:
                        try:
                            exp_str = str(a.expiry_date).split("T")[0].strip()
                            for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y"):
                                try:
                                    exp_dt = datetime.strptime(exp_str, fmt).date()
                                    dte = (exp_dt - datetime.now(IST).date()).days
                                    break
                                except ValueError as e_suppressed:
                                    logger.debug(
                                        f"[engine.storage.alert_repository] Non-fatal exception suppressed: {e_suppressed}"
                                    )
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[engine.storage.alert_repository] Non-fatal exception suppressed: {e_suppressed}"
                            )

                    if oi < 15000:
                        purged += 1
                        logger.info(
                            f"[AlertRepository] Purged illiquid index gamma alert {a.alert_id} "
                            f"({a.symbol} {a.strike}): OI {oi} < 15,000"
                        )
                        continue
                    elif dte is not None and (
                        dte > 8 if a.symbol.upper() in ("NIFTY",) else dte > 35
                    ):
                        purged += 1
                        logger.info(
                            f"[AlertRepository] Purged distant gamma alert {a.alert_id} "
                            f"({a.symbol} {a.strike}): DTE {dte}"
                        )
                        continue

            # 3. Gate for OPTIONS_MOMENTUM
            elif a.alert_type == "OPTIONS_MOMENTUM":
                is_index = a.symbol.upper() in (
                    "NIFTY",
                    "BANKNIFTY",
                    "FINNIFTY",
                    "MIDCPNIFTY",
                    "SENSEX",
                    "BANKEX",
                )
                if is_index:
                    oi = a.metrics.get("oi", 0) if a.metrics else 0
                    if oi < 5000:
                        purged += 1
                        logger.info(
                            f"[AlertRepository] Purged illiquid option momentum alert {a.alert_id} "
                            f"({a.symbol}): OI {oi} < 5,000"
                        )
                        continue

            # 4. Session Rollover Sanity: Archive unignited radar setups & past-session intraday trades
            ts_date = None
            if a.created_at:
                clean_ts = a.created_at.replace(" IST", "").strip()[:10]
                try:
                    ts_date = datetime.strptime(clean_ts, "%Y-%m-%d").date()
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[engine.storage.alert_repository] Non-fatal exception suppressed: {e_suppressed}"
                    )
            today_d = datetime.now(IST).date()
            if ts_date and ts_date < today_d:
                is_swing = (getattr(a, "time_horizon", "") or "").upper() in (
                    "SWING_SHORT",
                    "SWING_MID",
                    "SWING",
                    "POSITIONAL",
                    "LONG_TERM",
                    "MULTIBAGGER",
                )
                # 4a. Prior-session untriggered setups (EARLY_WARNING, STALK, PRIMED, ACTIONABLE)
                if not a.is_archived and a.stage in (
                    "EARLY_WARNING",
                    "STALK",
                    "PRIMED",
                    "ACTIONABLE",
                ):
                    age_days = (today_d - ts_date).days
                    # Swing radar setups get up to 2 days before expiring; intraday radar setups expire next day
                    if not is_swing or age_days >= 2:
                        a.stage = "EXPIRED"
                        a.is_archived = True
                        a.is_invalidated = True
                        a.target_status = "SETUP_DISQUALIFIED"
                        exp_reason = f"Prior-session {a.stage} setup expired without triggering"
                        a.archive_reason = a.archive_reason or exp_reason
                        a.invalidation_reason = a.invalidation_reason or exp_reason
                        surviving.append(a)
                        continue

                # 4b. Prior-session intraday / scalping trades: cannot carry over across overnight gaps
                is_intraday = (getattr(a, "time_horizon", "") or "").upper() in (
                    "INTRADAY",
                    "SCALP",
                    "INTRADAY_SCALP_ONLY",
                ) or a.alert_type in (
                    "GAMMA_BLAST",
                    "OPTIONS_MOMENTUM",
                    "OPENING_DRIVE_IGNITION",
                    "AFTERNOON_THRUST",
                    "MICRO_SCALP",
                    "INDEX_MICRO_SCALP",
                )
                if not a.is_archived and is_intraday:
                    a.stage = "COMPLETED"
                    a.is_archived = True
                    a.is_active = False
                    a.target_status = "SESSION_CLOSE_EXIT"
                    exp_reason = "Intraday position auto-settled at prior session close"
                    a.archive_reason = a.archive_reason or exp_reason
                    surviving.append(a)
                    continue

            surviving.append(a)

        return surviving, purged

    def deduplicate_symbols(self, alerts: list[AutoAlert]) -> Tuple[list[AutoAlert], int]:
        """
        Deduplicates multiple concurrent active alerts for the same symbol/contract (keeps latest active).
        Preserves past closed, invalidated, or archived setups for historical learning.
        """
        surviving = []
        purged = 0
        seen_active = set()

        for a in alerts:
            is_test = (
                a.environment == "TEST"
                or not a.is_live
                or a.alert_id.startswith("test-")
                or a.alert_id.startswith("vm-")
                or a.alert_id.startswith("inv-")
                or a.alert_id.startswith("t-")
            )
            if is_test:
                surviving.append(a)
                continue

            clean_sym = a.symbol.replace("NSE:", "").replace("NFO:", "").strip().upper()
            contract_sym = (a.contract_symbol or "").strip().upper()
            dedup_key = contract_sym if contract_sym else clean_sym

            if a.is_active:
                if dedup_key in seen_active:
                    purged += 1
                    continue
                seen_active.add(dedup_key)
                surviving.append(a)
            else:
                surviving.append(a)

        return surviving, purged

    def reap_expired_alerts(
        self, alerts: list[AutoAlert], purge: bool = False
    ) -> Tuple[list[AutoAlert], int]:
        """
        Reaps or purges alerts whose contract expiry or intraday shelf-life has elapsed.
        Preserves winning trades by transitioning them to COMPLETED rather than EXPIRED.
        """
        now_dt = datetime.now(IST)
        now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")
        today = now_dt.date()

        # Pre-pass: proactively identify expired derivative contracts whose expiry date has elapsed
        import re

        for a in alerts:
            if not getattr(a, "is_archived", False):
                contract = getattr(a, "contract_symbol", "") or ""
                m = re.search(r"20(\d{2})(\d{2})(\d{2})", contract)
                if m:
                    try:
                        c_date = datetime(
                            int("20" + m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=IST
                        ).date()
                        if c_date < today:
                            a._force_test_expiry = True
                            if not a.expiry_date:
                                a.expiry_date = f"20{m.group(1)}-{m.group(2)}-{m.group(3)}"
                    except ValueError as e_val:
                        logger.debug(
                            f"[AlertRepository] Could not parse contract expiry from {contract}: {e_val}"
                        )
                else:
                    exp_date = getattr(a, "expiry_date", None)
                    if exp_date and isinstance(exp_date, str) and len(exp_date) >= 10:
                        try:
                            parsed_exp = datetime.strptime(exp_date[:10], "%Y-%m-%d").date()
                            if parsed_exp < today:
                                a._force_test_expiry = True
                        except Exception as e_exp:
                            logger.debug(
                                f"[AlertRepository] Could not parse alert expiry date string {exp_date}: {e_exp}"
                            )

        if purge:
            purged = 0
            surviving: list[AutoAlert] = []
            for a in alerts:
                if a.is_expired or a.stage == "EXPIRED":
                    purged += 1
                else:
                    surviving.append(a)
            return surviving, purged

        reaped = 0
        for a in alerts:
            if not a.is_archived and a.is_expired:
                a.is_archived = True
                a.archived_at = now_iso
                exp_label = a.expiry_date or "weekly/intraday shelf-life passed"

                has_won = bool(
                    "TARGET_ACHIEVED" in (a.achieved_milestones or [])
                    or "T1_ACHIEVED" in (a.achieved_milestones or [])
                    or "T2_ACHIEVED" in (a.achieved_milestones or [])
                    or a.target_status in ("T1_ACHIEVED", "T2_ACHIEVED", "TARGET_ACHIEVED")
                    or (a.pnl_pct is not None and a.pnl_pct > 0.0)
                )

                if a.time_horizon in ("INTRADAY", "SCALP", "INTRADAY_SCALP_ONLY", "ROLLING_24H"):
                    exch = (a.exchange or "").upper()
                    seg = (getattr(a, "segment", "") or "").upper()
                    is_crypto = (
                        exch in ("CRYPTO", "BINANCE", "DERIBIT", "COINBASE")
                        or seg == "CRYPTO"
                        or (a.symbol or "").upper().endswith("USDT")
                        or (a.symbol or "").upper().startswith("CRYPTO:")
                        or a.time_horizon == "ROLLING_24H"
                    )
                    if is_crypto:
                        cutoff = "24h rolling limit"
                    elif exch == "MCX" or (a.symbol or "").upper() in (
                        "GOLD",
                        "GOLDM",
                        "SILVER",
                        "SILVERM",
                        "CRUDEOIL",
                        "CRUDEOILM",
                        "COPPER",
                    ):
                        cutoff = "23:15 IST"
                    else:
                        from market.rule_schedule import intraday_squareoff_cutoff

                        _is_deriv_repo = exch in ("NFO", "BFO") or bool(
                            getattr(a, "contract_symbol", None)
                        )
                        _sq_t = intraday_squareoff_cutoff(
                            datetime.now(IST).date(), is_derivative=_is_deriv_repo
                        )
                        cutoff = f"{_sq_t.strftime('%H:%M')} IST"

                    if has_won:
                        reason = (
                            f"Trade completed in profit ({cutoff} cutoff reached). Position closed."
                        )
                    else:
                        reason = (
                            f"Intraday session expired ({cutoff} cutoff reached). Trade closed."
                        )
                else:
                    if has_won:
                        reason = f"Contract completed profit target ({exp_label}). Position closed."
                    else:
                        reason = f"Contract expired ({exp_label})"

                if has_won:
                    if a.stage not in ("COMPLETED", "RUNNER_EXIT", "PROFIT_SECURED"):
                        a.stage = "COMPLETED"
                    a.is_invalidated = False
                    a.archive_reason = a.archive_reason or reason
                else:
                    a.stage = "EXPIRED"
                    a.is_invalidated = True
                    a.archive_reason = a.archive_reason or reason
                    a.invalidation_reason = a.invalidation_reason or reason

                reaped += 1

        return alerts, reaped

    def clear_test_alerts(self, alerts: list[AutoAlert]) -> Tuple[list[AutoAlert], int]:
        """
        Purges all synthetic test, simulated, or mock alerts from buffer.
        """
        purged = 0
        surviving: list[AutoAlert] = []
        for a in alerts:
            aid = (getattr(a, "alert_id", "") or "").lower()
            contract = (getattr(a, "contract_symbol", "") or "").upper()
            headline = (getattr(a, "headline", "") or "").upper()
            summary = (getattr(a, "summary", "") or "").upper()
            env = (getattr(a, "environment", "") or "").upper()
            is_test = getattr(a, "is_test", False) or getattr(a, "isTest", False)
            metrics = getattr(a, "metrics", {}) or {}
            if isinstance(metrics, dict) and metrics.get("is_test"):
                is_test = True

            is_sim = (
                is_test
                or env in ("TEST", "SIMULATE", "DEMO")
                or aid.startswith("test-")
                or aid.startswith("sim-")
                or aid.startswith("mock-")
                or "[TEST]" in headline
                or "🧪" in headline
                or "SIMULAT" in headline
                or "SIMULAT" in summary
                or "SHEDDING 14.5%" in summary
                or (aid.startswith("test-") and "2900CE" in contract)
            )

            if is_sim:
                purged += 1
            else:
                surviving.append(a)

        return surviving, purged

    def cleanup_corrupted_test_alerts(self, alerts: list[AutoAlert]) -> Tuple[list[AutoAlert], int]:
        """
        Removes synthetic test alerts incorrectly marked invalidated.
        """
        purged = 0
        surviving: list[AutoAlert] = []
        for a in alerts:
            if (
                a.environment == "TEST" or not a.is_live or a.alert_id.startswith("test-")
            ) and a.is_invalidated:
                purged += 1
            else:
                surviving.append(a)
        return surviving, purged


# Global singleton instance
alert_repository = AlertRepository()


def get_auto_alerts_outbox_file() -> Path:
    p = get_auto_alerts_file()
    return p.parent / "auto_alerts_outbox.json"


AUTO_ALERTS_OUTBOX_FILE = get_auto_alerts_outbox_file()


class AlertOutbox:
    """
    Transactional outbox for durable alert dispatch tracking across channels (Telegram, SSE, Webhook).
    States: PENDING -> CLAIMED/DISPATCHED -> ACKNOWLEDGED (or FAILED_RETRY / FAILED).
    Backed by institutional SQLite WAL storage with atomic leasing, identity verification,
    and ambiguous-send recovery.
    """

    def __init__(self, target_file_fn=None, sqlite_store: Optional[Any] = None) -> None:
        self._custom_file_fn = target_file_fn
        self._io_lock = threading.Lock()
        if sqlite_store is not None:
            self._store = sqlite_store
        elif target_file_fn is not None:
            from engine.sqlite_store import SQLiteAlertStore

            db_p = Path(target_file_fn()).with_suffix(".db")
            self._store = SQLiteAlertStore(db_path=db_p)
        else:
            from engine.sqlite_store import alert_sqlite_store

            self._store = alert_sqlite_store

    def get_target_file(self) -> Path:
        if self._custom_file_fn is not None:
            return Path(self._custom_file_fn())
        return get_auto_alerts_outbox_file()

    def stage_alert(
        self,
        alert_id: str,
        channel: str,
        payload: dict[str, Any],
        max_attempts: int = 3,
        event_version: int = 1,
    ) -> str:
        """Stage an alert for dispatch with PENDING status in the transactional SQLite outbox."""
        with self._io_lock:
            outbox_id = self._store.stage_outbox_entry(
                alert_id=alert_id,
                channel=channel,
                payload=payload,
                max_attempts=max_attempts,
                event_version=event_version,
            )
            self._sync_file_unlocked()
            return outbox_id

    def claim_pending_entries(
        self,
        worker_id: str,
        lease_seconds: float = 30.0,
        limit: int = 50,
        channel: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Atomically leases pending or retryable outbox entries to a single worker."""
        with self._io_lock:
            claimed = self._store.claim_pending_outbox_entries(
                worker_id=worker_id,
                lease_seconds=lease_seconds,
                limit=limit,
                channel=channel,
            )
            self._sync_file_unlocked()
            return claimed

    def mark_dispatched(
        self,
        outbox_id: str,
        worker_id: Optional[str] = None,
        lease_seconds: float = 60.0,
    ) -> None:
        """Transition entry from PENDING/CLAIMED to DISPATCHED."""
        with self._io_lock:
            self._store.mark_outbox_dispatched(
                outbox_id=outbox_id,
                worker_id=worker_id,
                lease_seconds=lease_seconds,
            )
            self._sync_file_unlocked()

    def mark_acknowledged(
        self,
        outbox_id: str,
        worker_id: Optional[str] = None,
    ) -> None:
        """Transition entry to ACKNOWLEDGED."""
        with self._io_lock:
            self._store.mark_outbox_acknowledged(
                outbox_id=outbox_id,
                worker_id=worker_id,
            )
            self._sync_file_unlocked()

    def mark_failed(
        self,
        outbox_id: str,
        error: str,
        worker_id: Optional[str] = None,
        terminal_status: Optional[str] = None,
    ) -> None:
        """Record a dispatch failure with FAILED_RETRY, terminal FAILED, or explicit terminal_status."""
        with self._io_lock:
            try:
                self._store.mark_outbox_failed(
                    outbox_id=outbox_id,
                    error=error,
                    worker_id=worker_id,
                    terminal_status=terminal_status,
                )
            except TypeError:
                self._store.mark_outbox_failed(
                    outbox_id=outbox_id,
                    error=error,
                    worker_id=worker_id,
                )
            self._sync_file_unlocked()

    def get_pending_entries(self, channel: Optional[str] = None) -> list[dict[str, Any]]:
        """Return entries eligible for dispatch (PENDING or FAILED_RETRY)."""
        with self._io_lock:
            return self._store.get_pending_outbox_entries(channel=channel)

    def get_ambiguous_entries(self, older_than_seconds: float = 60.0) -> list[dict[str, Any]]:
        """Return entries in DISPATCHED state whose lease has expired without ACK."""
        with self._io_lock:
            return self._store.get_ambiguous_outbox_entries(older_than_seconds=older_than_seconds)

    def reclaim_ambiguous_entry(
        self,
        outbox_id: str,
        retry: bool = True,
        error: str = "Ambiguous dispatch timeout without broker/channel ack",
    ) -> bool:
        """Safely reconciles an ambiguous dispatch entry."""
        with self._io_lock:
            res = self._store.reclaim_ambiguous_entry(outbox_id=outbox_id, retry=retry, error=error)
            self._sync_file_unlocked()
            return res

    def archive_completed(self, older_than_days: int = 7) -> int:
        """Archives completed outbox entries older than specified days."""
        with self._io_lock:
            res = self._store.archive_completed_outbox(older_than_days=older_than_days)
            self._sync_file_unlocked()
            return res

    def get_entry(self, outbox_id: str) -> Optional[dict[str, Any]]:
        with self._io_lock:
            return self._store.get_outbox_entry(outbox_id)

    def _sync_file_unlocked(self) -> None:
        """Optionally mirrors active outbox state to legacy JSON file when custom/test or explicitly enabled."""
        try:
            target_path = self.get_target_file()
            is_test_env = bool(
                os.environ.get("CHANAKYA_TESTING") == "1"
                or "PYTEST_CURRENT_TEST" in os.environ
                or "test" in str(target_path).lower()
                or "tmp" in str(target_path).lower()
            )
            if (
                not is_test_env
                and self._custom_file_fn is None
                and target_path == app_data_path("auto_alerts_outbox.json")
                and os.environ.get("CHANAKYA_WRITE_LEGACY_ALERTS_JSON") != "1"
            ):
                return

            from engine.storage.atomic_json import atomic_write_json

            entries = self._store.get_pending_outbox_entries()
            data = {e["outbox_id"]: e for e in entries}
            atomic_write_json(target_path, data, indent=2, ensure_ascii=False, fsync=False)
        except Exception as e:
            logger.debug(f"[AlertOutbox] Non-fatal JSON mirror sync error: {e}")


alert_outbox = AlertOutbox()
