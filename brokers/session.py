"""
brokers/session.py
──────────────────
Multi-broker session manager.

Supports logging into multiple brokers simultaneously (e.g. Zerodha + Groww)
and presenting a unified view of holdings, positions, and funds.

Usage:
    from brokers.session import login, connect_broker, get_broker, get_all_brokers

    # First login (sets the primary broker)
    broker = login()           # interactive choice
    broker = login("1")        # Zerodha
    broker = login("2")        # Groww

    # Connect a second broker (does NOT replace the primary)
    connect_broker("2")        # now both Zerodha + Groww are active

    # Single-broker access (primary)
    broker = get_broker()

    # All brokers (for aggregated views)
    all_brokers = get_all_brokers()   # {"zerodha": ..., "groww": ...}

    # Check if multiple brokers are connected
    if is_multi_broker():
        ...
"""

from __future__ import annotations

import logging
import os
import threading
import time
import webbrowser
from typing import Any, Optional

logger = logging.getLogger(__name__)

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table
from rich.text import Text

from .base import BrokerAPI
from .mock import MockBrokerAPI

# Lazy-import broker modules — their SDKs (kiteconnect, smartapi-python)
# are optional and may not be installed.  Imported on first use in _get_broker_class().
from config.credentials import get_credential

console = Console()

# ── Module state ──────────────────────────────────────────────
# All connected brokers, keyed by broker name (lowercase)
_brokers: dict[str, BrokerAPI] = {}

# The "primary" broker — used by get_broker() for single-broker commands
_primary_key: str = ""

# Role routing — two independent pointers, can point to the same broker.
# login()  sets both to the logged-in broker.
# connect() moves _exec_key to the newly connected broker.
# set_data_broker() / set_exec_broker() move each pointer independently.
_data_key: str = ""  # which broker supplies market data / quotes
_exec_key: str = ""  # which broker receives orders

# Human-readable names for display
_BROKER_NAMES = {
    "0": "mock",
    "demo": "mock",
    "mock": "mock",
    "1": "zerodha",
    "zerodha": "zerodha",
    "2": "groww",
    "groww": "groww",
    "3": "angelone",
    "angelone": "angelone",
    "angel": "angelone",
    "4": "upstox",
    "upstox": "upstox",
    "5": "fyers",
    "fyers": "fyers",
    "6": "stoxkart",
    "stoxkart": "stoxkart",
    "7": "shoonya",
    "shoonya": "shoonya",
    "finvasia": "shoonya",
    "8": "mstock",
    "mstock": "mstock",
    "m.stock": "mstock",
    "9": "kotak",
    "kotak": "kotak",
    "kotakneo": "kotak",
    "neo": "kotak",
    "10": "flattrade",
    "flattrade": "flattrade",
    "flat": "flattrade",
    "pi": "flattrade",
}

_BROKER_LABELS = {
    "mock": "[dim]Mock / Demo[/dim]",
    "zerodha": "[cyan]Zerodha (Kite)[/cyan]",
    "groww": "[green]Groww[/green]",
    "angelone": "[bold yellow]Angel One (SmartAPI)[/bold yellow]",
    "upstox": "[magenta]Upstox[/magenta]",
    "fyers": "[blue]Fyers[/blue]",
    "stoxkart": "[bold cyan]Stoxkart (SMC)[/bold cyan]",
    "shoonya": "[bold green]Shoonya (Finvasia)[/bold green]",
    "mstock": "[bold blue]m.Stock (Mirae Asset)[/bold blue]",
    "kotak": "[bold red]Kotak Neo[/bold red]",
    "flattrade": "[bold green]Flattrade (Pi)[/bold green]",
}

# Brokers that use TOTP auto-login (no browser redirect)
_TOTP_BROKERS = {"angelone", "stoxkart", "shoonya", "mstock", "kotak", "flattrade"}

# Broker menu display items (number, label, description)
_BROKER_MENU = [
    ("0", "Demo", "mock data, no credentials needed"),
    ("1", "Zerodha", "Kite Connect — redirect login"),
    ("2", "Groww", "OAuth2 — redirect login"),
    ("3", "Angel One", "SmartAPI — free, TOTP auto-login"),
    ("4", "Upstox", "API v3 — redirect login"),
    ("5", "Fyers", "API v3 — redirect login"),
    ("6", "Stoxkart", "SMC API — free, live data & execution"),
    ("7", "Shoonya", "Finvasia Noren API — TOTP, live data & execution"),
    ("8", "m.Stock", "Mirae Asset — free API, live data & execution"),
    ("9", "Kotak Neo", "Kotak Securities Neo API — TOTP, live data & execution"),
    ("10", "Flattrade", "Pi Connect API — TOTP, zero brokerage backup"),
]


# ── Public accessors ──────────────────────────────────────────


def register_broker(
    key: str, broker: BrokerAPI, *, primary: bool = False, role: str | None = None
) -> None:
    """
    Register an externally-created broker instance.

    Used by --no-broker mode to inject a MockBrokerAPI without going
    through the interactive login flow.

    Args:
        key:     Broker name (lowercase), e.g. "stoxkart", "fyers", "zerodha".
        broker:  Authenticated BrokerAPI instance.
        primary: If True, set as the primary broker.
        role:    Optional role: "data", "execution", or "both".
    """
    global _brokers, _primary_key, _data_key, _exec_key
    _brokers[key] = broker
    if primary or not _primary_key:
        _primary_key = key
    if role == "both" or (role is None and len(_brokers) == 1):
        _data_key = key
        _exec_key = key
    elif role == "data":
        _data_key = key
    elif role == "execution":
        _exec_key = key
    else:
        if not _data_key:
            _data_key = key
        if not _exec_key:
            _exec_key = key
    if role is not None:
        _explicit_role_locks.add(role)
        if role == "both":
            _explicit_role_locks.update(("data", "execution"))


def unregister_broker(key: str) -> None:
    """
    Remove a broker from the in-memory session registry.

    Called when a broker is disconnected via the web API (token file deleted).
    If the disconnected broker was primary and others are connected, the first
    remaining broker becomes the new primary.
    """
    global _brokers, _primary_key, _data_key, _exec_key, _last_auto_restore_attempt
    _brokers.pop(key, None)
    _last_auto_restore_attempt = 0.0
    if _primary_key == key:
        _primary_key = next(iter(_brokers), "")
    if _data_key == key:
        _data_key = _primary_key
    if _exec_key == key:
        _exec_key = _primary_key


_last_auto_restore_attempt: float = 0.0
_AUTO_RESTORE_COOLDOWN_SEC: float = 10.0
_session_watchdog_thread: Optional[threading.Thread] = None
_session_watchdog_lock = threading.Lock()


def _ensure_session_watchdog() -> None:
    """Spawns a resilient background watchdog to maintain broker connectivity."""
    global _session_watchdog_thread
    if (
        os.environ.get("CHANAKYA_TESTING") == "1"
        or "PYTEST_CURRENT_TEST" in os.environ
        or os.environ.get("DEPLOY_MODE") == "test"
    ):
        return
    with _session_watchdog_lock:
        if _session_watchdog_thread is None or not _session_watchdog_thread.is_alive():

            def _watchdog_loop():
                while True:
                    time.sleep(45.0)
                    try:
                        from brokers.flattrade import TOKEN_FILE as _FT_FLAT

                        ft_configured = bool(
                            os.path.exists(_FT_FLAT)
                            or os.environ.get("FLATTRADE_USER_ID")
                            or os.environ.get("FLATTRADE_API_KEY")
                        )
                        ft_missing_or_expired = ft_configured and (
                            "flattrade" not in _brokers
                            or not _brokers["flattrade"].is_authenticated()
                        )
                        needs_recover = (
                            not _brokers
                            or ft_missing_or_expired
                            or any(not b.is_authenticated() for b in _brokers.values() if b)
                        )
                        if needs_recover:
                            logger.info(
                                "[SessionWatchdog] Unauthenticated or missing standby broker detected. Auto-recovering..."
                            )
                            _try_auto_restore_sessions()
                    except Exception as e_wd:
                        logger.debug(f"[SessionWatchdog] Watchdog loop note: {e_wd}")

            _session_watchdog_thread = threading.Thread(
                target=_watchdog_loop, name="broker-session-watchdog", daemon=True
            )
            _session_watchdog_thread.start()


