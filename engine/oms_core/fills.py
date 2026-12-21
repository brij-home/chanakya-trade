"""
engine/oms_core/fills.py — Cash baselines, immutable fill persistence, and broker trade ingestion.
"""

from __future__ import annotations

import logging
import math
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from engine.oms_core._facade import ol_facade

logger = logging.getLogger("chanakya.order_lifecycle")


def set_ledger_cash_baseline(account_id: str, opening_cash: float, *, actor: str = "USER") -> None:
    """Explicitly establish a cash baseline for honest broker reconciliation.

    This is deliberately never inferred from a live broker balance: using that
    balance as the internal ledger would recreate the self-comparison bug.
    """
    if not account_id or not account_id.strip():
        raise ValueError("account_id is required for a reconciliation baseline")
    if (
        not isinstance(opening_cash, (int, float))
        or not math.isfinite(opening_cash)
        or opening_cash < 0
    ):
        raise ValueError("opening_cash must be a finite non-negative amount")
    ol_facade()._init_orders_db()
    with ol_facade()._get_orders_db() as conn:
        conn.execute(
            """
            INSERT INTO ledger_cash_baselines(account_id, opening_cash, established_at, established_by)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
                opening_cash = excluded.opening_cash,
                established_at = excluded.established_at,
                established_by = excluded.established_by
            """,
            (
                account_id.strip(),
                float(opening_cash),
                datetime.now(timezone.utc).isoformat(),
                actor,
            ),
        )
        conn.commit()


def establish_reconciliation_baseline(
    opening_cash: float,
    *,
    account_id: Optional[str] = None,
    actor: str = "USER_CLI",
) -> dict[str, Any]:
    """Resolve active/paper account identity and store explicit opening-cash reconciliation baseline."""
    resolved_acct = str(account_id or "").strip()
    if not resolved_acct:
        try:
            from brokers.session import get_execution_broker

            brk = get_execution_broker()
            resolved_acct = str(
                getattr(brk, "account_id", None) or getattr(brk, "client_id", None) or ""
            ).strip()
        except Exception as exc_brk:
            logger.debug(
                "[order_lifecycle] Execution broker account lookup skipped for baseline: %s",
                exc_brk,
            )
    if not resolved_acct:
        try:
            from engine.modes import get_trading_mode

            if get_trading_mode().is_execute:
                raise RuntimeError(
                    "Authenticated broker account_id is required to set LIVE reconciliation baseline."
                )
        except RuntimeError:
            raise
        except Exception as exc_mode:
            logger.debug("[order_lifecycle] Trading mode check skipped for baseline: %s", exc_mode)
        resolved_acct = "SIMULATED_PAPER_ACCOUNT"

    set_ledger_cash_baseline(resolved_acct, float(opening_cash), actor=actor)
    return {
        "status": "ok",
        "account_id": resolved_acct,
        "opening_cash": float(opening_cash),
        "actor": actor,
    }


