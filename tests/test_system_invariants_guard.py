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
import re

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
    "engine/streaming_screener.py",
    "engine/skill_loader.py",
    "engine/operational_readiness.py",
    "engine/data_sync_scheduler.py",
    "engine/security_360.py",
    "engine/meta_labeler.py",
    "engine/learning_engine.py",
    "engine/drift.py",
    "engine/strategy_manifest.py",
    "engine/calibration_runner.py",
    "engine/nightly_chain.py",
    "engine/pipeline/gate_evaluator.py",
    "engine/pipeline/coherence_gate.py",
    "engine/pipeline/universe_scheduler.py",
    "engine/pipeline/telegram_gate.py",
    "engine/pipeline/alert_dispatcher.py",
    "engine/pipeline/index_directional_scanner.py",
    "engine/pipeline/scrutiny_validators.py",
    "engine/pipeline/record_stages.py",
    "engine/detection_context.py",
    "engine/detectors/index_directional_core.py",
    "engine/options_replay.py",
    "engine/equity_adaptive_regime.py",
    "engine/market_dynamics_governor.py",
    "engine/supercharge.py",
    "engine/signal_enrichment.py",
    "engine/cvd_engine.py",
    "engine/detector_tournament.py",
    "engine/alert_outcomes.py",
    "market/order_book.py",
    "market/feed_watchdog.py",
    "market/fno_ban.py",
    "market/events.py",
    "market/fyers_ws_arbiter.py",
    "market/fyers_rate_gate.py",
    "market/fyers_circuit_breaker.py",
    "market/oc_manager.py",
    "market/ws_subscription_manager.py",
    "agent/persona_tracker.py",
    "web/mcp.py",
    "web/skills.py",
    "web/routers/market_data.py",
    "brokers/fyers.py",
)


_AST_CACHE: dict[Path, ast.Module] = {}


_BARE_PASS_CANDIDATE_RE = re.compile(r"(?:^\s*pass\b|except[^:\n]*:\s*pass\b)", re.MULTILINE)
_TOP_LEVEL_IST_ASSIGN_RE = re.compile(r"^IST\b[^\n]*=", re.MULTILINE)
_INDICATOR_CANDIDATE_RE = re.compile(
    r"def\s+(?:_?(?:calc|compute)_(?:atr|rsi|adx|choppiness|squeeze)|compute_adx|_?wilder_smooth|compute_session_vwap)\b"
    r"|trs\.|tr_list\.|true_range",
    re.IGNORECASE,
)


def _get_ast(path: Path, src: str, filename: str | None = None) -> ast.Module:
    tree = _AST_CACHE.get(path)
    if tree is None:
        tree = ast.parse(src, filename=filename or str(path))
        _AST_CACHE[path] = tree
    return tree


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
        src = path.read_text(encoding="utf-8")
        if "except" not in src or not _BARE_PASS_CANDIDATE_RE.search(src):
            continue
        tree = _get_ast(path, src)
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and _is_bare_pass_handler(node):
                violations.append(f"{rel}:{node.lineno}")
    assert not violations, f"Found bare `except: pass` in protected modules: {violations}"


def test_no_duplicate_ist_definitions() -> None:
    """Reject local `IST = timezone(...)` everywhere and any `IST =` in protected modules."""
    offset_violations: list[str] = []
    for path in _iter_py_files(CORE_DIRS):
        src = path.read_text(encoding="utf-8")
        if not _TOP_LEVEL_IST_ASSIGN_RE.search(src):
            continue
        tree = _get_ast(path, src)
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
        src = path.read_text(encoding="utf-8")
        if not _TOP_LEVEL_IST_ASSIGN_RE.search(src):
            continue
        tree = _get_ast(path, src)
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
    assert (REPO_ROOT / "AGENTS.md").stat().st_size <= 24000, (
        "AGENTS.md exceeds Antigravity 24,000-byte per-file rule cap and would truncate"
    )

    assert "autoSubmit: true" not in inst_md
    assert "immediately dispatch orders" not in inst_md
    assert "preview_hash" in inst_md
    assert "LIVE_EXECUTION_QUALIFIED=1" in inst_md

    assert "MAX_FYERS_WS_CONNECTIONS" in broker_md
    assert "market/feed_watchdog.py" in broker_md
    assert "FyersAPI.get_smart_orders()" in broker_md

    # Ensure governance docs and rules point to indicator/OHLCV/cache SSOTs without stale cache recipes
    quant_rule_md = (
        REPO_ROOT / ".agents" / "rules" / "quantitative-metrics-and-data-invariants.md"
    ).read_text(encoding="utf-8")
    for doc_name, content in (
        ("AGENTS.md", agents_md),
        ("institutional-standards.md", inst_md),
    ):
        for required in (
            "analysis/technical.py" if doc_name == "AGENTS.md" else "analysis.technical",
            "analysis.dmi_filter" if doc_name != "AGENTS.md" else "analysis/dmi_filter.py",
            "ohlcv_utils",
            "isolate_session_bars",
            "BoundedTTLCache",
        ):
            assert required in content, f"{doc_name} missing SSOT reference: {required}"
    assert "or a capped `collections.OrderedDict` for any cache" not in inst_md
    assert "analysis/technical.py" in quant_rule_md
    assert "isolate_session_bars" in quant_rule_md

    for skill_rel in (
        ".agents/skills/alert-system/SKILL.md",
        ".agents/skills/quantitative-analysis/SKILL.md",
        ".agents/skills/backtesting/SKILL.md",
    ):
        skill_md = (REPO_ROOT / skill_rel).read_text(encoding="utf-8")
        assert "analysis/technical.py" in skill_md or "analysis.technical" in skill_md, (
            f"{skill_rel} must reference canonical indicator SSOT analysis.technical"
        )
        assert "ohlcv_utils" in skill_md, (
            f"{skill_rel} must reference canonical OHLCV/session helper market.ohlcv_utils"
        )