def _try_auto_restore_sessions() -> None:
    """Attempt to restore persisted broker sessions (Fyers, mStock, Shoonya, etc.)."""
    global _brokers, _primary_key, _data_key, _exec_key, _last_auto_restore_attempt
    if (
        os.environ.get("CHANAKYA_TESTING") == "1"
        or "PYTEST_CURRENT_TEST" in os.environ
        or os.environ.get("DEPLOY_MODE") == "test"
    ):
        return

    _ensure_session_watchdog()

    now = time.time()
    if (now - _last_auto_restore_attempt) < _AUTO_RESTORE_COOLDOWN_SEC and (
        not _brokers or all(b.is_authenticated() for b in _brokers.values() if b)
    ):
        return
    _last_auto_restore_attempt = now

    is_testing = bool(
        os.environ.get("CHANAKYA_TESTING") == "1"
        or "PYTEST_CURRENT_TEST" in os.environ
        or os.environ.get("DEPLOY_MODE") == "test"
    )

    # 0. Fyers (Primary Institutional Data & Execution Broker)
    if "fyers" not in _brokers or not _brokers["fyers"].is_authenticated():
        try:
            from brokers.fyers import FyersAPI, TOKEN_FILE as _FT

            if os.path.exists(_FT) or os.environ.get("FYERS_APP_ID"):
                b = _brokers.get("fyers") or FyersAPI()
                if b.is_authenticated():
                    is_first = not _brokers or _primary_key == "fyers"
                    register_broker(
                        "fyers", b, primary=is_first, role="both" if is_first else "data"
                    )
                    if not is_testing:
                        try:
                            threading.Thread(
                                target=_start_websocket, args=(b,), daemon=True
                            ).start()
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[brokers.session] Non-fatal exception suppressed: {e_suppressed}"
                            )
        except Exception as e_suppressed:
            logger.debug(f"[brokers.session] Non-fatal exception suppressed: {e_suppressed}")

    from config.constants import is_legacy_brokers_enabled

    _legacy_ok = is_legacy_brokers_enabled()

    # 1. m.Stock (only if legacy brokers explicitly opted in AND ENABLE_MSTOCK=1)
    if _legacy_ok and os.environ.get("ENABLE_MSTOCK", "0") == "1" and "mstock" not in _brokers:
        try:
            from brokers.mstock import MStockAPI, TOKEN_FILE as _MT

            if os.path.exists(_MT) and (
                os.environ.get("MSTOCK_API_KEY") or os.environ.get("MSTOCK_CLIENT_CODE")
            ):
                b = MStockAPI()
                if b.is_authenticated():
                    is_first = not _brokers
                    register_broker(
                        "mstock", b, primary=is_first, role="both" if is_first else None
                    )
                    if not is_testing:
                        try:
                            threading.Thread(
                                target=_start_websocket, args=(b,), daemon=True
                            ).start()
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[brokers.session] Non-fatal exception suppressed: {e_suppressed}"
                            )
        except Exception as e_suppressed:
            logger.debug(f"[brokers.session] Non-fatal exception suppressed: {e_suppressed}")

    # 2. Shoonya (gated behind CHANAKYA_ENABLE_LEGACY_BROKERS=1)
    if _legacy_ok and "shoonya" not in _brokers:
        try:
            from brokers.shoonya import ShoonyaAPI, TOKEN_FILE as _ST

            if os.path.exists(_ST):
                b = ShoonyaAPI()
                if b.is_authenticated():
                    is_first = not _brokers
                    register_broker(
                        "shoonya", b, primary=is_first, role="both" if is_first else None
                    )
                    if not is_testing:
                        try:
                            threading.Thread(
                                target=_start_websocket, args=(b,), daemon=True
                            ).start()
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[brokers.session] Non-fatal exception suppressed: {e_suppressed}"
                            )
        except Exception as e_suppressed:
            logger.debug(f"[brokers.session] Non-fatal exception suppressed: {e_suppressed}")

    # 3. Kotak Neo (gated behind CHANAKYA_ENABLE_LEGACY_BROKERS=1)
    if _legacy_ok and "kotak" not in _brokers:
        try:
            from brokers.kotak import KotakNeoAPI, TOKEN_FILE as _KT

            if os.path.exists(_KT):
                b = KotakNeoAPI()
                if b.is_authenticated():
                    is_first = not _brokers
                    register_broker("kotak", b, primary=is_first, role="both" if is_first else None)
                    if not is_testing:
                        try:
                            threading.Thread(
                                target=_start_websocket, args=(b,), daemon=True
                            ).start()
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[brokers.session] Non-fatal exception suppressed: {e_suppressed}"
                            )
        except Exception as e_suppressed:
            logger.debug(f"[brokers.session] Non-fatal exception suppressed: {e_suppressed}")

    # 4. Flattrade (Secondary Backup Broker)
    if "flattrade" not in _brokers or not _brokers["flattrade"].is_authenticated():
        try:
            from brokers.flattrade import FlattradeAPI, TOKEN_FILE as _FT_FLAT

            if (
                os.path.exists(_FT_FLAT)
                or os.environ.get("FLATTRADE_API_KEY")
                or os.environ.get("FLATTRADE_USER_ID")
            ):
                b = _brokers.get("flattrade") or FlattradeAPI()
                if b.is_authenticated():
                    is_first = not _brokers
                    register_broker(
                        "flattrade", b, primary=is_first, role="both" if is_first else None
                    )
                    if not is_testing:
                        try:
                            threading.Thread(
                                target=_start_websocket, args=(b,), daemon=True
                            ).start()
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[brokers.session] Non-fatal exception suppressed: {e_suppressed}"
                            )
        except Exception as e_suppressed:
            logger.debug(f"[brokers.session] Non-fatal exception suppressed: {e_suppressed}")

    apply_env_broker_roles()


def get_broker() -> BrokerAPI:
    """Return the primary broker. Raises if login() has not been called."""
    if (
        not _primary_key
        or _primary_key not in _brokers
        or not _brokers[_primary_key].is_authenticated()
    ):
        _try_auto_restore_sessions()
    if not _primary_key or _primary_key not in _brokers:
        from .exceptions import BrokerAuthError

        raise BrokerAuthError(
            "No broker is connected. Run the 'login' command to connect your broker.",
            broker="SESSION",
            error_code="NOT_LOGGED_IN",
        )
    primary = _brokers[_primary_key]
    if not primary.is_authenticated():
        for key, alt in _brokers.items():
            if key != _primary_key and alt.is_authenticated():
                logger.info(
                    f"[brokers.session] Primary broker '{_primary_key}' unauthenticated. Serving healthy '{key}' fallback."
                )
                return alt
    return primary


def get_all_brokers() -> dict[str, BrokerAPI]:
    """Return all connected broker instances, keyed by broker name."""
    if not _brokers:
        _try_auto_restore_sessions()
    return dict(_brokers)


def get_registered_brokers() -> dict[str, BrokerAPI]:
    """Return currently registered brokers from in-memory session registry without auto-restore."""
    return dict(_brokers)


def is_multi_broker() -> bool:
    """True if more than one broker is currently connected."""
    return len(_brokers) > 1


# ── Role-based routing ───────────────────────────────────────────
# Two independent pointers — can point to the same broker ("both").
# Moving one never affects the other.


_explicit_role_locks: set[str] = set()


