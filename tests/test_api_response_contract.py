"""Tests for non-breaking API standardization contract (web/response_contract.py)."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.response_contract import (
    API_SCHEMA_VERSION,
    ApiContractHeadersMiddleware,
    iso_ist_now,
    normalize_api_status,
    standard_response,
    to_iso_ist,
)


def test_normalize_api_status_canonical_mapping():
    assert normalize_api_status("ok") == "OK"
    assert normalize_api_status("OK") == "OK"
    assert normalize_api_status("success") == "OK"
    assert normalize_api_status("healthy") == "HEALTHY"
    assert normalize_api_status("degraded") == "DEGRADED"
    assert normalize_api_status("unsupported_exchange") == "UNSUPPORTED_EXCHANGE"
    assert normalize_api_status("complete") == "COMPLETE"
    assert normalize_api_status("") == "UNAVAILABLE"
    assert normalize_api_status(None) == "UNAVAILABLE"


def test_to_iso_ist_normalizes_all_formats_honestly():
    now_str = iso_ist_now()
    assert now_str.endswith("+05:30")

    # UTC ISO -> +05:30
    assert to_iso_ist("2026-12-21T08:00:00Z") == "2026-12-21T13:30:00+05:30"
    assert to_iso_ist("2026-12-21T08:00:00+00:00") == "2026-12-21T13:30:00+05:30"
    # Display prose IST -> ISO-8601 IST
    assert to_iso_ist("21 Dec 2026, 13:44:04 IST") == "2026-12-21T13:44:04+05:30"
    # Epoch seconds and ms
    dt_utc = datetime(2026, 12, 21, 8, 0, 0, tzinfo=timezone.utc)
    assert to_iso_ist(dt_utc.timestamp()) == "2026-12-21T13:30:00+05:30"
    assert to_iso_ist(dt_utc.timestamp() * 1000.0) == "2026-12-21T13:30:00+05:30"
    # Invalid/empty -> None (no fabrication)
    assert to_iso_ist(None) is None
    assert to_iso_ist("") is None
    assert to_iso_ist("not-a-timestamp") is None
    assert to_iso_ist(0) is None


def test_standard_response_preserves_legacy_status_and_adds_canonical():
    out = standard_response({"x": 1}, status="ok", provenance="LIVE_CHAIN")
    assert out["status"] == "ok"
    assert out["canonical_status"] == "OK"
    assert out["schema_version"] == API_SCHEMA_VERSION
    assert out["as_of"].endswith("+05:30")
    assert out["provenance"] == "LIVE_CHAIN"
    assert out["data"] == {"x": 1}


def test_middleware_adds_contract_headers_without_mutating_body(monkeypatch):
    monkeypatch.setenv("TRADING_MODE", "PAPER")
    app = FastAPI()
    app.add_middleware(ApiContractHeadersMiddleware)

    @app.get("/api/sample")
    async def _sample():
        return {"status": "ok", "value": 42}

    @app.get("/static/asset")
    async def _static():
        return {"raw": True}

    client = TestClient(app)
    r = client.get("/api/sample")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "value": 42}
    assert r.headers["X-Chanakya-Schema-Version"] == API_SCHEMA_VERSION
    assert r.headers["X-Chanakya-As-Of"].endswith("+05:30")
    assert r.headers["X-Chanakya-Mode"] == "PAPER"

    r_static = client.get("/static/asset")
    assert "X-Chanakya-Schema-Version" not in r_static.headers


def test_bedrock_openapi_response_models_and_route_parity():
    from pathlib import Path
    from unittest.mock import AsyncMock, patch
    from web.api import app

    schema = app.openapi()
    paths = schema["paths"]
    typed_ops = 0
    for _p, methods in paths.items():
        for _m, meta in methods.items():
            s200 = (
                (meta.get("responses", {}).get("200", {}) or {})
                .get("content", {})
                .get("application/json", {})
                .get("schema", {})
            )
            if s200 and (s200.get("$ref") or s200.get("properties") or s200.get("items")):
                typed_ops += 1
    assert typed_ops >= 10, f"Expected >=10 typed OpenAPI response models, got {typed_ops}"

    for route in (
        "/health",
        "/api/health",
        "/health/live",
        "/health/ready",
        "/api/mode",
        "/api/reconciliation",
        "/api/system/status",
        "/api/system/health-summary",
        "/api/system/foundation-integrity",
        "/api/foundation/integrity",
    ):
        assert route in paths, f"Missing canonical route: {route}"

    client = TestClient(app)
    r1 = client.get("/health")
    r2 = client.get("/api/health")
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["status"] == r2.json()["status"]

    mock_report = {
        "status": "OK",
        "verdict": "HEALTHY",
        "as_of_ist": iso_ist_now(),
        "timestamp": iso_ist_now(),
        "data_root": "C:/tmp",
        "checks_ok": 8,
        "checks_total": 8,
        "issue_counts": {"P0": 0, "P1": 0, "P2": 0},
        "issues": [],
        "checks": {},
    }
    with patch(
        "web.services.health_summary_service.get_cached_foundation_integrity",
        new=AsyncMock(return_value=mock_report),
    ) as mock_fn:
        rf1 = client.get("/api/foundation/integrity?force=true")
        rf2 = client.get("/api/system/foundation-integrity?refresh=1")
        assert rf1.status_code == 200 and rf2.status_code == 200
        assert rf1.json() == rf2.json()
        assert mock_fn.await_count == 2

    assert "ui_mode_map" not in Path("web/services/health_summary_service.py").read_text(
        encoding="utf-8"
    )
    assert "_UI_MODE_MAP" not in Path("web/routers/system_health_router.py").read_text(
        encoding="utf-8"
    )


def test_canonical_error_envelope_for_http_and_validation_and_helpers():
    from fastapi import HTTPException
    from web.api import app
    from web.error_handlers import build_error_payload, register_error_handlers

    built = build_error_payload(
        error_code="BAD_REQUEST",
        message="Invalid symbol",
        correlation_id="req-test-1",
        incident_id="INC-1",
    )
    assert built["status"] == "error"
    assert built["canonical_status"] == "ERROR"
    assert built["error_code"] == "BAD_REQUEST"
    assert built["detail"] == "Invalid symbol"
    assert built["correlation_id"] == "req-test-1"
    assert built["incident_id"] == "INC-1"
    assert built["as_of"].endswith("+05:30")
    assert built["schema_version"] == API_SCHEMA_VERSION

    mini = FastAPI()
    register_error_handlers(mini)

    @mini.get("/boom/{item_id}")
    async def _boom(item_id: int):
        raise HTTPException(status_code=404, detail=f"Item {item_id} missing")

    mc = TestClient(mini)
    r404 = mc.get("/boom/7")
    assert r404.status_code == 404
    b404 = r404.json()
    assert b404["status"] == "error" and b404["canonical_status"] == "ERROR"
    assert b404["error_code"] == "NOT_FOUND"
    assert b404["detail"] == "Item 7 missing"
    assert b404["as_of"].endswith("+05:30")

    r422 = mc.get("/boom/not-an-int")
    assert r422.status_code == 422
    b422 = r422.json()
    assert b422["error_code"] == "VALIDATION_ERROR"
    assert isinstance(b422["detail"], list) and len(b422["detail"]) >= 1
    assert "item_id" in b422["message"]

    # Live app mutating endpoints enforce typed request models & canonical envelopes
    client = TestClient(app)
    rm = client.post("/api/mode", json={})
    assert rm.status_code == 422
    bm = rm.json()
    assert bm["status"] == "error" and bm["error_code"] == "VALIDATION_ERROR"
    assert isinstance(bm["detail"], list)

    rd = client.post("/api/discovery-policy", json={"profile": "INVALID_PROFILE"})
    assert rd.status_code == 400
    bd = rd.json()
    assert bd["status"] == "error" and bd["error_code"] == "BAD_REQUEST"
    assert "detail" in bd and bd["schema_version"] == API_SCHEMA_VERSION


def test_deprecated_snake_case_aliases_emit_rfc8594_headers_and_zero_dup_op_ids():
    from collections import defaultdict
    from web.api import app
    from web.response_contract import DEPRECATED_PATH_SUCCESSORS

    paths = app.openapi()["paths"]
    op_ids: dict[str, list[str]] = defaultdict(list)
    for path, methods in paths.items():
        for method, meta in methods.items():
            if isinstance(meta, dict) and meta.get("operationId"):
                op_ids[meta["operationId"]].append(f"{method.upper()} {path}")
    dups = {k: v for k, v in op_ids.items() if len(v) > 1}
    assert not dups, f"Duplicate OpenAPI operationIds detected: {dups}"

    for legacy, successor in DEPRECATED_PATH_SUCCESSORS.items():
        assert legacy in paths, f"Missing legacy alias {legacy}"
        assert successor in paths, f"Missing canonical successor {successor}"
        for method, meta in paths[legacy].items():
            if isinstance(meta, dict):
                assert meta.get("deprecated") is True, (
                    f"{method.upper()} {legacy} must be deprecated"
                )
        for method, meta in paths[successor].items():
            if isinstance(meta, dict):
                assert not meta.get("deprecated"), (
                    f"{method.upper()} {successor} must not be deprecated"
                )

    client = TestClient(app)
    r_leg = client.get("/api/correlation_ids?limit=2")
    assert r_leg.status_code == 200
    assert r_leg.headers.get("Deprecation") == "true"
    assert r_leg.headers.get("Link") == '</api/correlation-ids>; rel="successor-version"'
    assert r_leg.headers.get("X-Chanakya-Schema-Version") == API_SCHEMA_VERSION


def test_mcp_and_openclaw_bridge_contract_parity():
    from pathlib import Path
    from web.mcp import MCPServer
    from web.openclaw import MANIFEST

    mcp_src = Path("web/mcp.py").read_text(encoding="utf-8")
    assert "CANONICAL_MODE_MAP" in mcp_src
    assert "ui_map = {" not in mcp_src

    server = MCPServer()
    mcp_tools = server.get_tools_list()
    assert len(mcp_tools) >= 10
    seen_mcp: set[str] = set()
    mcp_by_name: dict[str, dict] = {}
    for tool in mcp_tools:
        name = tool["name"]
        assert name and name not in seen_mcp, f"Duplicate or blank MCP tool name: {name!r}"
        seen_mcp.add(name)
        mcp_by_name[name] = tool
        assert tool.get("description", "").strip(), f"MCP tool {name} missing description"
        schema = tool.get("inputSchema")
        assert isinstance(schema, dict) and schema.get("type") == "object"
        ann = tool.get("annotations") or {}
        assert ann.get("readOnlyHint") is True
        assert ann.get("destructiveHint") is False
        assert ann.get("idempotentHint") is True

    skills = MANIFEST.get("skills") or []
    assert len(skills) >= 20
    seen_oc: set[str] = set()
    for skill in skills:
        sname = skill["name"]
        assert sname and sname not in seen_oc, f"Duplicate OpenClaw skill name: {sname!r}"
        seen_oc.add(sname)
        assert skill.get("path", "").startswith("/skills/")
        assert skill.get("description", "").strip()
        isc = skill.get("input_schema")
        assert isinstance(isc, dict) and isc.get("type") == "object"
        if sname in mcp_by_name:
            assert mcp_by_name[sname]["inputSchema"].get("type") == "object"


def test_generated_openapi_typescript_types_in_sync():
    from pathlib import Path
    from scripts.generate_api_types import DEFAULT_OUT, render_openapi_typescript
    from web.api import app

    from web.schemas.common import StandardApiEnvelope, StandardErrorResponse

    assert Path(DEFAULT_OUT).exists(), f"Missing generated TypeScript contract file: {DEFAULT_OUT}"
    spec = app.openapi()
    comp_schemas = spec.setdefault("components", {}).setdefault("schemas", {})
    for model in (StandardApiEnvelope, StandardErrorResponse):
        comp_schemas.setdefault(model.__name__, model.model_json_schema())
    expected = render_openapi_typescript(spec, schema_version=API_SCHEMA_VERSION)
    actual = Path(DEFAULT_OUT).read_text(encoding="utf-8").replace("\r\n", "\n")
    assert actual == expected, (
        "macos-app/src/renderer/src/types/openapi.generated.ts drifted from app.openapi(). "
        "Re-run: .venv\\Scripts\\python.exe scripts/generate_api_types.py"
    )
    assert int(actual.split("OPENAPI_TYPED_OPS_COUNT = ")[1].split(" ")[0]) >= 115
