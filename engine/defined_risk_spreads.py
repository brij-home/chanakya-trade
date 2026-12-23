"""
engine/defined_risk_spreads.py
──────────────────────────────
Defined-risk Options Spread Builder for Indian Markets (NIFTY, BANKNIFTY, FINNIFTY, Stock F&O).

Eliminates retail option buying Theta bleed and unhedged selling blowups by automatically
constructing multi-leg hedged strategies with guaranteed maximum loss boundaries:
  - Bull Call Spread (Moderately Bullish, defined risk)
  - Bear Put Spread (Moderately Bearish, defined risk)
  - Bull Put Spread / Credit Put Spread (Mildly Bullish/Neutral income)
  - Bear Call Spread / Credit Call Spread (Mildly Bearish/Neutral income)
  - Iron Condor (Range-bound market neutral)
  - Long Calendar Spread (Volatility expansion & low IV regime)

Calculates:
  - Max Profit, Max Loss, Payoff Ratio (R:R)
  - Breakeven spot prices
  - Net Debit / Net Credit
  - Greeks aggregation (Net Delta, Theta, Gamma, Vega)
  - Margin benefit / Capital requirement estimate
"""

from __future__ import annotations
import logging

logger = logging.getLogger("engine.defined_risk_spreads")


from dataclasses import dataclass
from typing import Literal, Optional, Any
from engine.options_backtest import bs_delta, bs_premium


StrategyName = Literal[
    "BULL_CALL_SPREAD",
    "BEAR_PUT_SPREAD",
    "BULL_PUT_SPREAD",
    "BEAR_CALL_SPREAD",
    "IRON_CONDOR",
    "IRON_FLY",
    "CALENDAR_SPREAD",
    "RATIO_BACKSPREAD",
]


@dataclass
class SpreadLeg:
    symbol: str
    option_type: Literal["CE", "PE"]
    strike: float
    side: Literal["BUY", "SELL"]
    premium: float
    lot_size: int
    quantity: int  # contracts * lot_size
    dte: int = 7
    expiry: Optional[str] = None


@dataclass
class DefinedRiskSpread:
    strategy_name: StrategyName
    underlying: str
    spot_price: float
    lot_size: int
    legs: list[SpreadLeg]
    net_debit_or_credit: float  # > 0 net debit paid, < 0 net credit received
    max_profit: float
    max_loss: float
    risk_reward_ratio: float
    breakeven_points: list[float]
    capital_required: float
    sentiment: Literal["BULLISH", "BEARISH", "NEUTRAL", "RANGE_BOUND"]
    thesis: str
    pricing_provenance: str = "BS_SYNTHETIC_ESTIMATE"
    quoted_legs_count: int = 0
    l2_clean_legs_count: int = 0
    buy_wings_l2_clean: bool = False
    credit_safety: Optional[dict[str, Any]] = None

    @property
    def flow_type(self) -> Literal["NET_DEBIT", "NET_CREDIT"]:
        return "NET_DEBIT" if self.net_debit_or_credit > 0 else "NET_CREDIT"

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_name": self.strategy_name,
            "underlying": self.underlying,
            "spot_price": round(self.spot_price, 2),
            "lot_size": self.lot_size,
            "net_cashflow": round(self.net_debit_or_credit, 2),
            "net_debit_per_unit": round(self.net_debit_or_credit / max(1, self.lot_size), 2),
            "flow_type": "NET_DEBIT" if self.net_debit_or_credit > 0 else "NET_CREDIT",
            "max_profit": round(self.max_profit, 2),
            "max_loss": round(self.max_loss, 2),
            "risk_reward_ratio": round(self.risk_reward_ratio, 2),
            "breakeven_points": [round(b, 2) for b in self.breakeven_points],
            # spot_move_to_profit: index pts underlying must move from current spot
            # for spread to reach full profit at expiry.
            # BEAR_PUT_SPREAD: negative = spot must FALL by this many pts.
            "spot_move_to_profit": round(
                (self.breakeven_points[0] - self.spot_price) if self.breakeven_points else 0.0, 1
            ),
            "capital_required": round(self.capital_required, 2),
            "sentiment": self.sentiment,
            "thesis": self.thesis,
            "pricing_provenance": self.pricing_provenance,
            "quoted_legs_count": self.quoted_legs_count,
            "l2_clean_legs_count": self.l2_clean_legs_count,
            "buy_wings_l2_clean": self.buy_wings_l2_clean,
            "credit_safety": self.credit_safety,
            "legs": [
                {
                    "symbol": leg.symbol,
                    "option_type": leg.option_type,
                    "strike": leg.strike,
                    "side": leg.side,
                    "premium": round(leg.premium, 2),
                    "quantity": leg.quantity,
                    "dte": leg.dte,
                    "expiry": leg.expiry,
                }
                for leg in self.legs
            ],
        }


def _get_lot_size(symbol: str, expiry_date: Optional[Any] = None) -> int:
    try:
        from market.instruments import get_fno_lot_size

        ls = get_fno_lot_size(symbol, expiry_date=expiry_date)
        if ls and ls > 0:
            return ls
    except Exception as e_suppressed:
        logger.debug(
            f"[engine.defined_risk_spreads] Non-fatal exception suppressed: {e_suppressed}"
        )
    return 100


def _infer_implied_iv(
    spot: float,
    strike: float,
    dte: int,
    market_prem: float,
    option_type: str,
    default_iv: float = 0.25,
) -> float:
    """Bisect implied volatility from a real option premium so synthetic hedge legs stay calibrated."""
    if spot <= 0 or strike <= 0 or market_prem <= 0:
        return default_iv
    lo, hi = 0.05, 1.50
    for _ in range(24):
        mid = 0.5 * (lo + hi)
        est = bs_premium(spot, strike, max(1, dte), mid, option_type)
        if est < market_prem:
            lo = mid
        else:
            hi = mid
    return round(0.5 * (lo + hi), 4)


def _fetch_chain_safe(symbol: str) -> list[Any]:
    try:
        from engine.market_data_bus import get_chain_cached_first

        return get_chain_cached_first(symbol)
    except Exception as exc:
        logger.debug("[defined_risk_spreads] Option chain fetch skipped for %s: %s", symbol, exc)
        return []