def apply_env_broker_roles(force: bool = True) -> None:
    """
    Apply DATA_BROKER and EXEC_BROKER environment overrides if configured.
    Enables zero-touch institutional dual-broker division of labor:
      - DATA_BROKER=fyers (Quotes, historical charts, and standard WebSocket streaming)
      - EXEC_BROKER=flattrade (Zero-brokerage execution order routing and session tick stream)
    """
    global _data_key, _exec_key
    if force or "execution" not in _explicit_role_locks:
        preferred_exec = os.environ.get("EXEC_BROKER") or os.environ.get("EXECUTION_BROKER")
        if preferred_exec:
            canon_exec = _BROKER_NAMES.get(
                preferred_exec.strip().lower(), preferred_exec.strip().lower()
            )
            if canon_exec in _brokers:
                _exec_key = canon_exec
                logger.info(
                    f"[brokers.session] Execution broker bound to '{canon_exec}' via environment override."
                )

    if force or "data" not in _explicit_role_locks:
        preferred_data = os.environ.get("DATA_BROKER") or os.environ.get("MARKET_DATA_BROKER")
        if preferred_data:
            canon_data = _BROKER_NAMES.get(
                preferred_data.strip().lower(), preferred_data.strip().lower()
            )
            if canon_data in _brokers:
                _data_key = canon_data
                logger.info(
                    f"[brokers.session] Data broker bound to '{canon_data}' via environment override."
                )


def get_broker_role(key: str) -> str:
    """Return the display role for a broker: 'data', 'execution', 'both', or ''."""
    is_data = key == _data_key
    is_exec = key == _exec_key
    if is_data and is_exec:
        return "both"
    if is_data:
        return "data"
    if is_exec:
        return "execution"
    return ""  # connected but not currently routed


def set_broker_role(key: str, role: str) -> None:
    """Set a broker's role by moving the data/exec pointers.

    role must be 'data', 'execution', or 'both'.
    'data'      — _data_key = key; _exec_key cleared if it was pointing here
    'execution' — _exec_key = key; _data_key cleared if it was pointing here
    'both'      — both pointers set to key
    """
    global _data_key, _exec_key
    if role not in ("data", "execution", "both"):
        raise ValueError(f"Invalid role {role!r}. Must be 'data', 'execution', or 'both'.")
    _explicit_role_locks.update(("data", "execution"))
    if role in ("data", "both"):
        _data_key = key
    elif _data_key == key:
        # Explicitly NOT a data broker — clear if it was pointing here
        _data_key = ""
    if role in ("execution", "both"):
        _exec_key = key
    elif _exec_key == key:
        # Explicitly NOT an exec broker — clear if it was pointing here
        _exec_key = ""


def get_data_broker() -> BrokerAPI:
    """Return the current data broker. Falls back to primary if no explicit data broker."""
    if not _brokers:
        _try_auto_restore_sessions()
    apply_env_broker_roles(force=False)
    if _data_key and _data_key in _brokers:
        return _brokers[_data_key]
    return get_broker()


def get_data_broker_key() -> str:
    """Return the selected data-provider key without exposing mutable state."""
    if not _brokers:
        _try_auto_restore_sessions()
    apply_env_broker_roles(force=False)
    if _data_key and _data_key in _brokers:
        return _data_key
    return _primary_key


_STANDBY_READ_PREFERENCE: tuple[str, ...] = (
    "flattrade",
    "shoonya",
    "upstox",
    "zerodha",
    "angelone",
    "kotak",
    "groww",
    "stoxkart",
    "mstock",
)


def get_standby_data_brokers() -> dict[str, BrokerAPI]:
    """Return authenticated, non-mock secondary brokers ordered for read-only offload/failover."""
    pri_key = get_data_broker_key() or "fyers"
    all_connected = get_all_brokers() or {}
    ordered: dict[str, BrokerAPI] = {}

    def _eligible(key: str, broker: Any) -> bool:
        if key == pri_key or not broker or getattr(broker, "_is_mock", False):
            return False
        try:
            if hasattr(broker, "is_authenticated") and not broker.is_authenticated():
                return False
        except Exception as exc_auth:
            logger.debug("[Session] Standby auth check skipped for %s: %s", key, exc_auth)
            return False
        return True

    for pref in _STANDBY_READ_PREFERENCE:
        b = all_connected.get(pref)
        if _eligible(pref, b):
            ordered[pref] = b
    for k, b in all_connected.items():
        if k not in ordered and _eligible(k, b):
            ordered[k] = b
    return ordered


def get_execution_broker() -> BrokerAPI:
    """Return the current execution broker. Rejects data-only primary fallback (BRK-17)."""
    if not _brokers:
        _try_auto_restore_sessions()
    apply_env_broker_roles(force=False)
    if _exec_key and _exec_key in _brokers:
        return _brokers[_exec_key]
    # Explicit role validation: never silently fall back to an unrelated/alternate broker
    if _primary_key and _data_key == _primary_key and not _exec_key:
        raise RuntimeError(
            f"Execution broker not available: Primary broker '{_primary_key}' is configured for role 'data' only."
        )
    if _exec_key and _exec_key not in _brokers:
        raise RuntimeError(
            f"Execution broker '{_exec_key}' is configured but not authenticated/connected."
        )
    if _primary_key and _primary_key in _brokers:
        prim = _brokers[_primary_key]
        if prim.is_authenticated():
            return prim
        raise RuntimeError(
            f"Execution broker not available: Primary broker '{_primary_key}' is not authenticated."
        )
    raise RuntimeError("Execution broker not available: No authenticated execution broker.")


def get_execution_broker_key() -> str:
    """Return the selected execution-provider key without exposing mutable state."""
    if not _brokers:
        _try_auto_restore_sessions()
    if _exec_key and _exec_key in _brokers:
        return _exec_key
    return _primary_key


def auto_assign_roles() -> bool:
    """Deprecated compatibility hook; roles are always an explicit user choice.

    A newly connected broker must never silently become the execution route.
    Keeping this no-op avoids surprising existing callers while removing the
    previous hard-coded Fyers/Zerodha policy.
    """
    return False


def list_connected_brokers() -> None:
    """Pretty-print a table of all connected brokers with role routing."""
    if not _brokers:
        console.print("[dim]No brokers connected. Run 'login' to connect.[/dim]")
        return

    _ROLE_STYLES = {
        "data": "[bold blue]DATA[/bold blue]",
        "execution": "[bold yellow]EXEC[/bold yellow]",
        "both": "[bold green]BOTH[/bold green]",
        "": "[dim]—[/dim]",
    }

    t = Table(title="Connected Brokers", show_header=True, header_style="bold cyan")
    t.add_column("Broker", style="bold")
    t.add_column("Role", style="dim")
    t.add_column("Account", style="white")
    t.add_column("Cash", justify="right")

    for key, broker in _brokers.items():
        role = get_broker_role(key)
        role_display = _ROLE_STYLES.get(role, role)
        try:
            profile = broker.get_profile()
            funds = broker.get_funds()
            t.add_row(
                _BROKER_LABELS.get(key, key.title()),
                role_display,
                f"{profile.name} ({profile.user_id})",
                f"[green]₹{funds.available_cash:,.0f}[/green]",
            )
        except Exception as e:
            t.add_row(
                _BROKER_LABELS.get(key, key.title()),
                role_display,
                str(e)[:40],
                "—",
            )

    console.print()
    console.print(t)

    # Footer: show the two independent routing pointers
    data_label = _data_key.title() if _data_key else "none"
    exec_label = _exec_key.title() if _exec_key else "none"
    console.print(
        f"  [dim]Data:[/dim] [bold]{data_label}[/bold]"
        f"  [dim]Execution:[/dim] [bold]{exec_label}[/bold]"
    )
    console.print()


def set_data_broker(key: str) -> None:
    """Move the data pointer to this broker. Execution pointer is unchanged."""
    global _data_key, _exec_key
    key = _BROKER_NAMES.get(key.lower(), key.lower())
    if key not in _brokers:
        console.print(f"[dim]{key.title()} not connected — starting login…[/dim]")
        saved_exec = _exec_key  # login() sets both pointers; preserve exec
        login(key)
        _exec_key = saved_exec  # restore — only data should change
    if key not in _brokers:
        console.print(f"[red]Could not connect {key.title()}.[/red]")
        return
    _explicit_role_locks.add("data")
    _data_key = key
    if key == "shoonya":
        try:
            from market.streaming import start_shoonya_stream

            start_shoonya_stream(_brokers[key])
        except Exception as exc:
            console.print(f"[yellow]Shoonya stream is not active yet: {exc}[/yellow]")
    console.print(f"[green]✓ Data broker → {key.title()}[/green]")


