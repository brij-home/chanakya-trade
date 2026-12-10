"""
Shared fixtures for the test suite.

All fixtures produce deterministic, synthetic data — no network calls.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    import pandas as pd

worker_id = os.environ.get("PYTEST_XDIST_WORKER", "")
if worker_id:
    _TEST_DATA_DIR = Path(__file__).parent.parent / f".pytest_trading_platform_{worker_id}"
else:
    _TEST_DATA_DIR = Path(__file__).parent.parent / ".pytest_trading_platform"

_TEST_DATA_DIR.mkdir(parents=True, exist_ok=True)
(_TEST_DATA_DIR / "pdf").mkdir(parents=True, exist_ok=True)
(_TEST_DATA_DIR / "sym_master").mkdir(parents=True, exist_ok=True)
_sym_fixtures = Path(__file__).parent / "fixtures" / "sym_master"
if _sym_fixtures.exists():
    import shutil

    for _f in _sym_fixtures.glob("*.json"):
        _target = _TEST_DATA_DIR / "sym_master" / _f.name
        shutil.copyfile(_f, _target)
os.environ["TRADING_PLATFORM_HOME"] = str(_TEST_DATA_DIR)
os.environ["TRADING_PLATFORM_DATA"] = str(_TEST_DATA_DIR)
os.environ["TRADING_PLATFORM_PDF_DIR"] = str(_TEST_DATA_DIR / "pdf")
os.environ["CHANAKYA_EOD_DB_PATH"] = str(_TEST_DATA_DIR / "test_eod_bars.db")
os.environ["CHANAKYA_TESTING"] = "1"
os.environ["ALLOW_MANUAL_TELEGRAM_DISPATCH"] = "1"
os.environ["TRADING_MODE"] = "PAPER"
# Legacy multi-asset suites use an explicit research profile rather than inheriting
# the owner's deployment scope. Dedicated policy tests exercise production defaults.
os.environ["SESSION_FOCUS_MODE"] = "BALANCED"
# Live execution qualification is owner-controlled and must never be enabled by
# a global test fixture. Live-path tests should replace the gate with a test seam.
os.environ.pop("LIVE_EXECUTION_QUALIFIED", None)
# Test runs must not inherit deployment authentication policy from a developer's
# local .env file. Individual auth tests explicitly opt into self-hosted mode
# with monkeypatch, while the rest of the suite exercises endpoints without a
# real user setup.
os.environ["DEPLOY_MODE"] = "test"
os.environ.setdefault("CSRF_SECRET", "test-strong-csrf-secret-1234567890-32chars")
os.environ.setdefault("KEYRING_DISABLE", "1")
os.environ.setdefault("PYTHONKEYRING_BACKEND", "keyring.backends.null.Keyring")
# Prevent BLAS/OpenMP/LightGBM thread oversubscription across parallel xdist workers.
for _thread_var in (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
):
    os.environ.setdefault(_thread_var, "1")

# Scrub any ambient broker credentials before test modules import and no-op dotenv.load_dotenv
# unless a test explicitly requests dotenv loading (CHANAKYA_TEST_ALLOW_DOTENV=1).
_BROKER_ENV_VARS_TO_SCRUB = (
    "FYERS_APP_ID",
    "FYERS_SECRET_KEY",
    "FYERS_ACCESS_TOKEN",
    "FYERS_REDIRECT_URI",
    "FLATTRADE_USER_ID",
    "FLATTRADE_PASSWORD",
    "FLATTRADE_TOTP_SECRET",
    "FLATTRADE_API_KEY",
    "FLATTRADE_API_SECRET",
    "MSTOCK_API_KEY",
    "MSTOCK_API_SECRET",
    "MSTOCK_CLIENT_CODE",
    "MSTOCK_PASSWORD",
    "MSTOCK_TOTP_SECRET",
    "ENABLE_MSTOCK",
    "SHOONYA_USER_ID",
    "SHOONYA_PASSWORD",
    "SHOONYA_API_KEY",
    "SHOONYA_VENDOR_CODE",
    "SHOONYA_TOTP_SECRET",
    "KOTAK_CONSUMER_KEY",
    "KOTAK_CONSUMER_SECRET",
    "KOTAK_MOBILE_NUMBER",
    "KOTAK_UCC",
    "KOTAK_TOTP_SECRET",
    "KOTAK_MPIN",
    "KITE_API_KEY",
    "KITE_API_SECRET",
    "UPSTOX_API_KEY",
    "UPSTOX_API_SECRET",
    "ANGEL_API_KEY",
    "ANGEL_CLIENT_ID",
    "ANGEL_PASSWORD",
    "ANGEL_TOTP_SECRET",
    "GROWW_API_KEY",
    "GROWW_API_SECRET",
    "STOXKART_API_KEY",
    "STOXKART_API_SECRET",
    "STOXKART_CLIENT_CODE",
    "DHAN_CLIENT_ID",
    "DHAN_ACCESS_TOKEN",
)
for _bvar in _BROKER_ENV_VARS_TO_SCRUB:
    os.environ.pop(_bvar, None)

if os.environ.get("CHANAKYA_TEST_ALLOW_DOTENV") != "1":
    try:
        import dotenv as _dotenv

        _dotenv.load_dotenv = lambda *args, **kwargs: False  # type: ignore[assignment]
    except Exception:
        pass

# Institutional thread safety & leak prevention:
# 1. Patch fyers_apiv3 WebSocket SDK so all its internal ping/worker threads are daemon threads.
try:
    from market.fyers_socket_patch import patch_fyers_websocket_daemon_threads

    patch_fyers_websocket_daemon_threads()
except Exception:
    pass

# 2. Defensively ensure ANY thread instantiated during pytest sessions is a daemon thread,
# preventing non-daemon threads from hanging Python process shutdown (threading._shutdown).
import socket
import ssl
import threading

try:
    import certifi as _certifi

    _DEFAULT_CAFILE = _certifi.where()
except Exception:
    _DEFAULT_CAFILE = None

_orig_create_default_context = ssl.create_default_context
_cached_default_ssl_contexts: dict[tuple[object, object], ssl.SSLContext] = {}
_ssl_cache_lock = threading.Lock()


def _test_cached_create_default_context(
    purpose: ssl.Purpose = ssl.Purpose.SERVER_AUTH,
    *,
    cafile=None,
    capath=None,
    cadata=None,
):
    if (
        purpose == ssl.Purpose.SERVER_AUTH
        and capath is None
        and cadata is None
        and (cafile is None or cafile == _DEFAULT_CAFILE)
    ):
        key = (purpose, cafile)
        ctx = _cached_default_ssl_contexts.get(key)
        if ctx is None:
            with _ssl_cache_lock:
                ctx = _cached_default_ssl_contexts.get(key)
                if ctx is None:
                    ctx = _orig_create_default_context(
                        purpose, cafile=cafile, capath=capath, cadata=cadata
                    )
                    _cached_default_ssl_contexts[key] = ctx
        return ctx
    return _orig_create_default_context(purpose, cafile=cafile, capath=capath, cadata=cadata)


ssl.create_default_context = _test_cached_create_default_context

_orig_thread_init = threading.Thread.__init__


def _test_safe_thread_init(self, *args, **kwargs):
    if not kwargs.get("daemon"):
        kwargs["daemon"] = True
    _orig_thread_init(self, *args, **kwargs)


threading.Thread.__init__ = _test_safe_thread_init


@pytest.fixture(autouse=True)
def _ensure_chanakya_testing_env():
    """Defensively guarantee CHANAKYA_TESTING=1 is always intact and reset drift R:R env leakage."""
    os.environ["CHANAKYA_TESTING"] = "1"
    yield
    os.environ["CHANAKYA_TESTING"] = "1"
    os.environ.pop("CHANAKYA_MIN_RR_OVERRIDE", None)


@pytest.fixture(autouse=True)
def _supply_test_vix_fixture(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    """
    Supply explicit test India VIX fixture across synthetic suites.
    Preserves raw production missing-data handling in designated regime and negative suites.
    """
    exempt_modules = {
        "tests.test_regime_governor",
        "tests.test_fno_enrichment_negative_invariants",
    }
    if request.module.__name__ in exempt_modules or request.node.get_closest_marker("no_vix_mock"):
        return
    monkeypatch.setattr("analysis.regime_governor._fresh_live_vix", lambda: 15.0)


@pytest.fixture(autouse=True)
def _isolate_fyers_rate_gate_and_circuit_breaker():
    """Reset rate gate, circuit breaker, and caches for any imported modules between tests."""

    def _do_reset():
        if "bot.telegram_bot" in sys.modules:
            try:
                from bot.telegram_bot import _push_executor, _push_lock

                with _push_lock:
                    if _push_executor is not None:
                        _push_executor.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
        if "market.fyers_circuit_breaker" in sys.modules:
            try:
                from market.fyers_circuit_breaker import get_fyers_circuit_breaker

                get_fyers_circuit_breaker().reset()
            except Exception:
                pass
        if "brokers.fyers" in sys.modules:
            try:
                from brokers.fyers import _reset_auth_backoff

                _reset_auth_backoff()
            except Exception:
                pass
        if "brokers.session" in sys.modules:
            try:
                import brokers.session as _bs

                _bs._last_auto_restore_attempt = 0.0
            except Exception:
                pass
        if "market.fyers_rate_gate" in sys.modules:
            try:
                from market.fyers_rate_gate import get_fyers_rate_gate

                gate = get_fyers_rate_gate()
                gate.reset_state()
                gate.reset_daily_quota(requests=0)
            except Exception:
                pass
        if "market.flattrade_rate_gate" in sys.modules:
            try:
                from market.flattrade_rate_gate import get_flattrade_rate_gate

                get_flattrade_rate_gate().reset_state()
            except Exception:
                pass
        if "engine.equity_adaptive_regime" in sys.modules:
            try:
                from engine.equity_adaptive_regime import (
                    _EQUITY_REGIME_CACHE,
                    _EQUITY_REGIME_CACHE_LOCK,
                )

                with _EQUITY_REGIME_CACHE_LOCK:
                    _EQUITY_REGIME_CACHE.clear()
            except Exception:
                pass
        if "engine.market_matrix" in sys.modules:
            try:
                from engine.market_matrix import get_market_matrix

                get_market_matrix().clear()
            except Exception:
                pass
        if "engine.eod_store" in sys.modules:
            try:
                from engine.eod_store import clear_l1_caches

                clear_l1_caches()
            except Exception:
                pass
        if "market.history" in sys.modules:
            try:
                from market.history import clear_df_memory_cache

                clear_df_memory_cache()
            except Exception:
                pass
        if "engine.llm_deadline" in sys.modules:
            try:
                from engine.llm_deadline import reset_deadline_slots

                reset_deadline_slots()
            except Exception:
                pass
        if "market.quotes" in sys.modules:
            try:
                from market.quotes import clear_quote_cache

                clear_quote_cache()
            except Exception:
                pass
        if "market.sentiment" in sys.modules:
            try:
                import market.sentiment as ms

                ms._BREADTH_CACHE = None
                ms._BREADTH_CACHE_TS = 0.0
            except Exception:
                pass
        if "market.fyers_tbt_manager" in sys.modules:
            try:
                from market.fyers_tbt_manager import FyersTbtManager, fyers_tbt_manager

                if FyersTbtManager._instance is not None:
                    FyersTbtManager._instance.reset_for_testing()
                if (
                    fyers_tbt_manager is not None
                    and fyers_tbt_manager is not FyersTbtManager._instance
                ):
                    fyers_tbt_manager.reset_for_testing()
            except Exception:
                pass

    _do_reset()
    yield
    _do_reset()


# 3. Institutional zero-network quarantine:
# Defensively isolate test sessions from unmocked external network connections.
# Any attempt to connect to a non-loopback host raises RuntimeError unless marked with @pytest.mark.network.
socket.setdefaulttimeout(15.0)
_orig_socket_connect = socket.socket.connect
_PROCESS_ALLOW_NETWORK = False
_ALLOWED_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


# The quarantine is latched at import time on purpose. Deriving "am I under test?"
# from CHANAKYA_TESTING/PYTEST_CURRENT_TEST at connect time let any test that
# deletes CHANAKYA_TESTING (or any background thread that outlives its test)
# silently re-open live broker and AI traffic for the rest of the process, which
# polluted shared quote caches and burned real provider quota.
_GUARD_ACTIVE = True


def _test_guarded_socket_connect(self, address):
    if _GUARD_ACTIVE and not _PROCESS_ALLOW_NETWORK:
        if isinstance(address, (tuple, list)) and len(address) >= 1:
            host = address[0]
            if isinstance(host, str) and host not in _ALLOWED_LOCAL_HOSTS:
                raise RuntimeError(
                    f"Outbound network connection blocked during test: socket.connect to {host}. "
                    "Mock this external API call or mark the test with @pytest.mark.network."
                )
    return _orig_socket_connect(self, address)


socket.socket.connect = _test_guarded_socket_connect


def pytest_configure(config: pytest.Config) -> None:
    """Keep pytest's temporary files inside the checkout by default.

    Some managed Windows workspaces deny access to the user's global
    ``%TEMP%\\pytest-of-*`` directory and to a pre-existing ``.pytest_cache``.
    A local, worker-specific directory makes direct ``pytest`` invocations as
    reliable as the CI command while still respecting explicit CLI overrides.
    """
    if config.option.basetemp is None:
        session_tmp = _TEST_DATA_DIR / f"pytest-tmp-{os.getpid()}"
        config.option.basetemp = str(session_tmp)


def pytest_unconfigure(config: pytest.Config) -> None:
    """Safely cleans up session temp directory and xdist worker data dirs on exit."""
    import shutil

    try:
        basetemp = getattr(config.option, "basetemp", None)
        if basetemp and Path(basetemp).name.startswith("pytest-tmp-") and Path(basetemp).exists():
            shutil.rmtree(basetemp, ignore_errors=True)
    except Exception:
        pass
    if worker_id and _TEST_DATA_DIR.exists():
        try:
            shutil.rmtree(_TEST_DATA_DIR, ignore_errors=True)
        except Exception:
            pass
    elif not worker_id:
        for _gw_dir in _TEST_DATA_DIR.parent.glob(".pytest_trading_platform_gw*"):
            try:
                shutil.rmtree(_gw_dir, ignore_errors=True)
            except Exception:
                pass


_CALIBRATION_SEEDED = False


@pytest.fixture(scope="session", autouse=True)
def _offline_yfinance_session():
    """Patch yfinance once per worker session unless a test marks @pytest.mark.network."""
    try:
        import pandas as _pd
        import yfinance as _yf

        _orig_ticker = _yf.Ticker
        _orig_download = _yf.download

        class _OfflineTestTicker:
            def __new__(cls, *args, **kwargs):
                if _PROCESS_ALLOW_NETWORK:
                    return _orig_ticker(*args, **kwargs)
                return super().__new__(cls)

            def __init__(self, *args, **kwargs):
                self.info = {}
                self.fast_info = {}
                self.options = ()
                self.financials = _pd.DataFrame()
                self.quarterly_financials = _pd.DataFrame()
                self.balance_sheet = _pd.DataFrame()
                self.cashflow = _pd.DataFrame()
                self.major_holders = _pd.DataFrame()
                self.institutional_holders = _pd.DataFrame()

            def history(self, *args, **kwargs):
                return _pd.DataFrame()

            def option_chain(self, *args, **kwargs):
                from types import SimpleNamespace

                return SimpleNamespace(calls=_pd.DataFrame(), puts=_pd.DataFrame())

        def _guarded_download(*args, **kwargs):
            if _PROCESS_ALLOW_NETWORK:
                return _orig_download(*args, **kwargs)
            return _pd.DataFrame()

        _yf.Ticker = _OfflineTestTicker
        _yf.download = _guarded_download
        try:
            yield
        finally:
            _yf.Ticker = _orig_ticker
            _yf.download = _orig_download
    except Exception:
        yield


@pytest.fixture(autouse=True)
def sanitize_test_env(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    global _CALIBRATION_SEEDED
    if not _CALIBRATION_SEEDED:
        _CALIBRATION_SEEDED = True
        try:
            home_cal = Path.home() / ".trading_platform" / "calibration" / "index_calibration.json"
            repo_cal = (
                Path(__file__).resolve().parent.parent
                / "data"
                / "calibration"
                / "index_calibration.json"
            )
            if not home_cal.exists() and repo_cal.exists():
                home_cal.parent.mkdir(parents=True, exist_ok=True)
                import shutil

                shutil.copy2(repo_cal, home_cal)
        except Exception:
            pass

    """Ensure no unit test accidentally inherits live AI credentials or makes live LLM calls."""
    global _PROCESS_ALLOW_NETWORK
    _PROCESS_ALLOW_NETWORK = "network" in request.keywords
    # Several legacy module-scoped clients mutate DEPLOY_MODE directly. Reset
    # the default for every test so a self-hosted test cannot leak its auth
    # policy into unrelated endpoint tests. Auth tests opt in explicitly.
    monkeypatch.setenv("DEPLOY_MODE", "test")
    # Mode is process-global state that the API switch endpoint mutates directly.
    # A leaked EXECUTE/SIMULATE mode from an earlier test silently changes risk,
    # broker and order-lifecycle branches in every later test in the same worker.
    monkeypatch.setenv("TRADING_MODE", "PAPER")
    if "network" not in request.keywords:
        monkeypatch.setenv("CHANAKYA_TESTING", "1")
        monkeypatch.setenv("AI_PROVIDER", "")
        monkeypatch.setenv("AI_MODEL", "")
        monkeypatch.setenv("AI_FAST_PROVIDER", "")
        monkeypatch.setenv("AI_FAST_MODEL", "")
        monkeypatch.setenv("AI_DEEP_PROVIDER", "")
        for _key_var in (
            "GROQ_API_KEY",
            "GEMINI_API_KEY",
            "GEMINI_API_KEYS",
            "GOOGLE_API_KEY",
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "DEEPSEEK_API_KEY",
            "NVIDIA_API_KEY",
            "OPENROUTER_API_KEY",
            "CEREBRAS_API_KEY",
            "SAMBANOVA_API_KEY",
            "DEEPINFRA_API_KEY",
            "TOGETHER_API_KEY",
            *_BROKER_ENV_VARS_TO_SCRUB,
        ):
            if os.environ.get(_key_var):
                monkeypatch.setenv(_key_var, "")

    def _clear_loaded_runtime_caches() -> None:
        if "market.quotes" in sys.modules:
            try:
                from collections import OrderedDict
                import market.quotes as mq

                if not isinstance(mq._QUOTE_CACHE, OrderedDict):
                    mq._QUOTE_CACHE = OrderedDict()
                with mq._quote_cache_lock:
                    mq._QUOTE_CACHE.clear()
                with mq._in_flight_quote_lock:
                    mq._in_flight_quote_events.clear()
            except Exception:
                pass
        if "market.fyers_tbt_manager" in sys.modules:
            try:
                from market.fyers_tbt_manager import FyersTbtManager

                if FyersTbtManager._instance is not None:
                    FyersTbtManager._instance.reset_for_testing()
            except Exception:
                pass
        if "market.order_book" in sys.modules:
            try:
                from market.order_book import clear_depth_books

                clear_depth_books()
            except Exception:
                pass
        if "market.universe_depth_radar" in sys.modules:
            try:
                from market.universe_depth_radar import clear_radar_cache

                clear_radar_cache()
            except Exception:
                pass
        if "engine.market_regime_gate" in sys.modules:
            try:
                from engine.market_regime_gate import clear_cached_regime, clear_index_tide_cache

                clear_cached_regime()
                clear_index_tide_cache()
            except Exception:
                pass
        if "engine.index_velocity" in sys.modules:
            try:
                from engine.index_velocity import clear_velocity_cache

                clear_velocity_cache()
            except Exception:
                pass
        if "market.websocket" in sys.modules:
            try:
                from market.websocket import FyersWebSocket

                ws = FyersWebSocket._instance
                if ws:
                    with ws._lock:
                        ws._ticks.clear()
            except Exception:
                pass
        if "market.options" in sys.modules:
            try:
                from market.options import _CHAIN_CACHE, _EXPIRIES_CACHE, _SNAPSHOT_CACHE

                _CHAIN_CACHE.clear()
                _EXPIRIES_CACHE.clear()
                _SNAPSHOT_CACHE.clear()
            except Exception:
                pass
        if "market.history" in sys.modules:
            try:
                from market.history import _df_memory_cache, _df_memory_cache_lock

                with _df_memory_cache_lock:
                    _df_memory_cache.clear()
            except Exception:
                pass
        if "engine.daily_levels" in sys.modules:
            try:
                from engine.daily_levels import clear_daily_levels_cache

                clear_daily_levels_cache()
            except Exception:
                pass
        if "engine.trade_plan" in sys.modules:
            try:
                from engine.trade_plan import clear_trade_plan_cache

                clear_trade_plan_cache()
            except Exception:
                pass
        if "market.history" in sys.modules:
            try:
                from market.history import clear_df_memory_cache

                clear_df_memory_cache()
            except Exception:
                pass
        if "market.feed_watchdog" in sys.modules:
            try:
                from market.feed_watchdog import reset_watchdog_state

                reset_watchdog_state()
            except Exception:
                pass
        if "engine.thematic_peer_sympathy" in sys.modules:
            try:
                from engine.thematic_peer_sympathy import thematic_sympathy_engine

                thematic_sympathy_engine.clear_sympathy_session_state()
            except Exception:
                pass
        if "engine.detector_circuit_breaker" in sys.modules:
            try:
                from engine.detector_circuit_breaker import detector_circuit_breaker

                detector_circuit_breaker.reset_all()
            except Exception:
                pass
        if "engine.risk_limits" in sys.modules:
            try:
                from engine.risk_limits import risk_limits

                risk_limits.reset_all()
            except Exception:
                pass
        if "agent.token_efficiency" in sys.modules:
            try:
                from agent.token_efficiency import reset_all as reset_token_efficiency

                reset_token_efficiency()
            except Exception:
                pass
        if "engine.market_dynamics_governor" in sys.modules:
            try:
                mod = sys.modules["engine.market_dynamics_governor"]
                gov = getattr(mod, "_governor_instance", None) or getattr(
                    mod, "market_dynamics_governor", None
                )
                if gov is not None and hasattr(gov, "_vix_cache"):
                    gov._vix_cache = (0.0, None)
            except Exception:
                pass

    _clear_loaded_runtime_caches()

    try:
        yield
    finally:
        _PROCESS_ALLOW_NETWORK = False
        _clear_loaded_runtime_caches()


@pytest.fixture(autouse=True)
def isolate_test_notifications(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    """Ensure tests never emit real-world Telegram pushes or desktop popups."""
    if "live_telegram" not in request.keywords:
        try:
            monkeypatch.setattr("engine.alerts._telegram_notify", lambda *args, **kwargs: None)
        except Exception:
            pass
        try:
            monkeypatch.setattr("engine.alerts._desktop_notify", lambda **kwargs: None)
        except Exception:
            pass
        try:
            monkeypatch.setattr("bot.telegram_bot.send_push", lambda *args, **kwargs: None)
        except Exception:
            pass


@pytest.fixture(autouse=True)
def isolate_market_websockets(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    """Ensure unit tests never establish real broker WebSockets or background streams."""
    if "live_websocket" not in request.keywords and "network" not in request.keywords:
        try:
            monkeypatch.setattr("brokers.session._start_websocket", lambda *args, **kwargs: None)
        except Exception:
            pass
        try:
            from market.websocket import ws_manager

            monkeypatch.setattr(ws_manager, "start", lambda *args, **kwargs: None)
        except Exception:
            pass
        try:
            from market.fyers_order_stream import fyers_order_stream

            monkeypatch.setattr(fyers_order_stream, "start", lambda *args, **kwargs: None)
        except Exception:
            pass
        try:
            from market.fyers_tbt_manager import fyers_tbt_manager

            monkeypatch.setattr(fyers_tbt_manager, "start", lambda *args, **kwargs: None)
        except Exception:
            pass
        try:
            from market.mstock_websocket import mstock_ws

            monkeypatch.setattr(mstock_ws, "start", lambda *args, **kwargs: None)
        except Exception:
            pass
        try:
            from market.kotak_websocket import kotak_ws

            monkeypatch.setattr(kotak_ws, "start", lambda *args, **kwargs: None)
        except Exception:
            pass


@pytest.fixture(autouse=True)
def isolate_alert_preferences(monkeypatch: pytest.MonkeyPatch):
    """Ensure alert preferences start from clean defaults and disk writes are isolated."""
    pref_file = _TEST_DATA_DIR / "alert_preferences.json"

    def _reset_prefs() -> None:
        if pref_file.exists():
            try:
                pref_file.unlink()
            except Exception:
                pass
        if "engine.alert_preferences" in sys.modules:
            try:
                from engine.alert_preferences import AlertPreferences, alert_preferences

                monkeypatch.setattr(alert_preferences, "_pref_file", pref_file)
                with alert_preferences._lock:
                    alert_preferences._preferences = AlertPreferences()
            except Exception:
                pass

    _reset_prefs()
    try:
        yield
    finally:
        _reset_prefs()


@pytest.fixture(autouse=True)
def isolate_learning_engine():
    """Ensure learning engine symbol lockouts and temporary states do not leak between tests."""

    def _reset_learning() -> None:
        if "engine.learning_engine" in sys.modules:
            try:
                from engine.learning_engine import pattern_learning_engine

                pattern_learning_engine.clear_symbol_lockout()
            except Exception:
                pass

    _reset_learning()
    try:
        yield
    finally:
        _reset_learning()


@pytest.fixture(scope="session", autouse=True)
def seed_test_rrg_cache():
    """Ensure analysis cache has deterministic RRG sector matrix once per worker session."""
    try:
        from engine.analysis_cache import analysis_cache
        from analysis.sector_rotation import (
            NSE_SECTORS,
            SECTOR_PROXY_STOCKS,
            SECTOR_CONSTITUENTS,
            SECTOR_DRIVERS,
        )

        cached = analysis_cache.get_macro("sector_rrg_matrix")
        if not cached:
            quadrants = ["LEADING", "IMPROVING", "WEAKENING", "LAGGING"]
            fake_matrix = []
            for i, (sec, sym) in enumerate(NSE_SECTORS.items()):
                quad = quadrants[i % len(quadrants)]
                rs_r = 102.5 if quad in ("LEADING", "WEAKENING") else 98.0
                rs_m = 101.5 if quad in ("LEADING", "IMPROVING") else 98.5
                proxy = SECTOR_PROXY_STOCKS.get(sec, "INFY")
                fake_matrix.append(
                    {
                        "sector": sec,
                        "symbol": sym,
                        "rs_ratio": rs_r,
                        "rs_momentum": rs_m,
                        "quadrant": quad,
                        "day_change_pct": 1.2,
                        "benchmark_change_pct": 0.5,
                        "relative_strength": 103.5,
                        "trail": [{"rs_ratio": rs_r, "rs_momentum": rs_m}],
                        "top_stocks": SECTOR_CONSTITUENTS.get(sec, [proxy]),
                        "factor_drivers": SECTOR_DRIVERS.get(sec, ["Institutional Flow"]),
                    }
                )
            analysis_cache.save_macro("sector_rrg_matrix", fake_matrix, ttl_minutes=180)
    except Exception:
        pass
    yield


_BASE_OHLCV_DF: pd.DataFrame | None = None


def _get_base_ohlcv_df() -> "pd.DataFrame":
    global _BASE_OHLCV_DF
    if _BASE_OHLCV_DF is None:
        import numpy as np
        import pandas as pd

        np.random.seed(42)
        n = 200
        dates = pd.date_range("2025-01-01", periods=n, freq="B")
        trend = np.concatenate(
            [
                np.linspace(100, 150, 100),
                np.linspace(150, 110, 100),
            ]
        )
        noise = np.random.randn(n) * 2
        close = trend + noise
        high = close + np.abs(np.random.randn(n)) * 1.5
        low = close - np.abs(np.random.randn(n)) * 1.5
        opn = close + np.random.randn(n) * 0.5
        volume = np.random.randint(500_000, 5_000_000, n)
        _BASE_OHLCV_DF = pd.DataFrame(
            {
                "open": opn,
                "high": high,
                "low": low,
                "close": close,
                "volume": volume,
            },
            index=dates,
        )
    return _BASE_OHLCV_DF


@pytest.fixture
def ohlcv_df() -> pd.DataFrame:
    """200-row OHLCV DataFrame with deterministic prices (fast cached copy)."""
    return _get_base_ohlcv_df().copy()


@pytest.fixture
def strong_fundamentals() -> dict:
    """High-quality company fundamentals — should score STRONG."""
    return {
        "name": "Test Corp",
        "pe": 18.0,
        "pb": 3.0,
        "roe": 22.0,
        "roce": 25.0,
        "npm": 15.0,
        "sales_growth": 15.0,
        "profit_growth": 20.0,
        "debt_equity": 0.3,
        "current_ratio": 2.0,
        "promoter_holding": 55.0,
        "pledged_pct": 0.0,
        "dividend_yield": 2.0,
    }


@pytest.fixture
def weak_fundamentals() -> dict:
    """Weak company fundamentals — should score WEAK or AVOID."""
    return {
        "name": "Bad Corp",
        "pe": 80.0,
        "pb": 0.5,
        "roe": 5.0,
        "roce": 6.0,
        "npm": 2.0,
        "sales_growth": -5.0,
        "profit_growth": -10.0,
        "debt_equity": 2.5,
        "current_ratio": 0.6,
        "promoter_holding": 20.0,
        "pledged_pct": 30.0,
        "dividend_yield": 0.0,
    }


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Clean up imported singleton background services & DB handles when pytest finishes."""
    for mod_name, attr_name, stop_kw in (
        ("market.websocket", "ws_manager", {"timeout": 0.2}),
        ("market.fyers_order_stream", "fyers_order_stream", {"timeout": 0.2}),
        ("market.fyers_tbt_manager", "fyers_tbt_manager", {"timeout": 0.2}),
        ("market.mstock_websocket", "mstock_ws", {"timeout": 0.2}),
        ("market.kotak_websocket", "kotak_ws", {}),
        ("market.tick_store", "tick_store", {"timeout": 0.2}),
        ("market.ticker_stream", "ticker_stream", {"timeout": 0.2}),
    ):
        if mod_name in sys.modules:
            try:
                obj = getattr(sys.modules[mod_name], attr_name, None)
                if obj is not None:
                    obj.stop(**stop_kw)
            except Exception:
                pass
    if "engine.eod_store" in sys.modules:
        try:
            sys.modules["engine.eod_store"].reset_store_connections()
        except Exception:
            pass
    if "engine.sqlite_store" in sys.modules:
        try:
            st = getattr(sys.modules["engine.sqlite_store"], "alert_sqlite_store", None)
            if st is not None and hasattr(st, "close"):
                st.close()
        except Exception:
            pass