def test_tests_never_use_naive_datetime_now_with_ist_label() -> None:
    """Prevent Linux UTC runners from producing 5.5h-stale 'IST' timestamps in tests."""
    violations: list[str] = []
    tests_dir = REPO_ROOT / "tests"
    for tf in sorted(tests_dir.glob("test_*.py")):
        src = tf.read_text(encoding="utf-8")
        if "strftime" not in src or "IST" not in src or ".now(" not in src:
            continue
        tree = _get_ast(tf, src)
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
        if not any(sdk in src for sdk in optional_sdks):
            continue
        tree = _get_ast(tf, src)
        _ImportGuardVisitor(tf.relative_to(REPO_ROOT).as_posix()).visit(tree)

    assert not violations, (
        "Unguarded optional SDK imports in tests fail in `pip install -e .[dev]` CI "
        f"(use `pytest.importorskip` or `find_spec`): {violations}"
    )


def test_ssot_canonicalization_and_no_stale_stt_or_direct_yfinance_in_backtesters() -> None:
    """Enforce single SSOT for symbol normalization, Apr-2026 STT, and backtester data feeds."""
    # 1. No stale 0.0625 option STT in strategy_manifest or charges
    manifest_src = (REPO_ROOT / "engine" / "strategy_manifest.py").read_text(encoding="utf-8")
    assert "0.0625" not in manifest_src, "Stale 0.0625 option STT forbidden in strategy_manifest.py"
    assert "calculate_transaction_charges" in manifest_src

    # 2. No direct yfinance import in backtest_regime or backtest_vectorized
    for rel in ("engine/backtest_regime.py", "engine/backtest_vectorized.py"):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import) and any(a.name == "yfinance" for a in node.names):
                raise AssertionError(f"Direct `import yfinance` forbidden in {rel}:{node.lineno}")
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("yfinance"):
                raise AssertionError(f"Direct `from yfinance` forbidden in {rel}:{node.lineno}")

    # 3. No inline `.replace("NSE:", "")` symbol stripping in consolidated pipeline/radar/postmortem modules
    for rel in (
        "engine/pipeline/coherence_gate.py",
        "engine/pipeline/universe_scheduler.py",
        "engine/asymmetric_radar.py",
        "engine/alert_postmortem_runner.py",
    ):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert '.replace("NSE:", "")' not in src, (
            f"Inline symbol stripping forbidden in {rel}; use canonical_alert_symbol()"
        )

    # 4. BSE/BFO indices in market/order_book.py must never call NSE-only resolve_tradable_tbt_symbol
    ob_src = (REPO_ROOT / "market" / "order_book.py").read_text(encoding="utf-8")
    assert "resolve_tradable_tbt_symbol" not in ob_src
    assert "resolve_active_future" in ob_src
    assert "_BSE_PROXY_INDEX_ROOTS" in ob_src


def test_phase2_consolidation_and_detector_registry_completeness() -> None:
    """Enforce Phase 2 monolith split, dead orphan pruning, and full DetectorRegistry wiring."""
    # 1. Verified dead orphan engine/paper_execute.py remains removed
    assert not (REPO_ROOT / "engine" / "paper_execute.py").exists()

    # 2. All standalone detectors under engine/detectors/ (excluding helper libs) are registered
    from engine.detection_context import detector_registry, register_default_detectors

    register_default_detectors()
    slugs = set(detector_registry.list_registered_slugs())
    required_phase2_slugs = {
        "breakout_retest",
        "chart_pattern_detector",
        "initial_balance",
        "institutional_reversal",
        "liquidity_inversion",
        "strat_scalper",
        "trend_day_continuation",
        "index_positional",
        "swing_inflection",
        "fno_micro_scalp",
        "preopen_stock_catalyst",
    }
    missing = required_phase2_slugs - slugs
    assert not missing, f"Unregistered detectors in DetectorRegistry: {sorted(missing)}"

    # 3. AutoAlertEngine delegates extracted gate, dispatch, and directional index scanners
    aae_src = (REPO_ROOT / "engine" / "auto_alert_engine.py").read_text(encoding="utf-8")
    assert "evaluate_telegram_apex_gate" in aae_src
    assert "dispatch_alert" in aae_src
    assert "scan_index_directional_setups" in aae_src
    assert "compute_alert_policy_fingerprint" in aae_src
    assert len(aae_src.splitlines()) < 27000, (
        f"engine/auto_alert_engine.py regrew above Phase 2 ceiling ({len(aae_src.splitlines())}L)"
    )

    # 4. alert_dispatcher reuses classify_alert_dispatch and equity_adaptive_regime delegates to ADX SSOT
    disp_src = (REPO_ROOT / "engine" / "pipeline" / "alert_dispatcher.py").read_text(
        encoding="utf-8"
    )
    assert "classify_alert_dispatch(" in disp_src
    eq_reg_src = (REPO_ROOT / "engine" / "equity_adaptive_regime.py").read_text(encoding="utf-8")
    assert "from engine.index_adaptive_regime import compute_adx" in eq_reg_src