def set_exec_broker(key: str) -> None:
    """Move the execution pointer to this broker. Data pointer is unchanged."""
    global _exec_key, _data_key
    key = _BROKER_NAMES.get(key.lower(), key.lower())
    if key not in _brokers:
        console.print(f"[dim]{key.title()} not connected — starting login…[/dim]")
        saved_data = _data_key  # login() sets both pointers; preserve data
        login(key)
        _data_key = saved_data  # restore — only exec should change
    if key not in _brokers:
        console.print(f"[red]Could not connect {key.title()}.[/red]")
        return
    _explicit_role_locks.add("execution")
    _exec_key = key
    console.print(f"[green]✓ Execution broker → {key.title()}[/green]")


# ── Internal helpers ──────────────────────────────────────────


def _make_broker(choice: str) -> tuple[str, BrokerAPI]:
    """Instantiate the right broker. Returns (broker_key, broker_instance)."""
    key = _BROKER_NAMES.get(choice.lower())
    if key is None:
        console.print(f"[red]Unknown broker choice: {choice!r}[/red]")
        raise SystemExit(1)

    if key == "mock":
        broker = MockBrokerAPI()
        broker.complete_login()
        return key, broker

    elif key == "zerodha":
        from .zerodha import ZerodhaAPI

        api_key = get_credential("KITE_API_KEY", "Zerodha API Key", secret=False)
        api_secret = get_credential("KITE_API_SECRET", "Zerodha API Secret", secret=True)
        return key, ZerodhaAPI(api_key=api_key, api_secret=api_secret)

    elif key == "groww":
        from .groww import GrowwAPI

        from config.constants import get_broker_callback_url

        client_id = get_credential("GROWW_CLIENT_ID", "Groww Client ID", secret=False)
        client_secret = get_credential("GROWW_CLIENT_SECRET", "Groww Client Secret", secret=True)
        redirect_uri = get_broker_callback_url("groww")
        return key, GrowwAPI(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
        )

    elif key == "angelone":
        from .angelone import AngelOneAPI

        api_key = get_credential("ANGEL_API_KEY", "Angel One API Key", secret=False)
        client_code = get_credential(
            "ANGEL_CLIENT_CODE", "Angel One Client Code (Login ID)", secret=False
        )
        password = get_credential("ANGEL_PASSWORD", "Angel One Trading Password", secret=True)
        totp_secret = get_credential(
            "ANGEL_TOTP_SECRET", "Angel One TOTP Secret", secret=True, required=False
        )
        return key, AngelOneAPI(
            api_key=api_key,
            client_code=client_code,
            password=password,
            totp_secret=totp_secret,
        )

    elif key == "upstox":
        from .upstox import UpstoxAPI
        from config.constants import get_broker_callback_url

        api_key = get_credential("UPSTOX_API_KEY", "Upstox API Key", secret=False)
        api_secret = get_credential("UPSTOX_API_SECRET", "Upstox API Secret", secret=True)
        redirect_uri = get_broker_callback_url("upstox")
        return key, UpstoxAPI(
            api_key=api_key,
            api_secret=api_secret,
            redirect_uri=redirect_uri,
        )

    elif key == "stoxkart":
        from .stoxkart import StoxkartAPI

        api_key = get_credential(
            "STOXKART_API_KEY", "Stoxkart API Key", secret=False, required=False
        )
        api_secret = get_credential(
            "STOXKART_API_SECRET", "Stoxkart API Secret", secret=True, required=False
        )
        client_code = get_credential(
            "STOXKART_CLIENT_CODE", "Stoxkart Client Code (Login ID)", secret=False, required=False
        )
        password = get_credential(
            "STOXKART_PASSWORD", "Stoxkart Trading Password", secret=True, required=False
        )
        totp_secret = get_credential(
            "STOXKART_TOTP_SECRET", "Stoxkart TOTP Secret", secret=True, required=False
        )
        return key, StoxkartAPI(
            api_key=api_key,
            api_secret=api_secret,
            client_code=client_code,
            password=password,
            totp_secret=totp_secret,
        )

    elif key == "shoonya":
        from .shoonya import ShoonyaAPI

        return key, ShoonyaAPI(
            user_id=get_credential("SHOONYA_USER_ID", "Shoonya User ID", secret=False),
            password=get_credential("SHOONYA_PASSWORD", "Shoonya Password", secret=True),
            api_key=get_credential("SHOONYA_API_KEY", "Shoonya API Key", secret=True),
            vendor_code=get_credential("SHOONYA_VENDOR_CODE", "Shoonya Vendor Code", secret=False),
            totp_secret=get_credential(
                "SHOONYA_TOTP_SECRET", "Shoonya TOTP Secret (Base32)", secret=True
            ),
            imei=os.environ.get("SHOONYA_IMEI", "chanakya-trade"),
        )

    elif key == "mstock":
        from .mstock import MStockAPI

        return key, MStockAPI(
            api_key=get_credential(
                "MSTOCK_API_KEY", "m.Stock API Key", secret=False, required=False
            ),
            api_secret=get_credential(
                "MSTOCK_API_SECRET", "m.Stock API Secret", secret=True, required=False
            ),
            client_code=get_credential(
                "MSTOCK_CLIENT_CODE", "m.Stock Client Code", secret=False, required=False
            ),
            password=get_credential(
                "MSTOCK_PASSWORD", "m.Stock Trading Password", secret=True, required=False
            ),
            totp_secret=get_credential(
                "MSTOCK_TOTP_SECRET", "m.Stock TOTP Secret", secret=True, required=False
            ),
            redirect_uri=get_broker_callback_url("mstock"),
        )

    elif key == "kotak":
        from .kotak import KotakNeoAPI

        return key, KotakNeoAPI(
            consumer_key=get_credential(
                "KOTAK_CONSUMER_KEY", "Kotak Neo Consumer Key", secret=False, required=False
            ),
            consumer_secret=get_credential(
                "KOTAK_CONSUMER_SECRET", "Kotak Neo Consumer Secret", secret=True, required=False
            ),
            mobile_number=get_credential(
                "KOTAK_MOBILE_NUMBER", "Kotak Neo Mobile Number", secret=False, required=False
            ),
            ucc=get_credential(
                "KOTAK_UCC", "Kotak Neo Client Code (UCC)", secret=False, required=False
            ),
            password=get_credential(
                "KOTAK_PASSWORD", "Kotak Neo Password", secret=True, required=False
            ),
            totp_secret=get_credential(
                "KOTAK_TOTP_SECRET", "Kotak Neo TOTP Secret", secret=True, required=False
            ),
            mpin=get_credential("KOTAK_MPIN", "Kotak Neo MPIN", secret=True, required=False),
            environment=os.environ.get("KOTAK_ENVIRONMENT", "prod"),
        )

    elif key == "flattrade":
        from .flattrade import FlattradeAPI

        return key, FlattradeAPI(
            user_id=get_credential(
                "FLATTRADE_USER_ID", "Flattrade User ID / UCC", secret=False, required=False
            ),
            password=get_credential(
                "FLATTRADE_PASSWORD", "Flattrade Password", secret=True, required=False
            ),
            totp_secret=get_credential(
                "FLATTRADE_TOTP_SECRET",
                "Flattrade TOTP Secret (Base32)",
                secret=True,
                required=False,
            ),
            api_key=get_credential(
                "FLATTRADE_API_KEY", "Flattrade API Key", secret=True, required=False
            ),
            api_secret=get_credential(
                "FLATTRADE_API_SECRET", "Flattrade API Secret", secret=True, required=False
            ),
        )

    else:  # fyers
        from .fyers import FyersAPI
        from config.constants import get_broker_callback_url

        app_id = get_credential("FYERS_APP_ID", "Fyers App ID", secret=False)
        secret_key = get_credential("FYERS_SECRET_KEY", "Fyers Secret Key", secret=True)
        redirect_uri = get_broker_callback_url("fyers")
        # Auto-login credentials (optional — headless TOTP flow, no browser needed)
        fy_id = (
            get_credential(
                "FYERS_FY_ID",
                "Fyers Client Login ID (for auto-login)",
                secret=False,
                required=False,
            )
            or ""
        )
        totp_secret = (
            get_credential(
                "FYERS_TOTP_SECRET",
                "Fyers TOTP Secret (for auto-login)",
                secret=True,
                required=False,
            )
            or ""
        )
        pin = (
            get_credential(
                "FYERS_PIN", "Fyers Trading PIN (for auto-login)", secret=True, required=False
            )
            or ""
        )
        return key, FyersAPI(
            app_id=app_id,
            secret_key=secret_key,
            redirect_uri=redirect_uri,
            fy_id=fy_id,
            totp_secret=totp_secret,
            pin=pin,
        )