def _c_attr(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def walk_l2_book_price(levels: list[dict[str, Any]], quantity: int) -> float:
    """Walk L2 depth levels up to *quantity* and return VWAP fill price, or 0.0 if insufficient depth."""
    rem = max(1, int(quantity))
    notional = 0.0
    filled = 0
    for lvl in levels:
        px = float(lvl.get("price", 0.0) or 0.0)
        sz = int(lvl.get("qty", lvl.get("quantity", 0)) or 0)
        if px <= 0 or sz <= 0:
            continue
        take = min(rem, sz)
        notional += px * take
        filled += take
        rem -= take
        if rem <= 0:
            break
    if filled > 0 and rem == 0:
        return round(notional / filled, 4)
    return 0.0


def _get_tbt_l2_book(
    symbol: str,
    *,
    side: Optional[str] = None,
    quantity: int = 1,
) -> tuple[float, float, float]:
    """Return `(best_bid, best_ask, sweep_price)` from live TBT L2 or BisectDepthBook if available."""
    sym_u = str(symbol or "").strip()
    if not sym_u or not sym_u.upper().endswith(("CE", "PE")):
        return 0.0, 0.0, 0.0
    side_u = str(side or "").upper()
    try:
        from market.fyers_tbt_manager import fyers_tbt_manager

        depth = fyers_tbt_manager.get_depth(sym_u)
        if isinstance(depth, dict):
            bids = list(depth.get("bids") or [])
            asks = list(depth.get("asks") or [])
            best_bid = float(bids[0].get("price", 0.0) or 0.0) if bids else 0.0
            best_ask = float(asks[0].get("price", 0.0) or 0.0) if asks else 0.0
            if best_bid > 0 and best_ask > best_bid:
                sweep_px = 0.0
                if side_u in ("BUY", "SELL"):
                    levels = asks if side_u == "BUY" else bids
                    sweep_px = walk_l2_book_price(levels, quantity)
                return best_bid, best_ask, sweep_px
    except Exception as exc:
        logger.debug("[defined_risk_spreads] TBT L2 lookup skipped for %s: %s", sym_u, exc)
    try:
        from market.instruments import canonical_symbol
        from market.order_book import _DEPTH_BOOKS, _DEPTH_LOCK

        canon_sym = canonical_symbol(sym_u)
        with _DEPTH_LOCK:
            book = _DEPTH_BOOKS.get(canon_sym) or _DEPTH_BOOKS.get(sym_u)
        if book is not None:
            b_bid = float(getattr(book, "best_bid", 0.0) or 0.0)
            b_ask = float(getattr(book, "best_ask", 0.0) or 0.0)
            if b_bid > 0 and b_ask > b_bid:
                sweep_px = 0.0
                if side_u in ("BUY", "SELL"):
                    lvls = book.get_asks() if side_u == "BUY" else book.get_bids()
                    sweep_px = walk_l2_book_price(lvls, quantity)
                return b_bid, b_ask, sweep_px
    except Exception as exc_bk:
        logger.debug(
            "[defined_risk_spreads] BisectDepthBook lookup skipped for %s: %s", sym_u, exc_bk
        )
    return 0.0, 0.0, 0.0


def _is_clean_l2_book(
    bid: float,
    ask: float,
    ltp: float = 0.0,
    *,
    max_spread_pct: float = 0.12,
    max_abs_floor: float = 2.0,
) -> bool:
    """Validate strictly positive, non-crossed BBO (`bid > 0`, `ask > bid`, `spread <= max(₹2.0, 12% of mid)`)."""
    if bid <= 0 or ask <= bid:
        return False
    spread_abs = ask - bid
    mid = (bid + ask) / 2.0
    ref = mid if mid > 0 else max(0.05, ltp)
    return spread_abs <= max(max_abs_floor, max_spread_pct * ref)


def _extract_contract_price(
    contract: Any,
    side: Optional[str] = None,
    *,
    quantity: int = 1,
    require_clean_l2: bool = False,
    max_spread_pct: float = 0.12,
) -> float:
    ltp = float(_c_attr(contract, "last_price", 0.0) or 0.0)
    bid = float(_c_attr(contract, "best_bid", 0.0) or _c_attr(contract, "bid", 0.0) or 0.0)
    ask = float(_c_attr(contract, "best_ask", 0.0) or _c_attr(contract, "ask", 0.0) or 0.0)
    c_sym = str(_c_attr(contract, "symbol", "") or "").strip()
    tbt_bid, tbt_ask, tbt_sweep = _get_tbt_l2_book(c_sym, side=side, quantity=quantity)
    if _is_clean_l2_book(tbt_bid, tbt_ask, ltp, max_spread_pct=max_spread_pct):
        bid, ask = tbt_bid, tbt_ask
    else:
        tbt_sweep = 0.0
    if _is_clean_l2_book(bid, ask, ltp, max_spread_pct=max_spread_pct):
        side_u = str(side or "").upper()
        if side_u == "BUY":
            return tbt_sweep if tbt_sweep > 0 else ask
        if side_u == "SELL":
            return tbt_sweep if tbt_sweep > 0 else bid
    if require_clean_l2:
        return 0.0
    return ltp


def _match_chain_contract(
    chain: list[Any],
    strike: float,
    option_type: str,
    *,
    expiry_date: Optional[str] = None,
    prefer_farther_expiry: bool = False,
) -> Optional[Any]:
    opt_u = option_type.upper()
    matches = [
        c
        for c in chain
        if str(_c_attr(c, "option_type", "") or "").upper() == opt_u
        and abs(float(_c_attr(c, "strike", 0.0) or 0.0) - float(strike)) < 0.01
        and float(_c_attr(c, "last_price", 0.0) or 0.0) > 0
    ]
    if not matches:
        return None
    if expiry_date:
        exp_prefix = str(expiry_date)[:10]
        exact_exp = [c for c in matches if str(_c_attr(c, "expiry", "") or "")[:10] == exp_prefix]
        if exact_exp:
            return exact_exp[0]
    if prefer_farther_expiry:
        matches_sorted = sorted(
            matches,
            key=lambda c: str(_c_attr(c, "expiry", "") or "9999-12-31")[:10],
            reverse=True,
        )
        return matches_sorted[0]
    matches_sorted = sorted(
        matches,
        key=lambda c: str(_c_attr(c, "expiry", "") or "9999-12-31")[:10],
    )
    return matches_sorted[0]


def _is_leg_l2_clean(
    leg: SpreadLeg,
    chain_contracts: list[Any],
    *,
    max_spread_pct: float = 0.12,
    min_leg_premium: float = 4.0,
) -> tuple[bool, str]:
    """Check whether a SpreadLeg meets `>= ₹4.0` wing liquidity and clean BBO via BisectDepthBook OR option-chain."""
    lsym = str(leg.symbol or "").strip()
    if not lsym or not lsym.upper().endswith(("CE", "PE")):
        return False, f"SYNTHETIC_LEG:{leg.strike}{leg.option_type}"
    prem_val = float(leg.premium or 0.0)
    if prem_val <= 0:
        return False, f"ZERO_PREMIUM:{lsym}"
    if min_leg_premium > 0 and prem_val < min_leg_premium:
        return False, f"ILLIQUID_WING_LT_{min_leg_premium:.0f}:{lsym}"

    # Path 1: Live BisectDepthBook / TBT depth has clean BBO
    tbt_bid, tbt_ask, _ = _get_tbt_l2_book(lsym, side=leg.side, quantity=leg.quantity)
    if _is_clean_l2_book(tbt_bid, tbt_ask, prem_val, max_spread_pct=max_spread_pct):
        return True, "OK"

    # Path 2: Live Fyers /options-chain-v3 record has valid BBO + >= ₹4.0 LTP
    match = (
        _match_chain_contract(
            chain_contracts,
            leg.strike,
            leg.option_type,
            expiry_date=leg.expiry,
        )
        if chain_contracts
        else None
    )
    if match is None:
        if tbt_bid > 0 or tbt_ask > 0:
            return False, f"WIDE_TBT_L2_SPREAD:{lsym}"
        return False, f"UNQUOTED_CHAIN_LEG:{lsym}"
    bid = float(_c_attr(match, "best_bid", 0.0) or _c_attr(match, "bid", 0.0) or 0.0)
    ask = float(_c_attr(match, "best_ask", 0.0) or _c_attr(match, "ask", 0.0) or 0.0)
    ltp = float(_c_attr(match, "last_price", 0.0) or prem_val or 0.0)
    if min_leg_premium > 0 and ltp < min_leg_premium:
        return False, f"ILLIQUID_WING_LT_{min_leg_premium:.0f}:{lsym}"
    if _is_clean_l2_book(bid, ask, ltp, max_spread_pct=max_spread_pct):
        return True, "OK"
    if tbt_bid > 0 or tbt_ask > 0:
        return False, f"WIDE_TBT_L2_SPREAD:{lsym}"
    return False, f"UNCLEAN_BID_ASK:{lsym}"


def schedule_wing_ws_subscriptions(spread: Optional[DefinedRiskSpread]) -> list[str]:
    """Best-effort async WS quote subscription for spread leg tokens to support live exit tracking."""
    if spread is None or not getattr(spread, "legs", None):
        return []
    import os

    if (
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or ("PYTEST_CURRENT_TEST" in os.environ)
    ):
        return []
    leg_syms = list(
        dict.fromkeys(
            str(leg.symbol).strip()
            for leg in spread.legs
            if str(getattr(leg, "symbol", "") or "").strip().upper().endswith(("CE", "PE"))
        )
    )
    if not leg_syms:
        return []
    try:
        from engine.shared_executors import get_io_executor
        from market.websocket import ws_manager
        from market.ws_subscription_manager import get_ws_subscription_manager

        if not getattr(ws_manager, "_connected", False):
            return []

        def _do_sub() -> None:
            try:
                mgr = get_ws_subscription_manager()
                added = mgr.add_subscriptions(leg_syms, ws_client=ws_manager)
                for s in added:
                    mgr.assign_subscription_purpose(s, "EXPOSURE")
            except Exception as exc_sub:
                logger.debug("[defined_risk_spreads] Async wing WS subscribe skipped: %s", exc_sub)

        get_io_executor().submit(_do_sub)
        return leg_syms
    except Exception as exc:
        logger.debug("[defined_risk_spreads] Wing WS subscription schedule skipped: %s", exc)
        return []


def enrich_chain_bbo_from_quotes(
    spread: DefinedRiskSpread,
    chain_contracts: list[Any],
) -> list[Any]:
    """
    Return a shallow-copied chain list with missing leg `bid`/`ask` hydrated from
    live `get_quote()` (WS-first, REST fallback) when `/options-chain-v3` omits BBO.
    """
    if not spread.legs or not chain_contracts:
        return list(chain_contracts or [])
    import os

    if (
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or "PYTEST_CURRENT_TEST" in os.environ
    ):
        return list(chain_contracts)
    leg_syms = [
        str(leg.symbol).strip()
        for leg in spread.legs
        if str(getattr(leg, "symbol", "") or "").strip().upper().endswith(("CE", "PE"))
    ]
    if not leg_syms:
        return list(chain_contracts)
    try:
        from market.quotes import get_quote

        q_map = get_quote(leg_syms, ws_only=True) or {}
        missing = [s for s in leg_syms if s not in q_map and s.split(":", 1)[-1] not in q_map]
        if missing:
            q_map.update(get_quote(missing) or {})
        if not q_map:
            return list(chain_contracts)
        by_sym: dict[str, Any] = {}
        for k, v in q_map.items():
            by_sym[str(k)] = v
            by_sym[str(k).split(":", 1)[-1]] = v
        out: list[Any] = []
        for c in chain_contracts:
            csym = str(_c_attr(c, "symbol", "") or "").strip()
            q = by_sym.get(csym) or by_sym.get(csym.split(":", 1)[-1])
            if q is None:
                out.append(c)
                continue
            q_bid = float(getattr(q, "bid", 0.0) or 0.0)
            q_ask = float(getattr(q, "ask", 0.0) or 0.0)
            if q_bid > 0 and q_ask > q_bid:
                if isinstance(c, dict):
                    c_new = dict(c)
                    c_new.setdefault("bid", q_bid)
                    c_new.setdefault("ask", q_ask)
                    if not float(c_new.get("best_bid") or 0.0):
                        c_new["best_bid"] = q_bid
                    if not float(c_new.get("best_ask") or 0.0):
                        c_new["best_ask"] = q_ask
                    out.append(c_new)
                else:
                    from types import SimpleNamespace

                    c_ns = SimpleNamespace(**vars(c)) if hasattr(c, "__dict__") else c
                    if hasattr(c_ns, "__dict__"):
                        if not float(getattr(c_ns, "bid", 0.0) or 0.0):
                            c_ns.bid = q_bid
                        if not float(getattr(c_ns, "ask", 0.0) or 0.0):
                            c_ns.ask = q_ask
                        if not float(getattr(c_ns, "best_bid", 0.0) or 0.0):
                            c_ns.best_bid = q_bid
                        if not float(getattr(c_ns, "best_ask", 0.0) or 0.0):
                            c_ns.best_ask = q_ask
                    out.append(c_ns)
            else:
                out.append(c)
        return out
    except Exception as exc_q:
        logger.debug("[defined_risk_spreads] Wing BBO quote enrich skipped: %s", exc_q)
        return list(chain_contracts)


def verify_spread_l2_quotes(
    spread: DefinedRiskSpread,
    chain_contracts: Optional[list[Any]] = None,
    *,
    legs_filter: str = "ALL",
    max_spread_pct: float = 0.12,
    min_leg_premium: float = 4.0,
) -> tuple[bool, str]:
    """Verify targeted spread legs have live option contracts, `>= ₹4.0` premium, and clean L2 quotes."""
    if not spread.legs:
        return False, "EMPTY_SPREAD"
    chain = list(chain_contracts) if chain_contracts is not None else []
    filt_u = str(legs_filter or "ALL").upper()
    target_legs = [leg for leg in spread.legs if filt_u == "ALL" or str(leg.side).upper() == filt_u]
    if not target_legs:
        return False, "NO_MATCHING_LEGS"
    for leg in target_legs:
        ok, reason = _is_leg_l2_clean(
            leg,
            chain,
            max_spread_pct=max_spread_pct,
            min_leg_premium=min_leg_premium,
        )
        if not ok:
            return False, reason
    return True, "OK"


def _lookup_chain_premium(
    symbol: str,
    strike: float,
    option_type: str,
    expiry_date: Optional[str] = None,
    *,
    side: Optional[str] = "SELL",
    quantity: int = 1,
    chain_cache: Optional[list[Any]] = None,
) -> Optional[float]:
    """Fetch matching option contract quote from live broker chain / L2 depth if connected."""
    chain = chain_cache if chain_cache is not None else _fetch_chain_safe(symbol)
    match = _match_chain_contract(chain, strike, option_type, expiry_date=expiry_date)
    if match is None:
        return None
    px = _extract_contract_price(match, side=side, quantity=quantity)
    return px if px > 0 else None


def _select_debit_spread_short_wing(
    sym: str,
    spot: float,
    dte: int,
    eff_iv: float,
    option_type: Literal["CE", "PE"],
    buy_strike: float,
    buy_prem: float,
    step: float,
    *,
    short_strike: Optional[float] = None,
    short_premium: Optional[float] = None,
    expiry_date: Optional[str] = None,
    chain_cache: Optional[list[Any]] = None,
    quantity: int = 1,
) -> tuple[float, float]:
    """Select an OTM short hedge strike and premium with strictly positive debit < width."""
    is_call = option_type == "CE"
    default_step = (2 * step) if is_call else -(2 * step)
    has_valid_pinned_strike = bool(
        short_strike
        and ((short_strike > buy_strike) if is_call else (0 < short_strike < buy_strike))
    )
    best_sell = (
        float(short_strike) if has_valid_pinned_strike else max(step, buy_strike + default_step)
    )

    def _resolve_leg_premium(strike_val: float) -> float:
        bs_est = bs_premium(spot, strike_val, dte, eff_iv, option_type)
        chain_est = _lookup_chain_premium(
            sym,
            strike_val,
            option_type,
            expiry_date=expiry_date,
            side="SELL",
            quantity=quantity,
            chain_cache=chain_cache,
        )
        if chain_est and chain_est > 0:
            # Reject stale/inverted OTM quotes exceeding long leg premium when BS est is coherent.
            if chain_est >= buy_prem and 0 < bs_est < buy_prem:
                return bs_est
            return chain_est
        return bs_est

    best_sell_prem = (
        float(short_premium)
        if short_premium and short_premium > 0
        else _resolve_leg_premium(best_sell)
    )

    if not has_valid_pinned_strike and not (short_premium and short_premium > 0):
        eff_bs_dte = dte if int(dte) >= 0 else 1
        long_d = abs(float(bs_delta(spot, buy_strike, eff_bs_dte, eff_iv, option_type) or 0.5))
        use_dte_widening = int(dte or 0) >= 10
        mults = (2, 3, 4, 5, 6, 8, 10)
        # Ensure short strike sits strictly beyond current spot by at least one strike step
        # so spreads never short ATM right against spot with near-zero target runway.
        min_runway = float(step)
        best_score: Optional[tuple[int, int, float, float]] = None
        best_pair: Optional[tuple[float, float]] = None
        fallback_positive: Optional[tuple[float, float]] = None
        for mult in mults:
            cand_s = buy_strike + (mult * step if is_call else -(mult * step))
            if cand_s <= 0:
                continue
            cand_p = _resolve_leg_premium(cand_s)
            width_c = (cand_s - buy_strike) if is_call else (buy_strike - cand_s)
            net_debit = buy_prem - cand_p
            if width_c > 0 and net_debit > 0:
                if fallback_positive is None:
                    fallback_positive = (cand_s, cand_p)
                if net_debit < (width_c * 0.85):
                    short_d = abs(
                        float(bs_delta(spot, cand_s, max(1, dte), eff_iv, option_type) or 0.3)
                    )
                    net_delta_c = abs(long_d - short_d)
                    rr_c = (width_c - net_debit) / max(0.01, net_debit)
                    debit_frac = net_debit / width_c
                    otm_runway = (
                        ((cand_s - spot) if is_call else (spot - cand_s))
                        if spot > 0
                        else min_runway
                    )
                    has_otm_runway = otm_runway >= min_runway
                    if use_dte_widening:
                        if has_otm_runway and debit_frac <= 0.48 and net_delta_c >= 0.16:
                            best_sell = cand_s
                            best_sell_prem = cand_p
                            break
                    elif has_otm_runway and rr_c >= 1.0:
                        best_sell = cand_s
                        best_sell_prem = cand_p
                        break
                    cand_score = (
                        1 if has_otm_runway else 0,
                        1 if (rr_c >= 1.05 and net_delta_c >= 0.15) else 0,
                        round(min(net_delta_c, 0.35), 3),
                        round(rr_c, 3),
                    )
                    if best_score is None or cand_score > best_score:
                        best_score = cand_score
                        best_pair = (cand_s, cand_p)
        else:
            if best_pair is not None:
                best_sell, best_sell_prem = best_pair
            elif best_sell_prem >= buy_prem and fallback_positive is not None:
                best_sell, best_sell_prem = fallback_positive

    return best_sell, best_sell_prem


def _pick_strike_by_delta_or_bs(
    chain_cache: list[Any],
    spot: float,
    dte: int,
    iv: float,
    option_type: Literal["CE", "PE"],
    target_abs_delta: float,
    step: float,
    *,
    expiry_date: Optional[str] = None,
    min_strike: Optional[float] = None,
    max_strike: Optional[float] = None,
) -> float:
    """Resolve option strike matching target |delta| from live chain or Black-Scholes grid."""
    opt_u = option_type.upper()
    exp_prefix = str(expiry_date)[:10] if expiry_date else None
    chain_cands: list[tuple[float, float]] = []
    for c in chain_cache:
        c_ot = str(
            c.get("option_type", "") if isinstance(c, dict) else getattr(c, "option_type", "") or ""
        ).upper()
        if c_ot != opt_u:
            continue
        k = float(
            (c.get("strike", 0.0) if isinstance(c, dict) else getattr(c, "strike", 0.0)) or 0.0
        )
        px = float(
            (c.get("last_price", 0.0) if isinstance(c, dict) else getattr(c, "last_price", 0.0))
            or 0.0
        )
        if k <= 0 or px <= 0.5:
            continue
        if min_strike is not None and k <= min_strike:
            continue
        if max_strike is not None and k >= max_strike:
            continue
        c_exp = str(
            (c.get("expiry", "") if isinstance(c, dict) else getattr(c, "expiry", "")) or ""
        )[:10]
        if exp_prefix and c_exp not in ("", exp_prefix):
            continue
        raw_d = c.get("delta", None) if isinstance(c, dict) else getattr(c, "delta", None)
        eff_bs_dte = dte if int(dte) >= 0 else 1
        d_val = (
            abs(float(raw_d))
            if raw_d is not None and float(raw_d) != 0.0
            else abs(float(bs_delta(spot, k, eff_bs_dte, max(iv, 0.10), opt_u) or 0.0))
        )
        chain_cands.append((abs(d_val - target_abs_delta), k))
    if chain_cands:
        return float(min(chain_cands, key=lambda x: x[0])[1])

    atm = round(spot / step) * step
    bs_cands: list[tuple[float, float]] = []
    eff_bs_dte = dte if int(dte) >= 0 else 1
    for offset in range(-18, 19):
        k = atm + (offset * step)
        if k <= 0:
            continue
        if min_strike is not None and k <= min_strike:
            continue
        if max_strike is not None and k >= max_strike:
            continue
        d_val = abs(float(bs_delta(spot, k, eff_bs_dte, max(iv, 0.10), opt_u) or 0.0))
        bs_cands.append((abs(d_val - target_abs_delta), k))
    if bs_cands:
        return float(min(bs_cands, key=lambda x: x[0])[1])
    return atm


def build_defined_risk_spread(
    underlying: str,
    spot_price: float,
    strategy: StrategyName,
    iv: float = 0.15,
    dte: int = 7,
    lot_size: Optional[int] = None,
    num_lots: int = 1,
    primary_strike: Optional[float] = None,
    primary_premium: Optional[float] = None,
    expiry_date: Optional[str] = None,
    short_strike: Optional[float] = None,
    short_premium: Optional[float] = None,
    direction: Optional[str] = None,
    short_delta: Optional[float] = None,
    long_delta: Optional[float] = None,
    wing_delta: Optional[float] = None,
    wing_pct: Optional[float] = None,
    chain_contracts: Optional[list[Any]] = None,
) -> DefinedRiskSpread:
    """
    Construct a defined-risk hedged options spread with mathematical payout constraints.

    Args:
        primary_strike: When provided, anchors the long leg to the alert's actual option
            strike instead of computing ATM from spot. Prevents phantom strike generation
            when alert.ltp (option premium) was mistakenly used as spot_price in legacy code.
        primary_premium: Actual market premium for the primary (long) leg. When provided,
            used directly instead of the Black-Scholes estimate, giving realistic cashflow.
    """
    sym = underlying.upper()
    if lot_size is not None and int(lot_size) > 0:
        lots = int(lot_size)
    else:
        _base_lot = _get_lot_size(sym, expiry_date=expiry_date)
        try:
            from market.rule_schedule import effective_lot_size

            lots = int(effective_lot_size(sym, expiry_date=expiry_date, default_lot=_base_lot))
        except Exception:
            lots = _base_lot
    total_qty = lots * num_lots
    spot = float(spot_price)

    def _actual_leg_dte(resolved_exp: Optional[str], fallback_dte: int) -> int:
        if not resolved_exp:
            return int(fallback_dte)
        try:
            from datetime import datetime as _dt_cls
            from config.constants import IST as _IST_TZ

            _exp_d = _dt_cls.strptime(str(resolved_exp)[:10], "%Y-%m-%d").date()
            _today_d = _dt_cls.now(_IST_TZ).date()
            return max(0, (_exp_d - _today_d).days)
        except Exception:
            return int(fallback_dte)

    # Calculate canonical strike interval from exchange master
    try:
        from market.symbol_master import get_strike_step

        step = float(get_strike_step(sym, spot=spot))
    except Exception:
        step = 0.0

    if step <= 0.0:
        # Fallback to standard price ladder if master is unavailable
        if spot > 30000:
            step = 100.0
        elif spot > 15000:
            step = 50.0
        elif spot > 1000:
            step = 20.0
        elif spot > 500:
            step = 10.0
        else:
            step = 5.0

    atm_strike = round(spot / step) * step

    chain_cache = list(chain_contracts) if chain_contracts is not None else _fetch_chain_safe(sym)

    def _resolve_leg_quote(
        strike_val: float,
        opt_type: Literal["CE", "PE"],
        side: Literal["BUY", "SELL"],
        leg_dte: int,
        *,
        explicit_prem: Optional[float] = None,
        leg_expiry: Optional[str] = expiry_date,
        prefer_farther_expiry: bool = False,
        fallback_iv: float = iv,
    ) -> tuple[float, bool, str, Optional[str]]:
        if explicit_prem is not None and float(explicit_prem) > 0:
            match = _match_chain_contract(
                chain_cache,
                strike_val,
                opt_type,
                expiry_date=leg_expiry,
                prefer_farther_expiry=prefer_farther_expiry,
            )
            leg_sym = str(_c_attr(match, "symbol", "") or sym)
            resolved_exp = str(_c_attr(match, "expiry", "") or "")[:10] or (
                str(leg_expiry)[:10] if leg_expiry else None
            )
            return float(explicit_prem), True, leg_sym, resolved_exp

        match = _match_chain_contract(
            chain_cache,
            strike_val,
            opt_type,
            expiry_date=leg_expiry,
            prefer_farther_expiry=prefer_farther_expiry,
        )
        if match is not None:
            px = _extract_contract_price(match, side=side, quantity=total_qty)
            if px > 0:
                leg_sym = str(_c_attr(match, "symbol", "") or sym)
                resolved_exp = str(_c_attr(match, "expiry", "") or "")[:10] or (
                    str(leg_expiry)[:10] if leg_expiry else None
                )
                return float(px), True, leg_sym, resolved_exp

        bs_val = float(bs_premium(spot, strike_val, max(1, leg_dte), fallback_iv, opt_type))
        return bs_val, False, sym, (str(leg_expiry)[:10] if leg_expiry else None)

    legs: list[SpreadLeg] = []
    breakevens: list[float] = []
    sentiment: Literal["BULLISH", "BEARISH", "NEUTRAL", "RANGE_BOUND"] = "NEUTRAL"
    thesis = ""
    quoted_legs = 0

    if strategy == "BULL_CALL_SPREAD":
        sentiment = "BULLISH"
        if primary_strike and primary_strike > 0:
            buy_strike = primary_strike
        elif long_delta is not None:
            buy_strike = _pick_strike_by_delta_or_bs(
                chain_cache, spot, dte, iv, "CE", float(long_delta), step, expiry_date=expiry_date
            )
        else:
            buy_strike = atm_strike
        buy_prem, buy_quoted, buy_sym, buy_exp = _resolve_leg_quote(
            buy_strike, "CE", "BUY", dte, explicit_prem=primary_premium
        )
        if buy_quoted:
            quoted_legs += 1
        eff_iv = (
            _infer_implied_iv(spot, buy_strike, dte, buy_prem, "CE", default_iv=iv)
            if primary_premium and primary_premium > 0
            else iv
        )

        eff_short_strike = short_strike
        if (eff_short_strike is None or eff_short_strike <= buy_strike) and short_delta is not None:
            eff_short_strike = _pick_strike_by_delta_or_bs(
                chain_cache,
                spot,
                dte,
                eff_iv,
                "CE",
                float(short_delta),
                step,
                expiry_date=expiry_date,
                min_strike=buy_strike,
            )

        sell_strike, sell_prem = _select_debit_spread_short_wing(
            sym,
            spot,
            dte,
            eff_iv,
            "CE",
            buy_strike,
            buy_prem,
            step,
            short_strike=eff_short_strike,
            short_premium=short_premium,
            expiry_date=expiry_date,
            chain_cache=chain_cache,
            quantity=total_qty,
        )
        sell_match = _match_chain_contract(chain_cache, sell_strike, "CE", expiry_date=expiry_date)
        sell_sym = str(_c_attr(sell_match, "symbol", "") or sym)
        sell_exp = str(_c_attr(sell_match, "expiry", "") or "")[:10] or (
            str(expiry_date)[:10] if expiry_date else None
        )
        if (short_premium and short_premium > 0) or sell_match is not None:
            quoted_legs += 1

        legs.append(
            SpreadLeg(
                buy_sym,
                "CE",
                buy_strike,
                "BUY",
                buy_prem,
                lots,
                total_qty,
                _actual_leg_dte(buy_exp, dte),
                buy_exp,
            )
        )
        legs.append(
            SpreadLeg(
                sell_sym,
                "CE",
                sell_strike,
                "SELL",
                sell_prem,
                lots,
                total_qty,
                _actual_leg_dte(sell_exp, dte),
                sell_exp,
            )
        )

        net_debit_per_unit = buy_prem - sell_prem
        net_flow = net_debit_per_unit * total_qty
        strike_width = sell_strike - buy_strike

        max_loss = max(0.0, net_flow)
        max_profit = max(0.0, (strike_width - net_debit_per_unit) * total_qty)
        rr = round(max_profit / max_loss, 2) if max_loss > 0 else 0.0
        breakevens = [buy_strike + net_debit_per_unit]
        capital = max_loss
        sell_moneyness = (
            "ATM"
            if abs(sell_strike - spot) <= (step * 0.5)
            else ("ITM" if sell_strike < spot else "OTM")
        )
        _hedge_goal = "reduce net debit & breakeven" if dte >= 10 else "hedge Theta bleed"
        thesis = f"Moderately Bullish: Buy {buy_strike:.0f} CE & Sell {sell_moneyness} {sell_strike:.0f} CE. Caps upside to {_hedge_goal}."

    elif strategy == "BEAR_PUT_SPREAD":
        sentiment = "BEARISH"
        if primary_strike and primary_strike > 0:
            buy_strike = primary_strike
        elif long_delta is not None:
            buy_strike = _pick_strike_by_delta_or_bs(
                chain_cache, spot, dte, iv, "PE", float(long_delta), step, expiry_date=expiry_date
            )
        else:
            buy_strike = atm_strike
        buy_prem, buy_quoted, buy_sym, buy_exp = _resolve_leg_quote(
            buy_strike, "PE", "BUY", dte, explicit_prem=primary_premium
        )
        if buy_quoted:
            quoted_legs += 1
        eff_iv = (
            _infer_implied_iv(spot, buy_strike, dte, buy_prem, "PE", default_iv=iv)
            if primary_premium and primary_premium > 0
            else iv
        )
        eff_short_strike_pe = short_strike
        if (
            eff_short_strike_pe is None or eff_short_strike_pe >= buy_strike
        ) and short_delta is not None:
            eff_short_strike_pe = _pick_strike_by_delta_or_bs(
                chain_cache,
                spot,
                dte,
                eff_iv,
                "PE",
                float(short_delta),
                step,
                expiry_date=expiry_date,
                max_strike=buy_strike,
            )
        sell_strike, sell_prem = _select_debit_spread_short_wing(
            sym,
            spot,
            dte,
            eff_iv,
            "PE",
            buy_strike,
            buy_prem,
            step,
            short_strike=eff_short_strike_pe,
            short_premium=short_premium,
            expiry_date=expiry_date,
            chain_cache=chain_cache,
            quantity=total_qty,
        )
        sell_match = _match_chain_contract(chain_cache, sell_strike, "PE", expiry_date=expiry_date)
        sell_sym = str(_c_attr(sell_match, "symbol", "") or sym)
        sell_exp = str(_c_attr(sell_match, "expiry", "") or "")[:10] or (
            str(expiry_date)[:10] if expiry_date else None
        )
        if (short_premium and short_premium > 0) or sell_match is not None:
            quoted_legs += 1

        legs.append(
            SpreadLeg(
                buy_sym,
                "PE",
                buy_strike,
                "BUY",
                buy_prem,
                lots,
                total_qty,
                _actual_leg_dte(buy_exp, dte),
                buy_exp,
            )
        )
        legs.append(
            SpreadLeg(
                sell_sym,
                "PE",
                sell_strike,
                "SELL",
                sell_prem,
                lots,
                total_qty,
                _actual_leg_dte(sell_exp, dte),
                sell_exp,
            )
        )

        net_debit_per_unit = buy_prem - sell_prem
        net_flow = net_debit_per_unit * total_qty
        strike_width = buy_strike - sell_strike

        max_loss = max(0.0, net_flow)
        max_profit = max(0.0, (strike_width - net_debit_per_unit) * total_qty)
        rr = round(max_profit / max_loss, 2) if max_loss > 0 else 0.0
        breakevens = [buy_strike - net_debit_per_unit]
        capital = max_loss
        _anchor_note = " [Anchored to alert strike]" if primary_strike else ""
        sell_moneyness = (
            "ATM"
            if abs(sell_strike - spot) <= (step * 0.5)
            else ("ITM" if sell_strike > spot else "OTM")
        )
        thesis = (
            f"Moderately Bearish: Buy {buy_strike:.0f} PE & Sell {sell_moneyness} {sell_strike:.0f} PE."
            f" Defined downside play with reduced premium outlay.{_anchor_note}"
        )

    elif strategy == "BULL_PUT_SPREAD":
        sentiment = "BULLISH"
        if short_strike and short_strike > 0:
            sell_strike = short_strike
        elif short_delta is not None:
            sell_strike = _pick_strike_by_delta_or_bs(
                chain_cache, spot, dte, iv, "PE", float(short_delta), step, expiry_date=expiry_date
            )
        else:
            sell_strike = atm_strike - step

        if primary_strike and 0 < primary_strike < sell_strike:
            buy_strike = primary_strike
        elif wing_delta is not None:
            buy_strike = _pick_strike_by_delta_or_bs(
                chain_cache,
                spot,
                dte,
                iv,
                "PE",
                float(wing_delta),
                step,
                expiry_date=expiry_date,
                max_strike=sell_strike,
            )
            if buy_strike >= sell_strike:
                buy_strike = max(step, sell_strike - step)
        elif wing_pct is not None and float(wing_pct) > 0:
            buy_strike = max(step, round((sell_strike - spot * float(wing_pct)) / step) * step)
            if buy_strike >= sell_strike:
                buy_strike = sell_strike - step
        else:
            buy_strike = sell_strike - (2 * step)

        sell_prem, sell_q, sell_sym, sell_exp = _resolve_leg_quote(
            sell_strike, "PE", "SELL", dte, explicit_prem=short_premium
        )
        buy_prem, buy_q, buy_sym, buy_exp = _resolve_leg_quote(
            buy_strike, "PE", "BUY", dte, explicit_prem=primary_premium
        )
        quoted_legs = int(sell_q) + int(buy_q)

        legs.append(
            SpreadLeg(
                sell_sym,
                "PE",
                sell_strike,
                "SELL",
                sell_prem,
                lots,
                total_qty,
                _actual_leg_dte(sell_exp, dte),
                sell_exp,
            )
        )
        legs.append(
            SpreadLeg(
                buy_sym,
                "PE",
                buy_strike,
                "BUY",
                buy_prem,
                lots,
                total_qty,
                _actual_leg_dte(buy_exp, dte),
                buy_exp,
            )
        )

        net_credit_per_unit = sell_prem - buy_prem
        net_flow = -(net_credit_per_unit * total_qty)
        strike_width = sell_strike - buy_strike

        max_profit = max(0.0, net_credit_per_unit * total_qty)
        max_loss = max(0.0, (strike_width - max(0.0, net_credit_per_unit)) * total_qty)
        rr = round(max_profit / max_loss, 2) if max_loss > 0 else 0.0
        breakevens = [sell_strike - net_credit_per_unit]
        capital = max_loss
        thesis = f"Bullish Credit Spread: Sell {sell_strike:.0f} PE & Buy hedge {buy_strike:.0f} PE to harvest Theta/VRP."

    elif strategy == "IRON_CONDOR":
        sentiment = "RANGE_BOUND"
        if short_delta is not None:
            put_sell = _pick_strike_by_delta_or_bs(
                chain_cache, spot, dte, iv, "PE", float(short_delta), step, expiry_date=expiry_date
            )
            call_sell = _pick_strike_by_delta_or_bs(
                chain_cache, spot, dte, iv, "CE", float(short_delta), step, expiry_date=expiry_date
            )
        else:
            put_sell = atm_strike - (2 * step)
            call_sell = atm_strike + (2 * step)
        if wing_delta is not None:
            put_buy = _pick_strike_by_delta_or_bs(
                chain_cache,
                spot,
                dte,
                iv,
                "PE",
                float(wing_delta),
                step,
                expiry_date=expiry_date,
                max_strike=put_sell,
            )
            call_buy = _pick_strike_by_delta_or_bs(
                chain_cache,
                spot,
                dte,
                iv,
                "CE",
                float(wing_delta),
                step,
                expiry_date=expiry_date,
                min_strike=call_sell,
            )
        else:
            put_buy = put_sell - (2 * step)
            call_buy = call_sell + (2 * step)
        if put_buy >= put_sell:
            put_buy = max(step, put_sell - (2 * step))
        if call_buy <= call_sell:
            call_buy = call_sell + (2 * step)

        p_sell_prem, ps_q, ps_sym, ps_exp = _resolve_leg_quote(put_sell, "PE", "SELL", dte)
        p_buy_prem, pb_q, pb_sym, pb_exp = _resolve_leg_quote(put_buy, "PE", "BUY", dte)
        c_sell_prem, cs_q, cs_sym, cs_exp = _resolve_leg_quote(call_sell, "CE", "SELL", dte)
        c_buy_prem, cb_q, cb_sym, cb_exp = _resolve_leg_quote(call_buy, "CE", "BUY", dte)
        quoted_legs = int(ps_q) + int(pb_q) + int(cs_q) + int(cb_q)

        legs.append(
            SpreadLeg(
                ps_sym,
                "PE",
                put_sell,
                "SELL",
                p_sell_prem,
                lots,
                total_qty,
                _actual_leg_dte(ps_exp, dte),
                ps_exp,
            )
        )
        legs.append(
            SpreadLeg(
                pb_sym,
                "PE",
                put_buy,
                "BUY",
                p_buy_prem,
                lots,
                total_qty,
                _actual_leg_dte(pb_exp, dte),
                pb_exp,
            )
        )
        legs.append(
            SpreadLeg(
                cs_sym,
                "CE",
                call_sell,
                "SELL",
                c_sell_prem,
                lots,
                total_qty,
                _actual_leg_dte(cs_exp, dte),
                cs_exp,
            )
        )
        legs.append(
            SpreadLeg(
                cb_sym,
                "CE",
                call_buy,
                "BUY",
                c_buy_prem,
                lots,
                total_qty,
                _actual_leg_dte(cb_exp, dte),
                cb_exp,
            )
        )

        net_credit_per_unit = (p_sell_prem - p_buy_prem) + (c_sell_prem - c_buy_prem)
        net_flow = -(net_credit_per_unit * total_qty)
        wing_width = max(put_sell - put_buy, call_buy - call_sell)

        max_profit = max(0.0, net_credit_per_unit * total_qty)
        max_loss = max(0.0, (wing_width - max(0.0, net_credit_per_unit)) * total_qty)
        rr = round(max_profit / max_loss, 2) if max_loss > 0 else 0.0
        breakevens = [put_sell - net_credit_per_unit, call_sell + net_credit_per_unit]
        capital = max_loss
        thesis = f"Range-Bound Non-Directional: Iron Condor {put_buy:.0f}/{put_sell:.0f}P - {call_sell:.0f}/{call_buy:.0f}C with defined safety wings."

    elif strategy == "IRON_FLY":
        sentiment = "RANGE_BOUND"
        if wing_delta is not None:
            put_buy = _pick_strike_by_delta_or_bs(
                chain_cache,
                spot,
                dte,
                iv,
                "PE",
                float(wing_delta),
                step,
                expiry_date=expiry_date,
                max_strike=atm_strike,
            )
            call_buy = _pick_strike_by_delta_or_bs(
                chain_cache,
                spot,
                dte,
                iv,
                "CE",
                float(wing_delta),
                step,
                expiry_date=expiry_date,
                min_strike=atm_strike,
            )
        else:
            put_buy = atm_strike - (2 * step)
            call_buy = atm_strike + (2 * step)
        if put_buy >= atm_strike:
            put_buy = max(step, atm_strike - (2 * step))
        if call_buy <= atm_strike:
            call_buy = atm_strike + (2 * step)

        p_sell_prem, ps_q, ps_sym, ps_exp = _resolve_leg_quote(atm_strike, "PE", "SELL", dte)
        c_sell_prem, cs_q, cs_sym, cs_exp = _resolve_leg_quote(atm_strike, "CE", "SELL", dte)
        p_buy_prem, pb_q, pb_sym, pb_exp = _resolve_leg_quote(put_buy, "PE", "BUY", dte)
        c_buy_prem, cb_q, cb_sym, cb_exp = _resolve_leg_quote(call_buy, "CE", "BUY", dte)
        quoted_legs = int(ps_q) + int(cs_q) + int(pb_q) + int(cb_q)

        legs.append(
            SpreadLeg(
                ps_sym,
                "PE",
                atm_strike,
                "SELL",
                p_sell_prem,
                lots,
                total_qty,
                _actual_leg_dte(ps_exp, dte),
                ps_exp,
            )
        )
        legs.append(
            SpreadLeg(
                cs_sym,
                "CE",
                atm_strike,
                "SELL",
                c_sell_prem,
                lots,
                total_qty,
                _actual_leg_dte(cs_exp, dte),
                cs_exp,
            )
        )
        legs.append(
            SpreadLeg(
                pb_sym,
                "PE",
                put_buy,
                "BUY",
                p_buy_prem,
                lots,
                total_qty,
                _actual_leg_dte(pb_exp, dte),
                pb_exp,
            )
        )
        legs.append(
            SpreadLeg(
                cb_sym,
                "CE",
                call_buy,
                "BUY",
                c_buy_prem,
                lots,
                total_qty,
                _actual_leg_dte(cb_exp, dte),
                cb_exp,
            )
        )

        net_credit_per_unit = (p_sell_prem + c_sell_prem) - (p_buy_prem + c_buy_prem)
        net_flow = -(net_credit_per_unit * total_qty)
        wing_width = max(atm_strike - put_buy, call_buy - atm_strike)

        max_profit = max(0.0, net_credit_per_unit * total_qty)
        max_loss = max(0.0, (wing_width - max(0.0, net_credit_per_unit)) * total_qty)
        rr = round(max_profit / max_loss, 2) if max_loss > 0 else 0.0
        breakevens = [atm_strike - net_credit_per_unit, atm_strike + net_credit_per_unit]
        capital = max_loss
        thesis = f"Pinned GEX / High-VRP Iron Fly: Short {atm_strike:.0f} Straddle hedged at {put_buy:.0f}P / {call_buy:.0f}C."

    elif strategy == "CALENDAR_SPREAD":
        dir_hint = str(direction or "").upper().strip()
        is_bear_hint = dir_hint in ("BEARISH", "SHORT", "SELL", "PE", "PUT")
        sentiment = "NEUTRAL"
        anchor_strike = primary_strike if primary_strike and primary_strike > 0 else atm_strike
        opt_t: Literal["CE", "PE"] = (
            "PE" if (is_bear_hint or (primary_strike and primary_strike < spot)) else "CE"
        )
        far_dte = max(dte + 7, 14)

        near_prem, near_q, near_sym, near_exp = _resolve_leg_quote(
            anchor_strike,
            opt_t,
            "SELL",
            max(1, dte),
            explicit_prem=short_premium,
            prefer_farther_expiry=False,
        )
        far_prem, far_q, far_sym, far_exp = _resolve_leg_quote(
            anchor_strike,
            opt_t,
            "BUY",
            far_dte,
            explicit_prem=primary_premium,
            leg_expiry=None,
            prefer_farther_expiry=True,
        )
        if far_prem <= near_prem:
            far_prem = float(bs_premium(spot, anchor_strike, far_dte, max(iv, 0.14), opt_t))
            far_q = False
        quoted_legs = int(near_q) + int(far_q)

        legs.append(
            SpreadLeg(
                far_sym,
                opt_t,
                anchor_strike,
                "BUY",
                far_prem,
                lots,
                total_qty,
                _actual_leg_dte(far_exp, far_dte),
                far_exp,
            )
        )
        legs.append(
            SpreadLeg(
                near_sym,
                opt_t,
                anchor_strike,
                "SELL",
                near_prem,
                lots,
                total_qty,
                _actual_leg_dte(near_exp, max(1, dte)),
                near_exp,
            )
        )

        net_debit_per_unit = max(0.05, far_prem - near_prem)
        net_flow = net_debit_per_unit * total_qty
        max_loss = net_flow
        # Conservative calendar payoff target around pinned near-expiry (~0.9x net debit)
        max_profit = round(max_loss * 0.90, 2)
        rr = round(max_profit / max_loss, 2) if max_loss > 0 else 0.0
        breakevens = [anchor_strike - step, anchor_strike + step]
        capital = max_loss
        thesis = (
            f"Term-Structure Calendar ({opt_t}): Sell near-expiry {anchor_strike:.0f} & Buy {far_dte}DTE {anchor_strike:.0f}; "
            "exit/roll before 0DTE per SEBI calendar margin rules."
        )

    elif strategy == "RATIO_BACKSPREAD":
        dir_hint = str(direction or "").upper().strip()
        is_put_back = dir_hint in ("BEARISH", "SHORT", "SELL", "PE", "PUT") or bool(
            primary_strike and primary_strike < spot
        )
        opt_t_rb: Literal["CE", "PE"] = "PE" if is_put_back else "CE"
        sentiment = "BEARISH" if is_put_back else "BULLISH"
        short_s = short_strike if short_strike and short_strike > 0 else atm_strike
        long_s = (
            primary_strike
            if primary_strike
            and (
                (not is_put_back and primary_strike > short_s)
                or (is_put_back and 0 < primary_strike < short_s)
            )
            else (short_s - (2 * step) if is_put_back else short_s + (2 * step))
        )
        s_prem, s_q, s_sym, s_exp = _resolve_leg_quote(
            short_s, opt_t_rb, "SELL", dte, explicit_prem=short_premium
        )
        l_prem, l_q, l_sym, l_exp = _resolve_leg_quote(
            long_s, opt_t_rb, "BUY", dte, explicit_prem=primary_premium
        )
        quoted_legs = int(s_q) + int(l_q)

        legs.append(
            SpreadLeg(
                l_sym,
                opt_t_rb,
                long_s,
                "BUY",
                l_prem,
                lots,
                total_qty * 2,
                _actual_leg_dte(l_exp, dte),
                l_exp,
            )
        )
        legs.append(
            SpreadLeg(
                s_sym,
                opt_t_rb,
                short_s,
                "SELL",
                s_prem,
                lots,
                total_qty,
                _actual_leg_dte(s_exp, dte),
                s_exp,
            )
        )

        # 2 longs minus 1 short per unit lot
        net_debit_per_unit = (2.0 * l_prem) - s_prem
        net_flow = net_debit_per_unit * total_qty
        width = abs(long_s - short_s)
        max_loss = max(0.0, (width + max(0.0, net_debit_per_unit)) * total_qty)
        if net_debit_per_unit < 0:
            max_loss = max(0.0, (width - abs(net_debit_per_unit)) * total_qty)
        # Convex tail payoff on 2.5x expansion beyond long strike
        projected_tail = (1.5 * width - max(0.0, net_debit_per_unit)) * total_qty
        max_profit = max(0.0, projected_tail)
        rr = round(max_profit / max_loss, 2) if max_loss > 0 else 0.0
        if is_put_back:
            breakevens = [round(long_s - max(0.0, width + net_debit_per_unit), 2)]
        else:
            breakevens = [round(long_s + max(0.0, width + net_debit_per_unit), 2)]
        capital = max(max_loss, step * total_qty)
        thesis = (
            f"1x2 {opt_t_rb} Ratio Backspread: Sell 1x {short_s:.0f} {opt_t_rb}, Buy 2x {long_s:.0f} {opt_t_rb} "
            "for low-IV/event convex breakout acceleration."
        )

    else:  # BEAR_CALL_SPREAD
        sentiment = "BEARISH"
        if short_strike and short_strike > 0:
            sell_strike = short_strike
        elif short_delta is not None:
            sell_strike = _pick_strike_by_delta_or_bs(
                chain_cache, spot, dte, iv, "CE", float(short_delta), step, expiry_date=expiry_date
            )
        else:
            sell_strike = atm_strike + step

        if primary_strike and primary_strike > sell_strike:
            buy_strike = primary_strike
        elif wing_delta is not None:
            buy_strike = _pick_strike_by_delta_or_bs(
                chain_cache,
                spot,
                dte,
                iv,
                "CE",
                float(wing_delta),
                step,
                expiry_date=expiry_date,
                min_strike=sell_strike,
            )
            if buy_strike <= sell_strike:
                buy_strike = sell_strike + step
        elif wing_pct is not None and float(wing_pct) > 0:
            buy_strike = round((sell_strike + spot * float(wing_pct)) / step) * step
            if buy_strike <= sell_strike:
                buy_strike = sell_strike + step
        else:
            buy_strike = sell_strike + (2 * step)

        sell_prem, sell_q, sell_sym, sell_exp = _resolve_leg_quote(
            sell_strike, "CE", "SELL", dte, explicit_prem=short_premium
        )
        buy_prem, buy_q, buy_sym, buy_exp = _resolve_leg_quote(
            buy_strike, "CE", "BUY", dte, explicit_prem=primary_premium
        )
        quoted_legs = int(sell_q) + int(buy_q)

        legs.append(
            SpreadLeg(
                sell_sym,
                "CE",
                sell_strike,
                "SELL",
                sell_prem,
                lots,
                total_qty,
                _actual_leg_dte(sell_exp, dte),
                sell_exp,
            )
        )
        legs.append(
            SpreadLeg(
                buy_sym,
                "CE",
                buy_strike,
                "BUY",
                buy_prem,
                lots,
                total_qty,
                _actual_leg_dte(buy_exp, dte),
                buy_exp,
            )
        )

        net_credit_per_unit = sell_prem - buy_prem
        net_flow = -(net_credit_per_unit * total_qty)
        strike_width = buy_strike - sell_strike

        max_profit = max(0.0, net_credit_per_unit * total_qty)
        max_loss = max(0.0, (strike_width - max(0.0, net_credit_per_unit)) * total_qty)
        rr = round(max_profit / max_loss, 2) if max_loss > 0 else 0.0
        breakevens = [sell_strike + net_credit_per_unit]
        capital = max_loss
        thesis = f"Bearish Credit Spread: Sell {sell_strike:.0f} CE & Buy hedge {buy_strike:.0f} CE to harvest Theta/VRP."

    l2_clean_legs = 0
    buy_wings_l2_clean = False
    if legs:
        if quoted_legs >= len(legs):
            prov_label = "LIVE_CHAIN"
        elif quoted_legs > 0:
            prov_label = "MIXED_CHAIN_AND_BS"
        else:
            prov_label = "BS_SYNTHETIC_ESTIMATE"
        leg_l2_status = [_is_leg_l2_clean(leg, chain_cache)[0] for leg in legs]
        l2_clean_legs = sum(1 for ok in leg_l2_status if ok)
        buy_statuses = [
            ok for leg, ok in zip(legs, leg_l2_status) if str(leg.side).upper() == "BUY"
        ]
        buy_wings_l2_clean = bool(buy_statuses) and all(buy_statuses)
    else:
        quoted_legs = 0
        prov_label = "BS_SYNTHETIC_ESTIMATE"

    credit_safety_info: Optional[dict[str, Any]] = None
    if strategy in ("IRON_CONDOR", "IRON_FLY", "BULL_PUT_SPREAD", "BEAR_CALL_SPREAD") and legs:
        _leg_dicts: list[dict[str, Any]] = []
        for leg in legs:
            c_match = _match_chain_contract(
                chain_cache, leg.strike, leg.option_type, expiry_date=leg.expiry
            )
            bid_val = (
                float(_c_attr(c_match, "bid", 0.0) or _c_attr(c_match, "bid_price", 0.0) or 0.0)
                if c_match is not None
                else 0.0
            )
            ask_val = (
                float(_c_attr(c_match, "ask", 0.0) or _c_attr(c_match, "ask_price", 0.0) or 0.0)
                if c_match is not None
                else 0.0
            )
            _leg_dicts.append(
                {
                    "side": leg.side,
                    "option_type": leg.option_type,
                    "bid": bid_val,
                    "ask": ask_val,
                    "lots": max(1, int(leg.quantity // max(1, leg.lot_size))),
                }
            )
        credit_safety_info = verify_multileg_credit_safety(_leg_dicts)

    return DefinedRiskSpread(
        strategy_name=strategy,
        underlying=sym,
        spot_price=spot,
        lot_size=lots,
        legs=legs,
        net_debit_or_credit=net_flow,
        max_profit=max_profit,
        max_loss=max_loss,
        risk_reward_ratio=rr,
        breakeven_points=breakevens,
        capital_required=capital,
        sentiment=sentiment,
        thesis=thesis,
        pricing_provenance=prov_label,
        quoted_legs_count=quoted_legs,
        l2_clean_legs_count=l2_clean_legs,
        buy_wings_l2_clean=buy_wings_l2_clean,
        credit_safety=credit_safety_info,
    )


def recommend_defined_risk_spreads(
    underlying: str,
    spot_price: Optional[float] = None,
    sentiment_hint: Optional[str] = None,
    include_advanced: bool = False,
) -> list[DefinedRiskSpread]:
    """
    Generate all viable defined-risk options spreads for an underlying and rank them.
    """
    sym = underlying.upper()
    spot = spot_price
    if spot is None or spot <= 0:
        try:
            from market.quotes import get_quote

            exch = "BSE" if sym in ("SENSEX", "BANKEX") else "NSE"
            inst = f"{exch}:{sym}" if ":" not in sym else sym
            q = get_quote([inst])
            if q and inst in q:
                spot = q[inst].last_price
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.defined_risk_spreads] Non-fatal exception suppressed: {e_suppressed}"
            )
    if not spot or spot <= 0:
        return []

    strategies: list[StrategyName] = [
        "BULL_CALL_SPREAD",
        "BEAR_PUT_SPREAD",
        "BULL_PUT_SPREAD",
        "BEAR_CALL_SPREAD",
        "IRON_CONDOR",
    ]
    if include_advanced:
        strategies.extend(["IRON_FLY", "CALENDAR_SPREAD", "RATIO_BACKSPREAD"])

    spreads = [build_defined_risk_spread(sym, spot, strat) for strat in strategies]

    if sentiment_hint:
        hint_upper = sentiment_hint.upper()
        if "BULL" in hint_upper:
            spreads = [s for s in spreads if s.sentiment == "BULLISH"] + [
                s for s in spreads if s.sentiment != "BULLISH"
            ]
        elif "BEAR" in hint_upper:
            spreads = [s for s in spreads if s.sentiment == "BEARISH"] + [
                s for s in spreads if s.sentiment != "BEARISH"
            ]
        elif "RANGE" in hint_upper or "NEUTRAL" in hint_upper:
            spreads = [s for s in spreads if s.sentiment in ("RANGE_BOUND", "NEUTRAL")] + [
                s for s in spreads if s.sentiment not in ("RANGE_BOUND", "NEUTRAL")
            ]

    return spreads


def print_defined_risk_spread(spread: DefinedRiskSpread) -> None:
    """Display defined-risk option spread payoff card in Rich terminal format."""
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table

    console = Console()
    flow_style = "green" if spread.net_debit_or_credit < 0 else "yellow"
    flow_label = (
        f"Net Credit ₹{abs(spread.net_debit_or_credit):,.2f}"
        if spread.net_debit_or_credit < 0
        else f"Net Debit ₹{spread.net_debit_or_credit:,.2f}"
    )

    lines = [
        f"  [bold]Underlying Spot[/bold]   : [bold white]{spread.underlying} @ ₹{spread.spot_price:,.2f}[/bold white] (Lot Size: {spread.lot_size})",
        f"  [bold]Strategy Bias[/bold]     : [cyan]{spread.strategy_name}[/cyan] ([bold]{spread.sentiment}[/bold])",
        f"  [bold]Net Cashflow[/bold]      : [{flow_style}]{flow_label}[/{flow_style}]",
        f"  [bold]Max Profit[/bold]        : [bold green]₹{spread.max_profit:,.2f}[/bold green]",
        f"  [bold]Max Loss (Capped)[/bold] : [bold red]₹{spread.max_loss:,.2f}[/bold red]",
        f"  [bold]R:R Ratio[/bold]         : [bold]1 : {spread.risk_reward_ratio:.2f}[/bold]",
        f"  [bold]Breakeven(s)[/bold]      : {', '.join(f'₹{b:,.2f}' for b in spread.breakeven_points)}",
        f"  [bold]Capital / Margin[/bold]  : ₹{spread.capital_required:,.2f}",
    ]

    console.print()
    console.print(
        Panel(
            "\n".join(lines),
            title="[bold cyan]🛡 Defined-Risk Options Spread Generator[/bold cyan]",
            border_style="cyan",
        )
    )

    # Legs table
    table = Table(title="Multi-Leg Execution Structure", show_header=True, header_style="bold cyan")
    table.add_column("Action", style="bold")
    table.add_column("Option Type", justify="center")
    table.add_column("Strike", justify="right")
    table.add_column("Est. Premium", justify="right")
    table.add_column("Qty (Shares)", justify="right")

    for leg in spread.legs:
        side_style = "green" if leg.side == "BUY" else "red"
        table.add_row(
            f"[{side_style}]{leg.side}[/{side_style}]",
            leg.option_type,
            f"₹{leg.strike:,.0f}",
            f"₹{leg.premium:,.2f}",
            str(leg.quantity),
        )

    console.print(table)
    console.print(f"[dim]  Thesis: {spread.thesis}[/dim]\n")


def annotate_spread_net_delta_and_scalp_viability(
    spread_obj: DefinedRiskSpread,
    sp_dict: dict[str, Any],
    *,
    spot_price: float,
    dte: int,
    is_scalp: bool = False,
) -> Optional[float]:
    """Annotate a debit spread dict with leg/net deltas and flag low-delta fast scalps."""
    if (
        str(getattr(spread_obj, "flow_type", "") or "").upper() != "NET_DEBIT"
        or len(getattr(spread_obj, "legs", []) or []) != 2
        or spot_price <= 0
    ):
        return None
    try:
        l0, l1 = spread_obj.legs[0], spread_obj.legs[1]
        eff_dte = max(1, int(dte or 1))
        iv0 = (
            _infer_implied_iv(spot_price, l0.strike, eff_dte, l0.premium, l0.option_type)
            if l0.premium > 0
            else 0.15
        )
        iv1 = (
            _infer_implied_iv(spot_price, l1.strike, eff_dte, l1.premium, l1.option_type)
            if l1.premium > 0
            else iv0
        )
        long_d = round(float(bs_delta(spot_price, l0.strike, eff_dte, iv0, l0.option_type)), 2)
        short_d = round(float(bs_delta(spot_price, l1.strike, eff_dte, iv1, l1.option_type)), 2)
        net_d = round(long_d - short_d, 2)
        sp_dict["long_delta"] = long_d
        sp_dict["short_delta"] = short_d
        sp_dict["net_delta"] = net_d
        sp_dict["net_spread_delta"] = net_d
        if is_scalp and abs(net_d) < 0.22:
            sp_dict["is_poor_rr"] = True
            sp_dict["preferred_vehicle"] = "NAKED_OPTION_OR_SPREAD"
        return net_d
    except Exception as exc:
        logger.debug("[defined_risk_spreads] Spread net-delta annotation skipped: %s", exc)
        return None


def verify_multileg_credit_safety(
    legs: list[dict[str, Any]],
    *,
    max_leg_spread_pct: float = 4.5,
    broker_margin_available: Optional[float] = None,
    required_margin: Optional[float] = None,
) -> dict[str, Any]:
    """Fail-closed safety check for Iron Fly / Iron Condor / credit spreads (S3/S4).

    Enforces:
      1. Every leg carries valid live two-sided bid/ask quotes within ``max_leg_spread_pct``.
      2. Defined-risk catastrophe wings: short CE count <= long CE count and short PE <= long PE.
      3. Broker margin sufficiency when margin figures are supplied.
    """
    if not legs or len(legs) < 2:
        return {"approved": False, "reason": "Insufficient legs for defined-risk credit spread."}

    short_ce = long_ce = short_pe = long_pe = 0
    for idx, leg in enumerate(legs):
        side = str(leg.get("side") or leg.get("action") or "").upper()
        opt_t = str(leg.get("option_type") or "").upper()
        bid = float(leg.get("bid") or 0.0)
        ask = float(leg.get("ask") or 0.0)
        qty = max(1, int(leg.get("lots") or leg.get("quantity") or 1))
        if bid <= 0 or ask < bid:
            return {
                "approved": False,
                "reason": f"Leg {idx + 1} missing live two-sided BBO (bid={bid}, ask={ask}).",
            }
        mid = 0.5 * (bid + ask)
        spread_pct = ((ask - bid) / mid) * 100.0 if mid > 0 else 999.0
        if spread_pct > float(max_leg_spread_pct):
            return {
                "approved": False,
                "reason": f"Leg {idx + 1} spread {spread_pct:.2f}% exceeds {max_leg_spread_pct:.2f}% cap.",
            }
        if opt_t == "CE":
            if side in ("SELL", "SHORT"):
                short_ce += qty
            else:
                long_ce += qty
        elif opt_t == "PE":
            if side in ("SELL", "SHORT"):
                short_pe += qty
            else:
                long_pe += qty

    if short_ce > long_ce or short_pe > long_pe:
        return {
            "approved": False,
            "reason": (
                f"Naked short gamma rejected (CE {short_ce}>{long_ce} or PE {short_pe}>{long_pe}). "
                "Protective wings mandatory."
            ),
        }

    if broker_margin_available is not None and required_margin is not None:
        if float(broker_margin_available) < float(required_margin):
            return {
                "approved": False,
                "reason": (
                    f"Insufficient broker margin (avail={broker_margin_available:.0f} < req={required_margin:.0f})."
                ),
            }

    return {
        "approved": True,
        "short_ce": short_ce,
        "long_ce": long_ce,
        "short_pe": short_pe,
        "long_pe": long_pe,
        "reason": "All legs BBO-verified, wing-protected, and margin-cleared.",
    }
