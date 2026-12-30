"""
engine/oms_core/exec_guards.py — Fail-closed pre-execution invariants and execution orchestrator.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from engine.oms_core._facade import ol_facade
from engine.oms_core.contracts import OrderIntent

logger = logging.getLogger("chanakya.order_lifecycle")


def _validate_pre_execution_invariants(
    order_id: str,
    d: dict[str, Any],
    *,
    allow_override: bool = False,
) -> tuple[Any, str, float, float, str, dict[str, Any]]:
    """Validate lockout, cross-mode, CONFIRMED state, preview_hash, and live qualification before SUBMITTING."""
    from engine.risk_limits import risk_limits, RiskLimitError

    try:
        charges_preview = (
            json.loads(d.get("charges_json") or "{}")
            if isinstance(d.get("charges_json"), str)
            else (d.get("charges") or {})
        )
        risk_limits.check(
            symbol=d["symbol"],
            action=d["side"],
            quantity=int(d["quantity"]),
            price=float(d["price"]),
            allow_override=allow_override,
            execution_mode=d.get("mode"),
            strategy=(
                charges_preview.get("strategy") if isinstance(charges_preview, dict) else None
            ),
        )
    except RiskLimitError as rle:
        raise PermissionError(f"Order execution violates risk limits: {rle}") from rle

    # ── Emergency Circuit Breaker Lockout Check ────────────────────────────
    is_locked, remaining_sec = ol_facade().is_emergency_lockout_active()
    if is_locked:
        raise PermissionError(
            f"Emergency circuit breaker lockout active ({remaining_sec:.0f}s remaining). "
            f"New order execution blocked to preserve capital."
        )

    mode_info = ol_facade().get_trading_mode()
    now_iso = datetime.now(timezone.utc).isoformat()

    # ── P0 Invariant 1: Cross-Mode Protection ──────────────────────────────
    if d["mode"] != mode_info.mode.name:
        raise PermissionError(
            f"Order {order_id} was generated in {d['mode']} mode but execution was attempted in "
            f"{mode_info.mode.name} mode. Cross-mode order execution is strictly prohibited."
        )

    # ── P0 Invariant 2: State Guard & Anti-Replay ──────────────────────────
    if d["status"] != "CONFIRMED":
        if d["status"] == "PREVIEW":
            target = "live execution" if mode_info.is_execute else "execution"
            raise ValueError(
                f"Order {order_id} must be CONFIRMED before {target}. Direct execution from PREVIEW is prohibited."
            )
        raise ValueError(
            f"Order {order_id} cannot be executed because its current status is '{d['status']}'. "
            "Re-execution of terminal or already active/submitted orders is strictly prohibited."
        )

    # ── P0 Invariant 3: Preview Hash Integrity Verification ────────────────
    charges_d = (
        json.loads(d.get("charges_json") or "{}")
        if isinstance(d.get("charges_json"), str)
        else (d.get("charges") or {})
    )
    trig_val = charges_d.get("trigger_price")
    sl_val = d.get("stop_loss")
    tgt_val = d.get("target")
    gtt_val = d.get("auto_gtt_oco")
    nc_val = charges_d.get("no_chase_boundary")
    row_acc = d.get("account_id") or (
        "SIMULATED_PAPER_ACCOUNT"
        if d.get("mode") != "EXECUTE"
        else (os.environ.get("BROKER_ACCOUNT_ID") or "LIVE_ACCOUNT")
    )
    expected_hash = ol_facade()._compute_order_preview_hash(
        exchange=d.get("exchange", "NSE"),
        symbol=d["symbol"],
        segment=d.get("segment", "EQUITY_INTRADAY"),
        side=d["side"],
        quantity=int(d["quantity"]),
        price=float(d["price"]),
        order_type=d["order_type"],
        product=d["product"],
        mode=d["mode"],
        account_id=str(row_acc),
        trigger_price=float(trig_val) if trig_val is not None else None,
        stop_loss=float(sl_val) if sl_val is not None else None,
        target=float(tgt_val) if tgt_val is not None else None,
        no_chase_boundary=float(nc_val) if nc_val is not None else None,
        episode_id=d.get("episode_id"),
        decision_version=int(d.get("decision_version") or 1),
        auto_gtt_oco=bool(gtt_val),
    )
    if d.get("preview_hash") and d["preview_hash"] != expected_hash:
        raise ValueError(
            f"Order {order_id} preview hash verification failed (intent parameters were tampered with or corrupted)."
        )

    # ── P0 Invariant 4: Single Atomic Transition (CONFIRMED -> SUBMITTING) ──
    _, canonical_exchange, canonical_segment = ol_facade()._resolve_order_instrument(
        d["symbol"], d["product"]
    )
    if d.get("exchange") != canonical_exchange or d.get("segment") != canonical_segment:
        raise ValueError(
            f"Order {order_id} instrument metadata does not match the authoritative instrument master."
        )

    # Check the live qualification gate before claiming SUBMITTING. A blocked
    # deployment must leave the user-confirmed order recoverable as CONFIRMED.
    if mode_info.is_execute:
        from config.constants import IST_ZONE
        from brokers.session import get_execution_broker_key
        from engine.modes import assert_live_execution_allowed
        from market.deployment_qualification import (
            get_broker_venue_qualification_matrix,
            is_broker_route_qualified,
        )

        import inspect as _inspect

        _acct_guard = str(d.get("account_id") or "") or None
        _sig_params = _inspect.signature(assert_live_execution_allowed).parameters
        if "account_id" in _sig_params or any(
            p.kind == _inspect.Parameter.VAR_KEYWORD for p in _sig_params.values()
        ):
            assert_live_execution_allowed(account_id=_acct_guard)
        else:
            assert_live_execution_allowed()
        if not d.get("preview_hash"):
            raise ValueError(
                f"Order {order_id} missing server preview_hash; live execution requires a verified preview intent."
            )

        # Freeze-limit tranche submits require durable parent/child order IDs,
        # per-child fill reconciliation, and crash-safe partial-fill recovery.
        # The current OMS only has a paper implementation of those semantics.
        from engine.smart_order_router import slice_quantity_by_freeze_limit
        from market.instruments import resolve_canonical_instrument

        canonical_instrument = resolve_canonical_instrument(d["symbol"])
        from market.instrument_master import get_verified_contract

        verified_contract = get_verified_contract(d["symbol"])
        lot_size = (
            int(verified_contract["lot_size"])
            if verified_contract
            else int(getattr(canonical_instrument, "lot_size", 1) or 1)
        )
        tranche_quantities = slice_quantity_by_freeze_limit(
            d["symbol"] if ":" in str(d["symbol"]) else f"{d['exchange']}:{d['symbol']}",
            int(d["quantity"]),
            lot_size,
            segment=d.get("segment"),
        )
        if len(tranche_quantities or []) > 1:
            raise PermissionError(
                "Live freeze-limit sliced orders are disabled until child-order IDs, "
                "partial fills, and restart recovery are durably tracked. The order "
                "remains CONFIRMED and was not sent to the broker."
            )

        if d.get("stop_loss") and bool(d.get("auto_gtt_oco", 1)):
            raise PermissionError(
                "Live automatic protective GTT orders are disabled until protective "
                "order activation, rejection, cancellation, and fill events are "
                "durably monitored. The order remains CONFIRMED and was not sent "
                "to the broker."
            )

        # Check effective-dated broker/venue/order-type qualification before SUBMITTING.
        broker_key = str(get_execution_broker_key() or "").strip().upper()
        matrix = get_broker_venue_qualification_matrix(as_of=datetime.now(IST_ZONE).date())
        brokers_map = matrix.get("brokers") or {}
        if broker_key not in brokers_map:
            raise PermissionError(
                f"Broker '{broker_key or 'UNKNOWN'}' is missing from deployment qualification matrix; live execution fail-closed."
            )
        is_gtt_route = bool(d.get("stop_loss") and bool(d.get("auto_gtt_oco", 1)))
        qual_res = is_broker_route_qualified(
            broker=broker_key,
            exchange=canonical_exchange,
            segment=canonical_segment,
            order_type=str(d.get("order_type") or "LIMIT"),
            is_gtt=is_gtt_route,
            as_of=datetime.now(IST_ZONE).date(),
        )
        if not qual_res.get("qualified", False):
            raise PermissionError(
                f"Broker/venue route blocked ({qual_res.get('reason')}): "
                f"{broker_key} {canonical_exchange}:{canonical_segment} {d.get('order_type')}. "
                "The order remains CONFIRMED and was not sent to the broker."
            )

        # SEBI Retail Algo Framework (eff. 1 Apr 2026): hard 10 OPS/segment cap before SUBMITTING.
        from market.compliance import assert_segment_ops_budget

        assert_segment_ops_budget(
            exchange=canonical_exchange,
            segment=canonical_segment,
            account_id=_acct_guard,
        )
    return mode_info, now_iso, sl_val, tgt_val, canonical_exchange, charges_d


def _execute_observe_order(order_id: str, d: dict[str, Any], mode_info: Any, now_iso: str) -> Any:
    """Mark confirmed order intent as dry-run logged in OBSERVE mode."""
    d["status"] = "REJECTED"
    d["rejection_reason"] = "Mutation blocked: System is operating in OBSERVE mode."
    with ol_facade()._get_orders_pool().transaction() as conn:
        conn.execute(
            "UPDATE orders_ledger SET status = ?, rejection_reason = ?, updated_at = ? WHERE order_id = ? AND status = 'CONFIRMED'",
            (d["status"], d["rejection_reason"], now_iso, order_id),
        )
    ol_facade().record_audit_event(
        "ORDER_REJECTED_OBSERVE_MODE", mode="OBSERVE", details={"order_id": order_id}
    )
    return ol_facade()._row_to_intent(d)


def _prepare_live_pretrade_context(
    order_id: str,
    d: dict[str, Any],
    mode_info: Any,
    now_iso: str,
    canonical_exchange: str,
    charges_d: dict[str, Any],
    *,
    allow_override: bool = False,
) -> tuple[str, str, Optional[str], Optional[float], Any, int]:
    """Run validate_pretrade with live quote/funds and claim CONFIRMED -> SUBMITTING."""
    from engine.pretrade import validate_pretrade
    from market.instruments import resolve_canonical_instrument

    pretrade_correlation_id = ol_facade().new_correlation_id("live_order")
    inst = resolve_canonical_instrument(d["symbol"])
    from market.instrument_master import get_verified_contract

    verified = get_verified_contract(d["symbol"])
    execution_lot = int(verified["lot_size"]) if verified else inst.lot_size
    execution_tick = float(verified["tick_size"]) if verified else inst.tick_size
    _live_exchange = d.get("exchange") or inst.exchange
    _live_segment = d.get("segment") or inst.segment
    from engine.pilot_safety import assert_pilot_execution_allowed

    assert_pilot_execution_allowed(
        segment=_live_segment,
        product=d["product"],
        notional=float(d["price"]) * int(d["quantity"]),
    )

    # Fetch live quote + broker funds BEFORE calling validate_pretrade.
    _ltp: float | None = None
    _quote_age_seconds: float | None = None
    _available_cash: float | None = None
    _account: str | None = None

    try:
        from brokers.session import get_execution_broker, get_execution_broker_key
        from market.quotes import get_quote

        _ctx_broker = get_execution_broker()
        if _ctx_broker is None:
            raise RuntimeError("No authenticated broker session for pretrade context fetch.")

        _account = (
            ol_facade()._resolve_broker_account_id(_ctx_broker)
            or (
                str(d.get("account_id"))
                if str(d.get("account_id") or "").strip() not in ("", "LIVE_ACCOUNT")
                else None
            )
            or (
                str(os.environ.get("BROKER_ACCOUNT_ID") or "").strip()
                if str(os.environ.get("BROKER_ACCOUNT_ID") or "").strip()
                not in ("", "LIVE_ACCOUNT")
                else None
            )
        )
        if not _account or str(_account).strip().upper() == "LIVE_ACCOUNT":
            raise RuntimeError(
                f"Live order {order_id} blocked: authentic broker account_id unavailable for pretrade/fill attribution."
            )

        # Fetch quote through the data-provider boundary.  Market age comes
        # from the received event, never the REST round-trip duration.
        _instrument = f"{_live_exchange}:{d['symbol']}"
        _quotes = get_quote([_instrument])
        _q = _quotes.get(_instrument) or _quotes.get(d["symbol"])
        if _q is not None:
            _ltp = getattr(_q, "last_price", None)
            _quote_age_seconds = getattr(_q, "age_seconds", None)
            if callable(_quote_age_seconds):
                _quote_age_seconds = _quote_age_seconds()
            if getattr(_q, "data_state", "UNAVAILABLE") != "LIVE":
                raise RuntimeError(
                    f"Live execution requires fresh LIVE data; received {getattr(_q, 'data_state', 'UNAVAILABLE')} "
                    f"from {getattr(_q, 'provider', 'unknown')}"
                )
        if _ltp is None or _ltp <= 0 or _quote_age_seconds is None:
            raise RuntimeError(
                "No timestamped fresh quote was available for live pre-trade validation."
            )

        # Live EXECUTE pretrade always fetches fresh uncached broker funds (max_age=0.0)
        _funds = ol_facade().get_cached_broker_funds(_ctx_broker, max_age=0.0)
        _available_cash = (
            _funds.available_cash
            if hasattr(_funds, "available_cash")
            else float(_funds.get("available_cash", 0.0))
            if isinstance(_funds, dict)
            else None
        )
        _prev_close = getattr(_q, "prev_close", None) or getattr(_q, "close", None)
        _portfolio_val = (
            getattr(_funds, "total_balance", None)
            or getattr(_funds, "equity_balance", None)
            or _available_cash
            if _funds is not None
            else None
        )
        try:
            from engine.risk_limits import get_atomic_daily_counters

            _counters = get_atomic_daily_counters(account_id=_account, mode="EXECUTE")
            _daily_pnl = (
                float(_counters.get("daily_pnl", 0.0))
                if isinstance(_counters, dict) and "daily_pnl" in _counters
                else None
            )
        except (ImportError, OSError, ValueError, TypeError, KeyError, RuntimeError) as exc_pnl:
            logger.warning(
                f"[order_lifecycle] Daily PnL counters unavailable for {_account}: {exc_pnl}"
            )
            _daily_pnl = None
        if _daily_pnl is None:
            # Derive FIFO lot-matched realized daily PnL from verified execution_fills/orders_ledger.
            # Never treat unclosed BUY/SELL notional cashflow as realized loss.
            try:
                from collections import deque
                from config.constants import IST as _IST_PNL

                _today_ist = datetime.now(_IST_PNL).strftime("%Y-%m-%d")
                with ol_facade()._get_orders_db() as _pnl_conn:
                    _fill_rows = _pnl_conn.execute(
                        """
                        SELECT f.symbol, f.exchange, f.segment, f.product,
                               UPPER(f.side), f.quantity, f.fill_price, COALESCE(f.charges, 0.0)
                        FROM execution_fills f
                        INNER JOIN orders_ledger o ON o.order_id = f.order_id
                        WHERE o.account_id = ? AND o.mode = 'EXECUTE'
                          AND substr(f.fill_time, 1, 10) = ?
                        ORDER BY f.fill_time ASC, f.sequence_num ASC
                        """,
                        (_account, _today_ist),
                    ).fetchall()
                _lots: dict[tuple[str, str, str, str], deque[tuple[int, float]]] = {}
                _realized = 0.0
                _total_charges = 0.0
                for _sym, _exch, _seg, _prod, _side, _qty, _px, _chg in _fill_rows:
                    _q = int(_qty or 0)
                    _p = float(_px or 0.0)
                    _total_charges += float(_chg or 0.0)
                    if _q <= 0 or _p <= 0.0 or _side not in ("BUY", "SELL"):
                        continue
                    _key = (str(_sym), str(_exch), str(_seg), str(_prod))
                    _dq = _lots.setdefault(_key, deque())
                    _signed = _q if _side == "BUY" else -_q
                    while _signed != 0 and _dq and (_dq[0][0] > 0) != (_signed > 0):
                        _lot_q, _lot_p = _dq[0]
                        _match = min(abs(_lot_q), abs(_signed))
                        if _lot_q > 0:  # Closing long
                            _realized += (_p - _lot_p) * _match
                            _new_lot = _lot_q - _match
                            _signed += _match
                        else:  # Closing short
                            _realized += (_lot_p - _p) * _match
                            _new_lot = _lot_q + _match
                            _signed -= _match
                        if _new_lot == 0:
                            _dq.popleft()
                        else:
                            _dq[0] = (_new_lot, _lot_p)
                    if _signed != 0:
                        _dq.append((_signed, _p))
                _has_open_intraday = any(bool(dq) for dq in _lots.values())
                if _fill_rows and _has_open_intraday:
                    logger.warning(
                        f"[order_lifecycle] Fail-closed: open intraday fills without broker MTM for {_account}; daily_pnl unavailable"
                    )
                    _daily_pnl = None
                else:
                    _daily_pnl = _realized - _total_charges
            except Exception as exc_fill_pnl:
                logger.warning(
                    f"[order_lifecycle] Fail-closed: live daily PnL ledger query failed for {_account}: {exc_fill_pnl}"
                )
                _daily_pnl = None

        _held_qty: int | None = None
        _open_positions: list[dict[str, Any]] | None = None
        try:
            if hasattr(_ctx_broker, "get_positions"):
                raw_pos = _ctx_broker.get_positions() or []
                _open_positions = []
                _sym_clean = str(d["symbol"] or "").upper().split(":", 1)[-1]
                for p_item in raw_pos:
                    if isinstance(p_item, dict):
                        p_sym = str(p_item.get("symbol") or "").upper().split(":", 1)[-1]
                        p_qty = int(p_item.get("quantity") or p_item.get("netQty") or 0)
                        _open_positions.append(p_item)
                    else:
                        p_sym = str(getattr(p_item, "symbol", "") or "").upper().split(":", 1)[-1]
                        p_qty = int(getattr(p_item, "quantity", 0) or 0)
                        _open_positions.append({"symbol": p_sym, "quantity": p_qty})
                    if p_sym == _sym_clean:
                        _held_qty = (_held_qty or 0) + p_qty
                if _held_qty is None:
                    _held_qty = 0
        except Exception as exc_pos:
            logger.warning(
                f"[order_lifecycle] Broker positions context unavailable for {_account}: {exc_pos}"
            )
            _held_qty = None
            _open_positions = None

    except Exception as _ctx_exc:
        # Order remains CONFIRMED (no broker call occurred, not UNKNOWN_FREEZE)
        logger.warning(
            f"[order_lifecycle] Live pretrade context fetch failed for {order_id}: {_ctx_exc}"
        )
        raise RuntimeError(
            f"Live order {order_id} blocked: pretrade context fetch failed: {_ctx_exc}"
        ) from _ctx_exc

    _no_chase = None
    _depth_sweep_vwap = None
    if isinstance(charges_d, dict):
        _raw_nc = charges_d.get("no_chase_boundary")
        if isinstance(_raw_nc, (int, float)) and _raw_nc > 0:
            _no_chase = float(_raw_nc)
        _raw_vwap = charges_d.get("depth_sweep_vwap") or charges_d.get("orderbook_expected_vwap")
        if isinstance(_raw_vwap, (int, float)) and _raw_vwap > 0:
            _depth_sweep_vwap = float(_raw_vwap)

    _pending_exit_qty = 0
    try:
        comm_sum = ol_facade().get_account_commitment_summary(
            _account or "", d["symbol"], lot_size=execution_lot
        )
        if str(d.get("side") or "").upper() == "SELL":
            _pending_exit_qty = int(comm_sum.get("P_sell_units") or 0)
        elif str(d.get("side") or "").upper() == "BUY":
            _pending_exit_qty = int(comm_sum.get("P_buy_units") or 0)
        # Subtract this order's own pending residual so it doesn't count against itself
        self_rem = max(0, int(d.get("quantity") or 0) - int(d.get("filled_quantity") or 0))
        _pending_exit_qty = max(0, _pending_exit_qty - self_rem)
    except Exception as _e_res:
        logger.debug(
            f"[order_lifecycle] Pending exit residual lookup note for {order_id}: {_e_res}"
        )

    pretrade = validate_pretrade(
        symbol=d["symbol"],
        side=d["side"],
        quantity=d["quantity"],
        order_type=d["order_type"],
        price=d["price"] if d["price"] else None,
        segment=_live_segment,
        exchange=canonical_exchange,
        account=_account,
        broker=get_execution_broker_key(),
        lot_size=execution_lot,
        tick_size=execution_tick,
        ltp=_ltp,
        prev_close=_prev_close,
        quote_age_seconds=_quote_age_seconds,
        available_cash=_available_cash,
        portfolio_value=_portfolio_val,
        daily_pnl=_daily_pnl,
        trigger_price=d["price"] if d.get("order_type") == "MARKET" else None,
        held_quantity=_held_qty,
        open_positions=_open_positions,
        no_chase_boundary=_no_chase,
        depth_sweep_vwap=_depth_sweep_vwap,
        require_context=True,
        correlation_id=pretrade_correlation_id,
        pending_exit_quantity=_pending_exit_qty,
        strategy=(charges_d.get("strategy") if isinstance(charges_d, dict) else None),
        enforce_stage1_lot_cap=True,
    )
    if not pretrade.is_eligible:
        reasons = "; ".join(pretrade.blocking_reasons)
        d["status"] = "REJECTED"
        d["rejection_code"] = "LOCAL_PRETRADE_REJECTED"
        d["rejection_reason"] = f"Pre-trade validation blocked: {reasons}"
        rejected_cas = False
        with ol_facade()._get_orders_pool().transaction() as conn:
            cur_rej = conn.execute(
                "UPDATE orders_ledger SET status = ?, rejection_reason = ?, rejection_code = ?, updated_at = ? WHERE order_id = ? AND status = 'CONFIRMED'",
                (
                    d["status"],
                    d["rejection_reason"],
                    "LOCAL_PRETRADE_REJECTED",
                    now_iso,
                    order_id,
                ),
            )
            if cur_rej.rowcount == 1:
                rejected_cas = True
                conn.execute(
                    "UPDATE account_risk_reservations SET status = 'RELEASED', updated_at = ? WHERE order_id = ? AND status = 'ACTIVE'",
                    (now_iso, order_id),
                )
        if not rejected_cas:
            raise ValueError(
                f"Order {order_id} changed state concurrently before LOCAL_PRETRADE_REJECTED could be applied; active reservation preserved."
            )
        ol_facade()._record_order_event(
            order_id,
            "LOCAL_PRETRADE_REJECTED",
            correlation_id=pretrade_correlation_id,
            broker_name=get_execution_broker_key(),
            payload={
                "rejection_code": "LOCAL_PRETRADE_REJECTED",
                "reasons": pretrade.blocking_reasons,
            },
        )
        ol_facade().record_audit_event(
            event_type="ORDER_LOCAL_PRETRADE_REJECTED",
            mode=mode_info.mode.name,
            details={
                "order_id": order_id,
                "correlation_id": pretrade_correlation_id,
                "rejection_code": "LOCAL_PRETRADE_REJECTED",
                "reasons": pretrade.blocking_reasons,
            },
        )
        raise ValueError(f"Pre-trade validation blocked: {reasons}")

    from engine.recovery_worker import has_active_unknown_freeze

    if has_active_unknown_freeze(_account):
        raise PermissionError(
            f"Live order submission blocked: Account {_account} has active UNKNOWN_FREEZE orders "
            "requiring reconciliation. Resolve outstanding frozen orders before placing new trades."
        )

    # All local safety gates passed! Atomic reservation + CONFIRMED -> SUBMITTING right before broker place_order
    from engine.oms_core.reservations import claim_order_submission_and_reserve

    claim_order_submission_and_reserve(
        order_id=order_id,
        account_id=_account,
        mode_name=mode_info.mode.name,
        now_iso=now_iso,
        available_cash=_available_cash,
        enforce_cash_cap=(_available_cash is not None),
        allow_override=allow_override,
        strategy=(charges_d.get("strategy") if isinstance(charges_d, dict) else None),
        update_account_id=True,
    )
    d["status"] = "SUBMITTING"
    if str(d.get("account_id") or "").strip() in ("", "LIVE_ACCOUNT"):
        d["account_id"] = _account
    return pretrade_correlation_id, _live_exchange, _account, _ltp, _q, execution_lot


def execute_order_intent(order_id: str, *, allow_override: bool = False) -> OrderIntent:
    """
    Transition a server-CONFIRMED order into execution.

    P0 Safety & Guardrail Contracts:
      1. Cross-Mode Protection: Refuses execution if current global runtime mode does not
         match the exact mode in which the preview was generated. Prevents paper previews
         from executing live capital upon mode switch.
      2. Anti-Replay & State Guard: Only permits orders in CONFIRMED state.
         Re-execution of terminal (FILLED, REJECTED, UNKNOWN_FREEZE) or in-flight orders raises ValueError.
      3. Single Atomic Transition: Performs an atomic DB status lock (CONFIRMED -> SUBMITTING)
         bound to active mode to guarantee exactly-once execution even under concurrent dispatches.
      4. Preview Hash Integrity: Cryptographically verifies stored preview_hash against canonical
         recomputed parameters before initiating any broker submission.
      6. Fail-Closed Live OMS: Live execution requires ALLOW_LIVE_TRADING=1, fresh quote context,
         passing pretrade risk gates, and never fabricates mock orders or IDs on timeout.
    """
    ol_facade()._init_orders_db()
    with ol_facade()._get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute("SELECT * FROM orders_ledger WHERE order_id = ?", (order_id,))
        row = cursor.fetchone()
        if not row:
            raise ValueError(f"Order {order_id} not found.")

        d = dict(row)

    from engine.observability import reset_correlation_context, set_correlation_context

    _corr_tokens = set_correlation_context(
        correlation_id=d.get("correlation_id") or order_id,
        symbol=d.get("symbol"),
    )
    try:
        return ol_facade()._execute_order_intent_body(order_id, d=d, allow_override=allow_override)
    finally:
        reset_correlation_context(_corr_tokens)


def _execute_order_intent_body(
    order_id: str,
    *,
    d: dict[str, Any],
    allow_override: bool = False,
) -> Any:
    """Coordinate pre-execution invariants and dispatch by trading mode."""
    from engine.oms_core.exec_live import _execute_live_order
    from engine.oms_core.exec_paper import _execute_simulate_order

    mode_info, now_iso, sl_val, tgt_val, canonical_exchange, charges_d = (
        _validate_pre_execution_invariants(order_id, d, allow_override=allow_override)
    )
    if mode_info.is_observe:
        return _execute_observe_order(order_id, d, mode_info, now_iso)
    if mode_info.is_simulate:
        return _execute_simulate_order(
            order_id, d, mode_info, now_iso, sl_val, tgt_val, allow_override=allow_override
        )
    pretrade_correlation_id, _live_exchange, _account, _ltp, _q, execution_lot = (
        _prepare_live_pretrade_context(
            order_id,
            d,
            mode_info,
            now_iso,
            canonical_exchange,
            charges_d,
            allow_override=allow_override,
        )
    )
    return _execute_live_order(
        order_id,
        d,
        mode_info,
        now_iso,
        pretrade_correlation_id,
        _live_exchange,
        _account,
        _ltp,
        _q,
        execution_lot,
        sl_val,
        tgt_val,
    )