def _is_sidecar_running(port: int) -> bool:
    """Check if the FastAPI sidecar is already running on this port."""
    import urllib.request

    try:
        r = urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2)
        return r.status == 200
    except Exception:
        return False


def _poll_sidecar_auth(broker_key: str, port: int, timeout: int = 180) -> dict[str, str] | None:
    """
    Poll the sidecar's /api/status until the broker shows authenticated.
    Returns a sentinel dict {"_sidecar": "true"} on success, None on timeout.
    The caller uses this to know the sidecar handled the OAuth.
    """
    import json
    import time
    import urllib.request

    # Map session keys to status keys
    _STATUS_KEYS = {
        "fyers": "fyers",
        "zerodha": "zerodha",
        "groww": "groww",
        "angelone": "angel_one",
        "upstox": "upstox",
        "stoxkart": "stoxkart",
        "shoonya": "shoonya",
        "mstock": "mstock",
        "kotak": "kotak",
    }
    status_key = _STATUS_KEYS.get(broker_key, broker_key)
    deadline = time.time() + timeout

    while time.time() < deadline:
        try:
            r = urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=3)
            data = json.loads(r.read())
            broker_status = data.get(status_key, {})
            if broker_status.get("authenticated"):
                return {"_sidecar": "true"}
        except Exception as e_suppressed:
            logger.debug(f"[brokers.session] Non-fatal exception suppressed: {e_suppressed}")
        time.sleep(2)

    return None


def _oauth_local_server(
    port: int,
    path: str,
    *param_names: str,
    timeout: int = 180,
) -> dict[str, str] | None:
    """
    Bind a temporary HTTP server on 127.0.0.1:port, wait for ONE GET request
    to `path`, extract query params listed in `param_names`, then shut down.

    Returns a dict of {param: value} on success, or None if the port is
    already in use (fall back to manual paste) or the timeout is reached.

    The browser gets a "Login successful — close this tab" page.
    """
    import queue
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs, urlparse

    result: queue.Queue[dict | None] = queue.Queue()
    _SUCCESS_HTML = (
        b"<!DOCTYPE html><html><head><meta charset=utf-8>"
        b"<style>body{font-family:sans-serif;text-align:center;padding:4em;color:#1a1a1a}"
        b"h2{color:#16a34a}</style></head><body>"
        b"<h2>&#10003; Login successful</h2>"
        b"<p>You can close this tab and return to the terminal.</p>"
        b"</body></html>"
    )

    _done = threading.Event()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # silence access log
            pass

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == path:
                qs = parse_qs(parsed.query)
                values = {p: (qs.get(p) or [""])[0] for p in param_names}
                result.put(values)
                _done.set()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(_SUCCESS_HTML)))
                self.end_headers()
                self.wfile.write(_SUCCESS_HTML)
            else:
                # Stray request (favicon, pre-flight, etc.) — respond and keep waiting
                self.send_response(204)
                self.end_headers()

    try:
        server = HTTPServer(("127.0.0.1", port), _Handler)
        server.timeout = 1  # handle_request poll interval
    except OSError:
        return None  # port busy → fall back to manual paste

    def _serve():
        try:
            # Loop until the correct callback path is hit or the caller gives up
            while not _done.is_set():
                server.handle_request()
        finally:
            server.server_close()

    threading.Thread(target=_serve, daemon=True).start()

    try:
        values = result.get(timeout=timeout)
        return values
    except queue.Empty:
        _done.set()  # stop the server loop
        return None


def _recreate_broker_from_token(key: str):
    """Re-create a broker instance from its saved token file or headless credentials."""
    try:
        from config.credentials import get_credential

        if key == "fyers":
            from brokers.fyers import FyersAPI, TOKEN_FILE

            has_fyers_cred = TOKEN_FILE.exists() or bool(
                get_credential("FYERS_APP_ID", secret=False, required=False)
                or os.environ.get("FYERS_APP_ID")
            )
            if has_fyers_cred:
                b = FyersAPI(
                    get_credential("FYERS_APP_ID", secret=False, required=False)
                    or os.environ.get("FYERS_APP_ID", ""),
                    get_credential("FYERS_SECRET_KEY", secret=True, required=False)
                    or os.environ.get("FYERS_SECRET_KEY", ""),
                    redirect_uri=get_credential("FYERS_REDIRECT_URL", secret=False, required=False)
                    or os.environ.get("FYERS_REDIRECT_URL", ""),
                    fy_id=get_credential("FYERS_FY_ID", secret=False, required=False)
                    or os.environ.get("FYERS_FY_ID", ""),
                    totp_secret=get_credential("FYERS_TOTP_SECRET", secret=True, required=False)
                    or os.environ.get("FYERS_TOTP_SECRET", ""),
                    pin=get_credential("FYERS_PIN", secret=True, required=False)
                    or os.environ.get("FYERS_PIN", ""),
                )
                if b.is_authenticated():
                    return b
        elif key == "zerodha":
            from brokers.zerodha import ZerodhaAPI, TOKEN_FILE

            if TOKEN_FILE.exists():
                b = ZerodhaAPI(
                    get_credential("KITE_API_KEY", secret=False, required=False)
                    or os.environ.get("KITE_API_KEY", ""),
                    get_credential("KITE_API_SECRET", secret=True, required=False)
                    or os.environ.get("KITE_API_SECRET", ""),
                )
                if b.is_authenticated():
                    return b
        elif key == "upstox":
            from brokers.upstox import UpstoxAPI, TOKEN_FILE
            from config.constants import get_broker_callback_url

            if TOKEN_FILE.exists():
                b = UpstoxAPI(
                    api_key=get_credential("UPSTOX_API_KEY", secret=False, required=False)
                    or os.environ.get("UPSTOX_API_KEY", ""),
                    api_secret=get_credential("UPSTOX_API_SECRET", secret=True, required=False)
                    or os.environ.get("UPSTOX_API_SECRET", ""),
                    redirect_uri=get_broker_callback_url("upstox"),
                )
                if b.is_authenticated():
                    return b
        elif key == "groww":
            from brokers.groww import GrowwAPI, TOKEN_FILE
            from config.constants import get_broker_callback_url

            if TOKEN_FILE.exists():
                b = GrowwAPI(
                    client_id=get_credential("GROWW_CLIENT_ID", secret=False, required=False)
                    or os.environ.get("GROWW_CLIENT_ID", ""),
                    client_secret=get_credential("GROWW_CLIENT_SECRET", secret=True, required=False)
                    or os.environ.get("GROWW_CLIENT_SECRET", ""),
                    redirect_uri=get_broker_callback_url("groww"),
                )
                if b.is_authenticated():
                    return b
        elif key == "angelone":
            from brokers.angelone import AngelOneAPI, TOKEN_FILE

            if TOKEN_FILE.exists():
                b = AngelOneAPI(
                    api_key=get_credential("ANGEL_API_KEY", secret=False, required=False)
                    or os.environ.get("ANGEL_API_KEY", ""),
                    client_code=get_credential("ANGEL_CLIENT_CODE", secret=False, required=False)
                    or os.environ.get("ANGEL_CLIENT_CODE", ""),
                    password=get_credential("ANGEL_PASSWORD", secret=True, required=False)
                    or os.environ.get("ANGEL_PASSWORD", ""),
                    totp_secret=get_credential("ANGEL_TOTP_SECRET", secret=True, required=False)
                    or os.environ.get("ANGEL_TOTP_SECRET", ""),
                )
                if b.is_authenticated():
                    return b
        elif key == "stoxkart":
            from brokers.stoxkart import StoxkartAPI, TOKEN_FILE

            if TOKEN_FILE.exists():
                b = StoxkartAPI()
                if b.is_authenticated():
                    return b
        elif key == "shoonya":
            from brokers.shoonya import ShoonyaAPI, TOKEN_FILE

            if TOKEN_FILE.exists():
                b = ShoonyaAPI()
                if b.is_authenticated():
                    return b
        elif key == "mstock":
            from brokers.mstock import MStockAPI, TOKEN_FILE

            if TOKEN_FILE.exists() and (
                os.environ.get("MSTOCK_API_KEY", "").strip()
                and os.environ.get("MSTOCK_CLIENT_CODE", "").strip()
            ):
                b = MStockAPI()
                if b.is_authenticated():
                    return b
        elif key == "kotak":
            from brokers.kotak import KotakNeoAPI, TOKEN_FILE

            if TOKEN_FILE.exists():
                b = KotakNeoAPI()
                if b.is_authenticated():
                    return b
        elif key == "flattrade":
            from brokers.flattrade import FlattradeAPI, TOKEN_FILE

            has_flat_cred = TOKEN_FILE.exists() or bool(
                get_credential("FLATTRADE_USER_ID", secret=False, required=False)
                or os.environ.get("FLATTRADE_USER_ID")
            )
            if has_flat_cred:
                b = FlattradeAPI()
                if b.is_authenticated():
                    return b
    except Exception as e_suppressed:
        logger.debug(f"[brokers.session] Non-fatal exception suppressed: {e_suppressed}")
    return None


