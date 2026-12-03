"""
tests/test_system_invariants_guard.py
─────────────────────────────────────
Automated CI architectural & safety invariant guard for ChanakyaTrade.

Enforces Rule 51 (AGENTS.md) and .agents/rules/institutional-standards.md §17:
  1. Zero bare `except: pass` blocks in protected/hardened modules.
  2. Zero duplicate local `timezone(timedelta(...))` `IST` definitions across core
     packages, and zero local `IST = ...` redefinitions in protected modules.
  3. Zero hardcoded `Path.home() / ".trading_platform"` storage path construction.
  4. Zero hardcoded fallback VIX literals (`13.5` / `14.5`) or `* 1.15` synthetic
     fair-value multipliers in core regime/valuation modules.
  5. 100% OpenClaw manifest-to-FastAPI OpenAPI route parity (and unique names/paths).
  6. 100% MCP read-only execution boundary (-32003 on mutating/non-read-only tools)
     and valid operational resource/prompt registries.
  7. Governance instruction alignment (AGENTS.md + .agents/rules/* keep fail-closed
     preview_hash / LIVE_EXECUTION_QUALIFIED / No-FOMO / watchdog contracts intact).
"""

from __future__ import annotations

import ast
from pathlib import Path

from fastapi.testclient import TestClient

from web.api import app
from web.mcp import MCPServer, PROMPTS_REGISTRY, RESOURCES_REGISTRY
from web.openclaw import MANIFEST

REPO_ROOT = Path(__file__).resolve().parent.parent

CORE_DIRS: tuple[str, ...] = ("engine", "market", "analysis", "web")
STORAGE_SCAN_DIRS: tuple[str, ...] = ("engine", "market", "analysis", "web", "brokers")

# Hardened/new modules governed with zero tolerance for bare `except: pass`
# or duplicated `IST` clock definitions.
PROTECTED_MODULES: tuple[str, ...] = (
    "engine/fno_edge_synthesis.py",
    "engine/event_risk_shield.py",
    "engine/feature_bus.py",
    "engine/skill_loader.py",
    "engine/operational_readiness.py",
    "engine/data_sync_scheduler.py",
    "engine/security_360.py",
    "market/feed_watchdog.py",
    "market/fno_ban.py",
    "market/events.py",
    "market/fyers_ws_arbiter.py",
    "market/fyers_rate_gate.py",
    "market/fyers_circuit_breaker.py",
    "market/oc_manager.py",
    "market/ws_subscription_manager.py",
    "web/mcp.py",
    "web/skills.py",
    "web/routers/market_data.py",
    "brokers/fyers.py",
)


def _iter_py_files(dirs: tuple[str, ...]) -> list[Path]:
    files: list[Path] = []
    for dirname in dirs:
        base = REPO_ROOT / dirname
        if base.exists():
            files.extend(sorted(base.rglob("*.py")))
    return files


def _is_bare_pass_handler(node: ast.ExceptHandler) -> bool:
    return len(node.body) == 1 and isinstance(node.body[0], ast.Pass)


def test_protected_modules_have_no_bare_except_pass() -> None:
    """Every protected/hardened module must log or degrade explicitly on exceptions."""
    violations: list[str] = []
    for rel in PROTECTED_MODULES:
        path = REPO_ROOT / rel
        assert path.exists(), f"Protected module missing: {rel}"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and _is_bare_pass_handler(node):
                violations.append(f"{rel}:{node.lineno}")
    assert not violations, f"Found bare `except: pass` in protected modules: {violations}"


def test_no_duplicate_ist_definitions() -> None:
    """Reject local `IST = timezone(...)` everywhere and any `IST =` in protected modules."""
    offset_violations: list[str] = []
    for path in _iter_py_files(CORE_DIRS):
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "IST" for t in node.targets
            ):
                call_src = ast.get_source_segment(src, node.value) or ""
                if "timezone(" in call_src:
                    offset_violations.append(
                        f"{path.relative_to(REPO_ROOT)}:{node.lineno} -> {call_src}"
                    )
    assert not offset_violations, (
        f"Local `IST = timezone(...)` forbidden (import from config.constants): {offset_violations}"
    )

    protected_redefs: list[str] = []
    for rel in PROTECTED_MODULES:
        path = REPO_ROOT / rel
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "IST" for t in node.targets
            ):
                protected_redefs.append(f"{rel}:{node.lineno}")
    assert not protected_redefs, (
        f"Protected modules must import IST from config.constants: {protected_redefs}"
    )


