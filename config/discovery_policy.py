"""Discovery scope, independent of execution mode and existing-exposure care."""

from dataclasses import dataclass
from functools import wraps
import logging
import os
from typing import Callable, Union

from config.constants import (
    INDEX_GG4_DESK_CONTEXT_ROOTS,
    INDEX_GG4_DESK_WS_SYMBOLS,
    PAPER_BURN_IN_FOCUS_MODE,
    SESSION_FOCUS_MODE,
)

logger = logging.getLogger(__name__)
_PROFILES = frozenset({"FNO_ONLY", "FNO_PRIORITY", "BALANCED", "INDEX_GG4_DESK"})
_FNO_DESKS = frozenset({"FNO", "FNO_INDEX", "FNO_STOCK"})
_INDEX_GG4_DESKS = frozenset({"FNO", "FNO_INDEX", "EXISTING_EXPOSURE"})
_INDEX_GG4_DESK_CONTEXT_TICKERS: tuple[str, ...] = tuple(
    sym.partition(":")[2] for sym in INDEX_GG4_DESK_WS_SYMBOLS if ":" in sym
)


@dataclass(frozen=True)
class DiscoveryPolicy:
    profile: str

    @property
    def index_gg4_desk(self) -> bool:
        return self.profile == "INDEX_GG4_DESK"

    @property
    def fno_only(self) -> bool:
        return self.profile in ("FNO_ONLY", "INDEX_GG4_DESK")

    def allows(self, desk: str) -> bool:
        # Legacy PRIORITY retains its existing session behavior. Strict scope
        # is enforced even in tests, after hours and on explicit scan calls.
        d_u = desk.upper()
        if self.index_gg4_desk:
            return d_u in _INDEX_GG4_DESKS
        return not self.fno_only or d_u in _FNO_DESKS

    def to_dict(self) -> dict:
        if self.index_gg4_desk:
            segs = ["FNO_INDEX"]
            prio = ["EXISTING_EXPOSURE", "FNO_INDEX"]
        elif self.fno_only:
            segs = sorted(_FNO_DESKS - {"FNO"})
            prio = ["EXISTING_EXPOSURE", "FNO_INDEX", "FNO_STOCK", "CONTEXT", "RESEARCH"]
        else:
            segs = ["ALL"]
            prio = ["EXISTING_EXPOSURE", "FNO_INDEX", "FNO_STOCK", "CONTEXT", "RESEARCH"]
        return {
            "profile": self.profile,
            "discovery_segments": segs,
            "priority": prio,
            "existing_exposure_monitoring": "UNRESTRICTED_BY_FOCUS",
        }


def _get_persisted_profile() -> Union[str, None]:
    """Retrieve persisted discovery profile from disk if set and not in testing."""
    is_testing = bool(
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or "PYTEST_CURRENT_TEST" in os.environ
    )
    if is_testing and os.environ.get("TEST_DISCOVERY_PERSISTENCE") != "1":
        return None
    try:
        from config.paths import app_data_path
        import json

        p = app_data_path("discovery_profile.json")
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            prof = data.get("profile")
            if prof in _PROFILES:
                return prof
    except Exception as e_read:
        logger.debug(f"[discovery_policy] Could not load persisted profile: {e_read}")
    return None


def _persist_profile(prof: str) -> None:
    """Persist selected discovery profile to disk for cross-session survival."""
    is_testing = bool(
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or "PYTEST_CURRENT_TEST" in os.environ
    )
    if is_testing and os.environ.get("TEST_DISCOVERY_PERSISTENCE") != "1":
        return
    try:
        from config.paths import app_data_path
        from engine.storage.atomic_json import atomic_write_json

        p = app_data_path("discovery_profile.json")
        atomic_write_json(p, {"profile": prof}, indent=None, compact=True, fsync=False)
    except Exception as e_write:
        logger.debug(f"[discovery_policy] Could not persist discovery profile: {e_write}")


def _is_testing_env() -> bool:
    return bool(
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or "PYTEST_CURRENT_TEST" in os.environ
    )


