"""Discovery scope, independent of execution mode and existing-exposure care."""

from dataclasses import dataclass
from functools import lru_cache, wraps
import logging
import os
from typing import Callable, Union

from config.constants import (
    INDEX_GG4_DESK_CONTEXT_ROOTS,
    INDEX_GG4_DESK_ROOTS,
    INDEX_GG4_DESK_WS_SYMBOLS,
    INDEX_SCREENER_DESK_CONTEXT_ROOTS,
    INDEX_SCREENER_DESK_ROOTS,
    INDEX_SCREENER_DESK_WS_SYMBOLS,
    INDEX_SCREENER_SCREENER_CAP,
    PAPER_BURN_IN_FOCUS_MODE,
    SESSION_FOCUS_MODE,
)

logger = logging.getLogger(__name__)
_PROFILES = frozenset(
    {"FNO_ONLY", "FNO_PRIORITY", "BALANCED", "INDEX_GG4_DESK", "INDEX_SCREENER_DESK"}
)
_FNO_DESKS = frozenset({"FNO", "FNO_INDEX", "FNO_STOCK"})
_INDEX_GG4_DESKS = frozenset({"FNO", "FNO_INDEX", "EXISTING_EXPOSURE"})
_INDEX_SCREENER_DESKS = frozenset({"FNO", "FNO_INDEX", "FNO_STOCK", "EXISTING_EXPOSURE"})
_INDEX_GG4_DESK_CONTEXT_TICKERS: tuple[str, ...] = tuple(
    sym.partition(":")[2] for sym in INDEX_GG4_DESK_WS_SYMBOLS if ":" in sym
)
_INDEX_SCREENER_DESK_CONTEXT_TICKERS: tuple[str, ...] = tuple(
    sym.partition(":")[2] for sym in INDEX_SCREENER_DESK_WS_SYMBOLS if ":" in sym
)
_CANONICAL_INDEX_ALIASES: dict[str, str] = {
    "NIFTY": "NIFTY",
    "NIFTY50": "NIFTY",
    "NIFTY 50": "NIFTY",
    "BANKNIFTY": "BANKNIFTY",
    "NIFTY BANK": "BANKNIFTY",
    "NIFTYBANK": "BANKNIFTY",
    "SENSEX": "SENSEX",
    "INDIAVIX": "INDIAVIX",
    "INDIA VIX": "INDIAVIX",
    "MIDCPNIFTY": "MIDCPNIFTY",
    "NIFTY MID SELECT": "MIDCPNIFTY",
    "NIFTY MIDCAP 100": "MIDCPNIFTY",
    "FINNIFTY": "FINNIFTY",
    "NIFTY FIN SERVICE": "FINNIFTY",
}


@lru_cache(maxsize=1)
def get_index_gg4_constituents() -> frozenset[str]:
    """Return read-only heavyweight equity constituent roots for INDEX_GG4_DESK_ROOTS (SSOT).

    Used strictly for L1 context lead-lag and post-Dec-7 expiry 15:00-15:30 VWAP tracking;
    never permits cash-equity or stock-F&O alerts under INDEX_GG4_DESK.
    """
    from engine.constituent_lead_lag import INDEX_CONSTITUENT_WEIGHTS

    roots: set[str] = set()
    for idx in INDEX_GG4_DESK_ROOTS:
        roots.update(INDEX_CONSTITUENT_WEIGHTS.get(idx, {}).keys())
    return frozenset(roots)


@lru_cache(maxsize=1)
def get_index_screener_constituents() -> frozenset[str]:
    """Return heavyweight equity constituent roots for INDEX_SCREENER_DESK_ROOTS (SSOT)."""
    from engine.feature_bus import INDEX_CONSTITUENT_WEIGHTS

    roots: set[str] = set()
    for idx in INDEX_SCREENER_DESK_ROOTS:
        roots.update(INDEX_CONSTITUENT_WEIGHTS.get(idx, {}).keys())
    return frozenset(roots)