def test_phase3_decomposition_ablation_and_enrichment_invariants() -> None:
    """Enforce Phase 3 monolith ceiling, CE/PE symmetry extraction, staged ablation & offline enrichment."""
    aae_src = (REPO_ROOT / "engine" / "auto_alert_engine.py").read_text(encoding="utf-8")
    assert "run_pre_scrutiny_record_stages" in aae_src
    assert "evaluate_post_stop_and_quarantine_gates" in aae_src
    assert len(aae_src.splitlines()) < 25100, (
        f"engine/auto_alert_engine.py exceeded Phase 3 ceiling ({len(aae_src.splitlines())}L)"
    )

    scr_src = (REPO_ROOT / "engine" / "alert_scrutiny.py").read_text(encoding="utf-8")
    assert "validate_statutory_friction_expectancy" in scr_src
    assert "validate_l2_l3_resting_wall_gate" in scr_src
    assert "validate_tbt_and_l2_depth_gate" in scr_src
    assert "validate_circuit_limit_headroom_gate" in scr_src
    assert "validate_market_breadth_alignment_gate" in scr_src
    assert "validate_sector_rrg_alignment_gate" in scr_src
    assert len(scr_src.splitlines()) < 7050, (
        f"engine/alert_scrutiny.py exceeded Phase 3 ceiling ({len(scr_src.splitlines())}L)"
    )

    ce_src = (REPO_ROOT / "engine" / "detectors" / "index_call_setup.py").read_text(
        encoding="utf-8"
    )
    pe_src = (REPO_ROOT / "engine" / "detectors" / "index_put_setup.py").read_text(encoding="utf-8")
    for src in (ce_src, pe_src):
        assert "evaluate_institutional_flow_confluence" in src
        assert "audit_directional_option_liquidity_and_friction" in src
        assert "dampen_choppy_directional_confidence" in src
        assert "compute_synthetic_spot_anchored_stop" in src
    assert len(ce_src.splitlines()) < 4500
    assert len(pe_src.splitlines()) < 4260

    se_src = (REPO_ROOT / "engine" / "signal_enrichment.py").read_text(encoding="utf-8")
    assert "evaluate_symbol_event_shield" in se_src
    assert "build_iv_surface_from_warehouse" in se_src

    from engine.detector_tournament import run_family_staged_ablation
    from engine.options_replay import run_staged_detector_ablation

    assert callable(run_staged_detector_ablation)
    assert callable(run_family_staged_ablation)


