"""
engine/contract_note_reconciler.py
──────────────────────────────────
Automated 16:00 IST Contract-Note vs `execution_tco_logs` Slippage & Charge Reconciler.

Compares realized broker/contract-note executions for a trading session against
persisted `execution_tco_logs` (excluding `mode='REPLAY'`), computes signed slippage
variance (bps) and brokerage/tax variance (INR), persists immutable EOD audit
artifacts under `DATA_ROOT/postmortem/`, and advances `stage1_live_sessions` when clean.
"""

from __future__ import annotations

import csv
import io
import json
import logging
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional, Sequence
from zoneinfo import ZoneInfo

from config.paths import app_data_path
from engine.charges import calculate_transaction_charges
from engine.stage1_live_guard import get_stage1_rollout_status, record_stage1_live_session
from storage.state_db import summarize_execution_tco

logger = logging.getLogger("engine.contract_note_reconciler")
_IST_ZONE = ZoneInfo("Asia/Kolkata")


def _extract_attr_or_key(obj: Any, *keys: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        for k in keys:
            if k in obj and obj[k] not in (None, ""):
                return obj[k]
        return default
    for k in keys:
        if hasattr(obj, k):
            v = getattr(obj, k)
            if v not in (None, ""):
                return v
    return default


def parse_contract_note_csv(csv_content: str | bytes | Path) -> list[dict[str, Any]]:
    """Parse exchange/Fyers contract-note or tradebook CSV cleanly into normalized trade rows."""
    if isinstance(csv_content, Path):
        text = csv_content.read_text(encoding="utf-8")
    elif isinstance(csv_content, bytes):
        text = csv_content.decode("utf-8", errors="replace")
    else:
        text = str(csv_content)

    reader = csv.DictReader(io.StringIO(text.strip()))
    rows: list[dict[str, Any]] = []
    for raw in reader:
        norm = {str(k).strip().lower(): str(v).strip() for k, v in raw.items() if k is not None}
        sym = norm.get("symbol") or norm.get("tradingsymbol") or norm.get("instrument") or ""
        if not sym:
            continue
        side = (
            norm.get("side") or norm.get("transaction_type") or norm.get("buy/sell") or "BUY"
        ).upper()
        qty = abs(
            int(float(norm.get("quantity") or norm.get("qty") or norm.get("traded_qty") or 0))
        )
        px = float(
            norm.get("fill_price")
            or norm.get("trade_price")
            or norm.get("price")
            or norm.get("rate")
            or 0.0
        )
        if qty <= 0 or px <= 0:
            continue
        rows.append(
            {
                "symbol": sym.upper(),
                "exchange": (norm.get("exchange") or "NSE").upper(),
                "segment": (norm.get("segment") or "OPTIONS").upper(),
                "side": "BUY" if side in ("BUY", "B", "1") else "SELL",
                "quantity": qty,
                "price": px,
                "order_id": norm.get("order_id") or norm.get("broker_order_id") or "",
                "brokerage_inr": float(norm.get("brokerage") or norm.get("brokerage_inr") or 0.0)
                if (norm.get("brokerage") or norm.get("brokerage_inr"))
                else None,
                "statutory_charges_inr": float(
                    norm.get("statutory_charges_inr")
                    or norm.get("taxes")
                    or norm.get("charges")
                    or 0.0
                )
                if (norm.get("statutory_charges_inr") or norm.get("taxes") or norm.get("charges"))
                else None,
            }
        )
    return rows


def reconcile_contract_note_vs_tco(
    *,
    session_date: Optional[str] = None,
    contract_trades: Optional[Sequence[Any]] = None,
    account_id: str = "",
    sleeve_id: str = "",
    broker: str = "FYERS",
    broker_plan: str = "PRIME",
    max_slippage_diff_bps: float = 5.0,
    max_charges_diff_inr: float = 25.0,
    persist: bool = True,
) -> dict[str, Any]:
    """
    Reconcile 16:00 IST contract-note / broker tradebook against `execution_tco_logs`.

    Excludes `mode='REPLAY'` strictly from `execution_tco_logs`. Returns explicit
    `CLEAN`, `NO_LIVE_TRADES`, or `MISMATCH` verdict and updates Stage-1 session progression.
    """
    sess_str = str(session_date or datetime.now(_IST_ZONE).date().isoformat())[:10]
    sess_d = date.fromisoformat(sess_str)

    # Pull all non-replay TCO logs recorded on `session_date`
    tco_summary = summarize_execution_tco(
        account_id=account_id.strip() or None,
        exclude_modes=("REPLAY",),
        limit=2000,
    )
    tco_records = [
        r
        for r in (tco_summary.get("records") or [])
        if str(r.get("recorded_at", ""))[:10] == sess_str
    ]

    cn_list = list(contract_trades or [])
    if not cn_list and not tco_records:
        report = {
            "session_date": sess_str,
            "account_id": account_id,
            "verdict": "NO_LIVE_TRADES",
            "is_clean": False,
            "contract_note_trades": 0,
            "tco_logged_trades": 0,
            "slippage_diff_bps": 0.0,
            "charges_diff_inr": 0.0,
            "stage1_status": get_stage1_rollout_status(account_id=account_id),
        }
        return report

    cn_total_charges = 0.0
    cn_total_notional = 0.0
    cn_by_order: dict[str, list[dict[str, Any]]] = {}
    for raw in cn_list:
        sym = str(_extract_attr_or_key(raw, "symbol", "tradingsymbol", default="")).upper().strip()
        side = str(_extract_attr_or_key(raw, "side", "transaction_type", default="BUY")).upper()
        side_u = "BUY" if side in ("BUY", "B", "1") else "SELL"
        qty = abs(
            int(float(_extract_attr_or_key(raw, "quantity", "qty", "filled_quantity", default=0)))
        )
        px = float(
            _extract_attr_or_key(
                raw, "fill_price", "trade_price", "average_price", "price", default=0.0
            )
        )
        exch = str(_extract_attr_or_key(raw, "exchange", default="NSE")).upper().strip()
        seg = str(_extract_attr_or_key(raw, "segment", default="OPTIONS")).upper().strip()
        seg_norm = {
            "EQ": "EQUITY_INTRADAY",
            "EQUITY": "EQUITY_INTRADAY",
            "OPT": "OPTIONS",
            "FNO_OPTIONS": "OPTIONS",
            "FUT": "FUTURES",
        }.get(seg, seg)
        if not sym or qty <= 0 or px <= 0:
            continue

        exp_brok = _extract_attr_or_key(raw, "brokerage_inr", "brokerage", default=None)
        exp_stat = _extract_attr_or_key(
            raw, "statutory_charges_inr", "taxes", "charges", default=None
        )
        if exp_brok is not None and exp_stat is not None:
            trade_chg = float(exp_brok) + float(exp_stat)
        else:
            chg = calculate_transaction_charges(
                price=px,
                quantity=qty,
                segment=seg_norm,  # type: ignore[arg-type]
                side=side_u,  # type: ignore[arg-type]
                exchange=exch,
                broker=broker,
                broker_plan=broker_plan,
                trade_date=sess_d,
            )
            trade_chg = float(chg.total_charges)

        cn_total_charges += trade_chg
        cn_total_notional += px * qty
        oid = str(_extract_attr_or_key(raw, "order_id", "broker_order_id", default=sym))
        cn_by_order.setdefault(oid, []).append(
            {"symbol": sym, "side": side_u, "quantity": qty, "price": px}
        )

    tco_total_charges = sum(
        float(r.get("brokerage_inr") or 0.0) + float(r.get("statutory_charges_inr") or 0.0)
        for r in tco_records
    )

    # Compare contract-note VWAP fill against TCO fill_price by matching order_id (or symbol fallback)
    slip_diffs: list[float] = []
    tco_by_oid = {str(r.get("order_id") or ""): r for r in tco_records}
    for oid, legs in cn_by_order.items():
        tot_q = sum(l["quantity"] for l in legs)
        cn_vwap = sum(l["price"] * l["quantity"] for l in legs) / max(1, tot_q)
        match = tco_by_oid.get(oid)
        if match is None:
            sym_target = legs[0]["symbol"]
            match = next(
                (r for r in tco_records if str(r.get("symbol", "")).upper() == sym_target), None
            )
        if match is not None and float(match.get("arrival_price") or 0.0) > 0:
            arr_px = float(match["arrival_price"])
            tco_fill = float(match["fill_price"])
            slip_diffs.append((abs(cn_vwap - tco_fill) / arr_px) * 10_000.0)

    max_diff_bps = round(max(slip_diffs) if slip_diffs else 0.0, 2)
    charges_diff = round(abs(cn_total_charges - tco_total_charges), 2)
    count_match = len(cn_list) == len(tco_records) and len(cn_list) > 0

    is_clean = bool(
        count_match
        and max_diff_bps <= float(max_slippage_diff_bps)
        and charges_diff <= float(max_charges_diff_inr)
    )
    verdict = "CLEAN" if is_clean else "MISMATCH"

    stage1_status: dict[str, Any]
    if persist:
        stage1_status = record_stage1_live_session(
            session_date=sess_str,
            account_id=account_id,
            sleeve_id=sleeve_id,
            max_lots_used=1,
            slippage_diff_bps=max_diff_bps,
            charges_diff_inr=charges_diff,
            contract_note_trades=len(cn_list),
            tco_logged_trades=len(tco_records),
            is_clean=is_clean,
            verdict=verdict,
            details={
                "cn_total_charges": round(cn_total_charges, 2),
                "tco_total_charges": round(tco_total_charges, 2),
            },
        )
        out_dir = app_data_path("postmortem")
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / f"contract_note_recon_{sess_str.replace('-', '')}.json"
        out_file.write_text(
            json.dumps(
                {
                    "session_date": sess_str,
                    "verdict": verdict,
                    "is_clean": is_clean,
                    "contract_note_trades": len(cn_list),
                    "tco_logged_trades": len(tco_records),
                    "slippage_diff_bps": max_diff_bps,
                    "charges_diff_inr": charges_diff,
                    "cn_total_charges": round(cn_total_charges, 2),
                    "tco_total_charges": round(tco_total_charges, 2),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    else:
        stage1_status = get_stage1_rollout_status(account_id=account_id)

    return {
        "session_date": sess_str,
        "account_id": account_id,
        "verdict": verdict,
        "is_clean": is_clean,
        "contract_note_trades": len(cn_list),
        "tco_logged_trades": len(tco_records),
        "slippage_diff_bps": max_diff_bps,
        "charges_diff_inr": charges_diff,
        "cn_total_charges": round(cn_total_charges, 2),
        "tco_total_charges": round(tco_total_charges, 2),
        "stage1_status": stage1_status,
    }