def _do_auth(key: str, broker: BrokerAPI) -> BrokerAPI:
    """Run the auth flow for a broker. TOTP brokers auto-login; others use browser redirect.
    Returns the (possibly recreated) broker instance."""
    from urllib.parse import urlparse

    # Automated TOTP login — no browser redirect needed
    # (Angel One, Stoxkart, Shoonya, mStock, Kotak, and Fyers when TOTP+PIN are configured)
    has_fyers_autologin = (
        key == "fyers"
        and bool(getattr(broker, "_fy_id", None))
        and bool(getattr(broker, "_totp_secret", None))
        and bool(getattr(broker, "_pin", None))
    )
    if key in _TOTP_BROKERS or has_fyers_autologin:
        console.print(
            f"\n[bold cyan]🔐 Logging in to {key.title()} via credentials/TOTP…[/bold cyan]"
        )
        if hasattr(broker, "complete_login"):
            broker.complete_login()
        elif hasattr(broker, "authenticate"):
            broker.authenticate()
        return broker

    login_url = broker.get_login_url()
    console.print(f"\n[bold cyan]🌐 Opening login page for {key.title()}…[/bold cyan]")
    console.print(f"   URL: [link={login_url}]{login_url}[/link]\n")

    # ── Per-broker OAuth config ───────────────────────────────────
    from config.constants import get_broker_callback_url

    redirect = get_broker_callback_url(key)
    _path = urlparse(redirect).path
    _port = urlparse(redirect).port or 8765

    if key == "fyers":
        _params = ("auth_code",)
    elif key == "zerodha":
        _params = ("request_token",)
    elif key == "mstock":
        _params = ("token", "auth_token", "jwt", "request_token", "code")
    else:  # groww, upstox
        _params = ("code",)

    # Start local callback listener BEFORE opening the browser so we never
    # miss the redirect even on very fast connections.
    # If the sidecar is already running on the same port, the local server
    # can't bind — use the sidecar's callback instead (poll /api/status).
    console.print("[dim]  Waiting for browser login (up to 3 minutes)…[/dim]")
    webbrowser.open(login_url)

    captured = _oauth_local_server(_port, _path, *_params, timeout=180)

    # If local server failed (port busy = sidecar running), poll the sidecar
    if captured is None and _is_sidecar_running(_port):
        console.print("[dim]  Sidecar detected — waiting for OAuth via sidecar…[/dim]")
        captured = _poll_sidecar_auth(key, _port, timeout=180)

    if captured and "_sidecar" in captured:
        # ── Sidecar handled OAuth — token file saved, re-init broker ──
        console.print("[green]  ✓ Broker authenticated via sidecar.[/green]")
        # Re-create the broker from the saved token file
        new_broker = _recreate_broker_from_token(key)
        if new_broker is None:
            console.print("[yellow]  Token file not found — try again.[/yellow]")
            return broker
        return new_broker
    elif captured:
        # ── Auto-captured ─────────────────────────────────────────
        console.print("[dim]  Auth code received automatically.[/dim]")
        if key == "fyers":
            broker.complete_login(auth_code=captured["auth_code"])
        elif key == "zerodha":
            broker.complete_login(request_token=captured["request_token"])
        elif key == "mstock":
            t_val = (
                captured.get("token")
                or captured.get("auth_token")
                or captured.get("jwt")
                or captured.get("code")
                or captured.get("request_token")
                or ""
            )
            broker.complete_login(token=t_val)
        else:  # groww / upstox
            broker.complete_login(auth_code=captured["code"])
    else:
        # ── Fallback: port busy or timed out — manual paste ───────
        console.print(
            "[yellow]  Could not auto-capture the code (port busy or timed out).[/yellow]\n"
            "[dim]  Copy it from your browser's address bar:[/dim]"
        )
        if key == "fyers":
            console.print(
                "[dim]  http://127.0.0.1:8765/fyers/callback?[bold]auth_code=XXXXXX[/bold][/dim]\n"
            )
            code = Prompt.ask("[bold]Paste the [cyan]auth_code[/cyan] here[/bold]")
            broker.complete_login(auth_code=code)
        elif key == "zerodha":
            console.print(
                "[dim]  http://localhost:8765/...?[bold]request_token=XXXXXX[/bold]&status=success[/dim]\n"
            )
            token = Prompt.ask("[bold]Paste the [cyan]request_token[/cyan] here[/bold]")
            broker.complete_login(request_token=token)
        elif key == "mstock":
            console.print(f"[dim]  {redirect}?[bold]token=XXXXXX[/bold][/dim]\n")
            token = Prompt.ask("[bold]Paste the [cyan]token / code[/cyan] here[/bold]")
            broker.complete_login(token=token)
        else:
            console.print(f"[dim]  {redirect}?[bold]code=XXXXXX[/bold][/dim]\n")
            code = Prompt.ask("[bold]Paste the [cyan]auth_code[/cyan] here[/bold]")
            broker.complete_login(auth_code=code)

    return broker