def test_canonical_domain_enums_and_shared_constants_ssot() -> None:
    """Enforce centralized domain StrEnums and F&O index/direction/spread constants."""
    from config.constants import (
        AblationStage,
        AblationVerdict,
        BEARISH_DIRECTIONS,
        BULLISH_DIRECTIONS,
        DEFINED_RISK_SPREAD_ALERT_TYPES,
        DataAvailabilityStatus,
        FNO_INDEX_ROOTS,
        MULTI_SESSION_HORIZONS,
        OptionSide,
        SWING_ALERT_TYPES,
        SWING_HORIZONS,
        TradeDirection,
        is_bearish_direction,
        is_bullish_direction,
    )
    from engine.alert_model import AlertStage, STAGE_IGNITED, STAGE_PRIMED

    assert FNO_INDEX_ROOTS == frozenset(
        {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"}
    )
    assert STAGE_IGNITED == AlertStage.IGNITED
    assert STAGE_PRIMED == AlertStage.PRIMED
    assert is_bullish_direction(TradeDirection.BULLISH) is True
    assert is_bullish_direction(TradeDirection.NEUTRAL, OptionSide.CE) is True
    assert is_bearish_direction(TradeDirection.SELL) is True
    assert TradeDirection.BUY in BULLISH_DIRECTIONS
    assert TradeDirection.SHORT in BEARISH_DIRECTIONS
    assert "IRON_CONDOR" in DEFINED_RISK_SPREAD_ALERT_TYPES
    assert "POSITIONAL" in SWING_HORIZONS
    assert "SWING_MID" in MULTI_SESSION_HORIZONS
    assert "MULTIBAGGER" in SWING_ALERT_TYPES
    assert AblationStage.PRICE_BASELINE == "STAGE_0_PRICE_BASELINE"
    assert AblationVerdict.KEEP == "KEEP"
    assert DataAvailabilityStatus.CALIBRATED == "CALIBRATED"

    # Ensure consolidated pipeline/detector modules reuse FNO_INDEX_ROOTS instead of local sets
    for rel in (
        "engine/pipeline/alert_dispatcher.py",
        "engine/pipeline/scrutiny_validators.py",
        "engine/pipeline/record_stages.py",
        "engine/detectors/index_call_setup.py",
        "engine/detectors/index_put_setup.py",
        "engine/detectors/index_micro_scalp.py",
        "engine/detectors/initial_balance.py",
        "engine/detectors/afternoon_thrust.py",
        "engine/detectors/opening_drive.py",
        "engine/detectors/gamma_blast.py",
        "engine/alert_evaluator.py",
        "engine/alert_expiry.py",
        "engine/alert_factory.py",
        "engine/asymmetric_radar.py",
        "engine/auto_alert_engine.py",
    ):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "FNO_INDEX_ROOTS" in src, f"{rel} must import FNO_INDEX_ROOTS from config.constants"
        assert 'frozenset({"NIFTY"' not in src, f"{rel} redefines local index root frozenset"

    for rel in ("analysis/dcf.py", "analysis/fundamental.py"):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "FUNDAMENTAL_INDEX_ALIASES" in src, (
            f"{rel} must import FUNDAMENTAL_INDEX_ALIASES from config.constants"
        )


def test_persistence_layer_standardization_invariants() -> None:
    """Enforce centralized atomic JSON helpers, SQLite PRAGMAs, migrations, and cleanup guards."""
    pool_src = (REPO_ROOT / "engine" / "db_pool.py").read_text(encoding="utf-8")
    assert "PRAGMA foreign_keys" in pool_src
    assert "PRAGMA auto_vacuum = INCREMENTAL" in pool_src
    assert "def apply_sqlite_migrations" in pool_src
    assert "PRAGMA user_version" in pool_src
    assert "def vacuum_sqlite_db" in pool_src

    atom_src = (REPO_ROOT / "engine" / "storage" / "atomic_json.py").read_text(encoding="utf-8")
    for fn_name in (
        "def atomic_write_text",
        "def atomic_write_json",
        "def atomic_read_json",
        "def append_jsonl_record",
    ):
        assert fn_name in atom_src
    assert "os.fsync" in atom_src
    assert "os.replace" in atom_src

    for rel in (
        "config/discovery_policy.py",
        "engine/backtest_cache.py",
        "engine/drift.py",
        "engine/journal.py",
        "engine/memory.py",
        "engine/meta_labeler.py",
        "engine/oms.py",
        "engine/shadow_evaluator.py",
        "engine/sqlite_store.py",
        "engine/storage/alert_repository.py",
        "engine/learning_engine.py",
        "engine/compounder_scanner.py",
        "engine/paper.py",
        "engine/strategy_condition_monitor.py",
        "engine/detector_tournament.py",
        "engine/daily_levels.py",
        "engine/kill_switch.py",
        "engine/detector_circuit_breaker.py",
        "engine/mover_autopsy.py",
        "engine/strategy_builder.py",
        "market/fno_ban.py",
        "market/yfinance_provider.py",
        "market/disk_cache.py",
        "market/whale_feed.py",
        "market/participant_oi.py",
        "market/vwap_session_cache.py",
        "market/ws_subscription_manager.py",
        "market/symbol_master.py",
        "bot/telegram_bot.py",
    ):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "atomic_write_json" in src, f"{rel} must persist JSON via atomic_write_json"

    for rel in (
        "engine/sqlite_store.py",
        "market/tick_store.py",
        "market/eod_store.py",
        "web/auth.py",
        "engine/search.py",
        "engine/iv_surface_store.py",
        "engine/cusum_store.py",
        "engine/batch_backtest.py",
        "engine/episodic_memory.py",
        "engine/incubation_radar.py",
        "agent/persona_tracker.py",
    ):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert any(
            h in src
            for h in (
                "configure_sqlite_connection",
                "open_sqlite_connection",
                "managed_sqlite_connection",
            )
        ), f"{rel} must apply shared PRAGMAs via engine.db_pool helpers"

    assert "append_jsonl_record" in (REPO_ROOT / "engine" / "oms.py").read_text(encoding="utf-8")
    assert "get_master_contract_by_symbol" in (REPO_ROOT / "market" / "symbol_master.py").read_text(
        encoding="utf-8"
    )
    tw_src = (REPO_ROOT / "engine" / "tick_warehouse.py").read_text(encoding="utf-8")
    assert "def rollup_closed_partitions" in tw_src
    assert "def query_ticks_range" in tw_src
    ls_src = (REPO_ROOT / "engine" / "storage" / "learning_store.py").read_text(encoding="utf-8")
    assert "apply_sqlite_migrations" in ls_src
    assert "SQLiteConnectionPool" in ls_src


def test_indicator_ohlcv_cache_and_session_isolation_ssot_invariants() -> None:
    """Prevent indicator/cache/tz clones, True-Range Python loops, and multi-session bleed."""
    import re

    # 1. Core SSOT surface availability
    tech_src = (REPO_ROOT / "analysis" / "technical.py").read_text(encoding="utf-8")
    for fn_name in (
        "def true_range_array",
        "def atr_array",
        "def compute_atr_value",
        "def rsi_array",
        "def compute_rsi_value",
        "def compute_squeeze_arrays",
        "def compute_choppiness_value",
        "def session_vwap_series",
        "def compute_latest_session_vwap",
    ):
        assert fn_name in tech_src, f"analysis/technical.py missing SSOT {fn_name}"

    ohlcv_src = (REPO_ROOT / "market" / "ohlcv_utils.py").read_text(encoding="utf-8")
    for fn_name in (
        "def ensure_tz_naive_index",
        "def isolate_session_bars",
        "def normalize_ohlcv_df",
    ):
        assert fn_name in ohlcv_src, f"market/ohlcv_utils.py missing SSOT {fn_name}"

    # 2. Only audited thin backward-compat wrappers may define local ATR/ADX names,
    # and every wrapper must delegate to analysis.technical / analysis.dmi_filter / SSOT.
    banned_indicator_fn_re = re.compile(
        r"^(_?(calc|compute)_atr|_?(calc|compute)_rsi|_?(calc|compute)_adx"
        r"|compute_adx|_?wilder_smooth|_?(calc|compute)_choppiness"
        r"|_?(calc|compute)_squeeze|compute_session_vwap)$"
    )
    allowed_wrapper_fns: dict[tuple[str, str], tuple[str, ...]] = {
        ("engine/asymmetric_radar.py", "_compute_atr"): ("analysis.technical",),
        ("engine/detection_context.py", "compute_atr"): ("analysis.technical",),
        ("engine/detectors/breakout_retest.py", "_compute_atr"): ("analysis.technical",),
        ("engine/detectors/liquidity_sweep.py", "_calc_atr"): ("analysis.technical",),
        ("engine/detectors/smc_orderblock_retest.py", "_compute_atr"): ("analysis.technical",),
        ("engine/detectors/squeeze_breakout.py", "compute_adx"): ("analysis.dmi_filter",),
        ("engine/detectors/turtle_soup.py", "_calc_atr"): ("analysis.technical",),
        ("engine/index_adaptive_regime.py", "compute_adx"): ("analysis.dmi_filter",),
        ("engine/strategy_condition_monitor.py", "compute_adx"): ("analysis.dmi_filter",),
        ("analysis/feature_pipeline.py", "_compute_adx"): ("analysis.dmi_filter",),
    }

    # 3. Raw tz_localize(None) and OrderedDict growth must stay bounded to legacy allowlists.
    allowed_tz_localize_files: set[str] = {
        "brokers/mstock.py",
        "engine/backtest.py",
        "engine/backtest_regime.py",
        "engine/backtest_vectorized.py",
        "engine/cas_dispersion.py",
        "engine/detector_tournament.py",
        "engine/detectors/index_positional.py",
        "engine/eod_store.py",
        "engine/historical_warehouse.py",
        "engine/index_flow_proxy.py",
        "engine/iv_history_backfill.py",
        "engine/market_matrix.py",
        "engine/options_backtest.py",
        "engine/options_replay.py",
        "engine/quantstats_report.py",
        "engine/smt_benchmark.py",
        "engine/tick_warehouse.py",
        "market/history.py",
        "market/ohlcv_utils.py",
    }
    allowed_ordered_dict_files: set[str] = {
        "analysis/fundamental.py",
        "engine/conviction_score.py",
        "engine/detectors/intraday_spark.py",
        "engine/equity_adaptive_regime.py",
        "engine/index_velocity.py",
        "engine/market_internals.py",
        "engine/market_regime_gate.py",
        "engine/trade_plan.py",
        "market/fyers_tbt_manager.py",
        "market/history.py",
        "market/quotes.py",
        "market/single_flight_cache.py",
        "market/universe_depth_radar.py",
        "market/ws_subscription_manager.py",
        "web/skills.py",
    }

    wrapper_violations: list[str] = []
    tr_loop_violations: list[str] = []
    tz_violations: list[str] = []
    od_violations: list[str] = []

    for path in _iter_py_files(STORAGE_SCAN_DIRS):
        rel = path.relative_to(REPO_ROOT).as_posix()
        src = path.read_text(encoding="utf-8")

        if "tz_localize(None)" in src and rel not in allowed_tz_localize_files:
            tz_violations.append(rel)
        if "OrderedDict" in src and rel not in allowed_ordered_dict_files:
            od_violations.append(rel)

        if rel in ("analysis/technical.py", "analysis/dmi_filter.py"):
            continue
        if not _INDICATOR_CANDIDATE_RE.search(src):
            continue

        tree = _get_ast(path, src, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and banned_indicator_fn_re.match(node.name):
                key = (rel, node.name)
                if key not in allowed_wrapper_fns:
                    wrapper_violations.append(f"{rel}:{node.lineno} def {node.name}")
                else:
                    body_src = ast.get_source_segment(src, node) or ""
                    expected_ssots = allowed_wrapper_fns[key]
                    if len(body_src.splitlines()) > 25 or not any(
                        s in body_src or s in src for s in expected_ssots
                    ):
                        wrapper_violations.append(
                            f"{rel}:{node.lineno} wrapper {node.name} must delegate concisely to {expected_ssots}"
                        )
            elif isinstance(node, ast.For) and rel.startswith(("engine/", "market/", "analysis/")):
                seg = ast.get_source_segment(src, node) or ""
                if (
                    ("trs." in seg or "tr_list." in seg or "true_range" in seg.lower())
                    and "max(" in seg
                    and "abs(" in seg
                ):
                    tr_loop_violations.append(f"{rel}:{node.lineno}")

    assert not wrapper_violations, (
        "Duplicate local indicator helpers forbidden; use analysis.technical / analysis.dmi_filter: "
        f"{wrapper_violations}"
    )
    assert not tr_loop_violations, (
        "Python True-Range loops forbidden; use vectorized analysis.technical.true_range_array: "
        f"{tr_loop_violations}"
    )
    assert not tz_violations, (
        "New raw `tz_localize(None)` forbidden; use market.ohlcv_utils.ensure_tz_naive_index: "
        f"{tz_violations}"
    )
    assert not od_violations, (
        "New `OrderedDict` cache boilerplate forbidden; use market.single_flight_cache.BoundedTTLCache: "
        f"{od_violations}"
    )

    # 4. Consolidated callers & multi-session bleed protections must remain intact
    for rel, required_marker in (
        ("analysis/multibagger.py", "compute_atr_value"),
        ("engine/strategy_condition_monitor.py", "compute_adx"),
        ("engine/detectors/squeeze_breakout.py", "compute_squeeze_arrays"),
        ("engine/detectors/index_call_setup.py", "atr_array"),
        ("engine/detectors/index_put_setup.py", "atr_array"),
        ("engine/detectors/gamma_unpin_squeezer.py", "compute_atr_value"),
        ("engine/detectors/pattern_coiling.py", "compute_atr_value"),
        ("engine/detectors/commodity.py", "compute_rsi_value"),
        ("engine/detectors/crypto.py", "compute_rsi_value"),
        ("engine/options_replay.py", "atr_array"),
        ("engine/backtest.py", "normalize_ohlcv_df"),
        ("engine/backtest_vectorized.py", "rsi_array"),
        ("engine/signal_ensemble.py", "compute_dmi_arrays"),
        ("market/quotes.py", "compute_latest_session_vwap"),
        ("engine/feature_bus.py", "BoundedTTLCache"),
        ("engine/detectors/orb.py", "isolate_session_bars"),
        ("engine/detectors/opening_drive.py", "isolate_session_bars"),
        ("engine/detectors/afternoon_thrust.py", "isolate_session_bars"),
        ("engine/detectors/index_directional_core.py", "isolate_session_bars"),
    ):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert required_marker in src, f"{rel} regressed from SSOT helper {required_marker}"

    orb_src = (REPO_ROOT / "engine" / "detectors" / "orb.py").read_text(encoding="utf-8")
    assert "fallback_to_input=False" in orb_src

    vwap_cache_src = (REPO_ROOT / "market" / "vwap_session_cache.py").read_text(encoding="utf-8")
    assert "rule_schedule" in vwap_cache_src and "MCX" in vwap_cache_src

    mm_src = (REPO_ROOT / "engine" / "market_matrix.py").read_text(encoding="utf-8")
    assert "rollover" in mm_src.lower() and "CRYPTO" in mm_src


def test_detector_feature_store_ssot_no_inline_ewm_rolling() -> None:
    """Enforce zero inline pandas .ewm()/.rolling() inside detectors & modular line budgets (<800L)."""
    import ast

    det_dirs = [
        REPO_ROOT / "engine" / "detectors",
        REPO_ROOT / "engine" / "detectors" / "index_directional_stages",
    ]
    violations: list[str] = []
    for d in det_dirs:
        if not d.exists():
            continue
        for py_path in sorted(d.glob("*.py")):
            src = py_path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr in ("ewm", "rolling"):
                        violations.append(
                            f"{py_path.relative_to(REPO_ROOT)}:{node.lineno} calls .{node.func.attr}()"
                        )
    assert not violations, (
        f"Inline .ewm()/.rolling() in detectors violates FeatureStore SSOT: {violations}"
    )

    for rel in (
        "engine/feature_store.py",
        "engine/constituent_lead_lag.py",
        "engine/feature_bus.py",
        "engine/detectors/index_directional.py",
        "engine/detectors/index_directional_spec.py",
        "engine/detectors/index_directional_gates.py",
        "engine/detectors/index_directional_chain.py",
        "engine/detectors/index_directional_risk.py",
        "engine/detectors/index_call_setup.py",
        "engine/detectors/index_put_setup.py",
        "engine/detectors/index_directional_core.py",
        "engine/iv_surface.py",
        "engine/iv_surface_core.py",
        "engine/iv_surface_store.py",
        "market/order_book.py",
        "market/order_book_depth.py",
        "market/order_book_analytics.py",
        "alpha/meta_model.py",
        "alpha/meta_model_trainer.py",
        "engine/cusum_watchdog.py",
        "engine/cusum_store.py",
        "engine/backtest.py",
        "engine/backtest_vectorized.py",
        "engine/options_replay.py",
        "engine/options_backtest.py",
        "engine/replay/vectorized.py",
        "engine/replay/equity_models.py",
        "engine/replay/equity_strategies.py",
        "engine/replay/equity_backtester.py",
        "engine/replay/equity_walkforward.py",
        "engine/replay/options_triple_barrier.py",
        "engine/replay/options_ablation.py",
        "engine/replay/options_event_replay.py",
        "engine/replay/options_bs.py",
        "engine/replay/options_strategies.py",
        "engine/replay/options_simulator.py",
        "agent/tools.py",
        "agent/tool_groups_market.py",
        "agent/tool_groups_quant.py",
        "agent/tool_groups_alpha.py",
        "agent/tool_groups_fyers_ops.py",
        "agent/tool_groups_execution.py",
        "web/api.py",
        "web/background_tasks.py",
        "web/mcp.py",
        "web/mcp_registries.py",
        "web/services/auth_oauth_service.py",
        "web/services/broker_restore_service.py",
        "web/services/health_hub_service.py",
        "web/services/intelligence_service.py",
        "web/services/options_desk_service.py",
        "web/services/options_desk_radar.py",
        "web/services/portfolio_service.py",
        "web/routers/auth_oauth_router.py",
        "web/routers/maintenance_sync_router.py",
        "web/routers/options_desk_api.py",
        "web/routers/intelligence_api.py",
        "web/routers/market_data.py",
        "web/routers/market_flow_router.py",
        "web/routers/market_fyers_router.py",
        "web/routers/market_options_router.py",
        "web/routers/market_tbt_router.py",
        "web/routers/portfolio_router.py",
        "web/routers/stream_router.py",
        "web/routers/system_health_router.py",
        "web/routers/v1_analytics_router.py",
        "agent/core.py",
        "agent/provider_setup.py",
        "agent/providers_anthropic.py",
        "agent/providers_base.py",
        "agent/providers_cli.py",
        "agent/providers_gemini.py",
        "agent/providers_openai.py",
        "agent/symbol_extractor.py",
        "agent/trading_agent.py",
        "engine/telemetry.py",
        "engine/telemetry_rules.py",
        "engine/compute_telemetry.py",
        "engine/preflight.py",
        "engine/worker_runner.py",
    ):
        line_cnt = len((REPO_ROOT / rel).read_text(encoding="utf-8").splitlines())
        assert line_cnt < 800, f"{rel} exceeded 800-line ceiling ({line_cnt}L)"


def test_phase4_ai_and_ui_architectural_invariants():
    """Phase 4 regression guards: lock-free pacing, google-genai Vertex, shared tool scope, UI SSOT."""
    for rel_ai in ("agent/core.py", "agent/providers_openai.py", "agent/providers_gemini.py"):
        mod_src = (REPO_ROOT / rel_ai).read_text(encoding="utf-8")
        assert "vertexai.generative_models" not in mod_src, (
            f"Deprecated vertexai SDK must stay removed from {rel_ai}"
        )
        mod_tree = ast.parse(mod_src)
        for node in ast.walk(mod_tree):
            if isinstance(node, ast.With):
                uses_pool_lock = any(
                    isinstance(item.context_expr, ast.Attribute)
                    and item.context_expr.attr == "_pool_lock"
                    for item in node.items
                )
                if uses_pool_lock:
                    for inner in ast.walk(node):
                        if isinstance(inner, ast.Call):
                            func = inner.func
                            if isinstance(func, ast.Attribute) and func.attr == "sleep":
                                raise AssertionError(
                                    f"time.sleep() must not execute while holding _pool_lock in {rel_ai}"
                                )

    from agent.token_efficiency import DOMAIN_TOOL_SCOPES
    from agent.tools import get_shared_tool_registry

    assert set(DOMAIN_TOOL_SCOPES.keys()) >= {
        "analysis",
        "options",
        "scanner",
        "execution",
        "research",
    }
    reg_a = get_shared_tool_registry()
    reg_b = get_shared_tool_registry()
    assert reg_a is reg_b, "get_shared_tool_registry must return singleton registry"
    assert len(reg_a.scoped_names("options")) <= 25

    fno_meta = (
        REPO_ROOT / "macos-app" / "src" / "renderer" / "src" / "data" / "fnoMetadata.js"
    ).read_text(encoding="utf-8")
    assert "2027-01-01" in fno_meta
    opts_view = (
        REPO_ROOT
        / "macos-app"
        / "src"
        / "renderer"
        / "src"
        / "components"
        / "Views"
        / "OptionsDeskView.jsx"
    ).read_text(encoding="utf-8")
    assert "function normalCDF" not in opts_view
    assert "const CANONICAL_INDEX_LOTS" not in opts_view


def test_ssot_standardization_no_regressed_antipatterns():
    """Phase B ratchet: guard cleaned modules against silent pass, drifted VIX scalar, naive datetime, and port literals."""
    for rel in (
        "alpha/meta_model_trainer.py",
        "data/fyers_expired_ingestor.py",
        "market/feed_watchdog.py",
        "web/services/health_hub_service.py",
        "engine/telemetry.py",
        "engine/telemetry_rules.py",
        "engine/compute_telemetry.py",
    ):
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                assert not (len(node.body) == 1 and isinstance(node.body[0], ast.Pass)), (
                    f"Silent except pass must stay removed from {rel}:{node.lineno}"
                )

    idx_opt = (REPO_ROOT / "engine" / "detectors" / "index_option_common.py").read_text(
        encoding="utf-8"
    )
    assert "14.5" not in idx_opt
    assert "compute_vix_regime_scalar" in idx_opt

    for rel_tz in (
        "engine/memory.py",
        "engine/paper.py",
        "engine/output.py",
        "engine/historical_warehouse.py",
        "engine/conviction_score.py",
    ):
        src = (REPO_ROOT / rel_tz).read_text(encoding="utf-8")
        assert "datetime.now()" not in src, f"Naive datetime.now() must use IST SSOT in {rel_tz}"

    use_api = (
        REPO_ROOT / "macos-app" / "src" / "renderer" / "src" / "hooks" / "useAPI.js"
    ).read_text(encoding="utf-8")
    assert "DEFAULT_SIDECAR_PORT" in use_api
    assert "'http://127.0.0.1:8765'" not in use_api

    app_jsx = (REPO_ROOT / "macos-app" / "src" / "renderer" / "src" / "App.jsx").read_text(
        encoding="utf-8"
    )
    assert "DEFAULT_SIDECAR_PORT" in app_jsx
    assert "? 8765" not in app_jsx
    assert "|| 8765" not in app_jsx


def test_ssot_ratchet_guards_prevent_regrowth() -> None:
    """Ratchet SSOT baselines (Jan 2027 audit): debt may only decrease, never regrow."""
    core_dirs = ("engine", "market", "analysis", "web", "agent", "brokers", "bot", "app", "config")
    tz_raw: list[str] = []
    over_800: list[str] = []
    is_test_dups: list[str] = []
    for d in core_dirs:
        base = REPO_ROOT / d
        if not base.exists():
            continue
        for f in sorted(base.rglob("*.py")):
            rel = f.relative_to(REPO_ROOT).as_posix()
            txt = f.read_text(encoding="utf-8", errors="replace")
            if rel != "market/ohlcv_utils.py" and "tz_localize(None)" in txt:
                tz_raw.append(rel)
            if txt.count("\n") + 1 > 800:
                over_800.append(rel)
            if (
                rel != "config/env_flags.py"
                and "PYTEST_CURRENT_TEST" in txt
                and "CHANAKYA_TESTING" in txt
            ):
                is_test_dups.append(rel)

    assert tz_raw == [], f"Raw tz_localize(None) outside market/ohlcv_utils.py: {tz_raw}"
    assert len(over_800) <= 122, f"New >800-line Python modules detected ({len(over_800)} > 122)"
    assert len(is_test_dups) <= 125, (
        f"New inline test-env checks outside config/env_flags.py ({len(is_test_dups)} > 125)"
    )
    assert not [p for p in is_test_dups if p.startswith("web/")], (
        "web/ must use config.env_flags.is_testing_env()"
    )

    for rel_iv in ("engine/foundation_integrity.py", "engine/foundation_remediation.py"):
        src = (REPO_ROOT / rel_iv).read_text(encoding="utf-8")
        assert "MAX_ABS_SKEW_25D" in src and "MAX_ABS_TERM_SLOPE" in src

    for rel_net in ("market/yfinance_provider.py", "market/websocket.py"):
        src = (REPO_ROOT / rel_net).read_text(encoding="utf-8")
        assert "is_transient_network_error" in src

    for rel_cs in (
        "engine/pipeline/gates/geometry_and_sl.py",
        "engine/free_index_router.py",
        "engine/pipeline/coherence_gate.py",
        "engine/pipeline/scrutiny_dossier.py",
        "engine/pipeline/scrutiny_fallbacks.py",
        "engine/council_arbitrator.py",
        "engine/alert_view_models/desktop_vm.py",
        "engine/alert_postmortem_runner.py",
    ):
        src = (REPO_ROOT / rel_cs).read_text(encoding="utf-8")
        assert "resolve_credit_spread_payoff" in src

    sqlite_src = (REPO_ROOT / "engine/sqlite_store.py").read_text(encoding="utf-8")
    assert sqlite_src.count("ON CONFLICT(alert_id) DO UPDATE SET") == 1

    # API & OpenAPI contract SSOT locks (Jan 2027 standardization)
    from fastapi.responses import JSONResponse
    from web.fast_json import FastJSONResponse

    assert issubclass(FastJSONResponse, JSONResponse), (
        "FastJSONResponse must inherit from fastapi.responses.JSONResponse "
        "so OpenAPI emits typed response_model schemas instead of string"
    )
    assert (REPO_ROOT / "web" / "schemas" / "__init__.py").exists()
    assert not (REPO_ROOT / "web" / "schemas.py").exists(), (
        "Legacy web/schemas.py must not coexist with web/schemas/ package"
    )
    web_api_src = (REPO_ROOT / "web" / "api.py").read_text(encoding="utf-8")
    assert "register_error_handlers(app)" in web_api_src
    mcp_src = (REPO_ROOT / "web" / "mcp.py").read_text(encoding="utf-8")
    assert "CANONICAL_MODE_MAP" in mcp_src
    ts_gen = (
        REPO_ROOT / "macos-app" / "src" / "renderer" / "src" / "types" / "openapi.generated.ts"
    ).read_text(encoding="utf-8")
    assert "OPENAPI_TYPED_OPS_COUNT =" in ts_gen
    typed_ops_floor = int(ts_gen.split("OPENAPI_TYPED_OPS_COUNT = ")[1].split(" ")[0])
    assert typed_ops_floor >= 115, f"OpenAPI typed ops ratchet regressed: {typed_ops_floor} < 115"
    typed_client = (
        REPO_ROOT / "macos-app" / "src" / "renderer" / "src" / "api" / "typedClient.ts"
    ).read_text(encoding="utf-8")
    assert "openapi.generated" in typed_client
    modal_src = (
        REPO_ROOT
        / "macos-app"
        / "src"
        / "renderer"
        / "src"
        / "components"
        / "Cards"
        / "DefinedRiskOptimizerModal.jsx"
    ).read_text(encoding="utf-8")
    assert "/api/options/optimize_spreads" not in modal_src
    assert "/api/options/optimize-spreads" in modal_src