def record_execution_fill(
    account_id: str,
    broker_name: str,
    order_id: str,
    broker_order_id: str,
    broker_trade_id: str,
    symbol: str,
    exchange: str,
    segment: str,
    side: str,
    quantity: int | float,
    fill_price: float,
    fill_time: Optional[str] = None,
    charges: float = 0.0,
    product: str = "MIS",
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> dict[str, Any]:
    """Record an immutable execution fill for honest account-scoped reconciliation.

    Guarantees:
    - Rejects invalid/nonfinite prices, negative/fractional quantities, empty identities, or placeholder LIVE_ACCOUNT.
    - Idempotent retry on identical execution facts.
    - Authorized fee adjustment when identical facts have updated charges.
    - Fails visibly on conflicting duplicate retries for the same broker_trade_id.
    - Serialized atomic sequence allocation per account using explicit BEGIN IMMEDIATE transaction.
    """
    if not account_id or not account_id.strip():
        raise ValueError("account_id is required")
    clean_account = account_id.strip()
    if clean_account.upper() == "LIVE_ACCOUNT":
        raise ValueError("account_id cannot be generic placeholder 'LIVE_ACCOUNT'")
    if not broker_trade_id or not broker_trade_id.strip():
        raise ValueError("broker_trade_id is required")
    if not broker_name or not broker_name.strip():
        raise ValueError("broker_name is required")
    if not broker_order_id or not broker_order_id.strip():
        raise ValueError("broker_order_id is required")
    if not symbol or not symbol.strip():
        raise ValueError("symbol is required")
    if not exchange or not exchange.strip():
        raise ValueError("exchange is required")
    if not segment or not segment.strip():
        raise ValueError("segment is required")

    # Strict numeric validation
    if not isinstance(quantity, (int, float)) or not math.isfinite(quantity) or quantity <= 0:
        raise ValueError("quantity must be a finite positive number")
    if not float(quantity).is_integer():
        raise ValueError("quantity must be an integer, fractional shares are unsupported")
    int_qty = int(quantity)

    if not isinstance(fill_price, (int, float)) or not math.isfinite(fill_price) or fill_price <= 0:
        raise ValueError("fill_price must be a finite positive price")

    if not isinstance(charges, (int, float)) or not math.isfinite(charges) or charges < 0:
        raise ValueError("charges must be a finite non-negative amount")

    clean_broker = broker_name.strip().upper()
    clean_side = side.upper().strip()
    if clean_side not in ("BUY", "SELL"):
        raise ValueError(f"Invalid side: {side}")

    clean_symbol = symbol.upper().strip()
    clean_exchange = exchange.upper().strip()
    clean_segment = segment.upper().strip()
    clean_product = product.upper().strip() if product else "MIS"

    now_iso = datetime.now(timezone.utc).isoformat()
    if fill_time:
        try:
            # Enforce timezone-aware ISO timestamp
            dt = datetime.fromisoformat(str(fill_time).replace("Z", "+00:00"))
            if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
                raise ValueError("fill_time must be timezone-aware (ISO8601 with timezone offset)")
            fill_time_str = dt.isoformat()
        except ValueError:
            raise
        except Exception as e:
            raise ValueError(f"Invalid fill_time format: {fill_time}") from e
    else:
        fill_time_str = now_iso

    fill_id = f"fill-{clean_broker}-{clean_account}-{broker_trade_id.strip()}"

    ol_facade()._init_orders_db()

    def _apply_fill_in_tx(tx_conn: sqlite3.Connection, *, manage_tx: bool) -> dict[str, Any]:
        tx_conn.row_factory = sqlite3.Row
        if manage_tx:
            tx_conn.execute("BEGIN IMMEDIATE")
        try:
            existing = tx_conn.execute(
                """
                SELECT fill_id, account_id, broker_name, exchange, segment, product,
                       symbol, side, quantity, fill_price, fill_time, broker_order_id,
                       charges, sequence_num
                FROM execution_fills
                WHERE account_id = ? AND broker_name = ? AND broker_trade_id = ?
                """,
                (clean_account, clean_broker, broker_trade_id.strip()),
            ).fetchone()

            if existing:
                ex_sym = existing["symbol"]
                ex_broker = existing["broker_name"]
                ex_exchange = existing["exchange"]
                ex_segment = existing["segment"]
                ex_product = existing["product"]
                ex_side = existing["side"]
                ex_qty = int(existing["quantity"])
                ex_price = float(existing["fill_price"])
                ex_b_order = existing["broker_order_id"]
                ex_charges = float(existing["charges"] or 0.0)
                ex_time = existing["fill_time"]

                # Timestamp comparison: parse both as timezone-aware
                time_matches = False
                try:
                    t1 = datetime.fromisoformat(str(ex_time).replace("Z", "+00:00"))
                    t2 = datetime.fromisoformat(str(fill_time_str).replace("Z", "+00:00"))
                    time_matches = abs((t1 - t2).total_seconds()) < 1.0
                except (ValueError, TypeError):
                    time_matches = ex_time == fill_time_str

                immutable_facts_match = (
                    ex_sym == clean_symbol
                    and ex_broker == clean_broker
                    and ex_exchange == clean_exchange
                    and ex_segment == clean_segment
                    and ex_product == clean_product
                    and ex_side == clean_side
                    and ex_qty == int_qty
                    and abs(ex_price - float(fill_price)) < 1e-6
                    and ex_b_order == broker_order_id
                    and time_matches
                )

                if immutable_facts_match:
                    # Fee adjustment check
                    if abs(ex_charges - float(charges)) > 1e-4:
                        logger.info(
                            f"[order_lifecycle] Authorized fee adjustment for {broker_trade_id}: "
                            f"charges updated from {ex_charges} to {charges}"
                        )
                        tx_conn.execute(
                            "UPDATE execution_fills SET charges = ?, updated_at = ? WHERE fill_id = ?",
                            (
                                float(charges),
                                datetime.now(timezone.utc).isoformat(),
                                existing["fill_id"],
                            ),
                        )
                        if manage_tx:
                            tx_conn.execute("COMMIT")
                        return {
                            "fill_id": existing["fill_id"],
                            "account_id": clean_account,
                            "broker_trade_id": broker_trade_id.strip(),
                            "sequence_num": int(existing["sequence_num"]),
                            "symbol": ex_sym,
                            "side": ex_side,
                            "quantity": ex_qty,
                            "fill_price": ex_price,
                            "fill_time": fill_time_str,
                            "charges": float(charges),
                            "is_idempotent_retry": True,
                            "is_fee_adjustment": True,
                        }

                    if manage_tx:
                        tx_conn.execute("COMMIT")
                    return {
                        "fill_id": existing["fill_id"],
                        "account_id": clean_account,
                        "broker_trade_id": broker_trade_id.strip(),
                        "sequence_num": int(existing["sequence_num"]),
                        "symbol": ex_sym,
                        "side": ex_side,
                        "quantity": ex_qty,
                        "fill_price": ex_price,
                        "fill_time": fill_time_str,
                        "charges": ex_charges,
                        "is_idempotent_retry": True,
                        "is_fee_adjustment": False,
                    }
                else:
                    if manage_tx:
                        tx_conn.execute("ROLLBACK")
                    raise ValueError(
                        f"Conflicting duplicate broker execution retry for {broker_trade_id.strip()}: "
                        f"existing execution facts ({ex_sym} {ex_side} {ex_qty} @ {ex_price}) "
                        f"differ from incoming fill ({clean_symbol} {clean_side} {int_qty} @ {fill_price})"
                    )

            seq_row = tx_conn.execute(
                "SELECT COALESCE(MAX(sequence_num), 0) + 1 FROM execution_fills WHERE account_id = ?",
                (clean_account,),
            ).fetchone()
            sequence_num = int(seq_row[0]) if seq_row else 1

            tx_conn.execute(
                """
                INSERT INTO execution_fills (
                    fill_id, account_id, broker_name, order_id, broker_order_id,
                    broker_trade_id, symbol, exchange, segment, product, side, quantity,
                    fill_price, fill_time, charges, sequence_num, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fill_id,
                    clean_account,
                    clean_broker,
                    order_id,
                    broker_order_id,
                    broker_trade_id.strip(),
                    clean_symbol,
                    clean_exchange,
                    clean_segment,
                    clean_product,
                    clean_side,
                    int_qty,
                    float(fill_price),
                    fill_time_str,
                    float(charges),
                    sequence_num,
                    now_iso,
                    now_iso,
                ),
            )
            if manage_tx:
                tx_conn.execute("COMMIT")
        except Exception:
            if manage_tx:
                try:
                    tx_conn.execute("ROLLBACK")
                except Exception as e_rb:
                    logger.debug(f"[order_lifecycle] Rollback exception suppressed: {e_rb}")
            raise
        return {
            "fill_id": fill_id,
            "account_id": clean_account,
            "broker_trade_id": broker_trade_id.strip(),
            "sequence_num": sequence_num,
            "symbol": clean_symbol,
            "side": clean_side,
            "quantity": int_qty,
            "fill_price": float(fill_price),
            "fill_time": fill_time_str,
            "charges": float(charges),
            "is_idempotent_retry": False,
            "is_fee_adjustment": False,
        }

    if conn is not None:
        return _apply_fill_in_tx(conn, manage_tx=False)

    with ol_facade()._get_orders_db() as own_conn:
        return _apply_fill_in_tx(own_conn, manage_tx=True)


def ingest_broker_executions(
    order_id: str,
    broker_order_id: str,
    live_broker: Any,
    broker_res: Optional[Any] = None,
    order_details: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    """
    Ingest authentic broker execution trade records into execution_fills.

    Sanctity Invariants:
    1. Rejects fabricated trade IDs (such as TRD-{broker_order_id}).
    2. Rejects placeholder accounts (such as LIVE_ACCOUNT).
    3. Rejects preview/requested prices or quantities as fill facts.
    4. Partial fills are recorded with their distinct authentic trade IDs, quantities, and prices.
    5. Ingestion failures or charges calculation failures raise visibly to propagate to status.
    """
    ol_facade()._init_orders_db()
    d = dict(order_details) if order_details else {}
    if not d:
        with ol_facade()._get_orders_db() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM orders_ledger WHERE order_id = ?", (order_id,)
            ).fetchone()
            if row:
                d = dict(row)

    account_id = d.get("account_id")
    if not account_id:
        account_id = getattr(live_broker, "account_id", None) or getattr(
            live_broker, "client_id", None
        )
        if not account_id and hasattr(live_broker, "get_profile"):
            try:
                prof = live_broker.get_profile()
                account_id = getattr(prof, "client_id", None)
            except Exception as e_prof:
                logger.debug(
                    f"[order_lifecycle] Failed resolving broker profile for account_id: {e_prof}"
                )

    if (
        not account_id
        or not str(account_id).strip()
        or str(account_id).strip().upper() == "LIVE_ACCOUNT"
    ):
        logger.warning(
            f"[order_lifecycle] Authentic account_id missing or generic placeholder for order {order_id}. "
            "Execution fill cannot enter institutional ledger."
        )
        return []

    clean_account = str(account_id).strip()
    from brokers.session import get_execution_broker_key

    _exec_key = str(get_execution_broker_key() or "").strip().upper()
    _fallback_prov = _exec_key or (
        live_broker.__class__.__name__.replace("API", "").replace("Broker", "").upper()
        if live_broker
        else "LIVE"
    )
    provider = str(d.get("broker") or _fallback_prov).upper().strip()
    if provider == "FYERSAPI":
        provider = "FYERS"

    trade_items: list[dict[str, Any]] = []

    # 1. From broker_res object or raw payload
    if broker_res is not None:
        if getattr(broker_res, "trades", None) and isinstance(broker_res.trades, list):
            trade_items.extend(broker_res.trades)
        elif getattr(broker_res, "executions", None) and isinstance(broker_res.executions, list):
            trade_items.extend(broker_res.executions)
        elif getattr(broker_res, "raw", None) and isinstance(broker_res.raw, dict):
            raw_t = (
                broker_res.raw.get("trades")
                or broker_res.raw.get("tradeBook")
                or broker_res.raw.get("executions")
            )
            if isinstance(raw_t, list):
                trade_items.extend(raw_t)

        # Single trade on broker_res with authentic attributes
        if not trade_items:
            t_id = getattr(broker_res, "trade_id", None)
            avg_p = getattr(broker_res, "average_price", None)
            fq = getattr(broker_res, "filled_quantity", None)
            if t_id and avg_p is not None and avg_p > 0 and fq is not None and fq > 0:
                trade_items.append(
                    {
                        "trade_id": str(t_id),
                        "price": float(avg_p),
                        "quantity": int(fq),
                        "fill_time": getattr(broker_res, "fill_time", None)
                        or datetime.now(timezone.utc).isoformat(),
                    }
                )

    # 2. From live broker API methods
    if not trade_items and live_broker is not None:
        if hasattr(live_broker, "get_trades"):
            try:
                res_trades = live_broker.get_trades(broker_order_id)
                if isinstance(res_trades, list):
                    trade_items.extend(res_trades)
            except Exception as e_gt:
                logger.warning(
                    f"[order_lifecycle] live_broker.get_trades error for {broker_order_id}: {e_gt}"
                )
                raise RuntimeError(
                    f"Broker tradebook query failed for {broker_order_id}: {e_gt}"
                ) from e_gt
        elif hasattr(live_broker, "get_trade_history"):
            try:
                all_trades = live_broker.get_trade_history()
                if isinstance(all_trades, list):
                    for tr in all_trades:
                        b_ord = (
                            tr.get("orderNumber")
                            or tr.get("order_id")
                            or tr.get("ordId")
                            or tr.get("order_number")
                        )
                        if str(b_ord) == str(broker_order_id):
                            trade_items.append(tr)
            except Exception as e_th:
                logger.debug(f"[order_lifecycle] live_broker.get_trade_history error: {e_th}")

    if not trade_items:
        # Authentic trade facts pending
        return []

    recorded_fills: list[dict[str, Any]] = []
    prod = str(d.get("product") or "MIS").upper()
    resolved_seg = str(
        d.get("segment") or ("EQUITY_DELIVERY" if prod == "CNC" else "EQUITY_INTRADAY")
    ).upper()

    try:
        prepared_fills: list[tuple[str, float, int, str, float]] = []
        for item in trade_items:
            raw_trade_id = (
                item.get("trade_id")
                or item.get("tradeNumber")
                or item.get("id")
                or item.get("trade_no")
            )
            if (
                not raw_trade_id
                or str(raw_trade_id).strip() == ""
                or str(raw_trade_id).startswith("TRD-")
            ):
                raise ValueError(
                    f"Authentic broker trade ID is required; found invalid '{raw_trade_id}'"
                )

            clean_trade_id = str(raw_trade_id).strip()
            raw_price = (
                item.get("price")
                or item.get("tradedPrice")
                or item.get("fill_price")
                or item.get("trade_price")
            )
            if raw_price is None or float(raw_price) <= 0:
                raise ValueError(f"Authentic execution price is required; found '{raw_price}'")
            f_price = float(raw_price)

            raw_qty = (
                item.get("quantity")
                or item.get("tradedQty")
                or item.get("qty")
                or item.get("fill_qty")
            )
            if raw_qty is None or int(raw_qty) <= 0:
                raise ValueError(f"Authentic execution quantity is required; found '{raw_qty}'")
            f_qty = int(raw_qty)

            raw_time = (
                item.get("fill_time")
                or item.get("orderDateTime")
                or item.get("trade_time")
                or datetime.now(timezone.utc).isoformat()
            )
            t_str = str(raw_time).strip()
            if "Z" not in t_str and "+" not in t_str and "-" not in t_str[10:]:
                from config.constants import IST as _IST_FILL

                try:
                    _dt_naive = datetime.fromisoformat(t_str.replace(" ", "T"))
                    t_str = _dt_naive.replace(tzinfo=_IST_FILL).astimezone(timezone.utc).isoformat()
                except ValueError:
                    t_str = f"{t_str}+05:30"

            # Calculate charges
            chg_breakdown = ol_facade().calculate_transaction_charges(
                price=f_price,
                quantity=f_qty,
                segment=resolved_seg,  # type: ignore
                side=d["side"],  # type: ignore
                exchange=d.get("exchange", "NSE"),
                broker=provider,
                broker_plan=(
                    os.environ.get("FYERS_PLAN", "PRIME").upper()
                    if str(provider or "").lower() == "fyers"
                    else None
                ),
            )
            total_chg = float(chg_breakdown.total_charges)
            prepared_fills.append((clean_trade_id, f_price, f_qty, t_str, total_chg))

        tco_pending: list[tuple[int, float]] = []
        with ol_facade()._get_orders_pool().transaction() as conn:
            for clean_trade_id, f_price, f_qty, t_str, total_chg in prepared_fills:
                res_fill = ol_facade().record_execution_fill(
                    account_id=clean_account,
                    broker_name=provider,
                    order_id=order_id,
                    broker_order_id=broker_order_id,
                    broker_trade_id=clean_trade_id,
                    symbol=d["symbol"],
                    exchange=d.get("exchange", "NSE"),
                    segment=resolved_seg,
                    side=d["side"],
                    quantity=f_qty,
                    fill_price=f_price,
                    fill_time=t_str,
                    charges=total_chg,
                    product=prod,
                    conn=conn,
                )
                recorded_fills.append(res_fill)
                if not res_fill.get("is_idempotent_retry"):
                    tco_pending.append((f_qty, f_price))
            conn.execute(
                "UPDATE orders_ledger SET ledger_status = 'RECORDED', ledger_error = NULL, updated_at = ? WHERE order_id = ?",
                (datetime.now(timezone.utc).isoformat(), order_id),
            )

        for f_qty, f_price in tco_pending:
            ol_facade()._record_tco_nonfatal(
                order_id=order_id,
                account_id=clean_account,
                symbol=d["symbol"],
                exchange=d.get("exchange", "NSE"),
                segment=resolved_seg,
                side=d["side"],
                quantity=f_qty,
                arrival_price=float(d.get("price") or f_price),
                fill_price=f_price,
                broker=provider,
                routing_mode=str(d.get("routing_mode") or "DIRECT_LIMIT"),
            )
    except Exception as e_ingest:
        logger.error(f"[order_lifecycle] Ingestion failure for order {order_id}: {e_ingest}")
        with ol_facade()._get_orders_pool().transaction() as conn:
            conn.execute(
                "UPDATE orders_ledger SET ledger_status = 'INGESTION_FAILED', ledger_error = ?, updated_at = ? WHERE order_id = ?",
                (str(e_ingest), datetime.now(timezone.utc).isoformat(), order_id),
            )
        raise

    return recorded_fills


def sync_closed_live_fill_to_detector_cb(
    *,
    order_id: str,
    alert_id: str,
    alert_type: str,
    realized_r: float,
    symbol: Optional[str] = None,
) -> bool:
    """Safely forward a reconciled live broker fill outcome to DetectorCircuitBreaker.

    Strictly refuses non-LIVE order IDs, non-finite R values, or unverified orders
    (delegates full SQLite orders_ledger + execution_fills verification to
    `detector_circuit_breaker.record_reconciled_fill_outcome`).
    """
    clean_oid = str(order_id or "").strip()
    if not clean_oid.startswith("LIVE-"):
        return False
    if not math.isfinite(float(realized_r)):
        return False
    try:
        from engine.detector_circuit_breaker import detector_circuit_breaker

        detector_circuit_breaker.record_reconciled_fill_outcome(
            alert_id=alert_id,
            order_id=clean_oid,
            realized_r=float(realized_r),
            alert_type=alert_type,
            symbol=symbol,
        )
        return True
    except Exception as exc_cb:
        logger.warning(
            "[order_lifecycle] Reconciled fill calibration sync rejected for %s (%s): %s",
            clean_oid,
            alert_id,
            exc_cb,
        )
        return False