def test_no_hardcoded_home_trading_platform_paths() -> None:
    """Reject direct `Path.home() / '.trading_platform'` builders outside legacy self-check."""
    allowed = {"engine/telemetry.py"}
    violations: list[str] = []
    for path in _iter_py_files(STORAGE_SCAN_DIRS):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel in allowed:
            continue
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if ".trading_platform" in line and "Path.home" in line:
                violations.append(f"{rel}:{lineno}: {line.strip()}")
    assert not violations, (
        f"Use config.paths.app_data_path() instead of hardcoded Path.home(): {violations}"
    )


def test_no_hardcoded_vix_or_synthetic_fair_value() -> None:
    """Ensure core regime/edge/valuation modules never hardcode synthetic defaults."""
    sec_360 = (REPO_ROOT / "engine" / "security_360.py").read_text(encoding="utf-8")
    assert "* 1.15" not in sec_360, "Synthetic `price * 1.15` fair-value forbidden in security_360"

    vix_targets = ("vix", "india_vix", "vix_val", "default_vix", "fallback_vix")
    banned_vix_literals = {13.5, 14.5}
    for rel in (
        "analysis/regime_governor.py",
        "engine/market_dynamics_governor.py",
        "engine/fno_edge_synthesis.py",
    ):
        path = REPO_ROOT / rel
        if not path.exists():
            continue
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id in vix_targets for t in node.targets
            ):
                for sub in ast.walk(node.value):
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, (int, float)):
                        assert float(sub.value) not in banned_vix_literals, (
                            f"Synthetic VIX literal {sub.value} assigned at {rel}:{node.lineno}"
                        )
            elif isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
                seg = ast.get_source_segment(src, node.values[0]) or ""
                if "vix" in seg.lower():
                    for val in node.values[1:]:
                        if isinstance(val, ast.Constant) and isinstance(val.value, (int, float)):
                            assert float(val.value) not in banned_vix_literals, (
                                f"Synthetic VIX `or` fallback {val.value} at {rel}:{node.lineno}"
                            )


def test_openclaw_manifest_matches_fastapi_openapi_routes() -> None:
    """Every OpenClaw skill route must exist in FastAPI OpenAPI paths without duplicates."""
    skills = MANIFEST.get("skills", [])
    assert len(skills) >= 60, f"Unexpectedly small OpenClaw skill manifest: {len(skills)}"

    names = [s.get("name") for s in skills]
    paths = [s.get("path") for s in skills]
    assert len(names) == len(set(names)), "Duplicate skill names found in web.openclaw.MANIFEST"
    assert len(paths) == len(set(paths)), "Duplicate skill paths found in web.openclaw.MANIFEST"

    openapi_paths = set(app.openapi().get("paths", {}).keys())
    missing = [p for p in paths if p not in openapi_paths]
    assert not missing, f"OpenClaw manifest paths missing from FastAPI OpenAPI: {missing}"


def test_mcp_read_only_boundary_and_resources_registry() -> None:
    """MCPServer must block non-read-only tools (-32003) and expose valid resources/prompts."""
    server = MCPServer()

    # Check resource metadata integrity
    assert len(RESOURCES_REGISTRY) >= 8
    for res in RESOURCES_REGISTRY:
        assert res["uri"].startswith("chanakya://")
        assert res["name"] and res["description"]
        assert res["mimeType"] == "application/json"

    # Check edge-focused MCP prompts remain registered
    assert "fno_edge_confluence_brief" in PROMPTS_REGISTRY
    assert "index_options_regime_audit" in PROMPTS_REGISTRY

    # Verify HTTP JSON-RPC resources/list & prompts/list work cleanly
    client = TestClient(app)
    resp = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 10, "method": "resources/list"})
    assert resp.status_code == 200
    uris = {r["uri"] for r in resp.json()["result"]["resources"]}
    assert "chanakya://market/event-shield" in uris
    assert "chanakya://market/feed-watchdog" in uris

    # Every tool flagged mutating/destructive or non-auto permission must fail with -32003
    non_readonly_tools = [
        name
        for name, meta in server.registry._tools.items()
        if (
            not meta.get("is_read_only", False)
            or meta.get("is_destructive", False)
            or meta.get("permission", "auto") != "auto"
        )
    ]
    assert non_readonly_tools, "Expected at least one non-read-only tool in ToolRegistry to test"
    denied_resp = server.handle_jsonrpc(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": non_readonly_tools[0], "arguments": {}},
        }
    )
    assert denied_resp is not None
    assert denied_resp["error"]["code"] == -32003


