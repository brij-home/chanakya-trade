"""
engine/preflight.py
───────────────────
Institutional System Preflight Checker & Diagnostic Engine for ChanakyaTrade.

Validates environment configuration, port availability, disk permissions,
storage databases, trading mode safety guardrails, and AI provider bindings.
"""

from __future__ import annotations
import logging

logger = logging.getLogger("engine.preflight")


import os
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional

_last_db_integrity_check: tuple[float, list[str]] = (0.0, [])
_preflight_cache_lock = threading.Lock()
_last_preflight_cache: Optional[tuple[float, "PreflightReport"]] = None
_PREFLIGHT_CACHE_TTL_SECONDS: float = 120.0


@dataclass
class PreflightCheckResult:
    name: str
    status: Literal["PASS", "WARN", "FAIL"]
    message: str
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PreflightReport:
    healthy: bool
    mode: str
    checks: List[PreflightCheckResult]
    masked_env: Dict[str, str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "healthy": self.healthy,
            "mode": self.mode,
            "checks": [
                {
                    "name": c.name,
                    "status": c.status,
                    "message": c.message,
                    "details": c.details,
                }
                for c in self.checks
            ],
            "masked_env": self.masked_env,
        }


def mask_secret(value: str | None) -> str:
    """Mask a secret value preserving only the last 4 characters if length > 6."""
    if not value:
        return "<unset>"
    val = str(value).strip()
    if len(val) <= 6:
        return "***"
    return f"{'*' * (len(val) - 4)}{val[-4:]}"


