"""
engine/paper_shadow_executor.py
───────────────────────────────
Opt-in automated PAPER / SHADOW execution simulator (`AUTO_PAPER_SHADOW_EXECUTE=1`).

Purpose:
  Converts approved high-conviction alerts into simulated L2 bid/ask entries,
  manages SL/target exits, and persists deterministic `record_execution_tco(mode="PAPER")`
  records for Phase 6 burn-in without requiring manual UI clicks.

Safety Contracts:
  - Strictly opt-in (`AUTO_PAPER_SHADOW_EXECUTE=1`).
  - Hard-blocked whenever `mode == LIVE` (`TRADING_MODE=EXECUTE` / `get_trading_mode().is_execute`).
  - Never touches real broker order placement APIs.
  - Never fabricates quotes when live quote & L2 depth are unavailable.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, time as dt_time
import json
import logging
import os
from pathlib import Path
import threading
from typing import Any, Optional

from config.constants import BSE_INDEX_OPTION_ROOTS, GG4_INDEX_SLEEVES, IST
from config.paths import app_data_path

logger = logging.getLogger("engine.paper_shadow_executor")


DEFAULT_PAPER_SHADOW_SLEEVE_ALLOWLIST: tuple[str, ...] = GG4_INDEX_SLEEVES


def _classify_sleeve_group(sleeve: Any) -> str:
    """Classify an alert or position sleeve into 'GG4_INDEX' or 'NON_GG4_STOCK'."""
    return (
        "GG4_INDEX"
        if str(sleeve or "").upper().strip() in DEFAULT_PAPER_SHADOW_SLEEVE_ALLOWLIST
        else "NON_GG4_STOCK"
    )


def get_paper_shadow_sleeve_allowlist() -> tuple[str, ...]:
    """Return allowed Golden Goose sleeves for automated PaperShadowExecutor simulation."""
    raw = os.environ.get("PAPER_SHADOW_SLEEVE_ALLOWLIST", "").strip()
    if raw:
        items = tuple(s.strip().upper() for s in raw.split(",") if s.strip())
        if items:
            return items
    return DEFAULT_PAPER_SHADOW_SLEEVE_ALLOWLIST


def is_non_gg4_paper_shadow_allowed() -> bool:
    """Non-GG4 automated shadow execution is unconditionally disabled; only allowlisted GG4 sleeves execute."""
    return False


def is_sleeve_allowlisted(alert: Any) -> bool:
    """Return True iff the alert resolves to a sleeve in PAPER_SHADOW_SLEEVE_ALLOWLIST."""
    return _resolve_alert_sleeve(alert) in get_paper_shadow_sleeve_allowlist()


def _resolve_alert_sleeve(alert: Any) -> str:
    plan = getattr(alert, "actionable_plan", None) or {}
    metrics = getattr(alert, "metrics", None) or {}
    spread_d = plan.get("hedged_spread") or metrics.get("hedged_spread")
    spread_slv = spread_d.get("golden_goose_sleeve") if isinstance(spread_d, dict) else None
    return (
        str(
            metrics.get("golden_goose_sleeve")
            or plan.get("golden_goose_sleeve")
            or spread_slv
            or ""
        )
        .upper()
        .strip()
    )


def is_auto_paper_shadow_enabled() -> bool:
    """Return True only when opt-in `AUTO_PAPER_SHADOW_EXECUTE=1` is set and mode is not LIVE."""
    if os.environ.get("AUTO_PAPER_SHADOW_EXECUTE", "").strip() != "1":
        return False
    return not _is_live_mode_blocked()


def is_gg4_s1_tightens_short_vol_enabled() -> bool:
    """Return True when S1 0DTE breakout tightens open S3/S4 short-vol stops to breakeven."""
    return os.environ.get("GG4_S1_TIGHTENS_SHORT_VOL", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _is_live_mode_blocked() -> bool:
    """Fail-closed check blocking automated shadow execution in LIVE/EXECUTE mode."""
    raw_mode = os.environ.get("TRADING_MODE", "").strip().upper()
    if raw_mode in ("EXECUTE", "LIVE"):
        return True
    try:
        from engine.modes import get_trading_mode

        if get_trading_mode().is_execute:
            return True
    except Exception as exc:
        logger.warning("[PaperShadowExecutor] Mode lookup failed (fail-closed block): %s", exc)
        return True
    return False


def collect_spread_leg_symbols(alert: Any) -> list[str]:
    """Return unique option-contract leg symbols attached to a multi-leg spread alert."""
    plan = getattr(alert, "actionable_plan", None) or {}
    metrics = getattr(alert, "metrics", None) or {}
    spread_d = plan.get("hedged_spread") or metrics.get("hedged_spread")
    if not isinstance(spread_d, dict):
        return []
    raw_sym = str(getattr(alert, "symbol", "") or "").strip().upper()
    out: list[str] = []
    seen: set[str] = set()
    for leg in spread_d.get("legs") or []:
        if not isinstance(leg, dict):
            continue
        lsym = str(leg.get("symbol") or "").strip()
        if not lsym or (lsym.upper() == raw_sym and not lsym.upper().endswith(("CE", "PE"))):
            continue
        if lsym not in seen:
            seen.add(lsym)
            out.append(lsym)
    return out


def _resolve_live_ema20_bars(
    symbol: str,
    *,
    exchange: str = "NSE",
    after_iso: Optional[str] = None,
) -> Optional[list[tuple[float, float]]]:
    """Compute causal `(close, 5m_ema20)` series from RAM MarketMatrix candles for live trailing."""
    try:
        from market.ohlcv_utils import get_fresh_ram_candles, isolate_session_bars

        base_exch = (
            "BSE"
            if any(root in str(symbol).upper() for root in BSE_INDEX_OPTION_ROOTS)
            else ("NSE" if exchange in ("NFO", "NSE", "") else exchange)
        )
        df = get_fresh_ram_candles(
            symbol, timeframe="5m", limit=40, exchange=base_exch, allow_stale=True, min_bars=20
        )
        if df is None or getattr(df, "empty", True):
            return None
        sess_df = isolate_session_bars(df, fallback_to_latest_date=True)
        work = sess_df if (sess_df is not None and len(sess_df) >= 20) else df
        if len(work) < 20 or "close" not in work.columns:
            return None
        closes = work["close"].astype(float)
        ema20 = closes.ewm(span=20, adjust=False).mean()
        if after_iso:
            import pandas as pd

            if isinstance(work.index, pd.DatetimeIndex):
                try:
                    entry_dt = datetime.fromisoformat(str(after_iso))
                    if entry_dt.tzinfo is not None:
                        entry_dt = entry_dt.astimezone(IST).replace(tzinfo=None)
                    entry_bar = pd.Timestamp(
                        entry_dt.replace(minute=(entry_dt.minute // 5) * 5, second=0, microsecond=0)
                    )
                    mask = work.index >= entry_bar
                    closes = closes.loc[mask]
                    ema20 = ema20.loc[mask]
                except Exception as exc_ts:
                    logger.debug("[PaperShadowExecutor] Entry bar filter skipped: %s", exc_ts)
        pairs = [(float(c), float(e)) for c, e in zip(closes.tolist(), ema20.tolist()) if e > 0]
        return pairs if pairs else None
    except Exception as exc_ema:
        logger.debug("[PaperShadowExecutor] Live EMA20 lookup skipped for %s: %s", symbol, exc_ema)
        return None


def _resolve_live_ema20(symbol: str, *, exchange: str = "NSE") -> float:
    """Compute causal 5m EMA20 from RAM MarketMatrix candles for live spread trailing."""
    bars = _resolve_live_ema20_bars(symbol, exchange=exchange)
    return bars[-1][1] if bars else 0.0


@dataclass
class ShadowPaperPosition:
    alert_id: str
    symbol: str
    trade_symbol: str
    exchange: str
    segment: str
    side: str
    quantity: int
    entry_price: float
    arrival_price: float
    stop_loss: float
    target_1: float
    target_2: float
    account_id: str
    entered_at: str
    t1_hit: bool = False
    is_option_sell: bool = False
    spread_legs: Optional[list[dict[str, Any]]] = None
    flow_type: str = ""
    golden_goose_sleeve: str = ""
    spot_trail_anchor: float = 0.0
    spot_trail_direction: str = ""
    spot_trail_bars: int = 1
    spot_trail_breach_count: int = 0


class PaperShadowExecutor:
    """Manages opt-in PAPER-mode L2 shadow entries, SL/target exits, and TCO logging."""

    def __init__(
        self, state_path: Optional[Path] = None, risk_limits_override: Optional[Any] = None
    ) -> None:
        self._lock = threading.RLock()
        self._state_path = state_path
        self._risk_limits_override = risk_limits_override
        self._open_positions: dict[str, ShadowPaperPosition] = {}
        self._processed_alert_ids: set[str] = set()
        self._loaded = False

    def _get_risk_limits(self) -> Any:
        if self._risk_limits_override is not None:
            return self._risk_limits_override
        from engine.risk_limits import risk_limits

        return risk_limits

    def _resolve_state_path(self) -> Path:
        if self._state_path is not None:
            return self._state_path
        return app_data_path("oms", "paper_shadow_state.json")

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        path = self._resolve_state_path()
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            for aid, pos_d in (data.get("open_positions") or {}).items():
                if isinstance(pos_d, dict):
                    self._open_positions[str(aid)] = ShadowPaperPosition(**pos_d)
            self._processed_alert_ids = {
                str(x) for x in (data.get("processed_alert_ids") or []) if x
            }
        except Exception as exc:
            logger.debug("[PaperShadowExecutor] State load skipped: %s", exc)

    def _persist(self) -> None:
        path = self._resolve_state_path()
        try:
            from engine.storage.atomic_json import atomic_write_json

            payload = {
                "open_positions": {k: asdict(v) for k, v in self._open_positions.items()},
                "processed_alert_ids": sorted(self._processed_alert_ids)[-1000:],
            }
            atomic_write_json(path, payload, compact=True, sort_keys=True, default=None)
        except Exception as exc:
            logger.debug("[PaperShadowExecutor] State persist skipped: %s", exc)

    def reset_state(self) -> None:
        """Clear in-memory state (used when switching data roots in tests)."""
        with self._lock:
            self._open_positions.clear()
            self._processed_alert_ids.clear()
            self._loaded = False

    def _resolve_account_id(self) -> str:
        try:
            from brokers.session import get_execution_broker

            brk = get_execution_broker()
            acct = str(
                getattr(brk, "account_id", None) or getattr(brk, "client_id", None) or ""
            ).strip()
            if acct:
                return acct
        except Exception as exc:
            logger.debug("[PaperShadowExecutor] Broker account lookup skipped: %s", exc)
        return "SIMULATED_PAPER_ACCOUNT"

    @staticmethod
    def _is_eligible_alert(alert: Any) -> bool:
        stage = str(getattr(alert, "stage", "") or "").upper().strip()
        if stage not in ("IGNITED", "TRIGGERED", "ACTIVE", "ACTIONABLE"):
            return False
        if getattr(alert, "is_invalidated", False) or getattr(alert, "is_expired", False):
            return False
        env = str(getattr(alert, "environment", "LIVE") or "LIVE").upper().strip()
        if env == "TEST" or not getattr(alert, "is_live", True):
            return False
        metrics = getattr(alert, "metrics", None) or {}
        if metrics.get("shadow_only"):
            return False

        if not is_sleeve_allowlisted(alert):
            return False

        conf = float(getattr(alert, "confidence", 0) or 0)
        tier = str(
            metrics.get("conviction_tier") or getattr(alert, "conviction_tier", "") or ""
        ).upper()
        is_dnm = bool(getattr(alert, "is_do_not_miss", False))
        is_gg = str(metrics.get("calibration_tier") or "").upper() == "GOLDEN_GOOSE_VERIFIED"
        if (
            conf < 75
            and tier not in ("APEX_CONFLUENCE", "DO_NOT_MISS", "HIGH")
            and not is_dnm
            and not is_gg
        ):
            return False

        plan = getattr(alert, "actionable_plan", None) or {}
        spread_d = plan.get("hedged_spread") or metrics.get("hedged_spread")
        has_spread = isinstance(spread_d, dict) and len(spread_d.get("legs") or []) >= 2
        sl = float(getattr(alert, "stop_loss", 0.0) or 0.0)
        t1 = float(getattr(alert, "target_level", 0.0) or 0.0)
        if not has_spread and (sl <= 0 or t1 <= 0):
            return False
        return True

    @staticmethod
    def _resolve_trade_specs(alert: Any) -> tuple[str, str, str, int, bool]:
        plan = getattr(alert, "actionable_plan", None) or {}
        opt_plan = plan.get("option_plan") or {}
        trade_sym = str(
            getattr(alert, "contract_symbol", None)
            or opt_plan.get("contract_symbol")
            or plan.get("option_contract")
            or getattr(alert, "symbol", "")
            or ""
        ).strip()
        exch = str(getattr(alert, "exchange", "NSE") or "NSE").upper().strip()
        if ":" in trade_sym:
            exch = trade_sym.split(":", 1)[0].upper()

        has_opt = bool(
            getattr(alert, "strike", None)
            or getattr(alert, "option_type", None)
            or trade_sym.upper().endswith(("CE", "PE"))
        )
        if has_opt:
            segment = "OPTIONS"
        elif "FUT" in trade_sym.upper():
            segment = "FUTURES"
        else:
            segment = "EQUITY_INTRADAY"

        is_opt_sell = bool(
            opt_plan.get("is_option_sell") or str(opt_plan.get("action") or "").upper() == "SELL"
        )

        qty = int(
            getattr(alert, "lot_size", 0)
            or opt_plan.get("lot_size")
            or (getattr(alert, "metrics", None) or {}).get("lot_size")
            or 0
        )
        if qty <= 0 and (has_opt or segment == "FUTURES"):
            try:
                from market.symbol_master import get_symbol_info

                info = get_symbol_info(trade_sym)
                qty = int((info or {}).get("lot_size") or 0)
            except Exception as exc:
                logger.debug("[PaperShadowExecutor] Symbol master lot lookup skipped: %s", exc)
        if qty <= 0:
            qty = 1
        return trade_sym, exch, segment, qty, is_opt_sell

    @staticmethod
    def _simulate_l2_fill(
        symbol: str,
        *,
        side: str,
        quantity: int,
        fallback_ltp: float = 0.0,
        quotes_map: Optional[dict[str, Any]] = None,
    ) -> Optional[tuple[float, float]]:
        """
        Simulate L2 bid/ask arrival & fill price from real TBT depth or live quotes.
        Returns `(arrival_price, fill_price)` or None when no valid market price exists.
        """
        bids: list[dict[str, Any]] = []
        asks: list[dict[str, Any]] = []
        ltp = float(fallback_ltp or 0.0)
        best_bid = 0.0
        best_ask = 0.0

        try:
            from market.fyers_tbt_manager import fyers_tbt_manager

            depth = fyers_tbt_manager.get_depth(symbol)
            if isinstance(depth, dict):
                bids = list(depth.get("bids") or [])
                asks = list(depth.get("asks") or [])
                d_ltp = float(depth.get("ltp") or 0.0)
                if d_ltp > 0:
                    ltp = d_ltp
                if bids and float(bids[0].get("price", 0.0) or 0.0) > 0:
                    best_bid = float(bids[0]["price"])
                if asks and float(asks[0].get("price", 0.0) or 0.0) > 0:
                    best_ask = float(asks[0]["price"])
        except Exception as exc:
            logger.debug("[PaperShadowExecutor] TBT depth lookup skipped for %s: %s", symbol, exc)

        q_obj = None
        if isinstance(quotes_map, dict):
            clean = symbol.split(":", 1)[-1]
            q_obj = quotes_map.get(symbol) or quotes_map.get(clean)
        if q_obj is None and (best_bid <= 0 or best_ask <= 0 or ltp <= 0):
            try:
                from market.quotes import get_quote

                q_res = get_quote([symbol], ws_only=True) or {}
                if not q_res:
                    q_res = get_quote([symbol]) or {}
                clean = symbol.split(":", 1)[-1]
                q_obj = q_res.get(symbol) or q_res.get(clean)
            except Exception as exc:
                logger.debug("[PaperShadowExecutor] Quote lookup skipped for %s: %s", symbol, exc)

        if q_obj is not None:
            q_ltp = float(getattr(q_obj, "last_price", 0.0) or getattr(q_obj, "ltp", 0.0) or 0.0)
            q_bid = float(getattr(q_obj, "bid", 0.0) or 0.0)
            q_ask = float(getattr(q_obj, "ask", 0.0) or 0.0)
            if ltp <= 0 and q_ltp > 0:
                ltp = q_ltp
            if best_bid <= 0 and q_bid > 0:
                best_bid = q_bid
            if best_ask <= 0 and q_ask > 0:
                best_ask = q_ask

        if best_bid <= 0 and best_ask <= 0 and ltp <= 0:
            return None

        arrival = (
            (best_bid + best_ask) / 2.0
            if (best_bid > 0 and best_ask > 0)
            else (ltp if ltp > 0 else (best_ask or best_bid))
        )

        # Walk L2 book levels when available for realistic sweep impact
        from engine.defined_risk_spreads import walk_l2_book_price

        levels = asks if side == "BUY" else bids
        sweep_fill = walk_l2_book_price(levels, quantity)
        if sweep_fill > 0:
            fill = sweep_fill
        elif side == "BUY":
            fill = best_ask if best_ask > 0 else (ltp if ltp > 0 else arrival)
        else:
            fill = best_bid if best_bid > 0 else (ltp if ltp > 0 else arrival)

        if arrival <= 0 or fill <= 0:
            return None
        sym_u = str(symbol or "").upper().strip()
        if sym_u.endswith(("CE", "PE")):
            from market.instruments import round_to_tick

            arr_r = round_to_tick(arrival, 0.05, mode="nearest", min_tick=True)
            fil_r = round_to_tick(
                fill,
                0.05,
                mode=("up" if side == "BUY" else "down"),
                min_tick=True,
            )
            return arr_r, fil_r
        return round(arrival, 4), round(fill, 4)

    @staticmethod
    def _estimate_spread_roundtrip_tco_inr(
        sim_legs: list[dict[str, Any]],
        *,
        exchange: str,
        broker: str = "FYERS",
        broker_plan: str = "PRIME",
    ) -> float:
        """Delegate to SSOT `engine.spread_tco_gate.estimate_spread_roundtrip_tco_inr`."""
        from engine.spread_tco_gate import estimate_spread_roundtrip_tco_inr

        tuples = [
            (
                float(leg.get("fill") or leg.get("arrival") or 0.05),
                int(leg.get("quantity") or 1),
                str(leg.get("side", "BUY")),
            )
            for leg in sim_legs
        ]
        return estimate_spread_roundtrip_tco_inr(
            tuples, exchange=exchange, broker=broker, broker_plan=broker_plan
        )

    def maybe_execute_entry(
        self,
        alert: Any,
        *,
        quotes_map: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        """Execute a simulated PAPER L2 entry for an approved high-conviction alert."""
        if not is_auto_paper_shadow_enabled():
            return None
        if not is_sleeve_allowlisted(alert):
            return None

        aid = str(getattr(alert, "alert_id", "") or "").strip()
        if not aid or not self._is_eligible_alert(alert):
            return None

        with self._lock:
            self._ensure_loaded()
            if aid in self._processed_alert_ids or aid in self._open_positions:
                return None

        plan = getattr(alert, "actionable_plan", None) or {}
        metrics = getattr(alert, "metrics", None) or {}
        spread_d = plan.get("hedged_spread") or metrics.get("hedged_spread")
        if isinstance(spread_d, dict) and len(spread_d.get("legs") or []) >= 2:
            return self._maybe_execute_spread_entry(
                alert=alert,
                aid=aid,
                spread_d=spread_d,
                plan=plan,
                metrics=metrics,
                quotes_map=quotes_map,
            )

        trade_sym, exch, segment, qty, is_opt_sell = self._resolve_trade_specs(alert)
        if not trade_sym:
            return None

        fallback_ltp = float(
            getattr(alert, "option_premium", 0.0) or getattr(alert, "ltp", 0.0) or 0.0
        )
        side = (
            "SELL"
            if is_opt_sell
            else (
                "SELL"
                if (
                    segment != "OPTIONS"
                    and str(getattr(alert, "direction", "BULLISH")).upper() == "BEARISH"
                )
                else "BUY"
            )
        )
        sim = self._simulate_l2_fill(
            trade_sym,
            side=side,
            quantity=qty,
            fallback_ltp=fallback_ltp,
            quotes_map=quotes_map,
        )
        if sim is None:
            return None
        arrival_px, fill_px = sim

        # Penny-option slippage tax guard: single-leg directional long options under ₹25
        # suffer 20–150 bps tick-spread drag (₹0.05 tick on ₹3.30 = 151 bps). Multi-leg
        # protective wings are exempted via _maybe_execute_spread_entry above.
        if segment == "OPTIONS" and side == "BUY":
            from engine.edge_playbook import MIN_DIRECTIONAL_OPTION_PREMIUM

            if fill_px < MIN_DIRECTIONAL_OPTION_PREMIUM:
                logger.info(
                    "[PaperShadowExecutor] Skipped penny-option directional long %s (%s) @ ₹%.2f (< ₹%.0f min premium floor).",
                    trade_sym,
                    aid,
                    fill_px,
                    MIN_DIRECTIONAL_OPTION_PREMIUM,
                )
                return None

        from engine.order_lifecycle import record_execution_tco

        acct = self._resolve_account_id()
        sleeve_u = _resolve_alert_sleeve(alert)
        sg = _classify_sleeve_group(sleeve_u)
        tco_row = record_execution_tco(
            order_id=f"SHADOW-ENTRY-{aid}",
            symbol=trade_sym,
            segment=segment,
            side=side,
            quantity=qty,
            arrival_price=arrival_px,
            fill_price=fill_px,
            account_id=acct,
            exchange=exch,
            broker="FYERS",
            broker_plan="PRIME",
            routing_mode=f"L2_SHADOW_SIM:{sleeve_u}" if sleeve_u else "L2_SHADOW_SIM",
            mode="PAPER",
            sleeve_group=sg,
        )

        sl = float(getattr(alert, "stop_loss", 0.0) or 0.0)
        t1 = float(getattr(alert, "target_level", 0.0) or 0.0)
        t2 = float(getattr(alert, "target_2", 0.0) or 0.0)
        pos = ShadowPaperPosition(
            alert_id=aid,
            symbol=str(getattr(alert, "symbol", trade_sym)),
            trade_symbol=trade_sym,
            exchange=exch,
            segment=segment,
            side=side,
            quantity=qty,
            entry_price=fill_px,
            arrival_price=arrival_px,
            stop_loss=sl,
            target_1=t1,
            target_2=t2,
            account_id=acct,
            entered_at=datetime.now(IST).isoformat(),
            is_option_sell=is_opt_sell,
            golden_goose_sleeve=sleeve_u,
        )
        with self._lock:
            self._open_positions[aid] = pos
            self._processed_alert_ids.add(aid)
            self._persist()
        logger.info(
            "[PaperShadowExecutor] PAPER entry %s %s qty=%d fill=%.2f (arrival=%.2f)",
            side,
            trade_sym,
            qty,
            fill_px,
            arrival_px,
        )
        return tco_row

    def _maybe_execute_spread_entry(
        self,
        *,
        alert: Any,
        aid: str,
        spread_d: dict[str, Any],
        plan: dict[str, Any],
        metrics: dict[str, Any],
        quotes_map: Optional[dict[str, Any]],
    ) -> Optional[dict[str, Any]]:
        """Execute simulated L2 entry across all legs of a defined-risk spread."""
        legs = list(spread_d.get("legs") or [])
        leg_qtys = [int(l.get("quantity") or 0) for l in legs if int(l.get("quantity") or 0) > 0]
        base_qty = max(
            1,
            min(leg_qtys)
            if leg_qtys
            else int(getattr(alert, "lot_size", 1) or spread_d.get("lot_size") or 1),
        )
        exch = str(getattr(alert, "exchange", "NFO") or "NFO").upper().strip()
        raw_sym = str(getattr(alert, "symbol", "") or "").strip().upper()
        if exch == "BSE" or raw_sym in BSE_INDEX_OPTION_ROOTS:
            exch = "BFO"
        elif exch in ("NSE", ""):
            exch = "NFO"
        acct = self._resolve_account_id()
        sleeve = str(
            metrics.get("golden_goose_sleeve")
            or plan.get("golden_goose_sleeve")
            or spread_d.get("golden_goose_sleeve")
            or spread_d.get("strategy_name")
            or ""
        )
        if sleeve.upper().strip() not in get_paper_shadow_sleeve_allowlist():
            return None
        rl = self._get_risk_limits()
        und_root = rl._extract_underlying_root(raw_sym)
        if sleeve:
            sess_d = datetime.now(IST).date().isoformat()
            with self._lock:
                for op in self._open_positions.values():
                    if (
                        str(op.golden_goose_sleeve or "").upper() == sleeve.upper()
                        and rl._extract_underlying_root(op.symbol) == und_root
                        and str(op.entered_at or "")[:10] == sess_d
                    ):
                        logger.info(
                            "[PaperShadowExecutor] Blocked concurrent %s duplicate on %s (%s)",
                            sleeve,
                            und_root,
                            sess_d,
                        )
                        return None
            if sleeve.upper() in getattr(rl, "GG4_SLEEVES", ()):
                ok_gg4, gg4_reason = rl.check_gg4_session_budget(
                    sleeve=sleeve,
                    underlying=und_root,
                    session_date=sess_d,
                    account_id=acct,
                    mode="PAPER",
                )
                if not ok_gg4:
                    logger.info(
                        "[PaperShadowExecutor] GG4 session budget blocked %s on %s: %s",
                        sleeve,
                        und_root,
                        gg4_reason,
                    )
                    return None

        # Enforce BUY-wings-first entry ordering so protective hedges always precede short legs
        ordered_legs = sorted(
            legs,
            key=lambda l: 0 if str(l.get("side", "BUY")).upper() == "BUY" else 1,
        )
        sim_legs: list[dict[str, Any]] = []
        signed_arrival = 0.0
        signed_fill = 0.0
        provenance = str(spread_d.get("pricing_provenance") or "").upper()
        for leg in ordered_legs:
            leg_sym = str(leg.get("symbol") or "").strip()
            leg_side = "BUY" if str(leg.get("side", "BUY")).upper() == "BUY" else "SELL"
            leg_qty = max(1, int(leg.get("quantity") or base_qty))
            leg_prem = float(leg.get("premium") or 0.0)
            # Fail closed on unresolved synthetic leg names lacking option strike identity
            if not leg_sym or (
                leg_sym.upper() == raw_sym and not leg_sym.upper().endswith(("CE", "PE"))
            ):
                return None
            # Only permit leg_prem fallback if spread was priced from a LIVE_CHAIN quote
            eff_fb = leg_prem if provenance == "LIVE_CHAIN" else 0.0
            sim = self._simulate_l2_fill(
                leg_sym,
                side=leg_side,
                quantity=leg_qty,
                fallback_ltp=eff_fb,
                quotes_map=quotes_map,
            )
            if sim is None:
                return None
            arr_px, fill_px = sim
            sign = 1.0 if leg_side == "BUY" else -1.0
            ratio = float(leg_qty) / float(base_qty)
            signed_arrival += sign * arr_px * ratio
            signed_fill += sign * fill_px * ratio
            sim_legs.append(
                {
                    "symbol": leg_sym,
                    "side": leg_side,
                    "quantity": leg_qty,
                    "arrival": arr_px,
                    "fill": fill_px,
                    "qty_ratio": ratio,
                }
            )

        flow_type = str(
            spread_d.get("flow_type") or ("NET_DEBIT" if signed_fill >= 0 else "NET_CREDIT")
        ).upper()
        entry_mark = round(max(0.05, abs(signed_fill)), 4)
        arrival_mark = round(max(0.05, abs(signed_arrival)), 4)

        # Penny-wing & credit-to-TCO discipline on NET_CREDIT multi-leg structures:
        # prevents entering condors/flies where ₹15/leg brokerage + Apr-2026 STT + tick spread
        # eat a disproportionate share of collected credit (e.g. ₹3.30 leg = 367 bps TCO).
        if flow_type == "NET_CREDIT":
            from engine.spread_tco_gate import evaluate_credit_spread_tco_gate

            leg_tuples = [
                (float(item["fill"]), int(item["quantity"]), str(item["side"])) for item in sim_legs
            ]
            leg_labels = [str(item["symbol"]) for item in sim_legs]
            tco_ok, reason, _est_rt_tco, _ratio = evaluate_credit_spread_tco_gate(
                leg_tuples,
                gross_credit_inr=entry_mark * float(base_qty),
                exchange=exch,
                short_leg_labels=leg_labels,
            )
            if not tco_ok and reason:
                logger.info(
                    "[PaperShadowExecutor] Skipped credit spread %s (%s) on %s: %s",
                    sleeve,
                    aid,
                    und_root,
                    reason,
                )
                try:
                    from engine.gg4_trace import record_gg4_decision_trace

                    record_gg4_decision_trace(
                        sleeve=sleeve or "GG4_SPREAD",
                        underlying=und_root,
                        skip_reason=reason,
                        direction=str(getattr(alert, "direction", "NEUTRAL") or "NEUTRAL"),
                    )
                except Exception as exc_tr:
                    logger.debug("[PaperShadowExecutor] Trace emit skipped: %s", exc_tr)
                return None

        from engine.order_lifecycle import record_execution_tco

        sg = _classify_sleeve_group(sleeve)
        tco_rows: list[dict[str, Any]] = []
        for idx_l, sl_item in enumerate(sim_legs, start=1):
            tco_rows.append(
                record_execution_tco(
                    order_id=f"SHADOW-ENTRY-{aid}-L{idx_l}",
                    symbol=sl_item["symbol"],
                    segment="OPTIONS",
                    side=sl_item["side"],
                    quantity=sl_item["quantity"],
                    arrival_price=sl_item["arrival"],
                    fill_price=sl_item["fill"],
                    account_id=acct,
                    exchange=exch,
                    broker="FYERS",
                    broker_plan="PRIME",
                    routing_mode=f"L2_SHADOW_SPREAD:{sleeve or 'SPREAD'}",
                    mode="PAPER",
                    sleeve_group=sg,
                )
            )

        if flow_type == "NET_CREDIT":
            tp_frac = float(spread_d.get("tp_credit_frac") or metrics.get("tp_credit_frac") or 0.60)
            sl_mult = float(
                spread_d.get("sl_credit_frac")
                or spread_d.get("sl_credit_mult")
                or metrics.get("sl_credit_frac")
                or metrics.get("sl_credit_mult")
                or 0.90
            )
            tp_mark = round(max(0.05, entry_mark * (1.0 - tp_frac)), 4)
            sl_mark = round(entry_mark * (1.0 + sl_mult), 4)
        else:
            sl_frac = float(spread_d.get("sl_debit_frac") or metrics.get("sl_debit_frac") or 0.40)
            tp_mult = float(spread_d.get("tp_debit_mult") or metrics.get("tp_debit_mult") or 1.20)
            sl_mark = round(max(0.05, entry_mark * (1.0 - sl_frac)), 4)
            tp_mark = round(entry_mark * (1.0 + tp_mult), 4)

        spot_anchor = float(
            spread_d.get("spot_trail_ema20") or metrics.get("spot_trail_ema20") or 0.0
        )
        spot_dir = str(getattr(alert, "direction", "") or "").upper() if spot_anchor > 0 else ""
        spot_trail_bars = max(
            1, int(spread_d.get("spot_trail_bars") or metrics.get("spot_trail_bars") or 1)
        )

        pos = ShadowPaperPosition(
            alert_id=aid,
            symbol=str(getattr(alert, "symbol", "")),
            trade_symbol=sim_legs[0]["symbol"],
            exchange=exch,
            segment="OPTIONS",
            side="SELL" if flow_type == "NET_CREDIT" else "BUY",
            quantity=base_qty,
            entry_price=entry_mark,
            arrival_price=arrival_mark,
            stop_loss=sl_mark,
            target_1=tp_mark,
            target_2=0.0,
            account_id=acct,
            entered_at=datetime.now(IST).isoformat(),
            is_option_sell=(flow_type == "NET_CREDIT"),
            spread_legs=sim_legs,
            flow_type=flow_type,
            golden_goose_sleeve=sleeve,
            spot_trail_anchor=spot_anchor,
            spot_trail_direction=spot_dir,
            spot_trail_bars=spot_trail_bars,
        )
        with self._lock:
            self._open_positions[aid] = pos
            self._processed_alert_ids.add(aid)
            if sleeve.upper() == "S1_0DTE_BO_EMA" and is_gg4_s1_tightens_short_vol_enabled():
                for op in self._open_positions.values():
                    if (
                        str(op.golden_goose_sleeve or "").upper()
                        in ("S3_0DTE_GEX_FLY", "S4_0DTE_CONDOR_COMB")
                        and rl._extract_underlying_root(op.symbol) == und_root
                        and op.flow_type == "NET_CREDIT"
                        and op.entry_price > 0
                        and (op.stop_loss <= 0 or op.stop_loss > op.entry_price)
                    ):
                        op.stop_loss = op.entry_price
                        logger.info(
                            "[PaperShadowExecutor] GG4 S1 gamma defense tightened %s (%s) SL to breakeven=%.2f",
                            op.golden_goose_sleeve,
                            op.alert_id,
                            op.stop_loss,
                        )
            self._persist()
        logger.info(
            "[PaperShadowExecutor] PAPER spread entry (%s, %d legs, sleeve=%s) mark=%.2f SL=%.2f TP=%.2f",
            flow_type,
            len(sim_legs),
            sleeve,
            entry_mark,
            sl_mark,
            tp_mark,
        )
        return {
            "mode": "PAPER",
            "routing_mode": f"L2_SHADOW_SPREAD:{sleeve or 'SPREAD'}",
            "flow_type": flow_type,
            "entry_mark": entry_mark,
            "arrival_mark": arrival_mark,
            "legs": tco_rows,
        }

    def _manage_spread_exit(
        self,
        *,
        pos: ShadowPaperPosition,
        alert_obj: Optional[Any],
        quotes_map: Optional[dict[str, Any]],
        cur_dt: datetime,
    ) -> Optional[dict[str, Any]]:
        legs = list(pos.spread_legs or [])
        if not legs:
            return None
        # Enforce SHORT-legs-first unwind ordering (BUY-to-close short legs before SELL-to-close long wings)
        ordered_exit_source = sorted(
            legs,
            key=lambda l: 0 if str(l.get("side", "BUY")).upper() == "SELL" else 1,
        )
        exit_legs: list[dict[str, Any]] = []
        signed_close_debit = 0.0  # NET_CREDIT close cost (>0) or NET_DEBIT close value (-signed)
        for leg in ordered_exit_source:
            exit_side = "SELL" if str(leg["side"]).upper() == "BUY" else "BUY"
            # Do NOT fall back to frozen entry fill on exits — skip until live quote arrives
            sim = self._simulate_l2_fill(
                str(leg["symbol"]),
                side=exit_side,
                quantity=int(leg["quantity"]),
                fallback_ltp=0.0,
                quotes_map=quotes_map,
            )
            if sim is None:
                return None
            arr_px, fill_px = sim
            ratio = float(leg.get("qty_ratio", 1.0))
            sign = 1.0 if str(leg["side"]).upper() == "BUY" else -1.0
            signed_close_debit += sign * fill_px * ratio
            exit_legs.append(
                {
                    "symbol": str(leg["symbol"]),
                    "side": exit_side,
                    "quantity": int(leg["quantity"]),
                    "arrival": arr_px,
                    "fill": fill_px,
                }
            )

        cur_mark = (
            max(0.0, -signed_close_debit)
            if pos.flow_type == "NET_CREDIT"
            else max(0.0, signed_close_debit)
        )
        exit_reason: Optional[str] = None
        if alert_obj is not None:
            st = str(getattr(alert_obj, "stage", "") or "").upper()
            if getattr(alert_obj, "is_invalidated", False) or st in (
                "SL_HIT",
                "INVALIDATED",
                "EXPIRED",
                "T2_ACHIEVED",
                "T3_ACHIEVED",
            ):
                exit_reason = st or "ALERT_TERMINAL"

        if exit_reason is None:
            try:
                from market.rule_schedule import intraday_squareoff_cutoff

                sq_cutoff = intraday_squareoff_cutoff(cur_dt.date(), is_derivative=True)
                if str(pos.golden_goose_sleeve or "").upper() in (
                    "S3_0DTE_GEX_FLY",
                    "S4_0DTE_CONDOR_COMB",
                ):
                    sq_cutoff = min(sq_cutoff, dt_time(14, 55))
                if cur_dt.time() >= sq_cutoff:
                    exit_reason = "INTRADAY_SQUAREOFF"
            except Exception as exc_sq:
                logger.debug("[PaperShadowExecutor] Spread squareoff check skipped: %s", exc_sq)

        if exit_reason is None:
            if pos.flow_type == "NET_CREDIT":
                if pos.stop_loss > 0 and cur_mark >= pos.stop_loss:
                    exit_reason = "SL_HIT"
                elif pos.target_1 > 0 and cur_mark <= pos.target_1:
                    exit_reason = "T1_TARGET_HIT"
            else:
                if pos.stop_loss > 0 and cur_mark <= pos.stop_loss:
                    exit_reason = "SL_HIT"
                elif pos.target_1 > 0 and cur_mark >= pos.target_1:
                    exit_reason = "T1_TARGET_HIT"

        if exit_reason is None and pos.spot_trail_anchor > 0 and pos.spot_trail_direction:
            req_bars = max(1, int(getattr(pos, "spot_trail_bars", 1) or 1))
            ema_bars = _resolve_live_ema20_bars(
                pos.symbol, exchange=pos.exchange, after_iso=pos.entered_at
            )
            live_ema20 = (
                ema_bars[-1][1]
                if ema_bars
                else _resolve_live_ema20(pos.symbol, exchange=pos.exchange)
            )
            if live_ema20 > 0:
                ratcheted = (
                    max(pos.spot_trail_anchor, round(live_ema20, 4))
                    if pos.spot_trail_direction == "BULLISH"
                    else min(pos.spot_trail_anchor, round(live_ema20, 4))
                )
                if ratcheted != pos.spot_trail_anchor:
                    pos.spot_trail_anchor = ratcheted
                    with self._lock:
                        if pos.alert_id in self._open_positions:
                            self._open_positions[pos.alert_id].spot_trail_anchor = ratcheted
                            self._persist()

            if req_bars >= 3 and ema_bars is not None and len(ema_bars) >= req_bars:
                tail = ema_bars[-req_bars:]
                if pos.spot_trail_direction == "BULLISH" and all(c < e for c, e in tail):
                    exit_reason = "SPOT_TRAIL"
                elif pos.spot_trail_direction == "BEARISH" and all(c > e for c, e in tail):
                    exit_reason = "SPOT_TRAIL"
            else:
                spot_now = 0.0
                if isinstance(quotes_map, dict):
                    q_s = (
                        quotes_map.get(pos.symbol)
                        or quotes_map.get(f"NSE:{pos.symbol}")
                        or quotes_map.get(f"BSE:{pos.symbol}")
                    )
                    if q_s is not None:
                        spot_now = float(
                            getattr(q_s, "last_price", 0.0) or getattr(q_s, "ltp", 0.0) or 0.0
                        )
                if spot_now > 0:
                    breached = (
                        pos.spot_trail_direction == "BULLISH" and spot_now < pos.spot_trail_anchor
                    ) or (
                        pos.spot_trail_direction == "BEARISH" and spot_now > pos.spot_trail_anchor
                    )
                    if req_bars <= 1:
                        if breached:
                            exit_reason = "SPOT_TRAIL"
                    else:
                        new_cnt = (pos.spot_trail_breach_count + 1) if breached else 0
                        if new_cnt != pos.spot_trail_breach_count:
                            pos.spot_trail_breach_count = new_cnt
                            with self._lock:
                                if pos.alert_id in self._open_positions:
                                    self._open_positions[
                                        pos.alert_id
                                    ].spot_trail_breach_count = new_cnt
                                    self._persist()
                        if new_cnt >= req_bars:
                            exit_reason = "SPOT_TRAIL"

        if exit_reason is None:
            return None

        from engine.order_lifecycle import record_execution_tco

        sg = _classify_sleeve_group(pos.golden_goose_sleeve)
        tco_exits: list[dict[str, Any]] = []
        for idx_l, ex_leg in enumerate(exit_legs, start=1):
            tco_exits.append(
                record_execution_tco(
                    order_id=f"SHADOW-EXIT-{pos.alert_id}-L{idx_l}",
                    symbol=ex_leg["symbol"],
                    segment="OPTIONS",
                    side=ex_leg["side"],
                    quantity=ex_leg["quantity"],
                    arrival_price=ex_leg["arrival"],
                    fill_price=ex_leg["fill"],
                    account_id=pos.account_id,
                    exchange=pos.exchange,
                    broker="FYERS",
                    broker_plan="PRIME",
                    routing_mode=f"L2_SHADOW_SPREAD_EXIT:{exit_reason}",
                    mode="PAPER",
                    sleeve_group=sg,
                )
            )
        with self._lock:
            self._open_positions.pop(pos.alert_id, None)
            self._persist()
        if pos.golden_goose_sleeve:
            try:
                rl = self._get_risk_limits()
                realized_pnl = (
                    (pos.entry_price - cur_mark) * pos.quantity
                    if pos.flow_type == "NET_CREDIT"
                    else (cur_mark - pos.entry_price) * pos.quantity
                )
                rl.record_trade(
                    symbol=pos.trade_symbol or pos.symbol,
                    action=pos.side,
                    quantity=pos.quantity,
                    price=cur_mark,
                    pnl=float(realized_pnl),
                    account_id=pos.account_id,
                    mode="PAPER",
                    sleeve=pos.golden_goose_sleeve,
                    underlying=pos.symbol,
                    session_date=cur_dt.date().isoformat(),
                )
            except Exception as exc_rl:
                logger.debug("[PaperShadowExecutor] RiskLimits record_trade skipped: %s", exc_rl)
        logger.info(
            "[PaperShadowExecutor] PAPER spread exit (%s, sleeve=%s) mark=%.2f",
            exit_reason,
            pos.golden_goose_sleeve,
            cur_mark,
        )
        return {
            "reason": exit_reason,
            "tco": tco_exits[0],
            "legs": tco_exits,
            "exit_mark": round(cur_mark, 4),
        }

    def manage_open_positions(
        self,
        *,
        alerts_by_id: Optional[dict[str, Any]] = None,
        quotes_map: Optional[dict[str, Any]] = None,
        now_dt: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        """Evaluate SL, target, and intraday squareoff exits for open shadow PAPER positions."""
        if not is_auto_paper_shadow_enabled():
            return []

        with self._lock:
            self._ensure_loaded()
            open_list = list(self._open_positions.values())

        if not open_list:
            return []

        cur_dt = now_dt or datetime.now(IST)
        eff_quotes: dict[str, Any] = dict(quotes_map) if isinstance(quotes_map, dict) else {}
        needed_syms: list[str] = []
        for pos in open_list:
            for s_cand in [pos.trade_symbol, pos.symbol] + [
                str(l.get("symbol") or "") for l in (pos.spread_legs or []) if isinstance(l, dict)
            ]:
                if not s_cand:
                    continue
                clean_c = s_cand.split(":", 1)[-1]
                if s_cand not in eff_quotes and clean_c not in eff_quotes:
                    needed_syms.append(s_cand)
        if needed_syms:
            try:
                from market.quotes import get_quote

                uniq_needed = list(dict.fromkeys(needed_syms))
                fetched = get_quote(uniq_needed, ws_only=True) or {}
                if len(fetched) < len(uniq_needed):
                    rem = [
                        s
                        for s in uniq_needed
                        if s not in fetched and s.split(":", 1)[-1] not in fetched
                    ]
                    if rem:
                        fetched.update(get_quote(rem) or {})
                eff_quotes.update(fetched)
            except Exception as exc_q:
                logger.debug(
                    "[PaperShadowExecutor] Spread leg batch quote prefetch skipped: %s", exc_q
                )

        closed_records: list[dict[str, Any]] = []

        for pos in open_list:
            alert_obj = alerts_by_id.get(pos.alert_id) if alerts_by_id else None
            if pos.spread_legs:
                spread_exit = self._manage_spread_exit(
                    pos=pos,
                    alert_obj=alert_obj,
                    quotes_map=eff_quotes,
                    cur_dt=cur_dt,
                )
                if spread_exit is not None:
                    closed_records.append(spread_exit)
                continue

            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            fallback_px = 0.0
            if alert_obj is not None:
                fallback_px = float(
                    getattr(alert_obj, "option_premium", 0.0)
                    or getattr(alert_obj, "ltp", 0.0)
                    or 0.0
                )

            sim = self._simulate_l2_fill(
                pos.trade_symbol,
                side=exit_side,
                quantity=pos.quantity,
                fallback_ltp=fallback_px,
                quotes_map=eff_quotes,
            )
            if sim is None:
                continue
            arrival_px, exit_fill = sim

            exit_reason: Optional[str] = None
            # 1. Alert already terminated externally
            if alert_obj is not None:
                st = str(getattr(alert_obj, "stage", "") or "").upper()
                if getattr(alert_obj, "is_invalidated", False) or st in (
                    "SL_HIT",
                    "INVALIDATED",
                    "EXPIRED",
                    "T2_ACHIEVED",
                    "T3_ACHIEVED",
                ):
                    exit_reason = st or "ALERT_TERMINAL"

            # 2. Intraday squareoff cutoff
            if exit_reason is None:
                try:
                    from market.rule_schedule import intraday_squareoff_cutoff

                    is_deriv = pos.segment in ("OPTIONS", "FUTURES")
                    sq_cutoff = intraday_squareoff_cutoff(cur_dt.date(), is_derivative=is_deriv)
                    if cur_dt.time() >= sq_cutoff:
                        exit_reason = "INTRADAY_SQUAREOFF"
                except Exception as exc_sq:
                    logger.debug("[PaperShadowExecutor] Squareoff cutoff check skipped: %s", exc_sq)

            # 3. Price-based SL / Target evaluation
            if exit_reason is None:
                is_long_payoff = pos.side == "BUY"
                eff_sl = pos.entry_price if pos.t1_hit else pos.stop_loss
                if is_long_payoff:
                    if eff_sl > 0 and exit_fill <= eff_sl:
                        exit_reason = "BREAKEVEN_SL" if pos.t1_hit else "SL_HIT"
                    elif pos.target_2 > 0 and exit_fill >= pos.target_2:
                        exit_reason = "T2_TARGET_HIT"
                    elif pos.target_1 > 0 and exit_fill >= pos.target_1:
                        if pos.target_2 > pos.target_1:
                            with self._lock:
                                if pos.alert_id in self._open_positions:
                                    self._open_positions[pos.alert_id].t1_hit = True
                                    self._persist()
                        else:
                            exit_reason = "T1_TARGET_HIT"
                else:
                    if eff_sl > 0 and exit_fill >= eff_sl:
                        exit_reason = "BREAKEVEN_SL" if pos.t1_hit else "SL_HIT"
                    elif pos.target_2 > 0 and exit_fill <= pos.target_2:
                        exit_reason = "T2_TARGET_HIT"
                    elif pos.target_1 > 0 and exit_fill <= pos.target_1:
                        if 0 < pos.target_2 < pos.target_1:
                            with self._lock:
                                if pos.alert_id in self._open_positions:
                                    self._open_positions[pos.alert_id].t1_hit = True
                                    self._persist()
                        else:
                            exit_reason = "T1_TARGET_HIT"

            if exit_reason is None:
                continue

            from engine.order_lifecycle import record_execution_tco

            sg = _classify_sleeve_group(pos.golden_goose_sleeve)
            tco_row = record_execution_tco(
                order_id=f"SHADOW-EXIT-{pos.alert_id}",
                symbol=pos.trade_symbol,
                segment=pos.segment,
                side=exit_side,
                quantity=pos.quantity,
                arrival_price=arrival_px,
                fill_price=exit_fill,
                account_id=pos.account_id,
                exchange=pos.exchange,
                broker="FYERS",
                broker_plan="PRIME",
                routing_mode=f"L2_SHADOW_EXIT:{exit_reason}",
                mode="PAPER",
                sleeve_group=sg,
            )
            with self._lock:
                self._open_positions.pop(pos.alert_id, None)
                self._persist()
            closed_records.append({"reason": exit_reason, "tco": tco_row})
            logger.info(
                "[PaperShadowExecutor] PAPER exit (%s) %s %s qty=%d fill=%.2f",
                exit_reason,
                exit_side,
                pos.trade_symbol,
                pos.quantity,
                exit_fill,
            )

        return closed_records

    def get_status_summary(self) -> dict[str, Any]:
        """Return read-only operational state of PaperShadowExecutor for graduation telemetry."""
        with self._lock:
            self._ensure_loaded()
            open_cnt = len(self._open_positions)
            proc_cnt = len(self._processed_alert_ids)
        return {
            "enabled": is_auto_paper_shadow_enabled(),
            "allow_non_gg4": is_non_gg4_paper_shadow_allowed(),
            "sleeve_allowlist": list(get_paper_shadow_sleeve_allowlist()),
            "open_positions_count": open_cnt,
            "processed_alerts_count": proc_cnt,
        }


paper_shadow_executor = PaperShadowExecutor()


def maybe_execute_shadow_paper_entry(
    alert: Any, *, quotes_map: Optional[dict[str, Any]] = None
) -> Optional[dict[str, Any]]:
    """Hook called when an alert is approved; runs only when AUTO_PAPER_SHADOW_EXECUTE=1 and not LIVE."""
    return paper_shadow_executor.maybe_execute_entry(alert, quotes_map=quotes_map)


def manage_shadow_paper_exits(
    *,
    alerts_by_id: Optional[dict[str, Any]] = None,
    quotes_map: Optional[dict[str, Any]] = None,
    now_dt: Optional[datetime] = None,
) -> list[dict[str, Any]]:
    """Hook called on monitor ticks to evaluate SL/target exits for open PAPER shadow trades."""
    return paper_shadow_executor.manage_open_positions(
        alerts_by_id=alerts_by_id,
        quotes_map=quotes_map,
        now_dt=now_dt,
    )