def get_discovery_policy() -> DiscoveryPolicy:
    env_prof = os.environ.get("SESSION_FOCUS_MODE")
    if env_prof:
        profile = env_prof.strip().upper()
    else:
        persisted = _get_persisted_profile()
        if persisted:
            profile = persisted.strip().upper()
        elif not _is_testing_env() and (
            os.environ.get("TRADING_MODE", "").strip().upper() in ("PAPER", "SIMULATE")
            or os.environ.get("STAGE1_LIVE_ENABLED", "").strip() == "1"
        ):
            profile = PAPER_BURN_IN_FOCUS_MODE
        else:
            profile = SESSION_FOCUS_MODE.strip().upper()
    if profile not in _PROFILES:
        raise ValueError(f"Unknown SESSION_FOCUS_MODE: {profile!r}; expected {sorted(_PROFILES)}")
    return DiscoveryPolicy(profile)


def set_discovery_policy(profile: str) -> DiscoveryPolicy:
    """Dynamically update and persist discovery policy profile (FNO_ONLY, FNO_PRIORITY, BALANCED)."""
    prof = profile.strip().upper()
    if prof not in _PROFILES:
        raise ValueError(f"Unknown SESSION_FOCUS_MODE: {prof!r}; expected {sorted(_PROFILES)}")
    os.environ["SESSION_FOCUS_MODE"] = prof
    _persist_profile(prof)
    logger.info("[discovery_policy] Session focus mode dynamically updated to: %s", prof)
    return DiscoveryPolicy(prof)


def discovery_desk(desk: Union[str, Callable[..., str]]):
    """Gate list-returning discovery functions before imports, feeds and AI work.

    Supports static desk names ('CASH', 'FNO_STOCK', 'FNO_INDEX') or dynamic
    callables (e.g. evaluating desk from function arguments).
    Never decorate lifecycle/exit/guardian functions with this policy.
    """

    def decorate(function):
        @wraps(function)
        def gated(*args, **kwargs):
            policy = get_discovery_policy()
            target_desk = desk(*args, **kwargs) if callable(desk) else desk
            if not policy.allows(target_desk):
                logger.debug(
                    "FILTERED_BY_FOCUS profile=%s desk=%s operation=%s",
                    policy.profile,
                    target_desk,
                    function.__qualname__,
                )
                return []
            return function(*args, **kwargs)

        return gated

    return decorate


def allows_context_symbol(symbol: str) -> bool:
    """Bound background context to domestic index/F&O inputs in strict scope.

    This applies to background discovery context only, never explicit risk
    subscriptions for existing exposure.
    """
    policy = get_discovery_policy()
    if not policy.fno_only:
        return True
    raw = str(symbol).strip().upper()
    venue, _, ticker = raw.partition(":")
    if not ticker or venue not in {"NSE", "BSE", "NFO", "BFO"}:
        return False
    if policy.index_gg4_desk:
        if any(root in ticker for root in _INDEX_GG4_DESK_CONTEXT_TICKERS):
            return True
        if ticker.endswith(("CE", "PE", "FUT")):
            from market.instruments import parse_derivative_contract

            parsed = parse_derivative_contract(raw)
            return bool(parsed and parsed.underlying in INDEX_GG4_DESK_CONTEXT_ROOTS)
        return any(ticker.startswith(r) for r in INDEX_GG4_DESK_CONTEXT_ROOTS) and ticker.endswith(
            "-INDEX"
        )
    if ticker.endswith("-INDEX"):
        return True
    from market.instruments import (
        is_derivative_eligible,
        parse_derivative_contract,
        canonical_symbol,
        COMMODITY_SYMBOLS,
        CURRENCY_SYMBOLS,
    )

    parsed = parse_derivative_contract(raw)
    underlying = parsed.underlying if parsed else canonical_symbol(raw)
    return underlying not in COMMODITY_SYMBOLS | CURRENCY_SYMBOLS and is_derivative_eligible(
        underlying
    )