def is_port_available(port: int, host: str = "127.0.0.1") -> bool:
    """Check if a TCP port is free on the host."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def run_preflight(
    verbose: bool = True,
    force_db_check: bool = False,
    stale_ok: bool = False,
) -> PreflightReport:
    """Run all system preflight checks and return a structured report."""
    global _last_preflight_cache
    if stale_ok and not force_db_check:
        now_pf = time.time()
        with _preflight_cache_lock:
            cached = _last_preflight_cache
        if cached is not None:
            cached_ts, cached_rep = cached
            if (now_pf - cached_ts) < _PREFLIGHT_CACHE_TTL_SECONDS:
                return cached_rep

            # Serve stale report non-blockingly and refresh in background once.
            def _bg_refresh_pf() -> None:
                try:
                    run_preflight(verbose=False, force_db_check=False, stale_ok=False)
                except Exception as exc_pf:
                    logger.debug(
                        "[engine.preflight] Background preflight refresh skipped: %s", exc_pf
                    )

            threading.Thread(
                target=_bg_refresh_pf,
                daemon=True,
                name="preflight-bg-refresh",
            ).start()
            return cached_rep

    checks: List[PreflightCheckResult] = []
    healthy = True

    # 1. Python Version Check
    py_version = sys.version_info
    py_ver_str = f"{py_version.major}.{py_version.minor}.{py_version.micro}"
    if py_version >= (3, 11):
        checks.append(
            PreflightCheckResult(
                name="Python Runtime",
                status="PASS",
                message=f"Python {py_ver_str} (>= 3.11 required)",
                details={"version": py_ver_str},
            )
        )
    else:
        healthy = False
        checks.append(
            PreflightCheckResult(
                name="Python Runtime",
                status="FAIL",
                message=f"Python {py_ver_str} is unsupported. Python >= 3.11 is required.",
                details={"version": py_ver_str},
            )
        )

    # 2. Ports Check (API: 8765, Vite: 5173)
    api_port_free = is_port_available(8765)
    vite_port_free = is_port_available(5173)

    if api_port_free:
        checks.append(
            PreflightCheckResult(
                name="API Sidecar Port (8765)",
                status="PASS",
                message="Port 8765 is available on 127.0.0.1",
            )
        )
    else:
        checks.append(
            PreflightCheckResult(
                name="API Sidecar Port (8765)",
                status="WARN",
                message="Port 8765 is currently occupied (existing instance or another service).",
                details={"port": 8765},
            )
        )

    if vite_port_free:
        checks.append(
            PreflightCheckResult(
                name="Vite Frontend Port (5173)",
                status="PASS",
                message="Port 5173 is available on 127.0.0.1",
            )
        )
    else:
        checks.append(
            PreflightCheckResult(
                name="Vite Frontend Port (5173)",
                status="WARN",
                message="Port 5173 is in use. Vite may choose 5174 or connect to existing frontend.",
                details={"port": 5173},
            )
        )

    # 3. Disk Write & App Data Directory Permissions
    try:
        from config.paths import app_data_dir, app_data_path

        app_dir = app_data_dir()
        app_dir.mkdir(parents=True, exist_ok=True)
        test_file = app_data_path(".preflight_write_test")
        test_file.write_text("ok", encoding="utf-8")
        test_file.unlink(missing_ok=True)

        checks.append(
            PreflightCheckResult(
                name="App Data Storage",
                status="PASS",
                message=f"App data directory writable: {app_dir}",
                details={"path": str(app_dir)},
            )
        )
    except Exception as e:
        healthy = False
        checks.append(
            PreflightCheckResult(
                name="App Data Storage",
                status="FAIL",
                message=f"Cannot write to app data directory: {e}",
            )
        )

    # 4. Auth & Cache Database Initialization
    try:
        from web.auth import init_db as init_auth_db, _db_path

        init_auth_db()
        db_path = _db_path()
        checks.append(
            PreflightCheckResult(
                name="SQLite Storage",
                status="PASS",
                message=f"Auth & persistence SQLite database initialized at {db_path}",
                details={"db_path": str(db_path)},
            )
        )
    except Exception as e:
        healthy = False
        checks.append(
            PreflightCheckResult(
                name="SQLite Storage",
                status="FAIL",
                message=f"SQLite database initialization error: {e}",
            )
        )

    # 5. Host Memory & Headroom Check (8 GB Profile Sizing)
    try:
        from engine.memory_guard import get_memory_status

        mem = get_memory_status(stale_ok=stale_ok)
        if mem.pressure_level == "CRITICAL":
            checks.append(
                PreflightCheckResult(
                    name="RAM & Memory Headroom",
                    status="WARN",
                    message=f"Low available RAM ({mem.available_ram_mb:.0f} MB free). Recommendation: {mem.recommendation}",
                    details=mem.to_dict(),
                )
            )
        else:
            checks.append(
                PreflightCheckResult(
                    name="RAM & Memory Headroom",
                    status="PASS",
                    message=f"RAM OK: {mem.available_ram_mb:.0f} MB available | RSS: {mem.process_rss_mb:.0f} MB",
                    details=mem.to_dict(),
                )
            )
    except Exception as e:
        checks.append(
            PreflightCheckResult(
                name="RAM & Memory Headroom",
                status="WARN",
                message=f"Unable to read memory headroom: {e}",
            )
        )

    # 6. SSD Dedicated Storage & Free Space Check (100 GB SSD Profile)
    try:
        from engine.maintenance import get_storage_breakdown

        sb = get_storage_breakdown(stale_ok=stale_ok)
        if sb.free_ssd_gb < 5.0:
            checks.append(
                PreflightCheckResult(
                    name="SSD Storage Space",
                    status="WARN",
                    message=f"Low SSD free space ({sb.free_ssd_gb:.1f} GB free). Purge recommended.",
                    details=sb.to_dict(),
                )
            )
        else:
            checks.append(
                PreflightCheckResult(
                    name="SSD Storage Space",
                    status="PASS",
                    message=f"SSD Storage Healthy: {sb.free_ssd_gb:.1f} GB free | App Data: {sb.total_app_data_mb:.1f} MB",
                    details=sb.to_dict(),
                )
            )
    except Exception as e:
        checks.append(
            PreflightCheckResult(
                name="SSD Storage Space",
                status="WARN",
                message=f"Unable to evaluate SSD free space: {e}",
            )
        )

    # 7. Database Integrity & Single DATA_ROOT Checks (PRAGMA quick_check with 300s TTL cache)
    try:
        from config.paths import app_data_path, assert_single_data_root
        from engine.db_pool import open_sqlite_connection

        global _last_db_integrity_check
        now_ts = time.time()
        corrupt_dbs = []
        shadow_report = assert_single_data_root(raise_on_shadow=False)
        for shadow in shadow_report.get("shadows", []):
            corrupt_dbs.append(f"SHADOW_DB({shadow['path']})")

        try:
            from engine.eod_store import _get_db_path as _get_eod_db_path

            eod_db_path = _get_eod_db_path()
        except Exception:
            eod_db_path = app_data_path("eod_bars.db")
        from storage.consolidated_topology import resolve_store_path

        dbs_to_check = list(
            dict.fromkeys(
                [
                    resolve_store_path("platform", "users.db"),
                    resolve_store_path("oms", "orders.db"),
                    resolve_store_path("oms", "audit.db"),
                    resolve_store_path("oms", "risk_limits.db"),
                    resolve_store_path("alerts", "chanakya_ledger.db"),
                    resolve_store_path("platform", "analysis_cache.db"),
                    resolve_store_path("platform", "analysis_search.db"),
                    app_data_path("market_data.db"),
                    app_data_path("instrument_master.db"),
                    app_data_path("iv_history.db"),
                    eod_db_path,
                ]
            )
        )
        if (
            not force_db_check
            and _last_db_integrity_check[0] > 0
            and (now_ts - _last_db_integrity_check[0] < 300.0)
        ):
            corrupt_dbs = list(_last_db_integrity_check[1])
        else:
            deferred_large_dbs = False
            for db_p in dbs_to_check:
                if db_p.exists():
                    conn = None
                    try:
                        conn = open_sqlite_connection(db_p, timeout_sec=5.0)
                        is_large_stale_ok = bool(
                            stale_ok
                            and not force_db_check
                            and db_p.stat().st_size > 20 * 1024 * 1024
                        )
                        if is_large_stale_ok:
                            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
                            deferred_large_dbs = True
                        else:
                            row = conn.execute("PRAGMA quick_check").fetchone()
                            if not row or row[0] != "ok":
                                corrupt_dbs.append(f"{db_p.name}: {row[0] if row else 'empty'}")
                    except Exception as err:
                        corrupt_dbs.append(f"{db_p.name}: {err}")
                    finally:
                        if conn is not None:
                            try:
                                conn.close()
                            except Exception as e_suppressed:
                                logger.debug(
                                    f"[engine.preflight] Non-fatal exception suppressed: {e_suppressed}"
                                )
            if not deferred_large_dbs:
                _last_db_integrity_check = (now_ts, list(corrupt_dbs))
            else:

                def _bg_full_db_check() -> None:
                    global _last_db_integrity_check
                    bg_issues: list[str] = []
                    for _p in dbs_to_check:
                        if _p.exists():
                            _c = None
                            try:
                                _c = open_sqlite_connection(_p, timeout_sec=5.0)
                                _r = _c.execute("PRAGMA quick_check").fetchone()
                                if not _r or _r[0] != "ok":
                                    bg_issues.append(f"{_p.name}: {_r[0] if _r else 'empty'}")
                            except Exception as _err:
                                bg_issues.append(f"{_p.name}: {_err}")
                            finally:
                                if _c is not None:
                                    try:
                                        _c.close()
                                    except Exception as _e_close:
                                        logger.debug(
                                            f"[engine.preflight] BG quickcheck close note: {_e_close}"
                                        )
                    _last_db_integrity_check = (time.time(), bg_issues)

                threading.Thread(
                    target=_bg_full_db_check,
                    daemon=True,
                    name="preflight-db-quickcheck",
                ).start()

        if corrupt_dbs:
            checks.append(
                PreflightCheckResult(
                    name="Database Integrity",
                    status="WARN",
                    message=f"Integrity warnings in: {', '.join(corrupt_dbs)}",
                    details={"issues": corrupt_dbs},
                )
            )
        else:
            checks.append(
                PreflightCheckResult(
                    name="Database Integrity",
                    status="PASS",
                    message="All SQLite database files passed PRAGMA quick_check.",
                    details={"verified_dbs": [str(p) for p in dbs_to_check]},
                )
            )
    except Exception as e:
        checks.append(
            PreflightCheckResult(
                name="Database Integrity",
                status="WARN",
                message=f"Database integrity check skipped: {e}",
            )
        )

    # 8. Active Configured Broker Discovery (Ignore unconfigured brokers)
    try:
        from config.paths import app_data_path

        active_configured = []

        # Helper to check if a token file contains real (non-dummy) credentials
        def _has_valid_token(filename: str) -> bool:
            p = app_data_path(filename)
            if not p.exists():
                return False
            try:
                import json

                data = json.loads(p.read_text(encoding="utf-8"))
                tok = str(data.get("token") or data.get("access_token") or "").strip()
                return bool(tok and tok != "dummy_token" and not tok.startswith("dummy"))
            except Exception:
                return False

        # m.Stock (Current active primary)
        if _has_valid_token("mstock.json") or (
            os.environ.get("MSTOCK_API_KEY") and os.environ.get("MSTOCK_CLIENT_CODE")
        ):
            active_configured.append("mstock (Mirae Asset)")
        # Fyers (Primary real-time data feed & options chain)
        if _has_valid_token("fyers.json") or os.environ.get("FYERS_APP_ID"):
            import importlib.util

            fyers_spec = importlib.util.find_spec("fyers_apiv3")

            fyers_importable = False

            if fyers_spec is not None:
                try:
                    import market.fyers_socket_patch  # noqa: F401 - ensure pkg_resources shim on Py3.13+
                    from fyers_apiv3 import fyersModel  # noqa: F401
                    from fyers_apiv3.FyersWebsocket import data_ws, order_ws, tbt_ws  # noqa: F401

                    fyers_importable = True

                except Exception:
                    fyers_importable = False

            if fyers_importable:
                tag = "Data API"

            elif fyers_spec is not None:
                tag = "Data API - DEPENDENCY ERROR: pip install aiohttp websocket-client aws-lambda-powertools setuptools"

            else:
                tag = "Data API - SDK MISSING: pip install fyers-apiv3"
            active_configured.append(f"fyers ({tag})")
        # Stoxkart (Planned standby/failover)
        if _has_valid_token("stoxkart.json") or os.environ.get("STOXKART_API_KEY"):
            active_configured.append("stoxkart (SMC Global)")
        # Flattrade (Planned ₹0 brokerage failover)
        if _has_valid_token("flattrade.json") or os.environ.get("FLATTRADE_API_KEY"):
            active_configured.append("flattrade (WallConnect)")

        # Any other broker only if explicitly configured
        for b_name, env_key in [
            ("zerodha", "KITE_API_KEY"),
            ("groww", "GROWW_API_KEY"),
            ("angelone", "ANGEL_API_KEY"),
            ("upstox", "UPSTOX_API_KEY"),
            ("shoonya", "SHOONYA_USER_ID"),
        ]:
            if _has_valid_token(f"{b_name}.json") or os.environ.get(env_key):
                active_configured.append(b_name)

        if active_configured:
            msg = f"Active configured: {', '.join(active_configured)} | Fallback: Mock Broker (Paper Mode)"
        else:
            msg = "No live brokers configured. Safe default: Mock Broker (Paper/Demo Mode Active)."

        checks.append(
            PreflightCheckResult(
                name="Configured Broker Integrations",
                status="PASS",
                message=msg,
                details={"active_brokers": active_configured, "paper_fallback": "mock"},
            )
        )
    except Exception as e:
        checks.append(
            PreflightCheckResult(
                name="Configured Broker Integrations",
                status="WARN",
                message=f"Broker discovery warning: {e}",
            )
        )

    # 9. Trading Mode & Safety Guardrails (OPS-01)
    from engine.modes import TradingMode, get_trading_mode

    mode_info = get_trading_mode()
    mode = mode_info.mode
    raw_mode = os.environ.get("TRADING_MODE", "PAPER").strip()
    trading_mode = mode.value

    allow_live = os.environ.get("ALLOW_LIVE_TRADING") == "1"
    live_qualified = os.environ.get("LIVE_EXECUTION_QUALIFIED") == "1"
    pilot_allow = os.environ.get("PILOT_ALLOW_LIVE_EXECUTION") == "1"
    acknowledged = os.environ.get("LIVE_EXECUTION_ACKNOWLEDGED") == "1"

    details = {
        "mode": trading_mode,
        "raw": raw_mode,
        "is_observe": mode_info.is_observe,
        "is_simulate": mode_info.is_simulate,
        "is_execute": mode_info.is_execute,
        "allow_live_trading": allow_live,
        "live_execution_qualified": live_qualified,
        "pilot_allow_live_execution": pilot_allow,
        "acknowledged": acknowledged,
    }

    if mode == TradingMode.OBSERVE:
        checks.append(
            PreflightCheckResult(
                name="Trading Mode Safety",
                status="PASS",
                message="OBSERVE (Demo Mode): Telemetry and read-only analysis with zero order placement.",
                details=details,
            )
        )
    elif mode == TradingMode.SIMULATE:
        checks.append(
            PreflightCheckResult(
                name="Trading Mode Safety",
                status="PASS",
                message="Safe Default: SIMULATE (Paper Mode). Simulated fills only — zero real capital risk.",
                details=details,
            )
        )
    else:  # TradingMode.EXECUTE
        is_gate_open = allow_live and live_qualified
        if not is_gate_open:
            healthy = False
            checks.append(
                PreflightCheckResult(
                    name="Trading Mode Safety",
                    status="FAIL",
                    message=(
                        f"EXECUTE (Live Mode) misconfigured: requires both ALLOW_LIVE_TRADING=1 "
                        f"and LIVE_EXECUTION_QUALIFIED=1 (current: ALLOW_LIVE_TRADING={int(allow_live)}, "
                        f"LIVE_EXECUTION_QUALIFIED={int(live_qualified)})."
                    ),
                    details=details,
                )
            )
        elif not acknowledged:
            healthy = False
            checks.append(
                PreflightCheckResult(
                    name="Trading Mode Safety",
                    status="WARN",
                    message="EXECUTE (Live Mode) ACTIVE with dual gates open. Requires LIVE_EXECUTION_ACKNOWLEDGED=1 for healthy preflight status.",
                    details=details,
                )
            )
        else:
            checks.append(
                PreflightCheckResult(
                    name="Trading Mode Safety",
                    status="WARN",
                    message="EXECUTE (Live Mode) fully acknowledged and active. Real capital order placement enabled.",
                    details=details,
                )
            )

    # 10. SEBI Retail Algo Compliance (-200 App ID, Static IP, 2FA Lifecycle)
    try:
        from market.compliance import run_sebi_live_preflight

        fyers_broker = None
        try:
            from brokers.session import get_all_brokers

            fyers_broker = (get_all_brokers() or {}).get("fyers")
        except Exception as exc_fb:
            logger.debug(f"[engine.preflight] Fyers broker lookup skipped: {exc_fb}")
            fyers_broker = None
        sebi_results = run_sebi_live_preflight(trading_mode=trading_mode, broker=fyers_broker)
        for sr in sebi_results:
            if sr.status == "FAIL" and mode == TradingMode.EXECUTE:
                healthy = False
            checks.append(
                PreflightCheckResult(
                    name=sr.name,
                    status=sr.status,  # type: ignore[arg-type]
                    message=sr.message,
                    details=sr.details,
                )
            )
    except Exception as exc_sebi:
        if mode == TradingMode.EXECUTE:
            healthy = False
        checks.append(
            PreflightCheckResult(
                name="SEBI Compliance Preflight",
                status="FAIL" if mode == TradingMode.EXECUTE else "WARN",
                message=f"SEBI compliance check error: {exc_sebi}",
            )
        )

    # 11. AI Providers & Model Configuration
    ai_provider = os.environ.get("AI_PROVIDER", "gemini")
    fast_provider = os.environ.get("AI_FAST_PROVIDER", ai_provider)
    deep_provider = os.environ.get("AI_DEEP_PROVIDER", ai_provider)

    checks.append(
        PreflightCheckResult(
            name="AI Routing Configuration",
            status="PASS",
            message=f"Primary: {ai_provider} | Fast: {fast_provider} | Deep: {deep_provider}",
            details={
                "primary": ai_provider,
                "fast": fast_provider,
                "deep": deep_provider,
            },
        )
    )

    # Masked Environment Summary
    keys_to_inspect = [
        "TRADING_MODE",
        "AI_PROVIDER",
        "AI_MODEL",
        "AI_FAST_PROVIDER",
        "AI_FAST_MODEL",
        "AI_DEEP_PROVIDER",
        "AI_DEEP_MODEL",
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
        "NVIDIA_API_KEY",
        "GROQ_API_KEY",
        "GROQ_MODEL",
        "OPENROUTER_API_KEY",
        "CEREBRAS_API_KEY",
        "SAMBANOVA_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "FYERS_APP_ID",
        "FYERS_SECRET_KEY",
        "FYERS_STATIC_IP",
        "KITE_API_KEY",
        "KITE_API_SECRET",
        "GROWW_API_KEY",
        "UPSTOX_API_KEY",
        "ALLOW_LIVE_TRADING",
        "LIVE_EXECUTION_QUALIFIED",
        "PILOT_ALLOW_LIVE_EXECUTION",
        "LIVE_EXECUTION_ACKNOWLEDGED",
    ]

    masked_env = {k: mask_secret(os.environ.get(k)) for k in keys_to_inspect}

    report = PreflightReport(
        healthy=healthy,
        mode=trading_mode,
        checks=checks,
        masked_env=masked_env,
    )
    with _preflight_cache_lock:
        _last_preflight_cache = (time.time(), report)

    return report
