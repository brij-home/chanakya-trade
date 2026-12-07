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
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import threading
from typing import Any, Optional

from config.constants import IST
from config.paths import app_data_path

logger = logging.getLogger("engine.paper_shadow_executor")


def is_auto_paper_shadow_enabled() -> bool:
    """Return True only when opt-in `AUTO_PAPER_SHADOW_EXECUTE=1` is set and mode is not LIVE."""
    if os.environ.get("AUTO_PAPER_SHADOW_EXECUTE", "").strip() != "1":
        return False
    return not _is_live_mode_blocked()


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


class PaperShadowExecutor:
    """Manages opt-in PAPER-mode L2 shadow entries, SL/target exits, and TCO logging."""

    def __init__(self, state_path: Optional[Path] = None) -> None:
        self._lock = threading.RLock()
        self._state_path = state_path
        self._open_positions: dict[str, ShadowPaperPosition] = {}
        self._processed_alert_ids: set[str] = set()
        self._loaded = False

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
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "open_positions": {k: asdict(v) for k, v in self._open_positions.items()},
                "processed_alert_ids": sorted(self._processed_alert_ids)[-1000:],
            }
            tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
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
        if stage not in ("IGNITED", "TRIGGERED", "ACTIVE"):
            return False
        if getattr(alert, "is_invalidated", False) or getattr(alert, "is_expired", False):
            return False
        env = str(getattr(alert, "environment", "LIVE") or "LIVE").upper().strip()
        if env == "TEST" or not getattr(alert, "is_live", True):
            return False
        metrics = getattr(alert, "metrics", None) or {}
        if metrics.get("shadow_only"):
            return False

        conf = float(getattr(alert, "confidence", 0) or 0)
        tier = str(
            metrics.get("conviction_tier") or getattr(alert, "conviction_tier", "") or ""
        ).upper()
        is_dnm = bool(getattr(alert, "is_do_not_miss", False))
        if conf < 75 and tier not in ("APEX_CONFLUENCE", "DO_NOT_MISS", "HIGH") and not is_dnm:
            return False

        sl = float(getattr(alert, "stop_loss", 0.0) or 0.0)
        t1 = float(getattr(alert, "target_level", 0.0) or 0.0)
        if sl <= 0 or t1 <= 0:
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
        levels = asks if side == "BUY" else bids
        rem = max(1, int(quantity))
        notional = 0.0
        filled_qty = 0
        for lvl in levels:
            px = float(lvl.get("price", 0.0) or 0.0)
            sz = int(lvl.get("qty", lvl.get("quantity", 0)) or 0)
            if px <= 0 or sz <= 0:
                continue
            take = min(rem, sz)
            notional += px * take
            filled_qty += take
            rem -= take
            if rem <= 0:
                break

        if filled_qty > 0 and rem == 0:
            fill = notional / filled_qty
        elif side == "BUY":
            fill = best_ask if best_ask > 0 else (ltp if ltp > 0 else arrival)
        else:
            fill = best_bid if best_bid > 0 else (ltp if ltp > 0 else arrival)

        if arrival <= 0 or fill <= 0:
            return None
        return round(arrival, 4), round(fill, 4)

    def maybe_execute_entry(
        self,
        alert: Any,
        *,
        quotes_map: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        """Execute a simulated PAPER L2 entry for an approved high-conviction alert."""
        if not is_auto_paper_shadow_enabled():
            return None

        aid = str(getattr(alert, "alert_id", "") or "").strip()
        if not aid or not self._is_eligible_alert(alert):
            return None

        with self._lock:
            self._ensure_loaded()
            if aid in self._processed_alert_ids or aid in self._open_positions:
                return None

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

        from engine.order_lifecycle import record_execution_tco

        acct = self._resolve_account_id()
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
            routing_mode="L2_SHADOW_SIM",
            mode="PAPER",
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
        closed_records: list[dict[str, Any]] = []

        for pos in open_list:
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            alert_obj = alerts_by_id.get(pos.alert_id) if alerts_by_id else None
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
                quotes_map=quotes_map,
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
