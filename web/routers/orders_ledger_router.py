"""Read-only REST endpoints for inspecting and exporting local SQLite orders.db ledger."""

from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, Query
from fastapi.responses import Response
from web.fast_json import FastJSONResponse as JSONResponse
from web.schemas import OrdersLedgerResponse, OrdersLedgerSummaryResponse

from web.services.orders_ledger_service import (
    MAX_EXPORT_ROWS,
    MAX_PAGE_LIMIT,
    export_orders_ledger_csv,
    get_orders_ledger_summary,
    query_orders_ledger,
)

router = APIRouter(tags=["Orders & Reconciliation"])


@router.get("/api/orders", response_model=OrdersLedgerResponse)
async def api_list_orders(
    status: Optional[str] = Query(default=None, description="Comma-separated statuses or ALL"),
    symbol: Optional[str] = Query(default=None, max_length=64),
    mode: Optional[str] = Query(default=None, max_length=32),
    search: Optional[str] = Query(default=None, max_length=128),
    limit: int = Query(default=100, ge=1, le=MAX_PAGE_LIMIT),
    offset: int = Query(default=0, ge=0),
    format: str = Query(default="json", pattern="^(json|csv)$"),
):
    """Read-only paginated orders.db ledger query (mode=ro, WAL-safe, <= 500/page) or CSV export."""
    if format == "csv":
        csv_text, row_count, truncated = await asyncio.to_thread(
            export_orders_ledger_csv,
            status=status,
            symbol=symbol,
            mode=mode,
            search=search,
            max_rows=MAX_EXPORT_ROWS,
        )
        return Response(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="chanakya_orders_ledger.csv"',
                "X-Export-Row-Count": str(row_count),
                "X-Export-Truncated": "true" if truncated else "false",
                "X-Export-Row-Cap": str(MAX_EXPORT_ROWS),
            },
        )

    payload = await asyncio.to_thread(
        query_orders_ledger,
        status=status,
        symbol=symbol,
        mode=mode,
        search=search,
        limit=limit,
        offset=offset,
    )
    return JSONResponse(payload)


@router.get("/api/orders/summary", response_model=OrdersLedgerSummaryResponse)
async def api_orders_summary():
    """Lightweight read-only order status counts for status strip and execution drawer badges."""
    payload = await asyncio.to_thread(get_orders_ledger_summary)
    return JSONResponse(payload)


@router.get("/api/orders/export")
async def api_export_orders_csv(
    status: Optional[str] = Query(default=None),
    symbol: Optional[str] = Query(default=None, max_length=64),
    mode: Optional[str] = Query(default=None, max_length=32),
    search: Optional[str] = Query(default=None, max_length=128),
    max_rows: int = Query(default=MAX_EXPORT_ROWS, ge=1, le=MAX_EXPORT_ROWS),
):
    """Download filtered orders.db ledger rows as formula-safe CSV (hard-capped at 5,000 rows)."""
    csv_text, row_count, truncated = await asyncio.to_thread(
        export_orders_ledger_csv,
        status=status,
        symbol=symbol,
        mode=mode,
        search=search,
        max_rows=max_rows,
    )
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="chanakya_orders_ledger.csv"',
            "X-Export-Row-Count": str(row_count),
            "X-Export-Truncated": "true" if truncated else "false",
            "X-Export-Row-Cap": str(MAX_EXPORT_ROWS),
        },
    )