@pytest.fixture(autouse=True)
def reset_auto_alert_engine_pacing():
    """Ensure hermetic test isolation for AutoAlertEngine & daily levels when loaded."""

    def _do_reset():
        if "engine.alert_scrutiny" in sys.modules:
            try:
                aud = getattr(sys.modules["engine.alert_scrutiny"], "alert_scrutiny_auditor", None)
                if aud is not None and hasattr(aud, "_cache") and hasattr(aud, "_cache_lock"):
                    with aud._cache_lock:
                        aud._cache.clear()
            except Exception:
                pass
        if "engine.auto_alert_engine" in sys.modules:
            try:
                auto_alert_engine = getattr(
                    sys.modules["engine.auto_alert_engine"], "auto_alert_engine", None
                )

                if auto_alert_engine is not None:
                    for _attr_name in (
                        "_alerts",
                        "_exiting_alert_ids",
                        "_directional_quarantine",
                        "_directional_failure_history",
                        "_stopped_strike_quarantine",
                        "_cooldowns",
                        "_dispatch_cooldowns",
                        "_dispatched_milestones",
                        "_alert_index",
                        "_recent_pacing",
                        "_sector_daily_telegram",
                        "_daily_index_telegram",
                        "_index_half_telegram",
                        "_sector_hourly_telegram",
                        "_hourly_index_directional",
                        "_hourly_fno_stock_directional",
                    ):
                        _obj = getattr(auto_alert_engine, _attr_name, None)
                        if _obj is not None and hasattr(_obj, "clear"):
                            _obj.clear()
                    _htd = getattr(auto_alert_engine, "_hourly_telegram_dispatches", None)
                    if isinstance(_htd, dict):
                        for k in _htd:
                            _htd[k].clear()
            except Exception as _exc_aae:
                print(f"[conftest] AutoAlertEngine reset note: {_exc_aae}", file=sys.stderr)
            if "engine.sqlite_store" in sys.modules:
                try:
                    from engine.sqlite_store import alert_sqlite_store

                    alert_sqlite_store.clear()
                except Exception as _exc_sql:
                    print(f"[conftest] sqlite_store clear note: {_exc_sql}", file=sys.stderr)
            alerts_json = _TEST_DATA_DIR / "auto_alerts.json"
            if alerts_json.exists():
                try:
                    alerts_json.unlink()
                except Exception as _exc_unlink:
                    print(
                        f"[conftest] auto_alerts.json unlink note: {_exc_unlink}", file=sys.stderr
                    )
        if "engine.daily_levels" in sys.modules:
            try:
                from engine.daily_levels import get_daily_levels_store
                from config.paths import app_data_path

                store = get_daily_levels_store()
                with store._lock:
                    store._memory_cache.clear()
                    store._persist_dir = app_data_path("daily_levels")
                    if store._persist_dir.exists():
                        for f in store._persist_dir.glob("*.json"):
                            try:
                                f.unlink()
                            except Exception:
                                pass
            except Exception:
                pass
        if "market.ticker_stream" in sys.modules:
            try:
                ts_obj = getattr(sys.modules["market.ticker_stream"], "ticker_stream", None)
                if ts_obj is not None and getattr(ts_obj, "_running", False):
                    ts_obj.stop(timeout=0.2)
            except Exception:
                pass

    _do_reset()
    yield
    _do_reset()