def test_governance_docs_stay_aligned_with_safety_contracts() -> None:
    """Keep AGENTS.md and .agents/rules aligned against stale autoSubmit / FOMO drift."""
    agents_md = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    inst_md = (REPO_ROOT / ".agents" / "rules" / "institutional-standards.md").read_text(
        encoding="utf-8"
    )
    broker_md = (
        REPO_ROOT / ".agents" / "rules" / "broker-realities-and-hardware-invariants.md"
    ).read_text(encoding="utf-8")

    assert "LIVE_EXECUTION_QUALIFIED=1" in agents_md
    assert "no_chase_boundary" in agents_md
    assert "CAS_FROZEN" in agents_md
    assert "autoSubmit: true" not in agents_md

    assert "autoSubmit: true" not in inst_md
    assert "immediately dispatch orders" not in inst_md
    assert "preview_hash" in inst_md
    assert "LIVE_EXECUTION_QUALIFIED=1" in inst_md

    assert "MAX_FYERS_WS_CONNECTIONS" in broker_md
    assert "market/feed_watchdog.py" in broker_md
    assert "FyersAPI.get_smart_orders()" in broker_md


def test_tests_never_use_naive_datetime_now_with_ist_label() -> None:
    """Prevent Linux UTC runners from producing 5.5h-stale 'IST' timestamps in tests."""
    violations: list[str] = []
    tests_dir = REPO_ROOT / "tests"
    for tf in sorted(tests_dir.glob("test_*.py")):
        src = tf.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(tf))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "strftime"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and "IST" in node.args[0].value
            ):
                recv = node.func.value
                if (
                    isinstance(recv, ast.Call)
                    and isinstance(recv.func, ast.Attribute)
                    and recv.func.attr == "now"
                    and isinstance(recv.func.value, ast.Name)
                    and recv.func.value.id == "datetime"
                    and not recv.args
                    and not recv.keywords
                ):
                    violations.append(f"{tf.relative_to(REPO_ROOT)}:{node.lineno}")
    assert not violations, (
        "Naive `datetime.now().strftime('... IST')` breaks on UTC CI runners "
        f"(use `datetime.now(IST)`): {violations}"
    )


def test_optional_broker_sdk_imports_are_guarded_in_tests() -> None:
    """Optional SDKs (`fyers_apiv3`, `websocket`, etc.) must be guarded for CI .[dev] runs."""
    optional_sdks = frozenset({"fyers_apiv3", "websocket", "kiteconnect", "py_vollib"})
    violations: list[str] = []

    class _ImportGuardVisitor(ast.NodeVisitor):
        def __init__(self, rel_path: str) -> None:
            self.rel_path = rel_path
            self.guard_depth = 0
            self.fn_has_skip = False

        def visit_Try(self, node: ast.Try) -> None:
            self.guard_depth += 1
            self.generic_visit(node)
            self.guard_depth -= 1

        def visit_If(self, node: ast.If) -> None:
            self.guard_depth += 1
            self.generic_visit(node)
            self.guard_depth -= 1

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            prev = self.fn_has_skip
            src_seg = ast.unparse(node)
            self.fn_has_skip = "importorskip" in src_seg or "find_spec" in src_seg
            self.generic_visit(node)
            self.fn_has_skip = prev

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            prev = self.fn_has_skip
            src_seg = ast.unparse(node)
            self.fn_has_skip = "importorskip" in src_seg or "find_spec" in src_seg
            self.generic_visit(node)
            self.fn_has_skip = prev

        def visit_Import(self, node: ast.Import) -> None:
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in optional_sdks and self.guard_depth == 0 and not self.fn_has_skip:
                    violations.append(f"{self.rel_path}:{node.lineno}: import {alias.name}")

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            root = (node.module or "").split(".")[0]
            if root in optional_sdks and self.guard_depth == 0 and not self.fn_has_skip:
                violations.append(f"{self.rel_path}:{node.lineno}: from {node.module}")

    for tf in sorted((REPO_ROOT / "tests").glob("test_*.py")):
        src = tf.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(tf))
        _ImportGuardVisitor(tf.relative_to(REPO_ROOT).as_posix()).visit(tree)

    assert not violations, (
        "Unguarded optional SDK imports in tests fail in `pip install -e .[dev]` CI "
        f"(use `pytest.importorskip` or `find_spec`): {violations}"
    )