def _start_websocket(broker: BrokerAPI) -> None:
    """Start WebSocket for real-time quotes (Fyers, m.Stock, Shoonya, or Kotak Neo)."""
    if (
        os.environ.get("CHANAKYA_TESTING") == "1"
        or "PYTEST_CURRENT_TEST" in os.environ
        or os.environ.get("DEPLOY_MODE") == "test"
    ):
        return
    try:
        from config.runtime_profile import get_process_role

        process_role = get_process_role()
    except Exception:
        process_role = "all"
    if process_role == "control":
        logger.info(
            "[Session] Control-plane role active (CHANAKYA_PROCESS_ROLE=control); broker WebSocket/TBT ownership delegated to compute worker."
        )
        return
    try:
        broker_name = getattr(broker, "name", "").lower()
        broker_cls_name = broker.__class__.__name__

        if broker_name == "kotak" or broker_cls_name == "KotakNeoAPI":
            from market.kotak_websocket import kotak_ws

            kotak_ws.start(
                feed_url=getattr(broker, "_feed_url", ""),
                access_token=getattr(broker, "_access_token", ""),
                session_token=getattr(broker, "_session_token", ""),
                sid=getattr(broker, "_sid", ""),
            )
            return

        if broker_name == "mstock":
            if os.environ.get("ENABLE_MSTOCK", "0") == "1":
                from market.mstock_websocket import mstock_ws

                api_key = getattr(broker, "_api_key", "")
                token = getattr(broker, "_token", "")
                if api_key and token:
                    mstock_ws.start(api_key=api_key, access_token=token)
            return

        if broker_name == "shoonya" and hasattr(broker, "start_websocket"):
            broker.start_websocket()
            return

        if (broker_name == "flattrade" or broker_cls_name == "FlattradeAPI") and hasattr(
            broker, "start_websocket"
        ):
            from config.log_hygiene import install_websocket_close_filter

            install_websocket_close_filter()
            from brokers.flattrade import _int as _ft_int
            from brokers.flattrade import _num as _ft_num
            from brokers.flattrade import extract_noren_depth_levels
            from engine.market_matrix import get_market_matrix
            from market.streaming import market_streams, normalize_flattrade_tick
            from market.websocket import Tick, ws_manager

            def _on_flattrade_tick(raw: dict) -> None:
                try:
                    event = normalize_flattrade_tick(raw)
                    if event and event.last_price > 0:
                        market_streams.publish(event)
                        get_market_matrix().on_tick(event)

                        clean_sym = (
                            event.canonical_instrument_id.split(":")[-1].split("-")[0].strip()
                        )
                        c_tick = Tick(
                            symbol=event.canonical_instrument_id,
                            ltp=event.last_price,
                            open=getattr(event, "open", None) or event.last_price,
                            high=getattr(event, "high", None) or event.last_price,
                            low=getattr(event, "low", None) or event.last_price,
                            close=getattr(event, "close", None) or event.last_price,
                            volume=int(event.volume or 0),
                            change=0.0,
                            change_pct=0.0,
                            timestamp=time.time(),
                            bid=event.bid or 0.0,
                            ask=event.ask or 0.0,
                        )
                        tick_updates = {
                            event.canonical_instrument_id: c_tick,
                            clean_sym: c_tick,
                        }
                        if event.provider_symbol:
                            tick_updates[event.provider_symbol] = c_tick
                        ws_manager.update_ticks(tick_updates)

                    bids, asks = extract_noren_depth_levels(raw)
                    if bids or asks:
                        canon_depth_sym = str(
                            raw.get("canonical_symbol")
                            or (event.canonical_instrument_id if event else "")
                            or raw.get("ts")
                            or ""
                        ).strip()
                        if canon_depth_sym and ":" not in canon_depth_sym:
                            ex_raw = str(raw.get("e") or raw.get("exch") or "NSE").upper()
                            canon_depth_sym = f"{ex_raw}:{canon_depth_sym}"
                        if canon_depth_sym:
                            ws_manager.ingest_external_l2_depth(
                                canon_depth_sym,
                                bids,
                                asks,
                                ltp=(
                                    event.last_price
                                    if event and event.last_price > 0
                                    else _ft_num(raw.get("lp") or raw.get("ltp")) or None
                                ),
                                atp=(
                                    event.atp
                                    if event and event.atp
                                    else _ft_num(raw.get("ap") or raw.get("atp")) or None
                                ),
                                volume=(
                                    int(event.volume)
                                    if event and event.volume is not None
                                    else _ft_int(raw.get("v"))
                                ),
                                oi=(
                                    int(event.oi)
                                    if event and event.oi is not None
                                    else _ft_int(raw.get("oi"))
                                ),
                                provider="flattrade_ws_depth_5",
                            )
                except Exception as e_tick:
                    logger.debug(f"[flattrade_ws] Tick handling error: {e_tick}")

            broker.start_websocket(on_tick=_on_flattrade_tick)
            try:
                from market.symbol_facade import _FLATTRADE_INDEX_REGISTRY

                # Subscribe Flattrade strictly to known index registry symbols to avoid 1380-symbol REST search storm
                index_subs = list(_FLATTRADE_INDEX_REGISTRY.keys())
                broker.subscribe(index_subs)
                if process_role == "compute" or process_role == "all":
                    from market.fyers_tbt_manager import fyers_tbt_manager

                    if getattr(fyers_tbt_manager, "_started", False):
                        fyers_tbt_manager._schedule_async_sync()
            except Exception as e_sub:
                logger.debug(f"[brokers.session] Flattrade ws subscription seed notice: {e_sub}")
            return

        if broker_name == "fyers" or broker_cls_name == "FyersAPI":
            from market.fyers_sdk_hardening import install_fyers_sdk_hardening
            from market.websocket import ws_manager
            from market.fyers_order_stream import fyers_order_stream
            from market.fyers_tbt_manager import fyers_tbt_manager
            from market.fyers_ws_arbiter import get_fyers_ws_arbiter, should_run_fyers_order_socket
            from market.ws_subscription_manager import get_ws_subscription_manager

            install_fyers_sdk_hardening()
            # Access Fyers internal token and app_id
            token = getattr(broker, "_access_token", "")
            app_id = getattr(broker, "_app_id", "")
            if token and app_id:
                import socket
                import sys

                _skip_dup_tbt = False
                if (
                    process_role == "all"
                    and "uvicorn" not in sys.modules
                    and "web.api" not in sys.modules
                    and not os.getenv("PYTEST_CURRENT_TEST")
                    and os.getenv("FORCE_STANDALONE_TBT") != "1"
                ):
                    try:
                        with socket.create_connection(("127.0.0.1", 8765), timeout=0.05):
                            _skip_dup_tbt = True
                    except OSError:
                        _skip_dup_tbt = False
                if _skip_dup_tbt:
                    logger.info(
                        "[Session] Active backend on port 8765 owns Fyers WS/TBT sockets — skipping duplicate standalone socket start"
                    )
                    return

                ws_manager.start(access_token=token, app_id=app_id)
                if should_run_fyers_order_socket():
                    if get_fyers_ws_arbiter().acquire_slot("ORDER"):
                        fyers_order_stream.start(access_token=token, app_id=app_id)
                else:
                    if getattr(fyers_order_stream, "is_connected", False) or getattr(
                        fyers_order_stream, "_running", False
                    ):
                        fyers_order_stream.stop()
                    get_fyers_ws_arbiter().release_slot("ORDER")
                    logger.info(
                        "[Session] Fyers OrderSocket paused (DATA_ONLY / non-qualified mode) — saving 1/5 WS slot"
                    )
                fyers_tbt_manager.start(access_token=token, app_id=app_id)
                get_ws_subscription_manager().seed_active_derivatives(ws_client=ws_manager)
            return

        logger.debug(
            f"[Session] No dedicated WebSocket streamer for broker: {broker_name or broker_cls_name}"
        )
    except Exception as exc:
        logger.warning(
            f"[Session] Failed to start WebSocket for broker {getattr(broker, 'name', '')}: {exc}"
        )


def _print_welcome(broker: BrokerAPI, role: str = "primary") -> None:
    """Print a styled welcome panel after successful login."""
    profile = broker.get_profile()
    try:
        funds = broker.get_funds()
    except Exception:
        funds = None

    lines = Text()
    lines.append("  Name    : ", style="dim")
    lines.append(f"{profile.name}\n", style="bold white")
    lines.append("  Broker  : ", style="dim")
    lines.append(f"{profile.broker}\n", style="bold cyan")
    lines.append("  Role    : ", style="dim")
    lines.append(f"{role.title()}\n", style="bold yellow" if role != "primary" else "bold green")
    if funds:
        lines.append("  Cash    : ", style="dim")
        lines.append(f"₹{funds.available_cash:,.2f}\n", style="bold green")
        lines.append("  Margin  : ", style="dim")
        lines.append(f"₹{funds.used_margin:,.2f} used", style="yellow")
    else:
        lines.append("  Cash    : ", style="dim")
        lines.append("(loading...)", style="dim yellow")

    title = (
        "[bold green]✅  LOGIN SUCCESSFUL[/bold green]"
        if role == "primary"
        else "[bold yellow]✅  BROKER CONNECTED[/bold yellow]"
    )
    console.print(Panel(lines, title=title, border_style="green", padding=(0, 2)))