def get_screener_desk_equities(
    *,
    cap: int = INDEX_SCREENER_SCREENER_CAP,
    include_constituents: bool = True,
    non_blocking: bool = True,
) -> list[str]:
    """Return bounded F&O stock universe: Fyers Screener movers/OI leaders + index constituents.

    Used by AutoAlertEngine and WsSubscriptionManager under `INDEX_SCREENER_DESK` to avoid
    scanning the full 214-stock F&O list while retaining intraday movers, top gainers/losers,
    and heavyweight index constituents for lead-lag context.
    """
    from market.instruments import (
        COMMODITY_SYMBOLS,
        CURRENCY_SYMBOLS,
        canonical_symbol,
        is_derivative_eligible,
        resolve_corporate_alias,
    )

    screener_picks: list[str] = []
    seen_scr: set[str] = set()
    excluded = COMMODITY_SYMBOLS | CURRENCY_SYMBOLS | set(INDEX_SCREENER_DESK_CONTEXT_ROOTS)

    def _add_candidate(raw_sym: str, dest: list[str], seen: set[str]) -> None:
        clean = resolve_corporate_alias(canonical_symbol(str(raw_sym or "")).upper())
        if not clean or clean in seen or clean in excluded:
            return
        if not is_derivative_eligible(clean):
            return
        seen.add(clean)
        dest.append(clean)

    try:
        import inspect as _insp
        from market.fyers_screener_funnel import get_fyers_screener_focus_snapshot

        kw: dict = {"include_eod": False}
        if "non_blocking" in _insp.signature(get_fyers_screener_focus_snapshot).parameters:
            kw["non_blocking"] = non_blocking
        snap = get_fyers_screener_focus_snapshot(**kw)
        if snap and snap.provenance not in ("UNAVAILABLE",):
            ordered_buckets = (
                list(getattr(snap, "intraday_movers", []) or [])
                + list(getattr(snap, "derivatives_oi_leaders", []) or [])
                + list(getattr(snap, "options_hot_underlyings", []) or [])
                + list(getattr(snap, "liquid_leaders", []) or [])
                + list(getattr(snap, "coiling_near_pivot", []) or [])
            )
            for sym in ordered_buckets:
                if len(screener_picks) >= max(1, int(cap)):
                    break
                _add_candidate(sym, screener_picks, seen_scr)
    except Exception as exc_scr:
        logger.debug("[discovery_policy] Screener desk focus fallback: %s", exc_scr)

    if len(screener_picks) < min(10, max(1, int(cap))):
        try:
            from market.universe_depth_radar import LIQUID_FNO_LEADERS

            for sym in LIQUID_FNO_LEADERS:
                if len(screener_picks) >= max(1, int(cap)):
                    break
                _add_candidate(sym, screener_picks, seen_scr)
        except Exception as exc_liq:
            logger.debug("[discovery_policy] Liquid leaders fallback skipped: %s", exc_liq)

    merged = list(screener_picks)
    if include_constituents:
        seen_all = set(merged)
        for const_sym in sorted(get_index_screener_constituents()):
            _add_candidate(const_sym, merged, seen_all)
    return merged


@dataclass(frozen=True)
class DiscoveryPolicy:
    profile: str

    @property
    def index_gg4_desk(self) -> bool:
        return self.profile == "INDEX_GG4_DESK"

    @property
    def index_screener_desk(self) -> bool:
        return self.profile == "INDEX_SCREENER_DESK"

    @property
    def fno_only(self) -> bool:
        return self.profile in ("FNO_ONLY", "INDEX_GG4_DESK", "INDEX_SCREENER_DESK")

    def allows(self, desk: str) -> bool:
        # Legacy PRIORITY retains its existing session behavior. Strict scope
        # is enforced even in tests, after hours and on explicit scan calls.
        d_u = desk.upper()
        if self.index_gg4_desk:
            return d_u in _INDEX_GG4_DESKS
        if self.index_screener_desk:
            return d_u in _INDEX_SCREENER_DESKS
        return not self.fno_only or d_u in _FNO_DESKS

    def to_dict(self) -> dict:
        if self.index_gg4_desk:
            segs = ["FNO_INDEX"]
            prio = ["EXISTING_EXPOSURE", "FNO_INDEX"]
        elif self.index_screener_desk:
            segs = ["FNO_INDEX", "FNO_STOCK"]
            prio = ["EXISTING_EXPOSURE", "FNO_INDEX", "FNO_STOCK_SCREENER", "INDEX_CONSTITUENTS"]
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


def resolve_desk_index_roots(policy: DiscoveryPolicy, fallback=None) -> tuple[str, ...]:
    """Return active index roots for the given discovery policy (SSOT)."""
    if policy.index_gg4_desk:
        return INDEX_GG4_DESK_ROOTS
    if policy.index_screener_desk:
        return INDEX_SCREENER_DESK_ROOTS
    if fallback is not None:
        return tuple(fallback)
    return ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")


def resolve_desk_quote_symbols(policy: DiscoveryPolicy, equities=None):
    """Return bounded cycle quote symbol list for narrowed desk modes, or None for full market."""
    if policy.index_gg4_desk:
        return list(INDEX_GG4_DESK_CONTEXT_ROOTS)
    if policy.index_screener_desk:
        return list(INDEX_SCREENER_DESK_CONTEXT_ROOTS) + list(equities or ())
    return None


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
    if policy.index_gg4_desk or policy.index_screener_desk:
        tickers = (
            _INDEX_SCREENER_DESK_CONTEXT_TICKERS
            if policy.index_screener_desk
            else _INDEX_GG4_DESK_CONTEXT_TICKERS
        )
        ctx_roots = (
            INDEX_SCREENER_DESK_CONTEXT_ROOTS
            if policy.index_screener_desk
            else INDEX_GG4_DESK_CONTEXT_ROOTS
        )
        if any(root in ticker for root in tickers):
            return True
        if ticker in _CANONICAL_INDEX_ALIASES:
            return _CANONICAL_INDEX_ALIASES[ticker] in ctx_roots
        if ticker.endswith(("CE", "PE", "FUT")):
            from market.instruments import is_derivative_eligible, parse_derivative_contract

            parsed = parse_derivative_contract(raw)
            if not parsed:
                return False
            if parsed.underlying in ctx_roots:
                return True
            return bool(policy.index_screener_desk and is_derivative_eligible(parsed.underlying))
        if ticker.endswith("-INDEX"):
            return any(ticker.startswith(r) for r in ctx_roots)
        if policy.index_gg4_desk:
            if os.environ.get("GG4_CONSTITUENT_CONTEXT", "").strip() == "1":
                eq_root = ticker[:-3] if ticker.endswith("-EQ") else ticker
                if venue == "NSE" and eq_root in get_index_gg4_constituents():
                    return True
            return False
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
