"""Shared high-throughput orjson-backed FastJSONResponse (SSOT for FastAPI routers)."""

from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse

try:
    import orjson as _orjson_mod

    class FastJSONResponse(JSONResponse):
        """High-throughput ORJSON response avoiding stdlib json.dumps overhead.

        Inherits from fastapi.responses.JSONResponse so FastAPI emits typed
        OpenAPI response_model schemas instead of falling back to string.
        """

        media_type = "application/json"

        def render(self, content: Any) -> bytes:
            return _orjson_mod.dumps(content, default=str)
except ImportError:
    FastJSONResponse = JSONResponse  # type: ignore[misc,assignment]

__all__ = ["FastJSONResponse"]