# ── Public login functions ────────────────────────────────────


def login(choice: Optional[str] = None) -> BrokerAPI:
    """
    Interactive primary broker login.

    Sets the primary broker (used by get_broker()) and stores it in the
    multi-broker registry. If a broker is already registered under the same
    key it will be replaced.

    Args:
        choice: "0"/"demo", "1"/"zerodha", "2"/"groww", "3"/"angelone",
                "4"/"upstox", "5"/"fyers", "6"/"stoxkart", "7"/"shoonya".
                If None, the user is prompted.

    Returns:
        Authenticated BrokerAPI instance.
    """
    global _brokers, _primary_key, _data_key, _exec_key

    if choice is None:
        console.print("\n[bold]Choose your primary broker:[/bold]")
        for num, name, desc in _BROKER_MENU:
            console.print(f"  [cyan][{num}][/cyan] {name:12s}  [dim]{desc}[/dim]")
        choice = Prompt.ask(
            "\n[bold]>[/bold]",
            choices=[num for num, _, _ in _BROKER_MENU],
        )

    key, broker = _make_broker(choice)

    if key == "mock":
        _brokers[key] = broker
        _primary_key = key
        _data_key = key  # login = data broker
        _exec_key = key  # also handles execution until connect() is called
        _print_welcome(broker, role="primary")
        return broker

    # Try to resume existing session
    if broker.is_authenticated():
        console.print("[dim]Resuming existing session…[/dim]")
        # Don't verify with API call — trust token age (instant)
        # If token is actually invalid, first command will trigger re-login
    else:
        broker = _do_auth(key, broker)

    _brokers[key] = broker
    _primary_key = key
    if not _data_key or len(_brokers) == 1:
        _data_key = key
    if not _exec_key or len(_brokers) == 1:
        _exec_key = key

    # Skip _print_welcome on resume (it makes slow API calls)
    # Just show broker name
    if broker.is_authenticated():
        console.print(f"[green]  Connected: {key.title()} (Role: DATA)[/green]")
    else:
        _print_welcome(broker, role="data")

    # Auto-start WebSocket in background (non-blocking)
    if key == "fyers":
        import threading

        threading.Thread(target=_start_websocket, args=(broker,), daemon=True).start()
    elif key == "shoonya" and _data_key == "shoonya":
        try:
            from market.streaming import start_shoonya_stream

            start_shoonya_stream(broker)
        except Exception as e_suppressed:
            # REST remains available and the UI will surface stream degradation.
            logger.debug(f"[brokers.session] Non-fatal exception suppressed: {e_suppressed}")

    if len(_brokers) > 1:
        console.print(
            f"[dim]  {len(_brokers)} brokers now connected. "
            f"Type [bold]brokers[/bold] to see all.[/dim]"
        )
    return broker


def connect_broker(choice: Optional[str] = None) -> BrokerAPI:
    """
    Connect an additional broker without replacing the primary.

    Useful for viewing a combined Zerodha + Groww portfolio.
    The primary broker (used for market data) does not change.

    Args:
        choice: Any supported broker name/number (for example "7"/"shoonya").
                Prompted if None.

    Returns:
        The newly connected BrokerAPI instance.
    """
    global _brokers, _data_key, _exec_key

    if not _brokers:
        console.print("[yellow]No primary broker yet. Use 'login' first.[/yellow]")
        return login(choice)

    if choice is None:
        console.print("\n[bold]Connect an additional broker:[/bold]")
        for num, name, desc in _BROKER_MENU:
            key = _BROKER_NAMES[num]
            already = " [dim](already connected)[/dim]" if key in _brokers else ""
            console.print(f"  [cyan][{num}][/cyan] {name:12s}  [dim]{desc}[/dim]{already}")
        choice = Prompt.ask(
            "\n[bold]>[/bold]",
            choices=[num for num, _, _ in _BROKER_MENU],
        )

    key, broker = _make_broker(choice)

    if key in _brokers:
        console.print(
            f"[yellow]{key.title()} is already connected. "
            f"Reconnecting with a fresh session…[/yellow]"
        )

    if key != "mock":
        if broker.is_authenticated():
            console.print(f"[dim]Resuming existing {key.title()} session…[/dim]")
        else:
            _do_auth(key, broker)

    _brokers[key] = broker
    # Do not silently reroute orders to a newly connected account.  A user must
    # call set_broker_role()/set_exec_broker() and see the corresponding UI state.
    if not _data_key:
        _data_key = key
    if not _exec_key:
        _exec_key = key
    _print_welcome(broker, role="connected")

    console.print(
        f"\n[green]✓  {len(_brokers)} broker(s) now active.[/green]  "
        f"Data: [bold]{_data_key.title()}[/bold]  |  "
        f"Type [bold]brokers[/bold] to manage roles.\n"
    )
    return broker


def disconnect_broker(choice: Optional[str] = None) -> None:
    """Disconnect a secondary broker without logging out of the primary."""
    global _brokers

    if not _brokers:
        console.print("[dim]No brokers connected.[/dim]")
        return

    secondary = {k: v for k, v in _brokers.items() if k != _primary_key}
    if not secondary:
        console.print(
            "[dim]Only the primary broker is connected. Use 'logout' to disconnect it.[/dim]"
        )
        return

    if choice is None:
        console.print("\n[bold]Disconnect which broker?[/bold]")
        for i, key in enumerate(secondary.keys(), 1):
            console.print(f"  [{i}] {key.title()}")
        idx = Prompt.ask("[bold]>[/bold]")
        try:
            key = list(secondary.keys())[int(idx) - 1]
        except (ValueError, IndexError):
            console.print("[red]Invalid choice.[/red]")
            return
    else:
        key = _BROKER_NAMES.get(choice.lower(), choice.lower())

    if key == _primary_key:
        console.print("[red]Cannot disconnect the primary broker. Use 'logout' instead.[/red]")
        return
    if key not in _brokers:
        console.print(f"[red]{key.title()} is not connected.[/red]")
        return

    try:
        if hasattr(_brokers[key], "stop_websocket"):
            _brokers[key].stop_websocket()
        if hasattr(_brokers[key], "close"):
            _brokers[key].close()
        elif hasattr(_brokers[key], "logout"):
            _brokers[key].logout()
    except Exception as e_suppressed:
        logger.debug(f"[brokers.session] Non-fatal exception suppressed: {e_suppressed}")
    del _brokers[key]
    console.print(f"[yellow]{key.title()} disconnected.[/yellow]")


def close_all_brokers() -> None:
    """Gracefully close all active broker sessions, HTTP clients, and WebSockets."""
    global _brokers, _primary_key, _data_key, _exec_key, _last_auto_restore_attempt
    try:
        from market.websocket import ws_manager

        ws_manager.stop()
    except Exception as e_suppressed:
        logger.debug(f"[brokers.session] Non-fatal exception suppressed: {e_suppressed}")
    try:
        from market.fyers_order_stream import fyers_order_stream

        fyers_order_stream.stop()
    except Exception as e_suppressed:
        logger.debug(f"[brokers.session] Non-fatal exception suppressed: {e_suppressed}")
    for key, broker in list(_brokers.items()):
        try:
            if hasattr(broker, "stop_websocket"):
                broker.stop_websocket()
            if hasattr(broker, "close"):
                broker.close()
        except Exception as e_suppressed:
            logger.debug(f"[brokers.session] Non-fatal exception suppressed: {e_suppressed}")
    _brokers = {}
    _primary_key = ""
    _data_key = ""
    _exec_key = ""
    _explicit_role_locks.clear()
    _last_auto_restore_attempt = 0.0


def logout() -> None:
    """Logout ALL connected brokers and clear all sessions."""
    close_all_brokers()
    console.print("[yellow]All brokers logged out.[/yellow]")
